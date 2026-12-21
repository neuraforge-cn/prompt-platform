"""场景推荐的 MCP 工具。这个入口不校验登录。"""

from __future__ import annotations

import json
import os

from app import library, recommend

PROTOCOL = "2025-03-26"
TOOL_NAME = "recommend_prompts"
SERVER_INFO = {"name": "prompt-platform", "version": "1.0.0"}


def public_prefix() -> str:
    return (os.environ.get("APP_ROOT_PATH") or "/s/prompt-platform").rstrip("/")


def tool_schema() -> dict:
    return {
        "name": TOOL_NAME,
        "description": "根据使用场景或任务内容，从提示词库检索并推荐合适的提示词。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scene": {"type": "string", "description": "使用场景或任务内容"},
                "domain": {"type": "string", "description": "可选，限定领域名称，例如金融"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "返回条数，默认 8"},
            },
            "required": ["scene"],
            "additionalProperties": False,
        },
    }


def _public_item(item: dict) -> dict:
    return {
        "rank": item["rank"],
        "id": int(item["id"]),
        "title": item["title"],
        "domain": item.get("domain_name") or "未分类",
        "version": int(item["current_version"]),
        "match": item["match"],
        "score": item["score"],
        "reasons": item.get("reasons") or [],
        "content": item.get("content") or "",
        "path": f"{public_prefix()}/prompts/{int(item['id'])}",
    }


def call_recommend(arguments: dict | None) -> dict:
    args = arguments or {}
    scene = str(args.get("scene") or "")
    domain_name = str(args.get("domain") or "").strip()
    domain_id = None
    if domain_name:
        domain = library.get_domain_by_name(domain_name)
        if not domain:
            raise ValueError(f"领域不存在：{domain_name}")
        domain_id = int(domain["id"])
    limit = args.get("limit", 8)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError("limit 必须是 1 到 20 的整数") from None
    if limit < 1 or limit > 20:
        raise ValueError("limit 必须是 1 到 20 的整数")
    result = recommend.recommend_for_scene(scene, domain_id, limit)
    return {
        "method": result["method"],
        "guessed_domain": result["guessed_domain"],
        "items": [_public_item(item) for item in result["items"]],
    }


def _result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_error(request_id, message: str) -> dict:
    return _result(request_id, {"content": [{"type": "text", "text": message}], "isError": True})


def handle_message(message: dict) -> dict | None:
    if not isinstance(message, dict):
        return _error(None, -32600, "请求必须是 JSON 对象")
    method = message.get("method")
    request_id = message.get("id")
    if "id" not in message:
        return None
    params = message.get("params") or {}
    if method == "initialize":
        version = str(params.get("protocolVersion") or PROTOCOL)
        if version not in ("2024-11-05", "2025-03-26"):
            version = PROTOCOL
        return _result(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        )
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": [tool_schema()]})
    if method == "tools/call":
        name = params.get("name")
        if name != TOOL_NAME:
            return _tool_error(request_id, f"未知工具：{name}")
        arguments = params.get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                return _tool_error(request_id, "arguments 不是合法 JSON")
        if not isinstance(arguments, dict):
            return _tool_error(request_id, "arguments 必须是对象")
        try:
            payload = call_recommend(arguments)
        except ValueError as exc:
            return _tool_error(request_id, str(exc))
        return _result(
            request_id,
            {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": False},
        )
    return _error(request_id, -32601, f"不支持的方法：{method}")


def handle_body(raw: str) -> tuple[int, dict | list | None]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return 200, _error(None, -32700, "JSON 无法解析")
    if isinstance(data, list):
        replies = [reply for item in data if (reply := handle_message(item)) is not None]
        if not replies:
            return 202, None
        return 200, replies
    reply = handle_message(data)
    if reply is None:
        return 202, None
    return 200, reply
