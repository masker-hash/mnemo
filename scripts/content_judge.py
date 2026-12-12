# -*- coding: utf-8 -*-
"""内容级判分（判官版）：注入里到底"够不够回答"，不认 id、也不靠字面窗口。

为什么不用字面窗口：
  实测稀有 4~8 字窗口在个人 40 题上判出 39/40，但"本题金标 vs 下一题注入"的
  假阳性控制组高达 47.5% —— 库里有若干"枢纽条"（家人 QQ、网络设备清单、总纲）
  一条就装着十几个事实，任何题的金标都可能在别人的注入里出现。字面法在这库上不可信。

判据：让模型看「问题 + 金标事实 + 注入内容」，回答注入够不够答题。
  控制组同口径跑一遍（本题金标 vs 下一题注入），用控制组命中率当底噪。

用法：
  python content_judge.py --bank <bank.json> --db <mnemo.db>
        [--url ...] [--client doubao-workbench] [--n 3 --chars 600 --floor 0.12]
        [--control] [--tag X] [--workers 8]
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TOK = os.environ.get("T31_TOKEN", "t31token0000000000000000000000")
LLM_URL = os.environ.get("MNEMO_LLM_URL", "http://192.0.2.10:3425/v1") + "/chat/completions"
LLM_KEY = os.environ.get("MNEMO_LLM_KEY", "")
LLM_MODEL = os.environ.get("MNEMO_LLM_MODEL", "auto/deepseek-v4.1-flash-max")

PROMPT = """你是记忆库的验收员。下面是一次"注入"：系统在回答前把这几条记忆塞给回答模型。

问题：{q}

已知正确答案（金标事实）：
{gold}

注入内容：
{inj}

问：注入内容里是否包含**足够回答这个问题**的信息？
判据：
- 必须有具体事实（名字、数字、型号、结论），只有问法相同、只有沾边话题 → false；
- 事实写得散、但拼起来能答 → true；
- 与金标表述不同但意思是同一个事实 → true。
只回 JSON：{{"answerable": true/false, "why": "不超过 20 字"}}"""


def inject(url: str, q: str, n: int, chars: int, floor: float, client: str) -> list[dict]:
    u = url + "?" + urllib.parse.urlencode({"q": q, "n": n, "chars": chars, "floor": floor})
    req = urllib.request.Request(u, headers={"Authorization": "Bearer " + TOK,
                                             "x-mnemo-client": client,
                                             "x-mnemo-nocache": "1"})
    return (json.load(urllib.request.urlopen(req, timeout=30)).get("items") or [])


def chat(prompt: str) -> dict:
    body = {"model": LLM_MODEL, "messages": [{"role": "user", "content": prompt}],
            "temperature": 0, "max_tokens": 120}
    txt = ""
    for attempt in range(5):
        try:
            req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(),
                                         headers={"Authorization": "Bearer " + LLM_KEY,
                                                  "Content-Type": "application/json"})
            txt = json.load(urllib.request.urlopen(req, timeout=120))["choices"][0]["message"]["content"]
            break
        except Exception:
            if attempt == 4:
                # 2026-12-12：以前这里直接返回 answerable=False，429/超时被当成"判不够答"，
                # 一度把 89 题判成 9/90。现在标成 error，统计时单列，不进分子分母。
                return {"answerable": False, "why": "ERR", "error": True}
            time.sleep(5 * (attempt + 1))
    txt = txt.strip().strip("`").replace("json\n", "")
    try:
        d = json.loads(txt)
        return {"answerable": bool(d.get("answerable")), "why": str(d.get("why") or "")[:40]}
    except Exception:
        low = txt.lower()
        return {"answerable": ('"answerable": true' in low or '"answerable":true' in low),
                "why": "parse:" + txt[:40]}


def render(items: list[dict], limit: int = 1200) -> str:
    """把注入正文摆给判官看。

    2026-12-13 修：这里原来是 200 字。注入侧第 20 层刚把表格条从 620 放到 900/806，
    判官却只看前 200 字——Q58 的正文里 `E:\\RJBF→CD5/APP(全量)` 在第 700 字左右，
    判官自然判"缺 RJBF 映射"。**判官的视野必须和模型实际看到的一样宽**，
    否则所有"缺某某"都只是截断的倒影，据此调参就是拿假病灶开刀。
    """
    if not items:
        return "（空）"
    out = []
    for i, x in enumerate(items, 1):
        out.append("%d. %s | %s" % (i, (x.get("title") or "")[:60],
                                    (x.get("body") or "")[:limit].replace("\n", " ")))
    return "\n".join(out)


def judge_votes(prompt: str, votes: int) -> dict:
    """多票自洽：同一题问 N 次取多数，专门压 auto 模型的逐题漂移。

    2026-12-13：实测 Q58 的正文里 `E:\\RJBF→CD5/APP(全量)` 明明在，判官却说"缺 RJBF 映射"；
    同代码连跑两次总分 79/80。单票读数不能拿来做逐题结论，多票能把这种误判压下去。
    任一次失败但其余成功时按成功的多数算；全失败才记 error。
    """
    if votes <= 1:
        return chat(prompt)
    rs = [chat(prompt) for _ in range(votes)]
    ok = [x for x in rs if not x.get("error")]
    if not ok:
        return rs[0]
    yes = sum(1 for x in ok if x.get("answerable"))
    win = yes * 2 > len(ok)
    why = next((x.get("why") or "" for x in ok if bool(x.get("answerable")) == win), "")
    return {"answerable": win, "why": why, "votes": [bool(x.get("answerable")) for x in ok]}


def judge_one(con, qrow, items, control_items=None, votes: int = 1, render_chars: int = 1200):
    golds = list(qrow.get("expect") or []) + list(qrow.get("expect_also") or [])
    facts = []
    for mid in golds:
        r = con.execute("SELECT title, content FROM memory WHERE id=?", (mid,)).fetchone()
        if r:
            facts.append("%s：%s" % (r[0], (r[1] or "")[:300]))
    gold = "\n".join(facts)[:600]
    prompt = PROMPT.format(q=qrow["q"], gold=gold, inj=render(items, render_chars))
    res = chat(prompt)
    ctrl = None
    if control_items is not None:
        ctrl = chat(PROMPT.format(q=qrow["q"], gold=gold, inj=render(control_items)))
    return res, ctrl


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:7813/v1/inject")
    ap.add_argument("--client", default="doubao-workbench")
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--chars", type=int, default=600)
    ap.add_argument("--floor", type=float, default=0.12)
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--votes", type=int, default=1)
    ap.add_argument("--render-chars", type=int, default=1200)
    ap.add_argument("--tag", default="")
    a = ap.parse_args()

    con = sqlite3.connect(a.db, check_same_thread=False)
    items = [x for x in json.load(open(a.bank, encoding="utf-8"))["items"]
             if (x.get("expect") or x.get("expect_also"))]
    inj = {it["id"]: inject(a.url, it["q"], a.n, a.chars, a.floor, a.client) for it in items}

    jobs = []
    # 控制组挑"跨题"的注入：相隔半副题（40 题取 i+20），避免相邻题本来就在问同一件事
    # （第一版用 i+1，底噪 22.5% 全是假底噪：孩子生日那题的金标，下一题「孩子几岁」注入里本来就有）。
    off = len(items) // 2
    for idx, it in enumerate(items):
        ctrl = inj[items[(idx + off) % len(items)]["id"]] if a.control else None
        jobs.append((it, inj[it["id"]], ctrl))

    rows = []
    def run(job):
        it, its, ctrl = job
        res, ctrlres = judge_one(con, it, its, ctrl, a.votes, a.render_chars)
        ids = {x.get("id") for x in its}
        golds = set(it.get("expect") or []) | set(it.get("expect_also") or [])
        return {"qid": it["id"], "q": it["q"], "id_hit": bool(golds & ids),
                "judge": res["answerable"], "why": res["why"], "err": bool(res.get("error")),
                "ctrl": (ctrlres or {}).get("answerable"), "ctrl_why": (ctrlres or {}).get("why", ""),
                "ctrl_err": bool((ctrlres or {}).get("error"))}

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        rows = list(ex.map(run, jobs))

    tot = len(rows)
    errs = [r for r in rows if r.get("err")]
    ok_rows = [r for r in rows if not r.get("err")]
    id_hit = sum(r["id_hit"] for r in ok_rows)
    j_hit = sum(r["judge"] for r in ok_rows)
    print("题数 %d | 判官失败 %d | id 命中 %d (%.1f%%) | 判官判「够答」 %d (%.1f%%) | id 丢但判官判能答 %d"
          % (tot, len(errs), id_hit, 100 * id_hit / max(1, len(ok_rows)), j_hit,
             100 * j_hit / max(1, len(ok_rows)),
             sum(1 for r in ok_rows if r["judge"] and not r["id_hit"])))
    if errs:
        print("   判官失败的题（不计分）：", " ".join(r["qid"] for r in errs))
    if a.control:
        c = sum(1 for r in ok_rows if r["ctrl"])
        print("控制组（本题金标 vs 下一题注入）：判「够答」 %d/%d = %.1f%% —— 这就是底噪"
              % (c, len(ok_rows), 100 * c / max(1, len(ok_rows))))
    for r in ok_rows:
        if r["judge"] and not r["id_hit"]:
            print("  加分 %-5s %s → %s" % (r["qid"], r["q"], r["why"]))
        if not r["judge"] and r["id_hit"]:
            print("  扣分 %-5s %s → %s" % (r["qid"], r["q"], r["why"]))
        if a.control and r["ctrl"]:
            print("  底噪 %-5s %s → %s" % (r["qid"], r["q"], r["ctrl_why"]))
    if a.tag:
        json.dump({"tag": a.tag, "summary": {"n": tot, "err": len(errs), "id_hit": id_hit,
                                             "judge_hit": j_hit},
                   "rows": rows},
                  open("judge_%s.json" % a.tag, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    sys.exit(main())


