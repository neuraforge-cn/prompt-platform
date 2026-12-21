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
    tool = listed.json()["result"]["tools"][0]
    assert tool["name"] == "recommend_prompts"
    called = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "核对银行贷款申请材料", "limit": 3}}),
    )
    assert called.status_code == 200
    payload = json.loads(called.json()["result"]["content"][0]["text"])
    assert called.json()["result"]["isError"] is False
    assert payload["items"][0]["title"] == "信贷材料完整性检查"
    assert payload["items"][0]["path"].endswith("/prompts/" + str(payload["items"][0]["id"]))
    assert len(payload["items"]) <= 3


def test_mcp_rejects_unknown_domain_and_blank_scene(db_path):
    client = TestClient(app)
    missing = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "合同审阅", "domain": "不存在的领域"}}),
    )
    assert missing.json()["result"]["isError"] is True
    blank = client.post("/mcp", json=_rpc("tools/call", {"name": "recommend_prompts", "arguments": {"scene": "  "}}))
    assert "请填写场景内容" in blank.json()["result"]["content"][0]["text"]


def test_mcp_notification_has_no_body(db_path):
    client = TestClient(app)
    response = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert response.status_code == 202
    assert response.content == b""
