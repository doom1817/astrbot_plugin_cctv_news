"""央视栏目、期次选择与纯文本简报。时间均为北京时间。"""

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import zip_longest

import aiohttp

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")
API = "https://api.cntv.cn/NewVideo/getVideoListByColumn"


@dataclass(frozen=True)
class Program:
    key: str
    column: str
    slot: str
    push: str


PROGRAMS = {
    "朝闻天下": Program("zwtx", "TOPC1451558496100826", "06:00", "07:35"),
    "中国新闻": Program("zgxw", "TOPC1451539894330405", "12:00", "13:05"),
    "新闻30分": Program("xw30f", "TOPC1451559097947700", "12:00", "12:35"),
    "新闻联播": Program("xwlb", "TOPC1451528971114112", "19:00", "19:35"),
    "东方时空": Program("dfsk", "TOPC1451558532019883", "20:00", "21:05"),
    "晚间新闻": Program("wjxw", "TOPC1451528792881669", "22:00", "22:35"),
    "环球视线": Program("hqsx", "TOPC1451558926200436", "22:30", "23:05"),
}

DIGESTS = {
    "早报": ("08:15", (("朝闻天下", "07:00"), ("中国新闻", "07:00"))),
    "晚报": ("21:15", (("新闻联播", "19:00"), ("东方时空", "20:00"))),
}


def clock(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)
    )


def start(row):
    try:
        return datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=BEIJING
        )
    except (ValueError, KeyError, TypeError):
        return None


def select_episode(rows, day, now, slot=""):
    """定时任务严格匹配档位。自由查询选当天最近的已播完整版。"""
    candidates = []
    for row in rows:
        at = start(row)
        if str(row.get("mode")) != "0" or not at or at.date() != day or at > now:
            continue
        if slot and at.strftime("%H:%M") != slot:
            continue
        candidates.append(row)
    return max(candidates, key=start, default=None)


def clip_titles(rows, episode, full):
    at = start(episode)
    # 旧数据的片段可能都标整点，新数据则精确到秒。不可按时间相等过滤。
    stop = min(
        (t for r in full if (t := start(r)) and t > at), default=at + timedelta(hours=1)
    )
    stop = min(stop, at + timedelta(hours=1))
    clips = [
        r
        for r in rows
        if str(r.get("mode")) == "1" and (t := start(r)) and at <= t < stop
    ]
    clips.sort(
        key=lambda r: (
            start(r),
            int(str(r.get("focus_date"))) if str(r.get("focus_date")).isdigit() else 0,
        )
    )
    return [
        re.sub(r"^(?:\[[^\]]*\]\s*)+", "", str(r.get("title") or "").strip())
        for r in clips
    ]


def parse_brief(text):
    text = re.sub(r"（\s*《[^》]+》[^）]*）\s*$", "", str(text or "").strip())
    text = re.sub(r"^本期节目主要内容\s*[:：]?\s*", "", text).strip()
    numbered = bool(re.match(r"^1[.、．]", text))
    if numbered:
        parts = re.split(r"(?:^|[\r\n]+|(?<=[；。])\s*)\s*\d{1,2}[.、．]", text)
    else:
        parts = text.split("；")
    return [
        re.sub(r"\s+", " ", s).strip(" ；。") for s in parts if s.strip(" \r\n；。")
    ], numbered


def unique(lines):
    seen = []
    for line in lines:
        key = re.sub(r"[\W_]+", "", line).lower()
        if not key or any(
            key == old or (min(len(key), len(old)) >= 10 and (key in old or old in key))
            for old in seen
        ):
            continue
        seen.append(key)
        yield line


@dataclass
class Edition:
    name: str
    at: datetime
    titles: list[str]
    url: str


def render(name, editions, limit, links=True):
    # 轮流从每档抽取，避免第一档独占聚合简报。
    lines = [
        s for group in zip_longest(*(e.titles for e in editions)) for s in group if s
    ]
    at = editions[0].at
    stamp = at.strftime("%Y-%m-%d" if name in DIGESTS else "%Y-%m-%d %H:%M")
    heading = f"【{name}】{stamp}"
    sources = (
        " · ".join(e.name + " " + e.at.strftime("%H:%M") for e in editions)
        if name in DIGESTS
        else ""
    )
    footer = ["来源：央视网" + (" · " + sources if sources else "")]
    if links:
        footer.extend(f"{e.name}回看 {e.url}" for e in editions if e.url)
    body = []
    for i, title in enumerate(unique(lines), 1):
        if i > limit:
            break
        item = f"{i}. {title}"
        if len("\n".join(body + [item])) > 1100:
            if not body:
                body.append(item[:1099] + "…")
            break
        body.append(item)
    return "\n".join([heading, "", *body, "", *footer])


class FeedError(Exception):
    """接口请求失败或返回格式不合法。"""


class Feed:
    def __init__(self, session):
        self.session = session
        self.cache = {}
        self.locks = {}

    async def rows(self, column, day, mode):
        key = (column, day, mode)
        async with self.locks.setdefault((column, mode), asyncio.Lock()):
            now = time.monotonic()
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
            if key in self.cache:
                return self.cache[key][1]
            result = []
            try:
                for page in range(1, 11):
                    params = {
                        "id": column,
                        "n": 100,
                        "sort": "desc",
                        "p": page,
                        "bd": day.strftime("%Y%m%d"),
                        "mode": mode,
                        "serviceId": "tvcctv",
                    }
                    async with self.session.get(API, params=params) as resp:
                        resp.raise_for_status()
                        payload = await resp.json(content_type=None)
                    data = payload["data"]
                    rows = data["list"]
                    if not isinstance(rows, list) or not all(
                        isinstance(r, dict) for r in rows
                    ):
                        raise FeedError("央视节目列表格式异常")
                    result.extend(rows)
                    if not rows or len(result) >= int(data.get("total", len(result))):
                        break
            except (
                aiohttp.ClientError,
                TimeoutError,
                KeyError,
                ValueError,
                TypeError,
            ) as exc:
                raise FeedError(type(exc).__name__) from exc
            if len(self.cache) >= 96:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (time.monotonic() + (50 if result else 20), result)
            return result

    async def edition(self, name, column, day, now, slot="", limit=8):
        full = await self.rows(column, day, 0)
        row = select_episode(full, day, now, slot)
        if not row:
            return None
        titles, numbered = parse_brief(row.get("brief"))
        if not numbered and len(titles) < limit:
            try:
                clips = await self.rows(column, day, 2)
                titles.extend(clip_titles(clips, row, full))
            except FeedError:
                if not titles:
                    raise
        titles = list(unique(titles))[:limit]
        if not titles:
            return None
        url = str(row.get("url") or "")
        if not re.fullmatch(r"https?://tv\.cctv\.com/[^\s]+", url):
            url = ""
        return Edition(name, start(row), titles, url)
