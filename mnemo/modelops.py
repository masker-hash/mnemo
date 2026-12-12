# -*- coding: utf-8 -*-
"""模型配置（S21）：让不会命令行的人在面板里换模型。

这块管两种完全不同的"模型"，先分清楚，否则一定会改错地方：

1) **语言模型（LLM）**：只在四个地方用到——白板分诊、判重要不要合并、成长摘要、
   从日记里提炼事实。它**不影响"能不能搜到"**，只影响"判得准不准、写得顺不顺"。
   线上任何一个 OpenAI 兼容网关都行；线下是 Ollama / LM Studio / llama.cpp / vLLM。
   换它很轻：改三个字符串，下一次调用就用新的，不用重启、不用重建索引。

2) **向量模型（embed）**：决定每一条记忆被压成多少个数字（维度），也决定检索质量。
   它不是"配置"，是"索引的形状"——vec0 表在库里写死了 float[512]，
   **换维度必须删表重建 + 把全库正文重新编码一遍**。所以这一块要单独确认、
   单独跑后台任务、跑完才准搜（搜索中途会变慢，但不会报错）。

为什么配置落在 data 目录的文件（llm.json / embed.json）而不是只认环境变量：
   不懂电脑的人不会改 .env，更不会重建容器；而且面板改完要"立刻生效"。
   文件是给人看的、能备份、能删掉恢复默认；环境变量仍然优先于"没有文件"的情况，
   但有文件时以文件为准（用户最后一次在面板上的选择，就是他的意图）。

三档优先级（LLM）：/data/llm_off（总闸，存在即关闭） > /data/llm.json > 环境变量。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("mnemo.modelops")

LLM_FILE = "llm.json"
EMBED_FILE = "embed.json"
OFF_FILE = "llm_off"

# ------------------------------------------------------------------ 预设
# 每个预设只填"服务地址 + 一个能用的模型名"，密钥由用户自己贴。
# 为什么给预设而不是让人手填：地址里少一个 /v1、多一个 /chat/completions，
# 都会变成 404/405，而报错信息对不懂技术的人等于没说。
PRESETS: list[dict[str, Any]] = [
    {
        "id": "ollama", "group": "local", "label": "Ollama（本机）",
        "base": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b-instruct",
        "needs_key": False,
        "doc": "先在本机装 Ollama，再 `ollama pull qwen2.5:7b-instruct`。全程不出网，7B 模型约占 5GB 内存。",
    },
    {
        "id": "lmstudio", "group": "local", "label": "LM Studio（本机）",
        "base": "http://127.0.0.1:1234/v1", "model": "qwen2.5-7b-instruct",
        "needs_key": False,
        "doc": "LM Studio 里打开 Local Server 即可；模型名是它界面上显示的那个。",
    },
    {
        "id": "llamacpp", "group": "local", "label": "llama.cpp server",
        "base": "http://127.0.0.1:8080/v1", "model": "local-model",
        "needs_key": False,
        "doc": "`llama-server -m 模型.gguf` 默认就开在 8080，模型名随便填。",
    },
    {
        "id": "vllm", "group": "local", "label": "vLLM（局域网另一台机器）",
        "base": "http://192.168.1.10:8000/v1", "model": "Qwen2.5-7B-Instruct",
        "needs_key": False,
        "doc": "把地址换成那台机器的内网 IP；同一局域网内的 NAS 也能这么接。",
    },
    {
        "id": "deepseek", "group": "online", "label": "DeepSeek",
        "base": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "needs_key": True, "doc": "便宜、中文好，适合做分诊和判重。",
    },
    {
        "id": "dashscope", "group": "online", "label": "通义千问（阿里云）",
        "base": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus",
        "needs_key": True, "doc": "注意地址里那段 compatible-mode，少写了会 404。",
    },
    {
        "id": "zhipu", "group": "online", "label": "智谱 GLM",
        "base": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash",
        "needs_key": True, "doc": "glm-4-flash 有免费额度，先拿它试通最省事。",
    },
    {
        "id": "siliconflow", "group": "online", "label": "硅基流动",
        "base": "https://api.siliconflow.cn/v1", "model": "Qwen/Qwen2.5-7B-Instruct",
        "needs_key": True, "doc": "模型名带斜杠，一个账号能用很多开源模型。",
    },
    {
        "id": "moonshot", "group": "online", "label": "Kimi（月之暗面）",
        "base": "https://api.moonshot.cn/v1", "model": "moonshot-v1-8k",
        "needs_key": True, "doc": "长文本便宜，摘要和提炼够用。",
    },
    {
        "id": "openai", "group": "online", "label": "OpenAI",
        "base": "https://api.openai.com/v1", "model": "gpt-4o-mini",
        "needs_key": True, "doc": "需要能连出去的网；国内直连多半超时。",
    },
    {
        "id": "openrouter", "group": "online", "label": "OpenRouter（聚合）",
        "base": "https://openrouter.ai/api/v1", "model": "qwen/qwen-2.5-7b-instruct",
        "needs_key": True, "doc": "一个 key 试多家模型，适合比较谁更准。",
    },
]


# ------------------------------------------------------------------ 小工具
def _data_file(data_dir: Path, name: str) -> Path:
    return Path(data_dir) / name


def _read_json(p: Path) -> dict[str, Any]:
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _write_json(p: Path, obj: dict[str, Any]) -> None:
    """原子写：先写 .tmp 再替换。

    为什么：面板保存的一瞬间如果断电/进程被杀，直接写会把原文件截成半截，
    下次启动读不出来 → 用户会以为"改了没用"。tmp+replace 要么新要么旧。
    """
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def chat_url(base: str) -> str:
    """把用户填的地址补成真正的 /chat/completions 端点。

    容忍三种常见填法：只有域名、带 /v1、直接贴完整端点。
    """
    u = (base or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/chat/completions"):
        return u
    return u + "/chat/completions"


def models_url(base: str) -> str:
    u = (base or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")]
    return (u + "/models") if u else ""


def mask_key(key: str) -> str:
    """密钥只回显尾部 4 位。宁可不给提示，也不让整串在浏览器里躺着。"""
    k = (key or "").strip()
    if not k:
        return ""
    return "…" + k[-4:] if len(k) > 8 else "已设置"


# ------------------------------------------------------------------ LLM 读写
def llm_config(data_dir: Path, settings=None) -> dict[str, Any]:
    """面板要看的"当前语言模型状态"。

    三个来源要分清，否则用户会对着环境变量改半天、而实际生效的是文件：
      off  = 总闸文件存在（四个模块全走"没配模型"的回退分支）
      file = /data/llm.json 里那份（面板保存过）
      env  = 只在环境变量里（部署时 .env 写的）
    """
    d = Path(data_dir)
    off = (d / OFF_FILE).exists()
    f = _read_json(d / LLM_FILE)
    url = ""
    source = "none"
    # 2026-12-12：save_llm 写的键叫 base，早期草稿里叫 url —— 两个都认，
    # 否则面板保存完自己读回来会显示"来源：环境变量"（看起来像没保存）。
    base_in_file = str(f.get("base") or f.get("url") or "")
    if base_in_file:
        url, source = base_in_file, "file"
    elif settings is not None and getattr(settings, "llm_url", ""):
        url, source = str(settings.llm_url), "env"
    return {
        "off": off,
        "source": "off" if off else source,
        "base": url,
        "chat_url": chat_url(url),
        "model": (f.get("model") if f.get("model") else (getattr(settings, "llm_model", "") if settings else "")) or "",
        "key_set": bool(f.get("key") or (getattr(settings, "llm_key", "") if settings else "")),
        "key_hint": mask_key(str(f.get("key") or (getattr(settings, "llm_key", "") if settings else ""))),
        "updated_at": f.get("updated_at") or "",
        "note": f.get("note") or "",
    }


def save_llm(data_dir: Path, settings, *, base: str, model: str, key: Any, note: str = "") -> dict[str, Any]:
    """保存并**就地生效**。

    关键点：不改 Settings 的类型、不重建 store、不重启进程。
    四个模块（write_ops/judge/growth/distill）拿的都是同一个 Settings 实例，
    改它的三个字段＝下一次调用立刻换模型。key 传 None 表示"不动原来的密钥"，
    传空串表示"清掉密钥"——这两种意图在面板上必须能分开。
    """
    d = Path(data_dir)
    old = _read_json(d / LLM_FILE)
    entry = {"base": (base or "").strip().rstrip("/"), "model": (model or "").strip()}
    if key is None:
        entry["key"] = old.get("key", "")
    else:
        entry["key"] = str(key).strip()
    entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if note:
        entry["note"] = note
    # 校验：地址必须能拼出端点，模型名不能空。宁可现在就拒，也不要等第一次分诊
    # 静默回退到规则路径（那样用户只会觉得"换了模型没变聪明"）。
    if not entry["base"]:
        raise ValueError("服务地址不能为空")
    if not entry["model"]:
        raise ValueError("模型名不能为空")
    if not entry["base"].startswith(("http://", "https://")):
        raise ValueError("服务地址要以 http:// 或 https:// 开头")
    _write_json(d / LLM_FILE, entry)
    url = chat_url(entry["base"])[: -len("/chat/completions")]
    apply_live(settings, url, entry["key"], entry["model"])
    log.info("llm 配置已更新并生效：%s model=%s key=%s", url, entry["model"], "set" if entry["key"] else "none")
    return llm_config(d, settings)


def apply_live(settings, url: str, key: str, model: str) -> None:
    """把新配置写进活着的 Settings 实例 + 进程环境变量。

    为什么还要写 os.environ：write_ops 的分诊函数历史上是直读环境变量的
    （S21 已改成读 settings，但留这一手，防止以后有人再写一处直读）。
    """
    if settings is not None:
        try:
            settings.llm_url = url or ""
            settings.llm_key = key or ""
            settings.llm_model = model or ""
            settings.llm_disabled_by_file = False
        except Exception:  # pragma: no cover - 冻结的 dataclass 也不该走到这里
            log.warning("apply_live: settings 不可写，只改了环境变量")
    os.environ["MNEMO_LLM_URL"] = url or ""
    os.environ["MNEMO_LLM_MODEL"] = model or ""
    os.environ["MNEMO_LLM_KEY"] = key or ""


def set_off(data_dir: Path, settings, on: bool) -> dict[str, Any]:
    """总闸开关。开＝写文件并清空运行时地址；关＝删文件并把文件里的配置重新装上。

    为什么用文件而不是布尔配置项：容器里改文件不用重建、不用重启，
    主人凌晨两点想关掉模型，操作就是"建个文件"。
    """
    d = Path(data_dir)
    p = d / OFF_FILE
    if on:
        p.write_text("model gateway disabled by panel\n", encoding="utf-8")
        if settings is not None:
            settings.llm_url = ""
            settings.llm_disabled_by_file = True
        os.environ["MNEMO_LLM_URL"] = ""
        log.warning("语言模型总闸：已关闭（%s 存在）", p)
    else:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        f = _read_json(d / LLM_FILE)
        if f.get("base"):
            apply_live(settings, chat_url(f["base"])[: -len("/chat/completions")], f.get("key", ""), f.get("model", ""))
            if settings is not None:
                settings.llm_disabled_by_file = False
        log.info("语言模型总闸：已打开")
    return llm_config(d, settings)


def test_chat(base: str, key: str, model: str, timeout: float = 20.0) -> dict[str, Any]:
    """真发一次最小请求。测的是"这台机器现在能不能到这个服务"，不是"key 对不对"这种猜。

    用 max_tokens=1 的 ping：花钱几乎为零，但会真的走一遍 DNS、TLS、鉴权、模型调度。
    返回里带延迟，是因为分诊是 6 条一批同步等的——超过 10 秒的网关实际没法用。
    """
    u = chat_url(base)
    if not u:
        return {"ok": False, "error": "服务地址为空"}
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(u, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        ms = int((time.time() - t0) * 1000)
        try:
            data = json.loads(raw)
            got = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            used = str(data.get("model") or model)
        except Exception:
            got, used = raw[:80], model
        return {"ok": True, "latency_ms": ms, "model": used, "sample": got[:60], "http": 200}
    except urllib.error.HTTPError as exc:
        ms = int((time.time() - t0) * 1000)
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        hint = ""
        if exc.code == 401:
            hint = "密钥不对或没填（401）"
        elif exc.code == 404:
            hint = "地址不对：多半是少了 /v1，或模型名写错（404）"
        elif exc.code == 429:
            hint = "被限流了，等一分钟再试（429）"
        return {"ok": False, "error": f"{exc.code} {hint} {detail}".strip(), "latency_ms": ms, "http": exc.code}
    except urllib.error.URLError as exc:
        ms = int((time.time() - t0) * 1000)
        why = str(getattr(exc, "reason", exc))
        hint = "连不上：线下模型没启动，或这台机器出不了网"
        return {"ok": False, "error": f"{hint}（{why}）", "latency_ms": ms}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def list_models(base: str, key: str, timeout: float = 12.0) -> dict[str, Any]:
    """拉服务端的模型清单，省得用户去背名字。拉不到不是错误，只是没这个便利。"""
    u = models_url(base)
    if not u:
        return {"ok": False, "models": [], "error": "服务地址为空"}
    req = urllib.request.Request(u, method="GET")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        items = data.get("data") or []
        names = [str(x.get("id") or x.get("model") or "") for x in items if isinstance(x, dict)]
        return {"ok": True, "models": [n for n in names if n][:200]}
    except Exception as exc:
        return {"ok": False, "models": [], "error": str(exc)[:160]}


# ------------------------------------------------------------------ 向量模型
def scan_models(model_dir: Path, extra: list[str] | None = None) -> list[dict[str, Any]]:
    """扫出本机可以用的本地向量模型。

    判定标准写死三条：有 config.json（能读出维度）、有 .onnx（真能推理）、
    有 tokenizer.json（能切词）。缺哪一条都会在加载时报错，所以这里先筛掉，
    免得用户点"换用它"之后服务降级成哈希嵌入（那会悄悄变笨）。
    """
    roots: list[Path] = []
    base = Path(model_dir)
    if base.is_dir():
        roots.append(base)
        try:
            roots += sorted([p for p in base.iterdir() if p.is_dir()])
        except OSError:
            pass
    for s in extra or []:
        p = Path(s)
        if p.is_dir():
            roots.append(p)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in roots:
        rp = str(root.resolve())
        if rp in seen:
            continue
        seen.add(rp)
        cfgp, tokp = root / "config.json", root / "tokenizer.json"
        if not cfgp.exists() or not tokp.exists():
            continue
        onnx = next((p for p in (root / "model_quantized.onnx", root / "model.onnx") if p.exists()), None)
        if onnx is None:
            continue
        cfg: dict[str, Any] = {}
        try:
            cfg = json.loads(cfgp.read_text(encoding="utf-8"))
        except Exception:
            continue
        dim = int(cfg.get("hidden_size") or cfg.get("d_model") or 0)
        if dim <= 0:
            continue
        name = str(cfg.get("_name_or_path") or "").rstrip("/").split("/")[-1] or root.name
        out.append({
            "dir": rp,
            "name": name,
            "dim": dim,
            "size_mb": round(onnx.stat().st_size / 1048576, 1),
            "onnx": onnx.name,
            "is_current": False,
        })
    return out


# ------------------------------------------------------------------ 重建任务
# 一次进程只允许一个重建任务。为什么不做队列：换向量模型是低频、破坏性操作，
# 两个同时跑只会把 vec0 表搞乱，不如直接拒绝第二个。
_JOB: dict[str, Any] = {
    "running": False, "stage": "", "done": 0, "total": 0,
    "started_at": 0.0, "finished_at": 0.0, "error": "", "note": "",
}
_JOB_LOCK = threading.Lock()


def job_state() -> dict[str, Any]:
    d = dict(_JOB)
    if d["running"] and d["started_at"]:
        d["elapsed_s"] = round(time.time() - d["started_at"], 1)
    return d


def _count_stale(store) -> int:
    try:
        rows = store.db.q(
            "SELECT COUNT(*) AS n FROM memory WHERE state!='deleted' AND (embedding IS NULL OR embed_model != ?)",
            (store.embedder.name,),
        )
        return int(rows[0]["n"]) if rows else 0
    except Exception:
        return 0


def _rebuild_worker(store, batch: int = 400) -> None:
    """后台把全库向量重编码，再重建索引。

    为什么要分批：backfill_embeddings 一次性把所有正文塞给 ONNX，14k 条约等于
    一次 14k×512 token 的推理，内存峰值能顶到几百 MB，NAS 上就是 OOM。
    分批 400 条，进度可查，失败只损失这一批。
    """
    try:
        total = _count_stale(store)
        _JOB.update({"stage": "encode", "done": 0, "total": total})
        while True:
            n = store.backfill_embeddings(limit=batch)
            if not n:
                break
            _JOB["done"] = int(_JOB["done"]) + n
            if _JOB["total"] and _JOB["done"] > _JOB["total"]:
                _JOB["total"] = _JOB["done"]
        _JOB["stage"] = "index"
        rows = store.db.vec_rebuild()
        _JOB.update({"stage": "done", "note": f"已重建索引 {rows} 行", "finished_at": time.time()})
    except Exception as exc:
        log.exception("向量重建失败")
        _JOB.update({"stage": "error", "error": f"{type(exc).__name__}: {exc}", "finished_at": time.time()})
    finally:
        _JOB["running"] = False


def switch_embed(data_dir: Path, store, model_dir: str, *, backend: str = "onnx",
                 dim: int | None = None, name: str = "") -> dict[str, Any]:
    """换向量模型：换实例 → （维度变了就）删表重建 → 后台重编码。

    顺序不能反：先换 embedder 再动表。反过来的话，中间任何一个搜索请求都会拿
    旧维度的查询去打新维度的表，sqlite-vec 直接报错。
    """
    from .embed import Embedder  # 局部导入：避免 api 启动时把 onnxruntime 拖进来

    if _JOB["running"]:
        raise RuntimeError("已有重建任务在跑，等它结束再换")
    md = Path(model_dir) if model_dir else None
    if backend == "onnx":
        if md is None or not md.is_dir():
            raise ValueError("模型目录不存在")
        # 维度必须从模型自己的 config.json 读，不能让调用方猜：
        # 传错会让 768 维的输出塞进 512 维的表，sqlite-vec 直接报错，
        # 而且报错发生在后台任务里，用户只会看到"换了但搜不到"。
        cfg_dim = 0
        try:
            cfg_dim = int(json.loads((md / "config.json").read_text(encoding="utf-8")).get("hidden_size") or 0)
        except Exception:
            cfg_dim = 0
        new = Embedder(md, "onnx", cfg_dim or int(dim or 0) or 512)
        if new.degraded:
            raise ValueError("这个目录加载失败（缺 onnx 或 tokenizer.json），没有替换")
        ndim = int(new.dim)
        if cfg_dim and int(new.dim) != cfg_dim:
            raise ValueError(f"模型配置说 {cfg_dim} 维，实际按 {new.dim} 维加载，拒绝替换")
        nm = new.name
    else:
        # 仅用于自检/降级演练：哈希后端也能真的改维度，走的还是同一条删表重建路径
        ndim = int(dim or 512)
        new = Embedder(md or Path(model_dir or "."), backend, ndim)
        nm = name or f"hash-ngram-{ndim}"

    old = {"name": store.embedder.name, "dim": int(store.s.embed_dim), "backend": store.s.embed_backend}
    old_table_dim = int(store.db.embed_dim)
    table_reset = ndim != old_table_dim

    if backend == "onnx":
        _write_json(Path(data_dir) / EMBED_FILE, {"dir": str(md.resolve()), "dim": ndim, "backend": "onnx",
                                                  "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    store.embedder = new
    store.s.embed_dim = ndim
    store.s.embed_backend = backend
    # 切回本地时把线上那三项一并清掉：否则面板会同时显示"本地 onnx + 线上地址"，
    # 谁也说不准现在到底在用什么。
    store.s.embed_http_base = ""
    store.s.embed_http_key = ""
    store.s.embed_http_model = ""
    store._vec_cache = {}
    store._vec_dirty = True
    if ndim != store.db.embed_dim:
        # 维度写在 vec0 表定义里，改不了，只能删了重建；正文里的旧向量同时清空，
        # 让 backfill 认为"这条没编过"，否则会拿 512 个浮点塞进 768 维的表。
        n_clean = store.db.vec_reset(ndim)
        log.warning("向量维度 %d→%d：已删表重建，清空 %d 条旧向量", old_table_dim, ndim, n_clean)

    with _JOB_LOCK:
        if _JOB["running"]:
            raise RuntimeError("已有重建任务在跑")
        _JOB.update({"running": True, "stage": "start", "done": 0, "total": 0,
                     "started_at": time.time(), "finished_at": 0.0, "error": "", "note": ""})
    t = threading.Thread(target=_rebuild_worker, args=(store,), name="mnemo-vec-rebuild", daemon=True)
    t.start()
    log.info("向量模型切换：%s(%d) → %s(%d)，重建已开始", old["name"], old["dim"], nm, ndim)
    return {"old": old, "new": {"name": nm, "dim": ndim, "backend": backend},
            "dim_changed": bool(table_reset), "table_reset": bool(table_reset), "job": job_state()}


def probe_http_embed(base: str, key: str, model: str, timeout: float = 30.0) -> dict[str, Any]:
    """试一条，拿维度和延迟。

    必须先探再开通：vec0 表的维度在库里写死，开通前不知道维度就没法建表；
    让用户手填维度等于让他去猜，猜错的表现是"每次搜索都报维度错"。
    探测用的是一句与记忆无关的固定文本，**不碰库里任何一条真实记忆**。
    """
    from .embed import HttpEmbedder
    t0 = time.time()
    try:
        e = HttpEmbedder(base, key, model, 0, timeout)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    vec = e.encode(["这是一句用于测维度的测试文本，不包含任何个人内容。"])
    ms = int((time.time() - t0) * 1000)
    if e.last_error:
        return {"ok": False, "error": e.last_error, "latency_ms": ms}
    return {"ok": True, "dim": int(vec.shape[1]), "latency_ms": ms, "model": e.model or "（未填模型名）"}


def switch_http_embed(data_dir: Path, store, *, base: str, key: str, model: str,
                      consent: str, est_rows: int = 0) -> dict[str, Any]:
    """开通线上向量模型：先探维度 → 写 embed.json → 换实例 → （必要时）删表重建。

    consent 必须是 "同意外发" 四个字。为什么要一道手输：
    这是全库唯一会把**记忆正文**送出这台机器的开关，点错一次就是整库外传，
    一个复选框挡不住误点。
    """
    from .embed import Embedder

    if (consent or "").strip() != "同意外发":
        raise ValueError('开通线上向量模型需要显式同意：confirm 必须填「同意外发」')
    if _JOB["running"]:
        raise RuntimeError("已有重建任务在跑，等它结束再换")
    probe = probe_http_embed(base, key, model)
    if not probe.get("ok"):
        raise ValueError(f"连不上这个服务：{probe.get('error')}")
    ndim = int(probe["dim"])
    old = {"name": store.embedder.name, "dim": int(store.s.embed_dim), "backend": store.s.embed_backend}
    old_table_dim = int(store.db.embed_dim)
    _write_json(Path(data_dir) / EMBED_FILE, {
        "backend": "http", "base": base.rstrip("/"), "key": key or "", "model": model,
        "dim": ndim, "allow_remote": True,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    new = Embedder(Path(store.s.model_dir), "http", ndim,
                   http={"base": base, "key": key or "", "model": model})
    if new.degraded:
        raise ValueError("线上向量模型初始化失败，没有替换")
    store.embedder = new
    store.s.embed_dim = ndim
    store.s.embed_backend = "http"
    store.s.embed_http_base = base.rstrip("/")
    store.s.embed_http_key = key or ""
    store.s.embed_http_model = model
    store._vec_cache = {}
    store._vec_dirty = True
    if ndim != store.db.embed_dim:
        n_clean = store.db.vec_reset(ndim)
        log.warning("向量维度 %d→%d：已删表重建，清空 %d 条旧向量", old_table_dim, ndim, n_clean)

    with _JOB_LOCK:
        _JOB.update({"running": True, "stage": "start", "done": 0, "total": 0,
                     "started_at": time.time(), "finished_at": 0.0, "error": "", "note": ""})
    threading.Thread(target=_rebuild_worker, args=(store,), name="mnemo-vec-rebuild", daemon=True).start()
    log.warning("线上向量模型已开通：%s / %s（%d 维）。注意：全库 %d 条正文会发给该服务商。",
                base, model, ndim, est_rows or _count_stale(store))
    return {"old": old, "new": {"name": new.name, "dim": ndim, "backend": "http",
                               "model": model, "base": base},
            "table_reset": bool(ndim != old_table_dim), "probe": probe, "job": job_state(),
            "warning": "每一条记忆的正文都会发给这个服务商。随时可以切回本地模型（要重建）。"}


def embed_info(store, settings) -> dict[str, Any]:
    cur_dir = str(getattr(settings, "embed_dir", "") or settings.model_dir)
    info: dict[str, Any] = {
        "name": store.embedder.name,
        "dim": int(settings.embed_dim),
        "backend": settings.embed_backend,
        "quality": store.embedder.quality,
        "degraded": bool(getattr(store.embedder, "degraded", False)),
        "model_dir": cur_dir,
        "db_dim": int(store.db.embed_dim),
        "vec_backend": store.db.vec_backend,
        "vec_ready": bool(store.db.vec_ready),
        "job": job_state(),
        "remote": {
            "on": settings.embed_backend == "http",
            "base": getattr(settings, "embed_http_base", "") or "",
            "model": getattr(settings, "embed_http_model", "") or "",
            "key_set": bool(getattr(settings, "embed_http_key", "")),
        },
        "last_error": store.embedder.last_error,
    }
    try:
        rows = store.db.q("SELECT COUNT(*) AS n FROM memory WHERE state!='deleted' AND embedding IS NOT NULL")
        info["vector_rows"] = int(rows[0]["n"]) if rows else 0
        rows = store.db.q("SELECT COUNT(*) AS n FROM memory WHERE state!='deleted'")
        info["total_rows"] = int(rows[0]["n"]) if rows else 0
    except Exception:
        info["vector_rows"] = info["total_rows"] = 0
    return info
