"""HTTP 请求体模型（Pydantic 声明）。

2026-12-12（结构收口第四刀）：从 api.py 顶部整段搬出来。原来 23 个模型、约 290 行
声明和 2,000 多行路由逻辑挤在一个文件里，找某个接口"到底收什么参数"要往上滚半页。
这里只放"收什么"的声明，不放任何行为；字段说明、默认值、白名单都保持原文。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .store import SHORT_TTL_HOURS


class WriteBody(BaseModel):
    content: str = Field(..., description="记忆正文")
    kind: str | None = None
    scope: str = "default"
    title: str = ""
    tags: list[str] = []
    source: str = "http"
    actor: str = ""
    importance: float | None = None
    pinned: bool = False
    meta: dict[str, Any] = {}
    dedupe: bool = True
    # 2026-11-29（原话通道）：主人说这句话的原始措辞。有就传，
    # 服务端会用它做向量与字面索引材料，并在 meta.raw_src 标成 caller。
    # 不传则服务端拿 content 兜底，标 content 表示「这不是真原话」。
    raw: str = ""
    # 2026-12-10（题库线 21z 体检摸出来的病）：这件事「什么时候发生」原来根本没地方放，
    # 调用方按题库语料传 t 会被 Pydantic 静默丢掉，库里只剩「什么时候写进来」。
    # 现在两个名字都收（t / event_at），归一成 YYYY-MM-DDTHH:MM:SSZ 存进 meta.event_at，
    # 写入回体与单条读取都能看到。只按字面存，不做时区换算（传 +08:00 也请自己先换好）。
    t: str | None = Field(None, description="这件事发生的时间，ISO8601，如 2026-11-05T08:00:00Z")
    event_at: str | None = Field(None, description="同 t，两个名字都收")


class BatchWriteBody(BaseModel):
    items: list[WriteBody]


class InjectBody(BaseModel):
    """主动注入：给一句话，返回该拼进提示词的那几条（见 mnemo/inject.py）。"""
    query: str
    max_n: int = 3
    floor: float = 0.12
    max_chars: int = 600
    scope: str | None = None
    with_text: bool = False   # 要拼好的提示词文字就传 true
    # 2026-12-03 分域（仿 naturel_gpt：群一份、人一份）：
    # channel="group" 只在公共域+本群 scope 里查，私域一条都不给；"private"/空 = 全库，与旧行为一致。
    channel: str = ""
    group: str = ""
    uid: str = ""             # 传了就带"对这个人的印象"（scope='imprint'）
    scopes: list[str] | None = None  # 显式指定可见域，覆盖 channel 的默认白名单
    # 2026-12-03 晚：wide（默认）= 最多 6 条候选、900 字、断层不截断，措辞注明"候选，自己挑"；
    # strict = 老口径 3 条、断层即停。要"严"就传 strict，行为与改动前逐字一致。
    mode: str = "wide"
    # 2026-12-04：半双时态接到注入层。传 ISO 时间点就按"那一刻库里有什么"取，
    # 不传则只看现行（与旧行为逐字一致）。此前只有 /v1/search 有这个参数，
    # 日常对话走 inject 永远看不到历史版本，等于双时态对用户不可见。
    as_of: str | None = None
    include_superseded: bool = False
    # 2026-12-05（B-223）：外挂笔记块默认不进注入，要查笔记显式传 true
    include_ext: bool | None = None   # 2026-12-08 T-407：不传=按问句自动判（store._ext_want），传 true/false 照旧


class UpdateBody(BaseModel):
    content: str | None = None
    importance: float | None = None
    pinned: bool | None = None
    tags: list[str] | None = None
    scope: str | None = None
    state: str | None = None
    # 2026-11-30：允许原地改标题/类型/来源（此前传这三个字段会被静默丢弃）；
    # force 用于 owner 区退役类状态（deleted/archived/superseded/consolidated）的显式放行。
    title: str | None = None
    kind: str | None = None
    source: str | None = None
    force: bool = False
    meta: dict[str, Any] | None = None


class SearchBody(BaseModel):
    query: str
    k: int = 8
    limit: int | None = None  # 兼容常见客户端习惯，别名同 k
    scope: str | None = None
    kinds: list[str] | None = None
    include_archived: bool = False
    include_superseded: bool = False
    # 2026-12-04（#106）：mode 从 str 收紧成白名单。store.search 只认
    # hybrid/vector/keyword，但旧写法传什么进什么 —— 传 "wide" 会静默退化成
    # 既不走向量也不走字面的分支（只剩 like/recent/important），分数掉到 0.09
    # 量级且不报错。诊断 cat3 时就靠这个踩了坑：以为 /v1/search 与 /v1/inject
    # 检索结果不一致，实际是 wide 在 search 层根本不是合法值。
    # "wide" 是 /v1/inject 的配额开关，两个接口同名不同义，别再混淆。
    mode: Literal["hybrid", "vector", "keyword"] = "hybrid"
    explain: bool = True
    touch: bool = False  # P0：读路径默认不写库，access 计数改由 recall_event 后台结算
    # 2026-11-27（C03）：要不要连 meta.raw（判官改写前的原话）一起返回。
    # 默认关 —— 不带这个参数时，返回的键与改动前逐键一致。
    # 只读门（7790）刻意不提供这个参数：原话没脱敏，那道门不该有拿原话的能力。
    include_raw: bool = False
    # 2026-12-03（半双时态）：时间点回看。传了就返回"那一刻有效"的记忆（含当时有效、
    # 现在已被取代的旧版）；不传则与改造前完全一致，只看现行。
    as_of: str | None = None
    # 2026-12-05（B-223，W2 拍板"默认排除 + 显式开关"）：外挂笔记块（scope=ext:*）
    # 默认不进检索。实测 12 个私人口语问句 96 个槽位里 33.3% 被技术文档占掉。
    # 要查笔记就显式传 true（调用侧按问句里"笔记/资料/文档/我以前写的"这类词决定）。
    include_ext: bool | None = None   # 2026-12-08 T-407：不传=按问句自动判（store._ext_want），传 true/false 照旧
    # 2026-12-04（W1-#072）：可选落召回轨迹。
    # 原来 /v1/search 调 store.search 时不传 trace，也不传 client，两者默认都是
    # False/空串 —— 于是这条路的顶层 trace_id 恒为空。客户端拿不到 trace_id，
    # 就没法调 /v1/recall/feedback，反馈闭环对直连 REST 的客户端是断的。
    # MCP 的 memory_search 一直传 trace=True，所以那边一直有 trace_id。
    # 默认 False 是有意的：/v1/search 大量用于排查和调试，全记进去会污染 recall_trace
    # （护栏靠这张表判「这次召回」，混进调试记录会误判）。要反馈就显式传 trace=true。
    trace: bool = False
    client: str = ""


class AssociateBody(BaseModel):
    id: str
    hops: int = 1
    limit: int = 20


class FeedbackBody(BaseModel):
    id: str
    verdict: str = "useful"
    query: str = ""
    note: str = ""
    weight: float = 1.0
    # 2026-12-01：可选。带了 trace_id 就走完整护栏（只认那一次召回 + 冷却）；
    # 不带就退回只做冷却的脚本通道。evidence 供护栏记审计，可留空。
    trace_id: str = ""
    client: str = ""
    evidence: str = ""


class InboxIdsBody(BaseModel):
    """inbox 批量操作：一次给一串 id（也支持 query ?ids=a,b 逗号写法）。"""

    ids: list[str] = []


class TraceFeedbackBody(BaseModel):
    """回传"这轮实际用到了哪几条"：只有 trace 里出现过的 id 才算数。"""

    trace_id: str
    used: list[str] = []
    verdict: str = ""
    note: str = ""
    weight: float = 1.0


class RecallBody(BaseModel):
    """服务端统一召回：客户端只给一句话（或空串走开场包），拿回可直接注入的文本。"""

    text: str = ""
    mode: str = "turn"          # turn | open
    limit: int = 2
    min_sim: float = 0.45
    k: int = 10
    client: str = ""            # 调用方自报身份（dsh/magpie/…），空则用请求头推断


class ShortItem(BaseModel):
    """短记忆流水的一条：谁、在哪个入口、说了什么。"""

    content: str
    role: str = "user"          # user | assistant | system | digest
    client: str = ""            # doubao | workbuddy | dsh | qq
    talker: str = ""            # 这段对话属于谁：QQ 号；豆包/电脑端写 owner
    session_id: str = ""
    seg: str = ""
    ts: str = ""
    meta: dict[str, Any] | None = None
    # 2026-11-30 三级分层：这条属于哪个项目（记忆库/AI图库/工具箱…）。
    # 传了就用传的；不传才按 session_id 查 short_proj_map。
    proj: str = ""


class ShortWriteBody(BaseModel):
    items: list[ShortItem] = []
    client: str = ""            # 整批默认来源：items 里没写 client 的用这个
    talker: str = ""            # 整批默认对象：items 里没写 talker 的用这个
    proj: str = ""              # 整批默认项目：items 里没写 proj 的用这个
    # 2026-11-30 补：整批默认会话号。原来 body 顶层根本没有这个字段，
    # 调用方按文档传了会被静默丢掉 → 条目进库时 session_id 为空 → 项目查不到。
    # （本轮探针实测：顶层传 38456953010700290，落库 session=''，proj 空。）
    session_id: str = ""
    # 2026-11-29：默认改成与 store.SHORT_TTL_HOURS 一致（一年）。原来是 72，
    # 导致所有不显式传 timeout_hours 的入口（QQ、persona、采集器）都只留三天。
    timeout_hours: float = SHORT_TTL_HOURS
    # 2026-12-05 W3：回灌历史时必须开这个。去重窗是 policy.sim.short_dedup_minutes（10 分钟）
    # 且以条目 ts 为准，带原 ts 补老话等于完全没有去重，会整批重复进白板。
    dedupe: str = ""            # "" 默认（10 分钟窗）| "full" 跨整个保留期按内容精确去重


class ShortRestoreBody(BaseModel):
    """把一条原话归档捞回来（2026-11-27 记忆分层阶段一）。

    to=short 回白板重放（默认）；to=inbox 送待审筐等人拍板。
    """
    id: int
    to: str = "short"
    # 同上：捞回白板也按一年算
    timeout_hours: float = SHORT_TTL_HOURS


class ShortTriageBody(BaseModel):
    """白板分诊（2026-11-29「待审池模型定」）：规则 + 模型判定，留下的进 inbox 待审。

    apply=false 试跑只报数（不动 inbox、不打 triage_at）。
    ids 给了就按 id 判（忽略到期窗口，采集器每轮把扫过的 short_id 汇总送来，store 侧封顶 200）；
    不给就照旧挑 lead_hours 内到期的。"""
    apply: bool = False
    ids: list[int] | None = None
    limit: int = 40


class PlanAdd(BaseModel):
    """日程簿（2026-11-27）：定下来的事单独记。"""
    day: str
    item: str
    time_text: str = ""
    place: str = ""
    talker: str = ""
    source: str = ""
    note: str = ""
    status: str = "planned"


class PlanSet(BaseModel):
    status: str | None = None
    day: str | None = None
    time_text: str | None = None
    item: str | None = None
    place: str | None = None
    note: str | None = None


class ResolveBody(BaseModel):
    action: str = "keep_old"    # keep_old | accept_new | dismiss
    by: str = ""


class ProfileBody(BaseModel):
    """事实层写入（P1-B）：一条 subject/attr/value。"""

    subject: str
    attr: str
    value: str
    unit: str = ""
    valid_from: str = ""
    source_id: str = ""
    confidence: float = 0.8


class ProfileBulkBody(BaseModel):
    items: list[ProfileBody]


class IngestBody(BaseModel):
    """长文档摄取（P1-C）：父摘要 + 240~400 字段落，幂等。"""

    text: str
    title: str = ""
    scope: str = "default"
    source: str = "ingest"
    force: bool = False


class ModelTestBody(BaseModel):
    """只测连通，不保存。base 允许带 /v1，也允许直接贴完整端点。"""

    base: str
    model: str
    key: str | None = None
    timeout_s: float = 20.0


class ModelSaveBody(BaseModel):
    """保存语言模型。key 缺省=不动原密钥；传 ""=清空。"""

    base: str
    model: str
    key: str | None = None
    note: str = ""


class ModelEmbedBody(BaseModel):
    """换向量模型。dir 为空时配合 backend=hash 做降级演练（仅测试用）。

    backend=http 时读 base/key/model，并强制要求 consent="同意外发"。
    """

    dir: str = ""
    backend: str = "onnx"
    dim: int | None = None
    confirm: str = ""
    base: str = ""
    key: str | None = None
    model: str = ""
    consent: str = ""
