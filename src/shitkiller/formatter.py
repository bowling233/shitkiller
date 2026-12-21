from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class SourceItem:
    title: str
    domain: str = ""


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_FULL_URL_RE = re.compile(r"https?://([^\s/)\]>\"'，。；：、]+)(?:/[^\s)\]>\"'，。；：、]*)?")
_WWW_URL_RE = re.compile(r"\b(www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+)(?:/[^\s)\]>\"'，。；：、]*)?")
# Matches bare domains like reuters.com, zh.wikipedia.org/wiki/Foo, bbc.co.uk.
# Requires alpha-only TLD (2-10 chars) and negative lookbehind so version numbers / decimals stay untouched.
_BARE_DOMAIN_RE = re.compile(
    r"(?<![a-zA-Z0-9_@/.])((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,10})(?:/[^\s)\]>\"'，。；：、]*)?(?![a-zA-Z0-9_])"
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
    """Strip/defang URLs and bare domains to avoid QQ error 304003 (URL_NOT_ALLOWED)."""
    if not text:
        return ""

    # 1. Markdown links [label](https://...) -> label
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text)
    # 2. Full URLs https://host/path -> host with dot replaced
    text = _FULL_URL_RE.sub(lambda m: defang_host(m.group(1)), text)
    # 3. www.example.com/path -> www·example·com
    text = _WWW_URL_RE.sub(lambda m: defang_host(m.group(1)), text)
    # 4. Bare domains example.com/path -> example·com
    text = _BARE_DOMAIN_RE.sub(lambda m: defang_host(m.group(1)), text)
    return text


def format_verdict(
    model_text: str,
    sources: list[SourceItem] | None = None,
    max_len: int = 1200,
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
            if not title and not domain:
                continue
            key = (title or domain).lower()
            if key in seen:
                continue
            seen.add(key)
            if title and domain and domain.lower() not in title.lower():
                label = f"{title} ({defang_host(domain)})"
            elif title:
                label = title
            else:
                label = defang_host(domain)
            deduped.append(label)
            if len(deduped) >= 3:
                break

        if deduped and "参考信源" not in body:
            source_lines = "\n".join(f"- {item}" for item in deduped)
            body = f"{body}\n\n参考信源：\n{source_lines}"

    body = sanitize_for_qq(body)
    if len(body) > max_len:
        body = body[: max_len - 1].rstrip() + "…"
    return body
