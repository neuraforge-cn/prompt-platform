"""从公开来源采集提示词。遵守 robots，失败只记日志并继续。"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import re
from pathlib import Path
import socket
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from app import db, library
from app.classify import classify_domain
from app.timeutil import utc_now_iso

USER_AGENT = "PromptLibraryBot/1.0 (daily prompt collection; respects robots.txt)"
MAX_BYTES = 20_000_000
MAX_ROBOTS_BYTES = 256_000
MAX_ITEMS = 4000
MAX_CONTENT = 100_000
TIMEOUT = 25.0

_run_lock = threading.Lock()
_robots_cache: dict[str, RobotFileParser | None] = {}


DEFAULT_SOURCES = [
    {
        "name": "Awesome ChatGPT Prompts（英文，CC0）",
        "url": "https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv",
        "source_type": "csv",
        "license_note": "CC0 1.0：提示词内容属于公共领域贡献。来源 https://github.com/f/awesome-chatgpt-prompts",
        "enabled": 1,
        "quality": 0.9,
    },
    {
        "name": "Awesome ChatGPT Prompts 中文译本（CC0）",
        "url": "https://raw.githubusercontent.com/CHENJIAMIAN/awesome-chatgpt-prompts-zh-CN/main/chatgpt_prompts-zh-CN.json",
        "source_type": "json",
        "license_note": "CC0 1.0：上游提示词的简体中文译本。来源 https://github.com/CHENJIAMIAN/awesome-chatgpt-prompts-zh-CN",
        "enabled": 1,
        "quality": 0.88,
    },
    {
        "name": "Hugging Face 镜像 prompts.chat（英文，CC0）",
        "url": "https://huggingface.co/datasets/fka/prompts.chat/resolve/main/prompts.csv",
        "source_type": "csv",
        "license_note": "CC0 1.0：awesome-chatgpt-prompts 的公开镜像。来源 https://huggingface.co/datasets/fka/prompts.chat",
        "enabled": 0,
        "quality": 0.82,
    },
    {
        "name": "Yao Open Prompts 中文合集",
        "url": "https://github.com/yaojingang/yao-open-prompts",
        "source_type": "github-md",
        "license_note": "CC BY 4.0：需署名出处。来源 https://github.com/yaojingang/yao-open-prompts",
        "enabled": 1,
        "quality": 0.70,
    },
    {
        "name": "GPTS Prompt Collection",
        "url": "https://github.com/B3o/GPTS-Prompt-Collection",
        "source_type": "github-md",
        "license_note": "MIT：保留版权声明。Copyright (c) 2024 B3o。来源 https://github.com/B3o/GPTS-Prompt-Collection",
        "enabled": 1,
        "quality": 0.60,
    },
]


def seed_sources() -> None:
    now = utc_now_iso()
    for source in DEFAULT_SOURCES:
        existing = db.query_one("SELECT id FROM sources WHERE url = ?", (source["url"],))
        if existing:
            continue
        db.insert(
            """
            INSERT INTO sources (name, url, source_type, license_note, enabled, quality, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source["name"],
                source["url"],
                source["source_type"],
                source["license_note"],
                source["enabled"],
                source["quality"],
                now,
            ),
        )


def list_sources() -> list[dict]:
    return db.query("SELECT * FROM sources ORDER BY id")


def set_source_enabled(source_id: int, enabled: bool) -> None:
    db.execute("UPDATE sources SET enabled = ? WHERE id = ?", (1 if enabled else 0, source_id))


def _ip_is_public(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def resolve_public_ip(hostname: str) -> str:
    """解析主机，并在连接前确认每一个地址都是公网地址。"""
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if not _ip_is_public(hostname):
            raise ValueError("来源地址不能指向内网或本机")
        return hostname
    try:
        infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"无法解析来源主机：{hostname}") from exc
    addresses = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise ValueError(f"无法解析来源主机：{hostname}")
    if any(not _ip_is_public(address) for address in addresses):
        raise ValueError("来源地址不能指向内网或本机")
    return addresses[0]


def validate_source_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        raise ValueError("来源地址必须是 https")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("来源地址无效")
    if parsed.port not in (None, 443):
        raise ValueError("来源地址只允许 https 默认端口")
    resolve_public_ip(parsed.hostname)
    return url.strip()


class _PinnedTransport(httpx.HTTPTransport):
    """连到刚才核对过的公网地址，避免解析结果在连接时被换成内网地址。"""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if not host:
            raise ValueError("来源地址无效")
        ip = resolve_public_ip(host)
        pinned_host = f"[{ip}]" if ":" in ip else ip
        headers = request.headers.copy()
        headers["host"] = host
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=pinned_host),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return super().handle_request(pinned)


def _read_limited(response: httpx.Response, limit: int) -> bytes:
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise RuntimeError("来源文件超过大小上限")
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > limit:
            raise RuntimeError("来源文件超过大小上限")
        chunks.append(chunk)
    return b"".join(chunks)


def add_source(name: str, url: str, source_type: str, license_note: str, quality: float = 0.7) -> int:
    name = name.strip()
    if not name:
        raise ValueError("来源名称不能为空")
    if source_type not in ("csv", "json", "github-md"):
        raise ValueError("来源类型只支持 csv、json 或 github-md")
    url = validate_source_url(url)
    if source_type == "github-md":
        parse_github_repo_url(url)
    if db.query_one("SELECT id FROM sources WHERE url = ?", (url,)):
        raise ValueError("该来源地址已存在")
    quality = max(0.1, min(1.0, float(quality)))
    return db.insert(
        """
        INSERT INTO sources (name, url, source_type, license_note, enabled, quality, created_at)
        VALUES (?, ?, ?, ?, 1, ?, ?)
        """,
        (name, url, source_type, license_note.strip() or "用户添加的公开来源，请自行确认许可", quality, utc_now_iso()),
    )


def _robots_allowed(url: str, client: httpx.Client) -> tuple[bool, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in _robots_cache:
        robots_url = origin + "/robots.txt"
        parser = RobotFileParser()
        try:
            with client.stream("GET", robots_url, headers={"User-Agent": USER_AGENT}) as response:
                if response.status_code == 404:
                    _robots_cache[origin] = None
                elif response.status_code >= 400:
                    return False, f"读取 robots.txt 失败（HTTP {response.status_code}），已跳过该来源"
                else:
                    text = _read_limited(response, MAX_ROBOTS_BYTES).decode("utf-8", errors="replace")
                    parser.parse(text.splitlines())
                    _robots_cache[origin] = parser
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            return False, f"读取 robots.txt 失败：{exc}"
    parser = _robots_cache.get(origin)
    if parser is None:
        return True, "该站点未提供 robots.txt，按允许访问处理"
    if parser.can_fetch(USER_AGENT, url):
        return True, "robots.txt 允许访问"
    return False, "robots.txt 禁止访问该地址"


def fetch_text(url: str, client: httpx.Client | None = None) -> str:
    validate_source_url(url)
    own = client is None
    client = client or httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
        transport=_PinnedTransport(),
    )
    try:
        current = url
        for _ in range(4):
            validate_source_url(current)
            allowed, reason = _robots_allowed(current, client)
            if not allowed:
                raise RuntimeError(reason)
            with client.stream("GET", current, headers={"User-Agent": USER_AGENT}) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise RuntimeError("重定向缺少 Location")
                    current = urljoin(current, location)
                    continue
                response.raise_for_status()
                content = _read_limited(response, MAX_BYTES)
                return content.decode("utf-8", errors="replace")
        raise RuntimeError("重定向次数过多")
    finally:
        if own:
            client.close()


def parse_csv(text: str) -> list[dict]:
    csv.field_size_limit(MAX_CONTENT * 2)
    reader = csv.DictReader(io.StringIO(text))
    items = []
    for row in reader:
        title = (row.get("act") or row.get("行动") or row.get("title") or row.get("name") or "").strip()
        content = (row.get("prompt") or row.get("提示") or row.get("content") or "").strip()
        if title and content:
            items.append({"title": title, "content": content, "tags": (row.get("tags") or "").strip()})
        if len(items) >= MAX_ITEMS:
            break
    return items


def parse_json(text: str) -> list[dict]:
    data = json.loads(text)
    if isinstance(data, dict):
        for key in ("prompts", "data", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise ValueError("JSON 来源需要是数组")
    items = []
    for row in data:
        if not isinstance(row, dict):
            continue
        if row.get("enable") is False:
            continue
        title = str(row.get("act") or row.get("title") or row.get("name") or row.get("cmd") or "").strip()
        content = str(row.get("prompt") or row.get("content") or row.get("value") or "").strip()
        tags = row.get("tags") or ""
        if isinstance(tags, list):
            tags = "，".join(str(tag) for tag in tags)
        if title and content:
            items.append({"title": title, "content": content, "tags": str(tags)})
        if len(items) >= MAX_ITEMS:
            break
    return items




_SKIP_MD_NAMES = {
    "readme.md",
    "readme.en.md",
    "contributing.md",
    "changelog.md",
    "catalog.md",
    "license.md",
}
_REPO_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
_FENCE_OPEN = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


def parse_github_repo_url(url: str) -> tuple[str, str]:
    parsed = urlparse(url.strip())
    if parsed.hostname not in ("github.com", "www.github.com"):
        raise ValueError("目录型来源需要是 GitHub 仓库地址")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        raise ValueError("GitHub 仓库地址不完整")
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not _REPO_PART.fullmatch(owner) or not _REPO_PART.fullmatch(repo):
        raise ValueError("GitHub 仓库地址无效")
    return owner, repo


def _split_front_matter(text: str) -> tuple[str, str]:
    if not text.startswith("---"):
        return "", text
    end = text.find("\n---", 3)
    if end < 0:
        return "", text
    return text[3:end], text[end + 4 :].lstrip("\n")


def _front_matter_value(meta: str, key: str) -> str:
    match = re.search(rf"^{re.escape(key)}:\s*(.*)$", meta, re.M)
    if not match:
        return ""
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def _fenced_blocks(text: str) -> list[str]:
    lines = text.splitlines()
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        match = _FENCE_OPEN.match(lines[index])
        if not match:
            index += 1
            continue
        fence = match.group(2)
        char = fence[0]
        length = len(fence)
        index += 1
        body: list[str] = []
        while index < len(lines):
            close = re.match(rf"^ {{0,3}}{re.escape(char)}{{{length},}}\s*$", lines[index])
            if close:
                index += 1
                break
            body.append(lines[index])
            index += 1
        block = "\n".join(body).strip()
        if block:
            blocks.append(block)
    return blocks



def _outer_fenced_content(text: str) -> str | None:
    """提示词正文里可能还有同样长度的代码围栏，取第一道围栏到最后一道围栏之间的内容。"""
    lines = text.splitlines()
    fences = [i for i, line in enumerate(lines) if _FENCE_OPEN.match(line)]
    if len(fences) < 2:
        return None
    nonempty = [i for i, line in enumerate(lines) if line.strip()]
    if not nonempty or nonempty[-1] != fences[-1]:
        return None
    content = "\n".join(lines[fences[0] + 1 : fences[-1]]).strip()
    return content or None


def _gpt_title(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^#{1,3}\s*GPT名称：\s*(.*)$", line.strip())
        if not match:
            continue
        title = match.group(1).strip()
        if index + 1 < len(lines):
            nxt = lines[index + 1].strip()
            if nxt and not nxt.startswith(("[", "#", "!", "`", "~")):
                title = f"{title} {nxt}".strip()
        return title
    return ""


def parse_markdown_prompt(path: str, text: str) -> dict | None:
    meta, body = _split_front_matter(text)
    title = _front_matter_value(meta, "title") or _gpt_title(text)
    if not title:
        heading = re.search(r"^#\s+(.+)$", body, re.M)
        if heading:
            title = heading.group(1).strip()
    if not title:
        title = Path(path).stem.strip()
    title = " ".join(title.split())
    tags = "，".join(
        part
        for part in (
            _front_matter_value(meta, "category"),
            _front_matter_value(meta, "subcategory"),
            _front_matter_value(meta, "tags"),
            Path(path).parts[0] if len(Path(path).parts) > 1 and Path(path).parts[0] not in ("prompts", "prompts-en") else "",
        )
        if part
    )
    prompt_section = body
    marker = re.search(r"^## Prompt\s*$", body, re.M)
    if marker:
        prompt_section = body[marker.end() :]
    content = _outer_fenced_content(prompt_section)
    if content is None:
        blocks = _fenced_blocks(prompt_section)
        if blocks:
            content = max(blocks, key=len)
        elif "GPT名称" in text and not marker:
            return None
        else:
            content = prompt_section.strip()
            content = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", content).strip()
    if not title or len(content) < 20 or len(content) > MAX_CONTENT:
        return None
    return {"title": title[:200], "content": content, "tags": tags}


def _safe_repo_path(path: str) -> bool:
    if not path or path.startswith("/"):
        return False
    parts = path.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _select_markdown_paths(paths: list[str]) -> list[str]:
    markdown = []
    for path in paths:
        if not _safe_repo_path(path) or not path.lower().endswith(".md"):
            continue
        name = path.rsplit("/", 1)[-1].lower()
        if name in _SKIP_MD_NAMES:
            continue
        markdown.append(path)
    chinese = [path for path in markdown if path.startswith("prompts/")]
    chosen = chinese or markdown
    return chosen[:MAX_ITEMS]


def _github_json(url: str, client: httpx.Client) -> dict:
    text = fetch_text(url, client)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise RuntimeError("GitHub 返回的目录不是对象")
    return data


def load_github_markdown_prompts(url: str) -> list[dict]:
    owner, repo = parse_github_repo_url(url)
    client = httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
        transport=_PinnedTransport(),
    )
    try:
        branch = "main"
        tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
        try:
            tree = _github_json(tree_url, client)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            branch = "master"
            tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
            tree = _github_json(tree_url, client)
        if tree.get("truncated"):
            raise RuntimeError("GitHub 目录过大，无法一次列出全部文件")
        entries = tree.get("tree") or []
        paths = [entry.get("path", "") for entry in entries if isinstance(entry, dict) and entry.get("type") == "blob"]
        selected = _select_markdown_paths(paths)
        if not selected:
            raise RuntimeError("仓库里没有可采集的 Markdown 提示词")

        def download(path: str) -> tuple[str, str]:
            encoded = "/".join(quote(part, safe="") for part in path.split("/"))
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{quote(branch, safe='')}/{encoded}"
            return path, fetch_text(raw_url, client)

        items: list[dict] = []
        failures = 0
        total_bytes = 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(download, path) for path in selected]
            for future in as_completed(futures):
                try:
                    path, text = future.result()
                except Exception:
                    failures += 1
                    continue
                total_bytes += len(text.encode("utf-8", errors="replace"))
                if total_bytes > MAX_BYTES:
                    raise RuntimeError("Markdown 提示词合计超过大小上限")
                item = parse_markdown_prompt(path, text)
                if item:
                    items.append(item)
                if len(items) >= MAX_ITEMS:
                    break
        if not items:
            raise RuntimeError("没有从 Markdown 中解析出提示词")
        if failures and failures > max(3, len(selected) // 10):
            raise RuntimeError(f"有 {failures} 个 Markdown 文件下载失败")
        items.sort(key=lambda item: item["title"])
        return items
    finally:
        client.close()


def parse_source(source_type: str, text: str) -> list[dict]:
    if source_type == "csv":
        return parse_csv(text)
    if source_type == "json":
        return parse_json(text)
    if source_type == "github-md":
        # 测试注入的抓取器仍返回单文件文本，按 csv 或 json 解析。
        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            return parse_json(text)
        return parse_csv(text)
    raise ValueError(f"不支持的来源类型：{source_type}")


def _item_url(source_url: str, title: str, content: str, title_count: int = 1) -> str:
    # 标题在同一来源中唯一时，用来源地址加标题定位，正文变化可以原地更新。
    # 标题重复时再带上正文摘要，避免不同提示词互相覆盖。
    key = library.content_hash(title)[:16]
    if title_count > 1:
        key = f"{key}-{library.content_hash(content)[:12]}"
    return f"{source_url}#{key}"


def ingest_items(source: dict, items: list[dict]) -> dict:
    added = updated = skipped = 0
    title_counts: dict[str, int] = {}
    for item in items:
        title_counts[item["title"][:200]] = title_counts.get(item["title"][:200], 0) + 1
    for item in items:
        title = item["title"][:200]
        content = item["content"].strip()
        if not content or len(content) > MAX_CONTENT:
            skipped += 1
            continue
        digest = library.content_hash(content)
        item_url = _item_url(source["url"], title, content, title_counts.get(title, 1))
        existing_url = library.find_by_source_url(item_url)
        if existing_url:
            if int(existing_url["user_modified"] or 0) == 1:
                skipped += 1
                continue
            if existing_url["content_hash"] == digest and existing_url["title"] == title:
                skipped += 1
                continue
            library.create_version(int(existing_url["id"]), title, content, "每日采集更新")
            db.execute(
                "UPDATE prompts SET user_modified = 0, source = ?, license_note = ?, source_quality = ? WHERE id = ?",
                (source["name"], source["license_note"], source["quality"], existing_url["id"]),
            )
            updated += 1
            continue
        if library.find_by_hash(digest):
            skipped += 1
            continue
        domain_name = classify_domain(title, content, item.get("tags") or "")
        domain = library.ensure_domain(domain_name)
        library.create_prompt(
            title,
            content,
            source=source["name"],
            source_url=item_url,
            license_note=source["license_note"],
            tags=item.get("tags") or domain_name,
            domain_id=int(domain["id"]),
            origin="collected",
            source_quality=float(source["quality"]),
            user_modified=0,
            note="采集入库",
        )
        added += 1
    return {"added": added, "updated": updated, "skipped": skipped}


def run_collection(trigger: str, fetcher=None) -> dict:
    if not _run_lock.acquire(blocking=False):
        return {"status": "busy", "message": "已有采集任务在运行"}
    started = utc_now_iso()
    run_id = db.insert(
        """
        INSERT INTO collection_runs (started_at, trigger, status, log_text)
        VALUES (?, ?, 'running', ?)
        """,
        (started, trigger, "采集开始\n"),
    )
    logs = ["采集开始"]
    added = updated = skipped = failed = 0
    try:
        sources = [row for row in list_sources() if int(row["enabled"]) == 1]
        if not sources:
            logs.append("没有启用的来源")
        fetch = fetcher or fetch_text
        for source in sources:
            logs.append(f"开始来源：{source['name']}")
            try:
                if source["source_type"] == "github-md" and fetcher is None:
                    items = load_github_markdown_prompts(source["url"])
                else:
                    text = fetch(source["url"])
                    items = parse_source(source["source_type"], text)
                result = ingest_items(source, items)
                added += result["added"]
                updated += result["updated"]
                skipped += result["skipped"]
                logs.append(
                    f"完成来源：{source['name']}，解析 {len(items)} 条，新增 {result['added']}，更新 {result['updated']}，跳过 {result['skipped']}"
                )
            except Exception as exc:  # 单个来源失败不能中断整次任务
                failed += 1
                logs.append(f"来源失败：{source['name']}：{exc}")
        status = "success" if failed == 0 else "partial"
        logs.append(f"采集结束：新增 {added}，更新 {updated}，跳过 {skipped}，失败来源 {failed}")
        db.execute(
            """
            UPDATE collection_runs
            SET finished_at = ?, status = ?, added = ?, updated = ?, skipped = ?, failed_sources = ?, log_text = ?
            WHERE id = ?
            """,
            (utc_now_iso(), status, added, updated, skipped, failed, "\n".join(logs), run_id),
        )
        return {
            "id": run_id,
            "status": status,
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "failed_sources": failed,
            "log_text": "\n".join(logs),
        }
    except Exception as exc:
        logs.append(f"采集任务异常：{exc}")
        db.execute(
            """
            UPDATE collection_runs
            SET finished_at = ?, status = 'failed', added = ?, updated = ?, skipped = ?, failed_sources = ?, log_text = ?
            WHERE id = ?
            """,
            (utc_now_iso(), added, updated, skipped, failed, "\n".join(logs), run_id),
        )
        raise
    finally:
        _run_lock.release()


def list_runs(limit: int = 30) -> list[dict]:
    return db.query("SELECT * FROM collection_runs ORDER BY id DESC LIMIT ?", (limit,))


def latest_run() -> dict | None:
    return db.query_one("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1")
