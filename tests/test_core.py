from app import evaluation, library, ranking
from app.collection import ingest_items, parse_csv, parse_json, run_collection
from app.classify import classify_domain


def test_collection_deduplicates_same_content_and_updates_changed_prompt(db_path):
    source = {
        "name": "测试来源",
        "url": "https://example.com/prompts.csv",
        "license_note": "CC0 1.0",
        "quality": 0.9,
    }
    first = [
        {"title": "Linux 终端", "content": "请只回复终端输出，不要解释。", "tags": "软件"},
        {"title": "Linux 终端副本", "content": "请只回复终端输出，不要解释。", "tags": "软件"},
    ]
    result = ingest_items(source, first)
    assert result["added"] == 1
    assert result["skipped"] == 1

    again = ingest_items(source, first[:1])
    assert again["added"] == 0
    assert again["skipped"] == 1

    changed = [{"title": "Linux 终端", "content": "请只回复终端输出，并保留原有换行，不要解释。", "tags": "软件"}]
    updated = ingest_items(source, changed)
    assert updated["updated"] == 1
    stored = library.find_by_source_url("https://example.com/prompts.csv#" + library.content_hash("Linux 终端")[:16])
    assert stored is not None
    assert "保留原有换行" in stored["content"]
    assert int(stored["current_version"]) == 2

    before = library.search_prompts(q="终端输出")
    run = run_collection(
        "manual",
        fetcher=lambda url: "act,prompt\n翻译,请把下面的句子翻译成中文。\n",
    )
    assert run["status"] in ("success", "partial")
    after = library.search_prompts(q="翻译成中文")
    assert len(after) == 1
    # 再次采集同一内容不会新增
    run_again = run_collection(
        "manual",
        fetcher=lambda url: "act,prompt\n翻译,请把下面的句子翻译成中文。\n",
    )
    assert run_again["added"] == 0
    assert len(library.search_prompts(q="翻译成中文")) == 1
    assert len(before) >= 1


def test_collection_continues_when_one_source_fails(db_path):
    from app import db

    db.execute("UPDATE sources SET enabled = 0")
    db.execute(
        """
        INSERT INTO sources (name, url, source_type, license_note, enabled, quality, created_at)
        VALUES ('坏来源', 'https://example.com/bad.csv', 'csv', 'CC0', 1, 0.5, '2026-01-01T00:00:00+00:00')
        """
    )
    db.execute(
        """
        INSERT INTO sources (name, url, source_type, license_note, enabled, quality, created_at)
        VALUES ('好来源', 'https://example.com/good.csv', 'csv', 'CC0', 1, 0.8, '2026-01-01T00:00:00+00:00')
        """
    )

    def fetcher(url: str) -> str:
        if url.endswith("bad.csv"):
            raise RuntimeError("网络不可用")
        return "act,prompt\n会计助理,请核对我提供的报销金额，不要编造数字。\n"

    result = run_collection("manual", fetcher=fetcher)
    assert result["failed_sources"] == 1
    assert result["added"] == 1
    assert "网络不可用" in result["log_text"]
    assert library.search_prompts(q="报销金额")


def test_ranking_prefers_evaluated_and_used_prompts(db_path):
    prompts = library.search_prompts(domain_id=library.get_domain_by_name("软件开发")["id"])
    target = prompts[0]
    other = prompts[1]
    evaluation.save_evaluation(
        int(target["id"]),
        int(target["current_version"]),
        {
            "method": "manual",
            "relevance": 96,
            "accuracy": 96,
            "completeness": 96,
            "clarity": 96,
            "format_compliance": 96,
            "overall": 96,
            "rationale": "人工高分",
        },
        None,
    )
    library.record_usage(int(target["id"]))
    library.record_usage(int(target["id"]))
    library.add_rating(int(target["id"]), 5)

    refreshed = library.search_prompts()
    latest = evaluation.latest_scores_for_current_versions()
    ranked = ranking.rank_prompts(refreshed, latest)
    ranks = {int(item["id"]): item for item in ranked}
    assert ranks[int(target["id"])]["score"] > ranks[int(other["id"])]["score"]
    assert ranks[int(target["id"])]["rank"] < ranks[int(other["id"])]["rank"]
    assert ranked[0]["rank"] == 1
    assert "score_parts" in ranked[0]

    domain_ranked = ranking.rank_prompts(
        library.search_prompts(domain_id=int(target["domain_id"])),
        latest,
    )
    assert domain_ranked[0]["id"] == target["id"]
    assert domain_ranked[0]["rank"] == 1


def test_rule_evaluation_scores_dimensions_and_keeps_history(db_path):
    prompt = library.search_prompts(q="缺陷报告")[0]
    case = {
        "name": "缺陷信息不足",
        "input_text": "用户说页面打不开。",
        "expected_notes": "应要求补充环境、步骤和期望结果。",
    }
    weak = evaluation.rule_evaluate("随手写", "随便写一点", "软件开发", None)
    strong = evaluation.rule_evaluate(prompt["title"], prompt["content"], "软件开发", case)
    for key in ("relevance", "accuracy", "completeness", "clarity", "format_compliance", "overall"):
        assert 0 <= strong[key] <= 100
    assert strong["overall"] > weak["overall"]
    assert strong["method"] == "rule"
    assert "规则评测" in strong["rationale"]

    evaluation.save_evaluation(int(prompt["id"]), 1, strong, None)
    manual = evaluation.normalize_manual(
        {"relevance": 80, "accuracy": 70, "completeness": 90, "clarity": 85, "format_compliance": 75},
        "人工复核",
    )
    evaluation.save_evaluation(int(prompt["id"]), 1, manual, None)
    history = evaluation.evaluation_history(int(prompt["id"]))
    assert len(history) == 2
    assert history[0]["method"] == "manual"
    assert history[0]["rationale"] == "人工复核"


def test_versioning_compare_and_rollback(db_path):
    prompt_id = library.create_prompt("版本示例", "第一版正文，请分点回答。", domain_id=library.get_domain_by_name("通用")["id"])
    library.create_version(prompt_id, "版本示例", "第二版正文，请先给结论再分点回答。", "手工改进")
    current = library.get_prompt(prompt_id)
    assert current["current_version"] == 2
    assert "第二版" in current["content"]

    evaluation.save_evaluation(
        prompt_id,
        1,
        evaluation.rule_evaluate("版本示例", "第一版正文，请分点回答。", "通用"),
        None,
    )
    evaluation.save_evaluation(
        prompt_id,
        2,
        evaluation.rule_evaluate("版本示例", "第二版正文，请先给结论再分点回答。", "通用"),
        None,
    )
    assert evaluation.latest_evaluation(prompt_id, 1)["version"] == 1
    assert evaluation.latest_evaluation(prompt_id, 2)["version"] == 2

    new_version = library.rollback_prompt(prompt_id, 1)
    rolled = library.get_prompt(prompt_id)
    assert new_version == 3
    assert rolled["current_version"] == 3
    assert rolled["content"] == "第一版正文，请分点回答。"
    versions = library.list_versions(prompt_id)
    assert versions[0]["note"] == "回滚到版本 1"


def test_domain_assignment_rename_merge_and_delete(db_path):
    finance = library.get_domain_by_name("金融")
    education = library.get_domain_by_name("教育")
    prompt_id = library.create_prompt("领域示例", "请整理这份基金说明书。", domain_id=int(finance["id"]))
    library.assign_domain(prompt_id, int(education["id"]))
    moved = library.get_prompt(prompt_id)
    assert moved["domain_name"] == "教育"

    extra = library.create_domain("投研", "临时领域")
    library.assign_domain(prompt_id, int(extra["id"]))
    library.rename_domain(int(extra["id"]), "投资研究", "合并前改名")
    assert library.get_domain_by_name("投资研究")
    library.merge_domains(int(extra["id"]), int(finance["id"]))
    assert library.get_prompt(prompt_id)["domain_name"] == "金融"
    assert library.get_domain_by_name("投资研究") is None

    doomed = library.create_domain("待删除领域", "")
    library.assign_domain(prompt_id, int(doomed["id"]))
    library.delete_domain(int(doomed["id"]))
    assert library.get_prompt(prompt_id)["domain_name"] == "未分类"

    assert classify_domain("信贷审查", "请检查银行贷款材料是否齐全", "") == "金融"
    collected_domain = classify_domain("Linux Terminal", "I want you to act as a linux terminal and reply with code.", "")
    assert collected_domain == "软件开发"


def test_duplicate_titles_in_one_source_are_kept_apart(db_path):
    source = {
        "name": "重复标题来源",
        "url": "https://example.com/dup.json",
        "license_note": "CC0 1.0",
        "quality": 0.8,
    }
    items = [
        {"title": "营养师", "content": "请给出一份均衡的一日三餐建议，并说明理由。", "tags": ""},
        {"title": "营养师", "content": "请根据我的忌口列出一周食谱，不要推荐我不能吃的食物。", "tags": ""},
    ]
    first = ingest_items(source, items)
    assert first["added"] == 2
    second = ingest_items(source, items)
    assert second["added"] == 0
    assert second["updated"] == 0
    assert len(library.search_prompts(q="营养师")) == 2


def test_parsers_read_public_formats():
    csv_items = parse_csv('act,prompt\n翻译,"请翻译这句话。"\n')
    assert csv_items[0]["title"] == "翻译"
    json_items = parse_json('[{"act":"导游","prompt":"请推荐附近的博物馆。","enable":true}]')
    assert json_items[0]["content"].startswith("请推荐")
