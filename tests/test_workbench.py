from fastapi.testclient import TestClient

from app import evaluation, library
from app.main import app


def test_dashboard_and_current_version_filters(db_path):
    prompt = library.search_prompts()[0]
    result = evaluation.rule_evaluate(prompt["title"], prompt["content"], "通用")
    evaluation.save_evaluation(prompt["id"], prompt["current_version"], result, None)
    client = TestClient(app)
    home = client.get("/")
    assert home.status_code == 200
    assert len(home.context["trend"]) == 7
    assert len(home.context["ranked"]) == 10
    assert home.context["stats"]["evaluated"] == 1
    assert home.context["recent"][0]["prompt_id"] == prompt["id"]
    done = client.get("/prompts?state=done&view=cards")
    assert done.context["total"] == 1
    assert done.context["items"][0]["id"] == prompt["id"]
    assert "results cards" in done.text
    pending = client.get("/prompts?state=pending&page=2")
    assert pending.context["total"] == home.context["stats"]["prompts"] - 1
    assert pending.context["page"] == 2
    assert "state=pending" in pending.text


def test_empty_results_keep_encoded_search(db_path):
    response = TestClient(app).get("/prompts", params={"q": "A&B + #示例", "view": "cards"})
    assert response.context["total"] == 0
    assert "没有符合条件的提示词" in response.text
    assert "q=A%26B+%2B+%23" in response.text


def test_restyled_pages_keep_core_controls(db_path):
    prompt = library.search_prompts()[0]
    client = TestClient(app)
    pages = {
        "/prompts/new": "新增提示词",
        f"/prompts/{prompt['id']}": prompt["title"],
        f"/prompts/{prompt['id']}/edit": "编辑提示词",
        "/domains": "领域列表",
        "/rankings": "排名公式",
        "/collect": "立即采集",
        "/evaluate": "选择提示词",
        "/recommend/records": "推荐记录",
    }
    for path, marker in pages.items():
        response = client.get(path)
        assert response.status_code == 200
        assert marker in response.text
        assert "/static/workbench.css" in response.text
    detail = client.get(f"/prompts/{prompt['id']}")
    assert 'data-tab="eval"' in detail.text
    evaluate = client.get("/evaluate")
    assert evaluate.context["pending"] + evaluate.context["evaluated"] == evaluate.context["library_total"]
