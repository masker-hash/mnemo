# -*- coding: utf-8 -*-
"""白板入队后的消费线程（第 31 层，2026-12-12）。

为什么要单独一个线程，而不是塞进 scheduler：
scheduler 默认 30 分钟才醒一次（MNEMO_CHECK_MIN，见 scheduler.start），它跑的是维护类
重任务（gc / 遗忘衰减 / 归档 / 切块 / 提炼）。把抽取塞进去，要么被拖到下一次醒
（延迟还是半小时起），要么为了它把整个维护节奏改成每秒一次（维护任务开销会翻几十倍）。
所以这里独立一条轻线程：队列空时每轮只做一次 SELECT，成本可忽略。

节奏与开关（policy，改完即生效，不用重启）：
  extract.queue_on_write      1     白板写入时入队
  extract.queue_tick_sec      15    线程多久看一次队列
  extract.queue_quiet_sec     45    会话静默多久才抽（等这段话说完）
  extract.queue_batch         3     一轮最多处理几个会话
  extract.queue_promote       1     抽完立即晋升
  extract.queue_promote_limit 5     一轮最多晋升几条（仍受 extract.promote_daily_cap 日配额约束）

环境变量 MNEMO_QUEUE=0 可整体关掉这条线，退回纯夜跑。
"""
from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger("mnemo.queue")


def _pol_float(db, key: str, default: float) -> float:
    try:
        return float(db.policy().get(key, default) or default)
    except Exception:
        return float(default)


def start(store) -> threading.Thread | None:
    if str(os.getenv("MNEMO_QUEUE", "1")).strip().lower() in ("0", "false", "off"):
        return None
    grace = max(3, int(os.getenv("MNEMO_QUEUE_GRACE", "20")))
    # 单例：热重载或重复启动时不叠第二条线程
    running = getattr(store, "_queue_thread", None)
    if running is not None and getattr(running, "is_alive", lambda: False)():
        return running

    def loop() -> None:
        time.sleep(grace)  # 让服务与库先起稳，别和启动自检抢
        last_gate = 0.0
        while True:
            tick = 15.0
            try:
                db = store.db
                tick = max(3.0, _pol_float(db, "extract.queue_tick_sec", 15))
                quiet = max(0.0, _pol_float(db, "extract.queue_quiet_sec", 45))
                batch = max(1, int(_pol_float(db, "extract.queue_batch", 3)))
                do_promote = _pol_float(db, "extract.queue_promote", 1) > 0
                plimit = max(1, int(_pol_float(db, "extract.queue_promote_limit", 5)))
                from .extract_v2 import consume_queue_once, gate_unpromotable
                # 每 5 分钟落定一次"类型不在晋升白名单"的死 pending（0.6.4）：
                # 这些条目 promote_pending 永远选不中，不落定就会一路攒到 TTL。
                if time.time() - last_gate >= 300:
                    last_gate = time.time()
                    try:
                        g = gate_unpromotable(store, actor="queue")
                        if g.get("gated"):
                            log.info("gate: type_gated %s 条（kinds=%s）", g["gated"], g.get("kinds"))
                    except Exception as ge:  # noqa: BLE001
                        log.warning("gate failed: %s", ge)
                r = consume_queue_once(store, limit=batch, quiet_sec=quiet,
                                       promote=do_promote, promote_limit=plimit)
                # 事实补抽（2026-12-14）：写路径上抽失败的那些记忆，等模型冷却过了再补。
                # 没有待办时 drain_once 只做一次空表查询；冷却期内直接返回。
                try:
                    from .profile_backlog import drain_once as _drain
                    b = _drain(store, limit=2)
                except Exception as be:  # noqa: BLE001
                    b = {}
                    log.warning("profile backlog failed: %s", be)
                _pr = r.get("promote") or {}
                if (r.get("sessions") or r.get("failed")
                        or _pr.get("promoted") or r.get("error")):
                    log.info("queue: sessions=%s cand=%s add=%s skipped=%s failed=%s promoted=%s",
                             r.get("sessions"), r.get("cand"), r.get("add"),
                             r.get("skipped"), r.get("failed"), _pr.get("promoted"))
                    try:
                        db.oplog("extract_queue", "", r, actor="queue")
                    except Exception:
                        pass
            except Exception as exc:
                # 线程不能死：任何一轮出错都退到下一轮，日志留痕
                log.warning("queue loop failed: %s", exc)
            time.sleep(min(60.0, tick))

    t = threading.Thread(target=loop, name="mnemo-extract-queue", daemon=True)
    t.start()
    try:
        store._queue_thread = t
    except Exception:
        pass
    return t
