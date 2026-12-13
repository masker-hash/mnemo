# -*- coding: utf-8 -*-
"""「记忆自己声明的问法」进索引（0.6.60）的确定性测试：不联网、不建库。

守四件事：
1. 正文里「问法：A、B、C」的每一段都进了 questions；
2. 太短/太长/纯数字的段被丢掉（别把标点残片和「1」当问法）；
3. 没有问法行时行为与旧版一致（标题 + 标签 + 实体照进）；
4. 健康类口语词（身体/毛病/血压…）在正文命中时进索引——这是画像卡能答
   「我身体有什么毛病」的前提。

跑法：python scripts/test_questions_declared.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mnemo.questions import _declared_questions, build_questions  # noqa: E402

CARD = (
    "49 岁、身高 180cm、体重 90kg，室内设计师，育有一名小学一年级子女；"
    "患高血压、高血糖，近期有老花眼、晨起口干口苦、严重打鼾；现居成都郫都红光。\n"
    "问法（怎么问都答这条）：我多大、我今年多大、我干什么工作、我身体有什么毛病、、1、"
    "这一段故意写得非常非常长超过二十四个字用来验证长度上限确实会被丢掉、我住哪儿。"
)


def check(cond, msg, fails):
    if cond:
        print("PASS  " + msg)
    else:
        print("FAIL  " + msg)
        fails.append(msg)


def main() -> int:
    fails = []

    # 1) 声明式问法
    qs = _declared_questions(CARD)
    check("我多大" in qs, "「我多大」进问法", fails)
    check("我干什么工作" in qs, "「我干什么工作」进问法", fails)
    check("我身体有什么毛病" in qs, "「我身体有什么毛病」进问法", fails)
    check("我住哪儿" in qs, "括号全角标点不会把最后一段吞掉（我住哪儿）", fails)

    # 2) 噪声过滤
    check("1" not in qs, "纯数字「1」被丢掉", fails)
    check(not any("超过二十四个字" in x for x in qs), "超过 24 字的段被丢掉", fails)
    check(all(2 <= len(x) <= 24 for x in qs), "所有问法都在 2~24 字（%s）" % [len(x) for x in qs], fails)
    check("" not in qs, "空段不出现（连续顿号）", fails)
    check(len(qs) <= 20, "上限 20 条（实际 %d）" % len(qs), fails)

    # 3) 没有问法行 → 退化成标题 + 标签
    plain = build_questions("NAS 备份策略", "四盘位，每周日全量备份，其余增量。", '["备份"]', "")
    check("NAS 备份策略" in plain, "无问法行时标题仍在索引", fails)
    check("备份" in plain, "无问法行时标签仍在索引", fails)
    check(_declared_questions("这条没有问法行。") == [], "没有问法行返回空表", fails)
    check(_declared_questions("问法线索是判断这道题该不该走标题加成，不是声明") == [],
          "随口提到「问法」但没有冒号 → 不当声明（全库 372 条含这词）", fails)
    check(_declared_questions("问法（怎么问都答这条）：我多大") == ["我多大"],
          "带括号说明的声明行能认（14 字以内）", fails)

    # 4) 健康类口语词
    full = build_questions("画像｜人物与生活基本面", CARD, "", "")
    for w in ("身体", "毛病", "血压", "血糖"):
        check(w in full, "健康口语词「%s」进索引" % w, fails)
    check("我身体有什么毛病" in full, "整句问法也在索引里", fails)
    check(len(full) <= 900, "questions 总长仍受 900 字上限约束（%d）" % len(full), fails)

    print("")
    if fails:
        print("失败 %d 项" % len(fails))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
