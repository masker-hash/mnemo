"""启动期装配：异常响应、跨站头、只读闸、四个中间件、后台线程、检索预热、画像巡检。

2026-12-12（结构收口第十八刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：这些都是「服务起来那一刻就生效、之后一直挂着」的东西 ——
顺序错了会静默出事（中间件嵌套顺序决定谁先看到请求），漏了会静默少功能（bgindex 不跑就是
like 通道一直 fallback）。原来它们和路由定义混在同一个 400 行区间里，读不出先后关系。
搬出来之后，`api.py` 只剩 app 创建 + 身份/端名装配 + 各域注册。

**中间件顺序不能动**（Starlette 后加的在外层）：
CORS → readonly 闸 → 残留事务收口 → 来源留痕 → 客户端操作留痕 →（隐私三档在 api_vis，最后加）。

每一个后台线程都遵守同一条规矩：起不来只记日志、绝不拦住服务；
预热与巡检都带负载判断，跑不动就跳过并留一行原因。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

log = logging.getLogger("mnemo.api_boot")


def register_boot(app, *, store, settings, client_of, alias) -> None:
    """启动装配：只决定"起服务时要拉起哪几样东西"，不写业务逻辑。

    2026-12-13（0.6.34）：386 行按四类事拆开，段与段之间无共享局部变量，
    所以不用传 ctx，各自接 app / store / settings 即可。
    """
    _register_http_guards(app, st=store, client_of=client_of, alias=alias)
    _start_background_threads(store)
    _start_prewarm(store)
    _start_core_risk(store, settings)

def _register_http_guards(app, *, st, client_of, alias) -> None:
    """异常处理器 + CORS + 只读闸 + 三个留痕中间件。顺序即语义，别随意挪。"""
    _alias = alias
    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError):
        parts = []
        for e in exc.errors()[:4]:
            loc = ".".join(str(x) for x in (e.get("loc") or []) if str(x) not in ("body", "query"))
            msg = str(e.get("msg") or "")
            typ = str(e.get("type") or "")
            ctx = e.get("ctx") or {}
            if "less_than_equal" in typ or "less_than_equal" in msg:
                msg = "太大了，最多 %s" % ctx.get("le", "")
            elif "greater_than_equal" in typ or "greater_than_equal" in msg:
                msg = "太小了，至少 %s" % ctx.get("ge", "")
            elif "missing" in typ:
                msg = "没给，必须填"
            parts.append("%s：%s" % (loc or "参数", msg))
        return JSONResponse(status_code=422,
                            content={"detail": "参数不对 —— " + "；".join(parts) +
                                               "。每个接口收什么，看 GET /help。",
                                     "errors": exc.errors()})

    # 2026-12-10（题库线 21q）：跨站头。起因很具体——
    # 「记忆库评测器.html」是本地单文件页面，用 file:// 打开，想直接问本机这个库；
    # 而本服务一个 CORS 头都不回，浏览器连 GET 都不给发（实测四个接口全 "Failed to fetch"），
    # 于是页面上那条「它有个网址，页面全自动」的路根本走不通，用户只能找 AI 代跑。
    # 现在只对「本机来源」放开：127.0.0.1 / localhost 的任意端口，以及 file:// 页面发来的 "null"。
    # 别的站点（Origin 是 http://xxx.com）仍旧拿不到头，跨站读不了。
    # 安全上不多给东西：库里所有 /v1/* 都要令牌，放开跨站只是让带着令牌的本机页面能发请求。
    # 要关掉就设 MNEMO_CORS=0（容器里已经在用的部署不受影响）。
    # 2026-12-10（21z）：参数越界时回的是框架原文（"Input should be less than or equal to 500"），
    # 调用方看不懂、也不知道上限是多少。统一翻成一句人话，并保留 errors 供程序解析。
    if os.environ.get("MNEMO_CORS", "1").strip().lower() not in ("0", "false", "no", "off"):
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["null"],
            allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            allow_credentials=False,
            max_age=600,
        )

    # 只读网关（2026-12-12 补）：README 一直写着"另起一个只读网关容器"，但代码里没有这个开关。
    # 现在 MNEMO_READONLY=1 就生效：除下面三个"读语义的 POST"外，所有写方法一律 403。
    # 为什么 POST 也算读：search / inject / recall 为了传 JSON 用的是 POST，它们不改库。
    # 注意 /mcp 的 POST 在只读模式下会被挡掉——只读端请用 REST 的三个读接口。
    _READONLY_SAFE_PATHS = ("/v1/search", "/v1/inject", "/v1/recall")

    @app.middleware("http")
    async def _readonly_guard(request: Request, call_next):
        if os.environ.get("MNEMO_READONLY", "").strip().lower() in ("1", "true", "yes", "on"):
            if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                if request.url.path not in _READONLY_SAFE_PATHS:
                    return JSONResponse(
                        {"detail": "只读模式（MNEMO_READONLY=1）：写接口已关闭，只留 search / inject / recall"},
                        status_code=403,
                    )
        return await call_next(request)

    # 2026-12-11（R3）：把"模型总闸"打到启动日志里。
    # llm_url 同时兼任开关（/data/llm_off 存在就清空），不打印的话，改了
    # MNEMO_LLM_URL 却不生效时只能靠猜。只记状态，不记地址和密钥。
    try:
        if getattr(settings, "llm_disabled_by_file", False):
            log.warning("模型总闸：/data/llm_off 存在 → 四个 LLM 模块走回退分支（改 MNEMO_LLM_URL 无效）")
        elif settings.llm_url:
            # 2026-12-12（S21）：把"哪来的"也打出来。面板改过就在 llm.json，
            # 没改过才来自环境变量——排障时这两者要能立刻分开。
            src = "面板保存的 llm.json" if (settings.data_dir / "llm.json").exists() else "环境变量"
            log.info("模型网关：已配置（%s，来源=%s），分诊/判官/摘要/归并可用",
                     settings.llm_url.split("//")[-1][:40], src)
        else:
            log.info("模型网关：未配置 → 分诊/判官/摘要/归并走本地回退，零外网请求")
    except Exception:                       # noqa: BLE001  日志永远不该挡住启动
        pass

    # 请求级收口（第二道网）：sqlite3 是隐式事务，任何一条写路径漏提交，这条连接
    # 就会长期握着 WAL 写锁 —— 服务自身读写正常，外部进程全部写不进（2026-11-24 故障）。
    # 有了这层，漏提交最多活一个请求，而不是活到下次重启。
    @app.middleware("http")
    async def _settle_residual_txn(request: Request, call_next):
        try:
            return await call_next(request)
        finally:
            try:
                st.db.settle(f"{request.method} {request.url.path}")
            except Exception:
                log.exception("settle failed")

    # W3-2026-12-05（B-181）：来源可追溯。来源是宿主机 LAN 回环（网关容器转发后
    # SNAT 的样子）时，把 x-mnemo-client 与 user-agent 原样打一行，用来把
    # "谁在打记忆库"钉到具体程序。只读请求头、不改响应、
    # 不阻塞，异常直接吞掉，最多多几行日志。
    _KNOWN_CLIENTS = {"persona", "digest", "qq", "doubao", "short_qq", "gmem", "imp",
                      "w2", "w3", "w3-hostprobe", "w3-probe-host", "watchdog", "monitor"}

    @app.middleware("http")
    async def _trace_alien_source(request: Request, call_next):
        try:
            _h = (request.client.host if getattr(request, "client", None) else "") or ""
            if _h == "172.29.12.1":
                # W3-2026-12-05（B-192）：W2 07:59 定性后，172.29.12.1 就是宿主回环，
                # 已认识的主体（白名单 client 或 urllib/curl 这类已知脚本 UA）降为 debug，
                # 只有"没见过的主体"才打 info，别把日志淹了。
                _c = (request.headers.get("x-mnemo-client", "") or "-").strip().lower()
                _ua = (request.headers.get("user-agent", "") or "-")[:90]
                _ul = _ua.lower()
                _known = (_c in _KNOWN_CLIENTS
                          or "python-urllib" in _ul or "curl/" in _ul
                          or "wget/" in _ul or "python-requests" in _ul)
                _lvl = log.debug if _known else log.info
                _lvl("alien source: client=%s ua=%r %s %s",
                     _c, _ua, request.method, request.url.path)
        except Exception:
            pass
        return await call_next(request)

    # 2026-12-05（T-1205-52）：检索/注入按端留痕。
    # 只记一行，记的是「请求头里报的端名」：报了记归一后的名字，没报记 unknown
    # （不许再拿来源地址猜成 doubao-pc，那是假数据）。统计口径：
    #   grep 'client-ops' 日志 | 按 client= 计数，就是"每端检索多少次"。
    @app.middleware("http")
    async def _trace_client_ops(request: Request, call_next):
        if request.method == "POST" and request.url.path in ("/v1/search", "/v1/inject", "/v1/recall", "/mcp"):
            try:
                _raw = (request.headers.get("x-mnemo-client") or "").strip().lower() or "unknown"
                _h = ((request.client.host if getattr(request, "client", None) else "") or "").replace("::ffff:", "")
                # 2026-12-06（T-1205-183）：这里原来只调 _alias(_raw)，没走 IP 映射，
                # 于是库里记 pc、日志记 unknown，两处对不上会把人带沟里。
                # 统一改用 client_of（同一套 IP 映射 + test: 前缀），日志与库同口径。
                try:
                    _eff = client_of(request)
                except Exception:
                    _eff = _alias(_raw)
                log.info("client-ops client=%s raw=%s ip=%s ua=%r path=%s",
                         _eff, _raw, _h, (request.headers.get("user-agent") or "-")[:60], request.url.path)
            except Exception:
                pass
        return await call_next(request)

def _start_background_threads(st) -> None:
    """调度器 / 抽取队列 / 二元组倒排保鲜 / 堆归还。四个都自带兜底，起不来只记日志。"""
    # 进程内调度：每天 03:30 跑 gc + grow（不依赖 QNAP crontab）
    try:
        from .scheduler import start as _start_scheduler

        _start_scheduler(st)
    except Exception:
        log.exception("scheduler start failed")

    # 第31层（2026-12-12）：抽取队列消费线程。
    # 白板写入时只入队（毫秒级），真正抽取交给这条线程，静默 45 秒后按水位抽增量。
    # 不挂 scheduler：那个默认 30 分钟一轮，挂上去就等于没改延迟。
    try:
        from .queue_worker import start as _start_queue

        _start_queue(st)
    except Exception:
        log.exception("queue worker start failed")

    # W3-2026-12-05：二元组倒排保鲜线程（B-155）。
    # 不挂上面那个调度器：它默认 30 分钟一轮，写一次库就要等半小时才重建。
    # 这条线程 5 分钟一轮，只在 policy.like.index.enabled 打开时工作，
    # 失败只记日志，绝不拦住服务起来。
    try:
        from .bgindex import start_refresher as _start_bgindex

        _start_bgindex(st)
    except Exception:
        log.exception("bgindex refresher start failed")

    # T-311（2026-12-07）：把空闲堆还给内核。
    # 现场：RSS 从 380MB 爬到 1.86GB 而 swap 恒为 0 —— 是 glibc arena 攥着不放，
    # 涨到容器上限就开始 swap，检索从 9ms 变成 3 秒，整机 load 冲到 12。
    # 只调 malloc_trim，不改业务逻辑；起不来也只记日志，绝不挡服务。
    try:
        from . import memtrim as _memtrim

        _memtrim.start()
    except Exception:
        log.exception("memtrim start failed")

def _start_prewarm(st) -> None:
    """检索预热线程：错开启动窗口、看 load 再跑，失败不影响服务。"""
    # ------------------------------------------------ 检索预热（2026-11-30）
    # 实测：容器重启后第一个 /v1/search 要 2853ms，紧接着同样的查询只要 120ms。
    # 先只预热门模型（encode_one）—— 日志 153ms，首问照样 2853ms，说明瓶颈不在模型。
    # 2.6 秒吃在检索链路自己的首次开销上（向量索引/字面索引首次 mmap、词典首次加载等）。
    # 所以预热必须跑一次完整检索，把这些一次性成本提前吃掉。
    # 用守护线程 + 全兜底：预热失败只是首问慢一点，绝不能挡住服务起来。
    def _prewarm() -> None:
        # W3-2026-12-05（B-166）：原来启动即预热。实测每次重启这一条预热要 5.7~13.6 秒，
        # 把单 worker 的 CPU 与唯一连接占满；persona 重启后 2 秒就要取白板，
        # 正好撞进来报 URLError（06:23:20 那次，日志里 prewarm 06:23:37 结束 9.3s）。
        # 改成：先等 60 秒（错开启动抢跑窗口），load average 超阈值直接跳过。
        # 预热只是让首问快一点，绝不能挡住回话这条主线。
        # 2026-12-05 二次修正（B-166b，W2 判 "load>6 在这台机恒真、预热门等于关死"）：
        # J3455 常态 load1 就在 6~11，一刀切跳过等于永远不预热，问题从"启动卡住"
        # 变成"第一个真人查询卡 7 秒"。改成多轮排空档：每轮隔 60 秒看一次负载，
        # 低于阈值就跑；三轮都没空档时，只要没到硬上限（默认 10）也跑一次
        # —— 一条查询的代价，换首问不再冷启 4~7 秒。
        try:
            delay = float(os.environ.get("MNEMO_PREWARM_DELAY", "30") or 30)
            rounds = max(1, int(float(os.environ.get("MNEMO_PREWARM_ROUNDS", "3") or 3)))
            gap = float(os.environ.get("MNEMO_PREWARM_GAP", "60") or 60)
            try:
                _pv = st.db.policy().get("prewarm.load_max")
            except Exception:
                _pv = None
            limit = float(_pv if _pv not in (None, "") else (os.environ.get("MNEMO_PREWARM_LOAD_MAX", "9") or 9))
            hard = float(os.environ.get("MNEMO_PREWARM_LOAD_HARD", "10") or 10)
            time.sleep(delay)
            load1 = 0.0
            for rd in range(1, rounds + 1):
                try:
                    with open("/proc/loadavg", "r") as f:
                        load1 = float(f.read().split()[0])
                except Exception:
                    load1 = 0.0
                last = rd >= rounds
                if load1 <= limit or (last and load1 <= hard):
                    t0 = time.time()
                    r = st.search("预热 检索 索引", k=3)
                    log.info(
                        "prewarm search done in %dms (%d hits, load1=%.2f, round %d/%d)",
                        int((time.time() - t0) * 1000), len(r.get("results") or []), load1, rd, rounds,
                    )
                    return
                if last:
                    log.info("prewarm skipped: load1=%.2f > hard %.2f (limit %.2f, round %d/%d)",
                             load1, hard, limit, rd, rounds)
                    return
                log.info("prewarm defer: load1=%.2f > %.2f (round %d/%d)", load1, limit, rd, rounds)
                time.sleep(gap)
        except Exception:
            log.exception("prewarm failed (服务不受影响，首次检索会慢一些)")

    threading.Thread(target=_prewarm, name="mnemo-prewarm", daemon=True).start()

def _start_core_risk(st, settings) -> None:
    """画像风险巡检：每 7 天算一次"未来 N 天会掉出归档线的画像类条目"，够数才推送。"""
    # ------------------------------------------------ 核心画像风险巡检（2026-12-07 T-405）
    # 2026-12-07 T-404 查明：关于主人的那 22 条画像被写在 persona 域，而免疫区只认 owner，
    # 结果是"只看时间不看人"——一年后保留度跌破归档线，归档后检索默认看不见，等于忘了。
    # 存量 32 条已经钉住，但以后新写的还会照原样掉。这里补一双眼睛，不碰任何判定逻辑：
    # 每 7 天算一遍"未来 N 天会跌破归档线的画像类条目"，真有了就推一条到 QQ。
    # 设计取舍：只盯画像类（identity / owner / persona / imprint），不盯技术笔记 ——
    # 技术笔记自然淡出是对的，报了反而是噪音。
    def _core_risk_snapshot(days: int = 90) -> list[dict]:
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td

        from . import forgetting as _F

        pol = st.db.policy()

        def _num(key, default):
            try:
                return float(pol.get(key, default))
            except Exception:                      # noqa: BLE001
                return float(default)

        hl_map = _F.half_life_map(pol)
        base = _num("half_life_days", 180.0)
        imp_bar = _num("immunity_importance", 0.7)
        acc_bar = int(_num("immunity_access", 8))
        acc_min = _num("immunity_access_min_imp", 0.4)
        arch_th = _num("archive_threshold", 0.12)
        when = _dt.now(_tz.utc) + _td(days=days)
        rows = st.db.q(
            "SELECT id, kind, scope, importance, access_count, pinned, state, retention, "
            "created_at, updated_at, last_access_at, deleted_at, meta, content FROM memory "
            "WHERE state='active' AND kind<>'doc_chunk'"
        )
        out = []
        for r in rows:
            d = dict(r)
            scope = str(d.get("scope") or "")
            kind = str(d.get("kind") or "")
            if not (kind == "identity" or scope in ("owner", "persona", "imprint")):
                continue
            if float(d.get("importance") or 0) < 0.5:
                continue
            if _F.is_immune(d, importance_bar=imp_bar, access_bar=acc_bar, access_min_imp=acc_min):
                continue
            hl = _F.half_life_for(kind, hl_map, base)
            if _F.retention_score(d, when, hl, anchor=d.get("last_access_at")) < arch_th:
                out.append({
                    "id": d["id"], "scope": scope, "kind": kind,
                    "importance": float(d.get("importance") or 0),
                    "text": " ".join(str(d.get("content") or "").split())[:60],
                })
        return out

    def _core_risk_once(days: int | None = None) -> dict:
        from datetime import datetime as _dt, timezone as _tz
        if days is None:
            try:
                days = int(st.db.policy().get("core_risk_days", 90))
            except Exception:                      # noqa: BLE001
                days = 90
        risk = _core_risk_snapshot(days)
        now = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            st.db.set_meta("core_risk_at", now)
            st.db.set_meta("core_risk_n", str(len(risk)))
            st.db.set_meta("core_risk_ids", json.dumps([x["id"] for x in risk])[:2000])
        except Exception:                          # noqa: BLE001
            log.warning("core risk: 写 meta 失败，巡检结果只在日志里")
        if not risk:
            log.info("core risk: 未来 %d 天没有画像类条目会掉，基线正常", days)
            return {"n": 0, "at": now, "ids": []}
        log.warning("core risk: 未来 %d 天有 %d 条画像会掉 —— %s", days, len(risk),
                    "；".join(x["text"][:20] for x in risk[:4]))
        try:
            need = int(st.db.policy().get("core_risk_alert_n", 3))
        except Exception:                          # noqa: BLE001
            need = 3
        if len(risk) >= need:
            try:
                import urllib.request as _u
                body = json.dumps({
                    "title": "记忆库：有画像快掉了",
                    "text": "未来 %d 天有 %d 条关于主人的记忆会跌破归档线，"
                            "现在钉住还来得及：\n%s" % (
                                days, len(risk),
                                "\n".join("- " + x["text"] for x in risk[:6])),
                }).encode()
                # 端口在本机另一个容器里，127 走不通，必须打宿主地址。
                # 2026-12-08 T-406：令牌不能放 policy 表 —— GET /v1/policy 是整表原样吐出的，
                # 而专属令牌是「认人但不降权」，任何一个客户端拿自己的令牌就能把 persona
                # 的主令牌读走，等于能冒充她用 QQ 说话。改成放 data 目录下的独立文件（0600），
                # HTTP 永远读不到；文件不在就只记日志、不推。
                _hdrs = {"Content-Type": "application/json"}
                _tok = ""
                try:
                    _tok_path = Path(settings.db_path).parent / "core_risk_notify_token"
                    if _tok_path.exists():
                        _tok = _tok_path.read_text(encoding="utf-8").strip()
                except Exception:                  # noqa: BLE001
                    _tok = ""
                if _tok:
                    _hdrs["Authorization"] = "Bearer " + _tok
                else:
                    log.warning("core risk: 没读到推送令牌（data/core_risk_notify_token），本轮只记日志")
                # 2026-12-11（S16）：告警地址不再写死作者家地址。三档：环境变量 →
                # data/persona_notify_url.txt → 空（空就只记日志，不发请求）。
                _notify = os.environ.get("PERSONA_NOTIFY_URL", "")
                if not _notify:
                    try:
                        _np = Path(settings.db_path).parent / "persona_notify_url.txt"
                        if _np.exists():
                            for _line in _np.read_text(encoding="utf-8").splitlines():
                                _s = _line.strip()
                                if _s and not _s.startswith("#"):
                                    _notify = _s
                                    break
                    except Exception:              # noqa: BLE001
                        _notify = ""
                if _notify:
                    req = _u.Request(_notify, data=body, headers=_hdrs)
                    _u.urlopen(req, timeout=8).read()
                    log.info("core risk: 已推送告警")
                else:
                    log.info("core risk: 未配置告警地址（PERSONA_NOTIFY_URL / data/persona_notify_url.txt），只记日志")
            except Exception as exc:               # noqa: BLE001
                log.warning("core risk: 告警推送失败 %s（巡检本身不受影响，结果已在 meta 和日志里）",
                            type(exc).__name__)
        return {"n": len(risk), "at": now, "ids": [x["id"] for x in risk]}

    def _core_risk_loop():
        time.sleep(120)                            # 起来先让预热把检索跑完，别抢资源
        while True:
            try:
                last = str(st.db.get_meta("core_risk_at") or "")
                due = True
                if last:
                    try:
                        from datetime import datetime as _dt, timezone as _tz
                        t0 = _dt.strptime(last[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_tz.utc)
                        due = (_dt.now(_tz.utc) - t0).total_seconds() >= 7 * 86400
                    except Exception:              # noqa: BLE001
                        due = True
                if due:
                    _core_risk_once()
            except Exception:                      # noqa: BLE001
                log.exception("core risk loop failed（巡检挂了不影响服务）")
            time.sleep(1800)

    threading.Thread(target=_core_risk_loop, name="mnemo-core-risk", daemon=True).start()
