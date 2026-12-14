"""版本号的唯一真源。

2026-12-12 定的规则（起因：发布审计发现 `__init__` 写 1.0.0、README 写 0.01、
tag 是 v0.0.1，三处手工同步必然出事）：

- 产品版本只写在这个文件的 `VERSION` 里；
  `mnemo.__version__`、FastAPI 的 `version`、`/health` 的 `version`、
  `pyproject` 的包版本、面板与启动器显示，全部从这里派生。
- git tag 用 `v` + 同一个号（当前 `v0.3.0`）。
- 号的含义：`0.x` 表示接口还可能变；次版本号（0.1 / 0.2 / 0.3）标的是**能力阶段**，
  修订号留给修 bug。不拿内部「第 N 层」当版本号——层是迭代序号，不是发布号。
- 数据库结构版本是另一条线：`db.SCHEMA_VERSION`（当前 21，由 scripts/test_doc_schema_version.py
  核对文档里写的数），它只随迁移涨，不与产品版本绑死；两者都在 `/health` 里给出，
  核对线上跑的是哪一版时一起看。
"""
from __future__ import annotations

VERSION = "0.6.86"

# 短号：给空间紧张的地方用（面板角标、日志前缀、启动器标题）
SHORT = "0.6"

# 这一版的能力阶段一句话（面板「关于」和 /health 都能用上，避免翻 CHANGELOG）
STAGE = "问句原话整串在标题里就抬一档：短精确事实条不再输给长运维条"

















