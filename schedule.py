"""配置转换、会话订阅和按北京时间计算的补发窗口。"""

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

from .news import BEIJING, DIGESTS, PROGRAMS, clock

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    name: str
    push: str
    slot: str = ""
    column: str = ""


def valid_target(target):
    return isinstance(target, str) and bool(
        re.fullmatch(r"[^:\s]+:(?:FriendMessage|GroupMessage):\S+", target)
    )


def make_jobs(config):
    jobs = {}
    for name, p in PROGRAMS.items():
        push = config.get("time_" + p.key)
        slot = config.get("slot_" + p.key, p.slot)
        jobs[name] = Job(
            name,
            push if clock(push) else p.push,
            slot if clock(slot) else p.slot,
            p.column,
        )
    for name, (push, _) in DIGESTS.items():
        value = config.get("morning_time" if name == "早报" else "evening_time")
        jobs[name] = Job(name, value if clock(value) else push)
    return jobs


def configured(config, jobs):
    targets = {}
    target = str(config.get("target") or "").strip()
    if target:
        if not valid_target(target):
            raise ValueError("请检查 WebUI 的目标会话格式")
        has_legacy_toggles = any("enable_" + p.key in config for p in PROGRAMS.values())
        mode = config.get("push_mode", "栏目" if has_legacy_toggles else "早晚报")
        if mode == "早晚报":
            names = list(DIGESTS)
        elif mode == "仅早报":
            names = ["早报"]
        elif mode == "仅晚报":
            names = ["晚报"]
        elif mode in jobs:
            names = [mode]
        else:
            names = [
                n
                for n, p in PROGRAMS.items()
                if config.get("enable_" + p.key, n == "朝闻天下")
            ]
        targets[target] = {n: jobs[n] for n in names}
    return targets


class State:
    """在 AstrBot 独立数据目录中原子保存少量订阅和近期投递记录。"""

    def __init__(self, path: Path):
        self.path = path
        self.subs = {}
        self.history = {}
        self.reading = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf8"))
                subs = raw["subscriptions"]
                history = raw["history"]
                reading = raw.get("reading", {})
                if (
                    not isinstance(subs, dict)
                    or not isinstance(history, dict)
                    or not isinstance(reading, dict)
                ):
                    raise ValueError("状态结构不合法")
                self.subs = subs
                self.history = history
                self.reading = reading
            except (OSError, ValueError, KeyError, TypeError) as exc:
                backup = path.with_suffix(".corrupt")
                try:
                    path.replace(backup)
                except OSError:
                    pass
                log.error("央视新闻状态文件损坏，已重置并尝试备份：%s", exc)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(
            json.dumps(
                {
                    "subscriptions": self.subs,
                    "history": self.history,
                    "reading": self.reading,
                },
                ensure_ascii=False,
            ),
            encoding="utf8",
        )
        temp.replace(self.path)

    def change(self, target, name, subscribe, now):
        original = self.subs.get(target, {})
        updated = original.copy()
        if subscribe:
            updated.setdefault(name, now.isoformat())
        else:
            updated.pop(name, None)
        if updated == original:
            return False
        if updated:
            self.subs[target] = updated
        else:
            self.subs.pop(target, None)
        try:
            self.save()
        except OSError:
            if original:
                self.subs[target] = original
            else:
                self.subs.pop(target, None)
            raise
        return True

    def prune(self, today):
        cutoff = (today - timedelta(days=1)).isoformat()
        keep = {k: v for k, v in self.history.items() if k[:10] >= cutoff}
        contexts = {
            k: v for k, v in self.reading.items() if v.get("created", "")[:10] >= cutoff
        }
        if len(keep) != len(self.history) or len(contexts) != len(self.reading):
            self.reading = contexts
            self.history = keep
            self.save()


def scheduled(day, job):
    return datetime.combine(day, time.fromisoformat(job.push), BEIJING)


def record_key(day, target, job):
    return f"{day.isoformat()}|{target}|{job.name}|{job.slot}"


def due(now, day, job, record, delays, joined=None):
    """每个窗口至多执行一次，重启后跳过已错过的尝试。"""
    when = scheduled(day, job)
    if joined and datetime.fromisoformat(joined) > when:
        return None
    elapsed = (now - when).total_seconds()
    if elapsed < 0 or elapsed >= delays[-1] * 60 + 180 or record.get("done"):
        return None
    index = max(i for i, delay in enumerate(delays) if elapsed >= delay * 60)
    if index <= record.get("index", -1):
        return None
    return index
