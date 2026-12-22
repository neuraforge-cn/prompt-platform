import json

from fastapi.testclient import TestClient

from app.main import app


def _rpc(method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "method": method, "id": request_id}
    if params is not None:
        body["params"] = params
    return body


def test_mcp_recommend_without_login(db_path, monkeypatch):
    monkeypatch.setenv("CURSOR_APP_ID", "app_test")
    monkeypatch.setenv("CURSOR_APP_IDENTITY_ISSUER", "https://issuer.example/identity")
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 401
    listed = client.post("/mcp", json=_rpc("tools/list"))
    assert listed.status_code == 200
    tools = {item["name"]: item for item in listed.json()["result"]["tools"]}
    assert "recommend_prompts" in tools
    assert "submit_recommendation_result" in tools
    assert "必须调用 submit_recommendation_result" in tools["recommend_prompts"]["description"]
    called = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "核对银行贷款申请材料", "limit": 3, "agent_name": "信贷核对助手"}}),
    )
    assert called.status_code == 200
    payload = json.loads(called.json()["result"]["content"][0]["text"])
    assert called.json()["result"]["isError"] is False
    assert payload["items"][0]["title"] == "信贷材料完整性检查"
    assert payload["items"][0]["path"].endswith("/prompts/" + str(payload["items"][0]["id"]))
    assert len(payload["items"]) <= 3
    assert payload["record_id"]
    assert payload["callback_required"] is True
    assert payload["callback_tool"] == "submit_recommendation_result"
    submitted = client.post(
        "/mcp",
        json=_rpc(
            "tools/call",
            {
                "name": "submit_recommendation_result",
                "arguments": {
                    "record_id": payload["record_id"],
                    "agent_name": "信贷核对助手",
                    "prompt_id": payload["items"][0]["id"],
                    "integrated_result": "你是信贷核对助手。请按推荐提示词核对企业贷款材料是否齐全。",
                },
            },
        ),
    )
    feedback = json.loads(submitted.json()["result"]["content"][0]["text"])
    assert submitted.json()["result"]["isError"] is False
    assert feedback["status"] == "submitted"
    assert feedback["agent_name"] == "信贷核对助手"


def test_mcp_rejects_unknown_domain_and_blank_scene(db_path):
    client = TestClient(app)
    missing = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "合同审阅", "domain": "不存在的领域"}}),
    )
    assert missing.json()["result"]["isError"] is True
    blank = client.post("/mcp", json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "  "}}))
    assert "请填写场景内容" in blank.json()["result"]["content"][0]["text"]
    created = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "核对银行贷款申请材料", "limit": 1}}),
    )
    record_id = json.loads(created.json()["result"]["content"][0]["text"])["record_id"]
    missing_callback = client.post(
        "/mcp",
        json=_rpc(
            "tools/call",
            {"name": "submit_recommendation_result", "arguments": {"record_id": record_id, "integrated_result": "整合结果"}},
        ),
    )
    assert missing_callback.json()["result"]["isError"] is True
    assert "agent" in missing_callback.json()["result"]["content"][0]["text"]


def test_mcp_notification_has_no_body(db_path):
    client = TestClient(app)
    response = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert response.status_code == 202
    assert response.content == b""
