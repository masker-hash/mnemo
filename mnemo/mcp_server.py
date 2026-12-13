"""MCP 服务端（跨程序接入的核心）。

为什么选 MCP：跨程序 + 跨平台最省事的公共协议。Claude Desktop / Cursor / Windsurf /
Continue / 各类 Agent 都支持 MCP；一个工具定义就能被所有客户端复用，不必为每个
IDE 写一套适配。同时保留 REST，给脚本、手机端、别的语言留一条最普通的 HTTP 路。

传输：
- stdio（`python -m mnemo.cli mcp`）：供本机客户端直接拉起，零网络配置；
- streamable HTTP（POST /mcp）：供局域网 / Tailscale 里的客户端连 NAS，单端点
  JSON-RPC，`initialize` + `tools/list` + `tools/call` 全支持。
"""
from __future__ import annotations

import datetime
import json
import logging
import sys
from typing import Any

# 版本号从唯一真源派生（2026-12-12：这处原本硬编码 0.0.1，是"三处一致"外面漏掉的第四处，
# MCP 客户端 initialize 时看到的版本一直停在首发号）。version 模块只含常量、无依赖，
# 单独 import 不会把包上下文拖进来；真被当脚本直接跑时兜底 unknown，不写第二个号。
try:
    from .version import VERSION as _VERSION
except ImportError:  # pragma: no cover - 仅"python mnemo/mcp_server.py"这种脱离包的跑法
    _VERSION = "unknown"

log = logging.getLogger("mnemo.mcp")

# 白板「按问句捞原话」这条腿的窗口（2026-11-29 加的，2026-12-13 对齐到实际保留期）。
# 与 store.SHORT_TTL_HOURS 对齐：保留期是主人原话半年（4380 小时），窗口不能还卡在 72 小时，
# 否则用户问"上周我提过那个"照样捞不到；也没必要比保留期更长——比 TTL 长的部分库里根本没有。
# 这里不 import store 的常量，是因为 mcp_server
# 也要能被独立当脚本拉起，避免包上下文的耦合。
BOARD_HOT_HOURS = 4380.0

SERVER_INFO = {"name": "mnemo", "version": _VERSION}
PROTOCOL_VERSION = "2025-06-18"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_write",
        "description": "写入一条长期记忆。自动去重、自动建关联边、自动评估重要性（0~1 或 1~5 均可）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要记住的内容，自然语言即可"},
                "kind": {"type": "string", "enum": ["fact", "preference", "rule", "identity", "procedure", "insight", "doc", "event"]},
                "scope": {"type": "string", "description": (
                    "工作区/项目隔离标识，默认 default。填 owner 表示「关于主人本人的事」，"
                    "范围是两类：一是人（身份、身体、家人、账号、习惯与偏好、做事方式、边界——"
                    "包括「他确实没有这个」这类否证），二是家当（他持有的设备、软件、网络、"
                    "做出来的东西、住的房子）。owner 区不衰减、不降冷、不进容量淘汰，恒保留分 1.0，"
                    "所以只在「这条以后任何场景都还用得上」时才填；一次性任务、临时上下文、"
                    "别人家的事不要填 owner。")},
                "title": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "source": {"type": "string", "description": "来源程序，如 claude-code / cursor / dsh / qqbot"},
                "importance": {"type": "number", "description": "0~1 或 1~5；越大越不容易被遗忘"},
                "pinned": {"type": "boolean", "description": "钉住（永不遗忘）"},
                "raw": {"type": "string", "description": "主人说这句话的原始措辞（照抄，不要改写）。有就一定要传：服务端拿它做向量与字面索引材料，检索时按主人自己的用词去对，比提炼稿准得多。不传则退回 content。"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_recall",
        "description": "【默认优先用这个检索】按本轮用户原话取记忆，服务端已做好取句、混合检索、阈值过滤和渲染，"
        "只回一小段可直接注入上下文的文本 + trace_id + 命中列表。比 memory_search 省 token，"
        "而且会把本次召回记进 recall_trace —— 之后要说某条有用/没用时，memory_feedback 的 id 才在护栏允许的集合里。"
        "mode=open 用于新会话开场取铁律与近期状态，mode=turn 用于每轮取相关记忆。"
        "每次调用都会顺手把这句用户原话记进白板（双通，别的入口才看得到），"
        "返回值里的 board 字段分几段：第一段是按这句问话从白板全部保留期里捞出的原话，"
        "其后是其他端的发言、最近 72 小时与最近 12 小时（含助手回复）的流水；"
        "每行行首标了来源端与会话短号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "本轮用户说的话，或你要回答的主题，自然语言即可"},
                "mode": {"type": "string", "enum": ["turn", "open"], "default": "turn", "description": "turn=按话题取；open=开场包（铁律+高重要度+最近写入）"},
                "limit": {"type": "integer", "default": 3, "description": "注入条数，服务端硬上限 8"},
                "client": {"type": "string", "description": "调用方身份，如 doubao-workbench / dsh-pc，便于追溯来源；也决定白板里这条记在谁名下"},
                "session": {"type": "string", "description": "当前会话号（客户端自己的会话 ID）。传了就按真实会话落白板，不传则按 入口+日期 造段号；跨会话读不受影响，只影响归属与来源标注"},
                "no_board": {"type": "boolean", "default": False, "description": "true 则不附带白板流水；只在批量脚本、跑分取结构化结果时需要"},
                "no_board_write": {"type": "boolean", "default": False, "description": "true 则这句原话不写进白板；只在跑分、自检、幂等重放时需要"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "memory_search",
        "description": "混合检索：向量 + 全文 + 时近 + 重要 + 图上扩散，RRF 融合，返回带溯源的结果。"
        "结果里另有一个 raw_echo 字段：从白板原话里按问句捞出的最贴近的几句（不改名次，只作旁证）；"
        "用户问『我原话怎么说的』『我当时提的那事』时，raw_echo 比 results 更接近答案。"
        "需要精确控制 scope/kinds 或要拿结构化结果时用；单纯取上下文请优先 memory_recall。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "default": 8},
                "scope": {"type": "string"},
                "kinds": {"type": "array", "items": {"type": "string"}},
                "include_archived": {"type": "boolean", "default": False},
                "mode": {"type": "string", "enum": ["hybrid", "vector", "keyword"], "default": "hybrid"},
                "full": {"type": "boolean", "default": False, "description": "true 返回完整正文；默认只返回每条前 300 字，需要全文再调 memory_get"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_associate",
        "description": "联想：从一个记忆出发沿关系图扩散，返回邻居与路径。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "hops": {"type": "integer", "default": 1}, "limit": {"type": "integer", "default": 20}},
            "required": ["id"],
        },
    },
    {
        "name": "memory_feedback",
        "description": "给真正被注入过的记忆打分（useful/useless），驱动重要性与策略自调。"
        "护栏：必须传 evidence（用户原话片段）；只接受这次对话真切召回过的 id"
        "（首选把 memory_recall 返回的 trace_id 原样回传，最准；不传则退回最近 30 分钟"
        "、本 client 的召回窗口）；同一 id 24 小时内只计一次。"
        "只有用户明确表示这条有用/正确/正是他要找的时候才调用，不要凭自己的判断打分。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "verdict": {"type": "string", "enum": ["useful", "useless"], "default": "useful"},
                "evidence": {
                    "type": "string",
                    "description": "用户原话片段，证明是他本人确认的（例如「对，就是这个」）。少于 4 个字会被拒绝。",
                },
                "note": {"type": "string", "description": "补充说明，可留空。"},
                "trace_id": {
                    "type": "string",
                    "description": "可选，最准。把 memory_recall 返回的 trace_id 原样填上，护栏只校验那一次召回的条目。",
                },
                "client": {
                    "type": "string",
                    "description": "可选。没传 trace_id 时用来做隔离，只认本客户端最近 30 分钟内的召回。",
                },
            },
            "required": ["id", "evidence"],
        },
    },
    # 2026-12-13（0.6.57）：压缩之后接现场用。不给 seq 就回一块 ≤2KB 的状态块；
    # 给了 block_id + seq 就回那一条原文（单次 ≤2KB，超了给 next_offset 续页）。
    {
        "name": "memory_resume",
        "description": "【上下文被压缩之后用这个接上】不带参数：返回一块不超过 2KB 的「状态块」"
        "（当前的铁律/决策、近一天的新结论、白板最后一句主人原话、还有几件没收的事），"
        "块里每行是一个 #seq 指针。带 block_id + seq：把那一行对应的原文取回来，"
        "单次最多 2KB，长了会给 next_offset，按需续取——别一次要全文，"
        "一条两万字的记忆倒进上下文比不知道它更糟。"
        "带 id（记忆 id，来自被拦下的那一行或 gated 的搜索结果）+ offset：按记忆 id 续取，"
        "指针永久有效，隔天回来也能接上。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "block_id": {"type": "string", "description": "状态块 id；不传就新建一块"},
                "seq": {"type": "integer", "description": "块内的 #序号，从 1 开始"},
                "id": {"type": "string", "description": "记忆 id；给了它就按 id 取，不用 block_id/seq"},
                "offset": {"type": "integer", "description": "续页偏移，取上一次返回的 next_offset"},
                "budget": {"type": "integer", "description": "新建块时的字节预算，默认 2048"},
            },
        },
    },
    # 2026-12-07 T-303：以下 8 个工具从模型侧退役，只留 HTTP：
    #   short_add / short_read（短期白板，persona 走 HTTP 用）、memory_get（recall 已覆盖）、
    #   memory_forget / memory_gc / memory_grow（维护面，交给定时任务，别让模型随手删）、
    #   memory_list / memory_stats（只读巡检，走 HTTP）。
    # 依据：近 30 天 MCP 客户端总共个位数调用，inject 才是主路；少一个能删记忆的入口更安全。
]


_CLIENT_LABEL = {
    "doubao": "豆包", "qq": "QQ", "dsh": "DSH", "qianwen": "千问",
    "workbuddy": "WorkBuddy", "trae": "TRAE", "persona": "人格",
    "autoclaw": "AutoClaw", "digest": "摘要",
    "doubao-workbench": "工作台", "mcp": "MCP", "recall-para": "分段召回",
}


def _beijing(ts: Any) -> str:
    """服务端存裸 UTC（形如 2026-11-28T08:53:00Z），注入前换成北京时间，否则对不上用户说的『刚才』。"""
    raw = str(ts or "").strip().replace("Z", "+00:00")
    if not raw:
        return ""
    try:
        d = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return raw[:16].replace("T", " ")
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    d = d.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
    return d.strftime("%m-%d %H:%M")


def _sess_label(sid: Any, cli: str = "") -> str:
    """会话短标（2026-12-12）：让读白板的人知道这句来自哪个入口的哪次对话。

    原来只标入口（豆包/QQ/DSH），同一端连开三个会话时三段的发言混在一行里，
    读的人以为是一段连续对话——12-04「自己十秒前的操作被当成别的会话」就有这个成分。
    纯数字会话号取后 5 位；MCP 的 mcp-<入口>-<yyyymmdd> 段号缩成「入口·月日」，
    入口和行首标签本来就相同时只留月日，避免出现「DSHdsh·1212」这种叠字。
    """
    s = str(sid or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return "#" + s[-5:]
    _c = str(cli or "").strip().lower().replace("_", "-")
    low = s.lower()
    if low.startswith("mcp-"):
        parts = s.split("-")
        tail = parts[-1] if len(parts) > 2 and parts[-1].isdigit() and len(parts[-1]) == 8 else ""
        # 入口名可能自带连字符（doubao-workbench / dsh-pc），取中间整段，不能只拿 parts[1]
        name = "-".join(parts[1:-1]) if tail else "-".join(parts[1:])
        if name and name.lower().replace("_", "-") == _c:
            return ("#" + tail[4:]) if tail else ""
        if name and tail:
            return name + "·" + tail[4:]
        return name
    if _c and low == _c:
        return ""
    if len(s) <= 14:
        return s
    return s[:6] + "…" + s[-4:]


def _board_text(store, limit: int = 24, hours: float = 72.0, per: int = 60, cap: int = 4500,
                items: list | None = None, query: str = "",
                hot_hours: float = BOARD_HOT_HOURS,
                me_client: str = "", me_session: str = "") -> str:
    """把白板流水渲染成一小段可直接读的文本。

    为什么挂在 memory_recall 上（2026-11-28）：所有 MCP 客户端拿到的说明书里只说
    『检索优先用 memory_recall』，模型就只查长期库、从不调 short_read，
    于是『刚说的话』永远看不到。光改说明书靠模型自觉不够，这里直接把流水随召回结果一起返回。

    2026-11-28 19:03 第一次修：加"按问句再捞一次"，命中项单独成段排最前。

    2026-11-28 19:20 第二次修（主人第三次说"白板太小"，前两次都没改到点子上）：
      原来 limit=8 是"最近 8 条"，一天五百多条流水，8 条只覆盖二十来分钟；
      而且取回的多数是助手的长回复，主人自己说的话反倒被挤出去。
      现在改成三条腿：
        1. 按问句搜到的原话（最优先，可能就是答案）
        2. 72 小时内【主人说过的所有话】，从新到旧 —— 这才是白板的真价值
        3. 最近一小时的对话（含助手回复），补上下文
      cap 1200→3000、单条 100→60 字：用条数换字数，覆盖时间从二十来分钟拉到一整天。

    2026-12-12 第三次修（"每条会话都读到，让他们知道发了什么"）：
      三条腿读的一直是全局 owner 流水、不按会话过滤，所以跨端本来就能读到；
      真正缺的是三样：
        1. 每行只有入口名，看不出是哪次会话 -> 行首补会话短标（豆包#42146）。
        2. 助手回复腿只有最近 1 小时，别的会话里我答过什么，一小时后谁也看不到 -> 放到 12 小时。
        3. 别的入口说的话埋在同一段里不明显 -> 单列一段「其他端最近说过的话」。
    """
    q = str(query or "").strip()
    hot: list = []
    mine: list = []
    near: list = []
    if items is not None:
        near = list(items)
    else:
        if len(q) >= 2:
            try:
                # 2026-11-29：这条腿的窗口跟着白板保留期走（一年），不是 72 小时。
                # 下面两条腿仍然是 72 小时/1 小时——那是"最近在聊什么"，两回事。
                found = store.short_search(q, hours=hot_hours, limit=10)
                hot = (found.get("items") if isinstance(found, dict) else None) or []
            except Exception:
                log.exception("board: short_search failed")
        try:
            data = store.short_read(limit=400, since_hours=hours, role="user")
            mine = list((data.get("items") if isinstance(data, dict) else None) or [])
            mine.reverse()          # 正序拿到，反转成"从新到旧"，超出 cap 时先丢最老的
        except Exception:
            log.exception("board: short_read(user) failed")
        try:
            # 2026-12-12：1 小时 → 12 小时。别的会话里助手答过什么也要能被读到，
            # 否则换一个会话重问，前面已经答过的东西又从头推一遍。
            data = store.short_read(limit=40, since_hours=12.0)
            near = (data.get("items") if isinstance(data, dict) else None) or []
        except Exception:
            log.exception("board: short_read(near) failed")

    seen: set = set()

    def render(rows: list, width: int | None = None) -> list:
        out: list[str] = []
        w = int(width or per)
        for it in rows:
            rid = str(it.get("id"))
            if rid in seen:
                continue
            who = _CLIENT_LABEL.get(str(it.get("client") or ""), str(it.get("client") or "?"))
            sl = _sess_label(it.get("session_id"), str(it.get("client") or ""))
            if sl:
                who += sl if sl[:1] in ("#", "·") else "·" + sl
            role = it.get("role")
            role = "用户" if role == "user" else ("助手" if role == "assistant" else str(role or ""))
            body = " ".join(str(it.get("content") or "").split())
            if not body:
                continue
            if len(body) > w:
                body = body[: max(1, w - 1)] + "…"
            seen.add(rid)
            out.append("- %s %s·%s：%s" % (_beijing(it.get("ts")), who, role, body))
        return out

    # 近 12 小时给全文（60 字），更早的压缩成骨架（22 字）——
    # 这样 72 小时里主人说的话都能留下一句，而不是被最近几小时挤光。
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mine_recent = [x for x in mine if str(x.get("ts") or "") >= cut]
    mine_old = [x for x in mine if str(x.get("ts") or "") < cut][:80]

    parts: list[str] = []
    hot_lines = render(hot)
    if hot_lines:
        parts.append("[mnemo 白板｜和这句问话直接相关的原话（跨全部保留期捞的，最优先，可能就是用户要的答案）]")
        parts.extend(hot_lines)
    # 2026-12-12：别的入口（QQ / DSH / 工作台…）最近说过什么，单列一段放前面。
    # 它们本来就在 mine 里，但和本端的话混成一排，模型容易整段当"本会话上下文"略过。
    if me_client:
        others = [x for x in mine if str(x.get("client") or "") != me_client][:8]
        other_lines = render(others)
        if other_lines:
            parts.append("[mnemo 白板｜其他端最近说过的话（跨会话可见，这边答过的事别当没发生）]")
            parts.extend(other_lines)
    recent_lines = render(mine_recent)
    if recent_lines:
        parts.append("[mnemo 白板｜主人 12 小时内说过的话（各端混排，行首标了来源会话），从新到旧]")
        parts.extend(recent_lines)
    old_lines = render(mine_old, width=22)
    if old_lines:
        parts.append("[mnemo 白板｜主人 12～72 小时前说过的话（压缩版，只留一句骨架）]")
        parts.extend(old_lines)
    near_lines = render(near, width=40)
    if near_lines:
        parts.append("[mnemo 白板｜最近 12 小时各端的对话（含助手回复），补上下文]")
        parts.extend(near_lines)
    if not parts:
        return ""

    # 超长时从"最近的、非命中的"开始丢：命中的原话和最新的几句一定保住。
    # （2026-11-28 踩过：从末尾截，正好把用户刚说的那句截掉，白板等于没给。）
    text = "\n".join(parts)
    if len(text) <= cap:
        return text
    kept: list[str] = []
    budget = cap
    for line in parts:
        if line.startswith("["):
            if len(line) + 1 <= budget:
                kept.append(line)
                budget -= len(line) + 1
            continue
        if len(line) + 1 > budget:
            break
        kept.append(line)
        budget -= len(line) + 1
    return "\n".join(kept) if kept else parts[0]


_AUTO_WRITE_SKIP = ("probe", "test", "score", "ruler", "bench", "eval")

# 握手时客户端自报的名字（TRAE / WorkBuddy / dsh …）。工具调用里没显式传 client 就用它，
# 否则所有入口在白板里都记成 "mcp"，分不清是谁说的，也没法把跑分脚本排除掉。
_PEER: dict = {"name": ""}


def _cli_name(args: dict) -> str:
    return str(args.get("client") or _PEER.get("name") or "mcp")[:40]


def _auto_board_write(store, text: str, client: str, mode: str = "turn",
                      session: str = "") -> None:
    """把本轮用户原话自动记进白板——双通兜底。

    为什么写在服务端（2026-11-28）：TRAE / WorkBuddy 这类第三方客户端只有 MCP 一条路，
    说明书里写"每轮用 short_add 记一条"，但模型不一定会照做。而它们每轮都会调 memory_recall，
    参数 text 就是用户的原话——在这里顺手落一条，写入就完全不依赖模型自觉了。
    去重交给短区自身（同入口同角色同内容 10 分钟内只留一条），重复调用不会堆垃圾。
    记不到助手回复（服务端不知道说了什么），但用户原话才是"别的入口要知道的事"。

    2026-11-30（项目归属）：原来这条路径不写 session_id，落库后一律是空串，
    于是 dsh / workbuddy 的白板条目永远归不到项目，谁也补不出来——不是漏标，是没线索。
    MCP 协议本身不带"用户会话号"（客户端一个进程可能连开几个项目），这里先给一个
    稳定的段号 mcp-{入口}-{日期}：同一天同一个入口的对话归成一段，可以整段登记项目。
    """
    if mode == "open":
        return
    body = " ".join(str(text or "").split())
    if len(body) < 4:
        return
    cli = str(client or "mcp")[:40]
    low = cli.lower().replace("_", "-")
    # 2026-12-05（W1-#099）：原来用子串判定，主人的 doubao-workbench 含 "bench"
    # 被误当跑分脚本，每轮原话全被跳过（白板里 client='doubao-workbench' 一条都没有）。
    # 改为只看名字首段：probe / bench-xx / ruler63 仍排除，doubao-workbench 首段是 doubao，放行。
    if low.split("-")[0] in _AUTO_WRITE_SKIP:
        return
    # 2026-12-12：调用方报了真实会话号就用它，报不了才退回按日期造段号。
    # 理由：同一轮对话在 MCP 侧和白板侧原来各记一段（mcp-cli-日期 vs 真实会话号），
    # 查某个会话时只看真实号，会缺掉最开始那一问。
    seg_key = str(session or "").strip()[:80] or (
        "mcp-%s-%s" % (cli, datetime.datetime.now().strftime("%Y%m%d")))
    try:
        store.short_add(
            [{"content": body[:400], "role": "user", "client": cli,
              "talker": "owner", "session_id": seg_key}],
            timeout_hours=72.0,
        )
    except Exception:
        log.exception("auto board write failed")


_SRC_BAD = set("。！？；，、：（）「」『』《》\n\r\t")


def _clean_src(v: Any, fallback: str = "mcp") -> str:
    """T-252：端名合法性。超过 24 字或带句读的一律不是端名，回退到兜底名。"""
    s = " ".join(str(v or "").split())
    if not s or len(s) > 24 or any(ch in _SRC_BAD for ch in s):
        return fallback
    return s


def call_tool(store, name: str, args: dict[str, Any]) -> Any:
    if name == "memory_write":
        _meta: dict[str, Any] = {}
        # 2026-11-29（原话通道）：raw 是主人自己说的话，服务端优先拿它做索引材料
        if str(args.get("raw") or "").strip():
            _meta["raw"] = str(args["raw"]).strip()
            _meta["raw_src"] = "caller"
        res = store.remember(
            args["content"],
            kind=args.get("kind"),
            scope=args.get("scope", "default"),
            title=args.get("title", ""),
            tags=args.get("tags") or [],
            source=_clean_src(args.get("source", "mcp")),
            importance=args.get("importance"),
            pinned=bool(args.get("pinned", False)),
            meta=_meta or None,
        )
        # 长文提醒（2026-11-25）：非文档类超过 2000 字基本是"一堆事堆成一条"，提示拆分
        if isinstance(res, dict) and (args.get("kind") or "") not in ("doc", "doc_chunk") \
                and len(args.get("content") or "") > 2000:
            res["warn"] = "too-long: 正文超过 2000 字。一条只写一件事，长文会稀释向量、检索对不上"
        return res
    if name == "memory_recall":
        _cli = _cli_name(args)
        # 先写再读：让 board 的最后一条就是用户刚说的这句，模型一眼对上号。
        if not bool(args.get("no_board_write", False)):
            _auto_board_write(store, args.get("text", ""), _cli,
                              str(args.get("mode", "turn")), str(args.get("session") or ""))
        res = store.recall(
            args.get("text", ""),
            mode=args.get("mode", "turn"),
            client=_cli,
            limit=max(1, min(int(args.get("limit", 3)), 8)),
        )
        # 白板随召回一起返回（2026-11-28）：不指望客户端模型自觉再调一次 short_read。
        # 传 no_board=true 可关掉（批量跑分、脚本取结构化结果时用）。
        if not bool(args.get("no_board", False)):
            board = _board_text(store, query=str(args.get("text", "") or ""),
                                me_client=_cli, me_session=str(args.get("session") or ""))
            if board:
                res["board"] = board
                # 关键：白板必须拼进 text 本体。实测（2026-11-28 19:01 DSH）模型只读 text
                # 这段渲染好的话，board 单独摆一个字段它当没看见，照样回答"记忆库里没有"。
                res["text"] = board + "\n\n" + (res.get("text") or "")
                res["board_hint"] = (
                    "上面 board 段第一行是「和这句问话直接相关的原话」，是从白板全部保留期里捞的，"
                    "用户问『刚才/上次/新装的那个/我提过的那事』时先看它；"
                    "其后几段是最近 72 小时、其他端的发言、以及最近 12 小时含助手回复的流水；"
                    "每行行首标了来源端和会话（如 豆包#42146），同一件事别按不同会话重复回答。"
                )
        return res
    if name == "memory_search":
        if not (args.get("query") or "").strip():      # 2026-11-25：漏参不再抛 KeyError（日志里记成 ERROR 很难看）
            return {"query": "", "results": [], "error": "query 必填：要搜什么"}
        res = store.search(
            args["query"],
            trace=True,
            client=_cli_name(args),
            k=int(args.get("k", 8)),
            scope=args.get("scope"),
            kinds=args.get("kinds"),
            include_archived=bool(args.get("include_archived", False)),
            mode=args.get("mode", "hybrid"),
            # 2026-12-04：外部客户端（Claude Desktop / Cursor / DSH）问「我多重」「点读笔哪款」
            # 这类档案问题，此前只能拿到画像那段长文，精确值躺在 profile 表里出不来。
            # store.search 内部只在未限定 scope 时生效，所以传 scope 的调用行为不变。
            with_profile=True,
        )
        # 默认瘦身：只给每条前 300 字。长聚合正文动辄数千字，整包回传给客户端
        # 会让部分客户端的工具结果展示层解析失败，也白烧 token。
        if not bool(args.get("full", False)):
            for hit in res.get("results", []):
                content = hit.get("content") or ""
                if len(content) > 300:
                    hit["content"] = content[:300] + "…"
                    hit["truncated"] = True
            res["hint"] = "content 默认截断到 300 字；要全文用 memory_resume(id=..., offset=0)"
        else:
            # 2026-12-13（0.6.58，抄 context-mode 的 16 KB 闸）：要全文时也逐条过闸，
            # 单条超过 ctx.gate_bytes 只给开头 + 指针。整包几千字×8 条倒进窗口，
            # 比拿不到更糟——模型读不完还想接着读。
            from . import ctxgate as _ctxgate
            _n = _ctxgate.apply_all(store, res.get("results") or [])
            if _n:
                res["gated"] = _n
                res["hint"] = ("有 %d 条正文超过 %d KB，只给了开头；"
                               "剩下的用 memory_resume(id=..., offset=next_offset) 按需续取"
                               % (_n, _ctxgate.cfg(store)["gate_bytes"] // 1024))
        return res
    if name == "short_add":
        items = args.get("items") or []
        cli = str(args.get("client") or "")
        tk = str(args.get("talker") or "")
        for it in items:
            if cli and not it.get("client"):
                it["client"] = cli
            if tk and not it.get("talker"):
                it["talker"] = tk
        return store.short_add(items, timeout_hours=float(args.get("timeout_hours", 72.0) or 72.0))
    if name == "short_read":
        res = store.short_read(
            limit=int(args.get("limit", 200) or 200),
            since_hours=args.get("since_hours"),
            client=args.get("client"),
            talker=args.get("talker"),
        )
        # 除了结构化 items，再给一份「人话版」text：模型常常只读文本字段，
        # 拿到 json 数组反而不去看（2026-11-28 19:01 DSH 就是这么漏掉 QQ 原话的）。
        # 只渲染最新 20 条，避免 200 条全铺开。
        recent = (res.get("items") or [])[-20:]
        if recent:
            res["text"] = _board_text(store, items=recent, cap=2000)
            res["hint"] = "text 是最近 20 条的人话版；items 是完整结构化数据"
        return res
    if name == "memory_get":
        # 2026-12-13（0.6.58）：取全文也要过 16 KB 闸。以前这里整段回传，
        # 一条两万字的画像卡/长文分块倒进窗口，模型读不完，下一轮还要再读一遍。
        res = store.get(args["id"]) or {"error": "not found"}
        from . import ctxgate as _ctxgate
        if _ctxgate.apply(store, res):
            res["hint"] = "正文过长，只给了开头；用 memory_resume(id=..., offset=next_offset) 续取"
        return res
    if name == "memory_associate":
        return store.associate(args["id"], hops=int(args.get("hops", 1)), limit=int(args.get("limit", 20)))
    if name == "memory_feedback":
        return store.feedback_guarded(
            args["id"],
            args.get("verdict", "useful"),
            evidence=args.get("evidence", ""),
            note=args.get("note", ""),
            trace_id=args.get("trace_id", ""),
            client=args.get("client", ""),
        )
    if name == "memory_forget":
        return store.forget(args["id"], hard=bool(args.get("hard", False)), reason="mcp")
    if name == "memory_list":
        return store.list_memories(
            scope=args.get("scope"), kind=args.get("kind"), state=args.get("state", "active"),
            limit=int(args.get("limit", 30)), offset=int(args.get("offset", 0)),
        )
    if name == "memory_grow":
        return store.grow(reason=args.get("reason", "mcp"))
    if name == "memory_gc":
        return store.gc(apply=bool(args.get("apply", True)))
    if name == "memory_stats":
        return store.stats()
    if name == "memory_resume":
        from . import resume as _resume
        # 2026-12-13（0.6.58）：给 id 就直接按记忆 id 取——这是 16 KB 闸门给的指针形态，
        # 不依赖进程内存里的块，隔天回来也还能续上。
        if str(args.get("id") or "").strip():
            try:
                return _resume.fetch_by_id(store, str(args["id"]).strip(),
                                           offset=int(args.get("offset") or 0))
            except KeyError as e:
                return {"error": str(e).strip("'\"")}
        block_id = str(args.get("block_id") or "").strip()
        if not block_id:
            return _resume.build_block(store, budget=args.get("budget"))
        try:
            return _resume.fetch_row(store, block_id, int(args.get("seq") or 1),
                                     offset=int(args.get("offset") or 0))
        except KeyError as e:
            return {"error": str(e).strip("'\"")}
    raise ValueError(f"unknown tool: {name}")


def handle_rpc(store, payload: dict[str, Any]) -> dict[str, Any] | None:
    """处理一条 JSON-RPC 消息。通知类（无 id）返回 None。"""
    if not isinstance(payload, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        peer = str((params.get("clientInfo") or {}).get("name") or "").strip()
        if peer:
            _PEER["name"] = peer
        return ok(
            {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                "serverInfo": SERVER_INFO,
                "instructions": "mnemo 自托管记忆库，分两层：白板（短期流水，存各入口最近的原始对话，主人原话留半年、助手回复留 15 天）+ 长期库（提炼过的事实与做法）。"
                "用户问『刚才』『上次』『上午』『新装的那个』『今天聊的』这类回顾性问题时，必须先调 short_read 读白板，再调 memory_recall 查长期库，两步都要跑："
                "刚发生的事只在白板里，长期库是提炼后的结论、每小时才落一次地，只查长期库一定答不上来，会说『不知道』。"
                "每轮结束用 short_add 把这一轮的原话记进白板，下一个入口才看得到。"
                "写入纪律（2026-11-28）：memory_write 只写主人需要长期知道的——约束/铁律、主人拍板、稳定事实、教训坑；"
                "上线/部署/改了什么这类操作过程不要写长期库（写入闸会转待审），过程细节用 short_add 写白板就够了。"
                "其余检索优先用 memory_recall（省 token 且会记 trace）；"
                "需要按 scope/kinds 精确筛或拿结构化结果时再用 memory_search；需要完整正文用 memory_get"
                "（2026-12-13 起单条超过 16 KB 只给开头，余下用 memory_resume(id=..., offset=next_offset) 续取）。"
                # 2026-12-06（T-250）：外部端（CodeBuddy/WorkBuddy/MiniMax 这类）常见毛病是
                # 不调工具、凭对话上下文硬答，看着像查过其实没查。这里把话说死。
                "【硬规矩】凡涉及主人的个人事实——身份、健康、体重、家人、习惯、项目、联系人、偏好——"
                "必须真的调用工具查过再答，不许凭上下文猜；查了没有就直说没查到，不要编一个像样的答案。"
                "本段说明请原样并入你的系统提示；如果你的客户端不支持自定义指令，就在每次新会话开头先调一次 "
                "memory_recall(mode=open) 取铁律与近期状态。"
                "写入长期用 memory_write。只有当用户明确确认某条记忆有用/正是他要找的，才用 memory_feedback 标 useful；"
                "evidence 必填，填用户原话片段；id 必须是 memory_recall 本次返回过的。不要凭自己的判断打分。",
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            result = call_tool(store, name, args)
            return ok({"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "isError": False})
        except Exception as exc:
            log.exception("tool %s failed", name)
            return ok({"content": [{"type": "text", "text": f"error: {exc}"}], "isError": True})
    if method == "resources/list":
        return ok({"resources": []})
    if method == "prompts/list":
        return ok({"prompts": []})
    return err(-32601, f"method not found: {method}")


def serve_stdio(store) -> None:
    """stdio 传输：一行一条 JSON-RPC。客户端（Claude Desktop 等）直接拉起本进程。"""
    log.info("mnemo MCP stdio ready")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc(store, payload)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
