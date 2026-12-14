"""健康探针与面板聚合：/health、/v1/panel/{part}（2 条路由）。

2026-12-12（结构收口第十七刀）：从 api.create_app 搬出来。

为什么单拎这一块：`/health` 是唯一一条「被外部定时器反复打、而且绝不许阻塞」的路由。
2026-12-10 的复盘就写在原处：压测时探针自己排在队尾，容器 2 核常态节流（nr_throttled ≈ 10%），
原来的实现过期时在请求线程里全库计数 → 探活成了压测里最先喘不过气的那个。
现在的约定是「请求线程永远立刻返回上一次的值 + 新鲜度秒数，过期只起后台线程去刷」。

把这段独立出来后，任何人都能在同一屏里看到「为什么不能在这里同步查库」。
`/v1/stats` 才是要同步准数的地方（上线闸门看的是它）。

依赖：store、settings、auth、lat_snapshot（检索体检）、profile（抽取体检）、版本常量。
路径、字段、缓存策略（10 秒 / 后台刷新 / busy 去重）一字未改。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from fastapi import Depends

from . import ratelimit as _rl
from . import profile_backlog as _bl
from . import llmfallback as _lf
from .search_chan import alias_stats as _alias_stats
from .write_ops import dedupe_stats as _dedupe_stats

log = logging.getLogger("mnemo.api_health")


def register_health(app, *, store, settings, auth, panel_agg_impl, lat_snapshot,
                    profile, version, schema_version) -> None:
    st = store
    _lat_snapshot = lat_snapshot
    _profile = profile
    _VERSION = version
    _SCHEMA_VERSION = schema_version
    _panel_agg = panel_agg_impl

    # ---------------------------------------------------------------- 面板聚合（只读）
    @app.get("/v1/panel/{part}", dependencies=[Depends(auth)])
    def panel_agg(part: str, limit: int = 160, hours: int = 48, days: int = 0) -> dict[str, Any]:
        """薄包装：实现在 panel_ops.py（2026-12-12 结构收口第二刀，纯搬家、逻辑未改）。"""
        return _panel_agg(settings, part, limit, hours, days)

    # 2026-12-10（S-1210 夜）：健康探针绝不许阻塞。
    # 复盘：压测时 /health 不响应、请求排队、重启就好了，可日志里没有 traceback、RestartCount=0、
    # OOMKilled=false —— 说明进程没崩，是**探针自己排在队尾**：容器只有 2 核（NanoCpus=2e9），
    # 实测 cgroup 已经常态节流（nr_throttled 7506/75449 ≈ 10% 的周期被限流，累计 868 秒），
    # 而这条探针每 60 秒来一次、超时 20 秒、连着 3 次失败就标 unhealthy。
    # 原来的 health() 过期时**在请求线程里**全库计数（0.3~1.2 秒，被 CPU 抢光时更久），
    # 于是"探活"这件事本身成了压测里最先喘不过气的那个。
    # 改法：缓存过期只起后台线程去刷，请求线程永远立刻返回上一次的值（附带新鲜度秒数）。
    # 想同步拿准数的是 /v1/stats，不是 /health —— 上线脚本也是用它判 vis.ok。
    _HEALTH_CACHE = {"t": 0.0, "counts": None, "busy": False, "profile_rows": None}

    def _refresh_health_counts() -> None:
        if _HEALTH_CACHE["busy"]:
            return
        _HEALTH_CACHE["busy"] = True
        try:
            _HEALTH_CACHE["counts"] = st.stats()["counts"]
            # 2026-12-11：档案表在当前有效行数。切 profile.extract=on 之后
            # 「表有没有真的涨」只能靠这个数一眼看出来，不然得进容器查库。
            try:
                _HEALTH_CACHE["profile_rows"] = st.db.q1(
                    "SELECT COUNT(*) AS n FROM profile WHERE COALESCE(valid_to,'')=''")["n"]
            except Exception as _pe:  # noqa: BLE001
                log.warning("health profile_rows refresh failed: %s", _pe)
            _HEALTH_CACHE["t"] = time.time()
        except Exception as exc:  # noqa: BLE001
            log.warning("health counts refresh failed: %s", exc)
        finally:
            _HEALTH_CACHE["busy"] = False

    @app.get("/health")
    def health() -> dict[str, Any]:
        _now = time.time()
        _age = _now - float(_HEALTH_CACHE["t"] or 0.0)
        if _HEALTH_CACHE["counts"] is None:
            # 只有进程刚起来、缓存还空这一次允许同步取；之后一律后台刷
            _refresh_health_counts()
            _age = 0.0
        elif _age > 10.0:
            threading.Thread(target=_refresh_health_counts, daemon=True).start()
        return {
            "ok": True,
            # 版本核对用：产品版本来自 mnemo/version.py，结构版本来自 db 迁移，
            # 两者分开看——代码回滚了但库已经迁过，就是「产品版本倒退、结构版本更大」这种组合。
            "version": _VERSION,
            "schema": _SCHEMA_VERSION,
            "ts": int(time.time()),
            "db": str(settings.db_path),
            "vector_backend": st.db.vec_backend,
            "embed": st.embedder.name,
            "embed_quality": st.embedder.quality,
            "counts": _HEALTH_CACHE["counts"],
            # 计数的新鲜度：正常 0~12 秒；明显变大说明后台刷新被卡住了（这才是真该看的信号）
            "counts_age_s": round(max(0.0, _age), 1),
            # 档案表当前有效行数（不含已关闭的历史行）。切抽取开关后看它涨不涨。
            "profile_rows": _HEALTH_CACHE["profile_rows"],
            # 检索体检：本次启动以来的调用数、忙拒数、慢调用数与耗时分位（毫秒）
            "search": _lat_snapshot(),
            # alias 通道累计（0.6.73）：calls/hit/hard/soft/max_score。
            # hard 涨得动＝真有一字不差或整段包含的问法在命中；一直 0 就是白建表。
            "alias_channel": _alias_stats(),
            # 写入去重分档（0.6.75）：writes/exact/near/near_blocked/judge/below/edge。
            # `edge` 是余弦 0.45~merge_zone_min_sim 的写入——像但不够像、现在直接当新条进库，
            # 重复条目就是从这里长出来的。数够了再决定要不要把下界往下挪。
            "dedupe": _dedupe_stats(),
            # 事实抽取体检：ok/zero/fail 计数与最后一次成功/失败时间。
            # 这条管线曾静默停摆 8 天（开关被切 shadow + 超时全失败），扫一眼这里就能发现。
            "profile_extract": _profile.extract_stats(),
            # 模型端限流冷却还剩几秒。>0 时抽取/画像都会跳过（不打网络），
            # 这个数一直在涨说明模型网关那边被打满了，别去改本地代码。
            "llm_cooldown_s": round(_rl.remaining(), 1),
            # 事实补抽待办积压：写路径上抽失败（多数是限流）的记忆条数。
            # 冷却过后后台会一条条补；这个数长期不降说明模型一直打不通。
            "profile_backlog": _bl.count(st.db),
            # 降级链当前优先用哪个模型（空串＝主模型；非空＝主模型刚被限流过，
            # 这 10 分钟先走这个候选，省掉每次调用陪一次 429）。
            "llm_preferred": _lf.preferred_model() or "",
            # llm_models.json 里的 "primary"：把第一顺位从容器环境变量接管过来（热加载，不用重启）。
            "llm_primary": _lf.primary_override(settings) or "",
            # 连续两次超时/连不上的模型（3 分钟内排到最后）。空列表＝没有模型在挨罚。
            "llm_demoted": _lf.demoted_models(),
        }
