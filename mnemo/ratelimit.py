"""模型端限流闸：把「对方让我慢一点」这件事记住，冷却期内直接失败，不再打网络。

2026-12-14 起因（线上实测，不是猜的）：闸内 `docker logs` 里 06:26~06:31 连着几十行
`HTTP Error 429: Too Many Requests`，`profile extract failed twice` 与
`queue xxx dropped after 5 tries` 混在一起。两个后果：

1. **越急越糟**：原来的重试是「1 秒后再打一次」，提取队列一次跑 3 个会话、每个失败还各
   重试一次，429 冷却是按时间算的，越打越久打不通，5 次之后队列行被删——
   抽取就此丢掉（水位没推进，夜跑还能捡回来，但白天这几段对话的抽取就是没了）。
2. **写口被拖**：画像是写入路径上顺带抽的，重试期间写请求要陪着等。

所以这里只做一件事：**记住冷却截止时间**。所有模型调用前先 `guard()`，
冷却期内立即抛 `RateLimited`，不打网络；调用方看到这个异常应当"本轮先停"，
而不是"这条失败了"——限流不是这条数据的问题。

刻意不做：
- 不 sleep 等待（服务端线程不能被一条 429 拖住几十秒，尤其写口）；
- 不猜对方的窗口算法，只信 `Retry-After`，没有就取默认值；
- 不区分 429/503 的语义差别，两者都是"稍后再来"。
"""
from __future__ import annotations

import threading
import time

LOCK = threading.Lock()
_STATE = {"until": 0.0, "hits": 0}

# 默认冷却：没有 Retry-After 时保守取 5 秒。上限 120 秒——真被要求等更久，
# 与其让调用方反复试探，不如干脆这一批次先停，下一轮再来。
DEFAULT_WAIT = 5.0
MAX_WAIT = 120.0
MIN_WAIT = 0.5


class RateLimited(Exception):
    """模型端要求稍后再来。调用方应当停在批次层面，不要当成单条失败。"""


def retry_after_seconds(headers, default: float = DEFAULT_WAIT) -> float:
    """从响应头里取 Retry-After（秒）。取不到、或写成 HTTP-date 时用默认值。"""
    raw = None
    try:
        if headers is not None:
            raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:
        raw = None
    if not raw:
        return default
    try:
        sec = float(str(raw).strip())
    except (TypeError, ValueError):
        # HTTP-date 形式（"Wed, 21 Oct ..."）不解析：算出来也未必准，宁可取默认值
        return default
    return max(MIN_WAIT, min(sec, MAX_WAIT))


def note(seconds: float) -> float:
    """记一次限流，返回本次设的冷却截止（epoch 秒）。多次并发只取最晚的那个。"""
    try:
        sec = max(MIN_WAIT, min(float(seconds), MAX_WAIT))
    except (TypeError, ValueError):
        sec = DEFAULT_WAIT
    until = time.time() + sec
    with LOCK:
        _STATE["until"] = max(_STATE["until"], until)
        _STATE["hits"] += 1
    return _STATE["until"]


def remaining() -> float:
    """还剩多少秒冷却。0 表示可以打了。"""
    with LOCK:
        return max(0.0, _STATE["until"] - time.time())


def guard() -> None:
    """冷却期内直接抛，省掉一次注定失败的请求（也省掉一次 429 排队）。"""
    left = remaining()
    if left > 0:
        raise RateLimited("模型限流冷却中，还要 %.1f 秒" % left)


def reset() -> None:
    """清空冷却。只给单测和运维手工解冻用。"""
    with LOCK:
        _STATE["until"] = 0.0
        _STATE["hits"] = 0
