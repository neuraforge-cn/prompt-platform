"""保存场景推荐记录、推荐结果，以及 agent 回传的最终整合结果。"""

from __future__ import annotations

import json

from app import db, library
from app.timeutil import utc_now_iso

SOURCE_LABELS = {"web": "页面检索", "mcp": "MCP 调用"}
STATUS_LABELS = {"pending": "待回传", "submitted": "已回传"}
MAX_RESULT_LEN = 20000
MAX_AGENT_LEN = 80


def _domain_name(domain_id: int | None) -> str:
    if not domain_id:
        return ""
    domain = library.get_domain(int(domain_id))
    return domain["name"] if domain else ""


def _parse_reasons(raw: str) -> list[str]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item).strip()]


def save_run(scene: str, domain_id: int | None, result: dict, source: str, agent_name: str = "") -> int:
    items = result.get("items") or []
    now = utc_now_iso()
    run_id = db.insert(
        """
        INSERT INTO recommend_runs (
          scene, domain_id, domain_name, method, guessed_domain, source, agent_name,
          status, item_count, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
        """,
        (
            scene.strip(),
            domain_id,
            _domain_name(domain_id),
            str(result.get("method") or ""),
            str(result.get("guessed_domain") or ""),
            source if source in SOURCE_LABELS else "web",
            (agent_name or "").strip()[:MAX_AGENT_LEN],
            len(items),
            now,
        ),
    )
    for item in items:
        db.execute(
            """
            INSERT INTO recommend_results (
              run_id, prompt_id, rank, title, domain_name, version, match, score, reasons, content, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                int(item["id"]) if item.get("id") is not None else None,
                int(item.get("rank") or 0),
                str(item.get("title") or ""),
                str(item.get("domain_name") or "未分类"),
                int(item.get("current_version") or item.get("version") or 1),
                int(item.get("match") or 0),
                float(item.get("score") or 0),
                json.dumps(item.get("reasons") or [], ensure_ascii=False),
                str(item.get("content") or ""),
                str(item.get("source") or ""),
            ),
        )
    return run_id


def _decorate_run(row: dict) -> dict:
    item = dict(row)
    item["source_label"] = SOURCE_LABELS.get(item.get("source") or "", item.get("source") or "")
    item["status_label"] = STATUS_LABELS.get(item.get("status") or "", item.get("status") or "")
    return item


def get_run(run_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM recommend_runs WHERE id = ?", (run_id,))
    return None if row is None else _decorate_run(row)


def list_results(run_id: int) -> list[dict]:
    rows = db.query(
        "SELECT * FROM recommend_results WHERE run_id = ? ORDER BY rank ASC, id ASC",
        (run_id,),
    )
    items = []
    for row in rows:
        item = dict(row)
        item["reasons"] = _parse_reasons(item.get("reasons") or "[]")
        item["id"] = item.get("prompt_id")
        item["current_version"] = item.get("version")
        items.append(item)
    return items


def get_feedback(run_id: int) -> dict | None:
    return db.query_one("SELECT * FROM recommend_feedback WHERE run_id = ?", (run_id,))


def get_run_detail(run_id: int) -> dict | None:
    run = get_run(run_id)
    if run is None:
        return None
    run["results"] = list_results(run_id)
    run["feedback"] = get_feedback(run_id)
    return run


def list_runs(status: str = "", source: str = "", q: str = "") -> list[dict]:
    clauses = []
    params: list = []
    if status in STATUS_LABELS:
        clauses.append("r.status = ?")
        params.append(status)
    if source in SOURCE_LABELS:
        clauses.append("r.source = ?")
        params.append(source)
    text = (q or "").strip()
    if text:
        clauses.append("(r.scene LIKE ? OR r.agent_name LIKE ? OR r.guessed_domain LIKE ?)")
        like = f"%{text}%"
        params.extend([like, like, like])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.query(
        f"""
        SELECT r.*, f.integrated_result, f.prompt_id AS chosen_prompt_id, f.created_at AS feedback_at
        FROM recommend_runs r
        LEFT JOIN recommend_feedback f ON f.run_id = r.id
        {where}
        ORDER BY r.id DESC
        """,
        params,
    )
    return [_decorate_run(row) for row in rows]


def count_runs() -> dict:
    total = db.query_one("SELECT COUNT(*) AS n FROM recommend_runs") or {"n": 0}
    pending = db.query_one("SELECT COUNT(*) AS n FROM recommend_runs WHERE status = 'pending'") or {"n": 0}
    submitted = db.query_one("SELECT COUNT(*) AS n FROM recommend_runs WHERE status = 'submitted'") or {"n": 0}
    return {"total": int(total["n"]), "pending": int(pending["n"]), "submitted": int(submitted["n"])}


def submit_feedback(
    run_id: int,
    integrated_result: str,
    agent_name: str = "",
    prompt_id: int | None = None,
    require_agent: bool = False,
) -> dict:
    run = get_run(run_id)
    if run is None:
        raise ValueError("推荐记录不存在")
    text = (integrated_result or "").strip()
    if not text:
        raise ValueError("请回传提示词在对应 agent 中的最终整合结果")
    if len(text) > MAX_RESULT_LEN:
        raise ValueError("最终整合结果请控制在 20000 字以内")
    agent = (agent_name or run.get("agent_name") or "").strip()
    if require_agent and not agent:
        raise ValueError("请填写对应的 agent 名称")
    if len(agent) > MAX_AGENT_LEN:
        raise ValueError("agent 名称请控制在 80 字以内")
    chosen = None
    if prompt_id is not None:
        chosen = int(prompt_id)
        allowed = {int(item["prompt_id"]) for item in list_results(run_id) if item.get("prompt_id") is not None}
        if chosen not in allowed:
            raise ValueError("选用的提示词不在这次推荐结果中")
    now = utc_now_iso()
    existing = get_feedback(run_id)
    if existing:
        db.execute(
            """
            UPDATE recommend_feedback
            SET prompt_id = ?, agent_name = ?, integrated_result = ?, created_at = ?
            WHERE run_id = ?
            """,
            (chosen, agent, text, now, run_id),
        )
    else:
        db.execute(
            """
            INSERT INTO recommend_feedback (run_id, prompt_id, agent_name, integrated_result, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, chosen, agent, text, now),
        )
    db.execute(
        "UPDATE recommend_runs SET status = 'submitted', agent_name = ?, submitted_at = ? WHERE id = ?",
        (agent, now, run_id),
    )
    detail = get_run_detail(run_id)
    if detail is None:
        raise ValueError("推荐记录不存在")
    return detail
