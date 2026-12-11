# 78 题原始跑分结果（v2.5）

横评页 `别人跑出来多少.html` 里的每个数都从这里的文件来，不是手填的。

| 文件 | 是什么 | 78 题第一名 |
| --- | --- | --- |
| `v25_qwen_78.json` | 标准线 QWEN-RAG（本地 Qwen3-Embedding-0.6B 纯向量，118 条语料） | 50 / 78 = 64.1% |
| `v25_mem0_78.json` | Mem0（mem0ai 2.2.1，infer=False，阈值 0.51） | 48 / 78 = 61.5% |
| `v25_baseline_78.json` | 两个笨办法：只查字（关键词）、乱编号（假向量） | 见文件内 |
| `v25_ours_78.json` | 我们自己的库（压着 2937 条真实记忆跑的那次） | 43 / 78 = 55.1% |

跑分日期 2026-12-11。生成脚本在 `scripts_v25/`：

- `qwen78.py` — 读 `v2/corpus.jsonl` + `v2/questions.jsonl` + `v2/questions_absent.jsonl`，编码后取前五，按 gold 算名次
- `mem078.py` — 同上，走 mem0
- `baselines.py` — 只查字 / 乱编号两条基线
- `build_cross.py` — 把上面四个文件摊成横评页 `DATA.questions` 的逐题名次

判定口径：gold 里任何一条进前五就算名次，进第一条算「第一名命中」；多答案题只要有一条进就算过。假题（N01–N14）不进真题分母。

**重跑方法**：把 `MODEL` / `BENCH` 换成本机路径，用 `F:\AI-WORK\记忆库\.venv-mem0` 那个带 torch 的解释器跑，别的解释器没装 torch。
