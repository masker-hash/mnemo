# -*- coding: utf-8 -*-
"""跑两条离线基线（笨办法一：只查字＝BM25；笨办法二：乱编号＝假向量），
题用 v2（78 真题 + 14 假题），语料用 v2 corpus，算法直接复用 run_bench.py 里那两个类。
输出每题金标落在第几位，方便跟横评页对齐。
"""
import importlib.util, json, os, sys

BENCH = r"F:\AI-WORK\记忆库\题库-外挂\bench"
spec = importlib.util.spec_from_file_location("rb", os.path.join(BENCH, "run_bench.py"))
rb = importlib.util.module_from_spec(spec)
sys.argv = ["run_bench.py"]          # 防止它解析到我们的参数
spec.loader.exec_module(rb)

def jsonl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]

raw = jsonl(os.path.join(BENCH, "v2", "corpus.jsonl"))
qs = jsonl(os.path.join(BENCH, "v2", "questions.jsonl"))
ng = jsonl(os.path.join(BENCH, "v2", "questions_absent.jsonl"))

# 语料统一成 {id, text}：标题 + 正文（跟 mnemo 入库时的正文口径一致）
docs = raw   # BM25/Vec 自己会取 title+content

def ranks_of(rank_fn, questions, k=5):
    out = []
    for q in questions:
        order = [docs[i]["id"] for i in sorted(range(len(docs)), key=lambda i: -rank_fn(q["q"])[i])][:k]
        golds = q.get("gold") or []
        pos = 99
        for g in golds:
            if g in order:
                pos = min(pos, order.index(g) + 1)
        out.append({"id": q["id"], "band": q.get("band", "absent"), "rank": pos, "top": order})
    return out

def stat(rows, name):
    hit1 = sum(1 for r in rows if r["rank"] == 1)
    hit3 = sum(1 for r in rows if r["rank"] <= 3)
    n = len(rows)
    print("%s：@1 %d/%d = %.1f%%　@3 %d/%d = %.1f%%" % (name, hit1, n, 100.0 * hit1 / n, hit3, n, 100.0 * hit3 / n))
    bands = {}
    for r in rows:
        b = bands.setdefault(r["band"], [0, 0])
        b[1] += 1
        if r["rank"] == 1: b[0] += 1
    print("  分档：" + "　".join("%s %d/%d" % (k, v[0], v[1]) for k, v in bands.items()))
    return {"at1": hit1, "n": n, "at3": hit3}

res = {}
lex = rb.BM25(docs)
vec = rb.Vec(docs)
# Vec.rank 返回的是逐 doc 分数，BM25.rank 同样返回列表
def score_all(fn):
    scores = []
    for q in qs + ng:
        scores.append(fn(q["q"]))
    return scores

lexS = score_all(lambda q: lex.rank(q))
vecS = score_all(lambda q: vec.rank(q))

def rows_from(scores, questions):
    out = []
    for i, q in enumerate(questions):
        s = scores[i]
        order = [docs[j]["id"] for j in sorted(range(len(docs)), key=lambda j: -s[j])][:5]
        golds = q.get("gold") or []
        pos = 99
        for g in golds:
            if g in order: pos = min(pos, order.index(g) + 1)
        row = {"id": q["id"], "band": q.get("band", "absent"), "rank": pos, "top": order}
        out.append(row)
    return out

lexRows = rows_from(lexS, qs)
vecRows = rows_from(vecS, qs)
print("== 78 道真题 ==")
res["lex"] = stat(lexRows, "笨办法一 · 只查字（BM25）")
res["vec"] = stat(vecRows, "笨办法二 · 乱编号（假向量）")

# 假题：这两条基线不会拒答（照样排前五），按页面口径算「硬答」
for name, rows in (("lex", lexRows), ("vec", vecRows)):
    pass
print("\n假题 14 道：这两条基线没有「拒答」能力，都会返回前五条 → 硬答 14/14")

out = {"lex": lexRows, "vec": vecRows}
with open(r"F:\Temp\baseline_78.json", "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=1)
print("逐题名次 -> F:\\Temp\\baseline_78.json")


