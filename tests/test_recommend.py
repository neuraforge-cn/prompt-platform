from fastapi.testclient import TestClient

from app import library, recommend, recommend_log
from app.main import app


def test_scene_recommend_prefers_credit_prompt(db_path):
    result = recommend.recommend_for_scene("我要核对银行贷款申请材料是否齐全，并找出前后不一致")
    assert result["method"] == "rule"
    assert result["items"]
    assert result["items"][0]["title"] == "信贷材料完整性检查"
    assert result["guessed_domain"] == "金融"


def test_recommend_page_and_domain_filter(db_path):
    client = TestClient(app)
    empty = client.get("/recommend")
    assert empty.status_code == 200
    assert "场景推荐" in empty.text
    finance = next(domain for domain in library.list_domains() if domain["name"] == "金融")
    response = client.post("/recommend", data={"scene": "帮我写一份基金说明书摘要", "domain_id": str(finance["id"])})
    assert response.status_code == 200
    titles = [item["title"] for item in response.context["items"]]
    assert "基金产品说明书摘要" in titles
    assert all(item["domain_name"] == "金融" for item in response.context["items"])
    assert response.context["record"]["id"]
    assert "回传最终整合结果" in response.text


def test_recommend_rejects_blank_scene(db_path):
    response = TestClient(app).post("/recommend", data={"scene": "   "})
    assert response.status_code == 200
    assert response.context["items"] == []
    assert "请填写场景内容" in response.text
    assert recommend_log.count_runs()["total"] == 0


def test_recommend_record_keeps_results_and_feedback(db_path):
    client = TestClient(app)
    created = client.post("/recommend", data={"scene": "我要核对银行贷款申请材料是否齐全"})
    record_id = created.context["record"]["id"]
    listing = client.get("/recommend/records")
    assert listing.status_code == 200
    assert listing.context["total"] == 1
    assert "待回传" in listing.text
    detail = client.get(f"/recommend/records/{record_id}")
    assert detail.status_code == 200
    assert detail.context["record"]["results"]
    assert detail.context["record"]["results"][0]["title"] == "信贷材料完整性检查"
    saved = client.post(
        f"/recommend/records/{record_id}/feedback",
        data={
            "agent_name": "信贷核对助手",
            "prompt_id": str(detail.context["record"]["results"][0]["prompt_id"]),
            "integrated_result": "你是信贷材料核对助手。请按完整性检查提示词核对企业贷款材料。",
        },
        follow_redirects=True,
    )
    assert saved.status_code == 200
    assert "已回传" in saved.text
    assert "信贷核对助手" in saved.text
    assert "你是信贷材料核对助手" in saved.text
    submitted = client.get("/recommend/records?status=submitted")
    assert submitted.context["total"] == 1
