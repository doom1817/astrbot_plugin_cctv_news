"""离线测试。用临时目录和 AstrBot API 替身，不连接真实 QQ。"""

import asyncio
import importlib
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
A = "qq1:FriendMessage:openid_a"
B = "qq1:FriendMessage:openid_b"


class Star:
    def __init__(self, context):
        self.context = context


def load():
    modules = {
        k: ModuleType(k)
        for k in ("astrbot", "astrbot.api", "astrbot.api.event", "astrbot.api.star")
    }
    api = modules["astrbot.api"]
    api.logger = MagicMock()
    events = modules["astrbot.api.event"]
    events.AstrMessageEvent = object
    events.MessageChain = lambda: SimpleNamespace(message=lambda text: text)
    events.filter = SimpleNamespace(command=lambda *a, **kw: lambda fn: fn)
    stars = modules["astrbot.api.star"]
    stars.Context = object
    stars.Star = Star
    stars.StarTools = MagicMock()
    with (
        patch.dict(sys.modules, modules),
        patch.object(sys, "path", [str(ROOT.parent), *sys.path]),
    ):
        return tuple(
            importlib.import_module(f"{ROOT.name}.{module}")
            for module in ("main", "news", "schedule")
        )


main, news, schedule = load()
DAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 19, 35, tzinfo=news.BEIJING)


def row(hour, mode=0, title="", brief=""):
    return {"time": f"{DAY} {hour}:00", "mode": mode, "title": title, "brief": brief}


def event(target=A, admin=False):
    return SimpleNamespace(
        unified_msg_origin=target,
        is_admin=lambda: admin,
        is_private_chat=lambda: ":FriendMessage:" in target,
        plain_result=lambda s: s,
    )


class NewsTests(unittest.TestCase):
    def test_select(self):
        rows = [row(t) for t in ("04:00", "12:00", "10:00", "21:00")] + [
            row("19:00", 1)
        ]
        self.assertEqual(news.select_episode(rows, DAY, NOW), rows[1])
        self.assertEqual(news.select_episode(rows, DAY, NOW, "10:00"), rows[2])
        self.assertIsNone(news.select_episode(rows, DAY, NOW, "13:00"))
        self.assertIsNone(news.select_episode(rows, DAY + timedelta(days=1), NOW))

    def test_numbered(self):
        text = "本期节目主要内容：\r\n1.增长5.8%；\n2.11月份数据；\n3.快讯：\n（1）第一条。\n（《新闻联播》 20261215 19:00）"
        titles, numbered = news.parse_brief(text)
        self.assertTrue(numbered)
        self.assertEqual(titles, ["增长5.8%", "11月份数据", "快讯： （1）第一条"])

    def test_clip_order(self):
        rows = [
            row("07:00", 1, "[视频]晚一档"),
            row("06:50", 1, "[视频]乙"),
            row("06:01", 1, "[视频][朝闻天下]甲"),
            row("06:03", 1, "[视频]甲"),
            row("06:02", 1, "[视频]"),
        ]
        self.assertEqual(
            list(news.unique(news.clip_titles(rows, row("06:00"), [row("07:00")]))),
            ["甲", "乙"],
        )

    def test_digest(self):
        editions = [
            news.Edition("甲", NOW, ["标题一", "标题二"], "https://tv.cctv.com/a"),
            news.Edition("乙", NOW, ["标题一。", "标题三"], ""),
        ]
        text = news.render("晚报", editions, 3, False)
        self.assertEqual(text.count("标题一"), 1)
        self.assertIn("标题三", text)
        self.assertNotIn("https", text)

    def test_schema(self):
        defaults = {
            k: v["default"]
            for k, v in json.loads(
                (ROOT / "_conf_schema.json").read_text(encoding="utf8")
            ).items()
        }
        jobs = schedule.make_jobs(defaults)
        self.assertFalse(schedule.configured(defaults, jobs))
        for name, p in news.PROGRAMS.items():
            self.assertEqual(jobs[name].push, p.push)
        defaults.update(target=A)
        self.assertEqual(set(schedule.configured(defaults, jobs)[A]), set(news.DIGESTS))
        for mode, expected in (
            ("仅早报", {"早报"}),
            ("仅晚报", {"晚报"}),
            ("朝闻天下", {"朝闻天下"}),
            ("新闻联播", {"新闻联播"}),
        ):
            defaults["push_mode"] = mode
            self.assertEqual(set(schedule.configured(defaults, jobs)[A]), expected)

    def test_midnight(self):
        job = schedule.Job("晚报", "23:55")
        at = datetime(2026, 12, 16, 0, 11, tzinfo=news.BEIJING)
        self.assertEqual(schedule.due(at, DAY, job, {}, [0, 5, 15, 30]), 2)
        self.assertIsNone(
            schedule.due(at + timedelta(hours=1), DAY, job, {}, [0, 5, 15, 30])
        )


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.ctx = SimpleNamespace(send_message=AsyncMock(return_value=True))
        self.cfg = {
            "content_mode": "标题简报",
            "target": A,
            "enable_zwtx": False,
            "enable_xwlb": True,
        }
        self.p = self.create()
        clock = patch.object(main, "now_cn", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def create(self):
        p = main.CCTVNewsPlugin(self.ctx, self.cfg)
        p.state = schedule.State(self.path)
        p.feed = news.Feed(None)
        return p

    async def test_paginate_cache(self):
        session = MagicMock()
        resp = session.get.return_value.__aenter__.return_value
        resp.raise_for_status = MagicMock()
        resp.json = AsyncMock(
            side_effect=[
                {"data": {"total": 2, "list": [row(t)]}} for t in ("04:00", "12:00")
            ]
        )
        feed = news.Feed(session)
        results = await asyncio.gather(feed.rows("id", DAY, 0), feed.rows("id", DAY, 0))
        self.assertEqual(len(results[0]), 2)
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(session.get.call_args.kwargs["params"]["p"], 2)

    async def test_no_duplicate_directory(self):
        self.p.feed.rows = AsyncMock(
            return_value=[row("19:00", brief="本期节目主要内容：1.开场；\n2.结束。")]
        )
        text = await self.p.query("新闻联播")
        self.assertEqual(text.count("开场"), 1)
        self.p.feed.rows.assert_awaited_once()

    async def test_manual_local(self):
        self.p.feed.rows = AsyncMock(return_value=[row("12:00", brief="新闻摘要")])
        result = [s async for s in self.p.news(event(B), "中国新闻")]
        self.assertIn("新闻摘要", result[0])
        self.ctx.send_message.assert_not_awaited()

    async def test_subscribe(self):
        self.assertIn("已订阅", self.p.change(event(B), "早报", True))
        self.assertIn("已在", self.p.change(event(B), "早报", True))
        self.assertIn("早报", self.create().active(B))
        self.assertNotIn("早报", self.p.active(A))
        self.assertIn("已取消", self.p.change(event(B), "早报", False))
        self.assertFalse(self.create().active(B))
        self.assertIn("管理员", self.p.change(event("qq:GroupMessage:g"), "早报", True))
        self.assertIn("WebUI", self.p.change(event(A), "新闻联播", False))

    async def test_retry_restart(self):
        self.p._brief = AsyncMock(return_value=None)
        await self.p._tick(NOW)
        await self.p._tick(NOW + timedelta(minutes=1))
        self.p._brief.assert_awaited_once()
        self.ctx.send_message.assert_not_awaited()
        p = self.create()
        p._brief = AsyncMock(return_value="新闻")
        self.ctx.send_message.side_effect = [False, RuntimeError("平台异常"), True]
        for minute in [5, 15, 30]:
            await p._tick(NOW + timedelta(minutes=minute))
        self.assertEqual(self.ctx.send_message.await_count, 3)
        self.assertEqual(next(iter(p.state.history.values()))["status"], "已提交")
        await self.create()._tick(NOW + timedelta(minutes=30))
        self.assertEqual(self.ctx.send_message.await_count, 3)

    async def test_per_target(self):
        self.p._brief = AsyncMock(return_value="新闻")
        self.p.state.change(B, "新闻联播", True, NOW - timedelta(minutes=1))

        async def send(target, _):
            return target == A

        self.ctx.send_message.side_effect = send
        await self.p._tick(NOW)
        await self.p._tick(NOW + timedelta(minutes=5))
        self.assertEqual(
            [c.args[0] for c in self.ctx.send_message.await_args_list].count(A), 1
        )
        self.assertEqual(self.ctx.send_message.await_args.args[0], B)

    async def test_partial_digest(self):
        self.p.feed.edition = AsyncMock(
            side_effect=[news.Edition("甲", NOW, ["内容"], ""), None] * 2
        )
        job = self.p.jobs["晚报"]
        self.assertIsNone(await self.p._brief(job, DAY, NOW))
        self.assertIn("内容", await self.p._brief(job, DAY, NOW, allow_partial=True))

    async def test_lifecycle(self):
        main.StarTools.get_data_dir.return_value = self.path.parent
        p = main.CCTVNewsPlugin(self.ctx, {})
        await p.initialize()
        session = p.session
        runner = p.runner
        await asyncio.sleep(0)
        await p.terminate()
        self.assertTrue(session.closed)
        self.assertTrue(runner.done())

    async def test_group_isolation(self):
        admin = event("qq1:GroupMessage:user_group", True)
        admin.get_group_id = lambda: "group"
        admin.get_platform_id = lambda: "qq1"
        self.p.change(admin, "早报", True)
        self.assertIn("早报", self.p.active("qq1:GroupMessage:group"))
        self.assertFalse(self.p.active(admin.unified_msg_origin))

    async def test_new_subscription_does_not_trigger_old_delivery(self):
        self.p.state.change(B, "新闻联播", True, NOW + timedelta(minutes=1))
        self.p._brief = AsyncMock(return_value="新闻")
        await self.p._tick(NOW + timedelta(minutes=5))
        self.ctx.send_message.assert_awaited_once_with(A, "新闻")

    async def test_offline_and_bad_data(self):
        session = MagicMock()
        resp = session.get.return_value.__aenter__.return_value
        resp.raise_for_status = MagicMock()
        resp.json = AsyncMock(side_effect=[{"data": None}, TimeoutError()])
        self.p.feed = news.Feed(session)
        for _ in range(2):
            self.assertIn("稍后重试", await self.p.query("朝闻天下"))
        self.assertIn("新闻列表", await self.p.query("未知栏目"))
        self.assertIn("新闻列表", await self.p.query("2099-01-01"))

    async def test_unavailable_slot_no_fallback(self):
        self.p.feed.rows = AsyncMock(return_value=[row("04:00", brief="早间新闻")])
        text = await self.p._brief(self.p.jobs["中国新闻"], DAY, NOW)
        self.assertIsNone(text)
        self.assertIn("早间新闻", await self.p.query("中国新闻"))

    async def test_cancel_during_fetch(self):
        self.p.state.change(B, "新闻联播", True, NOW - timedelta(minutes=1))

        async def brief(*a, **kw):
            self.p.state.change(B, "新闻联播", False, NOW)
            return "新闻"

        self.p._brief = brief
        status = await self.p._deliver(B, self.p.jobs["新闻联播"], DAY, 0, NOW)
        self.assertEqual(status, "已取消")
        self.ctx.send_message.assert_not_awaited()

    async def test_corrupt_state_recovers(self):
        self.path.write_text("{broken json", encoding="utf8")
        state = schedule.State(self.path)
        self.assertEqual(state.subs, {})
        self.assertEqual(state.history, {})
        self.assertTrue(self.path.with_suffix(".corrupt").exists())

    async def test_status_tolerates_incomplete_record(self):
        job = self.p.jobs["新闻联播"]
        key = schedule.record_key(DAY, A, job)
        self.p.state.history[key] = {"messages": ["分段一"], "cursor": 0}
        reply = [s async for s in self.p.status(event(A))]
        self.assertIn("新闻联播", reply[0])
        self.assertNotIn("今日", reply[0])

    async def test_send_error_reasons(self):
        self.p._brief = AsyncMock(return_value="新闻")
        self.ctx.send_message.side_effect = [
            RuntimeError("qq quota limit 40054"),
            TimeoutError(),
            RuntimeError("403 forbidden"),
            False,
        ]
        for expected in (
            "发送受限",
            "发送超时",
            "发送被拒",
            "未匹配平台",
        ):
            status = await self.p._deliver(A, self.p.jobs["新闻联播"], DAY, 0, NOW)
            self.assertIn(expected, status)
