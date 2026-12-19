import io
import tarfile
import threading

import httpx
import pytest

from app import collection as c


@pytest.fixture(autouse=True)
def _no_sleep_and_clean_robots(monkeypatch):
    monkeypatch.setattr(c, "_sleep_before_retry", lambda attempt: None)
    c._robots_cache.clear()
    c._robots_failures.clear()
    yield
    c._robots_cache.clear()
    c._robots_failures.clear()


def _reset():
    return httpx.ConnectError("[Errno 104] Connection reset by peer")


MD = "---\ntitle: 示例{n}\n---\n\n## Prompt\n\n~~~text\n请根据用户给出的主题写一段完整的说明文字，编号 {n}。\n~~~\n".replace("~~~", "\x60\x60\x60")


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_bytes(self):
        yield self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=httpx.Response(self.status_code))


class FakeClient:
    """按地址前缀决定行为的假客户端。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.lock = threading.Lock()

    def stream(self, method, url, headers=None):
        with self.lock:
            self.calls.append(url)
        for prefix, result in self.routes:
            if url.startswith(prefix):
                if callable(result):
                    result = result(url)
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError("unexpected url " + url)

    def close(self):
        pass


@pytest.fixture()
def public_dns(monkeypatch):
    monkeypatch.setattr(c, "resolve_public_ip", lambda host: "93.184.216.34")


def test_connection_reset_is_retried(public_dns):
    attempts = {"n": 0}

    def handler(url):
        attempts["n"] += 1
        if attempts["n"] < 3:
            return _reset()
        return FakeResponse(200, b"ok")

    client = FakeClient([("https://example.com/robots.txt", FakeResponse(404)), ("https://example.com/", handler)])
    assert c.fetch_text("https://example.com/a.csv", client) == "ok"
    assert attempts["n"] == 3


def test_private_address_is_not_retried(monkeypatch):
    calls = {"n": 0}
    real = c.validate_source_url

    def counting(url):
        calls["n"] += 1
        return real(url)

    monkeypatch.setattr(c, "validate_source_url", counting)
    with pytest.raises(ValueError):
        c.fetch_text("https://127.0.0.1/a.csv", FakeClient([]))
    assert calls["n"] == 1


def test_robots_network_failure_is_not_repeated_for_every_file(public_dns):
    client = FakeClient([("https://raw.githubusercontent.com/robots.txt", _reset())])
    for i in range(20):
        allowed, reason = c._robots_allowed("https://raw.githubusercontent.com/o/r/main/%d.md" % i, client)
        assert not allowed
        assert "Connection reset" in reason
    robots_calls = [u for u in client.calls if u.endswith("robots.txt")]
    assert len(robots_calls) == c.RETRY_ATTEMPTS


def test_robots_recovers_after_transient_failure(public_dns):
    state = {"n": 0}

    def robots(url):
        state["n"] += 1
        return _reset() if state["n"] <= c.RETRY_ATTEMPTS else FakeResponse(404)

    client = FakeClient([("https://raw.githubusercontent.com/robots.txt", robots)])
    assert not c._robots_allowed("https://raw.githubusercontent.com/a", client)[0]
    c._robots_failures["https://raw.githubusercontent.com"] = (0.0, "过期")
    assert c._robots_allowed("https://raw.githubusercontent.com/a", client)[0]


def test_robots_disallow_is_still_enforced(public_dns):
    client = FakeClient([("https://example.com/robots.txt", FakeResponse(200, b"User-agent: *\nDisallow: /\n"))])
    with pytest.raises(RuntimeError, match="禁止"):
        c.fetch_text("https://example.com/a.csv", client)


def _patch_clients(monkeypatch):
    monkeypatch.setattr(c, "_new_client", lambda accept=None, timeout=0: FakeClient([]))


def test_single_file_source_falls_back_to_github_api(monkeypatch):
    _patch_clients(monkeypatch)

    def fake_fetch(url, client=None):
        raise _reset()

    def fake_bytes(url, client=None, limit=0):
        if url.startswith("https://api.github.com/"):
            return "act,prompt\n翻译,请翻译下面的句子。\n".encode()
        raise _reset()

    monkeypatch.setattr(c, "fetch_text", fake_fetch)
    monkeypatch.setattr(c, "fetch_bytes", fake_bytes)
    text, used = c.fetch_source_text("https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv")
    assert "翻译" in text
    assert used.startswith("https://api.github.com/repos/f/awesome-chatgpt-prompts/contents/prompts.csv")


def test_single_file_source_uses_hf_mirror_when_api_also_fails(monkeypatch):
    _patch_clients(monkeypatch)
    monkeypatch.setattr(c, "fetch_text", lambda url, client=None: (_ for _ in ()).throw(_reset()))

    def fake_bytes(url, client=None, limit=0):
        if "huggingface.co" in url:
            return "act,prompt\n导游,请推荐博物馆。\n".encode()
        raise _reset()

    monkeypatch.setattr(c, "fetch_bytes", fake_bytes)
    text, used = c.fetch_source_text("https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv")
    assert used == c.HF_PROMPTS_MIRROR
    assert "导游" in text


def test_fallback_does_not_bypass_robots_disallow(monkeypatch):
    def fake_fetch(url, client=None):
        raise RuntimeError("robots.txt 禁止访问该地址")

    monkeypatch.setattr(c, "fetch_text", fake_fetch)
    with pytest.raises(RuntimeError, match="禁止"):
        c.fetch_source_text("https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv")


def _tree(paths):
    import json

    return json.dumps({"tree": [{"path": p, "type": "blob"} for p in paths], "truncated": False})


def _setup_repo(monkeypatch, paths, raw_fail, archive=None, api=None):
    _patch_clients(monkeypatch)

    def fake_fetch(url, client=None):
        if "/git/trees/" in url:
            return _tree(paths)
        if url.startswith("https://raw.githubusercontent.com/"):
            path = url.split("/main/", 1)[1]
            if raw_fail(path):
                raise RuntimeError("读取 robots.txt 失败：[Errno 104] Connection reset by peer")
            return MD.format(n=paths.index(path))
        raise AssertionError(url)

    monkeypatch.setattr(c, "fetch_text", fake_fetch)
    monkeypatch.setattr(c, "_github_api_file", api or (lambda *a: (_ for _ in ()).throw(_reset())))
    monkeypatch.setattr(c, "_archive_markdown_files", archive or (lambda *a: ({}, "压缩包不可用")))


def test_markdown_repo_uses_archive_when_raw_is_reset(monkeypatch):
    paths = ["prompts/p%d.md" % i for i in range(30)]
    archive_calls = []

    def archive(owner, repo, branch, wanted):
        archive_calls.append(len(wanted))
        return {p: MD.format(n=paths.index(p)) for p in wanted}, ""

    _setup_repo(monkeypatch, paths, raw_fail=lambda p: True, archive=archive)
    notes = []
    items = c.load_github_markdown_prompts("https://github.com/o/r", notes)
    assert len(items) == 30
    assert archive_calls == [30]
    assert any("codeload.github.com" in n for n in notes)


def test_markdown_repo_keeps_partial_results(monkeypatch):
    paths = ["prompts/p%d.md" % i for i in range(30)]

    def archive(owner, repo, branch, wanted):
        got = sorted(wanted)[:5]
        return {p: MD.format(n=paths.index(p)) for p in got}, ""

    _setup_repo(monkeypatch, paths, raw_fail=lambda p: paths.index(p) >= 10, archive=archive)
    notes = []
    items = c.load_github_markdown_prompts("https://github.com/o/r", notes)
    assert len(items) == 15
    assert any("仍有 15 个" in n for n in notes)


def test_markdown_repo_fails_when_nothing_can_be_downloaded(monkeypatch):
    paths = ["prompts/p%d.md" % i for i in range(30)]
    _setup_repo(monkeypatch, paths, raw_fail=lambda p: True)
    with pytest.raises(RuntimeError, match="下载失败"):
        c.load_github_markdown_prompts("https://github.com/o/r", [])


def test_markdown_repo_small_gap_uses_github_api(monkeypatch):
    paths = ["prompts/p%d.md" % i for i in range(30)]
    api_calls = []

    def api(owner, repo, branch, path):
        api_calls.append(path)
        return MD.format(n=paths.index(path))

    def archive(*a):
        raise AssertionError("缺得少时不应下载压缩包")

    _setup_repo(monkeypatch, paths, raw_fail=lambda p: paths.index(p) >= 27, archive=archive, api=api)
    items = c.load_github_markdown_prompts("https://github.com/o/r", [])
    assert len(items) == 30
    assert len(api_calls) == 3


def test_markdown_repo_does_not_fetch_blocked_files_elsewhere(monkeypatch):
    paths = ["prompts/p%d.md" % i for i in range(30)]
    _patch_clients(monkeypatch)

    def fake_fetch(url, client=None):
        if "/git/trees/" in url:
            return _tree(paths)
        raise RuntimeError("robots.txt 禁止访问该地址")

    monkeypatch.setattr(c, "fetch_text", fake_fetch)

    def archive(*a):
        raise AssertionError("被 robots 禁止的文件不应改走压缩包")

    monkeypatch.setattr(c, "_archive_markdown_files", archive)
    with pytest.raises(RuntimeError):
        c.load_github_markdown_prompts("https://github.com/o/r", [])


def test_archive_reader_extracts_only_wanted_markdown():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in [
            ("r-main/prompts/a.md", MD.format(n=1).encode()),
            ("r-main/imgs/a.png", b"PNG" + b"0" * 1000),
            ("r-main/prompts/b.md", MD.format(n=2).encode()),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    data = buf.getvalue()

    class R:
        def iter_bytes(self):
            for i in range(0, len(data), 7):
                yield data[i : i + 7]

    found = c._read_archive_members(R(), {"prompts/a.md", "prompts/b.md"})
    assert sorted(found) == ["prompts/a.md", "prompts/b.md"]


def test_collection_logs_fallback_note(db_path, monkeypatch):
    from app import db

    db.execute("UPDATE sources SET enabled = 0")
    db.execute("DELETE FROM sources WHERE url = 'https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv'")
    db.execute(
        "INSERT INTO sources (name, url, source_type, license_note, enabled, quality, created_at) VALUES ('英文', 'https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv', 'csv', 'CC0', 1, 0.9, '2026-01-01T00:00:00+00:00')"
    )
    monkeypatch.setattr(
        c, "fetch_source_text", lambda url: ("act,prompt\n厨师,请给出一道家常菜做法。\n", c.HF_PROMPTS_MIRROR)
    )
    run = c.run_collection("manual")
    assert run["failed_sources"] == 0
    assert run["added"] == 1
    assert "备用地址" in run["log_text"]
