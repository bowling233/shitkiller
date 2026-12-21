from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class SourceItem:
    title: str
    domain: str = ""
    url: str = ""


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_FULL_URL_RE = re.compile(r"https?://([^\s/)\]>\"'，。；：、]+)((?:/[^\s)\]>\"'，。；：、]*)?)")
_WWW_URL_RE = re.compile(
    r"\b(www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+)((?:/[^\s)\]>\"'，。；：、]*)?)"
)
# Matches bare domains like reuters.com, zh.wikipedia.org/wiki/Foo, bbc.co.uk.
# Requires alpha-only TLD (2-10 chars) and negative lookbehind so version numbers / decimals stay untouched.
_BARE_DOMAIN_RE = re.compile(
    r"(?<![a-zA-Z0-9_@/.])((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,10})((?:/[^\s)\]>\"'，。；：、]*)?)(?![a-zA-Z0-9_])"
)


def defang_host(host: str) -> str:
    return host.replace(".", "·")


def extract_domain(url: str) -> str:
    if not url:
        return ""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def sanitize_for_qq(text: str) -> str:
    """Defang URL hosts while preserving full paths/queries to bypass QQ 304003 (URL_NOT_ALLOWED)."""
    if not text:
        return ""

    # 1. Markdown links [label](https://...) -> label
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text)
    # 2. Full URLs https://host/path?q=1 -> host·tld/path?q=1
    text = _FULL_URL_RE.sub(lambda m: f"{defang_host(m.group(1))}{m.group(2)}", text)
    # 3. www.example.com/path -> www·example·com/path
    text = _WWW_URL_RE.sub(lambda m: f"{defang_host(m.group(1))}{m.group(2)}", text)
    # 4. Bare domains example.com/path -> example·com/path
    text = _BARE_DOMAIN_RE.sub(lambda m: f"{defang_host(m.group(1))}{m.group(2)}", text)
    return text


def format_verdict(
    model_text: str,
    sources: list[SourceItem] | None = None,
    max_len: int = 1500,
    sanitize: bool = False,
) -> str:
    body = re.sub(r"\n{3,}", "\n\n", model_text.strip())
    if not body:
        body = "❓ 暂未生成有效核查结论，请稍后重试。"

    if sources:
        deduped: list[str] = []
        seen: set[str] = set()
        for src in sources:
            title = src.title.strip()
            domain = src.domain.strip()
            url = src.url.strip()
            if not title and not domain and not url:
                continue
            key = (url or title or domain).lower()
            if key in seen:
                continue
            seen.add(key)

            idx = len(deduped) + 1
            title_is_domain = not title or (
                bool(domain)
                and title.lower() in (domain.lower(), f"www.{domain.lower()}")
            )
            if not title_is_domain and url:
                label = f"{idx}. {title}\n   {url}"
            elif url:
                label = f"{idx}. {url}"
            else:
                label = f"{idx}. {title or defang_host(domain)}"
            deduped.append(label)
            if len(deduped) >= 4:
                break

        if deduped and "参考信源" not in body:
            source_lines = "\n".join(deduped)
            body = f"{body}\n\n参考信源：\n{source_lines}"

    if sanitize:
        body = sanitize_for_qq(body)
    if len(body) > max_len:
        body = body[: max_len - 1].rstrip() + "…"
    return body
