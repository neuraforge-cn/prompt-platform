"""发布启动入口：监听 PORT，并把页面里的根路径改到 /s/prompt-platform。"""

import os
import sys
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 放在应用目录之外，重新发布不会覆盖。可用 PROMPT_ENV_FILE 改路径。
DEFAULT_ENV_FILE = "/www/wwwroot/app-config/prompt-platform.env"
_ENV_CANDIDATES = (
    "/www/wwwroot/app-config/prompt-platform.env",
    "/www/wwwroot/app-config/prompt-platform",
    "/www/wwwroot/app-config/prompt-platform/.env",
    "/www/wwwroot/app-config/prompt-platform/prompt-platform.env",
)
STATUS_FILE = ROOT / "llm-env-status.json"
_ENV_KEYS = {
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
}


def _apply_env_value(key: str, value: str, recognized: list[str]) -> None:
    key = key.strip().lstrip("\ufeff")
    if key not in _ENV_KEYS:
        return
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if key not in recognized:
        recognized.append(key)
    if value and not (os.environ.get(key) or "").strip():
        os.environ[key] = value


def load_external_env(path: str | None = None) -> dict:
    """从外部文件读取大模型配置。文件不存在时保持原样，不记录密钥内容。"""
    candidates = []
    if path:
        candidates = [Path(path)]
    elif os.environ.get("PROMPT_ENV_FILE"):
        candidates = [Path(os.environ["PROMPT_ENV_FILE"])]
    else:
        candidates = [Path(item) for item in _ENV_CANDIDATES]
    inspected = []
    target = candidates[0]
    for candidate in candidates:
        info = {
            "path": str(candidate),
            "exists": candidate.exists(),
            "is_file": candidate.is_file(),
            "is_dir": candidate.is_dir(),
            "entries": [],
        }
        if candidate.is_dir():
            try:
                info["entries"] = sorted(item.name for item in candidate.iterdir())[:50]
            except OSError as exc:
                info["error"] = type(exc).__name__
        inspected.append(info)
        if candidate.is_file():
            target = candidate
            break
    status = {
        "env_file": str(target),
        "exists": target.exists(),
        "is_file": target.is_file(),
        "readable": False,
        "error": "",
        "recognized_keys": [],
        "parent_entries": [],
        "candidates": inspected,
        "configured": False,
    }
    parent = target.parent
    try:
        if parent.is_dir():
            status["parent_entries"] = sorted(item.name for item in parent.iterdir())[:50]
    except OSError as exc:
        status["error"] = type(exc).__name__
    try:
        raw = target.read_text(encoding="utf-8-sig")
        status["readable"] = True
    except OSError as exc:
        status["error"] = type(exc).__name__
        raw = ""
    recognized: list[str] = []
    text_body = raw.strip()
    if text_body.startswith("{"):
        try:
            import json
            data = json.loads(text_body)
        except ValueError:
            data = None
            status["error"] = status["error"] or "invalid_json"
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, str):
                    _apply_env_value(str(key), value, recognized)
    else:
        for line in raw.splitlines():
            item = line.strip()
            if not item or item.startswith("#"):
                continue
            if item.startswith("export "):
                item = item[7:].strip()
            if "=" not in item:
                continue
            key, value = item.split("=", 1)
            _apply_env_value(key, value, recognized)
    status["recognized_keys"] = recognized
    status["configured"] = bool(
        (os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    )
    if path is None:
        try:
            import json
            STATUS_FILE.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    return status


load_external_env()


VIEWER_SCRIPT = """<script data-service-viewer>
(function () {
  function isMobile() {
    var ua = navigator.userAgent || "";
    if (/Android|webOS|iPhone|iPod|iPad|BlackBerry|IEMobile|Opera Mini|Mobile|Tablet/i.test(ua)) return true;
    return navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1;
  }
  if (isMobile() || window.self !== window.top) return;
  var src = location.href;
  var style = document.createElement("style");
  style.textContent = "html,body{margin:0;height:100%;background:#12181f}.viewer{height:100vh;height:100dvh;display:grid;grid-template-columns:56px minmax(0,1fr);background:#12181f}.viewer-rail{display:flex;justify-content:center;padding-top:12px}.home{width:36px;height:36px;border:0;border-radius:8px;background:transparent;color:#f3eee6;cursor:pointer;display:grid;place-items:center}.home:hover{background:#f3eee61f}.home svg{width:22px;height:22px}.frame{width:100%;height:100%;border:0;background:#fff}";
  var viewer = document.createElement("div");
  viewer.className = "viewer";
  var rail = document.createElement("aside");
  rail.className = "viewer-rail";
  var home = document.createElement("button");
  home.className = "home";
  home.type = "button";
  home.setAttribute("aria-label", "返回首页");
  home.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 11.5 12 4l8 7.5" fill="none" stroke="currentColor" stroke-width="1.8"></path><path d="M7 10.5V20h10v-9.5" fill="none" stroke="currentColor" stroke-width="1.8"></path></svg>';
  home.addEventListener("click", function () { location.href = "/"; });
  var frame = document.createElement("iframe");
  frame.className = "frame";
  frame.src = src;
  frame.title = "提示词平台";
  rail.appendChild(home);
  viewer.appendChild(rail);
  viewer.appendChild(frame);
  document.head.innerHTML = "";
  document.head.appendChild(style);
  document.body.innerHTML = "";
  document.body.appendChild(viewer);
  document.title = "提示词平台";
})();
</script>"""

PREFIX = (os.environ.get("APP_ROOT_PATH") or "/s/prompt-platform").rstrip("/")


def _rewrite_html(body: bytes, prefix: str) -> bytes:
    text = body.decode("utf-8")
    for attr in ("href", "action", "src"):
        text = text.replace(f'{attr}="/', f'{attr}="{prefix}/')
        text = text.replace(f"{attr}='/", f"{attr}='{prefix}/")
    doubled = prefix + prefix
    text = text.replace(doubled + "/", prefix + "/")
    text = text.replace(f'"{doubled}"', f'"{prefix}"')
    if "</body>" in text and "data-service-viewer" not in text:
        text = text.replace("</body>", VIEWER_SCRIPT + "</body>", 1)
    elif "data-service-viewer" not in text:
        text += VIEWER_SCRIPT
    return text.encode("utf-8")


class PrefixMiddleware:
    def __init__(self, app, prefix: str):
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.prefix:
            await self.app(scope, receive, send)
            return

        scope = dict(scope)
        path = scope.get("path") or ""
        if path == self.prefix or path.startswith(self.prefix + "/"):
            scope["path"] = path[len(self.prefix):] or "/"
            raw = scope.get("raw_path")
            if isinstance(raw, (bytes, bytearray)):
                prefix_b = self.prefix.encode()
                if raw == prefix_b or raw.startswith(prefix_b + b"/"):
                    scope["raw_path"] = raw[len(prefix_b):] or b"/"

        start = None
        chunks = []
        html = False

        async def send_wrapper(message):
            nonlocal start, html
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                html = any(
                    key.lower() == b"content-type" and b"text/html" in value.lower()
                    for key, value in headers
                )
                rewritten = []
                for key, value in headers:
                    if key.lower() == b"location":
                        location = value.decode("latin1")
                        if location.startswith("/") and not (
                            location == self.prefix or location.startswith(self.prefix + "/")
                        ):
                            location = self.prefix + location
                            value = location.encode("latin1")
                    if html and key.lower() == b"content-length":
                        continue
                    rewritten.append((key, value))
                start = dict(message)
                start["headers"] = rewritten
                if not html:
                    await send(start)
                return

            if message["type"] == "http.response.body" and html:
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = _rewrite_html(b"".join(chunks), self.prefix)
                headers = [
                    (key, value)
                    for key, value in start["headers"]
                    if key.lower() != b"content-length"
                ]
                headers.append((b"content-length", str(len(body)).encode()))
                start["headers"] = headers
                await send(start)
                await send({"type": "http.response.body", "body": body})
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)


def main() -> None:
    from app.main import app

    port = int(os.environ.get("PORT") or "8000")
    uvicorn.run(PrefixMiddleware(app, PREFIX), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
