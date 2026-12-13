"""客户端身份：这条请求是谁发的，以及「他能不能再发」。

2026-12-12（结构收口第十一刀）：从 api.create_app 整段搬出来，保持闭包形态——
`make_client_names(settings)` 返回一组函数，状态（令牌桶、检索闸、延迟环形缓冲）活在闭包里。

为什么单拎这一块：这一层回答两个问题，「谁写的」和「他发得太快了吗」。
它被全站引用：写入要记 source、检索要过并发闸、面板「谁在用」要读延迟分位、
压测要看 503 掉队。原来它散在 create_app 中部两百行里，还夹着三段实测结论
（为什么并发闸是 10 个 / 4 秒）——那段推理是这一层最重要的资产，不该埋在装配代码里。

搬动方式刻意保守：整段原样搬、不拆函数、不改一行逻辑，只把 `settings` 从闭包外层
变成工厂参数。端名归并表（_CLIENT_ALIAS / _UA_HINTS）、IP 映射、strict 白名单、
令牌桶、检索并发闸（默认 10 个 / 等 4 秒）、延迟分位统计，全部原样。

`too_long_warn` 与编码守卫不在这里：它们判的是「内容」，不是「谁」。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request

log = logging.getLogger("mnemo.api")


def make_client_names(settings) -> SimpleNamespace:
    """端名识别 + 写入限速 + 检索并发闸 + 延迟体检，全部回到一个命名空间里。"""

    # ---------------------------------------------------------------- 客户端身份 / 限速
    # P0-①：写入必须能追到是谁写的。身份来自 X-Mnemo-Client 头，落到 source/actor，
    # 否则所有端都叫 "http"，出了问题无法溯源。strict=False 时未知身份只降级不拒绝，
    # 保证老客户端平滑过渡；确认四端都改了请求头后再把 strict 打开。
    _rate_buckets: dict[str, tuple[float, float]] = {}
    _rate_lock = threading.Lock()
    # 2026-12-07（T-314）：检索并发闸。实测这台 NAS（四核低功耗 J3455）单发检索
    # 0.59 秒、8 并发涨到 3.1 秒、40 并发要 22 秒且整机 load 冲到 15——CPU 就这么多，
    # 堆再多的线程只会互相抢，谁都慢。所以同时只放 6 个人进来算（8 并发实测 3.1 秒，
    # 6 个大约 2.3 秒，塞得进 persona 的 4 秒预算），其余在门口等；
    # 等超过 MNEMO_SEARCH_WAIT_S（默认 4 秒）就直接回 503，让 persona 那边
    # 按"取不到记忆"处理（它有熔断，读不到也照常回话），别让它干等到 4 秒预算用完。
    # 第一版定的是 3 个 / 1.5 秒，复核发现一句回话本身就会并发发好几路取材，
    # 3 个会把自家人的请求挡在外面，所以放宽到 6。
    # T-429 P3-1（2026-12-09）：burst 闸门要求「检索掉队 0 次」，6 个/2 秒在 30 路并喷
    # 必然有 503 掉队（实测 0–8 次）。试 10 个 / 4 秒：burst 两次 0 掉队、内存 272MiB/1GiB、
    # 单人延迟 p50 338–346 · p90 429–431（比 343/436–439 还略好），故默认改 10/4.0。
    # 仍可用 MNEMO_SEARCH_CONC / MNEMO_SEARCH_WAIT_S 覆盖。
    try:
        _SEARCH_CONC = max(1, int(os.environ.get("MNEMO_SEARCH_CONC", "10") or 10))
    except Exception:                        # noqa: BLE001
        _SEARCH_CONC = 10
    try:
        _SEARCH_WAIT_S = max(0.0, float(os.environ.get("MNEMO_SEARCH_WAIT_S", "4.0") or 4.0))
    except Exception:                        # noqa: BLE001
        _SEARCH_WAIT_S = 4.0
    _search_gate = threading.BoundedSemaphore(_SEARCH_CONC)
    # 检索体检（T-315）：把"卡不卡"用数字记下来，日报直接读，不用再翻日志。
    # 只留最近 200 次的耗时算分位，累计计数从本次启动开始算（重启清零）。
    _lat_lock = threading.Lock()
    _lat_recent: list[float] = []
    _lat_stat = {"n": 0, "busy": 0, "sum_ms": 0.0, "max_ms": 0.0, "slow": 0}
    # 2026-12-13（接手第一刀·T-142）：检索体检按端名分开记。
    # 起因：线上 p95 从 13:00 的 573ms 抬到 21:42 的 1721ms。翻日志发现 12 条慢查询
    # 全是「隔一秒一个、连着十几二十个」的批跑：21:30–21:31 那串全是 client=pc
    # （本机 Python-urllib 打的评测/冒烟脚本），17:32 那串同样成串。真实回话的
    # persona 是零散单发。200 次的环形窗里塞进一次三十发的批跑，p95 就再也回不到
    # 真实水位——指标没坏，是它把两种流量混在一个桶里。
    # 所以分两池：真在用的端算 human，回放/评测/自测算 scaffold（判定复用
    # storekit.is_scaffold_client，与「谁在用」那几张表同一个口径）；另按端名各留一条，
    # 便于一眼看出是谁在拖。原有的 calls/avg/p50/p95/max/slow 一个字不改，仍算总盘。
    _lat_human: list[float] = []
    _lat_scaf: list[float] = []
    _lat_by_client: dict[str, list[float]] = {}
    _LAT_CLIENT_MAX = 10           # 最多记 10 个端：统计本身不该变成负担
    _LAT_CLIENT_KEEP = 120         # 每个端只留最近 120 次

    def _quantile(src: list[float], p: float) -> float:
        if not src:
            return 0.0
        i = min(len(src) - 1, int(round((len(src) - 1) * p)))
        return round(src[i], 1)

    def _is_scaf(c: str) -> bool:
        try:
            from .storekit import is_scaffold_client
            return is_scaffold_client(c)
        except Exception:                    # noqa: BLE001
            return not c                     # 退路：连端名都没有的不算 human

    def _lat_record(ms: float, client: str = "") -> None:
        """记一次检索耗时：总盘照旧，另进 human/scaffold 两池与端名桶。"""
        c = (client or "").strip().lower()
        with _lat_lock:
            _lat_stat["n"] += 1
            _lat_stat["sum_ms"] += ms
            if ms > _lat_stat["max_ms"]:
                _lat_stat["max_ms"] = ms
            if ms >= 1500.0:
                _lat_stat["slow"] += 1
            _lat_recent.append(ms)
            if len(_lat_recent) > 200:
                del _lat_recent[:len(_lat_recent) - 200]
            # 没端名的按 human 算：宁可把噪声算进「人」，也别把真实的等待藏进 scaffold
            # —— 藏进去就再也看不见真慢了（is_scaffold_client 对空串是 True）。
            pool = _lat_scaf if (c and _is_scaf(c)) else _lat_human
            pool.append(ms)
            if len(pool) > 200:
                del pool[:len(pool) - 200]
            if c:
                bucket = _lat_by_client.get(c)
                if bucket is None and len(_lat_by_client) < _LAT_CLIENT_MAX:
                    bucket = _lat_by_client[c] = []
                if bucket is not None:
                    bucket.append(ms)
                    if len(bucket) > _LAT_CLIENT_KEEP:
                        del bucket[:len(bucket) - _LAT_CLIENT_KEEP]

    def _lat_snapshot() -> dict[str, Any]:
        with _lat_lock:
            n = _lat_stat["n"]
            recent = sorted(_lat_recent)
            human = sorted(_lat_human)
            scaf = sorted(_lat_scaf)
            by_client = [
                {"client": _c, "n": len(_lst),
                 "p50_ms": _quantile(sorted(_lst), 0.5),
                 "p95_ms": _quantile(sorted(_lst), 0.95)}
                for _c, _lst in sorted(_lat_by_client.items(), key=lambda kv: -len(kv[1]))[:6]
            ]
            return {
                "calls": n,
                "busy": _lat_stat["busy"],
                "slow": _lat_stat["slow"],
                "avg_ms": round(_lat_stat["sum_ms"] / n, 1) if n else 0.0,
                "p50_ms": _quantile(recent, 0.5),
                "p95_ms": _quantile(recent, 0.95),
                "max_ms": round(_lat_stat["max_ms"], 1),
                "conc": _SEARCH_CONC,
                # 分池：human 才是「人真的在等多久」，scaffold 是脚本自己打的噪声
                "human": {"n": len(human), "p50_ms": _quantile(human, 0.5),
                          "p95_ms": _quantile(human, 0.95),
                          "max_ms": round(human[-1], 1) if human else 0.0},
                "scaffold": {"n": len(scaf), "p50_ms": _quantile(scaf, 0.5),
                             "p95_ms": _quantile(scaf, 0.95),
                             "max_ms": round(scaf[-1], 1) if scaf else 0.0},
                "by_client": by_client,
            }
    _allow = {x.strip().lower() for x in (settings.client_allowlist or "").split(",") if x.strip()}
    # 2026-12-03 加：来源地址 → 端名。主人自己的机器 IP 固定，认得出就别再拼 unknown-net-*。
    _ip_map: dict[str, str] = {}
    for _pair in (settings.client_ip_map or "").split(","):
        _k, _, _v = _pair.partition("=")
        if _k.strip() and _v.strip():
            _ip_map[_k.strip()] = _v.strip().lower()

    def _src_host(request: Request) -> str:
        host = (request.client.host if getattr(request, "client", None) else "") or ""
        return host.strip()

    # 2026-12-05（总管令 P2：端名归一）：同一台机器上不同 MCP 客户端各报各的名字
    # （kimi-code / executor-mcp / dsh-mcp-client / mcp / full / unspecified），
    # 结果「哪个端在查记忆库」查不清。这里只做「能指认到某个端」的归并；
    # 认不出的留在 unknown-* 里 —— 宁可不知道，也不认错人。
    # 映射表另外落库一条（tags 含「端名表」），逐项标了证据/猜测，便于审计。
    _CLIENT_ALIAS = {
        "trae-cn": "trae",              # 证据：Trae CN 客户端自报名
        "trae_cn": "trae",
        "dsh-mcp-client": "dsh",        # 证据：名字即 DSH 侧 MCP 客户端
        "dsh_mcp_client": "dsh",
        "mcp": "unknown-mcp",           # 猜测：客户端没报 clientInfo 时的占位值
        "unspecified": "unknown-mcp",   # 证据：MCP 规范占位值，不指向任何端
        "full": "unknown-inject",       # 证据：inject 历史把模式名当端名传的脏值
        # kimi-code / executor-mcp 保留原名：归属未证实，不许瞎并（见库内端名表）
    }
    _GENERIC_TOKEN = {"full", "master", "root", "admin", "default", "all", "local"}

    # 2026-12-06（T-238）：有些客户端走 MCP 时既不报 clientInfo.name、也不带
    # x-mnemo-client 头，trace 里只能记成 "mcp"，分不清是 CodeBuddy 还是 AutoClaw。
    # 这里按浏览器标识里的品牌串兜底认人：只认明确的牌子，认不出就照旧记 unknown，
    # 宁可不知道，也不认错人。
    _UA_HINTS = (
        ("autoclaw", "autoclaw"), ("codebuddy", "codebuddy"), ("workbuddy", "workbuddy"),
        ("qianwen", "qianwen"), ("qwen", "qianwen"), ("trae", "trae"),
        ("kimi", "kimi"), ("doubao", "doubao"), ("minimax", "minimax"),
        ("mavis", "mavis"), ("cursor", "cursor"), ("claudecode", "claude-code"),
    )

    def _ua_client(ua: str) -> str:
        u = (ua or "").lower()
        for key, name in _UA_HINTS:
            if key in u:
                return name
        return ""

    def _alias(name: str) -> str:
        n = (name or "").strip().lower()
        return _CLIENT_ALIAS.get(n, n)

    # 2026-12-06（T-252）：端名合法性。有的写入端把整段话或 Windows 路径当 source 传来，
    # 「谁在写」报表里就冒出一条长句，看着像端名其实不是（库里已积 7 条）。
    # 只放行短、干净、像名字的东西；不合格一律回退到调用方给的兜底名。
    _SRC_MAX = 24
    _SRC_BAD = set("。！？；，、：（）「」『』《》\n\r\t")

    def _clean_source(v: Any, fallback: str = "") -> str:
        s = " ".join(str(v or "").split())
        if not s:
            return fallback
        if len(s) > _SRC_MAX or any(ch in _SRC_BAD for ch in s):
            log.info("端名不合格（长度 %d）：%.40s…，回退为 %s", len(s), s, fallback or "(空)")
            return fallback
        return s

    def _client_for(request: Request, info: dict[str, Any] | None = None) -> str:
        """端名取值顺序：请求头 > 令牌名（"full" 这类是令牌名不是端名，跳过）> 地址/UA 兜底。"""
        h = _alias(request.headers.get("x-mnemo-client") or "")
        _is_test = bool(request.headers.get("x-mnemo-test"))
        def _tag(n: str) -> str:
            return ("test:" + n) if (_is_test and not n.startswith("test:")) else n
        if h:
            return _tag(h)
        tn = str(((info or {}).get("name") or "")).strip().lower()
        if tn and tn not in _GENERIC_TOKEN:
            return _tag(tn)
        return client_of(request)   # 这一支里面已经带 tag，不重复加

    def client_of(request: Request) -> str:
        """2026-12-06：外面包一层，带 x-mnemo-test 头的请求端名前置 test:。
        病灶：靠 client 名判「是不是测试」永远判不准（unknown-local 108 条、
        unspecified 87 条看着像真人，按 query 内容一看全是我自己跑的）。
        头比名字硬，脚本随便改名也绕不过去。
        """
        name = _client_of_raw(request)
        if request.headers.get("x-mnemo-test") and not name.startswith("test:"):
            name = "test:" + name
        return name

    def _client_of_raw(request: Request) -> str:
        name = _alias(request.headers.get("x-mnemo-client") or "")
        if not name:
            # T-248：专属钥匙直接认人（比地址和浏览器标识都硬）
            _tk = getattr(getattr(request, "state", None), "mnemo_client", "") or ""
            if _tk:
                return _alias(_tk)
            # 2026-12-06（T-246）：只读门（7790）转来的请求，门那边用只读钥匙、
            # 不向本条链路上报身份，但会带一个纯标签头 x-mnemo-via（AutoClaw 这类端
            # 就是从这里露出名字的）。它只用来记账，不参与任何权限判定。
            _via = _alias(request.headers.get("x-mnemo-via") or "")
            if _via and _via not in ("mcp", "unknown-mcp"):
                return _via
            # 2026-12-03：没报身份的请求不再一律记 "unknown"，三级兜底：
            #   ⓪ 来源地址在 client_ip_map 里 → 直接认成对应端名（最准，优先）；
            #   ① User-Agent 认出是什么工具；
            #   ② 来源地址分出是哪台机器（本机脚本 / NAS 容器网段 / PC）。
            # 拼成 unknown-<地址段>[-工具]，至少能回答"这条是谁写的"。
            # 仍是 unknown-* 前缀，限流判断跟着 startswith 走，行为不变。
            mapped = _ip_map.get(_src_host(request).replace("::ffff:", ""))
            if mapped:
                return _alias(mapped)
            ua = (request.headers.get("user-agent") or "").lower()
            hint = ""
            for tag, h in (("workbuddy", "wbuddy"), ("trae", "trae"), ("qianwen", "qwen"),
                           ("python", "py"), ("curl", "curl"), ("okhttp", "okhttp"),
                           ("node", "node"), ("go-http", "go"), ("openai", "oai")):
                if tag in ua:
                    hint = h
                    break
            host = _src_host(request)
            clean = host.replace("::ffff:", "")
            if clean in ("", "::1", "127.0.0.1", "localhost"):
                zone = "local" if clean else "noip"
            else:
                zone = "net-" + clean.replace(".", "-").replace(":", "-")
            return f"unknown-{zone}" + (f"-{hint}" if hint else "")
        if settings.client_strict and name not in _allow:
            raise HTTPException(status_code=403, detail=f"unknown client: {name}")
        return name

    def client_ip_of(request: Request) -> str:
        """来源地址单独落 meta.client_ip，事后核对是谁写的用（2026-12-03）。"""
        return _src_host(request)

    def throttle(name: str) -> None:
        """P0-④：单客户端令牌桶，防止某个端的循环把库写爆。"""
        rps = settings.write_rate_per_sec
        if rps <= 0 or name.startswith("unknown"):
            return
        now = time.monotonic()
        with _rate_lock:
            tokens, last = _rate_buckets.get(name, (float(rps), now))
            tokens = min(float(rps), tokens + (now - last) * rps)
            if tokens < 1.0:
                raise HTTPException(status_code=429, detail=f"{name} 写入过快，请稍后重试")
            _rate_buckets[name] = (tokens - 1.0, now)
    def gated(fn, client: str = ""):
        """过检索并发闸：拿不到名额就快速失败，不排队硬等；顺手记耗时体检。

        client 是本条的端名（2026-12-13 起）：只用来把这次耗时归进 human / scaffold
        与端名桶，闸门本身不看它，行为与之前逐字一致。
        """
        if not _search_gate.acquire(timeout=_SEARCH_WAIT_S):
            with _lat_lock:
                _lat_stat["busy"] += 1
            log.warning("search 排队超时（并发上限 %d，已等 %.1fs），直接回 503",
                        _SEARCH_CONC, _SEARCH_WAIT_S)
            raise HTTPException(503, "busy: 检索排队超时，稍后再试")
        t0 = time.time()
        try:
            return fn()
        finally:
            _search_gate.release()
            ms = (time.time() - t0) * 1000.0
            _lat_record(ms, client)
            if ms >= 1500.0:
                log.warning("search 慢 %.0fms（并发上限 %d，端 %s）",
                            ms, _SEARCH_CONC, client or "未知")

    return SimpleNamespace(
        alias=_alias,
        clean_source=_clean_source,
        client_for=_client_for,
        client_of=client_of,
        raw_of=_client_of_raw,
        ip_of=client_ip_of,
        throttle=throttle,
        lat_snapshot=_lat_snapshot,
        search_gate=_search_gate,
        search_conc=_SEARCH_CONC,
        search_wait_s=_SEARCH_WAIT_S,
        gated=gated,
        # 2026-12-12（第十五刀）：UA 认名函数原来没导出，api.py 里 MCP 段一直引用
        # 一个不存在的 `_ua_client` → 每次 MCP 请求都在 try 里 NameError，被 except 吞掉，
        # 兜底认名从来没生效。这里补导出，修掉那个静默缺陷。
        ua_client=_ua_client,
    )
