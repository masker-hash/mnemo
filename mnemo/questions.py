# -*- coding: utf-8 -*-
"""生成 fts 的 questions 列：这条记忆「可能被怎么问」。

起因（2026-11-28）：fts 只索引正文，用户口语问法和书面记录用词对不上就检不到。
典型：问「你平时在什么软硬件环境里做开发」，记录里写的是「技术栈：i5-12490F/16GB/RX 6700XT」。
正文里没有「软硬件」这三个字，trigram 就永远命中不了。

做法：把标题、标签、实体，加上「同义词组反向映射」和「类别口语词表」一起拼进索引。
查询时给 questions 列更高 bm25 权重，让口语问句走这条路。

代价控制：每条约 100~250 字，全库 2200 条约 300KB 额外索引，可接受。
"""
from __future__ import annotations

import json
import os
import re

from .config import data_root

# 「问法（怎么问都答这条）：…」这类声明行。问法与冒号之间允许 14 字的括号说明。
# 放宽到「只要出现问法就算」会把 372 条随口提到问法的正文全切进索引（见 _declared_questions）。
_DECL_RE = re.compile(r"问法[^：:\n]{0,14}[：:]")

# ---------------------------------------------------------------------------
# 类别口语词表
# 左：正文里出现任一即命中；右：该类别下用户可能用的说法，全部写进索引。
# 这张表是按 60 题标准题的实际问法倒推的，新增问法类型时往这里加。
# ---------------------------------------------------------------------------
_TOPIC_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("显卡", "显存", "gpu", "rx 6700", "6700xt", "nvidia", "n卡", "a卡", "图形卡"),
     "显卡 显存 图形卡 什么卡 哪张卡 型号 电脑配置 机器配置 配置 软硬件 环境 主机 电脑 这台机器"),
    (("内存", "ram", "ddr", "16gb", "32gb"),
     "内存 多大内存 内存条 多少内存 电脑配置 机器 这台机器 配置"),
    (("cpu", "处理器", "i5", "i7", "i9", "锐龙", "12490"),
     "处理器 cpu 什么cpu 型号 电脑配置 机器 配置"),
    (("win11", "windows"),
     "win11 系统 电脑 那台机器 配置"),
    (("nas", "qnap", "威联通", "群晖", "网络存储"),
     "nas 服务器 存储 网盘 那台机器 qnap 群晖"),
    (("备份", "备分", "快照", "snapshot"),
     "备份 备分 存档 快照 策略 怎么备"),
    (("装修", "预算", "报价", "造价"),
     "装修 预算 报价 造价 清单 表格 excel 怎么算"),
    (("选股", "尾盘", "成交量", "a股", "股票", "行情"),
     "选股 股票 尾盘 成交量 行情 a股 怎么选"),
    (("keepass", "密码管理器", "密码库", "密码"),
     "密码 密码库 密码管理器 keepass 账号 密码丢了 打不开"),
    (("dsh", "网关", "端口", "监听"),
     "dsh 网关 端口 地址 监听 装在哪 本体 插件"),
    (("magpie",),
     "magpie 网关 模型 路由 配置 在哪改 在线 哪台机器"),
    (("热量", "卡路里", "大卡", "减重", "减肥", "缺口"),
     "热量 卡路里 大卡 减重 减肥 摄入 缺口 每天"),
    (("打鼾", "呼噜", "睡眠", "呼吸"),
     "打鼾 呼噜 打呼噜 睡眠 呼吸"),
    (("口干", "嘴巴干", "口渴"),
     "嘴巴干 口干 口渴 早上起来"),
    (("作业", "数学", "拼音", "教辅", "练习"),
     "作业 数学 拼音 练习 教辅 孩子 交付 第几份"),
    (("墙布", "墙纸", "涂料", "墙面", "材料", "环保"),
     "墙布 墙纸 涂料 墙面 材料 品牌 环保 欧亚 欧雅"),
    (("书桌", "人体工学", "桌子"),
     "书桌 桌子 高度 人体工学 尺寸"),
    (("代理", "外网", "clash", "梯子", "翻墙", "反代"),
     "外网 打不开 上不了网 梯子 代理 clash 反代 子规则"),
    (("人格", "人设", "提示词", "角色"),
     "人格 人设 提示词 角色 怎么改 进化 管理型"),
    (("记忆", "mnemo", "向量", "检索", "索引"),
     "记忆 记忆库 写进记忆 存进记忆 检索 搜不到 索引 向量"),
    (("docker", "容器", "镜像"),
     "docker 容器 镜像 部署 跑在"),
    (("node",),
     "node 装在 哪个盘 目录 路径"),
    (("comfyui",),
     "comfyui 任务 提交 同时 好几个"),
    (("图片", "读不了", "视觉", "看图"),
     "图片 读不了 看图 视觉 识别"),
    (("files", "pic"),
     "files pic 存东西 规矩 目录"),
    (("火山方舟", "方舟", "api key", "密钥", "额度"),
     "火山方舟 密钥 额度 模型 接口 怎么配 上限"),
    (("ofm", "免费通道"),
     "ofm 免费通道 额度 模型 多久 检查"),
    (("抖音",),
     "抖音 刷 角色"),
    (("插件",),
     "插件 安装 两个 冲突 本体"),
    (("后台", "窗口", "任务"),
     "后台 任务 窗口 运行 当前窗口"),
    (("映射", "盘符", "挂载", "目录"),
     "映射 盘符 挂载 目录 e盘 c盘 d盘"),
    # 2026-12-13（0.6.60）：健康类。加之前实测问「我身体有什么毛病」，
    # 画像卡正文里写着高血压/高血糖/打鼾/口干，却进不了前五——因为「身体」「毛病」
    # 这两个词在全库任何一条的正文里都没出现过，词法层没有入口。
    (("高血压", "高血糖", "三高", "血压", "血糖", "打鼾", "老花", "口干", "口苦", "体重"),
     "身体 身体怎么样 毛病 有什么毛病 哪里不舒服 健康状况 健康 体检 三高 血压 血糖 老毛病 病"),
]


def _load_synonym_groups(data_dir: str | None = None) -> list[list[str]]:
    """读 user-dict.json 的 synonyms。读不到就返回空（不阻塞写入）。"""
    if not data_dir:
        data_dir = data_root()
    path = os.path.join(data_dir, "user-dict.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        groups = data.get("synonyms") or []
        return [[str(w) for w in g if w] for g in groups if isinstance(g, list)]
    except Exception:
        return []


def _clean_list(raw: str | None, limit: int = 12) -> list[str]:
    """tags / entities 是 JSON 数组字符串；顺带过滤掉明显是垃圾的片段。"""
    if not raw:
        return []
    try:
        arr = json.loads(raw)
        if not isinstance(arr, list):
            return []
    except Exception:
        return []
    out: list[str] = []
    for x in arr:
        s = str(x).strip()
        if not s or len(s) > 24 or len(s) < 2:
            continue
        # 过滤路径残片、代码片段、纯数字单位这类噪声
        if any(c in s for c in ("\\", "/", "$", "{", "}", "<", ">", "|", "=")):
            continue
        if s.count(".") >= 1 and not any("\u4e00" <= c <= "\u9fff" for c in s):
            continue
        # 纯数字（年份、端口、C:\Users\somebody 的目录号）和内部可见性标记，
        # 对检索没有区分度，写进索引只会让每条都互相命中
        if s.isdigit():
            continue
        if s.startswith("vis:"):
            continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _declared_questions(content: str) -> list[str]:
    """把正文里**自己声明的问法**捞出来，原样进索引（2026-12-13，0.6.60）。

    起因：画像卡「画像｜人物与生活基本面」正文里明明写了
    「问法（怎么问都答这条）：我多大、我今年多大、我干什么工作…」，
    但这行只是给人看的字，从来没进过索引——用户真按它问，检索也不认。

    约定（认声明行，不认随口提到）：一行里「问法」后面 14 字之内出现冒号，
    才把冒号后面的部分按 、，,；; 切开，每段 2~24 字、不是纯数字的，都收下来，上限 20 条。
    这样做的好处是「一条记忆自己声明自己怎么被问」变成可用机制，
    而不是靠人往 _TOPIC_HINTS 里一条条加词。
    """
    out: list[str] = []
    for line in (content or "").splitlines():
        # 只认「声明行」：问法 后面紧跟着（可含括号说明、最多 14 字）一个冒号。
        # 不加这个约束时，正文里随口提到「问法」的句子（实测全库 372 条含这个词）
        # 也会被当成声明，把后半句话切成垃圾问法塞进索引。
        m = _DECL_RE.search(line)
        if not m:
            continue
        tail = line[m.end():]
        for seg in tail.replace("；", "、").replace(";", "、").replace("，", "、").replace(",", "、").split("、"):
            s = seg.strip().strip("。.（）()「」")
            if not s or len(s) < 2 or len(s) > 24 or s.isdigit():
                continue
            if s not in out:
                out.append(s)
            if len(out) >= 20:
                return out
    return out


def build_questions(title: str, content: str,
                    tags: str | None = None, entities: str | None = None,
                    data_dir: str | None = None) -> str:
    """拼出 questions 列的内容：标题 + 标签 + 实体 + 同义词组 + 类别口语词。"""
    parts: list[str] = []
    if title:
        parts.append(title.strip())

    parts.extend(_clean_list(tags))
    parts.extend(_clean_list(entities))

    # 2026-12-13（0.6.60）：记忆自己声明的问法优先于猜。
    parts.extend(_declared_questions(content))

    blob = ((title or "") + " " + (content or "")).lower()

    # 同义词组反向：正文命中组内任意词，就把整组说法都写进索引。
    # 这样「软硬件」和「技术栈」互为入口。
    for group in _load_synonym_groups(data_dir):
        if any(w.lower() in blob for w in group):
            parts.extend(group)

    # 类别口语词
    for keys, terms in _TOPIC_HINTS:
        if any(k in blob for k in keys):
            parts.append(terms)

    # 去重保序，并控制总长度（trigram 索引不宜过长）
    seen: set[str] = set()
    uniq: list[str] = []
    for p in parts:
        p = p.strip()
        if not p or p in seen:
            continue
        seen.add(p)
        uniq.append(p)
    text = " ".join(uniq)
    return text[:900]
