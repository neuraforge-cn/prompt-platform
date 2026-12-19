"""按关键词把提示词归入行业或专业领域。"""

from __future__ import annotations

DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "金融": [
        "金融", "银行", "证券", "股票", "基金", "投资", "保险", "会计", "审计", "信贷", "理财",
        "finance", "financial", "bank", "stock", "invest", "accounting", "insurance", "trading",
    ],
    "医疗": [
        "医疗", "医生", "医院", "患者", "诊断", "护理", "药", "健康", "临床", "心理",
        "medical", "doctor", "health", "clinical", "patient", "nurse", "dental", "therapy",
    ],
    "教育": [
        "教育", "教师", "学生", "课程", "考试", "学习", "论文", "学术", "培训", "雅思", "托福",
        "education", "teacher", "student", "tutor", "course", "exam", "academic", "ielts",
    ],
    "法律": [
        "法律", "律师", "合同", "诉讼", "合规", "法规", "知识产权", "判例",
        "legal", "lawyer", "law", "contract", "compliance", "attorney",
    ],
    "软件开发": [
        "软件", "代码", "编程", "开发", "程序", "前端", "后端", "数据库", "算法", "终端", "接口",
        "developer", "software", "code", "programming", "python", "javascript", "linux", "sql",
        "api", "devops", "git",
    ],
    "营销": [
        "营销", "广告", "品牌", "文案", "推广", "社交媒体", "增长", "投放",
        "marketing", "advertis", "brand", "copywriter", "seo", "social media",
    ],
    "电商": [
        "电商", "商品", "店铺", "订单", "购物", "零售", "选品", "详情页",
        "ecommerce", "e-commerce", "shop", "product description", "retail", "amazon",
    ],
    "政务": [
        "政务", "政府", "公文", "政策", "公共", "行政", "办事", "通知公告",
        "government", "public policy", "civic", "municipal",
    ],
    "制造": [
        "制造", "工厂", "生产", "工艺", "质量", "供应链", "设备", "工业", "质检",
        "manufactur", "factory", "industrial", "supply chain", "quality control", "production",
    ],
}


def classify_domain(title: str, content: str, tags: str = "") -> str:
    text = f"{title}\n{content}\n{tags}".lower()
    best_name = "通用"
    best_hits = 0
    for name, keywords in DOMAIN_KEYWORDS.items():
        hits = sum(1 for word in keywords if word.lower() in text)
        if hits > best_hits:
            best_hits = hits
            best_name = name
    return best_name if best_hits else "通用"
