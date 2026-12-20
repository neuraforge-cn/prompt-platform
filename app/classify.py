"""按关键词把提示词归入行业或专业领域。

英文关键词按单词边界匹配（允许常见词尾变化），避免 invest 命中 investigated、
api 命中 rapid、exam 命中 example 这类子串误判。标题的权重高于正文。
GPT 合集里每条都带有相同的平台说明文字，分类前会去掉。
"""

from __future__ import annotations

import re

DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "金融": [
        "金融", "银行", "证券", "股票", "基金", "投资", "保险", "会计", "信贷", "财务审计", "理财",
        "财务", "税务", "税收", "贷款", "融资", "估值", "财报", "资产配置",
        "finance", "financial", "bank", "banking", "stocks", "invest", "investing",
        "investment", "investor", "accounting", "accountant", "insurance", "trading", "trader",
        "tax", "taxes", "budget", "loan", "mortgage", "cfo", "invoice", "portfolio", "valuation",
        "cryptocurrency", "crypto", "stock market", "stock analysis", "stock chart", "stock trading", "stocks",
    ],
    "医疗": [
        "医疗", "医生", "医院", "患者", "诊断", "护理", "药品", "药物", "用药", "健康", "临床", "心理",
        "医学", "病症", "症状", "牙医", "口腔", "营养", "疾病",
        "medical", "medicine", "doctor", "physician", "health", "healthcare", "clinical", "patient",
        "nurse", "nursing", "dental", "dentist", "therapy", "therapist", "diagnosis", "symptom",
        "pharmacy", "nutrition",
    ],
    "教育": [
        "教育", "教师", "老师", "学生", "考试", "学习", "论文", "学术", "培训", "雅思", "托福",
        "教学", "教案", "作业", "单词", "英语",
        "education", "educational", "teacher", "student", "tutor", "tutoring", "course", "exam",
        "academic", "ielts", "toefl", "lesson", "curriculum", "homework", "quiz", "study",
    ],
    "法律": [
        "法律", "律师", "合同", "诉讼", "合规", "法规", "知识产权", "判例", "法务",
        "legal", "lawyer", "attorney", "law", "laws", "compliance", "lawsuit",
        "litigation", "regulation", "gdpr", "patent",
    ],
    "软件开发": [
        "软件", "代码", "编程", "程序", "前端", "后端", "数据库", "算法", "终端", "接口", "开发者",
        "程序员", "调试", "运维", "测试用例", "代码评审",
        "developer", "software", "code", "coding", "programming", "programmer", "python",
        "javascript", "typescript", "linux", "sql", "api", "devops", "git", "github", "debug",
        "frontend", "backend", "database", "react", "java", "docker", "kubernetes", "regex",
        "codebase", "repository", "solidity",
    ],
    "营销": [
        "营销", "广告", "品牌", "文案", "推广", "社交媒体", "增长", "投放", "自媒体", "公众号", "短视频",
        "marketing", "advertising", "advertisement", "brand", "branding", "copywriter",
        "copywriting", "seo", "social media", "campaign", "newsletter",
    ],
    "电商": [
        "电商", "商品", "店铺", "订单", "购物", "零售", "选品", "详情页", "网店", "跨境电商",
        "ecommerce", "e-commerce", "shopify", "product description", "product listing", "retail",
        "amazon", "etsy", "dropshipping", "online store",
    ],
    "政务": [
        "政务", "政府", "公文", "政策", "行政审批", "办事指南", "通知公告", "公务员",
        "public policy", "civic", "municipal", "civil servant", "government agency",
    "government document", "government service",
    ],
    "制造": [
        "制造", "供应链", "质检", "生产线", "车间", "设备维护", "生产工艺", "工艺流程",
        "manufacturing", "manufacturer", "factory", "industrial", "supply chain",
        "quality control", "production line", "assembly line",
    ],
}

# 这些短语里的词和领域无关，匹配前先去掉。
_NOISE_PHRASES = [
    "health check", "health checks", "healthcheck",
    "stock photo", "stock photos", "stock photography", "stock image", "stock images",
    "stock footage", "stock video",
    "code interpreter",
    "verb government",
]

_INNER_ROLE = re.compile(r"here is your inner role", re.I)
_GPTS_BOILERPLATE = re.compile(r'you are a "?gpt"?', re.I)

_SUFFIX = r"(?:s|es)?"

# 同一个概念的单复数只算一次。
_CANON = {
    "stocks": "stock", "taxes": "tax", "laws": "law", "investment": "invest", "investing": "invest",
    "investor": "invest", "investors": "invest", "banking": "bank", "trader": "trading",
    "advertisement": "advertising", "coding": "code", "programmer": "programming",
}

# 标题里的这些说法不是领域信号。
_TITLE_NOISE = [
    "curriculum vitae", "smart contract", "smart contracts", "工业设计", "industrial design",
    "patient and", "patient,", "合同工",
]


def _compile(keyword: str) -> re.Pattern:
    kw = keyword.lower()
    if re.search(r"[a-z]", kw):
        parts = [re.escape(p) for p in kw.split(" ")]
        body = r"\s+".join(parts)
        return re.compile(r"(?<![a-z0-9])" + body + _SUFFIX + r"(?![a-z])")
    return re.compile(re.escape(kw))


_COMPILED = {name: [(kw, _compile(kw)) for kw in kws] for name, kws in DOMAIN_KEYWORDS.items()}


def _clean(text: str) -> str:
    text = text.lower()
    for phrase in _NOISE_PHRASES:
        text = text.replace(phrase, " ")
    return text


def _clean_title(title: str) -> str:
    text = _clean(title or "")
    for phrase in _TITLE_NOISE:
        text = text.replace(phrase, " ")
    return text


def _strip_boilerplate(content: str) -> str:
    if _GPTS_BOILERPLATE.search(content[:400]):
        match = _INNER_ROLE.search(content)
        if match:
            return content[match.end():]
    return content


def _scores(text: str) -> dict[str, int]:
    result = {}
    for name, patterns in _COMPILED.items():
        found = set()
        for kw, pat in patterns:
            if pat.search(text):
                found.add(_CANON.get(kw, kw))
        if found:
            result[name] = len(found)
    return result


def _domain_names() -> set[str]:
    return set(DOMAIN_KEYWORDS) | {"通用", "未分类"}


def classify_domain(title: str, content: str, tags: str = "") -> str:
    """按标题判断领域。

    标题通常直接说明提示词扮演的角色或要完成的任务。正文经常只是顺带提到
    某个领域的词（例如「power bank」「health check」「code interpreter」），
    GPT 合集的正文还带有大段与内容无关的平台说明，所以正文和标签不参与判断。
    标题里没有明确领域词，或同时命中多个领域且分不出主次时，归入「通用」。
    """
    scores = _scores(_clean_title(title))
    if not scores:
        return "通用"
    best = max(scores.values())
    winners = [name for name, value in scores.items() if value == best]
    return winners[0] if len(winners) == 1 else "通用"


RECLASSIFY_META_KEY = "domain_reclassify_title_v1"


def reclassify_collected_prompts() -> dict:
    """用当前规则重新归类已采集的提示词，只执行一次。

    只处理采集入库（origin = collected）且 user_modified = 0 的提示词。
    人工新增、编辑、保存新版本、回滚或手动调整过领域的提示词都会被标成
    user_modified = 1，因此不会被改动；内置种子提示词也不处理。
    """
    from app import db, library

    if db.meta_get(RECLASSIFY_META_KEY):
        return {"ran": False, "changed": 0}
    rows = db.query(
        """
        SELECT p.id, p.title, p.content, p.tags, p.domain_id, d.name AS domain_name
        FROM prompts p
        LEFT JOIN domains d ON d.id = p.domain_id
        WHERE p.origin = 'collected' AND p.user_modified = 0
        """
    )
    domain_ids: dict[str, int] = {}
    changed = 0
    for row in rows:
        name = classify_domain(row["title"], row["content"], row["tags"])
        if name == (row["domain_name"] or ""):
            continue
        if name not in domain_ids:
            domain_ids[name] = int(library.ensure_domain(name)["id"])
        tags = row["tags"] or ""
        # 采集时没有标签的提示词，标签就是当时写入的领域名，跟着一起更新。
        if tags.strip() and tags.strip() == (row["domain_name"] or ""):
            tags = name
        db.execute(
            "UPDATE prompts SET domain_id = ?, tags = ? WHERE id = ?",
            (domain_ids[name], tags, row["id"]),
        )
        changed += 1
    db.meta_set(RECLASSIFY_META_KEY, f"changed={changed};checked={len(rows)}")
    return {"ran": True, "changed": changed, "checked": len(rows)}
