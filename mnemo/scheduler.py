"""进程内调度器：让"自动遗忘"和"自我升级"在没有外部 cron 的 NAS 上也能按时发生。

为什么放在进程里而不是 NAS crontab：
- QNAP 的 crontab 走 DOM，重启/升级容易丢；容器内进程随 restart:unless-stopped 一起活；
- 只需要两个动作（每日衰减分级 + 反思巩固），用线程比引入 scheduler 库更轻。

2026-11-24 重写触发方式：
原实现是"算出下一个 03:30，然后一觉睡到那时"。问题是容器每次重启都会重置倒计时——
只要重启发生在 03:30 之后，当天任务就被整段跳过。实测 oplog 里 op='gc' 只有 3 条，
而库已经存在多日，说明大部分日任务确实没跑。

现在改成"隔一段时间检查上次成功执行距今多久，超过阈值就补跑"：
- 容器随便重启，最多等一个检查周期（默认 30 分钟）就会自动补上；
- 每次执行都无条件写一条 oplog（哪怕没有状态变化），否则"没跑"和"跑了但没改动"
  在日志里长得一模一样，无从判断。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

from . import selfverify
from .config import data_root

log = logging.getLogger("mnemo.scheduler")

# 已知敏感串（2026-12-07）。脱敏器认不出「Lucky 的密码是 ZG 加六个数字」
# 这种没有「密码」标签的裸密码，这里按字面量兜住。
# 根治方向是写入侧全量脱敏，但那要动 intake 大改；这一层只负责堵住
# 「她自己的原话被自动放行进长期库」这条最容易漏的路。
# 2026-12-11（S16）：字面量从代码挪到 data/secret_tokens.txt（一行一个，# 开头是注释），
# 代码里只留通用前缀。这样开源版不带别人的密码，升级也不会把自家串覆盖掉。
_BUILTIN_SECRET_PREFIXES = ("psn_ro_", "-----BEGIN")
_SECRET_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())


def _secret_tokens(data_dir: str = None) -> tuple[str, ...]:
    """读 data/secret_tokens.txt，按 mtime 缓存；文件不在就只剩通用前缀。"""
    global _SECRET_CACHE
    p = os.path.join(data_dir or data_root(), "secret_tokens.txt")
    try:
        m = os.stat(p).st_mtime
    except OSError:
        return _BUILTIN_SECRET_PREFIXES
    cached_m, cached = _SECRET_CACHE
    if cached and cached_m == m:
        return cached
    toks = list(_BUILTIN_SECRET_PREFIXES)
    try:
        for line in open(p, encoding="utf-8"):
            s = line.strip()
            if s and not s.startswith("#"):
                toks.append(s)
    except OSError:
        pass
    _SECRET_CACHE = (m, tuple(toks))
    return _SECRET_CACHE[1]

# 「这是在问我」的标志：问句不是事实。
# 2026-12-13（0.6.17）：去掉单独的 `还是` 与 `那个好|这个好`。
# 病灶：线上 12 条候选全被挡、promoted 长期 0，抽检发现「可以 跑的时候还是让用户自己选择分档跑」
# 这种**决定**被 `还是` 两个字判成问句。真问句（「去 A 还是 B？」）句末本来就有问号，
# 由 `[?？]$` 兜住；`哪个/哪家/哪款` 也还在。
_ASK_RE = re.compile(
    r"[?？]\s*$|吗\s*$|呢\s*$|(哪个|哪家|哪款|怎么|为什么|为啥|要不要|是不是|能不能|可不可以)")
# 「这是在描述一项任务」的标志：过程性描述不该沉淀成长期记忆。
_PROC_MARK = ("本次请求", "任务目标", "定时任务", "任务清单", "执行步骤", "下一步是")


def _parse_ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except Exception:
        return None


def nightly_extract_due(*, last: datetime | None, now: datetime, at: str) -> bool:
    """T34 日闸：今天还没跑过，且已过设定时刻。

    放在模块级是为了能单测——这个判断写错一次，要么一天跑很多遍（烧调用、
    影子表灌满），要么永远不跑（跟 12-10 那次每日维护静默停摆一个样）。
    """
    try:
        ah, am = [int(x) for x in str(at or "04:30").split(":")[:2]]
    except Exception:
        ah, am = 4, 30
    if last is not None:
        try:
            if last.astimezone().date() == now.astimezone().date():
                return False
        except Exception:
            pass
    return (now.hour * 60 + now.minute) >= (ah * 60 + am)


def is_due(last_gc: datetime | None, now: datetime, max_gap_h: float) -> bool:
    """距上次成功执行是否已超过阈值。

    抽成纯函数是为了能单测：loop 里带 time.sleep，没法直接测。
    last_gc 为 None 表示从未执行过，一律视为到期（新库/新部署要立刻跑一次）。
    """
    if last_gc is None:
        return True
    return (now - last_gc).total_seconds() / 3600.0 >= max_gap_h


def _ingest_persona(store) -> None:
    """每轮检查顺手把她的日记 / 读后感收进库（幂等）。

    2026-11-30：记忆库新增 /dafeiyu 只读挂载。日记由 persona 每天 22:30 生成，
    这里每 30 分钟扫一遍，靠 meta.origin_key 去重，重跑不会重复写。
    QNAP 宿主 crontab 属 admin、ZG 写不了，所以挂在进程内调度器上。
    """
    import glob
    import re as _re

    diary_dir = os.getenv("MNEMO_PERSONA_DIARY_DIR", "/dafeiyu/persona/diary")
    reading_dir = os.getenv("MNEMO_PERSONA_READING_DIR", "/dafeiyu/persona/reading")
    if not os.path.isdir(diary_dir) and not os.path.isdir(reading_dir):
        return

    def _seen(key: str) -> bool:
        try:
            row = store.db.q1(
                "SELECT id FROM memory WHERE state='active' AND meta LIKE ? LIMIT 1",
                ("%" + key + "%",),
            )
            return bool(row)
        except Exception:
            return True  # 查不了就当已存在，宁可不写

    def _read(p: str) -> str:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()

    def _put(key, body, kind, title, tags, imp, meta) -> int:
        if not body or _seen(key):
            return 0
        store.remember(
            body, kind=kind, scope="persona", title=title, tags=tags,
            source="persona-" + kind, actor=kind + "-ingest",
            importance=imp, meta=meta, dedupe=False, force=True, trigger_grow=False,
        )
        return 1

    n = 0
    for p in sorted(glob.glob(os.path.join(diary_dir, "*.md"))):
        day = os.path.basename(p)[:-3]
        body = _re.sub(r"^#\s*\d{4}-\d{2}-\d{2}\s*\n+", "", _read(p)).strip()
        n += _put("diary:" + day, body, "diary", "她的日记 " + day,
                  ["diary", "persona"], 0.55,
                  {"origin_key": "diary:" + day, "day": day, "origin": p})
    for p in sorted(glob.glob(os.path.join(reading_dir, "*.md"))):
        day = os.path.basename(p)[:-3]
        text = _read(p)
        m = _re.match(r"^#\s*(\d{4}-\d{2}-\d{2})\s*读[《<](.+?)[》>]", text)
        book = (m.group(2) if m else day).strip()
        mm = _re.search(r"^##\s*读后感\s*\n(.*?)(?=^##\s|\Z)", text, _re.S | _re.M)
        body = mm.group(1).strip() if mm else text
        key = "reading:%s:%s" % (day, book)
        n += _put(key, body, "reading", "她的读后感 %s《%s》" % (day, book),
                  ["reading", "persona"], 0.50,
                  {"origin_key": key, "day": day, "book": book, "origin": p})
    if n:
        log.info("persona ingest: wrote %s entries (diary/reading)", n)


def _auto_promote(store, *, cap_per_round: int = 3, cap_per_day: int = 15) -> dict:
    """把模型判定 keep 的待审条自动放行（2026-12-07，T-330）。

    病灶：short_triage 一直在往 inbox 塞（已判 13485 条），但 inbox_promote
    在整仓里**只有 API 路由能触发，没有任何自动调用者**。结果是 12-04 之后
    promote 归零、pending 只涨不清 —— 模型已经把「该记」挑出来了，却卡在
    「等人拍板」这一步，等于白挑。她记不住新事，断的就是这一段。

    只放 gate_stage='model'（模型看过上下文判的 keep）；规则档 score 0.45
    质量参差（「他的手机用了很久」是好事实，「你按你想法来」是垃圾），继续留给人。

    再叠三道保守闸，宁可少放：
      1. 长度 ≥ 15 字：短句基本没有信息量；
      2. 不是问句：「X 和 Y 哪个好」是提问，不是需要记住的事实；
      3. 每天封顶 15 条：防某一批集中涌入把库冲稀。
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # 2026-12-07（T-346）：原来数的是 count(*)，即"放行了几轮"，不是"放行了几条"。
    # 每轮 cap_per_round=3 条，等于把"每天 15 条"变成了"每天 45 条"，封顶形同虚设。
    # 现在累加每轮的 promoted，封顶才名副其实。解析失败的记录按 0 计，宁可少放。
    try:
        done = 0
        for _row in store.db.q(
                "SELECT detail FROM oplog WHERE op='inbox_auto_promote' AND ts >= ?",
                (today,)):
            try:
                _d = _row["detail"]
                _d = json.loads(_d) if isinstance(_d, str) else _d
                done += int((_d or {}).get("promoted") or 0)
            except Exception:
                continue
    except Exception:
        done = 0
    left = max(0, cap_per_day - int(done or 0))
    if left <= 0:
        return {"promoted": 0, "skipped": "daily-cap"}

    want = min(cap_per_round, left)
    rows = store.db.q(
        "SELECT id, content FROM inbox WHERE status='pending' AND gate_stage='model' "
        "AND gate_score >= 0.8 ORDER BY ts ASC LIMIT ?", (want * 4,))
    skip = {"short": 0, "question": 0, "proc": 0, "cred": 0}
    picked: list[str] = []
    for r in rows:
        body = " ".join(str(r["content"] or "").split()).strip()
        if len(body) < 15:
            skip["short"] += 1
            continue
        # 0.6.17：这里**不再**用 store._looks_like_question —— 它把 是否/什么/谁 也算疑问，"n        # 「校验备份是否真能用」这种规则句会被误拦（线上实测就有一条被它挡住）。
        # 待审池的判定只用下面的 _ASK_RE：句末问号 / 句末语气词 / 强疑问词。
        # 问句与流程描述不是「记得住的事」（2026-12-07 第二轮实测）：
        # 第一版放行了「webnovel-writer 和 InkOS 那个好」（提问）和
        # 「本次请求是由 DSH 日报定时任务触发…」（任务描述）—— 都不是生活记忆。
        if _ASK_RE.search(body):
            skip["question"] += 1
            continue
        if any(k in body for k in _PROC_MARK):
            skip["proc"] += 1
            continue
        # 带凭据的话不进长期库（2026-12-07 实测教训）。
        # 第一次跑就把「Lucky 的是 ZG zg?761103」原样放进了主库 —— 长期库会被
        # 注入提示词、也会被公网 MCP 读到，密码一旦进去就是长期泄漏面。
        # 两道闸：① 通用脱敏器（认得「密码是 xxx」「sk-xxx」「Bearer xxx」）；
        # ② 本机已知敏感串的字面量（脱敏器认不出没有标签的裸密码）。
        try:
            from .redact import redact_credentials
            if redact_credentials(body)[1]:
                skip["cred"] += 1
                continue
        except Exception:
            pass
        if any(tok in body for tok in _secret_tokens()):
            skip["cred"] += 1
            continue
        picked.append(r["id"])
        if len(picked) >= want:
            break
    if not picked:
        return {"promoted": 0, "candidate": len(rows), "filtered": skip}

    res = store.inbox_promote(picked) or {}
    n = int(res.get("promoted") or 0)
    if n:
        store.db.oplog("inbox_auto_promote", "", {"ids": picked, "promoted": n},
                       actor="scheduler")
    return {"promoted": n, "candidate": len(rows), "ids": picked, "filtered": skip}


def _extract_promote(store, *, cap_per_round: int = 5, cap_per_day: int = 60) -> dict:
    """把抽取队列里该落库的候选自动放行（2026-12-13，0.6.18）。

    病灶与 `_auto_promote` 是同一类断头路：`promote_pending` 只被 CLI 与 HTTP 路由调用，
    **scheduler 从来不调** —— 于是 extract_candidate 只攒不清：12-12 实测 129 条 pending、
    24 小时晋升 0 条，最老的一条从 12-11 06:24 一直等到过期。

    放行范围由 policy `extract.promote_kinds` 限定（生产是 rule,decision），
    其余 kind（fact / event / preference）不在这里放，交给 `extract.pending_ttl_days`
    到点标 expired —— 只保留行和 quote 供复盘，不进库。这样队列不会再无限长。

    写库走 `promote_pending` 自己的批次去重（batch_dedupe）：换词重复的候选标
    dup_skipped、不写，不会因为自动跑而刷出副本。
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        done = 0
        for _row in store.db.q(
                "SELECT detail FROM oplog WHERE op='extract_auto_promote' AND ts >= ?",
                (today,)):
            try:
                _d = _row["detail"]
                _d = json.loads(_d) if isinstance(_d, str) else _d
                done += int((_d or {}).get("promoted") or 0)
            except Exception:
                continue
    except Exception:
        done = 0
    left = max(0, cap_per_day - int(done or 0))
    if left <= 0:
        return {"promoted": 0, "skipped": "daily-cap"}

    try:
        pend = store.db.q(
            "SELECT count(*) AS c FROM extract_candidate WHERE status='pending'")
        candidate = int(pend[0]["c"]) if pend else 0
    except Exception:
        candidate = 0

    want = min(cap_per_round, left)
    try:
        from . import extract_v2
        res = extract_v2.promote_pending(
            store, limit=want, dry=False, batch_dedupe=True, actor="scheduler") or {}
    except Exception as exc:
        log.warning("extract promote failed: %s", exc)
        return {"promoted": 0, "candidate": candidate, "error": str(exc)[:120]}

    n = int(res.get("promoted") or 0)
    if n:
        store.db.oplog("extract_auto_promote", "",
                       {"promoted": n, "merged": res.get("merged", 0)}, actor="scheduler")
    return {"promoted": n, "merged": int(res.get("merged") or 0),
            "dup_skipped": int(res.get("dup_skipped") or 0),
            "skipped": int(res.get("skipped") or 0),
            "candidate": candidate, "note": res.get("note", "")}


def start(store) -> threading.Thread | None:
    if os.getenv("MNEMO_SCHEDULER", "1").strip().lower() in ("0", "false", "off"):
        return None
    check_min = max(5, int(os.getenv("MNEMO_CHECK_MIN", "30")))
    max_gap_h = float(os.getenv("MNEMO_GC_MAX_GAP_H", "24"))
    grace_s = max(5, int(os.getenv("MNEMO_START_GRACE", "60")))

    def _last_op(op: str) -> datetime | None:
        try:
            rows = store.db.q("SELECT ts FROM oplog WHERE op=? ORDER BY ts DESC LIMIT 1", (op,))
            return _parse_ts(rows[0]["ts"]) if rows else None
        except Exception:
            return None

    def _last_gc() -> datetime | None:
        # 2026-12-10（S-1210 夜）：只认 target='maintenance'。
        # 病灶：chunk_backfill（S3-12-10）和 distill（S11-12-10）也写 op='gc'，而且每轮都写一条，
        # 于是 _last_gc() 查到的永远是「刚刚」，gap 恒小于 24 小时 —— is_due 永远 false，
        # 每日维护（遗忘衰减 / 归档 / consolidate）静默停摆，日志却一直打印 "maintenance not due"。
        # 实测：最后一次真维护 2026-12-09T11:33Z；12-10 全天 op='gc' 有 20 多条，
        # 全是 target=distill / chunk_backfill，维护一次没跑。
        try:
            rows = store.db.q(
                "SELECT ts FROM oplog WHERE op='gc' AND target='maintenance' "
                "ORDER BY ts DESC LIMIT 1")
            return _parse_ts(rows[0]["ts"]) if rows else None
        except Exception:
            return _last_op("gc")

    def loop() -> None:
        time.sleep(grace_s)  # 让服务先起稳，别和启动自检抢资源
        while True:
            try:
                # 先把她的日记/读后感收进库（2026-11-30）。幂等，每轮最多读两个文件。
                try:
                    _ingest_persona(store)
                except Exception as exc:
                    log.warning("persona ingest failed: %s", exc)

                # 待审池放行（2026-12-07，T-330）。
                # 病灶：triage 一直在塞、inbox_promote 却没有任何自动调用者，
                # 12-04 之后 promote 归零、pending 只涨不清 —— 这是「她记不住新事」
                # 的最后一段断头路。只放模型判 keep 的，规则档留给人看。
                #
                # 为什么排在最前面：这一块是纯 SQL + 一次 remember，秒级完成；
                # 后面 flush_deferred 要调判官模型（超时 12s）、triage 要跑语义查重，
                # 一轮下来可能十几分钟。实测把它放在 reap 之后时，容器一重启就被
                # 掐在半路，心跳一次都没落下来（07:22 起 4 分钟没动静）。轻活必须先做。
                try:
                    ap = _auto_promote(store) or {}
                    if ap.get("promoted"):
                        log.info("inbox auto promote: %s 条（候选 %s）",
                                 ap.get("promoted"), ap.get("candidate"))
                    store.db.oplog("inbox_auto_promote_beat", "", {
                        "promoted": ap.get("promoted", 0),
                        "candidate": ap.get("candidate", 0),
                        "filtered": ap.get("filtered") or {}}, actor="scheduler")
                except Exception as exc:
                    log.warning("inbox auto promote failed: %s", exc)

                # 抽取队列放行（2026-12-13，0.6.18）。
                # 与上面同一条断头路：promote_pending 没有自动调用者，队列只攒不清。
                # 同样是最轻的活（查表 + 最多 5 次写入），放在 triage 之前。
                try:
                    ep = _extract_promote(store) or {}
                    if ep.get("promoted") or ep.get("merged"):
                        log.info("extract auto promote: 写入 %s 条、并入 %s 条（待审 %s）",
                                 ep.get("promoted"), ep.get("merged"), ep.get("candidate"))
                    store.db.oplog("extract_auto_promote_beat", "", {
                        "promoted": ep.get("promoted", 0),
                        "merged": ep.get("merged", 0),
                        "dup_skipped": ep.get("dup_skipped", 0),
                        "candidate": ep.get("candidate", 0),
                        "note": ep.get("note", "")}, actor="scheduler")
                except Exception as exc:
                    log.warning("extract auto promote failed: %s", exc)

                # 到期前分诊（2026-11-28）：先判断"该入库还是该丢"，再走清理。
                # 顺序不能反：先 purge 就只剩归档表里躺着的份了，等于把重要的话丢掉。
                #
                # 2026-12-07（T-334）：窗口 48h → 12h，每轮 40 → 60 条。
                # 病灶：窗口 48 小时 + 每轮 40 条 = 日吞吐 1,920，而实际每天新话 2,278 条，
                # 常年欠账；12-02 说的话到今天还压在白板里没判过，她自然"记不住这两天的事"。
                # 12 小时够短：上午说的话，晚上这一轮就能进池；60 条/轮 × 48 轮 = 2,880/天，
                # 留出余量把积压慢慢清掉。提速靠的是 store 侧查重改成向量 top1（T-334 同批），
                # 单条从 3.6 秒降到几十毫秒，不是靠少判。
                try:
                    tr = store.short_triage(apply=True, limit=60, min_age_hours=12) or {}
                    if tr.get("written") or tr.get("kept"):
                        log.info("short triage: candidate=%s kept=%s already_known=%s written=%s",
                                 tr.get("candidate"), tr.get("kept"),
                                 tr.get("already_known"), tr.get("written"))
                except Exception as exc:
                    log.warning("short triage failed: %s", exc)

                # 短记忆流水清理（2026-11-27）：每轮检查都跑，不跟 gc 的 24 小时周期绑。
                # 流水过期是"到点就该走"，拖一天会让"24 小时"变成"最多 48 小时"。
                try:
                    sp = store.short_purge(apply=True) or {}
                    if sp.get("deleted"):
                        log.info("short purge: deleted %s expired rows", sp.get("deleted"))
                except Exception as exc:
                    log.warning("short purge failed: %s", exc)

                # 冷却期挂起的重复条到期收尾（2026-12-04，第 107 节）。
                # 不挂 gc 的 24 小时门槛：待审池每多挂一天，recall 就多带一天噪声，
                # 而这活儿只是把"早该合并的重复条"补一句归档，成本近零。
                try:
                    from .judge import Judge
                    fd = Judge(store).flush_deferred() or {}
                    if fd.get("merged") or fd.get("closed") or fd.get("to_manual"):
                        log.info("judge deferred flush: %s", fd)
                    # 2026-12-07（T-293）：原来只在「有合并/有结案」时留痕，静默跑着就等于没记录，
                    # 监控工具判不了它是「没活」还是「没跑」。每轮无条件写一条心跳。
                    store.db.oplog("flush_deferred", "", {
                        "merged": fd.get("merged", 0), "closed": fd.get("closed", 0),
                        "to_manual": fd.get("to_manual", 0)}, actor="scheduler")
                except Exception as exc:
                    log.warning("judge deferred flush failed: %s", exc)

                # inbox 重复投递结案（2026-12-04，第 119 节）。
                # 病灶：edgeever 同步器按段投递长文档，gate 判 changelog 挂 inbox；
                # 同一批内容早已正式入库，于是待审池一天涨 271 条、无人审。
                # 每轮清一次，只结「内容已在库」的，命中不了的留着。
                try:
                    rp = store.inbox_reap_dups(apply=True) or {}
                    if rp.get("dropped"):
                        log.info("inbox reap: scanned=%s dup=%s dropped=%s kept=%s",
                                 rp.get("scanned"), rp.get("dup"),
                                 rp.get("dropped"), rp.get("kept"))
                    # 2026-12-07（T-293）：同上，每轮无条件留一条心跳，没活也留。
                    store.db.oplog("inbox_reap_dups", "", {
                        "scanned": rp.get("scanned", 0), "dup": rp.get("dup", 0),
                        "dropped": rp.get("dropped", 0), "kept": rp.get("kept", 0)},
                        actor="scheduler")
                except Exception as exc:
                    log.warning("inbox reap failed: %s", exc)

                # 可自验事实自检（2026-12-03，第 82 节第二件）。
                # 用户反馈当不了成长信号（单用户，说"好"是结构性的），机器自验事实是眼下
                # 唯一真实且成本近零的成长信号。每 MNEMO_SELFVERIFY_GAP_D 天跑一次。
                # 只写 audit_alert、不改任何值：探测失败≠事实错（服务停、网断、容器重启中），
                # 机器分不清"值过期"和"此刻不可达"，自动改会把对的改错。
                try:
                    gap_d = float(os.getenv("MNEMO_SELFVERIFY_GAP_D", "7"))
                    last_sv = _last_op("selfverify")
                    now_sv = datetime.now(timezone.utc)
                    gap_sv = 1e9 if last_sv is None else max(
                        0.0, (now_sv - last_sv).total_seconds() / 86400.0)
                    if gap_sv >= gap_d:
                        sv = selfverify.run(store, apply=True) or {}
                        log.info(
                            "selfverify: total=%s checkable=%s ok=%s bad=%s cross=%s unknowable=%s alerts=%s (last %.1fd)",
                            sv.get("total"), sv.get("checkable"), sv.get("ok"),
                            sv.get("mismatch", 0) + sv.get("partial", 0),
                            sv.get("cross"), sv.get("unknowable"),
                            sv.get("alerts_written"), min(gap_sv, 9999),
                        )
                except Exception as exc:
                    log.warning("selfverify failed: %s", exc)

                # W3-2026-12-05 注入：WAL 体积治理。
                # 病灶：mnemo.db-wal 长期停在 87MB 不回收，读者每次都要先过 WAL 索引，
                # 实测 like 单查询 122~305ms。超过 40MB 就截断回写（TRUNCATE），
                # 只影响一次写等待，不动任何数据；失败只记日志，不阻断后面的事。
                # 2026-12-10（题库线 21ad）：门槛从 40MB 降到 8MB（MNEMO_WAL_CKPT_MB 可调）。
                # 40MB 只有大库写得凶时才碰得到，小库一辈子不合；而「库到底多大」「备份要不要
                # 连 -wal 一起带」正是几 MB 就能把人搞糊涂的量级。另给 POST /v1/gc 加了即时合并。
                try:
                    _wal = str(store.db.path) + "-wal"
                    try:
                        _limit_mb = float(os.environ.get("MNEMO_WAL_CKPT_MB", "8") or 8)
                    except Exception:
                        _limit_mb = 8.0
                    if os.path.exists(_wal) and os.path.getsize(_wal) > _limit_mb * 1048576:
                        _mb = round(os.path.getsize(_wal) / 1048576.0, 1)
                        _res = store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        store.db.oplog("wal_ckpt", "maintenance",
                                       {"before_mb": _mb, "result": list(_res or [])})
                        log.info("wal checkpoint: %.1fMB -> %s", _mb, tuple(_res or ()))
                except Exception as exc:
                    log.warning("wal checkpoint failed: %s", exc)

                # W3-2026-12-05 注入：二元组倒排保鲜。
                # like 通道只认「水印一致且未过期」的索引，所以这里发现有变化就重建。
                # 重建走**独立连接**（不碰 store 的共享连接），避免十几秒建表把所有查询
                # 堵在那把全局锁上；建完在 bgindex 里原子换表，读者看不见半成品。
                # 开关 = policy.like.index.enabled，默认关；建过 120 秒内不重复建。
                try:
                    _flag = False
                    try:
                        _flag = bool(store.db.policy().get("like.index.enabled", False))
                    except Exception:
                        _flag = False
                    if _flag:
                        from . import bgindex as _bg
                        import sqlite3 as _sq
                        _tail = 0
                        try:
                            _hard = int(float(store.db.policy().get(
                                "like.index.max_age_hard", 604800) or 604800))
                        except Exception:
                            _hard = 604800
                        try:
                            _cap = int(float(store.db.policy().get(
                                "like.index.tail_max", 2000) or 2000))
                        except Exception:
                            _cap = 2000
                        try:
                            _churn_max = int(float(store.db.policy().get(
                                "like.index.churn_max", 300) or 300))
                        except Exception:
                            _churn_max = 300
                        _why = ""
                        with store.db.lock:
                            try:
                                _need, _why, _tail, _c = _bg.refresh_decision(
                                    store.db.conn, _cap, _churn_max, _hard)
                            except Exception:
                                _need, _why = True, "probe failed"
                        if _need:
                            _c = _sq.connect(str(store.db.path), timeout=60)
                            _c.execute("PRAGMA busy_timeout=60000")
                            try:
                                _r = _bg.build(_c)
                                log.info("bgindex rebuilt: rows=%s grams=%s %.1fs (tail was %s)",
                                         _r.get("rows"), _r.get("grams"), _r.get("seconds"), _tail)
                                # 2026-12-07（T-293）：索引重建原来只写日志不写 oplog，
                                # 数据库层面等于「从来没有过这件事」，监控查不到。
                                store.db.oplog("bgindex", "", {
                                    "rebuild": True, "rows": _r.get("rows"),
                                    "grams": _r.get("grams"), "seconds": _r.get("seconds")},
                                    actor="scheduler")
                            finally:
                                _c.close()
                        elif _tail is not None:
                            log.info("bgindex refresh deferred: tail=%s rows still within cap", _tail)
                            store.db.oplog("bgindex", "", {"rebuild": False, "tail": _tail},
                                           actor="scheduler")
                except Exception as exc:
                    log.warning("bgindex refresh failed: %s", exc)

                # S3-2026-12-10：长条目自动补块——把 S2 的"手工活"变成常驻动作。
                # 此前 `backfill_doc_chunks` 只有人手跑，新进来的长规则/长文档会继续
                # 只编码前 512 token，后半段在向量层永久不可见（Q57 就是这么漏的：
                # 4,188 字的「Magpie NAS 网关速查」，问它后半段的小节永远进不了前五）。
                # 约束：每轮最多 6 条、只碰 doc/rule/fact/procedure；函数自身幂等
                # （同 parent_id 已有块就跳过），所以重复跑不涨行数、不重复编码。
                # 开关 policy.chunk.backfill_auto（默认 1；设 0 等于关掉这条自动线）。
                try:
                    _ck_auto = store.db.policy().get("chunk.backfill_auto", 1)
                    if float(_ck_auto or 0) > 0:
                        _ck = store.backfill_doc_chunks(
                            min_chars=int(float(store.db.policy().get(
                                "chunk.backfill_min_chars", 800) or 800)),
                            limit=int(float(store.db.policy().get(
                                "chunk.backfill_limit", 6) or 6)),
                            max_chars=int(float(store.db.policy().get(
                                "chunk.backfill_max_chars", 8000) or 8000)),
                            kinds=("doc", "rule", "fact", "procedure"),
                        )
                        if _ck.get("chunked"):
                            store.db.oplog("gc", "chunk_backfill", _ck, actor="scheduler")
                            log.info("chunk backfill: docs=%s chunks=%s skipped=%s",
                                     _ck.get("chunked"), _ck.get("chunks"), _ck.get("skipped"))
                except Exception as exc:
                    log.warning("chunk backfill failed: %s", exc)

                # S11-2026-12-10：主题条提炼——把日记/事件里的一句话抽成可检索的 fact。
                # 为什么要它：S10 手工补 Q79（"团建聚餐定了烟雨停"）当场把该题从 99 名拉到第 1，
                # 但一条条手写不可持续。这里只提炼**能逐字核对**的事实（quote 必须在原文里，
                # 校验不过直接丢），宁可漏不许编；开关 policy.distill.enabled 默认 0。
                try:
                    if float(store.db.policy().get("distill.enabled", 0) or 0) > 0:
                        from .distill import Distiller
                        _ds = Distiller(store).run(
                            limit=int(float(store.db.policy().get("distill.max_per_run", 3) or 3)))
                        if _ds.get("made"):
                            store.db.oplog("gc", "distill", _ds, actor="scheduler")
                            log.info("distill: made=%s skipped=%s", _ds.get("made"), _ds.get("skipped"))
                except Exception as exc:
                    log.warning("distill failed: %s", exc)

                # T34-2026-12-11：影子抽取日任务。
                # 为什么放这儿而不是 NAS cron：QNAP 的 crontab 不持久、容器重启就没了；
                # scheduler 本来就在 loop 里每分钟醒一次，加一段判断最省事。
                # 只写 extract_candidate 影子表（不碰 memory），目的是攒"候选 → 人工核"
                # 样本给 T35 定 promote 闸；单次抽样的候选不成样本（T38：三次跑 Jaccard 0.05–0.09）。
                # 开关 policy.extract.nightly（默认 0，发版后由人打开）；时刻 policy.extract.nightly_at。
                # op 用 'extract' 而非 'gc'：12-10 那次事故就是别的任务借 op='gc' 写日志，
                # 把 _last_gc() 骗成"刚刚维护过"，每日维护静默停摆了一个月。
                try:
                    if float(store.db.policy().get("extract.nightly", 0) or 0) > 0:
                        _atel = str(store.db.policy().get("extract.nightly_at", "04:30") or "04:30")
                        _nowl = datetime.now()
                        if nightly_extract_due(last=_last_op("extract"), now=_nowl, at=_atel):
                            from .extract_v2 import nightly as _nightly
                            _ex = _nightly(
                                store,
                                sessions=int(float(store.db.policy().get(
                                    "extract.nightly_sessions", 5) or 5)),
                                out_dir=str(store.db.policy().get(
                                    "extract.nightly_out", "") or ""),
                                # 2026-12-12：日任务真写库的开关。默认 0，等于「只产候选」；
                                # 打开后仍走 batch_dedupe + 日配额（extract.promote_daily_cap），
                                # 这两道闸是「一晚 72 条、一个月 +1700」实测之后才有的。
                                promote=float(store.db.policy().get(
                                    "extract.nightly_promote", 0) or 0) > 0,
                                promote_limit=int(float(store.db.policy().get(
                                    "extract.nightly_promote_limit", 20) or 20)),
                            )
                            store.db.oplog("extract", "nightly", _ex, actor="scheduler")
                            log.info("nightly extract: sessions=%s cand=%s add=%s saved=%s took=%sms",
                                     _ex.get("sessions"), _ex.get("cand"), _ex.get("add"),
                                     _ex.get("saved"), _ex.get("took_ms"))
                except Exception as exc:
                    log.warning("nightly extract failed: %s", exc)

                last = _last_gc()
                now = datetime.now(timezone.utc)
                gap_h = 1e9 if last is None else max(0.0, (now - last).total_seconds() / 3600.0)
                if is_due(last, now, max_gap_h):
                    log.info("maintenance due (last gc %.1fh ago): gc + grow", min(gap_h, 9999))
                    t0 = time.time()
                    res = store.gc(apply=True) or {}
                    # 2026-11-28 曾整条注释掉 grow，理由是"【聚合】条是机器写给机器的，清库时 152 条全被删"。
                    # 2026-12-01 复查，两条理由都不成立：166 条被删的聚合里 148 条是 11-28 人工清库
                    # 顺手扫的、156 条 retention ≥0.9；活着的 62 条里 51 条带具体技术料。
                    # 但【聚合】条确实会混弱条，所以定时只跑 consolidate=False 的三件安全动作
                    # （冲突消解 / 程序性晋升 / 权重自调，三者都不新增任何条目），
                    # 要产洞察仍手动调 memory_grow。
                    # 副本库实测三件在现库上：状态变化 0 条、edge 3577→3577、active 706 不变。
                    # 2026-12-03：恢复 consolidate=True。此前定时只跑三件安全动作，
                    # 结果"产洞察"只剩"写入满 20 条"一个入口；实测 12-01 后连续三天
                    # 零新洞察，自我成长实际停摆。现在每晚也聚一次，靠 growth 里的
                    # 簇成员上限（grow_cluster_max，默认 10）挡住 253 条那种泛化大簇。
                    try:
                        gres = store.grow(reason="scheduler", consolidate=True) or {}
                        store.db.oplog(
                            "grow",
                            "maintenance",
                            {
                                "trigger": "interval-check",
                                "consolidate": True,
                                "actions": gres.get("actions", {}),
                            },
                            actor="scheduler",
                        )
                    except Exception as exc:
                        log.warning("scheduler grow failed: %s", exc)
                    store.db.oplog(
                        op="gc",
                        target="maintenance",
                        detail={
                            "trigger": "interval-check",
                            "gap_hours": round(min(gap_h, 9999), 2),
                            "took_ms": int((time.time() - t0) * 1000),
                            "summary": res.get("summary", {}),
                        },
                        actor="scheduler",
                    )
                else:
                    log.info(
                        "maintenance not due (last gc %.1fh ago, threshold %.0fh)",
                        min(gap_h, 9999),
                        max_gap_h,
                    )
            except Exception as exc:
                log.exception("daily maintenance failed: %s", exc)
            time.sleep(check_min * 60)

    t = threading.Thread(target=loop, name="mnemo-scheduler", daemon=True)
    t.start()
    return t
