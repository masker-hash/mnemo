# mnemo 容器镜像
#
# 设计取向：镜像里只放代码和依赖，**不放数据、不放模型**。
# 数据库和向量模型都从外面挂进来（见 docker-compose.yml），这样：
#   1. 容器可以随便删了重建，记忆不会跟着一起没；
#   2. 换模型、改配置不用重新构建镜像；
#   3. 镜像体积小（约 400MB），在 2 核 1GiB 的 NAS 上跑得动。

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    MNEMO_DATA_DIR=/data \
    MNEMO_MODEL_DIR=/models \
    MNEMO_LOG_DIR=/logs

WORKDIR /app

# onnxruntime 的 CPU 后端依赖 libgomp（GNU OpenMP）。python:3.x-slim 里没有，
# 缺了不会报错，只会**静默退到 hash 兜底**——最难发现的那种坏，所以显式装上。
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY mnemo/ /app/mnemo/
# 2026-12-12（发布审计）：脚本也带进镜像。NAS 上往往没有 Python，
# 不装这些就没法下载模型/生成令牌，README 却让人在宿主机跑 python。
COPY scripts/ /app/scripts/

# 以非 root 跑。数据目录用绑定挂载（bind mount）时如果宿主机权限不对，
# 见 README「权限」一节（可以临时加 user: root）。
RUN useradd --create-home --uid 1000 mnemo \
    && mkdir -p /data /models /logs \
    && chown -R mnemo:mnemo /data /models /logs /app
USER mnemo

EXPOSE 7788

# 健康检查：/health 不校验令牌，所以容器内直接打本机回环即可。
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7788/health',timeout=3).status==200 else 1)"

CMD ["python", "-m", "mnemo.cli", "serve", "--host", "0.0.0.0", "--port", "7788"]
