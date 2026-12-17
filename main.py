"""AstrBot 央视新闻插件。手动查询只在当前会话回复。"""

import asyncio
import secrets
from datetime import date, datetime, timedelta

import aiohttp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

from .news import (
    BEIJING,
    DIGESTS,
    PROGRAMS,
    Feed,
    FeedError,
    render,
    select_episode,
    start,
)
from .reading import Reader, identity, messages, select_for_limit
from .schedule import (
    State,
    configured,
    due,
    make_jobs,
    record_key,
    scheduled,
    valid_target,
)

PLUGIN = "astrbot_plugin_cctv_news"
MAX_REPLY_MESSAGES = 5


def _describe_send_error(exc):
    if isinstance(exc, TimeoutError):
        return "发送超时"
    detail = str(exc).lower()
    if any(
        token in detail
        for token in (
            "limit",
            "quota",
            "freq",
            "rate",
            "40054",
            "22009",
            "上限",
            "频率",
            "额度",
            "次数",
        )
    ):
        return "发送受限（可能触发平台额度/频控）"
    if any(
        token in detail
        for token in ("401", "403", "unauthor", "forbid", "denied", "权限", "关闭")
    ):
        return "发送被拒（平台权限或配置受限）"
    return f"发送异常（{type(exc).__name__}）"


def now_cn():
    return datetime.now(BEIJING)


def conversation(event):
    """即便 AstrBot 开启群内会话隔离，同一群也只维护一份订阅。"""
    target = event.unified_msg_origin
    if ":GroupMessage:" in target and (group := event.get_group_id()):
        return f"{event.get_platform_id()}:GroupMessage:{group}"
    return target


def parse_day(text, today):
    if text in ("", "今天"):
        return today
    if text == "昨天":
        return today - timedelta(days=1)
    day = date.fromisoformat(text)
    if day > today:
        raise ValueError
    return day


class CCTVNewsPlugin(Star):
    """查询 /新闻，使用 /新闻列表 查看可订阅栏目及推送时间。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.jobs = make_jobs(self.config)
        for job in self.jobs.values():
            if job.slot and job.push <= job.slot:
                logger.warning(
                    f"[央视新闻] {job.name} 推送时间未晚于开播时间，请检查 WebUI。"
                )
        try:
            self.fixed = configured(self.config, self.jobs)
        except ValueError as exc:
            logger.error(f"[央视新闻] 配置未生效：{exc}")
            self.fixed = {}
        try:
            self.limit = max(1, min(20, int(self.config.get("max_items", 8))))
        except (ValueError, TypeError):
            self.limit = 8
        self.links = self.config.get("show_links", True)
        self.content_mode = self.config.get("content_mode", "原文选读")
        self.push_content_mode = self.config.get("push_content_mode", "标题简报")

        def integer(key, default, low, high):
            try:
                return max(low, min(high, int(self.config.get(key, default))))
            except (ValueError, TypeError):
                return default

        self.reading_count = integer("reading_count", 3, 1, 5)
        self.message_limit = integer("reading_message_size", 1100, 600, 1600)
        self.reading_context_locks = {}

        try:
            delays = [
                int(n)
                for n in self.config.get("retry_minutes", "5,15,30")
                .replace("，", ",")
                .split(",")
                if n.strip()
            ]
            if any(not 1 <= n <= 120 for n in delays):
                raise ValueError
            self.delays = [0, *sorted(set(delays))]
        except (ValueError, AttributeError):
            logger.warning("[央视新闻] 重试时间格式错误，使用 5,15,30")
            self.delays = [0, 5, 15, 30]
        self.runner = None
        self.session = None
        self.dispatch_limit = asyncio.Semaphore(4)

    async def initialize(self):
        self.state = State(StarTools.get_data_dir(PLUGIN) / "state.json")
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            connector=aiohttp.TCPConnector(limit=6),
        )
        self.feed = Feed(self.session)
        self.reader = Reader(self.feed)
        self.runner = asyncio.create_task(self._loop(), name=PLUGIN)
        logger.info(
            f"[央视新闻] 已加载 {len(self.fixed)} 个配置会话、{len(self.state.subs)} 个订阅会话"
        )
        if any(
            t.startswith("qq_official:FriendMessage:") and t.split(":", 2)[2].isdigit()
            for t in self.fixed
        ):
            logger.warning(
                "[央视新闻] QQ 官方私聊需要 OpenID。若目标填的是 QQ 号，请清空旧目标后在相应会话 /订阅 栏目名。"
            )

    async def terminate(self):
        if self.runner:
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
            self.runner = None
        if self.session:
            await self.session.close()
            self.session = None

    def active(self, target):
        jobs = {
            name: self.jobs[name]
            for name in self.state.subs.get(target, {})
            if name in self.jobs
        }
        jobs.update(self.fixed.get(target, {}))
        return jobs

    async def _brief(self, job, day, now, *, strict=True, allow_partial=False):
        if job.name in DIGESTS:
            results = await asyncio.gather(
                *(
                    self.feed.edition(
                        name, PROGRAMS[name].column, day, now, slot, self.limit
                    )
                    for name, slot in DIGESTS[job.name][1]
                ),
                return_exceptions=True,
            )
            errors = [r for r in results if isinstance(r, Exception)]
            editions = [r for r in results if r and not isinstance(r, Exception)]
            if not editions or (not allow_partial and len(editions) != len(results)):
                if errors:
                    raise errors[0]
                return None
        else:
            edition = await self.feed.edition(
                job.name, job.column, day, now, job.slot if strict else "", self.limit
            )
            if not edition:
                return None
            editions = [edition]
        return render(job.name, editions, self.limit, self.links)

    async def _latest(self, day, now):
        names = list(PROGRAMS)
        results = await asyncio.gather(
            *(self.feed.rows(PROGRAMS[n].column, day, 0) for n in names),
            return_exceptions=True,
        )
        candidates = []
        for name, rows in zip(names, results):
            if isinstance(rows, Exception):
                continue
            row = select_episode(rows, day, now)
            if row:
                candidates.append((start(row), name))
        if not candidates and any(isinstance(r, Exception) for r in results):
            raise FeedError("部分栏目暂不可用")
        for _, name in sorted(candidates, reverse=True):
            text = await self._brief(self.jobs[name], day, now, strict=False)
            if text:
                return text
        return None

    async def query(self, name="", when=""):
        now = now_cn()
        if name and name not in self.jobs and not when:
            if name not in ("昨天", "今天") and not name[0].isdigit():
                return "未找到栏目，请发送 /新闻列表。"
            name, when = "", name
        try:
            day = parse_day(when, now.date())
        except ValueError:
            return "请发送 /新闻列表 查看栏目，或使用 /新闻 新闻联播 昨天、/新闻 2026-12-15。"
        if name and name not in self.jobs:
            return "未找到栏目，请发送 /新闻列表。"
        try:
            if not name:
                text = await self._latest(day, now)
                if not text and not when:
                    text = await self._latest(day - timedelta(days=1), now)
            else:
                text = await self._brief(
                    self.jobs[name],
                    day,
                    now,
                    strict=name in DIGESTS,
                    allow_partial=True,
                )
                if not text and name == "晚报" and not when:
                    text = await self._brief(
                        self.jobs[name],
                        day - timedelta(days=1),
                        now,
                        allow_partial=True,
                    )
            return (
                text or f"{day} 的{name or '节目'}暂无完整版，可能尚未更新或当日停播。"
            )
        except FeedError as exc:
            logger.warning(f"[央视新闻] 查询失败：{exc}")
            return "央视网暂时无法访问，请稍后重试。"

    async def _reading_batch(
        self, name, day, now, seed, exclude=(), slot="", max_messages=None
    ):
        try:
            articles = await asyncio.wait_for(
                self.reader.choose(
                    name, day, now, self.reading_count, seed, exclude, slot
                ),
                timeout=90,
            )
        except TimeoutError as exc:
            raise FeedError("正文选稿超时") from exc
        kept, _ = select_for_limit(
            name,
            day,
            articles,
            self.reading_count,
            self.message_limit,
            self.links,
            max_messages=max_messages,
        )
        chunks = messages(
            name,
            day,
            articles,
            self.reading_count,
            self.message_limit,
            self.links,
            max_messages=max_messages,
        )
        seen = [key for a in kept for key in (identity(a.heading), a.url)]
        return chunks, seen

    async def read(self, event, name="", when="", replace=False):
        target = conversation(event)
        async with self.reading_context_locks.setdefault(target, asyncio.Lock()):
            now = now_cn()
            prior = self.state.reading.get(target, {})
            if replace:
                if not prior:
                    yield event.plain_result(
                        "先发送 /新闻 朝闻天下，再用 /换一批新闻。"
                    )
                    return
                name, when = prior["program"], prior["day"]
            name = name or "朝闻天下"
            if name not in PROGRAMS and name not in DIGESTS:
                if not when and (name in ("今天", "昨天") or name[0].isdigit()):
                    name, when = "朝闻天下", name
                else:
                    yield event.plain_result("未找到栏目，请发送 /新闻列表。")
                    return
            try:
                day = parse_day(when, now.date())
            except ValueError:
                yield event.plain_result("日期请使用 今天、昨天或 YYYY-MM-DD。")
                return
            same = prior.get("program") == name and prior.get("day") == day.isoformat()
            if same and not replace and prior.get("messages"):
                chunks = prior["messages"]
            else:
                excluded = prior.get("seen", []) if same and replace else []
                try:
                    chunks, seen = await self._reading_batch(
                        name,
                        day,
                        now,
                        secrets.token_hex(16),
                        excluded,
                        max_messages=MAX_REPLY_MESSAGES,
                    )
                except FeedError as exc:
                    logger.warning(f"[央视新闻] 原文选稿失败：{exc}")
                    yield event.plain_result("央视文字稿暂不可用，请稍后重试。")
                    return
                if not chunks:
                    yield event.plain_result(
                        f"{day} 的{name}暂无{'更多' if replace else ''}可独立阅读的完整文字稿。未用视频简介代替全文，可稍后再试，或 /新闻简报 {name} {day}。"
                    )
                    return
                self.state.reading[target] = {
                    "program": name,
                    "day": day.isoformat(),
                    "created": now.isoformat(),
                    "seen": (excluded + seen)[-200:],
                    "messages": chunks,
                }
                try:
                    self.state.save()
                except OSError:
                    logger.exception("[央视新闻] 选读上下文保存失败")
            for chunk in chunks:
                yield event.plain_result(chunk)
                await asyncio.sleep(0.8)

    async def _reading_delivery(self, target, job, day, now):
        key = record_key(day, target, job)
        record = self.state.history.get(key)
        if not record or not record.get("messages"):
            try:
                chunks, _ = await self._reading_batch(
                    job.name, day, now, key, slot=job.slot
                )
            except FeedError as exc:
                logger.warning(f"[央视新闻] {job.name} 正文抓取失败：{exc}")
                return "抓取失败"
            if not chunks:
                return "暂无完整文字稿"
            record = self.state.history.setdefault(key, {})
            record["messages"] = chunks
            record["cursor"] = 0
            try:
                self.state.save()
            except OSError:
                logger.exception("[央视新闻] 正文缓存写入失败")
        chunks = record["messages"]
        for cursor in range(record.get("cursor", 0), len(chunks)):
            joined = self.state.subs.get(target, {}).get(job.name)
            if self.active(target).get(job.name) != job or (
                joined
                and job.name not in self.fixed.get(target, {})
                and datetime.fromisoformat(joined) > scheduled(day, job)
            ):
                return "已取消"
            try:
                ok = await asyncio.wait_for(
                    self.context.send_message(
                        target, MessageChain().message(chunks[cursor])
                    ),
                    timeout=30,
                )
            except Exception as exc:  # noqa: BLE001 - 平台抛出的错误随适配器变化
                reason = _describe_send_error(exc)
                logger.warning(f"[央视新闻] 正文分段发送失败：{reason} ({exc})")
                return reason
            if not ok:
                return "未匹配平台（会话ID可能无效）"
            record["cursor"] = cursor + 1
            try:
                self.state.save()
            except OSError:
                logger.exception("[央视新闻] 分段进度写入失败，重试或重启后可能重复发送")
            await asyncio.sleep(0.8)
        return "已提交"

    async def _deliver(self, target, job, day, index, now):
        if self.push_content_mode == "原文选读":
            return await self._reading_delivery(target, job, day, now)
        try:
            text = await self._brief(
                job, day, now, allow_partial=index == len(self.delays) - 1
            )
        except FeedError as exc:
            logger.warning(f"[央视新闻] {job.name} 抓取失败：{exc}")
            return "抓取失败"
        if not text:
            return "尚未更新"
        # 抓取过程中可能刚刚取消、重新订阅。
        joined = self.state.subs.get(target, {}).get(job.name)
        if (
            joined
            and job.name not in self.fixed.get(target, {})
            and datetime.fromisoformat(joined) > scheduled(day, job)
        ):
            return "已取消"
        if self.active(target).get(job.name) != job:
            return "已取消"
        try:
            ok = await asyncio.wait_for(
                self.context.send_message(target, MessageChain().message(text)),
                timeout=30,
            )
        except Exception as exc:  # noqa: BLE001 - 平台适配器可抛出各自的异常
            reason = _describe_send_error(exc)
            logger.warning(f"[央视新闻] {job.name} 发送失败：{reason} ({exc})")
            return reason
        return "已提交" if ok else "未匹配平台（会话ID可能无效）"

    async def _dispatch(self, target, job, day, index, now):
        async with self.dispatch_limit:
            try:
                status = await self._deliver(target, job, day, index, now)
            except Exception:  # noqa: BLE001 - 隔离不同会话的投递故障
                logger.exception(f"[央视新闻] {job.name} 任务异常")
                status = "任务异常"
            if status == "已取消":
                key = record_key(day, target, job)
                if key in self.state.history and "status" not in self.state.history[key]:
                    self.state.history.pop(key, None)
                    try:
                        self.state.save()
                    except OSError:
                        logger.exception("[央视新闻] 清理已取消任务状态失败")
                return
            done = status == "已提交" or index == len(self.delays) - 1
            self.state.history.setdefault(record_key(day, target, job), {}).update(
                {
                    "index": index,
                    "done": done,
                    "status": status,
                }
            )
            try:
                self.state.save()
            except OSError:
                logger.exception("[央视新闻] 投递状态写入失败，重启后可能重复推送")
            if status == "已提交":
                logger.info(f"[央视新闻] {job.name} {day} 已提交给适配器")
            elif done:
                logger.warning(f"[央视新闻] {job.name} {day} 结束重试：{status}")

    async def _tick(self, now):
        self.state.prune(now.date())
        for stale in [
            t
            for t, lock in self.reading_context_locks.items()
            if t not in self.state.reading and not lock.locked()
        ]:
            self.reading_context_locks.pop(stale, None)
        pending = []
        for target in set(self.fixed) | set(self.state.subs):
            for name, job in self.active(target).items():
                joined = (
                    None
                    if name in self.fixed.get(target, {})
                    else self.state.subs[target][name]
                )
                for day in (now.date() - timedelta(days=1), now.date()):
                    record = self.state.history.get(record_key(day, target, job), {})
                    index = due(now, day, job, record, self.delays, joined)
                    if index is not None:
                        pending.append((target, job, day, index, now))
        if pending:
            await asyncio.gather(*(self._dispatch(*args) for args in pending))

    async def _loop(self):
        while True:
            try:
                await self._tick(now_cn())
            except Exception:  # noqa: BLE001 - 保持后台调度存活
                logger.exception("[央视新闻] 定时检查失败")
            await asyncio.sleep(20)

    @filter.command("新闻", alias={"cctv_news"})
    async def news(self, event: AstrMessageEvent, program: str = "", when: str = ""):
        """新闻 [栏目] [昨天/日期]，按配置选读全文或查看简报。"""
        if self.content_mode == "原文选读":
            async for result in self.read(event, program, when):
                yield result
        else:
            yield event.plain_result(await self.query(program, when))

    @filter.command("早报")
    async def morning(self, event: AstrMessageEvent, when: str = ""):
        """早报 [昨天/日期]"""
        if self.content_mode == "原文选读":
            async for result in self.read(event, "早报", when):
                yield result
        else:
            yield event.plain_result(await self.query("早报", when))

    @filter.command("晚报")
    async def evening(self, event: AstrMessageEvent, when: str = ""):
        """晚报 [昨天/日期]"""
        if self.content_mode == "原文选读":
            async for result in self.read(event, "晚报", when):
                yield result
        else:
            yield event.plain_result(await self.query("晚报", when))

    @filter.command("新闻原文")
    async def original(
        self, event: AstrMessageEvent, program: str = "", when: str = ""
    ):
        """新闻原文 [栏目] [日期]，默认朝闻天下。"""
        async for result in self.read(event, program, when):
            yield result

    @filter.command("新闻简报")
    async def headlines(
        self, event: AstrMessageEvent, program: str = "", when: str = ""
    ):
        """查看标题简报。"""
        yield event.plain_result(await self.query(program, when))

    @filter.command("换一批新闻")
    async def another(self, event: AstrMessageEvent):
        """继续从本会话上次查询的栏目与日期选取未读全文。"""
        async for result in self.read(event, replace=True):
            yield result

    @filter.command("新闻列表")
    async def programs(self, event: AstrMessageEvent):
        """查看可查询和订阅的栏目。"""
        lines = ["央视新闻 · 北京时间", "栏目 / 播出档位 → 推送时间"]
        for job in self.jobs.values():
            lines.append(
                f"{job.name} {job.slot} → {job.push}"
                if job.slot
                else f"{job.name} → {job.push}"
            )
        lines.extend(
            [
                "",
                "/新闻 朝闻天下",
                "/换一批新闻",
                "/新闻简报 新闻联播 昨天",
                "/订阅 早报　/取消订阅 早报",
                "/我的订阅",
            ]
        )
        yield event.plain_result("\n".join(lines))

    def change(self, event, name, subscribe):
        if not event.is_private_chat() and not event.is_admin():
            return "群聊订阅由 AstrBot 管理员管理。"
        if name not in self.jobs:
            return "请指定栏目，例如 /订阅 新闻联播。发送 /新闻列表 查看全部。"
        target = conversation(event)
        if not valid_target(target):
            return "无法识别当前会话，请在 QQ 私聊或群聊中操作。"
        if name in self.fixed.get(target, {}):
            return f"{name} 由 WebUI 配置推送，请在插件设置中调整。"
        try:
            changed = self.state.change(target, name, subscribe, now_cn())
        except OSError:
            logger.exception("[央视新闻] 保存订阅失败")
            return "保存失败，请稍后重试。"
        if subscribe:
            return f"{'已订阅' if changed else '已在订阅中'} · {name}，北京时间 {self.jobs[name].push} 推送至本会话。"
        return f"{'已取消订阅' if changed else '尚未订阅'} · {name}"

    @filter.command("订阅", alias={"订阅新闻"})
    async def subscribe(self, event: AstrMessageEvent, program: str = ""):
        """订阅 栏目名，仅在本会话生效。"""
        yield event.plain_result(self.change(event, program, True))

    @filter.command("取消订阅", alias={"取消订阅新闻"})
    async def unsubscribe(self, event: AstrMessageEvent, program: str = ""):
        """取消订阅 栏目名"""
        yield event.plain_result(self.change(event, program, False))

    @filter.command("我的订阅", alias={"cctv_status"})
    async def status(self, event: AstrMessageEvent):
        """查看当前会话的推送时间和处理状态。"""
        target = conversation(event)
        now = now_cn()
        lines = ["本会话订阅 · 北京时间"]
        for name, job in self.active(target).items():
            when = scheduled(now.date(), job)
            key = record_key(now.date(), target, job)
            record = self.state.history.get(key)
            upcoming = when if when > now else when + timedelta(days=1)
            status = ""
            if record and record.get("status"):
                status = " · 今日" + record["status"]
                if not record.get("done"):
                    retry = when + timedelta(minutes=self.delays[-1])
                    if now <= retry:
                        upcoming = next(
                            (
                                when + timedelta(minutes=m)
                                for m in self.delays
                                if when + timedelta(minutes=m) > now
                            ),
                            upcoming,
                        )
            source = " · WebUI" if name in self.fixed.get(target, {}) else ""
            lines.append(f"{name} · 下次 {upcoming:%m-%d %H:%M}{source}{status}")
        if len(lines) == 1:
            lines.append("暂无订阅。试试 /订阅 早报 或 /新闻列表。")
        yield event.plain_result("\n".join(lines))
