from start import _rewrite_html


def test_publish_html_rewrites_root_paths_without_home_shell():
    html = (
        "<html><head><link rel=\"stylesheet\" href=\"/static/style.css\"></head>"
        "<body><a href=\"/prompts\">提示词库</a>"
        "<form action=\"/collect\"></form>"
        "<img src=\"/static/logo.png\"></body></html>"
    )
    rewritten = _rewrite_html(html.encode("utf-8"), "/s/prompt-platform").decode("utf-8")

    assert 'href="/s/prompt-platform/static/style.css"' in rewritten
    assert 'href="/s/prompt-platform/prompts"' in rewritten
    assert 'action="/s/prompt-platform/collect"' in rewritten
    assert 'src="/s/prompt-platform/static/logo.png"' in rewritten
    assert "data-service-viewer" not in rewritten
    assert "返回首页" not in rewritten
    assert "viewer-rail" not in rewritten
    assert "<iframe" not in rewritten
