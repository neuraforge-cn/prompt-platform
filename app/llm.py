"""可选的 OpenAI 兼容接口。未配置密钥时调用方应走本地回退。"""

from __future__ import annotations

import json
import os
import re

import httpx

DIMENSIONS = ("relevance", "accuracy", "completeness", "clarity", "format_compliance")


def llm_config() -> dict:
    key = (os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    base = (
        os.environ.get("LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "https://api.openai.com/v1"
    ).strip().rstrip("/")
    model = (os.environ.get("LLM_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini").strip()
    return {"configured": bool(key), "base_url": base, "model": model, "api_key": key}


def llm_configured() -> bool:
    return llm_config()["configured"]


def _extract_json(text: str) -> dict:
    text = text.strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("模型没有返回可解析的 JSON")
    data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("模型返回的 JSON 不是对象")
    return data


def chat(messages: list[dict], timeout: float = 40.0) -> str:
    cfg = llm_config()
    if not cfg["configured"]:
        raise RuntimeError("未配置大模型密钥")
    url = cfg["base_url"] + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": 0.2,
    }
    with httpx.Client(timeout=timeout) as client:
        response = client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        body = response.json()
    return body["choices"][0]["message"]["content"]


def evaluate_with_llm(title: str, content: str, test_case: dict | None) -> dict:
    case_text = "无单独测试用例，请按提示词自身是否清楚、可执行来评分。"
    if test_case:
        case_text = (
            f"测试用例名称：{test_case.get('name') or ''}\n"
            f"输入：{test_case.get('input_text') or ''}\n"
            f"期望要点：{test_case.get('expected_notes') or ''}"
        )
    prompt = f"""你是提示词评审员。请只返回一个 JSON 对象，不要 Markdown。
字段：relevance, accuracy, completeness, clarity, format_compliance, rationale。
前五项是 0 到 100 的数字，rationale 是中文书面理由。

提示词标题：{title}
提示词正文：
{content}

{case_text}
"""
    raw = chat(
        [
            {"role": "system", "content": "你只输出 JSON。"},
            {"role": "user", "content": prompt},
        ]
    )
    data = _extract_json(raw)
    scores = {}
    for name in DIMENSIONS:
        value = float(data[name])
        scores[name] = max(0.0, min(100.0, value))
    scores["overall"] = round(sum(scores[name] for name in DIMENSIONS) / len(DIMENSIONS), 1)
    scores["rationale"] = str(data.get("rationale") or "模型未给出理由。")
    scores["method"] = "llm"
    return scores


def improve_with_llm(title: str, content: str, domain: str) -> str:
    prompt = f"""请改写下面这条提示词，使其更适合「{domain or '通用'}」领域的专业使用。
保留原意，补全角色、任务、约束和输出格式。只返回改写后的提示词正文，不要解释。

标题：{title}
原文：
{content}
"""
    text = chat(
        [
            {"role": "system", "content": "你是提示词编辑。只返回改写后的提示词。"},
            {"role": "user", "content": prompt},
        ]
    )
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned)
    if len(cleaned) < 20:
        raise ValueError("模型返回的改写过短")
    return cleaned.strip()
