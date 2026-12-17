"""原文选读使用合成正文，覆盖来源匹配和多消息恢复。"""

import importlib
import sys
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import test_plugin as regression
from test_plugin import DAY, NOW, ROOT, A, B, event, main

with patch.object(sys, "path", [str(ROOT.parent), *sys.path]):
    reading = importlib.import_module(f"{ROOT.name}.reading")
URL = "https://news.cctv.com/2026/12/15/ARTIabc261215.shtml"
TEXT = (
    "记者报道，今天该市公共服务中心正式投入使用。工作人员介绍，中心将为居民提供便民服务，并保留线下办理渠道。\n\n"
    + "市民可通过窗口咨询业务流程。有关负责人表示，后续将根据实际情况完善服务安排。" * 5
)
HEADING = "某市公共服务中心正式投入使用"


def page(text=TEXT, heading=HEADING, guid=""):
    return f'<meta name="source" content="测试通讯社"><h1>{heading}</h1><div class="info">来源：测试通讯社 | 2026年12月15日 08:01:02</div><div id="text_area"><p>{text}</p></div><script>var guid="{guid}"</script>'


def clip(heading=HEADING):
    return {
        "title": "[朝闻天下]" + heading,
        "guid": "guid_a",
        "mode": 1,
        "time": "2026-12-15 06:20:00",
    }


class ExtractionTests(unittest.TestCase):
    def test_regions_and_scripts(self):
        article = reading.extract(page() + "<div>推荐新闻不应纳入</div>", URL)
        self.assertEqual(article.body, TEXT)
        self.assertEqual(article.origin, "测试通讯社")
        self.assertEqual(article.published, "2026-12-15 08:01:02")
        self.assertTrue(reading.usable(article))

    def test_dynamic_content(self):
        raw = page("").replace("<p></p>", "")
        raw += (
            "<script>var contentdate = '<p>"
            + TEXT.replace("\n", "\\n")
            + "</p>';</script>"
        )
        article = reading.extract(raw, URL)
        self.assertEqual(article.body, TEXT)
        self.assertEqual(reading.js_string(r"\\不运行\u4e2d\x21"), "\\不运行中!")

    def test_no_fake_full_text(self):
        article = reading.extract(page("这只有标题。"), URL)
        self.assertFalse(reading.usable(article))
        article = reading.extract(page("此外，" + TEXT), URL)
        self.assertFalse(reading.usable(article))
        article = reading.extract(page(TEXT + "（未完待续）"), URL)
        self.assertFalse(reading.usable(article))
        self.assertIsNone(
            reading.extract('<meta name="description" content="只有简介">', URL)
        )

    def test_split_lossless(self):
        text = TEXT * 8
        chunks = reading.split_body(text, 400)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(s) <= 400 for s in chunks))
        msgs = reading.messages(
            "朝闻天下",
            DAY,
            [reading.Article(HEADING, text, URL, "同题正文")],
            3,
            600,
            True,
        )
        self.assertTrue(all(len(s) <= 600 for s in msgs))
        self.assertIn("只找到 1 条", msgs[-1])
        self.assertNotIn("…", "".join(msgs))

    def test_long_heading_and_suffix_respect_limit(self):
        long_heading = "超长标题测试" * 40
        long_origin = "中央广播电视总台央视新闻客户端特别报道组"
        art = reading.Article(
            long_heading, TEXT * 4, URL, "同视频配套正文（非逐字字幕）", "2026-12-15 08:01:02", long_origin
        )
        msgs = reading.messages("朝闻天下", DAY, [art], 3, 600, True)
        self.assertTrue(all(len(s) <= 600 for s in msgs))
        self.assertTrue(all("\n文字稿发布于 2026-12-15 08:01:02\n" in s for s in msgs))

    def test_max_messages_cap_keeps_complete_articles(self):
        articles = [
            reading.Article(f"标题{i}", TEXT * 5, URL, "同题正文")
            for i in range(1, 4)
        ]
        msgs = reading.messages("朝闻天下", DAY, articles, 3, 900, False, max_messages=5)
        self.assertLessEqual(len(msgs), 5)
        self.assertIn("/换一批新闻", msgs[-1])
        self.assertTrue(all(len(s) <= 900 for s in msgs))

    def test_title_context(self):
        self.assertFalse(reading.same_title("短词", "短词大事件"))
        self.assertFalse(reading.same_title(HEADING, "另一城市发生完全不同事件"))
        self.assertTrue(reading.same_title("[视频]" + HEADING, HEADING))


class ReadingTests(regression.AsyncTests):
    # 复用临时目录和 API 替身，不执行父类的回归用例。
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.p.content_mode = "原文选读"
        self.p.reader = reading.Reader(self.p.feed)

    async def test_choose_matching_source(self):
        reader = self.p.reader
        reader.pool = AsyncMock(return_value=[clip()])
        reader.index = AsyncMock(return_value=[{"title": HEADING, "url": URL}])
        reader.get = AsyncMock(return_value=page(guid="guid_a"))
        chosen = await reader.choose("朝闻天下", DAY, NOW, 1, "seed")
        self.assertEqual(len(chosen), 1)
        self.assertIn("同视频", chosen[0].marker)
        self.assertEqual(chosen[0].body, TEXT)
        chosen = await reader.choose(
            "朝闻天下", DAY, NOW, 1, "seed", [reading.identity(HEADING)]
        )
        self.assertEqual(chosen, [])

    async def test_verify_heading_after_search(self):
        reader = self.p.reader
        reader.pool = AsyncMock(return_value=[clip()])
        reader.index = AsyncMock(return_value=[{"title": HEADING, "url": URL}])
        reader.get = AsyncMock(return_value=page(heading="另一城市完全不同的新闻事件"))
        self.assertFalse(await reader.choose("朝闻天下", DAY, NOW, 1, "seed"))

    async def test_random_stable(self):
        reader = self.p.reader
        clips = [clip(HEADING + str(i)) for i in range(5)]
        rows = [
            {
                "title": r["title"].split("]")[1],
                "url": URL.replace("abc", "abc" + str(i)),
            }
            for i, r in enumerate(clips)
        ]
        reader.pool = AsyncMock(return_value=clips)
        reader.index = AsyncMock(return_value=rows)

        async def get(url):
            i = [r["url"] for r in rows].index(url)
            return page(heading=HEADING + str(i))

        reader.get = get
        first = await reader.choose("朝闻天下", DAY, NOW, 2, "seed")
        second = await reader.choose("朝闻天下", DAY, NOW, 2, "seed")
        self.assertEqual([r.url for r in first], [r.url for r in second])

    async def test_context_change_batch_and_private(self):
        self.p._reading_batch = AsyncMock(
            side_effect=[(["第一批全文"], ["one"]), (["第二批全文"], ["two"])]
        )

        async def collect(ev, **kw):
            return [x async for x in self.p.read(ev, **kw)]

        with patch.object(main.asyncio, "sleep", new=AsyncMock()):
            self.assertEqual(await collect(event(B)), ["第一批全文"])
            self.assertEqual(await collect(event(B)), ["第一批全文"])
            self.assertEqual(await collect(event(B), replace=True), ["第二批全文"])
            empty = await collect(event(A), replace=True)
            self.assertIn("先发送", empty[0])
        self.assertEqual(self.p._reading_batch.await_count, 2)
        self.assertEqual(self.p._reading_batch.await_args.args[4], ["one"])
        self.assertEqual(self.create().state.reading[B]["seen"], ["one", "two"])
        self.ctx.send_message.assert_not_awaited()

    async def test_resume_scheduled_segments(self):
        self.p.push_content_mode = "原文选读"
        self.p._reading_batch = AsyncMock(
            return_value=(["第一段", "第二段", "第三段"], ["x"])
        )
        self.ctx.send_message.side_effect = [True, False]
        with patch.object(main.asyncio, "sleep", new=AsyncMock()):
            await self.p._tick(NOW)
        self.assertEqual(self.ctx.send_message.await_count, 2)
        p = self.create()
        p.content_mode = "原文选读"
        p.push_content_mode = "原文选读"
        p._reading_batch = AsyncMock(side_effect=AssertionError("不应重新抽选"))
        self.ctx.send_message.side_effect = None
        self.ctx.send_message.return_value = True
        with patch.object(main.asyncio, "sleep", new=AsyncMock()):
            await p._tick(NOW + timedelta(minutes=5))
            await self.create()._tick(NOW + timedelta(minutes=6))
        self.assertEqual(
            [c.args[1] for c in self.ctx.send_message.await_args_list],
            ["第一段", "第二段", "第二段", "第三段"],
        )
        self.assertEqual(next(iter(p.state.history.values()))["cursor"], 3)

    async def test_scheduled_defaults_to_brief_in_reading_mode(self):
        self.p._brief = AsyncMock(return_value="单条标题简报")
        self.p._reading_batch = AsyncMock(side_effect=AssertionError("默认定时推送不应发多条全文"))
        await self.p._tick(NOW)
        self.ctx.send_message.assert_awaited_once_with(A, "单条标题简报")

    async def test_missing_text_not_headline_fallback(self):
        self.p.push_content_mode = "原文选读"
        self.p._reading_batch = AsyncMock(return_value=([], []))
        reply = [x async for x in self.p.read(event())]
        self.assertIn("未用视频简介代替全文", reply[0])
        self.p._brief = AsyncMock(side_effect=AssertionError("不应悄悄回退"))
        await self.p._tick(NOW)
        self.ctx.send_message.assert_not_awaited()

    async def test_reading_delivery_catches_feed_error(self):
        self.p.push_content_mode = "原文选读"
        self.p._reading_batch = AsyncMock(side_effect=main.FeedError("超时"))
        await self.p._tick(NOW)
        record = next(iter(self.p.state.history.values()))
        self.assertEqual(record["status"], "抓取失败")
        self.assertFalse(record["done"])

    async def test_search_failure_keeps_index_candidates(self):
        reader = self.p.reader
        reader.pool = AsyncMock(return_value=[clip(HEADING), clip(HEADING + "二")])
        reader.index = AsyncMock(return_value=[{"title": HEADING, "url": URL}])

        async def get(url):
            if "search.cctv.com" in url:
                raise reading.FeedError("搜索限流")
            return page(heading=HEADING)

        reader.get = get
        chosen = await reader.choose("朝闻天下", DAY, NOW, 2, "seed")
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0].url, URL)

    async def test_index_ignores_empty_focus_date(self):
        reader = self.p.reader
        old_url = URL.replace("2026/12/15", "2026/12/13").replace("abc", "def")
        p1 = f'news({{"data":{{"list":[{{"title":"a","url":"{URL}","focus_date":""}}]}}}})'
        p2 = f'news({{"data":{{"list":[{{"title":"b","url":"{old_url}","focus_date":"2026-12-13 00:00:00"}}]}}}})'
        reader.get = AsyncMock(side_effect=[p1, p2])
        rows = await reader.index(DAY)
        self.assertEqual(len(rows), 1)
        self.assertEqual(reader.get.await_count, 2)


# 保留基类 setUp，但避免继承的“标题模式”测试套用到本文件。
for name in list(vars(regression.AsyncTests)):
    if name.startswith("test_"):
        setattr(ReadingTests, name, None)
