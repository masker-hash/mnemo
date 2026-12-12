# -*- coding: utf-8 -*-
"""内容级判分：注入里"答案事实"出现了没有（不认 id）。

为什么要有这个：
  id 口径只认金标那一条。实测个人 40 题里有 3 道答对了、但答对的不是金标条
  （"他用的手机是Nova5" / "本人是编程小白" / 家人那条记忆里顺带出现了答案），
  id 口径一律记未中，分数被低估。这个脚本按"事实是否出现"再判一次。

判据（可复算、无模型参与）：
  1) 金标条的 title+content 归一化后切 8/6/5/4 字窗口，
     窗口如果在注入文本里也出现，再用全库计数验"稀有"（active 条里出现 ≤3 次）；
     命中任一稀有窗口即算内容命中；
  2) 金标里 ≥4 位数字且稀有的，单独算一条（号码/型号这类最硬的证据）。
  归一化：去空格标点、小写。"Nova 5" 与 "Nova5" 同一个。

用法：
  python content_hit.py --bank <bank.json> --db <mnemo.db>
        [--url http://127.0.0.1:7813/v1/inject] [--client doubao-workbench]
        [--n 3 --chars 600 --floor 0.12] [--tag X] [--cap 3]
"""
import argparse
import json
import os
import re
import sqlite3
import urllib.parse
import urllib.request

TOK = os.environ.get("T31_TOKEN", "")
PUNCT = "｜|、，。；：（）()「」【】《》<>·—-,.:;!?/ \t\r\n\"'“”‘’"


def norm(s: str) -> str:
    s = str(s or "").lower()
    for ch in PUNCT:
        s = s.replace(ch, "")
    return s


def windows(text: str, n: int) -> list[str]:
    t = norm(text)
    return [t[i:i + n] for i in range(0, max(0, len(t) - n + 1))]


def rare(tok: str, con: sqlite3.Connection, cap: int) -> bool:
    n = con.execute("SELECT count(*) FROM memory WHERE state='active' AND "
                    "(title LIKE ? OR content LIKE ?)",
                    ("%" + tok + "%", "%" + tok + "%")).fetchone()[0]
    return n <= cap


QWORDS = ("什么", "多少", "哪", "怎么", "吗", "几")


def match_reason(con, gold_rows: list[tuple[str, str]], inj_text: str, cap: int,
                 q_norm: str = "") -> str:
    """返回命中的证据串；空串=没命中。

    排除两类假证据（本轮实测踩到的）：
      - 窗口里带"什么/多少/哪/几"的：那是问句写法（金标 title 常常就是个问句），
        注入里出现同样的问法说明不了答对，例如「的qq昵称是什么」。
      - 窗口出现在问句本身里的：同理，是题面不是答案。
    """
    for title, content in gold_rows:
        # 先验数字（号码/型号这类最硬）：窗口里带数字容易切出半个号码，数字单独判
        for num in re.findall(r"\d{4,}", title + content):
            if num in inj_text and rare(num, con, cap):
                return num
        for n, cap_n in ((8, cap), (6, max(1, cap - 1)), (5, 1), (4, 1)):
            for w in windows(title + content, n):
                if not w or w not in inj_text:
                    continue
                if any(ch.isdigit() for ch in w):   # 含数字的窗口一律交给上面的数字判据
                    continue
                if any(q in w for q in QWORDS):
                    continue
                if q_norm and w in q_norm:
                    continue
                if rare(w, con, cap_n):
                    return w
    return ""


def inject(url: str, q: str, n: int, chars: int, floor: float, client: str) -> dict:
    u = url + "?" + urllib.parse.urlencode({"q": q, "n": n, "chars": chars, "floor": floor})
    req = urllib.request.Request(u, headers={"Authorization": "Bearer " + TOK,
                                             "x-mnemo-client": client,
                                             "x-mnemo-nocache": "1"})
    return json.load(urllib.request.urlopen(req, timeout=30))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:7813/v1/inject")
    ap.add_argument("--client", default="doubao-workbench")
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--chars", type=int, default=600)
    ap.add_argument("--floor", type=float, default=0.12)
    ap.add_argument("--cap", type=int, default=3, help="稀有上限：窗口在全库 active 出现次数")
    ap.add_argument("--control", action="store_true",
                    help="假阳性校准：把第 i 题的金标拿去比第 i+1 题的注入（应当接近 0）")
    ap.add_argument("--tag", default="")
    a = ap.parse_args()

    con = sqlite3.connect(a.db)
    items = [x for x in json.load(open(a.bank, encoding="utf-8"))["items"]
             if (x.get("expect") or x.get("expect_also"))]
    rows = []
    id_hit = content_hit = mismatch = both_miss = 0
    inj_cache: dict[str, tuple[set, str]] = {}
    for idx, it in enumerate(items):
        golds = list(it.get("expect") or []) + list(it.get("expect_also") or [])
        gold_rows = []
        for mid in golds:
            r = con.execute("SELECT title, content FROM memory WHERE id=?", (mid,)).fetchone()
            if r:
                gold_rows.append((r[0] or "", r[1] or ""))
        # 全部题的注入都先取一份（控制组要拿别人的注入来比）
        for j, other in enumerate([it] + ([items[(idx + 1) % len(items)]] if a.control else [])):
            if other["id"] not in inj_cache:
                d = inject(a.url, other["q"], a.n, a.chars, a.floor, a.client)
                its = d.get("items") or []
                inj_cache[other["id"]] = (
                    {x.get("id") for x in its},
                    norm("".join((x.get("title") or "") + (x.get("body") or "") for x in its)),
                )
        ids, inj_text = inj_cache[it["id"]]
        id_ok = bool(set(golds) & ids)
        why = match_reason(con, gold_rows, inj_text, a.cap, norm(it["q"]))
        if a.control:      # 拿下一题的注入来比本题金标
            _, other_text = inj_cache[items[(idx + 1) % len(items)]["id"]]
            why_ctrl = match_reason(con, gold_rows, other_text, a.cap, norm(it["q"]))
        else:
            why_ctrl = ""
        c_ok = bool(why)
        id_hit += id_ok
        content_hit += c_ok
        mismatch += (id_ok and not c_ok)
        both_miss += (not id_ok and not c_ok)
        rows.append({"qid": it["id"], "q": it["q"], "id_hit": id_ok, "content_hit": c_ok,
                     "evidence": why, "control_evidence": why_ctrl,
                     "items": sorted(x for x in ids if x)})
    tot = len(items)
    print("题数 %d | id 命中 %d (%.1f%%) | 内容命中 %d (%.1f%%) | id 中但内容不中 %d | 两边都丢 %d"
          % (tot, id_hit, 100 * id_hit / tot, content_hit, 100 * content_hit / tot,
             mismatch, both_miss))
    if a.control:
        ctrl = sum(1 for r in rows if r["control_evidence"])
        print("假阳性校准（本题金标 vs 下一题注入）：%d/%d = %.1f%%（这个数就是内容判分的虚高底噪）"
              % (ctrl, tot, 100 * ctrl / tot))
    if a.tag:
        out = {"tag": a.tag, "bank": a.bank, "summary": {"n": tot, "id_hit": id_hit,
                                                         "content_hit": content_hit}, "rows": rows}
        json.dump(out, open("content_%s.json" % a.tag, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print("产物: content_%s.json" % a.tag)
    print("\n两边都丢：")
    for r in rows:
        if not r["id_hit"] and not r["content_hit"]:
            print("  %-5s %s | 注入 %s" % (r["qid"], r["q"], r["items"][:5]))
    print("\nid 中但内容不中（尺子与内容打架）：")
    for r in rows:
        if r["id_hit"] and not r["content_hit"]:
            print("  %-5s %s | 注入 %s" % (r["qid"], r["q"], r["items"][:5]))


if __name__ == "__main__":
    main()
