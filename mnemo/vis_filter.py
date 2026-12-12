"""隐私三档过滤（主口 7788 版，2026-11-27）。

与只读门 /ro/mcp_ro.py 同一套规则，差别在于：
  - 清单从 /data/vis/ 读（主容器能看到，ro 目录看不到）
  - 除记忆条目外，还给日程簿（plan）做文本级打码

三档：
  sealed  整条不下发
  digest  去掉 raw 类原话字段，只留整理稿，并加 note
  open    原样下发

未分档（新写入、还没算到）一律按 digest 处理：宁可少给原话。

**五个词别混（2026-12-11 补，这是最容易读岔的一处）**

| 词 | 属于哪根轴 | 取值 | 谁在读 |
| --- | --- | --- | --- |
| `scope`（条目字段） | **分区**：这条记忆属于哪个域 | `owner` / `persona` / `imprint` / `ops` | `storekit.PROTECTED_SCOPES`（只有 owner）、`_where` 的 SQL |
| `x-mnemo-vis`（请求头） | **调用方自报身份** | `owner`（主人）、`raw`（维护，需维护密钥） | `api.py:717` 放行逻辑 |
| `tags` 里的 `vis:` 前缀 | **分档**：这条对普通端能不能看全 | `open` / `digest` / `sealed` | 本文件（三档过滤） |
| `MNEMO_OWNER_CLIENTS` | **白名单**：哪些 client 头算主人 | 逗号分隔客户端名 | `api.py` / 本文件 |
| `MNEMO_CLIENT_IP_MAP` | **来源地址→端** | `ip=client` 每行一条 | `api.py` 认 `source` |

关系一句话：**分区决定"谁该看到"，分档决定"看到多少"，请求头只是"自称"，白名单负责校准自称。**
改权限逻辑时先确认自己在哪根轴上——历史上就是因为把 `x-mnemo-vis: owner` 的自报当成了授权，才收的口子
（见 api.py 2026-12-04 那段注释）。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time

# 可见性清单目录。
# 老写法是 `os.environ.get("MNEMO_VIS_DIR", "/data/vis")`：在 Linux/NAS 上没问题（容器里就是 /data/vis），
# 但在 Windows 上 `/data/vis` 会被解释成"当前盘符根的 \data\vis"，于是出现两个毛病：
#   1) 读到了机器上残留的同名目录（本次实测：F:\data\vis 里有 212 条真实 sealed 清单，新起的服务直接把它读走了）；
#   2) 写清单时悄悄写进盘符根，用户根本不知道数据在哪。
# 现在按平台分开：非 Windows 保持 /data/vis（不改变 NAS 行为），Windows 用 <数据目录>/vis，
# 数据目录跟 MNEMO_DATA_DIR 一致（默认 ./data），这样"库"和"清单"永远在同一处。
if os.environ.get("MNEMO_VIS_DIR"):
    DIR = os.environ["MNEMO_VIS_DIR"]
elif os.name == "nt":
    DIR = os.path.join(os.getenv("MNEMO_DATA_DIR") or os.path.join(os.getcwd(), "data"), "vis")
else:
    DIR = "/data/vis"
SEALED_FILE = os.path.join(DIR, "sealed_ids.txt")
DIGEST_FILE = os.path.join(DIR, "digest_ids.txt")
OPEN_FILE = os.path.join(DIR, "open_ids.txt")
OWNER_FILE = os.path.join(DIR, "owner_ids.txt")

RAW_KEYS = ("raw", "raw_text", "original", "text_raw")
ARR_KEYS = ("results", "items", "memories", "hits", "neighbors")

# 只认强特征，和 vis_classify.py 保持一致（宁可漏判也不大面积误伤）
STRONG = [
    (re.compile(r"(?:^|\D)1[3-9]\d{9}(?:\D|$)"), "手机号"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "身份证"),
    (re.compile(r"\d+\s*(?:栋|号楼)[^，。,\s]{0,10}|\d+\s*单元|单元\s*\d+|(?<!\d)\d{3,4}\s*室(?!\w)|\d+\s*号院"), "门牌"),
    (re.compile(r"病史|病历|处方|诊断结果|化验单|主治医生"), "病历处方"),
    (re.compile(r"密码[^。\n]{0,24}(?:mirror\.ps1|\.ps1|vault|~/|见\s*PC|见PC|已脱敏)"), "密码位置"),
]

_state = {"sealed": frozenset(), "digest": frozenset(), "open": frozenset(),
          "owner": frozenset(), "sig": None}
_lock = threading.Lock()

# 2026-12-04：运行时脱敏兜底。
# 起因：mem_cf40843ea9bd4af8（微信号条，vis:open）的 meta.raw 里留着改造前的
# 手机号明文，整条按 open 原样下发给了 persona；short_talk 的 raw_echo 里也有。
# 数据已经清过一遍，但只靠数据清理挡不住以后新写入的，所以下发时再打一道码。
# 只在「非 owner 下发」时生效，主人自己查手机号不受影响。
# 2026-12-05（T-1205-96b）：原来写成 1[3-9]\d{3}，整条正则要 13 位，
# 而手机号 11 位，于是「打码」从上线起一次都没生效，非主人端一直明文。
# 改成 1[3-9]\d（3 位）+ \d{4} + \d{4} = 11 位，打码成 135****9123。
PHONE_MASK = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
ID_MASK = re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)")
MASK_KEYS = ("content", "title", "summary", "body", "snippet", "content_norm")

# 2026-12-04：owner 分区（"人的事实"区）里已知的家人号码。
# 起因：42 条 owner 分区条目里有 38 条是 vis:open，会原样下发给任何端；
# 而这些号码散落在技术文档正文里（"查资料白名单 = 某QQ + 某QQ"），
# PHONE_MASK 只认 11 位手机号，9 位 QQ 号 / 11 位抖音号（3 开头）全都漏。
# 这里只打码**清单里点名的号**，不做形态猜测——零误伤，可维护。
# 2026-12-11（S16）：清单从代码挪到 data/known_pii.txt（一行一个号，# 注释）。
# 换人或换机器只改文件，不动代码——开源版也不会带着别人家的号码。
_PII_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())


def known_pii() -> tuple[str, ...]:
    path = os.path.join(os.getenv("MNEMO_DATA_DIR", "/data"), "known_pii.txt")
    global _PII_CACHE
    try:
        m = os.stat(path).st_mtime
    except OSError:
        return ()
    if _PII_CACHE[0] == m and _PII_CACHE[1]:
        return _PII_CACHE[1]
    nums = []
    try:
        for line in open(path, encoding="utf-8"):
            s = line.strip()
            if s and not s.startswith("#"):
                nums.append(s)
    except OSError:
        pass
    _PII_CACHE = (m, tuple(nums))
    return _PII_CACHE[1]


def mask_known_pii(s: str) -> str:
    """把清单里的号码打成前2+****+后2（1234567 → 12****67）。"""
    for n in known_pii():
        s = re.sub(r"(?<!\d)" + re.escape(n) + r"(?!\d)", n[:2] + "****" + n[-2:], s)
    return s


def mask_strong_text(s):
    """把手机号、身份证、已知家人号码打码成 135****9123 / 510********123 形态。
    非字符串原样返回。"""
    if not isinstance(s, str) or not s:
        return s
    s = PHONE_MASK.sub(r"\1****\2", s)
    s = ID_MASK.sub(r"\1********\2", s)
    s = mask_known_pii(s)
    return s


def mask_deep(v):
    """递归打码：dict 的值、list 的元素、字符串本身都走 mask_strong_text。

    2026-12-04：edges（邻居边）里每条都有 other_content / other_title，是邻条
    正文的副本。MASK_KEYS 只点名了条目自身的 content/title/snippet，ARR_KEYS 只
    遍历 results/items/memories/hits/neighbors，edges 两头都不沾 —— 于是
    陌生人 GET 一条 owner 区的记忆，条目正文打了码，可 edges 里邻条正文
    原样带出家人号码（实测 m5：14 处明文 1234567、2 处 555666777）。
    打码只能按值递归，不能只按固定键名列举，否则每加一种嵌套结构就漏一次。
    """
    if isinstance(v, str):
        return mask_strong_text(v)
    if isinstance(v, dict):
        return {k: mask_deep(x) for k, x in v.items()}
    if isinstance(v, list):
        return [mask_deep(x) for x in v]
    return v


def _read_ids(path: str) -> frozenset:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return frozenset(x.strip() for x in f if x.strip() and not x.startswith("#"))
    except Exception:
        return frozenset()


def _sig():
    out = []
    for p in (SEALED_FILE, DIGEST_FILE, OPEN_FILE, OWNER_FILE):
        try:
            out.append(os.stat(p).st_mtime_ns)
        except Exception:
            out.append(0)
    return tuple(out)


LEVEL_FILES = {"sealed": SEALED_FILE, "owner": OWNER_FILE, "digest": DIGEST_FILE}


def note_level(level: str, mid: str) -> bool:
    """把一条刚写入/刚改档的记忆记进对应清单文件。返回是否真的追加了。

    2026-12-11（修上线闸门被拦死的真因）：写口 intake.intake_tags() 会自动给记忆打
    `vis:<档位>` 标签，但**从来没有代码把新 id 追加进清单**。于是每写一条被自动封档的
    记忆，`tag_only_sealed` 就 +1、`/v1/stats` 的 `vis.ok` 变 false，而 `上线.ps1` 第 6 步
    把 `vis.ok` 当硬闸门 → 整个上线流程被一条无辜的笔记拦死。
    实测（2026-12-10 23:46）：一条工程笔记正文里有「逐题诊断结果」，命中 intake.MED_PAT
    的「诊断结果」被判成 sealed，上线当场回滚。

    为什么补清单而不是放宽闸门：清单是给人看的真相源（"哪些条被封了"），
    标签是机器真相；两边对齐了，`vis.ok` 才能继续当"有没有东西漏封"的有效信号。
    owner 不进 sealed 清单：`reload()` 里 owner 优先且会把 owner 从 sealed 剔掉，
    两个都写只会制造一条被剥掉的噪音。

    失败绝不抛给调用方：写口不能因为清单文件写不进去就写不进记忆。
    """
    path = LEVEL_FILES.get(level or "")
    if not path or not mid:
        return False
    with _lock:
        if mid in _read_ids(path):
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(mid + "\n")
            f.flush()
            os.fsync(f.fileno())
    return True


def reload() -> tuple[frozenset, frozenset, frozenset]:
    s = _sig()
    if s != _state["sig"]:
        with _lock:
            if s != _state["sig"]:
                owner = _read_ids(OWNER_FILE)
                # 2026-12-04：owner 清单优先，且必须先把 owner 从 sealed 里剔掉。
                # 实测事故：12-04 05:17 有一次批量分档把 owner 条目（我的手机号）
                # 同时写进了 sealed_ids.txt，而 strip_item 先判 sealed 就整条丢弃，
                # 结果 doubao-workbench 和显式 x-mnemo-vis: owner 都拿不到，方案 2
                # 当场失效。这里按「owner 不许出现在 sealed」自愈，并把剔除明细
                # 打进日志，方便抓那个写入方。
                raw_sealed = _read_ids(SEALED_FILE)
                overlap = raw_sealed & owner
                _state["sealed"] = raw_sealed - owner
                _state["digest"] = _read_ids(DIGEST_FILE)
                _state["open"] = _read_ids(OPEN_FILE)
                _state["owner"] = owner
                _state["sig"] = s
                print("[vis] ids loaded: sealed=%d digest=%d open=%d owner=%d%s"
                      % (len(_state["sealed"]), len(_state["digest"]),
                         len(_state["open"]), len(_state["owner"]),
                         ("  [warn] sealed∩owner 已剔除 %d 条: %s"
                          % (len(overlap), ",".join(sorted(overlap)))) if overlap else ""),
                      flush=True)
    return _state["sealed"], _state["digest"], _state["open"]


def active() -> bool:
    sealed, digest, open_ids = reload()
    return bool(sealed or digest or open_ids)


def _level_of(item: dict) -> str | None:
    """返回条目档位。固定优先级，不依赖 tags 数组顺序。

    2026-12-05（W1-#103）：原实现按 tags 顺序返回第一个命中，同一组标签换个
    顺序就换档——实测 open+sealed 判成 open、family+open 判成 open，导致
    「孩子生日」（family）与「印象·u11」（sealed）对外可见。改为固定优先级：
    owner > sealed > family > digest > open。
    owner 排在 sealed 之前是 #099 的既有决策（两者同时出现按 owner，否则主人自己被封死）。
    """
    tags = item.get("tags")
    if isinstance(tags, list):
        s = set(t for t in tags if isinstance(t, str))
        if "vis:owner" in s:
            return "owner"
        if "vis:sealed" in s:
            return "sealed"
        if "vis:family" in s:
            return "family"
        if "vis:digest" in s:
            return "digest"
        if "vis:open" in s:
            return "open"
    return None


_LEVEL_CACHE = {"at": 0.0, "map": {}}


def _level_map() -> dict:
    """id → 档位，给不带 tags 的条目补判用。

    2026-12-05（W1-#103）：/v1/inject 返回的条目只有 body/id/kind/score/title/when，
    没有 tags，_level_of 恒为 None——标签档位在注入通路上整段失效，只剩两份清单
    在挡。实测「孩子生日」（family）就是因为这个被外人拿到。5 分钟缓存，
    全表约 1.9 万行、带标签的 1.9 万条，一次查询几十毫秒。
    """
    now = time.time()
    if _LEVEL_CACHE["map"] and (now - _LEVEL_CACHE["at"]) < 300:
        return _LEVEL_CACHE["map"]
    m = {}
    db = os.environ.get("MNEMO_DB") or "/data/mnemo.db"
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        try:
            for mid, tags in con.execute("SELECT id, tags FROM memory WHERE tags LIKE '%vis:%'"):
                try:
                    v = json.loads(tags or "[]")
                    t = v if isinstance(v, list) else []
                except Exception:
                    t = []
                lv = _level_of({"tags": t})
                if lv:
                    m[mid] = lv
        finally:
            con.close()
    except Exception:
        pass
    _LEVEL_CACHE.update({"at": now, "map": m})
    return m


def strip_item(item, sealed=None, digest=None, open_ids=None, allow_owner=False):
    """返回过滤后的条目，None 表示整条丢弃。"""
    if not isinstance(item, dict):
        return item
    if sealed is None:
        sealed, digest, open_ids = reload()
    mid = item.get("id") or item.get("memory_id")
    lv = _level_of(item)
    # 2026-12-05（W1-#103）：条目不带 tags 时按 id 回查档位（/v1/inject 就属这种）。
    if lv is None and mid and not item.get("tags"):
        lv = _level_map().get(mid)

    # 2026-12-04：新增 owner 档。sealed 是「任何客户端都不下发」，owner 是
    # 「只下发给明确声明自己是主人的调用方」（x-mnemo-vis: owner，或 client 在
    # MNEMO_OWNER_CLIENTS 白名单）。手机号这类「主人自己要能查、但不能进群聊」的
    # 信息走这一档，不再用 sealed 一刀切。
    #
    # owner 判断必须排在 sealed 之前：owner 比 sealed 更具体，两者同时成立时
    # 说明分档写错了（12-04 实测发生过），此时按 owner 处理——否则主人自己也被封死。
    # 2026-12-05（T-1205-96）：tags 优先，清单只兜底。
    # 原实现是清单优先，于是「PATCH tags 改了档位」在清单里有的条目上静默失效：
    # 实测把 396 条技术文档和手机号条 tags 改成 open 后，DSH 端仍一条拿不到，
    # 因为 owner_ids.txt / sealed_ids.txt 里还留着旧档。两套真相源还导致
    # 12-04 之后 tags 与清单系统性脱钩 397 条。现在条目自带 vis:* 就以条目为准，
    # 清单只负责没有 tags 的老条目。两边已用 vis_align.py 对齐。
    is_owner_hit = (lv == "owner") or (lv is None and mid in _state["owner"])
    if is_owner_hit:
        if not allow_owner:
            return None
    else:
        if lv is None and mid in sealed:
            return None
        # 2026-12-05（W1-#103）：family 档＝家里人可见、外人不可见。
        # 与 sealed 的区别：sealed 对主人也封，family 对主人（allow_owner）放行。
        if lv == "sealed":
            return None
        if lv == "family" and not allow_owner:
            return None

    # owner 条目对主人一律原样下发，不参与「未分档只给整理稿」那套
    # family 对主人按完整档处理（原话不剥）；非主人在上面已被整条挡住。
    is_open = is_owner_hit or lv in ("open", "family") or (lv is None and mid in open_ids)
    if not is_open:
        # 2026-11-28：先看有没有原话可剥。写入接口的响应里既没有 tags 也没有 raw，
        # 条目本身就是一句话回执，硬加一句「尚未分档、不给原话」纯属误导
        # （实测写入 open 档的记忆，接口却回「尚未分档」，因为响应里没带 tags 判不出档）。
        had_raw = any(k in item for k in RAW_KEYS)
        for k in RAW_KEYS:
            item.pop(k, None)
        meta = item.get("meta")
        if isinstance(meta, dict):
            for k in RAW_KEYS:
                meta.pop(k, None)
        if mid in digest or lv == "digest":
            if had_raw:
                item["note"] = "此条属「整理稿」档：只提供整理后的内容，原话不下发。"
        elif had_raw:
            item["note"] = "此条尚未分档：默认只给整理稿，不给原话。"

    tags = item.get("tags")
    if isinstance(tags, list):
        item["tags"] = [t for t in tags if not str(t).startswith("vis:")]

    # 2026-12-04：非主人下发时做强隐私打码。open 档原来什么都不做，
    # 于是号码从 meta.raw / entities 里原样漏出去。
    #
    # 2026-12-04 修：条件原来写的是 `not is_owner_hit`，等于「只要这条不是
    # owner 档就打码」——主人自己也中招。实测主人用 x-mnemo-client:
    # doubao-workbench 走 /v1/recall 问「老婆 QQ 号是多少」，返回 title 里是
    # 98****34，主人自己反而查不到自己家人的号；而同样的条目走单条 GET 是明文
    # （单条分支用的是 allow_owner）。两个口判据不一致，列表口这边写错了变量。
    # 打码的依据应当是「调用方是不是主人」，不是「这条属于哪个档」。
    if not allow_owner:
        for k in MASK_KEYS:
            if k in item:
                item[k] = mask_strong_text(item[k])
        ents = item.get("entities")
        if isinstance(ents, list):
            item["entities"] = [mask_strong_text(x) if isinstance(x, str) else x
                                for x in ents]
        mt = item.get("meta")
        if isinstance(mt, dict):
            for k in list(mt.keys()):
                mt[k] = mask_strong_text(mt[k])
        # open 档有条目带 raw（原话），前面只在「非 open」时剥掉；留在身上的
        # 也得打码，否则非主人从 raw 里照样读得到号码。
        for k in RAW_KEYS:
            if k in item:
                item[k] = mask_deep(item[k])
        # 邻居边：邻条正文的副本，不在 MASK_KEYS 里，必须单独走递归。
        if "edges" in item:
            item["edges"] = mask_deep(item["edges"])
    return item


def scrub_payload(obj, allow_owner=False):
    """对响应 dict 做三档过滤，原地改并返回。"""
    sealed, digest, open_ids = reload()
    if not (sealed or digest or open_ids or _state["owner"]):
        return obj

    # 2026-12-04：单条接口（GET /v1/memory/<id> 之类）返回的是裸 dict，不经过
    # ARR_KEYS 循环，等于绕过 strip_item，必须在这里单独拦一道。
    #
    # 2026-12-05（T-1205-96b）：三档改成一次算清，判法和 strip_item 同源
    # ——tags 优先，清单兜底。上一版把条件写成「只有 tags 没档位才看清单」，
    # 结果 tags=vis:sealed 的条目从单条口原样明文返回（实测 imprint 印象·u286
    # 带 dsh 头 GET 到全文）。那不是放宽，是漏了。
    _lv0 = _level_of(obj) if isinstance(obj, dict) else None
    if isinstance(obj, dict) and ("title" in obj or "content" in obj):
        mid = obj.get("id")
        _owner_hit = (_lv0 == "owner") or (_lv0 is None and mid in _state["owner"])
        _sealed_hit = (_lv0 == "sealed") or (_lv0 is None and mid in sealed)
        if _owner_hit and not allow_owner:
            return {"error": "owner-only",
                    "hint": "这条只对主人身份下发：带 x-mnemo-vis: owner 头，或调用方在 MNEMO_OWNER_CLIENTS 白名单里。"}
        if _sealed_hit:
            return {"error": "sealed",
                    "hint": "这条属私密档，主口默认不提供。维护时带上 x-mnemo-vis: raw 头可见。"}
        # 2026-12-05（W1-#103）：单条口也必须认 family。列表口在 strip_item 里挡，
        # 单条口不挡等于没挡——孩子生日那条就是 scope=owner 的事实条，最容易被 GET 直取。
        if _lv0 == "family" and not allow_owner:
            return {"error": "family-only",
                    "hint": "这条属家人档：只对主人身份下发。"}

    # 2026-12-04：单条接口（memory_get / GET /v1/memories/{id}）返回的是裸 dict，
    # 没有 items/results 这些键，ARR_KEYS 循环碰不到它 —— raw 剥离和强特征打码
    # 整段被绕过。实测：RO 令牌 memory_get 一篇 open 技术文档，家人号码明文返回。
    # 这里把「列表条目」的同一套处理补到单条上；档位语义（未分档加 note）不加，
    # 免得写入回执被误标成「尚未分档」。
    if isinstance(obj, dict) and ("title" in obj or "content" in obj):
        if not allow_owner:
            lv = _level_of(obj)
            mid2 = obj.get("id")
            # 2026-12-05（T-1205-96b）：tags 优先，免得清单在 open、tags=digest 的条被当 open。
            is_open = lv in ("open", "family") or (lv is None and mid2 in open_ids)
            if not is_open:
                for k in RAW_KEYS:
                    obj.pop(k, None)
                meta = obj.get("meta")
                if isinstance(meta, dict):
                    for k in RAW_KEYS:
                        meta.pop(k, None)
            for k in MASK_KEYS:
                if isinstance(obj.get(k), str):
                    obj[k] = mask_strong_text(obj[k])
            ents = obj.get("entities")
            if isinstance(ents, list):
                obj["entities"] = [mask_strong_text(x) if isinstance(x, str) else x
                                   for x in ents]
            mt = obj.get("meta")
            if isinstance(mt, dict):
                for k in list(mt.keys()):
                    mt[k] = mask_strong_text(mt[k])
            for k in RAW_KEYS:
                if k in obj:
                    obj[k] = mask_deep(obj[k])
            if "edges" in obj:
                obj["edges"] = mask_deep(obj["edges"])
        return obj

    if not isinstance(obj, dict):
        return obj

    removed = 0
    for key in ARR_KEYS:
        arr = obj.get(key)
        if isinstance(arr, list):
            new = []
            for it in arr:
                # 2026-12-05（W1-#103）：档案直查是 profile 表的镜像（source_id 多为
                # owner/family 档的源记忆），但它 id 为空、不带 tags，既不过 strip_item
                # 也不进单条分支。实测非主人问「孩子生日」时，孩子姓名与生日就是从这条
                # 出去的。语义上档案直查只对主人开（群聊本来也不开）。
                if not allow_owner and isinstance(it, dict) and it.get("profile_direct"):
                    removed += 1
                    continue
                r = strip_item(it, sealed, digest, open_ids, allow_owner=allow_owner)
                if r is None:
                    removed += 1
                else:
                    new.append(r)
            obj[key] = new

    # 2026-12-03：count/chars 原来只在"带 text 的响应"里重算，于是 /v1/inject 不带
    # with_text 时会出现 count=2、items 只有 1 条（sealed 那条被删了，计数没跟上）。
    # 调用方按 count 判空/拼提示词就会被骗。改成只要删过条目就重算。
    if removed:
        items = obj.get("items")
        if isinstance(items, list):
            if "count" in obj:
                obj["count"] = len(items)
            if "chars" in obj and all(isinstance(it, dict) for it in items):
                obj["chars"] = sum(len(str(it.get("body") or "")) for it in items)
        obj["filtered"] = removed

    t = obj.get("text")
    items = obj.get("items")
    if isinstance(t, str) and isinstance(items, list) and removed:
        lines = []
        for it in items:
            kind = it.get("kind") or ""
            title = it.get("title") or (it.get("snippet") or "")[:40]
            src = it.get("source") or ""
            lines.append("- 【%s】%s（来源 %s）" % (kind, title, src))
        if "count" in obj:
            obj["count"] = len(items)
        body = "\n".join(lines) if lines else "（按隐私档过滤后没有可下发的条目）"
        # 2026-12-05（T-1205-65）：重排正文时把两条旁路段一起带上。
        # 原来这里是"只用 items 重建正文"，于是【相关资料】（笔记旁路）和
        # 【系统自述】（运维旁路）只要碰上隐私过滤就整段消失——实测
        # 「检索有没有退化怎么判断」items 还剩 2 条、ops_refs 字段有值，正文却只剩 95 字。
        _extra = []
        for _k, _h in (("notes", "【相关资料（旁路检索，仅供参考，不是结论）】"),
                       ("ops_refs", "【系统自述（我们自己的运维记录，默认不进检索）】")):
            _arr = obj.get(_k) or []
            if not _arr:
                continue
            _extra.append("")
            _extra.append(_h)
            for _n in _arr:
                _extra.append("- %s：%s" % ((_n.get("title") or "（无标题）"),
                                           (_n.get("snippet") or "")[:160]))
        if _extra:
            body = body + "\n" + "\n".join(_extra)
        obj["text"] = body
        obj["filtered"] = removed

    # 2026-12-04：raw_echo 是对话流水回显（short_talk 里主人说过的话），
    # 不属任何记忆条目，原来完全不进过滤。实测 12-03 那条「手机13500000000」
    # 的指令被原样回显给了 persona。这里统一打码。
    echo = obj.get("raw_echo")
    if isinstance(echo, list) and not allow_owner:
        for e in echo:
            if isinstance(e, dict) and isinstance(e.get("text"), str):
                e["text"] = mask_strong_text(e["text"])

    # 2026-12-04：recall 的顶层字符串字段也要打码。
    # MASK_KEYS 只覆盖条目内部字段，而 recall 另外还返回 text（渲染行）、
    # board（白板原话，来自 short_talk）、board_hint。实测打完条目后，
    # 白板和渲染行里仍有 5 处家人号码明文——条目打码了，外壳没打。
    if not allow_owner:
        for k in ("text", "board", "board_hint"):
            v = obj.get(k)
            if isinstance(v, str) and v:
                obj[k] = mask_strong_text(v)

    return obj


def scrub_rpc_result(resp, allow_owner=False):
    """MCP 响应：result.content[].text 里装的是 JSON 字符串，逐个解析后再过滤。"""
    try:
        result = resp.get("result")
        if not isinstance(result, dict):
            return resp
        cont = result.get("content")
        if not isinstance(cont, list):
            return resp
        for block in cont:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                try:
                    parsed = json.loads(block["text"])
                except Exception:
                    continue
                block["text"] = json.dumps(scrub_payload(parsed, allow_owner=allow_owner), ensure_ascii=False)
    except Exception:
        pass
    return resp


# ---------------- 日程簿打码 ----------------

PLAN_TEXT_KEYS = ("item", "title", "detail", "place", "note", "time_text", "who", "with")


def mask_text(s: str) -> str:
    """把文本里的强特征片段替换成占位符，保留句子可读性。"""
    if not isinstance(s, str) or not s:
        return s
    out = s
    for pat, why in STRONG:
        if pat.search(out):
            out = pat.sub("〔已隐去:%s〕" % why, out)
    return out


def scrub_plan(obj, _depth: int = 0):
    """对日程簿返回体做文本级打码（plan 条目没有记忆 id，只能按内容判）。"""
    if _depth > 6:
        return obj
    if isinstance(obj, list):
        return [scrub_plan(x, _depth + 1) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        if isinstance(v, str) and k in PLAN_TEXT_KEYS:
            out[k] = mask_text(v)
        else:
            out[k] = scrub_plan(v, _depth + 1)
    return out
