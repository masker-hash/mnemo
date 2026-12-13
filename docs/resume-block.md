# 状态块与按序取回（resume，0.6.57）

**一句话**：上下文被压掉之后，别指望模型记得；给它一块 **≤2 KB 的状态块**，块里每行只是一个
`#seq` 指针，要原文再按 seq 取，单次也 ≤2 KB。

## 一、抄的是哪两个参数

来源：`mksglu/context-mode`（本地插件，把工具输出挡在上下文窗口外，SQLite FTS5 索引）。
它有两个数值得直接搬：

| 它的参数 | 值 | 干什么 |
| --- | --- | --- |
| `STATE_BUDGET` | 2,048 B | 压缩之后回吐的状态块上限；块里每行长内容只是 `ctx_resume(seq)` 指针 |
| `RESUME_CAP` | 2,048 B | 单次 `ctx_resume` 取回的上限 |

它的 bench 里有一个数：44 万字节的会话被压缩后，把 agent 接回来只用了 **2,019 B**。

**为什么这两个数值得抄**：不是「省 token」这么笼统，而是它把「压缩」和「遗忘」解耦了——
压缩只丢**原件**，不丢**索引**；模型手上永远有一张 2 KB 的目录，需要细节时再取。
我们原来的做法是压缩后靠「开场包 10 条」重建现场，那是个固定清单：不知道停在哪、
不知道还有几件没收、也拿不回被压掉的那条原文。

## 二、我们的等价物在哪

| context-mode 的做法 | mnemo 里的对应 |
| --- | --- |
| 工具输出超阈值不进上下文 | 注入已有 600~900 字预算、条目有分块（`ingest.chunk_*`）、片段有 `inject.snip_lines` —— **这块原本就不缺** |
| 压缩后只回 2 KB 状态块 | **原来没有**，本轮补上：`GET /v1/resume` |
| `ctx_resume(seq)` 按需取回 | `GET /v1/resume/{block_id}/{seq}`、MCP `memory_resume` |
| 单次取回封顶 | `resume.row_cap`（2,048 B），超了给 `next_offset` 续页 |

**没有照抄的部分**：它的沙箱、PreToolUse/PostToolUse 钩子、FTS5 索引、批量执行。
那些是「把命令输出挡在窗口外」的机制，我们这边对应的是 MCP 工具返回，改它要动所有调用方，
不属于这两个参数的范围。

## 三、块里放什么（顺序即优先级）

1. 头：时间 + 版本 + `active` 条数；
2. **定**：`kind in (rule, decision, lesson)` 且 `importance ≥ 0.55`，按重要度降序（最多 12 行）；
3. **新**：近 24 小时写入的结论（补足到 12 行）；
4. **白板**：最后一句主人原话（时间已换北京时间，切 90 字）；
5. 尾：`没收：待审 inbox N · 冲突 N` + 取回方法。

超预算就从最后一行往前砍，砍空了砍白板行；极端小的预算（如 60 B）也守住，只留头。

## 四、用法

```powershell
# 1) 压缩之后先要块（Bearer 主令牌）
curl.exe -H "Authorization: Bearer $tok" "http://192.0.2.10:7788/v1/resume?budget=2048"

# 2) 按块内序号取原文（单次 ≤2048 B，长了看 next_offset 续）
curl.exe -H "Authorization: Bearer $tok" "http://192.0.2.10:7788/v1/resume/blk1a2b3c4d5e/2"
curl.exe -H "Authorization: Bearer $tok" "http://192.0.2.10:7788/v1/resume/blk1a2b3c4d5e/2?offset=2048"
```

MCP 侧同名工具 `memory_resume`：不带参数给块，带 `block_id`+`seq` 给原文。

## 五、已知边界（先写清，免得以后当 bug 修）

- 块是**临时的**：进程内缓存、最多 64 块、活 `resume.ttl_s`（默认 3600 秒），重启即失效。
  seq 只在一块之内有意义，不追求跨天稳定——要长期可用的是记忆 id，不是 seq。
- 块**不含** persona 内容，也不含正文：只放 title（56 B 以内）。这是故意的，
  否则「2 KB 状态块」会被一条长记忆撑破。
- 单条取回是**字节切片**，续页拼回来逐字相同（单测里验过 15 页拼回原文）；不做摘要、不改写。
- 四个键都只在调 `/v1/resume` 时才被读，**不影响注入、检索、写入**——不调就等于没有这个功能。

## 六、复跑

```powershell
pwsh -NoProfile -File repo\scripts\run_tests.ps1 -Filter resume
```
