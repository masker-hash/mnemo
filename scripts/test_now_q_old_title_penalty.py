# -*- coding: utf-8 -*-
"""时态题（「现在还…吗」）降旧状态标题的回归测试。

背景（2026-12-13）：题库 90→100 新增的 10 道题 @1 全没中、@3 有 8/10，金标都在第 2–4 位。
逐题诊断（容器里跑 diag_item.py 看 score/sim/通道）后，其中三道的形状完全一样：

  问「两边各有一台扫地机，扫的时间是一样的吗」→ 第 1 名「扫地机原计划（每天十点）」，
      真答案「扫地机新时间（改到七点半）」第 3；
  问「我原来设的每天十点扫地，现在还作数吗」→ 第 1 名还是「扫地机原计划」，gold 第 3；
  问「早先那台路由器，现在还挂着用吗」→ 第 1/2 名「路由器中间那代」「旧路由器退役」，
      真答案「路由器型号（BE6500）」第 4。

不是排序 bug：问句里的「原来/早先/还」让向量和字面都更贴「旧状态」那条（sim 0.65–0.69
对 0.60–0.62），而用户问「现在还…吗」要的是**现在那条**。所以加一道窄刀：
只在「现在还…吗」这类问句上、只按**标题**判旧，压一档（policy.now_q_old_title_penalty，默认 1.0＝关）。

本测试守四件事：
1. 键已登记在默认表里、值 1.0（默认不改行为）；
2. 源码里真的读这个键（防止登记了没人用，变成死键——见 test_policy_registered.py 的教训）；
3. NOW_Q_RE 只认「现在还…」这类问法，别把普通问句也带上；
4. OLD_STATE_TITLE_RE 认旧状态标题，但**不能**认「新时间/型号」这种现行条——误伤就直接把答案压下去。

跑法：python scripts/test_now_q_old_title_penalty.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mnemo.policy_defaults import DEFAULT_POLICY      # noqa: E402
from mnemo.storekit import NOW_Q_RE, OLD_STATE_TITLE_RE   # noqa: E402


def main() -> int:
    bad = []

    def check(name, ok, detail=""):
        if not ok:
            bad.append(name + ("：" + detail if detail else ""))

    # 1) 登记 + 默认不改行为
    check("默认表里有 now_q_old_title_penalty",
          "now_q_old_title_penalty" in DEFAULT_POLICY,
          "缺失")
    check("默认值是 1.0（不压）",
          DEFAULT_POLICY.get("now_q_old_title_penalty") == 1.0,
          repr(DEFAULT_POLICY.get("now_q_old_title_penalty")))

    # 2) 源码真的读
    score_src = (ROOT / "mnemo" / "search_score.py").read_text(encoding="utf-8")
    check("search_score.py 读这个键",
          'policy.get("now_q_old_title_penalty"' in score_src, "0 次出现")
    check("search_score.py 用了 _now_q 判定",
          "_sp._now_q" in score_src and "OLD_STATE_TITLE_RE" in score_src,
          "打分循环里没接上")

    # 3) 问句侧：该带的带上，不该带的不许带
    hit_q = [
        "我原来设的每天十点扫地，现在还作数吗",
        "早先那台路由器，现在还挂着用吗",
        "那个会员现在还自动续费吗",
        "现在还用不用手动备份",
        "这套流程如今还有效吗",
        "早年记的密码现在还能照着登吗",
    ]
    miss_q = [
        "两边各有一台扫地机，扫的时间是一样的吗",
        "我每月固定要交的钱，一共几笔",
        "NAS 的两块硬盘是什么型号",
        "上次备份是什么时候",
        "我们家的体重目标是多少",
    ]
    for q in hit_q:
        check("NOW_Q 应命中：" + q, bool(NOW_Q_RE.search(q)))
    for q in miss_q:
        check("NOW_Q 不该命中：" + q, not NOW_Q_RE.search(q))

    # 4) 标题侧：旧状态要认，现行条不许认（误伤=把答案自己压下去）
    old_t = ["扫地机原计划", "旧路由器退役", "路由器中间那代", "原来的作息", "上一代 NAS"]
    ok_t = ["扫地机新时间", "路由器型号", "NAS 硬件规格", "家里的路由器", "缴费这件事列过清单"]
    for t in old_t:
        check("OLD_STATE 应命中标题：" + t, bool(OLD_STATE_TITLE_RE.search(t)))
    for t in ok_t:
        check("OLD_STATE 不该命中标题：" + t, not OLD_STATE_TITLE_RE.search(t))

    if bad:
        for b in bad:
            print("[FAIL] " + b)
        print("\n%d 项失败" % len(bad))
        return 1
    print("OK: 键已登记且默认关；NOW_Q 命中 %d 句 / 不命中 %d 句；OLD_STATE 命中 %d 个旧标题 / 不碰 %d 个现行标题"
          % (len(hit_q), len(miss_q), len(old_t), len(ok_t)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
