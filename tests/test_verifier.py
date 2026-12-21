import httpx

from shitkiller.verifier import (
    _clean_url,
    _extract_html_title,
    _resolve_source,
    _title_from_slug,
)


def test_clean_url_strips_tracking_only():
    cleaned = _clean_url("https://bbs.nga.cn/read.php?tid=48140158&utm_source=x&fbclid=abc#frag")
    assert cleaned == "https://bbs.nga.cn/read.php?tid=48140158"


def test_extract_html_title_prefers_og_title_and_rejects_bot_walls():
    html_og = '<html><head><title>Fallback</title><meta property="og:title" content="真实新闻标题 &amp; 调查" /></head></html>'
    assert _extract_html_title(html_og) == "真实新闻标题 & 调查"

    html_title = "<html><head><title>  官方辟谣公告 - 某网站 </title></head></html>"
    assert _extract_html_title(html_title) == "官方辟谣公告 - 某网站"

    assert _extract_html_title("<html><title>Just a moment...</title></html>") == ""
    assert _extract_html_title("<html><title>Reddit - Dive into anything</title></html>") == ""


def test_title_from_slug():
    reddit_url = "https://www.reddit.com/r/SilverPalaceOfficial/comments/1you0qb/hate_campaign_people_accusing_silver_palace_of/"
    assert _title_from_slug(reddit_url) == "r/SilverPalaceOfficial: hate campaign people accusing silver palace of"

    news_url = "https://m.dailyhunt.in/news/india/english/silver+palace+under+fire+over+alleged+ai-newsid-n737265243"
    assert _title_from_slug(news_url) == "silver palace under fire over alleged ai"

    assert _title_from_slug("https://bbs.nga.cn/read.php?tid=48140158") == ""


async def test_resolve_source_follows_redirect_and_fetches_title():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "vertexaisearch.cloud.google.com":
            return httpx.Response(
                302,
                headers={"location": "https://example.org/news/fact-check-article?utm_source=google&id=99"},
            )
        if request.url.host == "example.org":
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text='<html><head><title>Fact Check: Rumor Debunked</title></head></html>',
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        item = await _resolve_source(
            http,
            raw_title="example.org",
            raw_uri="https://vertexaisearch.cloud.google.com/grounding-api-redirect/ABC",
        )
    assert item.title == "Fact Check: Rumor Debunked"
    assert item.domain == "example.org"
    assert item.url == "https://example.org/news/fact-check-article?id=99"


async def test_resolve_source_falls_back_to_slug_on_403():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "vertexaisearch.cloud.google.com":
            return httpx.Response(
                302,
                headers={
                    "location": "https://www.reddit.com/r/SilverPalaceOfficial/comments/1you0qb/clearing_up_the_fake_leak/"
                },
            )
        return httpx.Response(403, text="Forbidden")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        item = await _resolve_source(
            http,
            raw_title="reddit.com",
            raw_uri="https://vertexaisearch.cloud.google.com/grounding-api-redirect/DEF",
        )
    assert item.title == "r/SilverPalaceOfficial: clearing up the fake leak"
    assert item.domain == "reddit.com"
    assert item.url == "https://www.reddit.com/r/SilverPalaceOfficial/comments/1you0qb/clearing_up_the_fake_leak/"
