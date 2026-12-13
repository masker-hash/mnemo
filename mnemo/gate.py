"""写入闸（P0.5，2026-11-24）：规则层。

设计原则：
- 只做"值不值得长期记"的第一道粗筛，不做语义判断（语义留给 LLM 灰区判定）
- 便宜：纯字符串规则，零模型调用，写在编码之前
- 不丢数据：判 drop / inbox 的条目在 on 模式下进 inbox 表保留 30 天，可捞回
- 可回滚：gate.mode = off | shadow | on，shadow 只记录不拦截（上线默认）

三档判定：
    keep   —— 有可复用信息（数字/专名/指令/决策词）
    inbox  —— 像流水，但可能含少量信息，留待事后捞
    drop   —— 寒暄、空话、极短无信息
"""
from __future__ import annotations

import re

PFX = re.compile(r"^\[[^\]]*\]\s*(?:\[[^\]]*\]\s*)?主人说：\s*")
DIGIT = re.compile(r"\d")
LATIN = re.compile(r"[A-Za-z]{2,}")
WORDY = re.compile(r"[\u4e00-\u9fa5]{2,}")

GREETINGS = {
    "好的", "好", "行", "可以", "收到", "嗯", "恩", "哦", "谢谢", "谢了", "感谢",
    "继续", "知道了", "明白", "了解", "晚安", "早安", "在吗", "在不在",
    "ok", "okay", "yes", "no", "hi", "hello",
}

# 决策/指令类词：出现即视为"有信息"，不轻易判流水
DECISION_WORDS = (
    "要", "改", "加", "删", "装", "卸", "配", "设", "定", "换", "建",
    "以后", "记住", "规则", "必须", "不要", "别", "禁止", "只", "一律",
    "预算", "报价", "价格", "方案", "口径", "标准", "版本", "步骤",
)

# 2026-11-28 清库后加：操作日志 vs 规矩。回测 1647 条被删流水后定的判据——
# 区分两者的不是「日期开头」，是「有没有约束力」。主人只留硬规矩和经验教训，
# 「X 已上线 / 部署了 Y」这类纯变更叙述转 inbox 等人工捞；带约束词的即使像日志也 keep。
BIND_WORDS = (
    "铁律", "硬约束", "必须", "禁止", "不许", "严禁", "一律", "不得", "别再", "不要",
    "主人定", "主人拍板", "主人要求", "主人明确", "主人原话", "以后", "记住", "规程", "速查",
    "排障", "解法", "教训", "坑", "注意", "已作废", "不要再", "失败即停", "先问", "先报",
    # 规程类：讲「怎么做」的不是日志
    "用法", "方法", "步骤", "接入方法", "打包", "速查", "必须先", "顺序", "第一件事", "改前必看",
)
CHANGE_WORDS = (
    "上线", "部署", "已完成", "完成", "已修", "修好", "已接", "接入", "新增", "改了", "改为",
    "换成", "迁入", "已集成", "定稿", "通过验证", "实测通过", "已验证",
)
_TECH_MARK = re.compile(r"(?:[A-Za-z0-9_\-]+/[A-Za-z0-9_\-./]+|:\d{4,5}\b|[\w\-]+\.(?:py|sh|ps1|js|html|yml|json|cmd|exe|md)\b|mnemo:\d{8}|docker\s+\w+|/share/|F:\\)")
_DATE_HEAD = re.compile(r"^(?:【?[\[（(]?\s*20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?[^\]）)】]{0,12}[\]）)】]?\s*[：:]?\s*)")


def is_changelog(body: str) -> bool:
    """像不像 AI 写给 AI 的操作日志（无约束力的变更叙述）。"""
    head = body[:220]
    if any(w in head for w in BIND_WORDS):
        return False
    if not any(w in head for w in CHANGE_WORDS):
        return False
    return bool(_DATE_HEAD.search(head)) or len(_TECH_MARK.findall(head)) >= 3

def body_of(content: str) -> str:
    """剥掉事件前缀，得到用户原话。"""
    return PFX.sub("", content or "").strip()


def rule_verdict(content: str, kind: str = "", min_chars: int = 12) -> tuple[str, float, str]:
    """纯规则判定，返回 (verdict, score, reason)。"""
    raw = (content or "").strip()
    if not raw:
        return "drop", 0.0, "empty"
    body = body_of(raw)
    core = re.sub(r"[\s\W_]+", "", body)

    if len(core) < 4:
        return "drop", 0.1, "empty-core"

    # 2026-12-07（T-398）：印象（insight）是 imprint 提炼过的长描写，天生带不出数字、
    # 路径、决策词，原来一律栽在下面的 flow-like（">60 字且无具体信息"）上——151 字的
    # 「印象·某产品」就是被这么判成流水、卡在待审池里没人捞。印象这一类不该再走流水闸。
    if kind == "insight" and len(core) >= 20:
        return "keep", 0.85, "insight"

    # 操作日志（2026-11-28）：无约束力的变更叙述 → inbox，不直入长期库。放在寒暄判定之后、
    # 其余之前：带约束词的短句（"以后别用大众点评"）不能被下面的 short-noinfo 当流水。
    if is_changelog(body):
        return "inbox", 0.5, "changelog"
    if body.lower() in GREETINGS:
        return "drop", 0.15, "greeting"
    if len(core) <= 5 and not DIGIT.search(body) and not LATIN.search(body):
        return "drop", 0.3, "filler"

    has_number = bool(DIGIT.search(body))
    has_latin = bool(LATIN.search(body))
    has_decision = any(w in body for w in DECISION_WORDS)
    has_entity = bool(re.search(r"[A-Za-z0-9]+[:：/\\]", body))  # 路径/端口/键值

    # 短，但带专名/工具名/版本号 → 是"提问或结论"，不是寒暄。落 inbox 保留，别直接掉。
    # 实测误杀样本：`SSH可以用ZG`、`用户名 zg`、`dsh好卡 怎么回事`、`我想用 Magpie`。
    if len(core) < min_chars and not (has_number or has_entity or has_decision or has_latin):
        return "inbox", 0.45, "short-noinfo-inbox"

    # 长且无任何具体信息 → 判流水（只进 inbox，不直接丢）
    if len(body) > 60 and not (has_number or has_latin or has_decision or has_entity):
        return "inbox", 0.5, "flow-like"

    # 事件类但内容很短、只是语气 → inbox
    if kind == "event" and len(body) < 20 and not (has_number or has_decision or has_latin):
        return "inbox", 0.55, "short-event"

    return "keep", 0.9, "ok"
