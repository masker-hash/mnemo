"""mnemo —— 面向 NAS 自托管长期记忆库的配置层。

设计原则：所有可调参数都能用环境变量覆盖，且运行时参数落在数据库 policy 表里，
便于不改容器、不重启发版即可调参（这是"长期运行"系统的基本要求）。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path


def data_root() -> str:
    """数据根目录的**唯一口径**（所有"顺手写死 /data"的模块都该用这个）。

    为什么集中一处：以前各模块各写一句 `os.getenv("MNEMO_DATA_DIR", "/data")`，
    在容器里没问题，但在 Windows 上 `/data` 会被解释成"当前盘符根的 \\data"——
    同一个程序换盘符或换工作目录启动就读不同目录，用户侧观感就是"记忆丢了"。
    2026-12-12（0.6.3 修了主库与可见性清单，0.6.5 把剩下的同类点一起收口）。
    """
    env = os.environ.get("MNEMO_DATA_DIR")
    if env:
        return env
    if os.name == "nt":
        return str(Path.cwd() / "data")
    return "/data"


def _logger():
    return logging.getLogger("mnemo.config")


def _read_json_soft(path: Path) -> dict:
    """读面板写的配置文件；读不出来就当没有。

    为什么不禁声失败：这两个文件是人手也能改的（可能改坏、可能写了一半），
    一个坏 JSON 不该让整个记忆库起不来——退回环境变量/默认值更符合"可用优先"。
    """
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        _logger().warning("%s 读不出来（%s），按没有处理", path, exc)
        return {}


def _env_str(name: str, default: str) -> str:
    v = os.getenv(name)
    return default if v is None or v == "" else v


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env_str(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env_str(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    return _env_str(name, "1" if default else "0").strip().lower() in {"1", "true", "yes", "on"}


def _env_or_data_file(env_name: str, filename: str, default: str, data_dir: Path) -> str:
    """三档取值：环境变量 → data 目录下的小文件 → 默认值。

    为什么加文件这一档：开源后每个人的内网地址、家人号码、告警地址都不一样，
    这些不该写进代码；但写进环境变量又要重建容器。放在 data 目录的文件
    既能"一眼看见、随手改"，也不用重启重建（下次读取生效）。
    """
    v = os.getenv(env_name)
    if v:
        return v
    p = Path(data_dir) / filename
    try:
        if p.exists():
            # 只取第一行非空、非注释内容：这些文件是给人手写改的，允许写注释。
            for line in p.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    return s
    except OSError:
        pass
    return default


@dataclass
class Settings:
    # ---- 存储位置
    data_dir: Path
    db_path: Path
    model_dir: Path
    log_dir: Path

    # ---- 向量
    embed_backend: str          # onnx | hash | off
    embed_model_name: str
    embed_dim: int
    vec_backend: str            # auto | sqlite-vec | numpy

    # ---- 服务
    host: str
    port: int
    token: str
    auth_required: bool

    # ---- 写入/去重
    dedupe_exact: bool
    dedupe_near: float          # 余弦阈值，>= 该值视为同一条记忆
    max_content_chars: int

    # ---- 遗忘（自动遗忘策略参数）
    half_life_days: float
    cold_threshold: float
    archive_threshold: float
    purge_threshold: float
    retention_days: int
    retention_purge: bool       # 超 retention_days 且分极低时是否真删；默认关，只归档
    tombstone_days: int
    max_active: int
    immunity_importance: float
    immunity_access: int

    # ---- 检索融合
    rrf_k: int
    channel_limit: int
    graph_bonus: float

    # ---- 自我升级
    grow_every_writes: int
    grow_cluster_threshold: float
    llm_url: str
    llm_key: str
    llm_model: str

    # ---- 其他
    log_level: str
    # 2026-12-12（S21）：面板换过向量模型后，这个目录指向那一个具体模型目录。
    # 空串表示"用 model_dir"（默认），这样不换模型的人行为和以前完全一样。
    # 单独一个字段而不是覆盖 model_dir：model_dir 还是"模型根目录"，
    # 大模型重排器（bge-large 之类）还按根目录找自己的子目录。
    embed_dir: str = ""
    # 2026-12-12（S22）：线上向量模型（OpenAI 兼容 /embeddings）。三项都在 data/embed.json 里，
    # 只有 embed_backend == "http" 时才有意义。**默认全是空串**——不选就不外发任何正文。
    embed_http_base: str = ""
    embed_http_key: str = ""
    embed_http_model: str = ""
    # 2026-12-12（S22-遗留 4）：自检结果一键上传 GitHub 的目标仓库，形如 "账号/仓库"。
    # 从 data/report_repo.txt 读（一行，可写注释），空着就表示"只存本地"。
    # 为什么放文件而不是写死在前端：开源版不能带着作者的仓库；用户自己填一行就能用。
    report_repo: str = ""
    # 2026-12-11（R3）：/data/llm_off 这把文件的"影子字段"。
    # llm_url 被清空时会同时把这里置 True；只想问"模型是不是被关掉了"就读它，
    # 别再去猜 llm_url 是空串还是真的没配。
    llm_disabled_by_file: bool = False

    # ---- 多端接入（P0）
    client_strict: bool = False      # True 时只接受 client_allowlist 内的客户端身份
    client_allowlist: str = "dsh-pc,dsh-nas,workbuddy,doubao,doubao-daily,import,ops,reflection"
    # 2026-12-03 加：没带 x-mnemo-client 的请求，如果来源地址在这张表里，直接认成已知端，
    # 不再落成 unknown-net-<地址> 这种没信息量的名字。格式 "IP=端名,IP=端名"。
    # 2026-12-11（S16）：默认值改成空——开源版不该带着作者家的内网地址。
    # 自己的地址写进 data/client_ip_map.txt（或环境变量 MNEMO_CLIENT_IP_MAP）。
    client_ip_map: str = ""
    write_rate_per_sec: int = 10     # 单客户端每秒写入上限，0 = 不限速

    # ---- 记忆更新（P1）
    # 灰区**下界**：区间 [merge_zone_min_sim, dedupe_near) 之内的相似度才"看不清"，
    # 交给判官做语义判定（>= dedupe_near 直接判重、< 下界直接当新条）。
    # 环境变量仍叫 MNEMO_MERGE_BAND（改名会让线上 .env 失效，留作别名）。
    # 2026-12-11（R1）：原名 merge_band_low —— "band" 指宽度、"_low" 指低优先，
    # 两个词都指错了方向，实际是"送判定的最小相似度"。
    merge_zone_min_sim: float = 0.62  # 2026-11-23 实测标定：同主题改写约 0.67
    merge_shadow: bool = True        # 影子模式：只记录判定，不真正合并/切分
    merge_cooldown_hours: int = 24   # 同一条记忆的合并冷却
    judge_timeout_ms: int = 2500     # 语义判定超时（实测 agnes-flash 单次约 1.5s；超时即保守不处置）

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(data_root())
        model_dir = Path(_env_str("MNEMO_MODEL_DIR", "/models"))
        log_dir = Path(_env_str("MNEMO_LOG_DIR", "/logs"))
        # 2026-12-12（S21）：面板保存过的模型选择要盖过环境变量，否则"在面板里换完、
        # 一重启又变回去"——对不懂技术的人这等于功能坏了。总闸（llm_off）仍然最高。
        llm_file = _read_json_soft(data_dir / "llm.json")
        emb_file = _read_json_soft(data_dir / "embed.json")
        embed_dir = str(emb_file.get("dir") or "")
        embed_dim = int(emb_file.get("dim") or 0) or _env_int("MNEMO_EMBED_DIM", 512)
        env_backend = _env_str("MNEMO_EMBED", "onnx")
        if embed_dir and not Path(embed_dir).is_dir():
            # 换机器/换盘之后旧绝对路径失效：退回默认目录，别让整个服务起不来。
            _logger().warning("embed.json 指向的目录不存在（%s），已退回 MNEMO_MODEL_DIR", embed_dir)
            embed_dir = ""
        # 2026-12-12（S22）：embed.json 里可能是"线上向量模型"，那就把后端钉成 http。
        # 顺序很重要：先看有没有 http 配置，再决定 onnx 还是 http，否则会出现
        # "文件里写着线上、启动却用本地模型"这种谁都想不通的状态。
        emb_backend_file = str(emb_file.get("backend") or "")
        http_base = str(emb_file.get("base") or "") if emb_backend_file == "http" else ""
        http_key = str(emb_file.get("key") or "") if emb_backend_file == "http" else ""
        http_model = str(emb_file.get("model") or "") if emb_backend_file == "http" else ""
        if http_base:
            embed_backend = "http"
            embed_dir = ""
        elif embed_dir:
            # 换过本地向量模型时后端一定是 onnx（哈希/关闭只是降级演练，不写 embed.json）
            embed_backend = "onnx"
        else:
            embed_backend = env_backend
        # 三档：总闸 > 面板保存的 llm.json > 环境变量
        off = (data_dir / "llm_off").exists()
        file_url = str(llm_file.get("base") or "")
        llm_url = "" if off else (file_url or _env_str("MNEMO_LLM_URL", ""))
        llm_model = "" if off else (str(llm_file.get("model") or "") or _env_str("MNEMO_LLM_MODEL", ""))
        llm_key = "" if off else (str(llm_file.get("key") or "") or _env_str("MNEMO_LLM_KEY", ""))
        return cls(
            data_dir=data_dir,
            db_path=Path(_env_str("MNEMO_DB", str(data_dir / "mnemo.db"))),
            model_dir=model_dir,
            log_dir=log_dir,
            embed_dir=embed_dir,
            embed_http_base=http_base,
            embed_http_key=http_key,
            embed_http_model=http_model,
            embed_backend=embed_backend,
            embed_model_name=_env_str("MNEMO_EMBED_MODEL", "bge-small-zh-v1.5"),
            embed_dim=embed_dim,
            vec_backend=_env_str("MNEMO_VEC", "auto"),
            host=_env_str("MNEMO_HOST", "0.0.0.0"),
            port=_env_int("MNEMO_PORT", 7788),
            token=_env_str("MNEMO_TOKEN", ""),
            auth_required=_env_bool("MNEMO_AUTH", True),
            dedupe_exact=_env_bool("MNEMO_DEDUPE_EXACT", True),
            dedupe_near=_env_float("MNEMO_DEDUPE_NEAR", 0.96),
            max_content_chars=_env_int("MNEMO_MAX_CHARS", 20000),
            half_life_days=_env_float("MNEMO_HALF_LIFE_DAYS", 21.0),
            cold_threshold=_env_float("MNEMO_COLD_THRESHOLD", 0.35),
            archive_threshold=_env_float("MNEMO_ARCHIVE_THRESHOLD", 0.12),
            purge_threshold=_env_float("MNEMO_PURGE_THRESHOLD", 0.02),
            retention_days=_env_int("MNEMO_RETENTION_DAYS", 180),
            # 2026-12-10（题库线体检 21b/21k 结论）：默认不自动真删。
            # 手机号、生日、证件这类低频但关键的事实，最容易在「180 天没碰 + 分数低」这条路上被清掉，
            # 一旦删了就是不可恢复（tombstone 到期后连墓碑都没了）。现在改为：到点只「归档」，
            # 归档不参与默认检索但仍可捞回；要真删得显式把 MNEMO_RETENTION_PURGE=1 打开。
            retention_purge=_env_bool("MNEMO_RETENTION_PURGE", False),
            tombstone_days=_env_int("MNEMO_TOMBSTONE_DAYS", 90),
            max_active=_env_int("MNEMO_MAX_ACTIVE", 20000),
            immunity_importance=_env_float("MNEMO_IMMUNITY_IMPORTANCE", 0.82),
            immunity_access=_env_int("MNEMO_IMMUNITY_ACCESS", 8),
            rrf_k=_env_int("MNEMO_RRF_K", 60),
            channel_limit=_env_int("MNEMO_CHANNEL_LIMIT", 40),
            graph_bonus=_env_float("MNEMO_GRAPH_BONUS", 0.35),
            grow_every_writes=_env_int("MNEMO_GROW_EVERY", 20),
            grow_cluster_threshold=_env_float("MNEMO_GROW_CLUSTER", 0.72),
            # 2026-12-05（W3 / B-213）：一把本地总闸。容器里放一个 /data/llm_off 文件，
            # 四个直调模型的模块（store 分诊 / judge 冲突判 / growth 摘要 / profile 归并）
            # 全部走"没配置模型"的回退分支，零外网请求；删掉文件重启即可恢复。
            # 走文件而不是环境变量的原因：改 env 得重建容器，改文件不用，且一眼可见。
            #
            # 2026-12-11（R3）：**llm_url 同时兼任"总闸开关"**——字符串字段承载布尔含义，
            # 所以另给一个只看总闸的显式字段 llm_disabled_by_file，启动日志会把它打出来。
            # 三个月后改 MNEMO_LLM_URL 不生效，先去 /data 看有没有 llm_off，别怀疑拼写。
            llm_url=llm_url,
            llm_disabled_by_file=off,
            llm_key=llm_key,
            llm_model=llm_model,
            log_level=_env_str("MNEMO_LOG_LEVEL", "INFO"),
            client_strict=_env_bool("MNEMO_CLIENT_STRICT", False),
            client_allowlist=_env_str("MNEMO_CLIENT_ALLOWLIST", "dsh-pc,dsh-nas,workbuddy,doubao,doubao-daily,import,ops,reflection"),
            client_ip_map=_env_or_data_file("MNEMO_CLIENT_IP_MAP", "client_ip_map.txt", "", data_dir),
            write_rate_per_sec=_env_int("MNEMO_WRITE_RPS", 10),
            merge_zone_min_sim=_env_float("MNEMO_MERGE_BAND", 0.62),
            merge_shadow=_env_bool("MNEMO_MERGE_SHADOW", True),
            merge_cooldown_hours=_env_int("MNEMO_MERGE_COOLDOWN_H", 24),
            judge_timeout_ms=_env_int("MNEMO_JUDGE_TIMEOUT_MS", 2500),
            report_repo=_env_or_data_file("MNEMO_REPORT_REPO", "report_repo.txt", "", data_dir),
        )

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.model_dir, self.log_dir):
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
