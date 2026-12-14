"""默认策略表（2026-12-13 从 `store._init_policy` 整块搬出）。

**为什么单独一个文件**：这张表 200 多个键、近 500 行，占了 `store.py` 四成篇幅，压在
`_init_policy` 里面——"store.py 是巨石"这件事，有一半体积是这张静态表贡献的。搬出来之后：
- 想查"有哪些键、默认多少、为什么是这个值"——只看这一个文件；
- `store.py` 只剩行为（写入/读取/遗忘/向量），不再夹着几百行常量；
- 以后在文件内按域整理（检索/注入/抽取/保留），也不动 `store.py`。

**它不是配置的唯一真源**：运行中的值在库的 `policy` 表（`GET /v1/policy`）。这里只是
"新库初始化时写进去的初值"，调用方只在键不存在时才写，老库已有值不会被覆盖。

**11 个部署参数不在这里**：`half_life_days` / `cold_threshold` / `archive_threshold` /
`purge_threshold` / `retention_days` / `retention_purge` / `tombstone_days` / `max_active` /
`immunity_importance` / `immunity_access` / `grow_cluster_threshold` 的值来自 Settings
（环境变量/配置文件），由 `_init_policy` 以 overlay 形式补上——它们随部署变，不是代码常量。
"""
from .storekit import KIND_HALF_LIFE, KIND_LIST  # kind_weight / half_life_by_kind 的初值

# ---- 域索引（自动生成，勿手改；改表后重跑 _pclab/tools/policy_index.py） ----
# 共 234 键、147 个前缀。表内顺序按历史批次，不是按域；找键请用前缀搜索。
#   extract                 28 键   extract.utility_judge … extract.promote_kinds
#   profile                 13 键   profile.mode … profile.extract_min_chars
#   like                     8 键   like.title_weight … like.anchor_weight
#   absent                   6 键   absent.hard_sim … absent.cache_ttl
#   distill                  5 键   distill.enabled … distill.lookback_days
#   expand                   5 键   expand.enabled … expand.max_rows
#   sim                      5 键   sim.rule_complement … sim.triage_dup
#   term                     5 键   term.enabled … term.weight
#   alias                    4 键   alias.on … alias.floor
#   inject                   4 键   inject.alias_aug … inject.table_cap
#   resume                   4 键   resume.budget … resume.ttl_s
#   ctx                      3 键   ctx.on … ctx.head_bytes
#   gate                     3 键   gate.mode … gate.min_chars
#   ingest                   3 键   ingest.enabled … ingest.chunk_max
#   short                    3 键   short.archive_days … short.capacity
#   dedupe                   2 键   dedupe.exact_always … dedupe.num_guard
#   judge                    2 键   judge.model … judge.timeout_ms
#   trace                    2 键   trace.keep_days … trace.keep_rows
#   ---- 只有一个键的前缀（129 个）----
#   absent_mode, alias_boost, autocap_weight, ban_q_title_boost, channel_gate, channel_limit
#   channel_weights, channels, chunk_parent_cap, chunk_recall_top, chunk_recall_weight, chunk_weight
#   clue_title_boost, core_risk_alert_n, core_risk_days, coverage_boost, date_title_boost, debug
#   diary_cap, diary_date_scope, diary_intent_boost, diary_offtopic_penalty, echo_dedupe_cov, echo_dedupe_w
#   eval_meta_penalty, event_short_penalty, evict_batch, explog_weight, ext_auto_gate, ext_titleless_penalty
#   ext_want_terms, fixhow_q_title_boost, forget, fragment_penalty, fts_only_long_penalty, fts_only_long_title_cov
#   fts_only_short_len, fts_only_short_penalty, fts_questions_weight, graph_bonus, graph_cap_ratio, graph_min_weight
#   graph_seeds, grow_auto_consolidate, grow_cluster_max, grow_exclude_kinds, grow_min_chars, half_life_by_kind
#   hit_bump_scale, identity_head_boost, identity_rule_penalty, idle_full_days, idle_immune_imp, idle_penalty
#   immunity_access_min_imp, important_casual_weight, inbox_ttl_days, incident_title_penalty, inject_body_ratio, inject_fallback_cap
#   inject_port_aug, inject_rel_floor, inject_rule_ask_wide, inject_rule_rescue, inject_typo_aug, kind_weight
#   length_penalty, lowinfo_cont_w, lowinfo_fts_w, lowinfo_like_w, lowinfo_vector_w, meta_note_value_penalty
#   now_q_old_title_penalty, old_gen_w, oplog, ops_gate_plain, ops_gate_terms, opsd_rows
#   opsd_weight, owner_demote_w, owner_in_important, owner_in_recent, path_q_title_boost, prewarm
#   proper_noun_boost, query, raw_echo, raw_echo_n, raw_event_penalty, recency_discount
#   recency_enabled, recency_no_decay_kinds, recency_raw_floor, recency_unseen_factor, recover_intent_penalty, redact
#   rrf_k, rrf_score_weight, rule_core_weight, rule_value_q_penalty, scene_open_w, scope_weight
#   short_vague_cov, short_vague_len, short_vague_penalty, source_weight, stale_weight, state_audit
#   subject_head_boost, title_boost, title_contain_boost, title_cover_boost, title_exact_boost, title_exact_channel
#   title_rare_boost, title_rare_df_max, touch_on_inject, touch_skip_clients, tune_auto_apply, uncertain_mean_sim
#   uncertain_sim, value_q_meta_penalty, vec, verbatim_meta_penalty, verbatim_query_penalty, weak_match_mean_sim
#   weak_match_sim, weak_match_sim_cap, when_q_title_boost
# ---- 域索引结束 ----

DEFAULT_POLICY: dict[str, object] = {
    # 2026-12-10（题库线体检 21s）：recent / important 两路默认归零。
    # 证据（118 条池、62 道真题、同一套模型）：开箱默认 0.3/0.4 时，换三个
    # 全新数据目录是 @1 48.4 / 35.5 / 35.5（极差 12.9 点）；把这两路置 0
    # 后三个新库全部 56.5 / 87.1 / 93.5，一分不差。根因是融合只看名次：
    # 这两路与语义无关，却给库里每一条都排了个名次，会把真正对的那条挤下去。
    # 想恢复旧行为（越新/越重要优先）：PUT /v1/policy/channel_weights?value=<json>，
    # 或页面上选「也看新鲜度」（recent=0.3、important=0）；老库已存的值不受影响。
    "channel_weights": {"vector": 1.0, "fts": 0.95, "like": 0.6, "recent": 0.0, "important": 0.0, "alias": 1.0, "alias_soft": 0.8},
    "chunk_weight": 0.85,
    # 2026-12-11（题库线体检 21ah）：凭据脱敏的开关正式入表。
    # 写入路径（write_ops）早就在读 policy["redact.mode"]，但默认表里没有这个键，
    # 于是 PUT /v1/policy/redact.mode 一直回 400「unknown policy key」——
    # 也就是「想关掉脱敏留住自家 WiFi 密码」这件事，接口上根本做不到。
    # 实测影响：写「WiFi 密码是 ********」入库后正文变成「WiFi 密码是 ***」，
    # 原值不可恢复；而「车库门密码是 5566」这种 4 位纯数字不遮（正则要求 6~64 位）。
    # 默认仍是 "on"（历史上有 10 条明文 NAS 密码的教训，不能默认放开）；
    # 只在家里这台库上想记自家密码时，才 PUT redact.mode?value="off"。
    "redact.mode": "on",
    # 2026-12-11（T11 收口）：写入前"这条两年后还有用吗"判官，默认关。
    # 为什么需要它：两个 holdout 共 59 条 ADD 的人工标注证明，抽取侧严格口径 precision
    # 只有 29%~42%，垃圾不是句式问题（四条正则在新会话命中 0），是"一次性项目细节"
    # 语法上完全像合格事实。用同一句判据去问模型，三个全新会话盲测
    # precision 42%→80%(逐条)/100%(批量)、recall 62%，代码在 extract_v2.judge_utility。
    # 为什么默认关：每条 ADD 多一次 LLM 调用（实测 12 条一批约 1.5~3.5s），
    # 属于行为变更，要在副本上核过、发版后逐个会话看过才开。
    # 开启：PUT /v1/policy/extract.utility_judge?value=1
    "extract.utility_judge": 0,
    # 判官每批问几次取过半。2026-12-11 实测 temperature=0 也不稳：同一批 27 条
    # 连跑三次，precision 在 62%~89% 之间跳（±20 点），单跑不足以定生死。
    # 3 票并发，延迟≈单跑，成本×3（12 条一批约 3~15s）；票数对半按 keep（不误杀）。
    "extract.utility_judge_votes": 3,
    # 分窗抽取：每个窗口取多少轮。2026-12-11 实测（关键缺陷量化）：
    # 原来只取"最近 10 轮 + 400 字摘要"，214 轮的会话实际送进模型 1404 字 = **5.8%**
    # （175 轮 11.8%、62 轮 24.6%）—— 长会话的大部分内容模型从没见过。
    # 这也是"同一会话连跑两次候选 15 / 43"的主因：窗口太小，最后 10 轮怎么理解都能翻盘。
    # 12 = 按 12 轮/窗覆盖整段（重叠 4 轮），跨窗口同义候选按 0.85 字二元
    # Jaccard 合并。
    # 2026-12-13 默认由 0 改 12：0 这条在两条路径上含义不同——手动 CLI/单测里
    # 0 是"只取最近 10 轮"，而 nightly 日任务在 window<=0 时会兜底成 12
    # （NIGHTLY_WINDOW）。同一个键两种行为，读配置的人看不出来。改成 12 后
    # 两条路径一致，0 只剩"排查用"一个意思。
    # 2026-12-13 回归集实测（会话 38459987132251394，24 轮，各两次）：
    # window=0 候选 29/20、ADD 6/8；window=12 候选 39/62、ADD 4/14，
    # 分窗后出现 5~7 条跨窗重复候选（在候选阶段就 DROP，不落库）。
    # 回退：PUT /v1/policy/extract.window_turns?value=0
    "extract.window_turns": 12,
    # 同批语义去重：对"已经通过判官"的 ADD 再问一次模型"这几条里有没有
    # 讲同一件事的"，每组只留最完整的一条。2026-12-11 夜实测会话 d：
    # 判官留下的 24 条里第 13、14 条是同一件备份事实的两遍说法，字面 0.85
    # 合并不上（holdout 实测同义句最高 Jaccard 0.29），判官按"有用吗"也判不出
    # 重复 → 两条都会写成 ADD。字面去重已证伪，所以这里用一次模型调用（每场 1 次）。
    # 0 = 关（保持现行为）；1 = 开。默认关：与其他两条一样，先在副本核过再开。
    "extract.semantic_dedupe": 0,
    # 晋升（extract_candidate → memory）前先对本批做一次语义去重。默认 1。
    # 2026-12-12 实测证据：写入端 remember(dedupe=True) 只按字面/相似度并，
    # 29 条老候选它只并了 1 条；"授权能扫描≠能随便转用邮箱内容"和"能扫描≠
    # 能随便查看或转发"这种换词说法两条都进了库。晋升是写库、不可逆，所以
    # 这一环默认开（每批 1 次调用，20 条约 8s）。
    "extract.promote_dedupe": 1,
    # 每次晋升最多写几条（硬上限，防止一次把整池倒进主库）。0=不许晋升。
    "extract.promote_per_run": 20,
    # 每天最多晋升几条（跨进程、跨重启都算）：0=不限（默认，等用户定）。
    # 2026-12-12 实测 120 轮会话留下 72 条 ADD（未去重，≈0.6 条/轮），按均值
    # 一个月能往库里灌 1700 条，不设日配额就会灌爆。判定用 decided_at 当天计数。
    "extract.promote_daily_cap": 0,
    # 晋升前去重问几次取多数。2026-12-12 实测去重也会抖：同一批 35 条两次跑，
    # 合并数 16 / 14；f 那 64 条两次都并 9 条但并的**不是同一批对**（"Google 账号"
    # 那对一次在、一次不在）。去重是删内容，所以晋升时默认 3 票（20 条约 8s/票）。
    "extract.promote_dedupe_votes": 3,
    # 抽取时（分窗+判官之后）的同批去重票数，默认 1（那里量大，先不翻三倍）。
    "extract.dedupe_votes": 1,
    # 2026-12-12：日任务（scheduler 04:30）的三个开关，默认全关/保守。
    # 只产候选是旧行为；要它真写库得同时打开 nightly 与 nightly_promote，
    # 并且写库那条路仍受 promote_daily_cap 夹紧。
    "extract.nightly": 0,
    "extract.nightly_at": "04:30",
    "extract.nightly_sessions": 5,
    "extract.nightly_promote": 0,
    # 2026-12-12（第31层）：白板写入即入队。写入只做一次毫秒级 upsert，
    # 抽取交给 queue_worker 线程；会话静默 quiet_sec 后再抽（等这段话说完）。
    # 设 queue_on_write=0 退回纯夜跑；tick 最小 3 秒（再快只会空转查询）。
    "extract.queue_on_write": 1,
    "extract.queue_tick_sec": 15,
    "extract.queue_quiet_sec": 45,
    "extract.queue_batch": 3,
    "extract.queue_promote": 1,
    "extract.queue_promote_limit": 5,
    # 2026-12-12（第32层）：抽取只认主人自己的话。qq 群/私聊对象说的话
    # 一旦入队就会被抽成"主人的事实"（实测 32 条候选、2 条进库，内容涉及某人那条链）。
    # 设 0 退回"凡是白板都抽"，只在明确要分析别人对话时才这么开。
    "extract.queue_owner_only": 1,
    "extract.owner_only": 1,
    # 2026-12-12：日任务按水位只抽新增轮次（1 = 开）。关掉退回"每晚整场重抽"，
    # 第二晚会把第一晚的活重做一遍——只在排查"为什么某条没抽到"时才关。
    "extract.nightly_cursor": 1,
    "extract.nightly_promote_limit": 20,
    # 2026-12-12：晋升选条时给"新条目"留的比例。0 = 纯 FIFO（旧行为）。
    # 实测 40 条配额里 19 条被历史积压吃掉，新抽的要排几晚才落库，所以留了这个开关：
    # 设 0.5 表示一批里至少一半取最近 promote_fresh_days 天的新候选。
    "extract.promote_fresh_share": 0,
    "extract.promote_fresh_days": 3,
    # 2026-12-11（题库线 21aj）：「这条问句库里可能没有」的两级提示阈值，正式入表。
    # 之前代码里读这几个键，但表里没登记，想调也调不了（PUT 回 400）。
    # 依据：74 道题 × 两种库（118 条 / 9885 条）实测，详见 search_ops 里的注释。
    # 2026-12-11（题库线 21au）：两条线各挪 0.03。起因是「有点勉强」在不同库上
    # 6/7/9 道乱跳、一万条库上 62 道真题里喊了 15 道，而最贴线的几道离门限只差 0.0006。
    # 另做了一批 20 道「换个问法」的留出题（不进正式 74 道、不参与指纹）：
    # 20 道它全答对，现役规则仍对其中 4 道说「有点勉强」；把线挪成 0.48/0.45 后
    # 降到 3（小库）/ 2（大库），同时 8 道库里没有的题识破数 4→5。两个库两个方向都变好。
    "weak_match_sim": 0.45,        # 第 1 名低于此值 → level 2「很可能没有」
    "weak_match_mean_sim": 0.38,   # 前 3 平均低于此值（且第 1 名<cap）→ 同样 level 2
    "weak_match_sim_cap": 0.50,
    "uncertain_sim": 0.48,         # 第 1 名低于此值 → level 1「有点勉强」
    "uncertain_mean_sim": 0.44,
    # 专有名词加权（2026-12-03）：查询里的英文串/型号/长数字命中标题或正文时
    # 额外加成。默认 0 = 完全关闭，行为与改造前一致；开了才走 proper_noun_hits。
    # 之所以默认关：这是唯一会改动所有查询排序的机制，必须先在全量尺子上验证。
    "proper_noun_boost": 0.0,
    # ---- 2026-12-06（T-1205-177）：闲置降权，艾宾浩斯在「检索层」的落点。
    # 病灶：用户最初要的是「30 天没动静的条目在检索里降权，被用到后调回来」，
    # 但此前 idle 只进了 retention（decay.sigma，决定要不要归档），
    # 打分乘数里有 7 个因子，没有一个是闲置 —— 也就是说「降权」只影响了
    # 保存期限，没影响排第几。库里最老的条目才 27 天，机制空转，所以现在
    # 默认 0（完全关闭），等库变老再开；开启方式 PUT idle_penalty=0.12。
    # 语义：last_access_at（无则 created_at）距今 > idle_full_days 才降，
    # 降幅恒为 idle_penalty（不随时间继续累加，避免老条无限塌陷）；
    # importance >= idle_immune_imp 的条永不降 —— 重要的事不该因为没人问而贬值。
    "idle_penalty": 0.0,
    "idle_full_days": 90,
    "idle_immune_imp": 0.9,
    "chunk_parent_cap": 2,
    # 2026-12-06（T-193）：日记帽子。diary 是每天一篇的流水，一次给多篇没有价值，
    # 默认只留最高分的 1 条。实测问「我最近在忙什么」，top3 全是「她的日记」
    # （scope=persona、src=persona-diary），三个日期把讲事情走向的条全挤到 4 名以后。
    "diary_cap": 1,
    "kind_weight": {k: 1.0 for k in KIND_LIST},
    "source_weight": {},
    # ---- P0 排序治理（2026-11-24）
    # 联想结果不得超过"直接命中最高分"的比例，防止图扩散反超正确答案
    # 2026-12-10（S7-1）：0.55→0.35。实测联想从未把期望答案拉进来，
    # 只在 0.55 时把 Q57/Q77/Q38 往下压（pass@3 71→72）。0.35 起与关闭等价。
    "graph_cap_ratio": 0.35,
    "graph_bonus": 0.35,
    "graph_seeds": 3,
    "graph_min_weight": 0.5,
    # 短闲聊事件（正文 <20 字）的排序惩罚，不删除、只降权
    "event_short_penalty": 0.78,
    # ---- 2026-12-05（T-1205-119）：注入即复习。见 inject.py build() 末尾说明。
    # ---- 2026-12-10（S9）：问法改写层。窄条件下把口语词补成库里的规范词
    # （"那台机器什么配置"→+硬件基线；"网关是不是在线"→+速查命令API；"做动图哪个快"→+FLUX Wan）。
    # 实测 79 题 59/72/73→62/75/76、个人 40 题 30/36/38→31/37/39，无一题变差。关掉=回到 S8 行为。
    "query.rewrite": True,
    # ---- 2026-12-10（S11）：主题条提炼。默认关，先手动 dry 跑看质量再开。
    # 只提炼 quote 能在原文里逐字命中的事实（distill.py 里硬校验），宁可漏不许编。
    "distill.enabled": 0,
    "distill.max_per_run": 3,
    "distill.min_chars": 60,
    "distill.max_chars": 1500,
    "distill.lookback_days": 3,
    # ---- 2026-12-11（S17）：同义回声降权。短条被长条覆盖时打 echo_dedupe_w（0＝关）。
    "echo_dedupe_w": 0,
    "echo_dedupe_cov": 0.70,
    # ---- 2026-12-10（S-1210）：所有者与代际降权（0＝关，默认先关，A/B 过了再开）。
    # owner_demote_w：问句带「我/自己」时，候选里出现第三方限定词（爸妈家/公司/同事/爱人…）
    #   而问句自己没提那个词 → 打这个权重。病因见题库 v2 复测：7 道 @1 落空都是这个错位。
    # old_gen_w：问句带「现在/目前/最新/换成」时，标题以「旧/原/中间那代/第一次」开头的候选打这个权重。
    "owner_demote_w": 0,
    "old_gen_w": 0,
    "touch_on_inject": True,            # 2026-12-05（T-1205-135）：这些 client 是测试脚手架，注入不算复习。
    # 名单只收已知的；以后新脚本用 client="test:xxx" 前缀就自动跳过，不用再改这里。
    "touch_skip_clients": ["abtest", "abfp", "simcap", "fpc2", "refillstat",
                           "diag", "d132", "full", "verify", "verify57",
                           "q57", "t62", "unknown-local-py", "bench", "ruler"],
    # ---- P0.5 写入闸 / P1 查询扩展（2026-11-24）
    "gate.mode": "shadow",        # off | shadow（只记录） | on（按 on_verdicts 拦截进 inbox）
    "gate.on_verdicts": [],       # 如 ["drop"]；空 = on 也不拦，等价 shadow
    "gate.min_chars": 12,
    "inbox_ttl_days": 30,
    # ---- 2026-12-05（W3 B-191/B-185）：启动预热阈值与运维日志保留期
    # 预热闸放 policy 里而不是环境变量：改环境变量要重建容器，而 /app 会被
    # compose 覆盖；policy 改完下一个启动周期就生效，回退也只改一个数。
    "prewarm.load_max": 7,
    "oplog.keep_days": 30,
    "state_audit.keep_days": 30,
    # 2026-12-13（0.6.49）：state_seen 表已删，对应的 state_seen.keep_days 一并从默认表撤掉。
    # 线上 policy 表里那一行还留着（删键要单独点头），会被 policy_audit 报成"真死键"，
    # 下次统一清键时和另外几个死键一起删。
    "expand.enabled": True,        # 查询扩展（错字纠正 + 同义扩展）
    "expand.max_tokens": 12,
    "expand.per_group": 3,         # 每组最多扩 3 个，防止单个通用组吃光预算
    "expand.weight": 0.45,         # 扩展通道融合权重（只补召回，不抢 top1）
    "expand.max_rows": 8,          # 扩展通道最多补 8 条，避免 40 条弱候选灌水
    # ---- P1-B 事实层（2026-11-24）
    "profile.mode": "off",         # off | prepend（命中事实时把来源记忆顶到头部）
    "profile.extract": "off",      # on 时写入旁路抽事实（后台线程，失败不影响写入）
    "profile.prepend_min_conf": 0.85,  # 置顶只认手工或高置信事实（自动抽取默认 0.75）
    # 2026-12-13（0.6.26）：补登 13 个"代码一直在读、默认表里却没登记"的键。
    # 起因：用 ast 扫 policy.get 的字符串字面量，再跟线上 /v1/policy 求差集，
    # 发现这批键全靠 fallback 默认值在跑 —— 线上 PUT 会回 400「unknown policy key」，
    # 也就是"代码里明明有开关，手上却开不了/关不掉"。这正是"上线了但等于没上"的一种。
    # 值一律等于代码里的 fallback，所以行为零变化（四把尺子只做回归验证，不期待变化）。
    # 扫描脚本与完整清单见 docs/ops-policy.md「未登记键」一节。
    "profile.prepend_min_conf_strong": 0.70,   # 主体强度 ≥5.5 时的置顶置信门槛
    "profile.head_subject_gate": 1.0,          # 1=事实行主体须在问句里出现；0=关
    "profile.howto_demote": "on",              # 操作类问句把档案条压到常检索冠军之下
    "profile.direct_min_score_asked": 3.0,     # 问句里带「我」时查档案事实的最低分
    "scene_open_w": 0.6,                       # 「（场景开场）常驻助手」条的降权乘数
    "like.title_weight": 0.8,                  # like 通道里标题命中的折算权重
    "lowinfo_vector_w": 0.35,                  # 低信息问句时 vector 通道乘数
    "lowinfo_like_w": 0.5,                     # 低信息问句时 like 通道乘数
    "lowinfo_fts_w": 1.4,                      # 低信息问句时 fts 通道乘数
    "lowinfo_cont_w": 1.3,                     # 推进语问句时 cont 通道乘数
    "dedupe.exact_always": "on",               # 正文精确重复一律合并（与 dedupe 参数无关）
    # 同 scope 里余弦 0.62~0.96 的配对要不要交判官（2026-12-14，0.6.77）。
    # 默认 off：先只看 /health 的 dedupe.same_zone 有多少，量够了再打开——
    # 打开后每次擦边写入多一次判官调用（实测 0.7~0.8 秒），不能默认背这个成本。
    "extract.promote_min_chars": 8,            # 晋升时最短正文（太短的候选不升）
    "grow_cluster_max": 10,                    # 成长聚簇的成员上限，超过整簇跳过
    "ingest.enabled": False,
    "ingest.chunk_min": 240,
    "ingest.chunk_max": 400,
    # ---- M1/M2 衰减与回血（2026-11-27）
    # 半衰期按类型查这张表：JSON 里 null = 永不衰减（规程/铁律/身份）
    "half_life_by_kind": dict(KIND_HALF_LIFE),
    # 回血总开关的倍数：1.0 = 按 0.15/(1+0.3ln(n+1))；调 0 等于回到"不回血"
    "hit_bump_scale": 1.0,
    # 策略自调是否直接落权重。默认 False：只出建议写 oplog，人看过再改（T-1205-102）。
    "tune_auto_apply": False,
    # 2026-12-06（T-1205-164）：ops 运维问句词表。空 = 用源码 _OPS_GATE_TERMS 默认词表；
    # 只影响 include_ops=None 时的自动判定，不影响显式传参的调用。
    "ops_gate_terms": [],
    # 2026-12-14：裸 `ops`（没有冒号的）要不要跟 `ops:*` 一样过门。1＝过门（默认），0＝回到旧行为。
    # 起因见 search_recall._where：GLOB 'ops:*' 不匹配 scope='ops' 本身，365 条运维产物
    # 一直没被门挡住、混在私人口语问句的答案里；而门盯着的 ops:mnemo 只剩 3 条，
    # 体检因此长期误报「运维问句带不出 ops 经验」。
    "ops_gate_plain": 1,
    # 2026-12-05（T-1205-97）：遗忘曲线接进排序的三个开关。
    # 必须先在这里登记，PUT /v1/policy 才认；未登记的新键会被服务端直接拒：
    #   unknown policy key: xxx（新键须先在 store._init_policy 默认表定义）
    # 实测踩过：只写代码不给默认键，等于「文档说可调、实际调不了」。
    "recency_enabled": True,
    "recency_discount": {"d7": 1.0, "d30": 0.95, "d90": 0.85, "d180": 0.7, "old": 0.5},
    "recency_no_decay_kinds": ["rule", "procedure", "identity"],
    # 2026-12-05（T-1205-125）：从没被访问过的条目固定给这个温和折价，不随时间加深。
    # 记账只覆盖注入 Top N（5.4% 有值），拿这么稀疏的信号给全库判「被冷落」是没证据下判决。
    "recency_unseen_factor": 0.95,
    # 2026-12-14（T-1214A）：带原话的条时近折价地板。0.9=只削最狠的折价；1.0=原话完全不折；0=关掉
    "recency_raw_floor": 0.9,
    # 2026-12-05（T-1205-128）：注入里零字面重合的规矩条每轮还留几条。
    # 实测 3396 轮注入里 rule 占 47.6% 位子、每轮中位 3 条，
    # 而其中 89.9% 与问句一个 2-gram 都不沾（问「光猫型号」注「陆则改名财神爷」）。
    # 默认 1 ＝ 安全铁律兜底一条；0 ＝ 一条不留；-1 ＝ 关闭本机制退回旧行为。
    "inject_rule_rescue": 1,
    # 2026-12-06（T-218）：把 inject.py 里那两个常量登记成正式键。
    # 病灶：inject.py 早就会读它俩（store.db.policy().get("inject_rel_floor", 0.45)），
    # 但默认表里没登记 → PUT /v1/policy 一律拒，等于「代码说可调、实际调不了」，
    # 和 T-1205-97 那次踩的是同一个坑（注释写"可调"，服务端回 unknown policy key）。
    # 语义（按 inject.py 的真实判断写的，别凭印象）：
    #   inject_rel_floor：首条分 × 该值以下的尾部当噪音砍；0 = 关闭截尾。
    #   inject_fallback_cap：门禁空手时非直查条最多留几条；0 或负数 = 关掉限量（回到不限量）。
    # 实测过一遍：cap 从 1 改成 0，「今天天气怎么样」的注入从 1 条涨回 3 条，
    # 说明这个键真的有代码在读，不是 T-1205-104 那种「能改但零效果」的野键。
    "inject_rel_floor": 0.45,
    # 2026-12-12（第18层）：第 16/17 层针对"问规矩/权限边界"的四处置信
    # （候选位 8、规矩条保底 3、相对门槛 0.28、字数预算 2400）总开关。
    # 1 = 生效（默认）；0 = 四处全退回旧行为，用于同代码 A/B。
    "inject_rule_ask_wide": 1,
    # 2026-12-12（第19层）：端口口语名补词（只读口/主口→7790/7788）。
    # 依据 Q93 的主金标正文写「7790 受限网关」、问句里没数字，深池 k=60 都进不来；
    # 补词后进前 7。1 = 生效（默认）；0 = 关闭。
    "inject_port_aug": 1,
    # 2026-12-13（第22层）：问句里的常见错别字补成正字（备分→备份、密马→密码…）。
    # 尺子里 Q25/Q27 是故意留的错字输入，错字让向量与别名表都对不上；
    # 补正字是追加不替换，1 = 生效（默认）；0 = 关闭。
    "inject_typo_aug": 1,
    # 2026-12-12（第20层）：单条正文占 cap_chars 的比例（默认 0.16 ≈ 240 字）。
    # 判官 11 道未过里 10 道是"id 进了、内容被截"，把这把尺子的一个重要刻度先做成 kn。
    "inject_body_ratio": 0.16,
    # 2026-12-12（第 15 层）：1 → 6。门禁空手（fallback）时注入只留 1 条，
    # 是"答案就在库里、模型看不见"的最大单一来源：89 题里 14 道注入判官判不够答，
    # 其中 8 道金标条在 search 前 3 名、却被这一步削光（Q43/Q77/Q82/Q87/Q93…）。
    # 判决（同一判官同一个库，跑两次）：1 → 73/74，4 → 78/79，**6 → 82/81**，8 → 80。
    # 个人 40 题 6 档仍 40/40（id 36/40 → 38/40）。平均条数 1.x → 3.0、字数 456 → 710。
    # 6 而不是 8：8 档 89 题掉回 80，说明尾部噪声开始挤掉答案。
    # 想回旧行为：PUT /v1/policy/inject_fallback_cap?value=1。
    "inject_fallback_cap": 6,
    # 2026-12-12：注入前把 alias 表的口语词补成规范词（爱人→配偶、媳妇→配偶…）。
    # 只追加不替换、只在问句含"我"时生效。默认 1；出问题一键归零即回到旧行为。
    "inject.alias_aug": 1,
    # 2026-12-12：问"我……"时并一次 owner 域检索，owner 条按此加分再合池。
    # 病灶：全库检索里 ext:edgeever 等大域把 owner 条挤掉（个人题在 owner 域排第 1、
    # 走全库掉出前 3）。**默认 0 = 关**：实测 0.02 档 id 命中不变（36/40 两档相同）、
    # 89 题 7 条含"我"的题零损失，但答案本来就由别的条给出——价值要靠内容级评估才
    # 看得出来，没有证据就不上线，留作实验开关。>0 才生效。
    "inject.owner_boost": 0.0,
    # 2026-12-12：正文截断的取窗方式。0 = 老"查询词窗口"；1 = 句子打分（数值/结论优先）。
    # 病根：chars=600 时单条只给 180 字，技术题的答案常是一句带数字的结论，
    # 查询词不在里面就被截掉（89 题判官 71/90，缺的都是这类）。
    "inject.snip_lines": 0,
    # 2026-12-12：多值问句（分别/各/哪些/几点/多少…）遇到表格/清单型正文时，
    # 单条上限放宽到 0.95 预算（<=620 字）。病根：Q58 映射表排第 1，180 字只装一行。
    "inject.table_cap": 1,
    # 2026-12-05（T-1205-104）：聚合是否自动落库。默认 False＝只算预览写 oplog。
    # 实测这套语料里「多条归纳成一条」几乎无空间（真实记忆 1271 条、完全重复 1 对），
    # 自动落库只会灌错聚的洞察。
    "grow_auto_consolidate": False,
    # 2026-12-05（T-1205-103）：不进聚合候选的 kind。
    # 实测 1500 条候选里 1308 条 doc_chunk 把 LIMIT 挤满，结论型记忆排不上。
    "grow_exclude_kinds": ["doc_chunk"],
    # 2026-12-06（T-201）：like 通道的稀有度加权强度。0＝沿用「命中几个词」旧口径。
    # 大于 0 时每个词乘 (1 + rarity×idf)，idf=ln(1+活跃总数/该词命中条数)，
    # 让「备份/恢复」这类 2 字窄词压过「记忆库」这类宽词。
    "like.rarity": 0.0,
    # 2026-12-13（0.6.9）：二元组倒排（bgindex）这组的 5 个键。
    # 病根：`search_ops` 与 `scheduler`/`bgindex` 都在读 `like.index.*`，但默认表里
    # 一个都没有 → PUT /v1/policy 一律 400「键未定义」→ 这条索引分支在线上**从来没被
    # 打开过**（实测 0.6.9 之前打开方式只有改库）。这里只补"能改"，默认值原封不动
    # （enabled=False），行为与 0.6.8 逐字一致；真要不要开，等 A/B 实测再定。
    "like.index.enabled": False,
    "like.index.max_age_s": 900,      # 多新算"新鲜"（秒）
    "like.index.max_age_hard": 604800,  # 长龄兜底：再老也不会因挂钟退全表（秒）
    "like.index.tail_max": 2000,      # 尾部新行 + 变更行合起来的上限
    "like.index.churn_max": 300,      # 变更行数超过它就退全表 LIKE
    # 2026-12-06（T-201）：标题命中 query 词的加成强度（0＝关闭）。
    "title_boost": 0.0,
    "title_exact_boost": 1.0,
    # 2026-12-14（T-1214C）：问句和标题共用「同一类线索词」时的标题加成（1.0＝关）。
    # 只认两组：问「备注」→ 标题带「备注/昵称」；问「怎么算/口径」→ 标题带「怎么算/口径」。
    # 起因见 search_score._score_params 里的 Q47 / Q10 两例。
    "clue_title_boost": 1.0,
    # 2026-12-14（T-1214D）：问句主语（我/我的/老婆/家人/某人…）就是标题开头那个主语时的加成
    # （1.0＝关）。治"同一件事只有主语不同"的近似重复条互抢，起因见 storekit.subject_head_mult。
    "subject_head_boost": 1.0,
    # 2026-12-14（T-1214E）：问句原文整串出现在标题里（任意位置）时的加成（1.0＝关）。
    # 起因：问「记忆库的只读端口」，真答案标题第一句就是「记忆库的只读端口 = 7790…」，
    # 却输给两条只有「只读」两字沾边的长条——title_boost/title_cover_boost 都按词占比算，
    # 长标题沾的词更多，反倒把短而精确的事实条压下去。这里只认「整串原话」，
    # 长条蹭不到，代价是一次 str.find。
    "title_contain_boost": 1.0,
    "date_title_boost": 1.0,
    "diary_intent_boost": 1.0,
    # 2026-12-07（T-275）：问句点了「日记」时，日期加成只给日记类标题。
    # 起因：问「口头说 12 月 5 号那天的日记」，第 1、2 名是审计报警和运维现状
    # ——它们标题里也带 2026-12-05，跟着吃了 2.5 倍日期加成，把真日记挤到第 3。
    # 1.0＝开（只给日记标题），0.0＝关（照旧谁都给）。
    "diary_date_scope": 1.0,
    # 2026-12-07（T-279）：问句没在问「日记/那天」，却召回 diary 条时打这个折；1.0＝关。
    # 起因：问「记忆库最近一次备份成功是什么时候」，第 1 名是 12-01 的日记——
    # 日记正文里天天都写着"备份/快照"，主题词全占，正好把那条准确记录压到后面。
    "diary_offtopic_penalty": 1.0,
    # 2026-12-07（T-279）：问「哪个/多少」这类值时，讲同一件事的坑/结论条打折（1.0＝关）。
    "value_q_meta_penalty": 1.0,
    # 2026-12-07（T-279 b）：问值时，标题带「（已修）（已解决）」的病例条打折（1.0＝关）。
    # 起因：只读门那题第 1 名是 kind=rule 的病例条，按 kind 打折抓不到。
    "incident_title_penalty": 1.0,
    # 2026-12-07（T-280）：置顶前要求档案事实的主体真出现在问句里（1＝开，0＝关）。
    "profile.subject_gate": 1.0,
    # 2026-12-07（T-280）：认得出问句在问哪个属性时，只置顶该属性的事实（1＝开，0＝关）。
    "profile.attr_gate": 1.0,
    # 2026-12-07（T-280）：问「什么时候/最近一次」时，标题写着时间/心跳的条加成（1.0＝关）。
    "when_q_title_boost": 1.0,
    # 2026-12-07（T-280）：问「放哪个目录/路径」时，标题里直接摆着路径的条加成（1.0＝关）。
    "path_q_title_boost": 1.0,
    # 2026-12-07（T-284）：碎片条折价（1.0＝关）。
    # 碎片条＝标题和正文一模一样、字数又很短（<30 字），基本都是自动抓取的一截白话，
    # 没有上下文，当答案没用。实测问「推荐一部电影」，前 3 名是「打算用AI写小说。」
    # 「希望日记能被 DSH 读到」「以后这种消息推送给QQ 记住」——全是这种碎片。
    "fragment_penalty": 0.5,
    # 2026-12-07（T-284）：定义型问句（「X 是谁」）里，标题开头就是 X 的条加成（1.0＝关）。
    "identity_head_boost": 1.6,
    # 2026-12-07（T-284）：定义型问句里，规矩/指令类条（kind=rule/pitfall）打折（1.0＝关）。
    # 「助手是谁」第 1 名是「助手发的视频配音用女声」——一条规矩，不是身份说明。
    "identity_rule_penalty": 0.7,
    # 2026-12-07（T-286）：问「怎么恢复」时，标题讲「怎么验/演练」的条打折（1.0＝关）。
    "recover_intent_penalty": 0.72,
    # 2026-12-07（T-286）：元认知类条整句抄问句时再压一档（1.0＝关）。
    "verbatim_meta_penalty": 0.5,
    # 2026-12-07（T-286）：问「具体值」时元认知类条（教训/结论/反思/计划）让一档（1.0＝关）。
    "meta_note_value_penalty": 0.55,
    # 2026-12-11（S21c）：问「具体值」时，规矩/纪律/口径条（kind=rule/pitfall）让一档
    # （1.0＝关）。实测「房子多大面积」前两名都是 rule 条（一条讲"工具报大面积故障"，
    # 一条正文抄着"我住的房子多大面积"讲卡片该怎么答），真答案「家约 90 平」被压到第 4。
    # 问句在问「规矩/纪律/口径/怎么办」时不动它——那时候规矩条就是答案。
    "rule_value_q_penalty": 1.0,
    # 2026-12-07（T-286）：原话留档条（event + auto-capture / bank 域）降权（1.0＝关）。
    "raw_event_penalty": 0.55,
    # 2026-12-07（T-281）：标题稀词通道权重（1.0＝按普通通道算，0＝关）。
    # 问句里出现「只在极少数标题里出现」的词时，专开一条通道把标题含该词的条
    # 顶到前面，压住那种「正文很长、命中面很广」的规矩条。
    "title_rare_boost": 0.0,
    # 2026-12-07（T-281）：稀词的判定线——同类标题条数 ≤ 这个值才算稀词。
    "title_rare_df_max": 8.0,
    # 2026-12-07（T-281）：问的不是评测/尺子时，标题讲「考卷/尺子/基线/判据」的条
    # 打这个折（1.0＝关）。这类条正文长、术语密，几乎什么短问句都能蹭到分。
    "eval_meta_penalty": 0.25,
    # 2026-12-07（T-297）：问句实词在标题里的覆盖率加成（0＝关）。
    # 只认标题：标题是「这条在讲什么」最可靠的信号，正文长文会把多跳题的 gold 带走。
    "title_cover_boost": 0.0,
    # 2026-12-07（T-282）：问句里认不出属性时，档案事实的置顶最低命中分（0＝关闸）。
    # 不设这条时，conf 0.92 的「用户·写进记忆」这类泛事实对任何问句都能置顶。
    "profile.prepend_min_score_noattr": 4.0,
    # 2026-12-07（T-282）：档案直查卡（search 出口那条合成行）的最低命中分。
    # 3.5 这一档全是「主体只值 0.5 + 泛属性」的无关事实（写进记忆/后台任务/外网…），
    # 任何问句都能凑够 3.5；真正对得上属性的（体重 4.35、NAS 型号 5.85）分更高。
    "profile.direct_min_score": 4.0,
    # 2026-12-07（T-282）：整条标题原样问时的直查通道权重（1.0＝按普通通道算，0＝关）。
    # 高频词（记忆库/台账）会把候选集截断，低重要度的老条目连候选都进不去；
    # 这条通道专门接住「用户把标题原样复述一遍」这个用法。
    "title_exact_channel": 1.0,
    # 2026-12-06（T-202）：导入长文（ext:edgeever）标题一个问句词都不沾时打这个折；1.0＝关。
    "ext_titleless_penalty": 1.0,
    # 2026-12-06（T-202）：正文整句原样含问句时打这个折（0＝关）。实测会误伤真答案（R02），
    # 保留代码只为可复现，别开。
    "verbatim_query_penalty": 0.0,
    # 2026-12-07（T-288）：问「怎么办/怎么修」时，标题里直接写着修法的条加成（1.0＝关）。
    # 起因：问「同主题条目挤在一起怎么办」，第 1 名是「规矩类条目按主题分流」0.30，
    # 真答案「同主题条目挤位怎么修：三步改数据」0.28 排第 2——两条都在讲这件事，
    # 但问句问的是「怎么办」，答案条标题自己就摆了「怎么修：三步」。
    "fixhow_q_title_boost": 1.0,
    # 2026-12-07（T-288）：问「许不许/有没有例外」时，标题带禁令词的条加成（1.0＝关）。
    # 起因：问「什么情况下不许调 magpie 的模型」，第 1 名是「铁律·magpie 配置只在网关侧改」
    # 0.68，真答案「除 QQ、DSH 和手机外不许调 magpie」0.65 排第 2——两条都是规矩，            # 问句问的是「什么情况下不许」，答案条标题里就写着「不许调」。
    "ban_q_title_boost": 1.0,
    # 2026-12-07（T-290）：问句整条等于某条记忆的标题时，不补「档案直查」卡（1＝开，0＝关）。
    # 起因：拿记忆标题当问句抽检，3 条被卡片顶掉第 1；其中「微信 4.0 聊天库解密」被顶成
    # 「微信号 zzgg008」——用户点名要那一条，卡片却答了另一件事。点名要条目时，
    # 条目本身才是答案，卡片不该插在中间。
    "profile.card_skip_title_exact": 1.0,
    # ---- 0.6.15：以下 63 个键代码里一直在用，但历史上从没进过默认表。
    # 后果很具体：新装出来的库缺这些键 → PUT /v1/policy/<key> 报「键未定义」返回 400，
    # 只能手改数据库；线上则因为当年直接改库，值一直留着，于是新装库与线上行为不一致。
    # 现在按线上现值补齐（三处例外见 patch_defaults.py 的口径说明）。
    # 这些键**不会**覆盖老库已有值：调用方只在「k not in existing」时才写入。
    "autocap_weight": 0.8,
    "channel_gate": "off",  # 不用线上值：本轮裁决保持关闭
    "channel_limit": 100,
    "channels.skip": "",
    "chunk_recall_top": 20,
    # 2026-12-13（0.6.19 定值，0.6.20 更正理由）：保持 0.0，与线上一致。
    # 0.6.15 补默认表时这里写成 0.3，理由是"新装库让长文档能召回"——没有量就下了判断；
    # 0.6.19 又用 跑题.ps1 的 -PolicyJson 量出"0.3 掉 3 题"，那个结论**是错的**（见下）。
    #
    # 真相（2026-12-13 复核，夹具 118 条语料 / 82 道真题 / 指纹 6d0223bcbb976c93）：
    #   直接写夹具库 policy（绕开 跑题.ps1 的 patch）：
    #     0.0 → @1 60/82、@3 77、@5 81
    #     0.3 → @1 60/82、@3 77、@5 81   ← 一模一样
    #   用 跑题.ps1 -PolicyJson 传任何参数（连 {"channel_limit":100} 这种无害值）：
    #     一律变成 @1 57/82 —— 那是 **patch 机制本身的副作用**，不是开关的效果。
    #
    # 所以这里保持 0.0 的理由只有两条实的：跟线上值一致、少开一条通道少一份延迟；
    # "掉 3 题"不再作为理由。要动这个值，必须用直接写库的方法量，不能用 -PolicyJson。
    "chunk_recall_weight": 0.0,
    "core_risk_alert_n": 3,
    "core_risk_days": 90,
    "coverage_boost": 0.2,
    # 2026-12-13（0.6.61）：声明式问法通道（见 mnemo/alias.py 与 search_chan._chan_alias）。
    # alias.on=0 整条关；alias.cov 是"二元组覆盖率"门槛（问法被改字时靠它兜）；
    # alias_boost 是命中后乘在总分上的加成（1.0＝不加）；alias.ttl_s 是 mem_alias 表的内存缓存秒数。
    "alias.on": 1,
    "alias.cov": 0.75,
    "alias.ttl_s": 60,
    # 硬命中（一字不差 / 问法整段在问句里）时给融合分设的下限。1.2 高于任何通道组合
    # 能堆到的水平（实测最高 0.86），所以命中的条必落最前——**默认关**。
    # 2026-12-13 实测：把它开到 1.2 时留出尺子 44→42、注入 88→87（都在噪声内，但没有净收益），
    # 关掉后同样的问句靠 alias 通道 1.0 权重 + 向量就已是第 1，不需要"钉死"。
    # 想强制钉死一条自报问法的记忆时，再 PUT /v1/policy/alias.floor?value=1.2。
    "alias.floor": 0,
    "alias_boost": 1.0,
    "debug.timing": "off",
    "dedupe.num_guard": "on",
    "evict_batch": 500,
    "explog_weight": 0.2,
    "ext_auto_gate": 1,
    "ext_want_terms": ["方案", "笔记", "台账", "验收单", "验收命令", "草案", "周报", "复盘", "设计稿", "施工图", "报价单", "清单", "文档", "资料", "那篇", "这篇", "写的", "整理", "记录里", "报告里", "以前记", "之前记"],
    "extract.pending_ttl_days": 14,
    "extract.promote_kinds": "rule,decision",
    "forget.mode": "decay",
    "fts_only_long_penalty": 0.65,
    "fts_only_long_title_cov": 0.3,
    "fts_only_short_len": 120,
    "fts_only_short_penalty": 0.7,
    "fts_questions_weight": "0.5",
    "grow_min_chars": 100,
    "immunity_access_min_imp": 0.4,
    "important_casual_weight": 0.35,
    "judge.model": "",  # 不用线上值：开源不带内部模型端点
    "judge.timeout_ms": 20000,
    # 2026-12-13（0.6.50）：large_pool / large_weight 随"第二向量通道"一起撤。
    # 那两键只在 search_ops 的重排段里读，而重排段从未执行过（MNEMO_LARGE 恒为 0）。
    "length_penalty": 0.12,
    "like.anchor_weight": 0.0,
    "opsd_rows": 2,
    "opsd_weight": 1.0,
    "owner_in_important": False,
    "owner_in_recent": False,
    "profile.extract_min_chars": "16",
    "raw_echo": True,
    "raw_echo_n": 3,
    "rrf_k": "5",
    "rrf_score_weight": 0.6,
    "rule_core_weight": 1.0,
    "scope_weight": {"sys": 0.8},
    "short.archive_days": 90,
    "short.cap_pct": 95,
    "short.capacity": 70000,
    "short_vague_cov": "0.4",
    "short_vague_len": "40",
    "short_vague_penalty": "0.85",
    "sim.rule_complement": 0.6,
    "sim.rule_conflict": 0.9,
    "sim.rule_duplicate": 0.92,
    "sim.short_dedup_minutes": 10,
    "sim.triage_dup": 0.82,
    "stale_weight": 0.55,
    # 2026-12-13（0.6.70）：问「现在还…吗」，标题写着旧状态的条让一档（1.0＝关）。
    # 治的是题库 90→100 新增的时态题（扫地机/路由器那三例）：抢第一的都是「原计划/退役/
    # 中间那代」这类旧状态条，真答案「新时间/型号」排在第 3–4。缺陷在语义模型被问句里的
    # 「原来/早先/还」带偏，不在排序权重，所以只收「标题自己写着过去」这一个窄信号。
    # 默认 1.0：先在夹具上量（改这个键就能 A/B），量出净收益再改默认值。
    "now_q_old_title_penalty": 1.0,
    # 2026-12-13（0.6.55）：缺席判定（库敢说「这条我没有」）—— 见 mnemo/absent.py 模块注释。
    # absent_mode：0 关 / 1 影子（只记结论不动内容）/ 2 开（判缺席就清空注入并明说）。
    #   默认 0 的理由：判缺席会让真题注入也变空（96 道实测 3/82），是产品行为；
    #   且灰区复核要调一次模型、每题多 1.7~2.9 秒。开不开由人定，开只改这一键。
    # absent.hard_sim / absent.gray_hi：段 1 的两端直判（<0.45 缺席，>0.62 在场）；
    #   这两个数是拿 96 道题在那份夹具上量的，换库要重新量——绝对分不可迁移是硬结论
    #   （同一套阈值搬到一万五千条的真库上误标 37%，记忆 mem_ff79664825354de0）。
    # absent.stage2：灰区要不要调模型复核；0 = 只留段 1（零调用、零延迟，假题拒 6/14）。
    # absent.model 留空 = 跟 judge.model 走；absent.timeout_ms 留 0 = 跟 judge.timeout_ms。
    "absent_mode": 0,
    "absent.hard_sim": 0.45,
    "absent.gray_hi": 0.62,
    "absent.stage2": 1,
    "absent.model": "",
    "absent.timeout_ms": 0,
    "absent.cache_ttl": 600,
    # 2026-12-13（0.6.57）：压缩后的「状态块 + 按序取回」—— 见 mnemo/resume.py 模块注释。
    # 这四个键只决定「块多大、单条取回多大、块活多久、最多几行」，都不改既有链路：
    # 不调 /v1/resume 就完全不存在，注入/检索/写入不受影响。
    # resume.budget / resume.row_cap 取 2048 是抄 mksglu/context-mode 的 STATE_BUDGET / RESUME_CAP；
    # 为什么不更大：状态块是给「压缩之后重建现场」用的，2048 B 约 600 汉字，
    # 够放 10~12 条标题级结论；再大就会把压缩省下来的地方又填回去。
    "resume.budget": 2048,
    "resume.row_cap": 2048,
    "resume.max_rows": 12,
    "resume.ttl_s": 3600,
    # 2026-12-13（0.6.58）：单条正文超过 16 KB 就只给开头，剩下的用指针续取
    # （mksglu/context-mode 的另一个参数，见 mnemo/ctxgate.py 模块注释）。
    # ctx.on=0 是总闸：出问题一句话退回旧行为（整段回传）。
    "ctx.on": 1,
    "ctx.gate_bytes": 16384,
    "ctx.head_bytes": 1024,
    "term.enabled": "True",
    "term.max_hits": "40",
    "term.max_rows": "12",
    "term.per_rows": "8",
    "term.weight": "0.9",
    "trace.keep_days": 14,
    "trace.keep_rows": 3000,
    "vec.engine": "auto",
}
