"""内容守卫：写进来的内容先过这几道；读出去的再补一句人话。

2026-12-12（结构收口第十二刀）：从 api.py 搬出来。搬的是「内容」相关的判断，
与「谁在写」（api_client.py）分开：
- 注入短缓存（同一个问句 45 秒内不重算，任何写入把纪元加一整体失效）；
- 长文提醒（非文档类超过 2000 字，提示拆分）；
- 编码守卫（问号条/替换符在入口拦下，宁可 400 让人看见）；
- 时间戳归一（「2026年12月10日」→ `2026-12-10T00:00:00Z`，只按字面不做时区换算）；
- 参数忽略说明（不认识的查询参数原样告诉调用方，不再「当没听见」）。

全部是无状态纯函数（注入缓存的 45 秒字典是本模块唯一的活状态），
所以直接做成模块级函数，api.py 里 `from .api_gate import ...` 即可，
调用点一个字不改。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from fastapi import HTTPException, Request

log = logging.getLogger("mnemo.api")

# ---------------------------------------------------------------- 注入短缓存
# 2026-12-06（T-261）：实测 24 小时注入 2533 次、不同问句只有 134 个（重复率 94.7%），
# 每次都要跑一遍完整检索（p50 约 480ms，备份类问句 890ms）。同一个问句短时间反复问，
# 结果没理由重算。默认 45 秒；任何写入把纪元加一，缓存整体失效，避免发旧结果。
_INJECT_CACHE: dict[tuple, tuple[float, dict[str, Any]]] = {}
_INJECT_EPOCH = 0
_INJECT_TTL = 45.0
_INJECT_CACHE_MAX = 256

_INJECT_BURST: dict[str, list[float]] = {}


def _inject_client_label(client: str) -> str:
    """注入端名记账：3 秒内同一个端连打 ≥5 次，判为批量回放，端名加 replay: 前缀。

    2026-12-07（T-263）：昨天 2533 次注入里 2508 次是脚本成串跑（最长一串 236 条），
    但和真人共用一个端名，导致「注入次数」根本没法当使用量看。这里只改记账标签，
    不改权限、不改检索、不改缓存。
    """
    now = time.time()
    arr = _INJECT_BURST.setdefault(client, [])
    arr.append(now)
    # 4 秒窗口、≥3 次即判回放：实测脚本节奏是 1 秒 1 条，原来 5 次/3 秒根本打不上
    # （每条耗时 0.8~1 秒，第 5 次时最早那条已经滑出窗口）。
    while arr and now - arr[0] > 4.0:
        arr.pop(0)
    if len(arr) >= 3 and not client.startswith(("replay:", "test:")):
        return "replay:" + client
    return client


def _inject_cache_key(*parts: Any) -> tuple:
    return (_INJECT_EPOCH,) + parts


def _inject_cache_get(key: tuple) -> dict[str, Any] | None:
    hit = _INJECT_CACHE.get(key)
    if not hit:
        return None
    ts, payload = hit
    if time.time() - ts > _INJECT_TTL:
        _INJECT_CACHE.pop(key, None)
        return None
    return payload


def _inject_cache_put(key: tuple, payload: dict[str, Any]) -> None:
    if len(_INJECT_CACHE) >= _INJECT_CACHE_MAX:
        _INJECT_CACHE.clear()
    _INJECT_CACHE[key] = (time.time(), payload)


def _inject_cache_clear() -> None:
    global _INJECT_EPOCH
    _INJECT_EPOCH += 1
    _INJECT_CACHE.clear()


# ---------------------------------------------------------------- 写入侧守卫
def too_long_warn(content: str, kind: str | None) -> dict[str, Any]:
    """长文提醒（2026-11-25）：非文档类 > 2000 字，十有八九是一堆事堆成一条，提示拆分。"""
    if (kind or "") in ("doc", "doc_chunk"):
        return {}
    if len(content or "") > 2000:
        return {"warn": "too-long: 正文超过 2000 字。一条只写一件事，长文会稀释向量、检索对不上"}
    return {}


def _lossy_text(txt: str) -> str:
    """返回命中的编码破坏形态（空串=没问题）。"""
    if "???" in txt:
        return "连续问号（客户端把中文转成了 ?）"
    if "\ufffd" in txt:
        return "替换符 U+FFFD（解码时丢字节）"
    return ""


def _guard_encoding(body, cid: str, request, kind: str) -> None:
    """写入前挡编码破坏：宁可 400 让人看见，也不让问号条静默进库。

    起因（2026-12-05）：多个 MCP 客户端写进来的中文全变成问号，库里
    content 十六进制是 5736203F3F3F3F3A…。客户端有损转换丢掉的字节
    服务端救不回来，只能在入口拦。
    """
    txt = "%s\n%s" % (body.title or "", body.content or "")
    why = _lossy_text(txt)
    if not why:
        return
    if (request.headers.get("x-allow-lossy") or "").strip().lower() in ("1", "true", "yes"):
        log.warning("编码破坏但被 x-allow-lossy 放行：client=%s why=%s", cid, why)
        return
    if kind in ("doc", "doc_chunk"):
        log.warning("编码破坏（文档类，仅记日志）：client=%s why=%s len=%d", cid, why, len(txt))
        return
    log.warning("编码破坏写入被拒：client=%s why=%s", cid, why)
    raise HTTPException(status_code=400, detail={
        "error": "lossy_encoding",
        "why": why,
        "client": cid,
        "fix": "请求体必须是 UTF-8 字节。PowerShell 用 [Text.Encoding]::UTF8.GetBytes($json)；"
               "Python 用 json.dumps(obj, ensure_ascii=False).encode('utf-8')；"
               "curl 用 --data-binary @file.json 且文件存 UTF-8。",
        "force": "确认内容确实该带问号/替换符时，加请求头 x-allow-lossy: 1",
    })


# ---------------------------------------------------------------- 读侧顺带做的两件事
def _norm_stamp(s: str) -> str | None:
    """把常见的时间写法归一成 YYYY-MM-DDTHH:MM:SSZ（只按字面，不做时区换算）。

    2026-12-10（21z）：库里原来只有「写进来的时间」，没有「事情发生的时间」，
    而题库与真实使用都靠后者（半年前换的路由器、上周三改的密码）。
    """
    t = str(s or "").strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?", t)
    if not m:
        return None
    y, mo, d, hh, mi, se = m.groups()
    try:
        return "%04d-%02d-%02dT%02d:%02d:%02dZ" % (int(y), int(mo), int(d),
                                                  int(hh or 0), int(mi or 0), int(se or 0))
    except Exception:
        return None


def _note_ignored(out: Any, request: Request, allowed: set, alias: dict) -> Any:
    """不认识的查询参数不再「当没听见」：原样告诉调用方哪几个被忽略、大概想用哪个。

    2026-12-10（21z）：体检时传 status=deleted 得到的是 4 条正常记忆 + 200，
    调用方以为自己筛成功了。这种事不能靠人记文档，得让回体自己说话。
    """
    if not isinstance(out, dict):
        return out
    got = [k for k in request.query_params.keys() if k not in allowed]
    if not got:
        return out
    out["ignored_params"] = got
    nice = [("%s（你想用的是 %s 吧）" % (k, alias[k])) if k in alias else k for k in got]
    out["hint"] = ("这些参数没生效、已被忽略：" + "、".join(nice) +
                   "。这个接口认的是 " + "、".join(sorted(allowed)) + "。")
    return out
