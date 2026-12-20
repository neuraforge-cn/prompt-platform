"""从公开来源采集提示词。遵守 robots，失败只记日志并继续。"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import errno
import re
import tarfile
import time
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
# robots.txt 因网络错误读取失败时，短暂记住失败，避免同一站点的每个文件都重新请求。
_robots_failures: dict[str, tuple[float, str]] = {}
_robots_locks: dict[str, threading.Lock] = {}
_robots_locks_guard = threading.Lock()
ROBOTS_FAILURE_TTL = 60.0
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = (0.5, 1.5)
# 仓库压缩包里有大量图片，压缩后接近 1 GB，只流式读取其中的 Markdown。
MAX_ARCHIVE_BYTES = 2_000_000_000
MAX_ARCHIVE_MEMBER_BYTES = 2_000_000
ARCHIVE_TIMEOUT = 120.0
# 单个文件连续这样多次下载失败后，认为 raw 站点当前不可用，剩余文件直接改走备用地址。
RAW_GIVE_UP_AFTER = 8
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROBE_FILE = PROJECT_ROOT / "network-probe.json"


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


PRIMARY_EN_PROMPTS = "https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv"


def is_standby_mirror(source: dict, enabled_sources: list[dict]) -> bool:
    """Hugging Face 镜像与英文主来源内容相同。主来源启用时镜像只作备用地址，不单独采集。"""
    if (source.get("url") or "").strip() != HF_PROMPTS_MIRROR:
        return False
    return any(
        (row.get("url") or "").strip() == PRIMARY_EN_PROMPTS and int(row["enabled"]) == 1
        for row in enabled_sources
    )


def sources_with_standby() -> list[dict]:
    rows = list_sources()
    enabled = [row for row in rows if int(row["enabled"]) == 1]
    result = []
    for row in rows:
        item = dict(row)
        item["standby"] = int(row["enabled"]) == 1 and is_standby_mirror(row, enabled)
        result.append(item)
    return result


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


def _is_transient(exc: BaseException) -> bool:
    """连接被重置、超时、对端断开等临时网络错误可以重试。地址校验失败不算。"""
    if isinstance(exc, ValueError):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (429, 500, 502, 503, 504)
    if isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError)):
        return True
    if isinstance(exc, OSError) and exc.errno in (
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.ECONNREFUSED,
        errno.ETIMEDOUT,
        errno.EPIPE,
    ):
        return True
    cause = exc.__cause__
    return cause is not None and cause is not exc and _is_transient(cause)


def _sleep_before_retry(attempt: int) -> None:
    time.sleep(RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)])


def _origin_lock(origin: str) -> threading.Lock:
    with _robots_locks_guard:
        lock = _robots_locks.get(origin)
        if lock is None:
            lock = threading.Lock()
            _robots_locks[origin] = lock
        return lock


def _fetch_robots(origin: str, client: httpx.Client) -> tuple[RobotFileParser | None, str]:
    """读取并解析 robots.txt。返回 (解析器, 失败原因)。网络错误会有限重试。"""
    robots_url = origin + "/robots.txt"
    last_error = ""
    for attempt in range(RETRY_ATTEMPTS):
        parser = RobotFileParser()
        try:
            with client.stream("GET", robots_url, headers={"User-Agent": USER_AGENT}) as response:
                if response.status_code in (404, 410):
                    return None, ""
                if response.status_code >= 400:
                    if response.status_code in (429, 500, 502, 503, 504) and attempt + 1 < RETRY_ATTEMPTS:
                        last_error = f"读取 robots.txt 失败（HTTP {response.status_code}），已跳过该来源"
                        _sleep_before_retry(attempt)
                        continue
                    return None, f"读取 robots.txt 失败（HTTP {response.status_code}），已跳过该来源"
                text = _read_limited(response, MAX_ROBOTS_BYTES).decode("utf-8", errors="replace")
                parser.parse(text.splitlines())
                return parser, ""
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            last_error = f"读取 robots.txt 失败：{exc}"
            if isinstance(exc, ValueError) or not _is_transient(exc) or attempt + 1 >= RETRY_ATTEMPTS:
                return None, last_error
            _sleep_before_retry(attempt)
    return None, last_error or "读取 robots.txt 失败"


def _robots_allowed(url: str, client: httpx.Client) -> tuple[bool, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in _robots_cache:
        # 同一站点只让一个线程去读 robots.txt，其余线程等结果。
        with _origin_lock(origin):
            if origin not in _robots_cache:
                failed = _robots_failures.get(origin)
                if failed and time.monotonic() < failed[0]:
                    return False, failed[1]
                parser, error = _fetch_robots(origin, client)
                if error:
                    # 读不到 robots.txt 时仍然不访问该站点，只是短时间内不重复请求。
                    if "HTTP" not in error:
                        _robots_failures[origin] = (time.monotonic() + ROBOTS_FAILURE_TTL, error)
                    return False, error
                _robots_failures.pop(origin, None)
                _robots_cache[origin] = parser
    parser = _robots_cache.get(origin)
    if parser is None:
        return True, "该站点未提供 robots.txt，按允许访问处理"
    if parser.can_fetch(USER_AGENT, url):
        return True, "robots.txt 允许访问"
    return False, "robots.txt 禁止访问该地址"


def _new_client(accept: str | None = None, timeout: float = TIMEOUT) -> httpx.Client:
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        headers=headers,
        transport=_PinnedTransport(),
    )


def _fetch_once(url: str, client: httpx.Client, limit: int) -> bytes:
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
            return _read_limited(response, limit)
    raise RuntimeError("重定向次数过多")


def fetch_bytes(url: str, client: httpx.Client | None = None, limit: int = MAX_BYTES) -> bytes:
    """下载并返回字节。每次请求（含重定向）都校验 https 和公网地址，并遵守 robots.txt。临时网络错误有限重试。"""
    validate_source_url(url)
    own = client is None
    client = client or _new_client()
    try:
        for attempt in range(RETRY_ATTEMPTS):
            try:
                return _fetch_once(url, client, limit)
            except Exception as exc:
                if attempt + 1 >= RETRY_ATTEMPTS or not _is_transient(exc):
                    raise
                _sleep_before_retry(attempt)
        raise RuntimeError("下载失败")
    finally:
        if own:
            client.close()


def fetch_text(url: str, client: httpx.Client | None = None) -> str:
    return fetch_bytes(url, client).decode("utf-8", errors="replace")


_RAW_FILE = re.compile(r"^https://raw\.githubusercontent\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/([^/]+)/(.+)$")
HF_PROMPTS_MIRROR = "https://huggingface.co/datasets/fka/prompts.chat/resolve/main/prompts.csv"


def fallback_urls(url: str) -> list[tuple[str, str | None]]:
    """raw.githubusercontent.com 读不到时可用的公开备用地址，返回 (地址, Accept)。"""
    match = _RAW_FILE.match(url.strip())
    if not match:
        return []
    owner, repo, ref, path = match.groups()
    if repo.endswith(".git"):
        repo = repo[:-4]
    result: list[tuple[str, str | None]] = [
        (f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}", "application/vnd.github.raw+json")
    ]
    if owner.lower() == "f" and repo.lower() in ("awesome-chatgpt-prompts", "prompts.chat") and path == "prompts.csv":
        result.append((HF_PROMPTS_MIRROR, None))
    return result


def fetch_source_text(url: str) -> tuple[str, str]:
    """读取单文件来源。原地址失败时依次尝试备用地址。返回 (内容, 实际使用的备用地址或空串)。"""
    try:
        return fetch_text(url), ""
    except Exception as exc:
        first = exc
    if "robots.txt 禁止" in str(first):
        raise first
    errors = [f"{urlparse(url).hostname}：{first}"]
    for alt, accept in fallback_urls(url):
        client = _new_client(accept)
        try:
            text = fetch_bytes(alt, client).decode("utf-8", errors="replace")
            return text, alt
        except Exception as exc:
            errors.append(f"{urlparse(alt).hostname}：{exc}")
        finally:
            client.close()
    if len(errors) == 1:
        raise first
    raise RuntimeError("原地址和备用地址都读取失败：" + "；".join(errors))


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


class _RawUnavailable(RuntimeError):
    pass


def _github_api_file(owner: str, repo: str, branch: str, path: str) -> str:
    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{encoded}?ref={quote(branch, safe='')}"
    client = _new_client("application/vnd.github.raw+json")
    try:
        return fetch_bytes(url, client).decode("utf-8", errors="replace")
    finally:
        client.close()


def _archive_markdown_files(owner: str, repo: str, branch: str, wanted: set[str]) -> tuple[dict[str, str], str]:
    """从 codeload.github.com 流式读取仓库压缩包，只保留需要的 Markdown。不落盘，不读取图片内容。"""
    url = f"https://codeload.github.com/{owner}/{repo}/tar.gz/refs/heads/{quote(branch, safe='')}"
    found: dict[str, str] = {}
    last_error = ""
    for attempt in range(2):
        found = {}
        client = _new_client(timeout=ARCHIVE_TIMEOUT)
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
                    found = _read_archive_members(response, wanted)
                    return found, ""
            raise RuntimeError("重定向次数过多")
        except Exception as exc:
            last_error = str(exc)
            if attempt == 0 and _is_transient(exc):
                _sleep_before_retry(attempt)
                continue
            return found, last_error
        finally:
            client.close()
    return found, last_error


def _read_archive_members(response: httpx.Response, wanted: set[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    downloaded = 0

    def chunks():
        nonlocal downloaded
        for chunk in response.iter_bytes():
            downloaded += len(chunk)
            if downloaded > MAX_ARCHIVE_BYTES:
                raise RuntimeError("仓库压缩包超过大小上限")
            yield chunk

    kept_bytes = 0
    with tarfile.open(fileobj=_ChunkReader(chunks()), mode="r|gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            # 压缩包第一层目录是 “仓库名-分支”，去掉后才是仓库内路径。
            _, _, inner = member.name.partition("/")
            if inner not in wanted:
                continue
            if member.size > MAX_ARCHIVE_MEMBER_BYTES:
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            data = handle.read(MAX_ARCHIVE_MEMBER_BYTES + 1)
            kept_bytes += len(data)
            if kept_bytes > MAX_BYTES:
                raise RuntimeError("Markdown 提示词合计超过大小上限")
            found[inner] = data.decode("utf-8", errors="replace")
            if len(found) >= len(wanted):
                break
    return found


class _ChunkReader(io.RawIOBase):
    """把响应分块迭代器包装成 tarfile 流式模式可以读取的文件对象。"""

    def __init__(self, chunks):
        self._chunks = chunks
        self._buf = b""

    def readable(self) -> bool:
        return True

    def readinto(self, target) -> int:
        while not self._buf:
            try:
                self._buf = next(self._chunks)
            except StopIteration:
                return 0
        size = min(len(target), len(self._buf))
        target[:size] = self._buf[:size]
        self._buf = self._buf[size:]
        return size


def load_github_markdown_prompts(url: str, notes: list[str] | None = None) -> list[dict]:
    owner, repo = parse_github_repo_url(url)
    notes = notes if notes is not None else []
    client = _new_client("application/vnd.github+json")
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

        raw_state = {"failures": 0, "stopped": False, "last": ""}
        raw_lock = threading.Lock()
        errors: dict[str, str] = {}

        def download(path: str) -> tuple[str, str]:
            with raw_lock:
                if raw_state["stopped"]:
                    # 沿用最近一次失败原因，robots.txt 明确禁止时后面的判断才不会改走备用地址。
                    raise _RawUnavailable(raw_state["last"] or "raw.githubusercontent.com 连续下载失败，改用备用地址")
            encoded = "/".join(quote(part, safe="") for part in path.split("/"))
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{quote(branch, safe='')}/{encoded}"
            try:
                text = fetch_text(raw_url, client)
            except Exception as exc:
                with raw_lock:
                    raw_state["last"] = str(exc)
                    raw_state["failures"] += 1
                    if raw_state["failures"] >= RAW_GIVE_UP_AFTER:
                        raw_state["stopped"] = True
                raise
            with raw_lock:
                raw_state["failures"] = 0
            return path, text

        texts: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(download, path): path for path in selected}
            for future in as_completed(futures):
                path = futures[future]
                try:
                    _, text = future.result()
                    texts[path] = text
                except Exception as exc:
                    errors[path] = str(exc) or type(exc).__name__

        raw_failed = len(errors)
        if raw_failed:
            sample = next(iter(errors.values()))
            notes.append(
                f"raw.githubusercontent.com 有 {raw_failed} 个 Markdown 文件下载失败（示例：{sample[:160]}），改用备用地址"
            )

        # robots.txt 明确禁止的文件不改走备用地址。
        blocked = {path for path, message in errors.items() if "robots.txt 禁止" in message}
        missing = [path for path in selected if path not in texts and path not in blocked]
        # 缺得少时逐个走 GitHub API；缺得多时一次读取仓库压缩包，避免超出 API 频率限制。
        if missing and len(missing) <= 10:
            for path in list(missing):
                try:
                    texts[path] = _github_api_file(owner, repo, branch, path)
                    errors.pop(path, None)
                except Exception as exc:
                    errors[path] = str(exc) or type(exc).__name__
            missing = [path for path in selected if path not in texts and path not in blocked]
            if len(missing) < raw_failed:
                notes.append(f"已通过 GitHub API 补回 {raw_failed - len(missing)} 个文件")
        if missing:
            found, archive_error = _archive_markdown_files(owner, repo, branch, set(missing))
            for path, text in found.items():
                texts[path] = text
                errors.pop(path, None)
            if found:
                notes.append(f"已通过 codeload.github.com 仓库压缩包补回 {len(found)} 个文件")
            if archive_error:
                notes.append(f"读取仓库压缩包失败：{archive_error[:160]}")
            missing = [path for path in selected if path not in texts and path not in blocked]
        if missing and len(missing) <= 10 and raw_failed > 10:
            for path in list(missing):
                try:
                    texts[path] = _github_api_file(owner, repo, branch, path)
                    errors.pop(path, None)
                except Exception as exc:
                    errors[path] = str(exc) or type(exc).__name__
            missing = [path for path in selected if path not in texts and path not in blocked]

        items: list[dict] = []
        total_bytes = 0
        for path in selected:
            text = texts.get(path)
            if text is None:
                continue
            total_bytes += len(text.encode("utf-8", errors="replace"))
            if total_bytes > MAX_BYTES:
                raise RuntimeError("Markdown 提示词合计超过大小上限")
            item = parse_markdown_prompt(path, text)
            if item:
                items.append(item)
            if len(items) >= MAX_ITEMS:
                break
        failures = len([path for path in selected if path not in texts])
        missing = [path for path in selected if path not in texts]
        if not items:
            if failures:
                sample = errors.get(missing[0], "")
                raise RuntimeError(f"有 {failures} 个 Markdown 文件下载失败（示例：{sample[:160]}）")
            raise RuntimeError("没有从 Markdown 中解析出提示词")
        if failures:
            # 部分文件失败时保留已经下载并解析出的提示词，只记录失败数量。
            notes.append(f"仍有 {failures} 个 Markdown 文件未能下载，已保留成功下载的 {len(items)} 条")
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
        enabled = [row for row in list_sources() if int(row["enabled"]) == 1]
        sources = []
        for row in enabled:
            if is_standby_mirror(row, enabled):
                logs.append(
                    f"跳过来源：{row['name']}：备用镜像，Awesome ChatGPT Prompts（英文，CC0）已启用，"
                    "该镜像只在原地址和 GitHub API 都读取失败时作为备用地址使用"
                )
                continue
            sources.append(row)
        if not sources:
            logs.append("没有启用的来源")
        fetch = fetcher or fetch_source_text
        for source in sources:
            logs.append(f"开始来源：{source['name']}")
            try:
                notes: list[str] = []
                if source["source_type"] == "github-md" and fetcher is None:
                    items = load_github_markdown_prompts(source["url"], notes)
                else:
                    fetched = fetch(source["url"])
                    if isinstance(fetched, tuple):
                        text, used = fetched
                        if used:
                            notes.append(f"原地址读取失败，已改用备用地址 {used}")
                    else:
                        text = fetched
                    items = parse_source(source["source_type"], text)
                for note in notes:
                    logs.append(f"来源说明：{source['name']}：{note}")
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
        if failed and fetcher is None:
            # 放到后台，探测慢也不会拖住采集记录的写入。
            threading.Thread(
                target=_probe_quietly, args=("collection-failed",), name="network-probe", daemon=True
            ).start()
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


PROBE_TARGETS = (
    ("raw.githubusercontent.com robots.txt", "https://raw.githubusercontent.com/robots.txt"),
    (
        "raw.githubusercontent.com 英文提示词",
        "https://raw.githubusercontent.com/f/awesome-chatgpt-prompts/main/prompts.csv",
    ),
    ("api.github.com 目录", "https://api.github.com/repos/yaojingang/yao-open-prompts/git/trees/main"),
    ("codeload.github.com robots.txt", "https://codeload.github.com/robots.txt"),
    ("huggingface.co 镜像", "https://huggingface.co/datasets/fka/prompts.chat/resolve/main/prompts.csv"),
)


def write_network_probe(reason: str) -> dict:
    """把不含密钥的网络探测结果写到项目目录，便于确认线上到各公开站点是否连通。"""
    results = []
    for label, url in PROBE_TARGETS:
        entry: dict = {"name": label, "url": url}
        host = urlparse(url).hostname or ""
        try:
            entry["resolved"] = resolve_public_ip(host)
        except Exception as exc:
            entry["resolved_error"] = str(exc)[:160]
        started = time.monotonic()
        client = _new_client(timeout=10.0)
        try:
            with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as response:
                entry["status"] = response.status_code
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > 64_000 and label.endswith("robots.txt") is False and response.status_code == 200:
                        break
                entry["bytes_read"] = size
                entry["ok"] = response.status_code < 500
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
        finally:
            client.close()
        entry["seconds"] = round(time.monotonic() - started, 2)
        results.append(entry)
    report = {"checked_at": utc_now_iso(), "reason": reason, "results": results}
    try:
        PROBE_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass
    return report


def _probe_quietly(reason: str) -> None:
    try:
        write_network_probe(reason)
    except Exception:
        pass


def start_network_probe() -> None:
    def _run() -> None:
        try:
            write_network_probe("startup")
        except Exception:
            pass

    threading.Thread(target=_run, name="network-probe", daemon=True).start()
