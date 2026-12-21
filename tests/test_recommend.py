from fastapi.testclient import TestClient

from app import library, recommend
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


def test_recommend_rejects_blank_scene(db_path):
    response = TestClient(app).post("/recommend", data={"scene": "   "})
    assert response.status_code == 200
    assert response.context["items"] == []
    assert "请填写场景内容" in response.text
