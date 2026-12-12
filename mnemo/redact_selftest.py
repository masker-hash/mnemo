# -*- coding: utf-8 -*-
"""redact 自检：跑 python -m mnemo.redact_selftest，全绿退出码 0。

来历：2026-12-04 一天之内在 redact 上发现并修了 5 处问题，
当时全是手工一条条试，没有回归网。这个文件就是那张网。
加规则时顺手加一条用例，别让修好的又坏回去。
"""
from __future__ import annotations

import sys

from mnemo.redact import redact_credentials as R

# (说明, 输入, 是否应命中)
CASES = [
    # —— 技术词不许误伤（这几条都真在库里翻过车）——
    ("tokenizer 技术词", "验文件里有没有 tokenizer_config 和 chat_template", False),
    ("maxTokens 字段", "每项 id/name/contextWindow/maxTokens", False),
    ("password_confirm 字段", "表单字段 password_confirm 和 passwordHint", False),
    ("token ranking 术语", "keyword：token ranking，纯关键词", False),
    ("present 字段值", "回读校验：ARK_API_KEY present: true", False),
    ("密钥后跟路径", "gpg 密钥 /share/Container/.backup-key(600)", False),
    ("HF_ENDPOINT 环境变量", "设 HF_ENDPOINT=https://hf-mirror.com", False),
    ("描述性文案", "密码规则是 8 位含数字", False),
    ("普通英文短语", "secret weapon 和 secret sauce", False),
    # —— 真凭据必须遮 —
    ("密码+改了+全角问号", "密码改了 Zg？7611xxxx", True),
    ("密码+空格分隔", "NAS 登录密码 zg7611xxxx", True),
    ("token 等号", "token=abc123def456ghi", True),
    ("api_key 冒号", "api_key: sk-abcdef123456", True),
    ("aria2 中文密钥", "端口 16800、密钥 Kfe4jf3Q、目录 F:\\Downloads", True),
    ("真 hf token", "hf_abcdefghijklmnopqrstuvwxyz0123456789", True),
    ("PEM 私钥块", "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", True),
    ("连接串内嵌密码", "mysql://root:pass1234@10.0.0.5:3306/db", True),
    ("Bearer 头", "Authorization: Bearer abcdef123456789xyz", True),
    ("验证码（一次性凭据也得遮）", "验证码 838291", True),
    ("验证码只是说法，不遮", "验证码这词本身没问题", False),
]


def main() -> int:
    bad = 0
    for name, text, want in CASES:
        out, kinds = R(text)
        got = bool(kinds)
        if got != want:
            bad += 1
            print("FAIL %-22s 期望命中=%-5s 实际=%s\n     输入 %s\n     输出 %s"
                  % (name, want, got, text[:60], out[:60]))
    print("%d 条用例，失败 %d 条" % (len(CASES), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
