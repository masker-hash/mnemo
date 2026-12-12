#!/usr/bin/env python3
"""下载中文向量模型（bge-small-zh-v1.5）到本地 models 目录。

默认下 int8 量化版（约 24MB）：1GiB 内存的机器推荐这一档。
想要最准的 fp32 版：--quantized no，然后再跑 scripts/quantize_model.py。

用法：
    python scripts/fetch_model.py --dest models
    HF_ENDPOINT=https://hf-mirror.com python scripts/fetch_model.py --dest models   # 国内镜像
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

# 这两个 HF 仓库都把 ONNX 权重放在 onnx/ 子目录，且带 int8 量化版。
CANDIDATE_REPOS = ("Xenova/bge-small-zh-v1.5", "onnx-community/bge-small-zh-v1.5-ONNX")
SIMPLE_FILES = ("config.json", "tokenizer.json")


def download(dest: Path, quantized: bool, repo: str | None) -> int:
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        print("缺少依赖：pip install huggingface_hub", file=sys.stderr)
        return 2

    repos = [repo] if repo else list(CANDIDATE_REPOS)
    wanted = ["onnx/model_quantized.onnx", "onnx/model.onnx"] if quantized else ["onnx/model.onnx"]
    last_err = None
    for r in repos:
        try:
            for name in SIMPLE_FILES:
                src = hf_hub_download(repo_id=r, filename=name)
                shutil.copyfile(src, dest / name)
            got = None
            for name in wanted:
                try:
                    src = hf_hub_download(repo_id=r, filename=name)
                    got = name
                    break
                except Exception as exc:        # 这个仓库没有这一档
                    last_err = exc
            if not got:
                raise RuntimeError(f"{r} 里没有 onnx 权重")
            target = dest / Path(got).name
            shutil.copyfile(src, target)
            print(f"OK  repo={r}  权重={got} -> {target}  ({target.stat().st_size // 1024} KB)")
            print("提示：权重文件名以 model_quantized.onnx 或 model.onnx 结尾即可，程序两个都认。")
            return 0
        except Exception as exc:                # noqa: BLE001
            last_err = exc
            print(f"跳过 {r}: {type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"下载失败：{last_err}\n可以手动从 HuggingFace 下载 onnx 目录下的权重，放到 {dest}/", file=sys.stderr)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="下载 bge-small-zh-v1.5 的 ONNX 权重")
    ap.add_argument("--dest", default="models", help="模型目录（默认 models）")
    ap.add_argument("--quantized", default="yes", choices=["yes", "no"], help="要不要 int8 量化版")
    ap.add_argument("--repo", default=None, help="指定 HF 仓库（默认自动试两个）")
    a = ap.parse_args()
    dest = Path(a.dest)
    dest.mkdir(parents=True, exist_ok=True)
    return download(dest, a.quantized == "yes", a.repo)


if __name__ == "__main__":
    raise SystemExit(main())
