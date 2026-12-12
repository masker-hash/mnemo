# 开关台账：哪些是真旋钮，哪些是没接线的占位

2026-12-13 逐条核过线上 210 个 policy 键里**值为 0 / false / off / 空**的 17 个。

评估报告里写过一句"至少 5 个死配置、13 个长期关着的开关"，实际核完是分两类的：
**8 个根本没接线**（代码里搜不到读取点），**9 个是活的但有意关着**。
混在一起看，就会以为"关着 13 个功能"，其实有 8 个功能压根不存在。

## 一、没接线的 8 个（写进了默认表，代码里没人读）

| 键 | 现状 | 建议 |
| --- | --- | --- |
| `debug.timing` | 代码 0 处引用 | 删，或改成一个真读取它的实现 |
| `channels.skip` | 代码 0 处引用（通道跳过走的是代码内常量 `_SKIP_CH`） | 删 |
| `like.anchor_weight` | 代码 0 处引用（like 通道权重在 `channel_weights` 里） | 删 |
| `extract.utility_judge` | 代码 0 处引用 | 删；历史上量过"砍掉 5/7 条真决定"，本来就不该开 |
| `extract.window_turns` | 代码 0 处引用（取窗口用的是 `extract.window`） | 删 |
| `extract.semantic_dedupe` | 代码 0 处引用（去重走 `extract.promote_dedupe` 与批次去重） | 删 |
| `inject.owner_boost` | 代码 0 处引用 | 删 |
| `inject.snip_lines` | 代码 0 处引用（注入条数上限是 `inject.max_items`） | 删 |

**为什么先不删**：`PUT /v1/policy/<key>` 对没登记在默认表里的键会报 400（0.6.15 踩过）。
删和加是同一件事的两面，要删就得同时确认没有脚本在写这几个键。这一步等拍板。

## 二、活的但关着的 9 个

| 键 | 线上值 | 读点 | 关着是什么行为 | 该不该开 |
| --- | --- | --- | --- | --- |
| `chunk_recall_weight` | 0 | `search_ops.py` 向量通道 | 不开长文档分片这条通道 | **保持 0**。12-13 直接写夹具库 policy 复核：0 → @1 60/82、0.3 → 60/82，**一样**。0.6.19 当时写的"0.3 掉 3 题"是测量误判，见下面第 4 条 |
| `channel_gate` | off | `search_ops.py` | `recent` / `important` 通道不要求被语义通道命中也能投票 | **保持 off，已量**：夹具库 `channel_weights` 是 `recent=0 / important=0`，这两路本来就不进最终打分，`consensus` 剪的是"本来没有的东西"——82 题实测 `off` 与 `consensus` 都是 @1 60、@3 77、@5 81、假题硬答 14/14，**一模一样**。这个门只在把两路权重抬起来之后才有意义 |
| `title_rare_boost` | 0 | `search_ops.py` | 不开"稀词标题"通道，问具体东西时可能被长规矩条压住 | **保持 0**。0.6.21 先修了"打开就 500"（引用了尚未定义的 `_like_terms`）；修好后直接写夹具库 policy 量：`0 → @1 60/82、@3 77、@5 81`；`1.0 → 57/82、76、80`，**掉 3 题**。修好只是让它"能用"，不是"该开" |
| `owner_in_important` | false | `search_ops.py` | `important` 通道排除 `scope=owner` | 保持 false。当前 `important` 权重为 0，此键**空转**：开/关都不改变结果 |
| `owner_in_recent` | false | `search_ops.py` | `recent` 通道排除 `scope=owner` | 同上，当前**空转** |
| `tune_auto_apply` | false | `growth.py` | 反馈驱动的权重调整只记账、不自动写回 policy | 保持 false：自动改权重等于让噪声自己调参 |
| `grow_auto_consolidate` | false | `growth.py` | 相似条只写成候选组（`grow_preview`），不合并入库 | 保持 false：历史上合并灌进 497 条冗余 insight |
| `retention_purge` | false | `forgetting.py` | 到期只归档，不真删 | 保持 false：真删不可恢复 |
| `source_weight` | 空 | `growth.py` / `search_ops.py` | 不按来源加权；由反馈自调在记账时填写 | 空是正确初值，`tune_auto_apply=false` 时不会被偷偷改写 |

## 三、这轮学到的规矩（下一刀照着做）
1. **补默认表只能照抄线上值，不要"顺手改好"。** 0.6.15 补 63 个键时，`chunk_recall_weight` 被"觉得应该开"改成 0.3，
   `judge.model` 被清空、`channel_gate` 保持 off。其中 `chunk_recall_weight` 这一改让新装库掉 3 题。
   没有量过的"更好"，就是退化的另一个名字。
2. **每个默认关的开关，都要能回答"关着损失什么、开着要付什么"。** 答不上来的，先从默认表里拿掉，别让它装作存在。
3. **量口径要写进注释。** 上面那条 60/82 与 57/82 的比较，夹具指纹 `6d0223bcbb976c93` 必须一起写，
   否则半年后没人知道这两个数是不是同一套题跑出来的。
4. **测量工具本身要先做零假设检验。** 0.6.19 用 `跑题.ps1 -PolicyJson` 量 `chunk_recall_weight`，
   得出"0.3 掉 3 题"并据此改了默认值 —— 后来传一个**无害**参数 `{"channel_limit":100}`，
   分数同样变成 57/82，说明那 3 题跟开关无关。
   查到底了：`-PolicyJson` 不是"改 policy 的某个键"，它**整块替换 `channel_weights`**
   （`跑题.ps1` 里固定调用 `patch_policy.py <db> channel_weights <json>`）。
   传 `{"chunk_recall_weight":0.3}` 等于把通道权重表换成 `{"chunk_recall_weight":0.3}` ——
   `vector / fts / like` 的权重全没了，成绩当然掉。直接写夹具库 policy 再跑，0 与 0.3 都是 60/82。
   **规矩**：任何"改一个参数看看分"的实验，先跑一次无害参数作对照组；对照组也变，这工具就不能用。
   `跑题.ps1` 现在会对非通道名直接报错拒跑，并提示改用 `tools/fix_pol.py`。
5. **先看权重，再看开关。** 一个通道的开关有没有意义，取决于这条通道的权重是不是 0。
   夹具库 `channel_weights = {vector 1.0, fts 0.95, like 0.6, recent 0, important 0}`，
   于是 `channel_gate`、`owner_in_important`、`owner_in_recent` 三个键**全是空转**——
   它们管的是 `recent` / `important` 两路，而这两路权重为 0，剪与不剪都一样。
   顺手量了把两路抬起来：`recent=0.5 / important=0.3` → @1 59、@3 76、@5 81、假题硬答 14/14
   （基线 60 / 77 / 81 / 14），**掉 1 题**，硬答没恶化。所以维持 0 是对的。
   **规矩**：以后说某个检索开关"没用"，先报它的通道权重；说"有用"，先证明权重非 0。
