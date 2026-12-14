# -*- coding: utf-8 -*-
"""extract_v2 的规则回归：只测「过程汇报识别」这一层，不联网、不碰库。

为什么单独有这条：future_utility 是启发式分数，模型还有一票 NOOP，两条都可能漏。
"本轮巡检 HEAD=4cf4381" 这种状态快照一旦进了长期记忆，明天就是错的，
所以加了一层确定性正则做兜底 —— 兜底规则最怕两件事：漏（快照混进去）和误杀（真事实被压掉）。
这个文件把两边都钉住，改规则时先跑它。

用法：python scripts/test_extract_rules.py  （失败退出码 1）
"""
import os
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
# 2026-12-14：改成按包导入。原来用 spec_from_file_location 按文件路径单独加载，
# extract_v2 里一旦出现 `from .ratelimit import ...` 这种包内相对导入就会
# ImportError: attempted relative import with no known parent package。
sys.path.insert(0, str(Path(HERE).resolve().parents[0]))
from mnemo import extract_v2 as ev2  # noqa: E402

# (文本, 是否应判为过程汇报)
CASES = [
    # --- 应命中：当天有效、明天过期的状态快照
    ("巡检时主仓 repo 为 4cf4381，工作区干净，远端 main 也是 4cf4381，两端 HEAD 相等。", True),
    ("巡检时 79 个跟踪文件逐 blob 全等，比前一天多了 1 个文件。", True),
    ("上一轮巡检已完成并通过 QQ 发送结果，ok:true，channel 为 qqo。", True),
    ("本轮巡检没有异常，未推送 QQ。", True),
    ("主仓 repo 的 HEAD 停在 0b7ac37，forgetting.py 和 maint_ops.py 两个改动还没提交。", True),
    ("第一轮 20 组测试全部失败，0/20。", True),
    ("判官测试结果为 14/20，即 70%。", True),
    ("判官测试结果：CompassJudger 准确率 14/20 = 70%。", True),
    ("截止目前已经改了 6 个文件。", True),
    # --- 不应命中：要留在长期记忆里的真事实
    ("主仓路径是 F:\\AI-WORK\\记忆库\\repo，分支为 main。", False),
    ("令牌只从 F:\\AI-WORK\\记忆库\\_secrets\\gh.token 读取，禁止打印，禁止写进任何文件。", False),
    ("GitHub 私有仓是 masker-hash/mnemo。", False),
    ("用户要求主仓那边由对方处理，助手不要动主仓。", False),
    ("智谱免费 30B 模型比 9B 模型慢 14 倍。", False),
    ("五个模型测下来，CompassJudger-32B 70% 是上限。", False),
    ("用户决定模型选择采用「全局生效」的方式。", False),
    ("CompassJudger-32B 是唯一把 complement 做对的（5/5）。", False),
]


def test_targets() -> int:
    """第二段的 target 校验：编造的 id 不许拿去改写/删除真记忆。

    背景：之前展示近邻 id 时截成 10 位，模型抄不全，UPDATE/DELETE 恒为 0。
    改成给全串之后，模型有可能编一个看起来合法的 id —— 那比"不 UPDATE"更危险，
    所以指不到真实近邻的 UPDATE 降回 ADD、DELETE 降为 NOOP。
    """
    scored = [
        {"cand": {"text": "A"}, "gates": {}, "similar": [{"id": "mem_real0001"}]},
        {"cand": {"text": "B"}, "gates": {}, "similar": [{"id": "mem_real0002"}]},
        {"cand": {"text": "C"}, "gates": {}, "similar": [{"id": "mem_real0003"}]},
    ]

    def fake_llm(settings, prompt, text, max_tokens=1200, timeout=90.0):
        return ('[{"idx":0,"action":"UPDATE","target":"mem_bogus999"},'
                '{"idx":1,"action":"UPDATE","target":"mem_real0002"},'
                '{"idx":2,"action":"DELETE","target":"mem_nope"}]', 1, 1)

    orig = ev2._llm
    ev2._llm = fake_llm
    try:
        out = ev2.decide(object(), scored)
    finally:
        ev2._llm = orig
    bad = 0
    ok0 = out[0]["action"] == "ADD" and "invalid_target" in out[0]["reason"]
    ok1 = out[1]["action"] == "UPDATE" and out[1]["target"] == "mem_real0002"
    ok2 = out[2]["action"] == "NOOP"
    for name, ok in (("编造的 UPDATE→ADD", ok0), ("合法 UPDATE 保留", ok1), ("编造的 DELETE→NOOP", ok2)):
        if not ok:
            bad += 1
            print("FAIL %s（实际 %s）" % (name, out))
    print("%d/3 通过（target 校验）" % (3 - bad))
    return bad


def test_credentials() -> int:
    """safe 闸门 + 落库前掩码。这两条是"凭据绝不入库"的最后一道，必须钉死。"""
    must_block = [
        "智谱 GLM-4.7-Flash 的 API key 是 01e28d3e5d3d41da903340f61316a95",
        "魔搭的密钥是 ms-979f41da-9b24-4f6a-897a-707b86031de8",
        "下面这条能否用：sk-abcdefghijklmnopqrstuvwx",
        "token: ghp_1234567890abcdefghijklmnopqrstuvwx",
        "密码：Fake-Pass-2026",
    ]
    must_pass = [
        "主仓路径是 F:\\AI-WORK\\记忆库\\repo，分支为 main。",
        "CompassJudger-32B 的延迟稳定在 1.3–1.7 秒。",
        "用户决定模型选择采用「全局生效」的方式。",
    ]
    bad = 0
    for t in must_block:
        if not ev2._CRED.search(t):
            bad += 1
            print("FAIL 漏放凭据: %s" % t[:50])
            continue
        masked = ev2.mask_cred(t)
        if ev2._CRED.search(masked):
            bad += 1
            print("FAIL 掩码没盖住: %s -> %s" % (t[:40], masked[:60]))
    for t in must_pass:
        if ev2._CRED.search(t):
            bad += 1
            print("FAIL 误杀: %s" % t[:50])
    print("%d/%d 通过（凭据闸门+掩码）" % (len(must_block) + len(must_pass) - bad,
                                        len(must_block) + len(must_pass)))
    return bad


def test_stage2_coverage() -> int:
    """第二段的覆盖性：模型没答的候选不许被静默判成 NOOP。

    背景：原来 `body[:3000]` 硬截断，8 条一批正好顶到上限，最后几条候选整块被切掉，
    模型从没见过它，兜底却写成 NOOP —— 实测 63 条里 22 条（35%）是这么丢的。
    现在按字符预算分批 + 没答的逐条重问，仍没答的标 unjudged。
    """
    bad = 0
    long_text = "很长的候选正文" * 40
    scored = [{"cand": {"text": long_text}, "gates": {},
               "similar": [{"id": "mem_%04d" % j} for j in range(3)]} for _ in range(10)]
    calls = []

    def fake_llm(settings, prompt, text, max_tokens=1200, timeout=90.0):
        calls.append(text)
        idxs = [int(x.split(")")[0]) for x in text.split("\n") if ") 候选：" in x]
        # 首轮故意只答第一个（模拟模型偷懒/漏项）
        if len(idxs) > 1:
            return ('[{"idx":%d,"action":"ADD","target":""}]' % idxs[0], 1, 1)
        return ('[{"idx":%d,"action":"ADD","target":""}]' % idxs[0], 1, 1)

    orig = ev2._llm
    ev2._llm = fake_llm
    try:
        out = ev2.decide(object(), scored)
    finally:
        ev2._llm = orig

    if len(out) != 10:
        bad += 1
        print("FAIL 漏条：只返回 %d 条" % len(out))
    unj = [v for v in out if v.get("reason") == "unjudged"]
    if unj:
        bad += 1
        print("FAIL 有 %d 条仍未被判（应逐条重问后全覆盖）" % len(unj))
    # 每条候选都被完整地喂过一次：块不能只有"候选："没有"相似记忆："
    for body in calls:
        if body.count(") 候选：") != body.count("相似记忆："):
            bad += 1
            print("FAIL 有候选被截断（候选 %d 个，相似记忆 %d 个）"
                  % (body.count(") 候选："), body.count("相似记忆：")))
            break
    print("%d/3 通过（第二段覆盖性）" % (3 - bad))
    return bad


def test_finalize() -> int:
    """确定性规则的优先级：safe > 过程汇报 > 近重复 > 分数闸。"""
    cases = [
        # (模型动作, gates, 期望动作, 说明)
        ("ADD", {"safe": False, "future_utility": 0.9, "factual": 1.0}, "DROP_SAFE", "凭据先挡"),
        ("ADD", {"safe": True, "process_report": "HEAD 为 4cf4381",
                 "future_utility": 0.9, "factual": 1.0}, "NOOP", "过程汇报压回"),
        ("ADD", {"safe": True, "top_sim": 0.83, "future_utility": 0.9, "factual": 1.0},
         "NOOP", "近重复不 ADD"),
        ("ADD", {"safe": True, "top_sim": 0.71, "future_utility": 0.9, "factual": 1.0},
         "ADD", "0.71 允许 ADD（同一主题不同精度）"),
        ("ADD", {"safe": True, "top_sim": 0.2, "future_utility": 0.2, "factual": 1.0},
         "DROP_GATE", "未来价值太低"),
        ("ADD", {"safe": True, "top_sim": 0.2, "future_utility": 0.9, "factual": 0.5},
         "DROP_GATE", "quote 对不上原文"),
        ("UPDATE", {"safe": True, "top_sim": 0.83, "future_utility": 0.9, "factual": 1.0},
         "UPDATE", "近重复闸只管 ADD，不改写 UPDATE"),
        ("NOOP", {"safe": True, "top_sim": 0.9, "future_utility": 0.9, "factual": 1.0},
         "NOOP", "本来就 NOOP 的不动"),
    ]
    bad = 0
    for act, g, want, desc in cases:
        got = ev2.finalize_action(act, dict(g))
        if got != want:
            bad += 1
            print("FAIL %-22s want=%s got=%s" % (desc, want, got))
    print("%d/%d 通过（确定性规则优先级）" % (len(cases) - bad, len(cases)))
    return bad


def main() -> int:
    bad = 0
    for text, want in CASES:
        got = bool(ev2.process_hit(text))
        if got != want:
            bad += 1
            print("FAIL want=%-5s got=%-5s %s" % (want, got, text[:60]))
    print("%d/%d 通过（过程汇报识别）" % (len(CASES) - bad, len(CASES)))
    bad += test_credentials()
    bad += test_targets()
    bad += test_stage2_coverage()
    bad += test_finalize()
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())