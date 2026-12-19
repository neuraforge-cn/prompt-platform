"""提示词库、领域、版本与测试用例。"""

from __future__ import annotations

import hashlib
import re

from app import db
from app.timeutil import utc_now_iso

PROTECTED_DOMAINS = {"未分类"}


def content_hash(content: str) -> str:
    normalized = re.sub(r"\s+", " ", content or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def split_tags(tags: str) -> list[str]:
    parts = re.split(r"[,，、\s]+", tags or "")
    seen = []
    for part in parts:
        item = part.strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def join_tags(tags: str | list[str]) -> str:
    if isinstance(tags, list):
        return "，".join(split_tags("，".join(tags)))
    return "，".join(split_tags(tags))


def list_domains() -> list[dict]:
    return db.query(
        """
        SELECT d.*, COUNT(p.id) AS prompt_count
        FROM domains d
        LEFT JOIN prompts p ON p.domain_id = d.id
        GROUP BY d.id
        ORDER BY d.name
        """
    )


def get_domain(domain_id: int) -> dict | None:
    return db.query_one("SELECT * FROM domains WHERE id = ?", (domain_id,))


def get_domain_by_name(name: str) -> dict | None:
    return db.query_one("SELECT * FROM domains WHERE name = ?", (name,))


def ensure_domain(name: str, description: str = "") -> dict:
    existing = get_domain_by_name(name)
    if existing:
        return existing
    now = utc_now_iso()
    domain_id = db.insert(
        "INSERT INTO domains (name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (name, description, now, now),
    )
    return get_domain(domain_id)


def create_domain(name: str, description: str = "") -> dict:
    name = name.strip()
    if not name:
        raise ValueError("领域名称不能为空")
    if get_domain_by_name(name):
        raise ValueError("领域名称已存在")
    return ensure_domain(name, description.strip())


def rename_domain(domain_id: int, name: str, description: str | None = None) -> None:
    domain = get_domain(domain_id)
    if not domain:
        raise ValueError("领域不存在")
    if domain["name"] in PROTECTED_DOMAINS:
        raise ValueError("「未分类」不能改名")
    name = name.strip()
    if not name:
        raise ValueError("领域名称不能为空")
    other = get_domain_by_name(name)
    if other and int(other["id"]) != domain_id:
        raise ValueError("领域名称已存在")
    now = utc_now_iso()
    if description is None:
        db.execute("UPDATE domains SET name = ?, updated_at = ? WHERE id = ?", (name, now, domain_id))
    else:
        db.execute(
            "UPDATE domains SET name = ?, description = ?, updated_at = ? WHERE id = ?",
            (name, description.strip(), now, domain_id),
        )


def merge_domains(source_id: int, target_id: int) -> None:
    if source_id == target_id:
        raise ValueError("不能把领域合并到自身")
    source = get_domain(source_id)
    target = get_domain(target_id)
    if not source or not target:
        raise ValueError("领域不存在")
    if source["name"] in PROTECTED_DOMAINS:
        raise ValueError("「未分类」不能作为被合并的领域")
    now = utc_now_iso()
    db.execute("UPDATE prompts SET domain_id = ?, updated_at = ? WHERE domain_id = ?", (target_id, now, source_id))
    db.execute("UPDATE test_cases SET domain_id = ? WHERE domain_id = ?", (target_id, source_id))
    db.execute("DELETE FROM domains WHERE id = ?", (source_id,))


def delete_domain(domain_id: int) -> None:
    domain = get_domain(domain_id)
    if not domain:
        raise ValueError("领域不存在")
    if domain["name"] in PROTECTED_DOMAINS:
        raise ValueError("「未分类」不能删除")
    fallback = ensure_domain("未分类", "尚未归入具体行业或专业领域的提示词")
    now = utc_now_iso()
    db.execute(
        "UPDATE prompts SET domain_id = ?, updated_at = ? WHERE domain_id = ?",
        (fallback["id"], now, domain_id),
    )
    db.execute("UPDATE test_cases SET domain_id = NULL WHERE domain_id = ?", (domain_id,))
    db.execute("DELETE FROM domains WHERE id = ?", (domain_id,))


def assign_domain(prompt_id: int, domain_id: int) -> None:
    if not get_prompt(prompt_id):
        raise ValueError("提示词不存在")
    if not get_domain(domain_id):
        raise ValueError("领域不存在")
    db.execute(
        "UPDATE prompts SET domain_id = ?, updated_at = ?, user_modified = 1 WHERE id = ?",
        (domain_id, utc_now_iso(), prompt_id),
    )


def get_prompt(prompt_id: int) -> dict | None:
    return db.query_one(
        """
        SELECT p.*, d.name AS domain_name
        FROM prompts p
        LEFT JOIN domains d ON d.id = p.domain_id
        WHERE p.id = ?
        """,
        (prompt_id,),
    )


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_prompts(
    q: str = "",
    domain_id: int | None = None,
    tag: str = "",
    source: str = "",
) -> list[dict]:
    clauses = ["1 = 1"]
    params: list = []
    if q.strip():
        clauses.append(
            "(p.title LIKE ? ESCAPE '\\' OR p.content LIKE ? ESCAPE '\\' OR p.tags LIKE ? ESCAPE '\\' OR p.source LIKE ? ESCAPE '\\')"
        )
        pattern = _like(q.strip())
        params.extend([pattern, pattern, pattern, pattern])
    if domain_id:
        clauses.append("p.domain_id = ?")
        params.append(domain_id)
    if tag.strip():
        clauses.append("p.tags LIKE ? ESCAPE '\\'")
        params.append(_like(tag.strip()))
    if source.strip():
        clauses.append("p.source = ?")
        params.append(source.strip())
    sql = f"""
        SELECT p.*, d.name AS domain_name
        FROM prompts p
        LEFT JOIN domains d ON d.id = p.domain_id
        WHERE {' AND '.join(clauses)}
        ORDER BY p.updated_at DESC, p.id DESC
    """
    return db.query(sql, params)


def list_sources_in_library() -> list[str]:
    rows = db.query("SELECT DISTINCT source FROM prompts WHERE source <> '' ORDER BY source")
    return [row["source"] for row in rows]


def create_prompt(
    title: str,
    content: str,
    *,
    source: str = "手工录入",
    source_url: str = "",
    license_note: str = "用户自行维护",
    tags: str = "",
    domain_id: int | None = None,
    origin: str = "manual",
    source_quality: float = 0.8,
    user_modified: int = 1,
    note: str = "初始版本",
) -> int:
    title = title.strip()
    content = content.strip()
    if not title or not content:
        raise ValueError("标题和正文不能为空")
    if domain_id is None:
        domain_id = ensure_domain("未分类", "尚未归入具体行业或专业领域的提示词")["id"]
    elif not get_domain(domain_id):
        raise ValueError("领域不存在")
    now = utc_now_iso()
    prompt_id = db.insert(
        """
        INSERT INTO prompts (
          title, content, source, source_url, license_note, tags, domain_id,
          created_at, updated_at, current_version, content_hash, origin,
          user_modified, source_quality
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
        """,
        (
            title,
            content,
            source.strip(),
            source_url.strip(),
            license_note.strip(),
            join_tags(tags),
            domain_id,
            now,
            now,
            content_hash(content),
            origin,
            user_modified,
            source_quality,
        ),
    )
    db.insert(
        """
        INSERT INTO prompt_versions (prompt_id, version, title, content, note, created_at)
        VALUES (?, 1, ?, ?, ?, ?)
        """,
        (prompt_id, title, content, note, now),
    )
    return prompt_id


def update_prompt(
    prompt_id: int,
    title: str,
    content: str,
    tags: str,
    domain_id: int,
    source: str,
    source_url: str,
    license_note: str,
) -> None:
    prompt = get_prompt(prompt_id)
    if not prompt:
        raise ValueError("提示词不存在")
    title = title.strip()
    content = content.strip()
    if not title or not content:
        raise ValueError("标题和正文不能为空")
    if not get_domain(domain_id):
        raise ValueError("领域不存在")
    changed = title != prompt["title"] or content != prompt["content"]
    now = utc_now_iso()
    db.execute(
        """
        UPDATE prompts
        SET title = ?, content = ?, tags = ?, domain_id = ?, source = ?, source_url = ?,
            license_note = ?, updated_at = ?, content_hash = ?, user_modified = 1
        WHERE id = ?
        """,
        (
            title,
            content,
            join_tags(tags),
            domain_id,
            source.strip(),
            source_url.strip(),
            license_note.strip(),
            now,
            content_hash(content),
            prompt_id,
        ),
    )
    if changed:
        create_version(prompt_id, title, content, "编辑保存")


def delete_prompt(prompt_id: int) -> None:
    if not get_prompt(prompt_id):
        raise ValueError("提示词不存在")
    db.execute("DELETE FROM evaluations WHERE prompt_id = ?", (prompt_id,))
    db.execute("DELETE FROM test_cases WHERE prompt_id = ?", (prompt_id,))
    db.execute("DELETE FROM prompt_versions WHERE prompt_id = ?", (prompt_id,))
    db.execute("DELETE FROM prompts WHERE id = ?", (prompt_id,))


def create_version(prompt_id: int, title: str, content: str, note: str) -> int:
    prompt = get_prompt(prompt_id)
    if not prompt:
        raise ValueError("提示词不存在")
    title = title.strip()
    content = content.strip()
    if not title or not content:
        raise ValueError("标题和正文不能为空")
    version = int(prompt["current_version"]) + 1
    now = utc_now_iso()
    db.insert(
        """
        INSERT INTO prompt_versions (prompt_id, version, title, content, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (prompt_id, version, title, content, note.strip() or f"版本 {version}", now),
    )
    db.execute(
        """
        UPDATE prompts
        SET title = ?, content = ?, current_version = ?, updated_at = ?, content_hash = ?, user_modified = 1
        WHERE id = ?
        """,
        (title, content, version, now, content_hash(content), prompt_id),
    )
    return version


def list_versions(prompt_id: int) -> list[dict]:
    return db.query(
        "SELECT * FROM prompt_versions WHERE prompt_id = ? ORDER BY version DESC",
        (prompt_id,),
    )


def get_version(prompt_id: int, version: int) -> dict | None:
    return db.query_one(
        "SELECT * FROM prompt_versions WHERE prompt_id = ? AND version = ?",
        (prompt_id, version),
    )


def rollback_prompt(prompt_id: int, version: int) -> int:
    target = get_version(prompt_id, version)
    if not target:
        raise ValueError("目标版本不存在")
    prompt = get_prompt(prompt_id)
    if not prompt:
        raise ValueError("提示词不存在")
    if int(prompt["current_version"]) == version and prompt["content"] == target["content"]:
        return version
    return create_version(
        prompt_id,
        target["title"],
        target["content"],
        f"回滚到版本 {version}",
    )


def record_usage(prompt_id: int) -> None:
    db.execute("UPDATE prompts SET usage_count = usage_count + 1 WHERE id = ?", (prompt_id,))


def add_rating(prompt_id: int, stars: int) -> None:
    if stars < 1 or stars > 5:
        raise ValueError("评分须为 1 到 5 星")
    if not get_prompt(prompt_id):
        raise ValueError("提示词不存在")
    db.execute(
        "UPDATE prompts SET rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE id = ?",
        (stars, prompt_id),
    )


def add_test_case(
    name: str,
    input_text: str,
    expected_notes: str,
    prompt_id: int | None = None,
    domain_id: int | None = None,
) -> int:
    name = name.strip()
    if not name:
        raise ValueError("测试用例名称不能为空")
    if prompt_id is None and domain_id is None:
        raise ValueError("测试用例需要关联提示词或领域")
    return db.insert(
        """
        INSERT INTO test_cases (prompt_id, domain_id, name, input_text, expected_notes, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (prompt_id, domain_id, name, input_text.strip(), expected_notes.strip(), utc_now_iso()),
    )


def test_cases_for_prompt(prompt_id: int, domain_id: int | None) -> list[dict]:
    if domain_id:
        return db.query(
            """
            SELECT * FROM test_cases
            WHERE prompt_id = ? OR domain_id = ?
            ORDER BY id DESC
            """,
            (prompt_id, domain_id),
        )
    return db.query(
        "SELECT * FROM test_cases WHERE prompt_id = ? ORDER BY id DESC",
        (prompt_id,),
    )


def get_test_case(case_id: int) -> dict | None:
    return db.query_one("SELECT * FROM test_cases WHERE id = ?", (case_id,))


def delete_test_case(case_id: int) -> None:
    db.execute("UPDATE evaluations SET test_case_id = NULL WHERE test_case_id = ?", (case_id,))
    db.execute("DELETE FROM test_cases WHERE id = ?", (case_id,))


def find_by_hash(digest: str) -> dict | None:
    return db.query_one("SELECT * FROM prompts WHERE content_hash = ? LIMIT 1", (digest,))


def find_by_source_url(source_url: str) -> dict | None:
    if not source_url:
        return None
    return db.query_one("SELECT * FROM prompts WHERE source_url = ? LIMIT 1", (source_url,))
