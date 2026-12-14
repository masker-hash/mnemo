"""模型调用的降级链：主模型被限流时，换一个模型继续，而不是整轮停摆。

背景（2026-12-14 线上）：网关 `ai-magpie` 上的 `trae-cn/deepseek-v4.1-flash-max`
配额被打满，`Retry-After` 一直给 120 秒。冷却闸能让服务不再自残，但抽取产能是零——
一天里的对话全都排队等一个永远在冷却的模型。

网关本身有 `group/never-stuck`、`group/free-fallback` 这类"服务端自己会换"的组，
可以直接配进降级链。候选模型从**数据目录里的 `llm_models.json`** 读，调用时按文件
修改时间缓存——**改文件即生效，不用重启**（env 改不了，那是容器启动参数）。

文件格式（两种都认）：
  ["group/never-stuck", "group/free-fallback"]
  {"models": ["group/never-stuck"]}

语义（与 mnemo/ratelimit.py 配合，别搞混）：
- 先按主模型打；429/503 就换下一个候选，**同一轮里换**，不让写口陪等；
- 全部候选都被限流，才记冷却（取最晚的 Retry-After）并抛 `RateLimited`；
- 冷却期内连第一个候选都不打，直接抛（由 ratelimit.guard 负责）；
- 其他错误（500/超时）原样抛给调用方，沿用它们各自的重试策略。
"""
from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.request

from .ratelimit import (DEFAULT_WAIT, RateLimited, guard, note,
                        retry_after_seconds)

log = logging.getLogger("mnemo.llm")

_CACHE: dict[str, tuple[float, list[str]]] = {}

# 2026-12-14：换过一次之后记住谁还能用，别每次都先撞那个正在限流的主模型。
# 线上主模型一整天 429，每次调用都先陪一次失败（0.5 秒 + 一条 429）纯属浪费。
_PREFER = {"model": "", "until": 0.0}
PREFER_SEC = 600.0


def preferred_model() -> str:
    if _PREFER["model"] and _PREFER["until"] > time.time():
        return _PREFER["model"]
    return ""


def _ordered(primary: str, models: list[str]) -> list[str]:
    out = [primary] + [m for m in models if m != primary]
    pref = preferred_model()
    if pref and pref in out:
        return [pref] + [m for m in out if m != pref]
    return out


def reset_preference() -> None:
    """清掉"先打谁"的记忆。单测与运维手工恢复时用。"""
    _PREFER["model"] = ""
    _PREFER["until"] = 0.0


def _remember(model: str, primary: str) -> None:
    if model and model != primary:
        _PREFER["model"] = model
        _PREFER["until"] = time.time() + PREFER_SEC
    elif model == primary:
        # 主模型又能用了：把偏好清掉，回到"先打主模型"
        _PREFER["model"] = ""
        _PREFER["until"] = 0.0


def _path(settings):
    root = getattr(settings, "data_dir", None)
    if not root:
        return None
    try:
        return root / "llm_models.json"
    except TypeError:
        return None


def fallback_models(settings) -> list[str]:
    """主模型之后要试的候选。文件不存在就是空列表（等于原来的单模型行为）。"""
    p = _path(settings)
    if p is None:
        return []
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return []
    hit = _CACHE.get(str(p))
    if hit and hit[0] == mtime:
        return hit[1]
    models: list[str] = []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("models") or []
        if isinstance(raw, list):
            models = [str(m).strip() for m in raw if str(m).strip()]
    except Exception as exc:  # noqa: BLE001
        log.warning("llm_models.json 解析失败，按单模型跑：%s", exc)
        models = []
    _CACHE[str(p)] = (mtime, models)
    return models


def post(settings, payload: dict, timeout: float = 90.0) -> dict:
    """发一次 chat/completions，返回解析后的 JSON。失败按语义抛异常。"""
    url = (getattr(settings, "llm_url", "") or "").rstrip("/")
    primary = str((payload or {}).get("model") or getattr(settings, "llm_model", "") or "")
    if not url or not primary:
        raise RuntimeError("没有配置 LLM（llm_url / llm_model 为空）")
    guard()
    models = _ordered(primary, fallback_models(settings))
    key = getattr(settings, "llm_key", "") or ""
    last: Exception | None = None
    last_wait = DEFAULT_WAIT
    for i, model in enumerate(models):
        body = dict(payload)
        body["model"] = model
        req = urllib.request.Request(
            url + "/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer %s" % key if key else ""},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            _remember(model, primary)
            return data
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503):
                last = exc
                last_wait = retry_after_seconds(getattr(exc, "headers", None))
                if i + 1 < len(models):
                    log.info("llm %s 被限流（%s），改试 %s（当前偏好=%s）",
                             model, exc.code, models[i + 1], preferred_model() or "-")
                    continue
                sec = note(last_wait)
                raise RateLimited("候选全部被限流，冷却 %.1f 秒" % max(
                    0.0, sec - time.time())) from exc
            raise
        except (socket.timeout, TimeoutError) as exc:
            # 2026-12-14：超时也算"这个模型现在不好使"。线上实测主模型判官一次要 24.6 秒，
            # 而候选 group/never-stuck 1.3 秒就回；旧逻辑超时直接抛，等于短超时形同虚设。
            last = exc
            if i + 1 < len(models):
                log.info("llm %s 超时（%.0f 秒），改试 %s（当前偏好=%s）",
                         model, timeout, models[i + 1], preferred_model() or "-")
                continue
            raise
        except urllib.error.URLError as exc:
            # 连不上/连接被重置同属链路故障，换候选再试一次（真·配置错会在下一个候选上复现）
            last = exc
            if i + 1 < len(models):
                log.info("llm %s 连接异常（%s），改试 %s", model, getattr(exc, "reason", exc),
                         models[i + 1])
                continue
            raise
    if last is not None:
        raise RateLimited("候选全部被限流") from last
    raise RuntimeError("没有可用模型")
