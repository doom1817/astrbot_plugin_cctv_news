"""从央视同题报道提取完整文字，禁止用视频简介冒充播音稿。"""

import asyncio
import hashlib
import html
import json
import random
import re
import time
from dataclasses import dataclass
from datetime import date, timedelta
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

import aiohttp

from .news import DIGESTS, PROGRAMS, FeedError, select_episode, start

INDEX = "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/news_{page}.jsonp"
SEARCH = "https://search.cctv.com/search.php?"
ARTICLE = re.compile(
    r"https?://news\.cctv\.com/(\d{4}/\d{2}/\d{2})/ARTI[A-Za-z0-9]+\.shtml"
)
INCOMPLETE = re.compile(
    r"^(?:央视网消息[（(][^）)]*[）)][:：]?\s*|央视网消息[:：]\s*)?(?:此外|上述|对此|继续关注|接着|接下来|刚才|前面|再来看|下面继续|那么)"
)
ROUNDUP = re.compile(
    r"(?:^|[\s·])(?:时政要闻|国内简讯|国际简讯|新闻简讯|国内联播快讯|国际联播快讯|天气预报|本期内容|新闻回顾)(?:$|[\s·])"
)


def title(text):
    return re.sub(r"^(?:\[[^\]]*\]\s*)+", "", str(text or "").strip())


def identity(text):
    return re.sub(r"[\W_]+", "", title(text)).lower()


def same_title(a, b):
    a, b = identity(a), identity(b)
    return (
        len(a) >= 8
        and len(b) >= 8
        and (a == b or (min(len(a), len(b)) >= 12 and (a in b or b in a)))
    )


class BodyParser(HTMLParser):
    """仅提取正文区域，保留段落和发言人，隔离脚本与推荐内容。"""

    def __init__(self, fragment=False):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.output = []
        self.fragment = fragment

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        parent = self.stack[-1] if self.stack else (False, False)
        active = parent[0] or attrs.get("id") in (
            "text_area",
            "content_area",
            "content_body",
        )
        hidden = (
            parent[1]
            or tag in ("script", "style", "noscript", "iframe")
            or attrs.get("class", "") in ("photo_title", "img_title")
        )
        if tag not in ("br", "img", "hr", "input", "meta", "link", "source", "wbr"):
            self.stack.append((active, hidden, tag))
        if (
            (active or self.fragment)
            and not hidden
            and tag in ("p", "br", "div", "h2", "h3", "li")
        ):
            self.output.append("\n")

    def handle_endtag(self, tag):
        if self.stack:
            active, hidden, _ = self.stack[-1]
            if (
                (active or self.fragment)
                and not hidden
                and tag in ("p", "div", "h2", "h3", "li")
            ):
                self.output.append("\n")
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][2] == tag:
                    self.stack = self.stack[:i]
                    break

    def handle_data(self, data):
        parent = self.stack[-1] if self.stack else (False, False)
        if (parent[0] or self.fragment) and not parent[1]:
            self.output.append(data)

    def text(self):
        value = re.sub(
            r"\[!--begin:htmlVideoCode--\].*?\[!--end:htmlVideoCode--\]",
            "",
            "".join(self.output),
            flags=re.DOTALL,
        )
        return "\n\n".join(
            re.sub(r"[ \t\u3000]+", " ", line).strip()
            for line in value.splitlines()
            if line.strip()
        )


def js_string(value):
    replacements = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
    return re.sub(
        r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)",
        lambda m: (
            chr(int(m[1][1:], 16))
            if m[1][0] in "ux" and len(m[1]) > 1
            else replacements.get(m[1], m[1])
        ),
        value,
    )


@dataclass
class Article:
    heading: str
    body: str
    url: str
    marker: str  # 同视频正文 / 同题文字报道，两者都不宣称逐字字幕
    published: str = ""
    origin: str = "央视网"


def extract(page, url):
    heading = re.search(r"<h1\b[^>]*>(.*?)</h1>", page, re.DOTALL | re.IGNORECASE)
    if not heading:
        return None
    name = html.unescape(re.sub("<[^>]+>", "", heading[1])).strip()
    parser = BodyParser()
    parser.feed(page)
    text = parser.text()
    match = re.search(
        r"\bvar\s+contentdate\s*=\s*(['\"])((?:\\.|(?!\1).)*?)\1\s*;?\s*</script>",
        page,
        re.DOTALL,
    )
    if match:
        parser = BodyParser(fragment=True)
        parser.feed(js_string(match[2]))
        alternative = parser.text()
        if len(alternative) > len(text):
            text = alternative
    if not text:
        return None
    info = re.search(
        r'<div[^>]*class=["\'](?:info|info1|info_source)["\'][^>]*>(.*?)</div>',
        page,
        re.DOTALL,
    )
    published = ""
    if info:
        stamp = re.search(
            r"(20\d{2})[年-](\d{2})[月-](\d{2})[日 ]\s*(\d{2}:\d{2}(?::\d{2})?)",
            info[1],
        )
        if stamp:
            published = f"{stamp[1]}-{stamp[2]}-{stamp[3]} {stamp[4]}"
    if not published:
        path = ARTICLE.fullmatch(url)
        if path:
            published = path[1].replace("/", "-")
    origin = re.search(
        r'<meta\s+name=["\']source["\']\s+content=["\']([^"\']+)', page, re.IGNORECASE
    )
    return Article(
        name,
        text,
        url,
        "央视同题文字报道",
        published,
        html.unescape(origin[1]) if origin else "央视网",
    )


def usable(article):
    body = article.body
    # 太短通常是视频简介，超长报道整体略过，绝不中途截断冒充全文。
    return (
        160 <= len(body) <= 8000
        and not INCOMPLETE.match(body)
        and not re.search(r"点击(?:查看|阅读).*全文|未完待续|下转|下一页", body)
        and bool(re.search(r"[。！？）)]$", body))
    )


def split_body(text, limit):
    """所有字符按原顺序保留，优先以段落或句子结束分段。"""
    pieces = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        cut = cut + 2 if cut >= 0 else 0
        if cut < limit // 3:
            ends = [m.end() for m in re.finditer(r"[。！？][”’」』）)]*", text[:limit])]
            cut = ends[-1] if ends else limit
        pieces.append(text[:cut])
        text = text[cut:]
    if text:
        pieces.append(text)
    return pieces


def _format_article(name, day, index, total, art, wanted, limit, links, more_hint=False):
    heading = art.heading
    if len(heading) > 150:
        heading = heading[:149] + "…"
    intro = f"【{name}·原文选读】{day}\n第 {index}/{total} 条 · {heading}\n"
    if art.published:
        intro += f"文字稿发布于 {art.published}\n"
    base_suffix = "\n来源：" + art.origin + "（央视网刊载） · " + art.marker
    extra = ""
    if links:
        extra += "\n" + art.url
    if index == total and more_hint:
        extra += "\n受单次回复条数限制，其余篇目已省略，发送 /换一批新闻 继续阅读。"
    elif index == total and total < wanted:
        extra += f"\n本次只找到 {total} 条具备完整正文的独立报道。"
    budget = max(80, limit - len(intro) - len(base_suffix) - len(extra) - len("〔99/99〕\n\n"))
    pieces = split_body(art.body, budget)
    out = []
    for j, body in enumerate(pieces, 1):
        suffix = base_suffix + (extra if j == len(pieces) else "")
        out.append(f"{intro}〔{j}/{len(pieces)}〕\n\n{body}{suffix}")
    return out


def select_for_limit(name, day, articles, wanted, limit=1100, links=False, max_messages=None):
    """按单次消息条数上限筛选完整篇目，绝不截断单篇正文。"""
    if not articles or not max_messages:
        return list(articles), False
    chosen = []
    used = 0
    for art in articles:
        needed = len(
            _format_article(name, day, 1, len(articles), art, wanted, limit, links, more_hint=True)
        )
        if used + needed <= max_messages:
            chosen.append(art)
            used += needed
    if not chosen:
        # 极端情况：所有候选单篇都超出上限，仍完整保留篇幅最短的一篇，不截半篇。
        shortest = min(articles, key=lambda a: len(a.body))
        return [shortest], len(articles) > 1
    return chosen, len(chosen) < len(articles)


def messages(name, day, articles, wanted, limit=1100, links=False, max_messages=None):
    kept, trimmed = select_for_limit(
        name, day, articles, wanted, limit, links, max_messages
    )
    result = []
    count = len(kept)
    for i, art in enumerate(kept, 1):
        result.extend(
            _format_article(
                name, day, i, count, art, wanted, limit, links, more_hint=trimmed
            )
        )
    return result


class Reader:
    def __init__(self, feed):
        self.feed = feed
        self.session = feed.session
        self.cache = {}
        self.lock = asyncio.Lock()

    async def get(self, url):
        parts = urlsplit(url)
        host = parts.hostname
        if host not in ("news.cctv.com", "search.cctv.com"):
            raise FeedError("不支持的文字稿来源")
        if parts.scheme == "http":
            url = "https://" + url[len("http://") :]
        if url in self.cache and self.cache[url][0] > time.monotonic():
            return self.cache[url][1]
        try:
            async with self.session.get(url, allow_redirects=False) as resp:
                if resp.status != 200:
                    raise FeedError(f"文字稿 HTTP {resp.status}")
                # content.read(n) 在 chunked 下可能只返回当前已到达的部分数据，
                # 导致 JSONP/HTML 被截断；逐块读完并保留 2MB 上限保护。
                buffer = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buffer.extend(chunk)
                    if len(buffer) > 2_000_000:
                        raise FeedError("文字稿页面过大")
                raw = bytes(buffer)
                value = raw.decode("utf8")
        except (aiohttp.ClientError, TimeoutError, UnicodeError) as exc:
            raise FeedError("央视文字稿暂不可用") from exc
        self.cache = {k: v for k, v in self.cache.items() if v[0] > time.monotonic()}
        if len(self.cache) >= 80:
            self.cache.pop(next(iter(self.cache)))
        self.cache[url] = (time.monotonic() + 120, value)
        return value

    async def index(self, day):
        result = []
        for p in range(1, 8):
            raw = await self.get(INDEX.format(page=p))
            try:
                rows = json.loads(raw[raw.index("(") + 1 : raw.rindex(")")])["data"][
                    "list"
                ]
            except (ValueError, KeyError, TypeError) as exc:
                raise FeedError("央视文字稿索引异常") from exc
            if not isinstance(rows, list):
                raise FeedError("央视文字稿索引异常")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                url = str(row.get("url", ""))
                m = ARTICLE.fullmatch(url)
                if (
                    m
                    and day - timedelta(days=1)
                    <= date.fromisoformat(m[1].replace("/", "-"))
                    <= day
                ):
                    result.append(row)
            stamps = [
                d
                for r in rows
                if isinstance(r, dict)
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d := str(r.get("focus_date", ""))[:10])
            ]
            if not rows or (
                stamps and min(stamps) < (day - timedelta(days=1)).isoformat()
            ):
                break
        return result

    async def pool(self, name, day, now, slot=""):
        sources = DIGESTS[name][1] if name in DIGESTS else ((name, slot),)
        clips = []
        for program, at in sources:
            if program not in PROGRAMS:
                continue
            p = PROGRAMS[program]
            rows = await self.feed.rows(p.column, day, 2)
            episode = select_episode(rows, day, now, at) if at else None
            if at and not episode:
                continue
            begin = start(episode) if episode else None
            end = begin + timedelta(hours=1) if begin else None
            for row in rows:
                when = start(row)
                if (
                    str(row.get("mode")) != "1"
                    or not when
                    or when.date() != day
                    or when > now
                ):
                    continue
                if begin and not begin <= when < end:
                    continue
                name_ = title(row.get("title"))
                if not name_ or ROUNDUP.search(name_) or INCOMPLETE.match(name_):
                    continue
                clips.append(row)
        return clips

    async def choose(self, name, day, now, count, seed, exclude=(), slot=""):
        # 同时请求会合并缓存，正文选稿串行避免同一实例反复抓取大量页面。
        async with self.lock:
            clips = list(await self.pool(name, day, now, slot))
            if not clips:
                return []
            rows = await self.index(day)
            rng = random.Random(hashlib.sha256(seed.encode()).digest())
            rng.shuffle(clips)
            candidates = []
            seen = set(exclude)
            matched_clips = set()
            for clip in clips:
                cid = identity(clip["title"])
                if cid in seen:
                    continue
                matches = [
                    row
                    for row in rows
                    if same_title(clip["title"], row.get("title", ""))
                ]
                for row in matches:
                    if row["url"] not in seen:
                        candidates.append((clip, row["url"]))
                        seen.add(row["url"])
                        matched_clips.add(cid)
            # 较早日期或搜索索引未覆盖的条目，最多额外查询 6 个未命中的标题。
            search_failures = 0
            if len(candidates) < count:
                unmatched = [
                    clip
                    for clip in clips
                    if (cid := identity(clip["title"])) not in seen
                    and cid not in matched_clips
                ]
                for clip in unmatched[:6]:
                    try:
                        raw = await self.get(
                            SEARCH
                            + urlencode(
                                {
                                    "qtext": title(clip["title"]),
                                    "type": "web",
                                    "sort": "date",
                                }
                            )
                        )
                    except FeedError:
                        search_failures += 1
                        continue
                    for url in dict.fromkeys(
                        html.unescape(m[0]) for m in ARTICLE.finditer(raw)
                    ):
                        daypath = ARTICLE.fullmatch(url)[1].replace("/", "-")
                        if (
                            not (day - timedelta(days=1)).isoformat()
                            <= daypath
                            <= day.isoformat()
                        ):
                            continue
                        if url not in seen:
                            candidates.append((clip, url))
                            seen.add(url)
            rng.shuffle(candidates)
            chosen = []
            used = list(exclude)
            failures = search_failures
            for clip, url in candidates[:24]:
                if identity(clip["title"]) in used:
                    continue
                try:
                    raw = await self.get(url)
                except FeedError:
                    failures += 1
                    continue
                article = extract(raw, url)
                if (
                    not article
                    or not same_title(clip["title"], article.heading)
                    or not usable(article)
                ):
                    continue
                if any(same_title(article.heading, key) for key in used):
                    continue
                if clip.get("guid") and clip["guid"] in raw:
                    article.marker = "同视频配套正文（非逐字字幕）"
                chosen.append(article)
                used.extend((article.heading, identity(clip["title"]), url))
                if len(chosen) >= count:
                    break
            if not chosen and failures:
                raise FeedError("候选正文暂不可用")
            return chosen
