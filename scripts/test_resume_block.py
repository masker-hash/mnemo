# -*- coding: utf-8 -*-
"""状态块（resume）的确定性测试：不联网、不建库，只验字节预算与指针。

守四件事（2026-12-13，0.6.57 借鉴 mksglu/context-mode 的 STATE_BUDGET / RESUME_CAP）：
1. 块绝不超过 budget 字节（中文按 UTF-8 3 字节算，按字符算会超三倍）；
2. seq 从 1 连续、行数不超过 max_rows；
3. 单条取回绝不超过 row_cap，且 next_offset 续页拼回来等于原文；
4. 块过期/不存在时明确报错，不糊一个空块给调用方。

跑法：python scripts/test_resume_block.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mnemo import resume  # noqa: E402


class _Row(dict):
    """sqlite3.Row 的最小替身：既能 r["id"]，也能下标取。"""

    def __getitem__(self, k):
        if isinstance(k, int):
            return list(self.values())[k]
        return dict.__getitem__(self, k)


class _DB:
    def __init__(self, pol, pin, fresh, board=None):
        self._pol = pol
        self._pin = pin
        self._fresh = fresh
        self._board = board

    def policy(self):
        return self._pol

    def q(self, sql, params=()):
        s = " ".join(sql.split())
        if "FROM inbox" in s:
            return [_Row(x=3)]
        if "FROM conflict" in s:
            return [_Row(x=1)]
        if "FROM short_talk" in s:
            return [_Row(ts=self._board[0], content=self._board[1])] if self._board else []
        if "kind IN" in s:
            return self._pin[: int(params[-1])]
        if "created_at >=" in s:
            return self._fresh[: int(params[-1])]
        return []


class _Store:
    def __init__(self, db, mem):
        self.db = db
        self._mem = mem

    def stats(self):
        return {"counts": {"active": 2400}}

    def get(self, mid, touch=True):
        return self._mem.get(mid)


def _memrows(n, prefix="mem_a"):
    return [_Row(id="%s%03d" % (prefix, i), kind="rule", title="铁律第 %d 条：讲一件事" % i,
                 importance=0.9 - i * 0.01) for i in range(1, n + 1)]


def check(cond, msg, fails):
    if cond:
        print("PASS  " + msg)
    else:
        print("FAIL  " + msg)
        fails.append(msg)


def main() -> int:
    fails = []
    pol = {"resume.budget": 400, "resume.row_cap": 120, "resume.max_rows": 12, "resume.ttl_s": 3600}
    long_body = "这是一条很长的记忆。" * 60  # 约 600 汉字 / 1800 字节
    mem = {"mem_a%03d" % i: {"id": "mem_a%03d" % i, "title": "铁律第 %d 条" % i,
                            "content": long_body, "kind": "rule", "state": "active"}
           for i in range(1, 21)}
    store = _Store(_DB(pol, _memrows(20), []), mem)

    # 1) 字节预算
    blk = resume.build_block(store)
    check(blk["bytes"] <= 400, "块不超 budget（%d ≤ 400 字节）" % blk["bytes"], fails)
    check(blk["bytes"] == len(blk["block"].encode("utf-8")), "bytes 与块实际字节一致", fails)

    # 2) seq 连续、行数受 max_rows 约束
    seqs = [r["seq"] for r in blk["rows"]]
    check(seqs == list(range(1, len(seqs) + 1)), "seq 从 1 连续（%s）" % seqs, fails)
    check(len(seqs) <= 12, "行数不超 max_rows（%d 行）" % len(seqs), fails)
    check(len(seqs) >= 1, "预算 400 时至少还能放 1 行（实际 %d 行）" % len(seqs), fails)

    # 3) 单条取回封顶 + 续页拼回原文
    r1 = resume.fetch_row(store, blk["block_id"], 1)
    check(r1["bytes"] <= 120, "单条不超 row_cap（%d ≤ 120）" % r1["bytes"], fails)
    check(r1["total_bytes"] == len(long_body.encode("utf-8")), "total_bytes 报原文全字节", fails)
    parts = [r1["text"]]
    off = r1["next_offset"]
    guard = 0
    while off is not None and guard < 50:
        nxt = resume.fetch_row(store, blk["block_id"], 1, offset=off)
        parts.append(nxt["text"])
        off = nxt["next_offset"]
        guard += 1
    check("".join(parts) == long_body, "续页拼回来等于原文（%d 页）" % (guard + 1), fails)

    # 4) 白板行与计数
    store2 = _Store(_DB(pol, _memrows(3), [], board=("2026-12-13T08:00:00Z", "白板测试原话")), mem)
    blk2 = resume.build_block(store2)
    check("白板 16:00 主人" in blk2["block"], "块里带白板最后一句主人原话（北京时间）", fails)
    check("inbox 3" in blk2["block"] and "冲突 1" in blk2["block"], "块里带「没收」计数", fails)

    # 5) 过期/错号要报错
    try:
        resume.fetch_row(store, "blk不存在", 1)
        check(False, "不存在的块要 KeyError", fails)
    except KeyError:
        check(True, "不存在的块报 KeyError", fails)
    try:
        resume.fetch_row(store, blk["block_id"], 999)
        check(False, "seq 越界要 KeyError", fails)
    except KeyError:
        check(True, "seq 越界报 KeyError", fails)

    # 6) 预算极小也不能崩
    tiny = resume.build_block(store, budget=60)
    check(tiny["bytes"] <= 60, "预算 60 字节也守住（%d）" % tiny["bytes"], fails)

    print("")
    if fails:
        print("失败 %d 项" % len(fails))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
