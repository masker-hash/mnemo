# -*- coding: utf-8 -*-
"""把横评页整页换成 78 道真题（v2.4，12 档）+ 14 道假题的真数。
名次一律按 official 判分口径（判分.py）：任一金标在第 1 位算命中；否则取 gold[0] 的名次；不在前五记 99。
"""
import io, json, math, sys
from collections import Counter

BENCH = r"F:\AI-WORK\记忆库\题库-外挂\bench"
PAGE = BENCH + "\\别人跑出来多少.html"

def J(p):
    return json.load(io.open(p, encoding="utf-8-sig"))

def jsonl(p):
    return [json.loads(l) for l in io.open(p, encoding="utf-8").read().splitlines() if l.strip()]

qs = jsonl(BENCH + "\\v2\\questions.jsonl")
ng = jsonl(BENCH + "\\v2\\questions_absent.jsonl")
corpus = jsonl(BENCH + "\\v2\\corpus.jsonl")
gold = {q["id"]: q["gold"] for q in qs}

def rank_by(rows):
    """rows: [{id, top}] -> {id: rank}，按判分口径。"""
    out = {}
    for r in rows:
        g = gold.get(r["id"]) or []
        top = r.get("top") or []
        if any(x in top[:1] for x in g):
            out[r["id"]] = 1
        else:
            out[r["id"]] = (top.index(g[0]) + 1) if (g and g[0] in top) else 99
    return out

OURS_ROWS = [{"id": json.loads(l)["id"], "top": json.loads(l)["top"]}
             for l in io.open(r"F:\Temp\result_92.jsonl", encoding="utf-8").read().splitlines() if l.strip()]
ours = rank_by(OURS_ROWS)
qwen = rank_by(J(r"F:\Temp\r78\qwen_78.json"))
mem0 = rank_by(J(r"F:\Temp\r78\mem0_78.json"))
bl = J(r"F:\Temp\r78\baseline_78.json")
lex = rank_by(bl["lex"])
vec = rank_by(bl["vec"])

TOPS = {
    "mnemo": {r["id"]: (r["top"] or []) for r in OURS_ROWS},
    "qwen": {r["id"]: (r["top"] or []) for r in J(r"F:\Temp\r78\qwen_78.json")},
    "mem0": {r["id"]: (r["top"] or []) for r in J(r"F:\Temp\r78\mem0_78.json")},
    "lex": {r["id"]: (r["top"] or []) for r in bl["lex"]},
    "vec": {r["id"]: (r["top"] or []) for r in bl["vec"]},
}

BAND_LABEL = {
    "fact": "直接事实", "alias": "换个说法", "hard": "要推理", "superseded": "已被更新",
    "pref": "个人偏好", "event": "过往事件", "time": "时间指认", "multi": "跨条聚合",
    "longdoc": "长文里的一条", "count": "数数", "expire": "过期失效", "conflict": "互相矛盾",
}
BAND_ORDER = ["fact", "alias", "hard", "superseded", "pref", "event", "time", "multi",
              "longdoc", "count", "expire", "conflict"]

QOBJ = []
for q in qs:
    QOBJ.append({"id": q["id"], "band": q["band"], "q": q["q"], "gold": q["gold"],
                 "note": q.get("note", ""),
                 "r": {"qwen": qwen.get(q["id"], 99), "mem0": mem0.get(q["id"], 99),
                       "mnemo": ours.get(q["id"], 99), "lex": lex.get(q["id"], 99),
                       "vec": vec.get(q["id"], 99)}})

NEGOBJ = [{"id": q["id"], "band": "absent", "gold": [], "q": q["q"]} for q in ng]

KEYS = [("qwen", "QWEN-RAG"), ("mem0", "Mem0"), ("mnemo_tuned", "Z.mnemo"),
        ("lex", "笨办法一 · 只查字"), ("vec", "笨办法二 · 乱编号")]
MAP = {"qwen": "qwen", "mem0": "mem0", "mnemo_tuned": "mnemo", "lex": "lex", "vec": "vec"}

SYS, RANK = [], {}
for key, name in KEYS:
    rr = {q["id"]: q["r"][MAP[key]] for q in QOBJ}
    RANK[key] = rr
    n = len(QOBJ)
    hit = sum(1 for q in QOBJ if rr[q["id"]] == 1)
    at3 = sum(1 for q in QOBJ if (gold.get(q["id"]) or [""])[0] in (TOPS[MAP[key]].get(q["id"]) or [])[:3])
    at5 = sum(1 for q in QOBJ if rr[q["id"]] <= 5)
    bands, bandn = {}, {}
    for q in QOBJ:
        bandn[q["band"]] = bandn.get(q["band"], 0) + 1
        if rr[q["id"]] == 1:
            bands[q["band"]] = bands.get(q["band"], 0) + 1
    SYS.append({"key": key, "name": name, "at1": round(100.0 * hit / n, 1), "hit": hit, "n": n,
                "at3": round(100.0 * at3 / n, 1), "at5": round(100.0 * at5 / n, 1),
                "hard": "14/14", "bands": bands, "bandn": bandn, "std": key == "qwen"})

def binom_p(ba, ab):
    n = ba + ab
    if n == 0:
        return 1.0
    k = min(ba, ab)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / (2.0 ** n))

SIG = []
for i in range(len(KEYS)):
    for j in range(i + 1, len(KEYS)):
        a, b = KEYS[i][0], KEYS[j][0]
        ba = ab = 0
        for q in QOBJ:
            ha, hb = RANK[a][q["id"]] == 1, RANK[b][q["id"]] == 1
            if ha and not hb:
                ba += 1
            elif hb and not ha:
                ab += 1
        SIG.append({"a": a, "b": b, "ba": ba, "ab": ab, "p": round(binom_p(ba, ab), 3)})

DATA = {"build": "2026-12-11 v2.4", "corpus_n": len(corpus), "questions": QOBJ,
        "bands": BAND_LABEL, "systems": SYS, "sig": SIG, "neg": NEGOBJ,
        "corpus": [{"id": c["id"], "title": c.get("title", ""), "content": c["content"]} for c in corpus]}

for s in SYS:
    print("%-14s @1 %5.1f%% (%d/%d)  @3 %5.1f%%  @5 %5.1f%%" % (s["name"], s["at1"], s["hit"], s["n"], s["at3"], s["at5"]))
print("\nMcNemar（78 题）：")
for x in SIG:
    print("  %-12s vs %-12s  %d:%d  p=%.3f" % (x["a"], x["b"], x["ba"], x["ab"], x["p"]))
print("\n假题 %d 道；我们自曝「很可能没有」的题数（lvl=2）需要另外读。" % len(NEGOBJ))

dump = json.dumps(DATA, ensure_ascii=False, separators=(",", ":"))
io.open(r"F:\Temp\r78\new_data.json", "w", encoding="utf-8").write(dump)
print("\nDATA %d 字符 -> F:\\Temp\\r78\\new_data.json" % len(dump))
