"""向量化层：本地 ONNX（bge-small-zh-v1.5，int8 量化）为主，纯 Python 哈希嵌入兜底。

为什么不用 Ollama / 在线 embedding：
- 约束要求"完全本地、无外部托管"，Ollama 在 NAS 上会额外常驻 1GB+ 内存；
- bge-small-zh-v1.5 int8 只有 24MB，512 维，中文短文本检索质量远高于
  MiniLM 之类英文模型，CPU 单条 ~8ms（4 核 Celeron 实测），完全够个人记忆库用；
- 哈希兜底保证"模型没下好 / 加载失败"时服务仍能启动，向量通道降级为字符级语义，
  不会让整个记忆库不可用（可用性优先于召回质量）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import struct
import threading
from pathlib import Path
from typing import Sequence

import numpy as np

log = logging.getLogger("mnemo.embed")

# bge 中文检索的官方推荐查询前缀（非对称检索，仅用于 query 侧）
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


def pack(vec: np.ndarray) -> bytes:
    return struct.pack("<%df" % len(vec), *[float(x) for x in vec])


def unpack(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype="<f4")


def l2norm(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


class HashEmbedder:
    """无依赖兜底：字符 n-gram 带符号哈希 + 词频权重，语义能力弱但稳定、可复现。"""

    name = "hash-ngram-512"

    def __init__(self, dim: int = 512):
        self.dim = dim

    def encode(self, texts: Sequence[str], is_query: bool = False) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            t = " ".join((text or "").lower().split())
            grams: list[str] = []
            for n in (2, 3):
                grams += [t[j : j + n] for j in range(max(0, len(t) - n + 1))]
            grams += t.split()
            vec = out[i]
            for g in grams:
                h = hashlib.blake2b(g.encode("utf-8"), digest_size=8).digest()
                idx = int.from_bytes(h[:4], "little") % self.dim
                sign = 1.0 if h[4] & 1 else -1.0
                vec[idx] += sign * (1.0 / math.sqrt(len(g)))
            n = float(np.linalg.norm(vec))
            if n > 0:
                out[i] = vec / n
        return out


class OnnxEmbedder:
    # 2026-11-24：名字原来是写死的类属性，换模型（如 bge-base 768 维）后
    # embed_model 字段仍记旧名，backfill_embeddings 的 "embed_model != ?" 判断
    # 就永远认为向量是新的，无法区分哪些条是哪个模型编的。改为从 config.json
    # 的 _name_or_path 派生，拿不到再退到目录名。
    name = "bge-small-zh-v1.5-int8"

    @staticmethod
    def _derive_name(model_dir: Path) -> str:
        try:
            cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
            base = str(cfg.get("_name_or_path") or "").rstrip("/").split("/")[-1]
            if base and base != "models":
                return f"{base}-int8"
        except Exception:
            pass
        d = Path(model_dir).name
        return f"{d}-int8" if d and d != "models" else "bge-small-zh-v1.5-int8"

    def __init__(self, model_dir: Path, dim: int = 512):
        self.dim = dim
        self.name = self._derive_name(Path(model_dir))
        self._lock = threading.Lock()
        # 2026-12-11（S16）：两个文件名都认。官方导出的是 model.onnx（fp32，约 95MB），
        # 量化后是 model_quantized.onnx（约 24MB）。优先用量化版，省内存。
        for cand in ("model_quantized.onnx", "model.onnx"):
            if (Path(model_dir) / cand).exists():
                self.model_path = Path(model_dir) / cand
                break
        else:
            raise FileNotFoundError(f"model files missing under {model_dir}")
        self.tokenizer_path = Path(model_dir) / "tokenizer.json"
        if not self.tokenizer_path.exists():
            raise FileNotFoundError(f"model files missing under {model_dir}")
        import onnxruntime as ort
        from tokenizers import Tokenizer

        so = ort.SessionOptions()
        so.intra_op_num_threads = 2   # NAS 只有 4 核，留 2 核给其他服务
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(str(self.model_path), so, providers=["CPUExecutionProvider"])
        self.input_names = {i.name for i in self.sess.get_inputs()}
        self.tok = Tokenizer.from_file(str(self.tokenizer_path))
        self.tok.enable_truncation(max_length=512)
        self.tok.enable_padding()
        log.info("onnx embedder ready, inputs=%s", sorted(self.input_names))

    def encode(self, texts: Sequence[str], is_query: bool = False) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        payload = [QUERY_PREFIX + t if is_query else t for t in texts]
        with self._lock:
            encs = self.tok.encode_batch(list(payload))
            ids = np.array([e.ids for e in encs], dtype=np.int64)
            mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros_like(ids)
        outs = self.sess.run(None, {k: v for k, v in feed.items() if k in self.input_names})
        hidden = outs[0]  # [B, T, D]
        cls = hidden[:, 0, :].astype(np.float32)  # bge 系列用 CLS pooling
        norms = np.linalg.norm(cls, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return cls / norms


class HttpEmbedder:
    """线上向量模型（OpenAI 兼容的 /embeddings 接口）。2026-12-12（S22）。

    为什么单独一个类：本地 ONNX 是"进程里跑推理"，线上是"把正文发出去换一串数字"。
    后者在隐私上是另一件事——**每一条记忆正文都会离开这台机器**，所以开关、
    警示、同意都由面板显式处理（见 modelops / panel 的模型页签），这里只负责调用。

    失败策略：返回全零向量并在 last_error 里留原因。为什么不是抛异常——
    抛异常会让整条检索/写入链路 500；零向量在余弦里等于"这条没向量"，
    检索退化成字面通道，写入照常成功。代价是被写坏的那几条要重新 backfill
    （backfill 会看 last_error，失败时不落库，所以只有个别并发写入会受影响）。
    """

    def __init__(self, base: str, key: str = "", model: str = "", dim: int = 0,
                 timeout: float = 30.0, batch: int = 64):
        self.base = (base or "").rstrip("/")
        if not self.base:
            raise ValueError("线上向量模型的地址为空")
        self.key = key or ""
        self.model = model or ""
        self.dim = int(dim or 0)
        self.timeout = float(timeout or 30)
        self.batch = max(1, min(96, int(batch or 64)))
        self.name = f"http-{self.model}" if self.model else "http-embed"
        self.last_error = ""
        self.calls = 0
        self._lock = threading.Lock()

    def _post(self, texts: list[str]) -> list[list[float]]:
        import urllib.error
        import urllib.request

        url = self.base + ("/embeddings" if not self.base.endswith("/embeddings") else "")
        body = json.dumps({"model": self.model, "input": texts}).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.key:
            req.add_header("Authorization", "Bearer " + self.key)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:120]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {exc.code}（{detail}）")
        items = data.get("data") or []
        if len(items) != len(texts):
            raise RuntimeError(f"返回条数不符：发了 {len(texts)} 条，回了 {len(items)} 条")
        out: list[list[float]] = []
        for it in items:
            v = it.get("embedding") if isinstance(it, dict) else it
            out.append([float(x) for x in v])
        return out

    def encode(self, texts: Sequence[str], is_query: bool = False) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim or 1), dtype=np.float32)
        try:
            with self._lock:
                vecs: list[list[float]] = []
                for i in range(0, len(texts), self.batch):
                    vecs += self._post([t or "" for t in texts[i:i + self.batch]])
                self.calls += 1
            arr = np.asarray(vecs, dtype=np.float32)
            if not self.dim:
                self.dim = int(arr.shape[1])
            self.last_error = ""
            return l2norm(arr)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("线上向量模型调用失败（%s）；本次返回零向量，检索退化", self.last_error)
            return np.zeros((len(texts), self.dim or 1), dtype=np.float32)


class Embedder:
    """对外统一入口，带查询缓存与自动降级。"""

    def __init__(self, model_dir: Path, backend: str = "onnx", dim: int = 512,
                 http: dict | None = None):
        self.dim = dim
        self.backend = backend
        self.impl: OnnxEmbedder | HashEmbedder | HttpEmbedder
        self.degraded = False
        if backend == "hash":
            self.impl = HashEmbedder(dim)
        elif backend == "off":
            self.impl = HashEmbedder(dim)
            self.degraded = True
        elif backend == "http":
            cfg = http or {}
            try:
                self.impl = HttpEmbedder(cfg.get("base", ""), cfg.get("key", ""),
                                         cfg.get("model", ""), dim)
            except Exception as exc:
                log.error("http embedder init failed (%s); degrade to hash", exc)
                self.impl = HashEmbedder(dim)
                self.degraded = True
        else:
            try:
                self.impl = OnnxEmbedder(model_dir, dim)
            except Exception as exc:
                log.error("onnx embedder init failed (%s); degrade to hash embedder", exc)
                self.impl = HashEmbedder(dim)
                self.degraded = True
        self.name = getattr(self.impl, "name", "hash-ngram-512")
        self._cache: dict[str, np.ndarray] = {}
        self._max_cache = 512

    @property
    def quality(self) -> str:
        # 2026-11-24：原来写死 "onnx-bge-small-zh"，换模型后海health 里仍显示
        # bge-small，容易误判。改为跟随实际模型名。
        if self.degraded:
            return "degraded-hash"
        if self.backend == "http":
            return f"http-{getattr(self.impl, 'model', '') or 'embed'}（正文会外发）"
        return f"onnx-{getattr(self.impl, 'name', 'hash')}"

    @property
    def last_error(self) -> str:
        return str(getattr(self.impl, "last_error", "") or "")

    def encode(self, texts: Sequence[str], is_query: bool = False) -> np.ndarray:
        return self.impl.encode(texts, is_query=is_query)

    def encode_one(self, text: str, is_query: bool = False) -> np.ndarray:
        key = ("q:" if is_query else "d:") + text
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        vec = self.impl.encode([text], is_query=is_query)[0]
        if len(self._cache) >= self._max_cache:
            self._cache.clear()
        self._cache[key] = vec
        return vec


class LargeReranker:
    """大模型第二路，只干重排这一件事（2026-11-27）。

    为什么另起一个类而不是改 Embedder：Embedder 决定"能不能被召回"，换掉它等于
    把召回宽度、维度、索引全掀了（vec0 表是 float[512] 定死的），风险太大。
    这里只对一个已经召回好的候选集重新打分，模型加载失败就 ready=False、
    整个重排环节自动跳过，检索行为与改造前完全一致。
    """

    def __init__(self, model_dir, dim: int = 1024):
        self.impl = None
        self.name = ""
        self.dim = dim
        try:
            self.impl = OnnxEmbedder(Path(model_dir), dim)
            self.name = self.impl.name
            log.info("large reranker ready: %s dim=%d", self.name, dim)
        except Exception as exc:
            log.warning("large reranker unavailable (%s); rerank disabled", exc)

    @property
    def ready(self) -> bool:
        return self.impl is not None

    def encode_one(self, text: str, is_query: bool = False):
        if self.impl is None:
            return None
        return self.impl.encode([text], is_query=is_query)[0]
