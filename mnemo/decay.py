# -*- coding: utf-8 -*-
"""留存度 R 的算法：分类型半衰期（M2）+ 命中只回一点血（M1）。

为什么单独拆一个文件：R 原来只有"从现在往回算"一个公式，
而命中会把 last_access_at 刷成现在，等价于"一碰就满血"——
所以 1733 条永远停在 0.99 以上，衰减从来没发生过。

现在把 R 改成递归式（不加字段、不改表结构）：

    R(t)  = R_已存 × exp(-Δt / S)          Δt = t - 锚点
    S     = (U + F + 0.5) × 半衰期          U=重要性, F=频次(0..1)
    锚点   = max(last_access_at, 上一轮 gc 时间)
    命中   = min(1, R(t) + 回血(历史命中次数))

    U = importance
    F = min(1, ln(1+access_count) / 3)
    回血 = 0.15 / (1 + 0.3 × ln(历史命中次数 + 1))

两点必须一起看，否则会重复衰减：
1) gc 每轮都会把新 R 写回全库，但**不会**改 last_access_at。
   所以对"这轮没被碰过"的行，R 的写入时刻是上一轮 gc 时间，锚点必须取它；
   否则每跑一次 gc 就按"距上次访问"重扣一遍，衰减会翻倍。
2) 规程（rule/procedure）和身份（identity）半衰期给 None = 永不衰减。
   规矩要一直遵守，不能因为没人问就自己掉下去。
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

# M2：默认分类型半衰期（天）。None = 不衰减。
# policy 表里的 half_life_by_kind 可以整体覆盖；没写进 map 的类型回落到
# half_life_days（现在是 90 天）。
KIND_HALF_LIFE: dict[str, float | None] = {
    "event": 30.0,        # 事情过去了就过去了
    "fact": 120.0,        # 事实会变，但变得慢
    "insight": 180.0,     # 经验越久越值钱
    "decision": 120.0,
    "procedure": None,    # 规程：永不衰减
    "rule": None,         # 铁律：永不衰减
    "identity": None,     # 身份（我叫什么、家里几个人）：永不衰减
    "preference": 180.0,
    "note": 90.0,
    "project": 120.0,
    "reference": 180.0,
    "status": 90.0,
    "doc": 365.0,         # 知识库：慢衰减（"不进召回"是检索侧的事，另议）
    "doc_chunk": 365.0,
    # 2026-12-11（待办四十五）：以下 7 种原来**不在表里**，全靠 half_life_days 兜底。
    # 线上兜底值恰好是 180 天，所以看着没毛病 —— 这是"碰巧对"，不是"设计对"：
    # 容器 env 里 MNEMO_HALF_LIFE_DAYS 一度是 21 天，只要有人把 half_life_days 调小，
    # lesson/conclusion/pitfall/reading/diary 这几类"经验与史料"立刻被快遗忘，
    # 而 stats 一个字都不报（尺子 86 条金标目前一条都不落在这些 kind 上，
    # 所以这种损伤连分数都看不出来）。现在显式写死，不再依赖兜底值。
    "lesson": 365.0,      # 教训：越久越该记住
    "conclusion": 365.0,  # 结论
    "pitfall": 365.0,     # 踩过的坑
    "reading": 365.0,     # 读书记录
    "diary": 365.0,       # 日记：个人史料
    "alert": 90.0,        # 告警：有时效，留着但让它沉
    "task": 90.0,         # 任务：办完就该沉
}

HIT_BUMP_BASE = 0.15   # 第一次命中回 0.15
HIT_BUMP_K = 0.3       # 边际递减系数


def _parse(ts: str | None) -> datetime | None:
    """解析库里的时间戳。

    2026-12-13（第 23 层）：原来只认 `%Y-%m-%dT%H:%M:%SZ` 一种写法，解析失败就
    返回 None、`days_since` 兜成 0 天 —— 等于"这条刚被访问过"，衰减**静默停止**。
    实测撞上：任何用 SQL `datetime()` 写回的时间（`2025-12-11 16:24:56`，空格分隔）
    都会让整库的 R 停在 0.99，遗忘永远不发生。这是最坏的失败方式：不报错、只不干活。
    现在改成宽容解析：严格格式优先，再试 ISO（支持空格、时区、微秒），最后试几个常见写法。
    """
    if not ts:
        return None
    s = str(ts).strip()
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00") if s.endswith("Z") else s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def days_since(ts: str | None, now: datetime) -> float:
    dt = _parse(ts)
    if not dt:
        return 0.0
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def later_iso(*candidates: str | None) -> str | None:
    """取最晚的时间戳，返回统一格式（`%Y-%m-%dT%H:%M:%SZ`）。

    2026-12-13：原来直接按字符串比大小——格式不统一时（空格 vs T）会选错；
    而选错 anchor 的后果是"少衰减"或"多衰减"，都不可见。改成先解析再比，
    解析不了的原样参与比较（保守，不丢数据）。
    """
    vals = [c for c in candidates if c]
    if not vals:
        return None
    parsed = [(d, c) for c in vals for d in [_parse(c)] if d]
    if parsed:
        return max(parsed, key=lambda x: x[0])[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    return max(vals)


def half_life_map(policy: dict | None) -> dict[str, float | None]:
    """从 policy 读分类型表；没配就用内置默认。JSON 里 null 表示不衰减。"""
    raw = (policy or {}).get("half_life_by_kind")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = None
    out: dict[str, float | None] = dict(KIND_HALF_LIFE)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v is None:
                out[str(k)] = None
            else:
                try:
                    out[str(k)] = float(v)
                except (TypeError, ValueError):
                    pass
    return out


def half_life_for(kind: str | None, hmap: dict[str, float | None], fallback: float) -> float | None:
    if kind in hmap:
        return hmap[kind]
    return float(fallback)


IDLE_F_HALF_DAYS = 30.0   # 历史热度 F 的荒废半衰：30 天没碰，F 折到 0.37，90 天折到 0.05


def sigma(importance: float, access_count: int, half_life: float, temperature: float = 1.0,
          idle_days: float = 0.0, idle_half: float = IDLE_F_HALF_DAYS) -> float:
    """有效时间尺度 S = (U + F + 0.5) × 半衰期。

    2026-12-05（T-1205-136）：F 原本只用累计 access_count，是"只增不减"的历史热度——
    一旦热过就永久慢衰减，等于把"后来再没人碰"这件事全抹掉了。这跟艾宾浩斯的本意相反：
    遗忘曲线平不平，取决于"现在还复不复习"，不是"当年复习过多少次"。
    所以给 F 再乘一个荒废折扣 exp(-闲置天数 / 30)：热过但荒了 30 天，F 只剩三成七；
    一直有人用，idle≈0，折扣≈1，行为与改动前一致。
    """
    u = float(importance if importance is not None else 0.5)
    f = min(1.0, math.log1p(float(access_count or 0)) / 3.0)
    if idle_days > 0.0 and f > 0.0:
        f *= math.exp(-float(idle_days) / max(1.0, float(idle_half)))
    return max(0.5, (u + f + 0.5) * float(half_life) * float(temperature))


def climb(current: float, prior_hits: int, scale: float = 1.0) -> float:
    """命中回血：0.15 / (1 + 0.3×ln(历史命中次数+1))，第 1 次 0.15、第 10 次约 0.088、第 30 次约 0.075。

    只加不减地封顶在 1.0：回血是"加一点"，不是"重置"。次数越多加得越少，
    这就是治"越热越热"的地方。
    """
    n = max(0, int(prior_hits or 0))
    bump = HIT_BUMP_BASE / (1.0 + HIT_BUMP_K * math.log(n + 1.0))
    return min(1.0, float(current) + bump * float(scale))


def decayed(
    row: dict,
    now: datetime,
    half_life: float | None,
    anchor: str | None = None,
    temperature: float = 1.0,
) -> float:
    """把已存的 R 按时间衰减到 now。half_life=None 表示不衰减，原样返回。"""
    base = row.get("retention")
    base = 1.0 if base is None else max(0.0, float(base))
    if base <= 0.0:
        return 0.0
    if half_life is None:
        return min(1.0, base)
    last = anchor or row.get("last_access_at") or row.get("updated_at") or row.get("created_at")
    dt = days_since(last, now)
    if dt <= 0.0:
        return min(1.0, base)
    s = sigma(row.get("importance"), row.get("access_count"), half_life, temperature,
              days_since(row.get("last_access_at") or row.get("created_at"), now))
    return min(1.0, base * math.exp(-dt / s))


# ---------------------------------------------------------------- M3 置信度
# 按 source 判来源，判不出来的一律 0.8（不猜）。
# 三类对得上才给：用户原话 0.9 / 文档摘录 0.75 / 模型推断 0.6。
CONF_USER = 0.9
CONF_DOC = 0.75
CONF_MODEL = 0.6
CONF_DEFAULT = 0.8

_SRC_USER = {
    "user", "manual", "mcp", "dsh-pc",       # dsh-pc 的正文是"主人说：……"，是原话
}
_SRC_DOC = {
    "mnemon-doc", "http", "index-ledger",    # 文档摘录 / 抓下来的页面 / 文件索引台账
}
_SRC_MODEL = {
    "reflection", "mnemon:agent", "dsh-nas",  # 夜间聚合、助手自述、人格侧观察
}
# 迁移过来的老库：内容不是这个库自己长出来的，来源不可考，保留默认 0.8，不硬归类。
_SRC_MIGRATED_PREFIX = ("mnemon:meow-memory", "mnemon-manual", "backup-cron")


def confidence_for_source(source: str | None) -> float:
    s = str(source or "").strip()
    if not s:
        return CONF_DEFAULT
    if s in _SRC_USER:
        return CONF_USER
    if s in _SRC_DOC:
        return CONF_DOC
    if s in _SRC_MODEL:
        return CONF_MODEL
    if any(s.startswith(p) for p in _SRC_MIGRATED_PREFIX):
        return CONF_DEFAULT
    return CONF_DEFAULT


DEFAULT_RECENCY = {"d7": 1.0, "d30": 0.95, "d90": 0.85, "d180": 0.7, "old": 0.5}
EXEMPT_SCOPES = ("owner", "persona", "family")


def _recency_base(row: dict, policy: dict, now: datetime | None = None) -> float:
    """2026-12-05（T-1205-97）：把「多久没被用到」显式折进检索排序。

    为什么不复用 retention：R 走半衰期（fact 120 天），实测全库均值 0.996，
    从 1.0 掉到 cold 阈值 0.35 要 130 天以上；而检索里原来的遗忘项是
    0.88 + 0.12R，最多只打 12% 折 —— 等于「忘不忘都一样」。这里改成显式分档：
    30 天没动就真打折，档位写在 policy 里，可调、可回滚、可单测。

    基准取 max(last_access_at, created_at)。last_access_at 只在显式反馈与改写时写
    （检索写库 2026-11-27 起 touch=false，就是为了防自动回放把访问计数刷成假热度），
    所以它代表「最后一次确认被用到」，比 created_at 更准。

    豁免：规矩/规程/身份永不衰减（规矩不能因为没人问就自己掉下去）、pinned 不动、
    owner / persona / family 三个私域不压（主人本人的事、家人、人格设定不该被时间挤掉）。
    """
    if not (policy.get("recency_enabled", True)):
        return 1.0
    if not isinstance(row, dict):
        return 1.0
    if row.get("pinned"):
        return 1.0
    kind = (row.get("kind") or "").strip()
    exempt_kinds = policy.get("recency_no_decay_kinds") or ["rule", "procedure", "identity"]
    if kind in exempt_kinds:
        return 1.0
    if (row.get("scope") or "") in EXEMPT_SCOPES:
        return 1.0
    now = now or datetime.now(timezone.utc)
    # 2026-12-05（T-1205-125）：没有任何访问记录的条目不按天折价。
    # 理由：access_count 只有 5.4% 的条目有值（注入记账只覆盖最终 Top N），
    # 拿 5% 的样本给 95% 的条目判「被冷落」，是没证据就下判决。
    # 「从来没被用过」只说明还没轮到，不说明不需要；而「用过之后一年没用」
    # 确实比「用过之后一个月没用」更该淡出——两种情况的证据强度不一样。
    # 所以未访问条目给一个固定温和折价（policy: recency_unseen_factor，默认 0.95），
    # 不随时间加深；一旦被注入记过一次，就进入下面正常的分档曲线。
    # 兜底不变：真正长期无用的条目仍由 retention 半衰期 + cold/archive 阈值 + 容量淘汰处理。
    if not row.get("last_access_at"):
        try:
            return float(policy.get("recency_unseen_factor", 0.95))
        except Exception:
            return 0.95
    base = row.get("last_access_at") or row.get("created_at") or ""
    # 取整天数：created_at 存到秒，now 带微秒，直接比浮点会把「正好 7 天」算成 7.0001，
    # 掉进下一档（实测 7 天给了 0.95、30 天给了 0.85）。
    age = int(days_since(base, now))
    table = policy.get("recency_discount") or DEFAULT_RECENCY
    try:
        if age <= 7:
            return float(table.get("d7", 1.0))
        if age <= 30:
            return float(table.get("d30", 0.95))
        if age <= 90:
            return float(table.get("d90", 0.85))
        if age <= 180:
            return float(table.get("d180", 0.7))
        return float(table.get("old", 0.5))
    except Exception:
        return 1.0


def recency_factor(row: dict, policy: dict, now: datetime | None = None) -> float:
    """时近折价 + **原话豁免地板**（2026-12-14，T-1214A）。

    为什么加这层地板：`_recency_base` 的档位是"多久没被读到就折多少"，
    它假定"越久没被用到越不重要"。这对**提炼稿**成立，对**带原话的条**不成立——
    主人三个月前亲口说的那句话，不会因为没人问就变得没那么真；把它折到 0.5，
    一条昨天写的泛泛之谈就能把它顶下去，尺子里"早年的具体事实"那几道就是这么丢的。

    参考做法（不是抄代码）：anima-brain 的原始证据层显式不按新近度降权，时近只作用于
    事实/摘要那一路。我们不拆两层（代价太大），先用**地板**逼近：凡 `raw` 非空的条目，
    时近折价不低于 `policy.recency_raw_floor`（默认 0.9）。
    为什么是地板不是 1.0：完全没有时近信号也不行——一条原话可能属于早年的琐事，
    让它在"今天问的这件事"上压过刚写进去的答案同样不对。0.9 只削掉最狠的 30~50% 折价。

    回滚：`policy` 里把 `recency_raw_floor` 置 1.0 = 原话完全不折；置 0 = 关掉这层地板，
    回到 12-05 的纯档位行为。两侧都能用 `/v1/policy/{key}` 直接改，不用发版。
    """
    f = _recency_base(row, policy, now)
    try:
        has_raw = isinstance(row, dict) and bool(str(row.get("raw") or "").strip())
    except Exception:                              # noqa: BLE001
        has_raw = False
    if not has_raw:
        return f
    try:
        floor = float(policy.get("recency_raw_floor", 0.9))
    except Exception:                              # noqa: BLE001
        floor = 0.9
    if floor > 0 and f < floor:
        return floor
    return f
