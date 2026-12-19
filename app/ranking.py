"""提示词排名。公式公开，分数保留一位小数。

综合分 =
  0.40 × 评测分
+ 0.20 × 用户评分
+ 0.15 × 使用分
+ 0.15 × 新鲜度
+ 0.10 × 来源质量

各项都换算到 0–100：
- 评测分：当前版本最近一次评测的综合分；从未评测时取中性先验 50。
- 用户评分：有评分时为 (平均星级 / 5) × 100；无人评分时取 50。
- 使用分：100 × (1 − e^(−使用次数 / 8))。
- 新鲜度：100 × e^(−距上次更新天数 / 30)。
- 来源质量：来源质量系数 × 100。人工与种子为 0.80，公开精选源按来源配置，未知来源为 0.50。

排名按综合分从高到低；同分时最近更新的在前。领域内排名只在该领域的提示词之间计算。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from app.timeutil import parse_iso

WEIGHTS = {
    "evaluation": 0.40,
    "rating": 0.20,
    "usage": 0.15,
    "recency": 0.15,
    "source": 0.10,
}

NEUTRAL = 50.0


def evaluation_component(latest_overall: float | None) -> float:
    if latest_overall is None:
        return NEUTRAL
    return max(0.0, min(100.0, float(latest_overall)))


def rating_component(rating_sum: int, rating_count: int) -> float:
    if rating_count <= 0:
        return NEUTRAL
    average = rating_sum / rating_count
    return max(0.0, min(100.0, (average / 5.0) * 100.0))


def usage_component(usage_count: int) -> float:
    count = max(0, int(usage_count))
    return 100.0 * (1.0 - math.exp(-count / 8.0))


def recency_component(updated_at: str, now: datetime | None = None) -> float:
    current = now or datetime.now(timezone.utc)
    updated = parse_iso(updated_at)
    days = max(0.0, (current - updated).total_seconds() / 86400.0)
    return 100.0 * math.exp(-days / 30.0)


def source_component(source_quality: float | None) -> float:
    quality = 0.5 if source_quality is None else float(source_quality)
    return max(0.0, min(100.0, quality * 100.0))


def score_prompt(prompt: dict, latest_overall: float | None, now: datetime | None = None) -> dict:
    parts = {
        "evaluation": evaluation_component(latest_overall),
        "rating": rating_component(int(prompt.get("rating_sum") or 0), int(prompt.get("rating_count") or 0)),
        "usage": usage_component(int(prompt.get("usage_count") or 0)),
        "recency": recency_component(str(prompt["updated_at"]), now),
        "source": source_component(prompt.get("source_quality")),
    }
    total = sum(WEIGHTS[name] * parts[name] for name in WEIGHTS)
    return {
        "score": round(total, 1),
        "parts": {name: round(value, 1) for name, value in parts.items()},
    }


def rank_prompts(prompts: list[dict], latest_by_id: dict[int, float | None], now: datetime | None = None) -> list[dict]:
    ranked = []
    for prompt in prompts:
        detail = score_prompt(prompt, latest_by_id.get(int(prompt["id"])), now)
        item = dict(prompt)
        item["score"] = detail["score"]
        item["score_parts"] = detail["parts"]
        ranked.append(item)
    ranked.sort(key=lambda row: (row["score"], row["updated_at"], row["id"]), reverse=True)
    for index, item in enumerate(ranked, start=1):
        item["rank"] = index
    return ranked
