from shitkiller.formatter import SourceItem, format_verdict, sanitize_for_qq


def test_sanitize_markdown_and_full_urls():
    text = "详情见 [路透社报道](https://www.reuters.com/world/china-2026) 以及 https://example.org/a/b?x=1。"
    out = sanitize_for_qq(text)
    assert "http://" not in out
    assert "https://" not in out
    assert "路透社报道" in out
    assert "example·org" in out


def test_sanitize_www_and_bare_domains_preserves_numbers():
    text = "参见 www.bbc.com/news 和 zh.wikipedia.org/wiki/AI，版本 v2.5 与圆周率 3.14 保持不变。"
    out = sanitize_for_qq(text)
    assert "www·bbc·com" in out
    assert "zh·wikipedia·org" in out
    assert "v2.5" in out
    assert "3.14" in out


def test_format_verdict_appends_deduped_sources_and_truncates():
    sources = [
        SourceItem(title="BBC News", domain="bbc.com"),
        SourceItem(title="BBC News", domain="bbc.com"),
        SourceItem(title="Reuters", domain="reuters.com"),
        SourceItem(title="AP News", domain="apnews.com"),
        SourceItem(title="Fourth", domain="fourth.com"),
    ]
    out = format_verdict("结论：❌ 不实\n简述：这是谣言，原文见 https://rumor.example.com/1。", sources)
    assert "https://" not in out
    assert "参考信源：" in out
    assert "BBC News (bbc·com)" in out
    assert "Reuters (reuters·com)" in out
    assert "AP News (apnews·com)" in out
    assert "Fourth" not in out
    assert out.count("BBC News") == 1

    long_out = format_verdict("很长" * 1000, max_len=50)
    assert len(long_out) == 50
    assert long_out.endswith("…")
