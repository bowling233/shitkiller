from shitkiller.formatter import SourceItem, format_verdict, sanitize_for_qq


def test_sanitize_markdown_and_full_urls_preserves_path():
    text = "详情见 [路透社报道](https://www.reuters.com/world/china-2026) 以及 https://example.org/a/b?x=1。"
    out = sanitize_for_qq(text)
    assert "http://" not in out
    assert "https://" not in out
    assert "路透社报道" in out
    assert "example·org/a/b?x=1" in out


def test_sanitize_www_and_bare_domains_preserves_path_and_numbers():
    text = "参见 www.bbc.com/news 和 zh.wikipedia.org/wiki/AI，版本 v2.5 与圆周率 3.14 保持不变。"
    out = sanitize_for_qq(text)
    assert "www·bbc·com/news" in out
    assert "zh·wikipedia·org/wiki/AI" in out
    assert "v2.5" in out
    assert "3.14" in out


def test_format_verdict_outputs_title_and_url_and_optional_sanitize():
    sources = [
        SourceItem(title="BBC 报道标题", domain="bbc.com", url="https://www.bbc.com/news/1"),
        SourceItem(title="BBC 报道标题", domain="bbc.com", url="https://www.bbc.com/news/1"),
        SourceItem(title="reuters.com", domain="reuters.com", url="https://www.reuters.com/world/2"),
        SourceItem(title="AP News", domain="apnews.com", url="https://apnews.com/3"),
        SourceItem(title="Fourth", domain="fourth.com", url="https://fourth.com/4"),
        SourceItem(title="Fifth", domain="fifth.com", url="https://fifth.com/5"),
    ]
    raw_out = format_verdict("结论：❌ 不实\n简述：这是谣言。", sources)
    assert "参考信源：" in raw_out
    assert "1. BBC 报道标题\n   https://www.bbc.com/news/1" in raw_out
    assert "2. https://www.reuters.com/world/2" in raw_out
    assert "3. AP News\n   https://apnews.com/3" in raw_out
    assert "4. Fourth\n   https://fourth.com/4" in raw_out
    assert "Fifth" not in raw_out
    assert raw_out.count("BBC 报道标题") == 1

    safe_out = format_verdict("结论：❌ 不实\n简述：这是谣言。", sources, sanitize=True)
    assert "https://" not in safe_out
    assert "www·bbc·com/news/1" in safe_out
    assert "www·reuters·com/world/2" in safe_out

    long_out = format_verdict("很长" * 1000, max_len=50)
    assert len(long_out) == 50
    assert long_out.endswith("…")
