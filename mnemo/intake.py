# -*- coding: utf-8 -*-
"""入库体检：写入时就判隐私档 + 认规矩（2026-11-28）。

为什么单独一层：这两件事以前都不在写入路径上做，全靠事后扫全库的批处理，出过两种事——
  1) 敏感条在批处理跑到之前一直是 vis:open，门照样原样下发（最长几分钟空窗）
  2) 主人定的铁律被存成普通 fact，检索时被别的东西压下去
     —— legacy-meow 那 42 条铁律就是这么漏的，事后靠人工一个个打标签补

这里只做字符匹配，不调模型，不给写入加延迟。

**改规则注意**：PC 侧 `F:/AI-WORK/接管/vis_classify.py` 已改成从这里 import，
所以本文件是唯一真源。改完传进容器即可，别在两处各写一份。
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------- 隐私三档
# 只认强特征。2026-11-27 的教训：关键词宽匹配在技术语料上误伤极重
# （"体检""token""行程"满屏都是），宁可少判，不可错杀。
#
# 2026-12-04：拆成两档。原来手机号一律判 sealed（「谁都不下发」），
# 12-04 上线 owner 档（「只给主人」）后没同步，后果是新写入的号码连主人自己都查不到。
# 实测 mem_0fcc3ee35f894a8a 的 tags 里 vis:owner 和 vis:sealed 并存，就是这条旧规则打的。
# 现在：主人自己要用到的个人信息 → owner；密码类谁都不该从记忆库拿 → sealed。
OWNER_STRONG = [
    (r"(?:^|\D)1[3-9]\d{9}(?:\D|$)", "手机号"),
    (r"(?<!\d)\d{17}[\dXx](?!\d)", "身份证"),
    (r"微信号?(?:是什么|是多少|叫什么|几号|是|为)?[\s｜|:：=＝]*(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z][-_A-Za-z0-9]{5,19}(?![A-Za-z0-9_\-＝=]))[A-Za-z][-_A-Za-z0-9]{5,19}", "微信号"),
    (r"抖音号?(?:是什么|是多少|叫什么|几号|是|为)?[\s｜|:：=＝]*(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]{4,30}(?![A-Za-z0-9_\-]))[A-Za-z0-9_\-]{4,30}", "抖音号"),
    # 2026-12-05（W4/T-1205-43）：字母型账号。原来的规则只认"数字号码"，微信号、抖音号
    # 这类字母开头的账号一个都盖不住 —— 实测 8 条含微信号/抖音号的记忆全是 vis:open/digest，
    # 普通令牌一问就出。口径与 dry 一致：必须"属性标签 + 分隔符或空白 + 值形状"三件同时成立，
    # 光出现"微信/抖音"两个字不算（技术文档里满屏都是）。值后面不能紧跟字母数字或等号（"微信 PERFIDY=…" 这种配置串靠等号排掉），
    # 用来排掉 `微信 PERFIDY="ntfy:主题名"` 这种部署配置串。全库实测命中恰好 8 行，无误伤。
    # 门牌必须有数字 + 栋/号楼/单元/室，避免"实验室"这类词误伤
    (r"\d+\s*(栋|号楼)|单元\s*\d+|(?<!\d)\d{3,4}\s*室(?!\w)|\d+\s*号院", "住址门牌"),
]

SEALED_STRONG = [
    # 密码类只认"指向某个存放位置"，不认技术讨论里的"密码"二字
    (r"密码[^。\n]{0,24}(mirror\.ps1|\.ps1|vault|~/|见\s*PC|见PC|已脱敏)", "密码存放位置"),
]

# 个人侧分区：进来默认就是整理稿，不给原话
DIGEST_SCOPES = {"persona", "doubao-daily", "doubao-profile", "doubao-pref"}
# 亲属称谓：不强求"我"字头。主人在自己对话里说"老婆决定""媳妇说的"很常见，
# 但"孩子"故意不收 —— 给孩子出作业、买教具是高频工作产出，不该被当成私人事务封掉。
DIGEST_PAT = r"(?:我)?(?:老婆|媳妇|老公|爱人)|我孩子|我儿子|我女儿|我母亲|我父亲"

# 病历/处方这条只在个人侧生效。技术文档里列举"病历/处方/化验单"是家常便饭
# （比如写隐私规则说明本身），2026-11-27 实测被误伤过两条。
MED_PAT = "病史|病历|处方|诊断结果|化验单|主治医生"
# 2026-12-04：补 ext:edgeever。它是记忆库自身的项目文档归档（585 篇交接说明、
# 方案、复盘），性质等同 documents/ops，不是病历来源。不加这里会自伤：
# 「完整交接说明（2/7）（6/7）（7/7）」正文在**列举**「病历/处方/化验单」这些
# 规则关键词，被自己的规则判成 sealed，结果 MCP 端（7790）连「隐私规则怎么设计」
# 都读不到；「记忆库改进方案（1/2）」里"它给的处方不适用"是比喻，同样被误封。
# 实测 2026-12-04：ext:edgeever 585 篇里 4 条因病历命中被封，全部是规则/方案类，
# 无一条真病历。
MED_SKIP_SCOPES = {
    "documents", "ops", "computer", "infra", "mnemo", "code", "work", "AI图库",
    "ext:edgeever",
}

# 2026-12-04：亲属称谓这条也只在个人侧生效。
# ext:edgeever 是记忆库自己的项目文档归档（交接说明、方案、复盘、CONFIG-LOCK
# 分卷），正文里提到家人全是顺带：
#   · CONFIG-LOCK（7/17）表格里的测试用例「老婆的手机号是多少」
#   · CONFIG-LOCK（9/17）M04 答案「老婆的 QQ 备注是家庭智能」
#   · 03-实施与验收（3/4）「答『老婆的文件夹、老公的文件夹、宝宝』」
#   · 04-台账（4/13）一条本地共享盘路径里带着家人的文件夹名
#   · 01-方案-判官改写 / 02-验收记录「家里那面墙改贴墙布，由配偶决定」
# 整篇因提一次家人就降成 digest 会剥掉 meta.raw 原话（实测 23 条候选 100% 带
# raw），是净信息损失，而号码本身已经由 vis_filter 的 known_pii 清单打码兜住了。
# 存量那 23 条本来就被旧规则误判成 open，加这条之后规则与存量对齐，
# 下次重算不会再把它们改下去。
DIGEST_SKIP_SCOPES = MED_SKIP_SCOPES | {"ext:edgeever", "gallery"}
# W1-#109：亲属称谓/病历两条在生产技术语料上误伤。ext:edgeever 单个豁免不够 ——
# ops:mnemo（CONFIG-LOCK 分卷）、bench:（评测语料）同样只是因为顺带提了一句家人
# 就被整篇降成 digest、剥掉原话。改成前缀豁免，与 MED 同口径。
DIGEST_SKIP_PREFIXES = ("ext:", "ops:", "bench:")
MED_SKIP_PREFIXES = ("ext:", "ops:", "bench:")


def _skip_scope(scope, exact, prefixes):
    s = scope or ""
    return s in exact or any(s.startswith(p) for p in prefixes)


def classify_vis(scope: str, title: str, content: str) -> tuple[str, str]:
    """返回 (档位, 为什么)。档位是 open / owner / digest / sealed。

    判定顺序：owner 先于 sealed。同一个号既能算「个人身份信息」又能算「敏感」，
    owner 是更具体的语义（只给主人），sealed 会连主人一起封死。
    """
    text = (title or "") + " " + (content or "")
    for pat, why in OWNER_STRONG:
        if re.search(pat, text, re.I):
            return "owner", why
    for pat, why in SEALED_STRONG:
        if re.search(pat, text, re.I):
            return "sealed", why
    if not _skip_scope(scope, MED_SKIP_SCOPES, MED_SKIP_PREFIXES) and re.search(MED_PAT, text):
        return "sealed", "病历处方"
    if scope in DIGEST_SCOPES:
        return "digest", "scope:" + scope
    if not _skip_scope(scope, DIGEST_SKIP_SCOPES, DIGEST_SKIP_PREFIXES) and re.search(DIGEST_PAT, text):
        return "digest", "亲属称谓"
    return "open", "default"


# ---------------------------------------------------------------- 规矩识别
RULE_WORDS = (
    "铁律", "规矩", "授权", "原则", "纪律", "口径",
    "一律", "必须", "禁止", "不许", "不准",
)
# 只看标题 + 正文前 120 字。规矩类条目的特征词几乎都在开头；
# 往后找会把长文档里顺手提一句"必须"的也算成规矩。
RULE_WINDOW = 120

# 规矩识别只在个人侧 scope 做。技术类文档里"必须""一律""禁止"是行文常态
# （隐私规则说明、SOP、施工方案满屏都是），在那里打 rule-core 等于把整批文档
# 抬成免降权，反而搞乱排序。真正漏判的痛点全在 legacy-meow 这种个人记忆分区。
RULE_SCOPES = {
    "legacy-meow", "free", "default", "note", "persona",
    "doubao-daily", "doubao-profile", "doubao-pref",
}


def looks_like_rule(title: str, content: str) -> str:
    """命中就返回命中的那个词，否则空字符串。"""
    head = (title or "")[:80] + " " + (content or "")[:RULE_WINDOW]
    for w in RULE_WORDS:
        if w in head:
            return w
    return ""


def intake_tags(
    tags, scope: str, kind: str | None, title: str, content: str
) -> tuple[list[str], list[str]]:
    """写入前过一遍：补 vis:* 档位标签、认规矩打 rule-core。

    幂等：同一批标签反复过不会叠加；已有的 vis:* 不会被改写
    （人工改过的档位要尊重，批处理也一样）。
    """
    out = [str(t).strip() for t in (tags or []) if str(t).strip()]
    notes: list[str] = []

    if not any(t.startswith("vis:") for t in out):
        lv, why = classify_vis(scope, title, content)
        out.append("vis:" + lv)
        notes.append(f"vis:{lv}({why})")

    if kind != "rule" and "rule-core" not in out and scope in RULE_SCOPES:
        hit = looks_like_rule(title, content)
        if hit:
            out.append("rule-core")
            notes.append(f"rule-core({hit})")

    return sorted(set(out)), notes
