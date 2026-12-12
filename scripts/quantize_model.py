#!/usr/bin/env python3
"""把 fp32 的 model.onnx 动态量化成 int8（model_quantized.onnx，约 24MB）。

为什么单独一个脚本：onnxruntime 的量化只需要 CPU 跑几十秒，没必要在镜像里塞
额外的工具链；而且量化是一次性的事，结果放宿主机 models 目录，重建容器也不丢。

用法：
    python scripts/quantize_model.py --model-dir models
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", default="models")
    a = ap.parse_args()
    d = Path(a.model_dir)
    src = d / "model.onnx"
    dst = d / "model_quantized.onnx"
    if not src.exists():
        print(f"没有 {src}，先跑 scripts/fetch_model.py --quantized no", file=sys.stderr)
        return 2
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        print(f"{dst} 已存在且比源文件新，跳过")
        return 0
    from onnxruntime.quantization import QuantType, quantize_dynamic
    quantize_dynamic(model_input=str(src), model_output=str(dst), weight_type=QuantType.QInt8)
    print(f"OK {src.name} -> {dst.name}（{dst.stat().st_size // 1024} KB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
