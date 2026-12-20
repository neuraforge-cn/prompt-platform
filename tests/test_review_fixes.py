from app import db, library
from app.classify import classify_domain, reclassify_collected_prompts


def test_title_classification_avoids_substring_and_body_noise(db_path):
    assert classify_domain("Structured Logging taste", "sample noisy success logs (health checks)") == "通用"
    assert classify_domain("TURKISH LITERARY TRANSLATION", "one word investigated, accidental") == "通用"
    assert classify_domain("Act as a Crypto Smart Money Analyst", "") == "金融"
    assert classify_domain("Python 代码评审", "") == "软件开发"
    assert classify_domain("PROFESSIONAL CURRICULUM VITAE REDESIGN", "") == "通用"


def test_reclassify_skips_user_modified(db_path):
    domain = library.ensure_domain("医疗")
    kept = library.create_prompt(
        "Structured Logging taste",
        "logs",
        domain_id=int(domain["id"]),
        origin="collected",
        user_modified=1,
        tags="医疗",
    )
    moved = library.create_prompt(
        "Structured Logging taste two",
        "logs",
        domain_id=int(domain["id"]),
        origin="collected",
        user_modified=0,
        tags="医疗",
    )
    result = reclassify_collected_prompts()
    assert result["ran"] is True
    assert library.get_prompt(kept)["domain_name"] == "医疗"
    row = library.get_prompt(moved)
    assert row["domain_name"] == "通用"
    assert row["tags"] == "通用"
    assert reclassify_collected_prompts()["ran"] is False
