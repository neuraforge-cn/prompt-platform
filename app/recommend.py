"""按场景内容检索并推荐提示词。

没有大模型密钥时，用本地词项和领域关键词匹配。
有密钥时，先本地召回候选，再请模型重排；模型失败则退回本地结果。
"""

from __future__ import annotations

import logging
import re

from app import library, llm, ranking
from app.classify import DOMAIN_KEYWORDS, classify_domain
from app.evaluation import latest_scores_for_current_versions

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_\-]{1,}")
_STOP = {
    "我", "的", "了", "是", "在", "和", "与", "或", "请", "把", "将", "对", "为", "及",
    "一个", "一些", "这个", "那个", "可以", "需要", "进行", "以及", "如果", "没有",
    "the", "and", "for", "with", "that", "this", "from", "your", "you", "are",
}


def tokenize(text: str) -> list[str]:
    raw = (text or "").strip().lower()
    found: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        token = token.strip().lower()
        if len(token) < 2 or token in _STOP or token in seen:
            return
        seen.add(token)
        found.append(token)

    for word in _WORD.findall(raw):
        add(word)
    for chunk in _CJK.findall(raw):
        if len(chunk) <= 8:
            add(chunk)
        for index in range(len(chunk) - 1):
            add(chunk[index : index + 2])
    return found


def _hits(tokens: list[str], text: str) -> list[str]:
    haystack = (text or "").lower()
    return [token for token in tokens if token in haystack]


def _domain_overlap(scene: str, prompt: dict) -> tuple[int, str]:
    guessed = classify_domain(scene, scene)
    domain = prompt.get("domain_name") or "未分类"
    score = 0
    if guessed not in ("通用", "未分类") and domain == guessed:
        score += 2
    scene_l = scene.lower()
    keywords = DOMAIN_KEYWORDS.get(domain, [])
    matched = [kw for kw in keywords if kw.lower() in scene_l]
    return score + min(3, len(matched)), guessed


def score_prompt(prompt: dict, scene: str, tokens: list[str] | None = None) -> dict:
    tokens = tokens if tokens is not None else tokenize(scene)
    title_hits = _hits(tokens, prompt.get("title") or "")
    tag_hits = _hits(tokens, prompt.get("tags") or "")
    domain_hits = _hits(tokens, prompt.get("domain_name") or "")
    content_hits = _hits(tokens, prompt.get("content") or "")
    domain_score, guessed = _domain_overlap(scene, prompt)
    match = (
        8 * len(title_hits)
        + 5 * len(tag_hits)
        + 4 * len(domain_hits)
        + 2 * min(8, len(content_hits))
        + 3 * domain_score
    )
    reasons = []
    if title_hits:
        reasons.append("标题匹配：" + "、".join(title_hits[:4]))
    if tag_hits:
        reasons.append("标签匹配：" + "、".join(tag_hits[:4]))
    if domain_hits or domain_score:
        reasons.append("领域相关：" + (prompt.get("domain_name") or "未分类"))
    if content_hits:
        reasons.append("正文匹配：" + "、".join(content_hits[:4]))
    item = dict(prompt)
    item["match"] = match
    item["reasons"] = reasons
    item["guessed_domain"] = guessed
    return item


def _local_rank(scene: str, domain_id: int | None, limit: int) -> list[dict]:
    tokens = tokenize(scene)
    latest = latest_scores_for_current_versions()
    scored = []
    for prompt in library.search_prompts(domain_id=domain_id):
        item = score_prompt(prompt, scene, tokens)
        if item["match"] <= 0:
            continue
        ranked = ranking.score_prompt(prompt, latest.get(int(prompt["id"])))
        item["score"] = ranked["score"]
        scored.append(item)
    scored.sort(key=lambda row: (row["match"], row["score"], row["updated_at"], row["id"]), reverse=True)
    return scored[:limit]


def _rerank_with_llm(scene: str, candidates: list[dict], limit: int) -> list[dict]:
    lines = []
    for item in candidates:
        snippet = (item.get("content") or "").replace("\n", " ")[:180]
        lines.append(f"{item['id']}\t{item['title']}\t{item.get('domain_name') or '未分类'}\t{snippet}")
    prompt = f"""你是提示词推荐助手。根据用户场景，从候选里选出最合适的提示词。
只返回 JSON：{{"items":[{{"id":数字,"reason":"中文理由"}}]}}，最多 {limit} 条，按推荐程度排序。
不要编造候选之外的 id。

用户场景：
{scene}

候选（id、标题、领域、正文摘要）：
{chr(10).join(lines)}
"""
    raw = llm.chat(
        [
            {"role": "system", "content": "你只输出 JSON。"},
            {"role": "user", "content": prompt},
        ]
    )
    data = llm._extract_json(raw)
    by_id = {int(item["id"]): item for item in candidates}
    ordered = []
    seen: set[int] = set()
    for row in data.get("items") or []:
        prompt_id = int(row.get("id"))
        if prompt_id in seen or prompt_id not in by_id:
            continue
        item = dict(by_id[prompt_id])
        reason = str(row.get("reason") or "").strip()
        if reason:
            item["reasons"] = [reason]
        item["method"] = "llm"
        ordered.append(item)
        seen.add(prompt_id)
        if len(ordered) >= limit:
            break
    if not ordered:
        raise ValueError("模型没有返回可用推荐")
    return ordered


def recommend_for_scene(scene: str, domain_id: int | None = None, limit: int = 12) -> dict:
    text = (scene or "").strip()
    if not text:
        raise ValueError("请填写场景内容")
    if len(text) > 4000:
        raise ValueError("场景内容请控制在 4000 字以内")
    local = _local_rank(text, domain_id, max(limit, 20))
    method = "rule"
    items = local[:limit]
    if local and llm.llm_configured():
        try:
            items = _rerank_with_llm(text, local[:20], limit)
            method = "llm"
        except Exception:
            logging.exception("场景推荐的大模型重排失败，改用本地匹配")
            items = local[:limit]
            method = "rule"
    for index, item in enumerate(items, start=1):
        item["rank"] = index
        item.setdefault("method", method)
    guessed = classify_domain(text, text)
    return {
        "items": items,
        "method": method,
        "guessed_domain": guessed,
        "tokens": tokenize(text)[:12],
    }
