from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from shitkiller.formatter import SourceItem, extract_domain

logger = logging.getLogger(__name__)

_REDIRECT_DOMAINS = (
    "vertexaisearch.cloud.google.com",
    "grounding-api-redirect",
)

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "spm",
    "vd_source",
    "ref_src",
    "ref_url",
    "share_id",
}

_OG_TITLE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']|'
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:title["\']',
    re.IGNORECASE,
)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_BLOCKED_EXACT_TITLES = {
    "reddit",
    "youtube",
    "x",
    "twitter",
    "facebook",
    "instagram",
    "知乎",
    "哔哩哔哩",
    "bilibili",
    "nga",
    "登录",
    "login",
}
_BLOCKED_TITLE_SUBSTRINGS = (
    "just a moment",
    "attention required",
    "access denied",
    "403 forbidden",
    "404 not found",
    "reddit - dive into anything",
    "reddit - the heart of the internet",
    "verify you are human",
    "cloudflare",
    "安全验证",
    "请稍候",
)

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
_MAX_TITLE_BYTES = 64 * 1024

SYSTEM_PROMPT = """你是一个客观、严谨、信息密度高的中文群聊事实核查助手（类似 @Grok is that true?）。

核查方法：
1. 必须使用 Google Search 进行多角度交叉查证（通常执行 2-3 次不同角度的搜索）：
   - 核实事件本身、原始发布账号/信源的规模与可信度，以及内容中的具体技术/逻辑破绽；
   - 追查后续进展与反转（如原帖是否已删除或道歉、当事方/官方是否辟谣或保持沉默）；
   - 涉及海外事件、外网爆料、游戏/科技圈新闻时，优先补充英文关键词检索一手讨论与报道。
2. 信源优先级：官方通报/一手公告 > 权威主流媒体 > 一手社区/专业拆解（如 Reddit、GitHub、技术分析）；避免仅依赖二手内容聚合站或营销号下结论。

输出要求：
1. 控制在 400-550 字以内，条理清晰、适合 QQ 群阅读。
2. 绝对不要输出任何原始网址链接（不要写 http://、https://、www.），引用来源时只写机构/媒体/社区名与标题或年份。
3. 严禁使用「缺乏证据」「多方证实为假」「错误百出」等空洞套话敷衍——每条依据都必须给出具体可核验的事实细节（如具体时间、账号名/规模、具体拼写或逻辑破绽、当事方回应或删帖道歉经过）。
4. 严格按以下结构输出：
结论：<从以下五选一>
- ✅ 属实
- 🟡 部分属实（点明哪部分属实、哪部分夸大或失实）
- ❌ 不实/谣言
- ❓ 存疑（暂无权威信源可证实或证伪）
- 💬 主观观点/段子（无法做事实核查）

简述：1-2 句话直接给出核心结论与最新进展。
依据：
1. 2-4 条具体事实依据（带时间、主体、核心细节与来源名称）

如果附带了图片或合并转发记录，请先仔细提取其中的关键文字、账号名、时间与截图细节，再逐项核查。"""


class GeminiNotConfiguredError(RuntimeError):
    """Raised when no Gemini API key is configured."""


class GeminiAuthOrQuotaError(RuntimeError):
    """Raised on authentication, permission, billing, or quota errors."""


class GeminiTransientError(RuntimeError):
    """Raised on temporary network, timeout, or upstream server errors."""


@dataclass(frozen=True)
class ImageInput:
    data: bytes
    mime_type: str


@dataclass(frozen=True)
class VerifyResult:
    text: str
    sources: list[SourceItem] = field(default_factory=list)
    search_queries: list[str] = field(default_factory=list)


def _is_auth_or_quota_error(exc: genai_errors.APIError) -> bool:
    code = getattr(exc, "code", None)
    if code in (401, 403, 429):
        return True
    msg = str(exc).lower()
    keywords = (
        "api_key_invalid",
        "api key not valid",
        "invalid api key",
        "permission_denied",
        "resource_exhausted",
        "quota",
        "billing",
        "unauthenticated",
    )
    return any(kw in msg for kw in keywords)


def _is_redirect_url(url: str) -> bool:
    domain = extract_domain(url)
    return any(rd in domain for rd in _REDIRECT_DOMAINS)


def _clean_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return url
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not any(k.lower().startswith(p) for p in _TRACKING_PARAM_PREFIXES)
        and k.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(filtered), ""))


def _looks_like_domain(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    return " " not in s and "\t" not in s and "/" not in s and "." in s


def _normalize_title(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", html.unescape(raw)).strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if lowered in _BLOCKED_EXACT_TITLES or any(bad in lowered for bad in _BLOCKED_TITLE_SUBSTRINGS):
        return ""
    if len(cleaned) > 120:
        cleaned = cleaned[:119].rstrip() + "…"
    return cleaned


def _extract_html_title(html_text: str) -> str:
    if not html_text:
        return ""
    match = _OG_TITLE_RE.search(html_text)
    if match:
        candidate = _normalize_title(match.group(1) or match.group(2) or "")
        if candidate:
            return candidate
    match = _HTML_TITLE_RE.search(html_text)
    if match:
        return _normalize_title(match.group(1))
    return ""


def _title_from_slug(url: str) -> str:
    if not url:
        return ""
    parsed = urlsplit(url)
    path = unquote(parsed.path or "").strip("/")
    if not path:
        return ""
    parts = [p for p in path.split("/") if p]

    # Reddit pattern: r/<sub >/comments/<id>/<slug>
    if "reddit.com" in (parsed.hostname or "").lower() and len(parts) >= 5 and parts[0] == "r" and parts[2] == "comments":
        sub = parts[1]
        slug = re.sub(r"[-_+]+", " ", parts[4]).strip()
        if slug:
            return _normalize_title(f"r/{sub}: {slug}")

    # Pick the longest descriptive slug segment (ignore pure numbers / hashes).
    best = ""
    for seg in reversed(parts):
        if seg.isdigit() or len(seg) < 12:
            continue
        if "-" in seg or "_" in seg or "+" in seg:
            candidate = re.sub(r"\.(html?|php|aspx?)$", "", seg, flags=re.IGNORECASE)
            candidate = re.sub(r"[-_+]+", " ", candidate).strip()
            candidate = re.sub(r"\s+newsid\s+[a-z0-9]+$", "", candidate, flags=re.IGNORECASE).strip()
            if len(candidate.split()) >= 3 and len(candidate) > len(best):
                best = candidate
    return _normalize_title(best) if best else ""


async def _resolve_source(http: httpx.AsyncClient, raw_title: str, raw_uri: str) -> SourceItem:
    final_url = raw_uri.strip()
    if final_url and _is_redirect_url(final_url):
        try:
            resp = await http.head(final_url, follow_redirects=False, timeout=4.0)
            loc = resp.headers.get("location", "").strip()
            if not loc and resp.status_code in (400, 403, 405, 501):
                async with http.stream("GET", final_url, follow_redirects=False, timeout=4.0) as get_resp:
                    loc = get_resp.headers.get("location", "").strip()
            if loc:
                final_url = loc
        except httpx.HTTPError as exc:
            logger.debug("Failed to resolve redirect URI: %s", exc)

    if final_url and not _is_redirect_url(final_url):
        final_url = _clean_url(final_url)
        domain = extract_domain(final_url)
    else:
        final_url = ""
        domain = ""

    title = raw_title.strip()
    if title and not _looks_like_domain(title):
        return SourceItem(title=title, domain=domain, url=final_url)

    if final_url and final_url.startswith(("http://", "https://")):
        fetched_title = ""
        try:
            async with http.stream(
                "GET",
                final_url,
                follow_redirects=True,
                timeout=3.5,
                headers={"User-Agent": _BROWSER_UA, "Accept": "text/html,application/xhtml+xml"},
            ) as page_resp:
                ctype = page_resp.headers.get("content-type", "").lower()
                if page_resp.status_code == 200 and ("html" in ctype or not ctype):
                    buf = bytearray()
                    async for chunk in page_resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) >= _MAX_TITLE_BYTES:
                            break
                    encoding = page_resp.encoding or "utf-8"
                    text = bytes(buf).decode(encoding, errors="ignore")
                    fetched_title = _extract_html_title(text)
        except httpx.HTTPError as exc:
            logger.debug("Failed to fetch title for %s: %s", final_url, exc)

        if fetched_title:
            return SourceItem(title=fetched_title, domain=domain, url=final_url)

        slug_title = _title_from_slug(final_url)
        if slug_title:
            return SourceItem(title=slug_title, domain=domain, url=final_url)

    return SourceItem(title=title or domain, domain=domain, url=final_url)


async def _resolve_grounding_sources(
    response: types.GenerateContentResponse,
    limit: int = 4,
) -> tuple[list[SourceItem], list[str]]:
    sources: list[SourceItem] = []
    queries: list[str] = []
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return sources, queries
    metadata = getattr(candidates[0], "grounding_metadata", None)
    if not metadata:
        return sources, queries

    raw_queries = getattr(metadata, "web_search_queries", None) or []
    queries = [str(q) for q in raw_queries if q]

    raw_items: list[tuple[str, str]] = []
    seen_uris: set[str] = set()
    chunks = getattr(metadata, "grounding_chunks", None) or []
    for chunk in chunks:
        web = getattr(chunk, "web", None)
        if not web:
            continue
        title = str(getattr(web, "title", "") or "").strip()
        uri = str(getattr(web, "uri", "") or "").strip()
        if not title and not uri:
            continue
        key = uri or title.lower()
        if key in seen_uris:
            continue
        seen_uris.add(key)
        raw_items.append((title, uri))
        if len(raw_items) >= limit:
            break

    if not raw_items:
        return sources, queries

    async with httpx.AsyncClient(timeout=4.0, follow_redirects=False) as http:
        tasks = [_resolve_source(http, title, uri) for title, uri in raw_items]
        try:
            resolved = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=6.0)
            for (raw_title, _), item in zip(raw_items, resolved):
                if isinstance(item, SourceItem):
                    sources.append(item)
                else:
                    sources.append(SourceItem(title=raw_title))
        except asyncio.TimeoutError:
            logger.warning("Timed out resolving grounding source titles/URLs")
            for raw_title, _ in raw_items:
                if raw_title:
                    sources.append(SourceItem(title=raw_title))

    return sources, queries


def _build_prompt(
    claim_text: str,
    user_question: str = "",
    context_lines: list[str] | None = None,
) -> str:
    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    parts = [f"当前时间：{now_str}"]
    if context_lines:
        parts.append("相关群聊上下文（仅供参考，帮助理解指代）：\n" + "\n".join(context_lines))
    if claim_text:
        parts.append(f"待核查内容：\n{claim_text}")
    else:
        parts.append("待核查内容：（见附带图片）")
    if user_question:
        parts.append(f"提问者补充：\n{user_question}")
    return "\n\n".join(parts)


class GeminiVerifier:
    def __init__(
        self,
        api_key: str | None,
        model: str = "gemini-3.5-flash-lite",
        thinking_level: str | None = "HIGH",
    ) -> None:
        self._api_key = api_key or None
        self.model = model
        self.thinking_level = thinking_level
        self._client: genai.Client | None = None
        if self._api_key:
            self._client = genai.Client(api_key=self._api_key)

    @property
    def configured(self) -> bool:
        return bool(self._api_key and self._client is not None)

    @property
    def masked_key(self) -> str:
        if not self._api_key:
            return "未配置"
        if len(self._api_key) <= 10:
            return "***"
        return f"{self._api_key[:4]}...{self._api_key[-4:]}"

    async def verify(
        self,
        claim_text: str,
        user_question: str = "",
        context_lines: list[str] | None = None,
        images: list[ImageInput] | None = None,
    ) -> VerifyResult:
        if not self._client:
            raise GeminiNotConfiguredError("Gemini API key is not configured")

        prompt = _build_prompt(claim_text, user_question=user_question, context_lines=context_lines)
        contents: list[object] = [prompt]
        if images:
            for img in images:
                contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

        thinking_config = (
            types.ThinkingConfig(thinking_level=self.thinking_level)
            if self.thinking_level
            else None
        )
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.2,
            thinking_config=thinking_config,
        )

        try:
            response = await asyncio.wait_for(
                self._client.aio.models.generate_content(
                    model=self.model,
                    contents=contents,
                    config=config,
                ),
                timeout=60.0,
            )
        except genai_errors.APIError as exc:
            if _is_auth_or_quota_error(exc):
                raise GeminiAuthOrQuotaError(
                    f"Gemini 鉴权或配额异常 ({getattr(exc, 'code', '?')}): {exc.message or exc}"
                ) from exc
            raise GeminiTransientError(
                f"Gemini 请求失败 ({getattr(exc, 'code', '?')}): {exc.message or exc}"
            ) from exc
        except asyncio.TimeoutError as exc:
            raise GeminiTransientError("Gemini 请求超时（60s）") from exc
        except Exception as exc:
            raise GeminiTransientError(f"Gemini 调用异常: {exc}") from exc

        text = (response.text or "").strip()
        sources, queries = await _resolve_grounding_sources(response)
        logger.info(
            "Gemini verify completed: model=%s thinking=%s queries=%d sources=%d",
            self.model,
            self.thinking_level or "default",
            len(queries),
            len(sources),
        )
        return VerifyResult(text=text, sources=sources, search_queries=queries)
