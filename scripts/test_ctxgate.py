# -*- coding: utf-8 -*-
"""16 KB 闸门（ctxgate）的确定性测试：不联网、不建库。

守四件事（2026-12-13，0.6.58 借鉴 mksglu/context-mode 的「读文件超 16 KB 就改走索引」）：
1. 不超阈值时**一个字都不改**——闸门必须是纯加法，不然会把短条目也削掉；
2. 超阈值时只留开头、给指针，指针里的 id 和 next_offset 能真的把原文拼回来；
3. 按字节算不按字符算（中文 3 字节/字），且不在多字节字符中间截断；
4. ctx.on=0 时彻底退回旧行为（整段回传）。

跑法：python scripts/test_ctxgate.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mnemo import ctxgate, resume  # noqa: E402


class _DB:
    def __init__(self, pol):
        self._pol = pol

    def policy(self):
        return self._pol


class _Store:
    def __init__(self, pol, mem):
        self.db = _DB(pol)
        self._mem = mem

    def get(self, mid, touch=True):
        return self._mem.get(mid)


def check(cond, msg, fails):
    if cond:
        print("PASS  " + msg)
    else:
        print("FAIL  " + msg)
        fails.append(msg)


def main() -> int:
    fails = []
    pol = {"ctx.on": 1, "ctx.gate_bytes": 16384, "ctx.head_bytes": 1024, "resume.row_cap": 2048}

    small = "短条目：主人 49 岁。"
    long_body = "这是一条很长的画像。" * 2000          # 约 18000 汉字 / 54000 字节
    mem = {
        "mem_s": {"id": "mem_s", "title": "短条", "content": small, "kind": "fact", "state": "active"},
        "mem_l": {"id": "mem_l", "title": "长条", "content": long_body, "kind": "doc_chunk", "state": "active"},
    }
    store = _Store(pol, mem)

    # 1) 短条目：一个字都不动
    it = dict(mem["mem_s"])
    hit = ctxgate.apply(store, it)
    check(hit is False, "短条目不被拦（apply 返回 False）", fails)
    check(it["content"] == small, "短条目正文一字未改", fails)
    check("gated" not in it, "短条目不挂 gated 标记", fails)

    # 2) 长条目：只给开头 + 指针
    it = dict(mem["mem_l"])
    hit = ctxgate.apply(store, it)
    body = it["content"]
    check(hit is True, "长条目被拦（apply 返回 True）", fails)
    check(it.get("gated") is True, "长条目挂 gated 标记", fails)
    check(it["total_bytes"] == len(long_body.encode("utf-8")), "total_bytes 报原文全字节", fails)
    head = body.split("\n…【这条被拦下了")[0]
    check(len(head.encode("utf-8")) <= 1024, "只留开头 ≤ head_bytes（%d 字节）" % len(head.encode("utf-8")), fails)
    check("mem_l" in body, "指针里带记忆 id", fails)
    check(long_body.startswith(head), "开头就是原文开头（没被改写）", fails)

    # 3) 续取：指针里的 offset 能把全文拼回来
    parts = [head]
    off = it["next_offset"]
    guard = 0
    while off is not None and guard < 60:
        nxt = resume.fetch_by_id(store, "mem_l", offset=off)
        parts.append(nxt["text"])
        off = nxt["next_offset"]
        guard += 1
    check("".join(parts) == long_body,
          "按 id 续取拼回来等于原文（%d 页，首段 %d 字节）" % (guard + 1, it["head_bytes"]), fails)

    # 4) 多字节不截断：任意 head_bytes 都要能解码
    ok = True
    for hb in (3, 7, 61, 999):
        txt, note = ctxgate.gate_text(long_body, mid="mem_l", head_bytes=hb)
        head2 = txt.split("\n…【")[0]
        try:
            head2.encode("utf-8").decode("utf-8")
        except UnicodeDecodeError:
            ok = False
        if len(head2.encode("utf-8")) > hb:
            ok = False
    check(ok, "head_bytes 取 3/7/61/999 都不越界、不切成半个汉字", fails)

    # 5) 总闸关掉 → 退回旧行为
    off_pol = dict(pol, **{"ctx.on": 0})
    store_off = _Store(off_pol, mem)
    it = dict(mem["mem_l"])
    check(ctxgate.apply(store_off, it) is False, "ctx.on=0 时长条也不拦", fails)
    check(it["content"] == long_body, "ctx.on=0 时正文原样返回", fails)

    # 6) 边界：正好等于阈值不拦，多 1 字节才拦
    edge = "a" * 16384
    check(ctxgate.need_gate(edge, gate_bytes=16384) is False, "正好 16384 字节不拦", fails)
    check(ctxgate.need_gate(edge + "a", gate_bytes=16384) is True, "16385 字节才拦", fails)

    # 7) 坏输入不崩：没有正文 / 没有 id
    check(ctxgate.apply(store, {"id": "x"}) is False, "没有正文不拦也不崩", fails)
    check(ctxgate.apply(store, {"content": long_body}) is False, "没有 id 不拦（指针无处可指）", fails)

    # 8) 批量
    items = [dict(mem["mem_s"]), dict(mem["mem_l"]), dict(mem["mem_l"])]
    n = ctxgate.apply_all(store, items)
    check(n == 2, "批量拦下 2 条（%d）" % n, fails)

    print("")
    if fails:
        print("失败 %d 项" % len(fails))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
