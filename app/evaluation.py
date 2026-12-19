"""提示词评测：有密钥时走大模型，否则使用规则检查，并支持人工打分。"""

from __future__ import annotations

import re

from app import db, llm
from app.timeutil import utc_now_iso

DIMENSIONS = ("relevance", "accuracy", "completeness", "clarity", "format_compliance")
DIMENSION_LABELS = {
    "relevance": "相关性",
    "accuracy": "准确性",
    "completeness": "完整性",
    "clarity": "清晰度",
    "format_compliance": "格式符合度",
}

ROLE_MARKERS = ("你是", "你将", "扮演", "充当", "作为", "assume", "you are", "act as", "imagine")
TASK_MARKERS = ("请", "需要", "任务", "目标", "输出", "write", "provide", "explain", "generate")
FORMAT_MARKERS = ("格式", "json", "表格", "列表", "markdown", "分点", "步骤", "输出为", "bullet", "table")
CONSTRAINT_MARKERS = ("不要", "不得", "必须", "仅", "只", "避免", "不确定", "不要编造", "do not", "must", "only", "never")
VAGUE_MARKERS = ("随便", "看着办", "你懂的", "whatever", "something")


def _clamp(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in markers)


def _tokens(text: str) -> set[str]:
    parts = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z]{3,}", text.lower())
    return set(parts)


def rule_evaluate(title: str, content: str, domain: str = "", test_case: dict | None = None) -> dict:
    text = f"{title}\n{content}".strip()
    length = len(content.strip())

    relevance = 48.0
    if domain and domain not in ("通用", "未分类") and domain in text:
        relevance += 18
    if test_case:
        expected = _tokens(f"{test_case.get('name', '')} {test_case.get('input_text', '')} {test_case.get('expected_notes', '')}")
        prompt_tokens = _tokens(text)
        if expected:
            overlap = len(expected & prompt_tokens) / len(expected)
            relevance += 30 * overlap
        else:
            relevance += 8
    else:
        relevance += 10
    if _contains_any(text, ROLE_MARKERS):
        relevance += 8

    accuracy = 50.0
    if _contains_any(text, CONSTRAINT_MARKERS):
        accuracy += 18
    if "不确定" in text or "不要编造" in text or "do not invent" in text.lower():
        accuracy += 12
    if _contains_any(text, VAGUE_MARKERS):
        accuracy -= 20
    if test_case and (test_case.get("expected_notes") or "").strip():
        notes = _tokens(test_case["expected_notes"])
        if notes:
            accuracy += 16 * (len(notes & _tokens(text)) / len(notes))

    completeness = 35.0
    if length >= 40:
        completeness += 12
    if length >= 120:
        completeness += 12
    if length >= 280:
        completeness += 8
    if _contains_any(text, ROLE_MARKERS):
        completeness += 10
    if _contains_any(text, TASK_MARKERS):
        completeness += 10
    if _contains_any(text, FORMAT_MARKERS):
        completeness += 8
    if length < 20:
        completeness -= 20

    clarity = 46.0
    sentences = [part for part in re.split(r"[。！？.!?\n]+", content) if part.strip()]
    if sentences:
        avg = sum(len(part) for part in sentences) / len(sentences)
        if 8 <= avg <= 80:
            clarity += 22
        elif avg < 8:
            clarity += 8
        else:
            clarity += 6
    if content.count("\n") >= 2:
        clarity += 10
    if length > 4000:
        clarity -= 8
    if re.search(r"(.)\1{8,}", content):
        clarity -= 15

    format_score = 40.0
    if _contains_any(text, FORMAT_MARKERS):
        format_score += 28
    if re.search(r"(^|\n)\s*([-*]|\d+[\.、])\s+", content):
        format_score += 12
    if "```" in content or "JSON" in content or "json" in content:
        format_score += 8
    if test_case and "格式" in (test_case.get("expected_notes") or ""):
        format_score += 6 if _contains_any(text, FORMAT_MARKERS) else -8

    scores = {
        "relevance": _clamp(relevance),
        "accuracy": _clamp(accuracy),
        "completeness": _clamp(completeness),
        "clarity": _clamp(clarity),
        "format_compliance": _clamp(format_score),
    }
    scores["overall"] = round(sum(scores[name] for name in DIMENSIONS) / len(DIMENSIONS), 1)
    reasons = []
    reasons.append("已检查角色设定、任务说明、约束条件和输出格式。")
    if test_case:
        reasons.append(f"对照测试用例「{test_case.get('name') or '未命名'}」计算了要点重合。")
    else:
        reasons.append("本次没有指定测试用例，相关性按领域词和提示词自身完整度估计。")
    if not llm.llm_configured():
        reasons.append("当前未配置大模型密钥，本次使用规则评测。可在提示词页补充人工评分。")
    scores["rationale"] = "".join(reasons)
    scores["method"] = "rule"
    return scores


def normalize_manual(scores: dict, rationale: str) -> dict:
    result = {}
    for name in DIMENSIONS:
        result[name] = _clamp(float(scores[name]))
    result["overall"] = round(sum(result[name] for name in DIMENSIONS) / len(DIMENSIONS), 1)
    result["rationale"] = rationale.strip() or "人工评分，未填写理由。"
    result["method"] = "manual"
    return result


def fallback_improvement(title: str, content: str, domain: str) -> str:
    body = content.strip()
    additions = []
    if not _contains_any(body, ROLE_MARKERS):
        role = domain if domain and domain not in ("通用", "未分类") else "该任务"
        additions.append(f"你是一名熟悉「{role}」的专业助手。")
    if not _contains_any(body, CONSTRAINT_MARKERS):
        additions.append("约束：只依据已知信息作答；不确定时明确说明，不要编造事实、数据或出处。")
    if not _contains_any(body, FORMAT_MARKERS):
        additions.append("输出格式：先给出结论，再分点说明依据、步骤和需要用户补充的信息。")
    if additions:
        return body + "\n\n" + "\n".join(additions)
    return (
        body
        + "\n\n请在回答末尾用三句话复述：结论、关键依据、仍需确认的问题。"
    )


def save_evaluation(prompt_id: int, version: int, result: dict, test_case_id: int | None) -> int:
    return db.insert(
        """
        INSERT INTO evaluations (
          prompt_id, version, method, relevance, accuracy, completeness, clarity,
          format_compliance, overall, rationale, test_case_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            prompt_id,
            version,
            result["method"],
            result["relevance"],
            result["accuracy"],
            result["completeness"],
            result["clarity"],
            result["format_compliance"],
            result["overall"],
            result["rationale"],
            test_case_id,
            utc_now_iso(),
        ),
    )


def latest_evaluation(prompt_id: int, version: int | None = None) -> dict | None:
    if version is None:
        return db.query_one(
            "SELECT * FROM evaluations WHERE prompt_id = ? ORDER BY id DESC LIMIT 1",
            (prompt_id,),
        )
    return db.query_one(
        "SELECT * FROM evaluations WHERE prompt_id = ? AND version = ? ORDER BY id DESC LIMIT 1",
        (prompt_id, version),
    )


def evaluation_history(prompt_id: int) -> list[dict]:
    return db.query(
        "SELECT * FROM evaluations WHERE prompt_id = ? ORDER BY id DESC",
        (prompt_id,),
    )


def latest_scores_for_current_versions() -> dict[int, float | None]:
    rows = db.query(
        """
        SELECT p.id AS prompt_id, e.overall AS overall
        FROM prompts p
        LEFT JOIN evaluations e ON e.id = (
          SELECT e2.id FROM evaluations e2
          WHERE e2.prompt_id = p.id AND e2.version = p.current_version
          ORDER BY e2.id DESC LIMIT 1
        )
        """
    )
    return {int(row["prompt_id"]): (None if row["overall"] is None else float(row["overall"])) for row in rows}
