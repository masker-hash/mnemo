# -*- coding: utf-8 -*-
"""脱敏器的中文/反引号用例（T36，2026-12-12）。

起因：`python -m mnemo.secret_audit` 在 45403 行上报「命中 0」，可库里明明还有明文：
  - `智谱 GLM-4.7-Flash key：01e28d3e…4Xv7PnTy94JdnMUT`（英文 key + 全角冒号 + 32hex.base64）
  - `- 新密码：`zg76113``（分隔符后面是反引号，原字符类没有 `）
  - `你原来那个 `761103?zg``（标签和值隔了半句，靠"紧邻"抓不到）

第一版把「key」「反引号+密码」放宽后，回扫 106 条、绝大多数是误伤（SQL 的 key=、
RuleKey、路径、`mem_xxx` 这种 id）。所以本文件后半段专门钉"不许动"的样本：
脱敏是不可逆的，写坏了就是把记忆吃掉。

跑法：python scripts/test_redact_cn.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo.redact import redact_credentials as rc   # noqa: E402

CASES = [
    # (原话, 是否应改动, 说明)
    ("智谱 GLM-4.7-Flash key：01e28d3e5d3d41da903340f61316a958.4Xv7PnTy94JdnMUT 你试试", True,
     "key-shape：32hex.base64 形状直接认"),
    ("密码已经改好，现在生效。 - 新密码：`zg76113`（用户名仍是 `zg`）", True,
     "分隔符后是反引号"),
    ("密码是我改的，你原来那个 `761103?zg` 跟控制台里存的", True,
     "backtick-near：同句有「密码」+ 密码样值"),
    ("token: ghp_abcdefghijklmnopqrstuvwxyz0123456789", True, "固定前缀"),
    ("api_key=sk-1234567890abcdefghij", True, "固定前缀"),
    ("密码改为zg76113", True, "「改为」也是分隔词（原规则只认改成/改了）"),
    ("WebUI token 改短（`71b447c59dec` → 好记的短串）", True,
     "token 和值之间隔了「改短（」，靠反引号联动"),
    ("Tailscale现在打开了 。Lucky 的是 ZG zg?761103", True,
     "账号名+空格+密码的裸写法"),
    ("python -m mnemo.secret_audit 在 45403 行上报命中 0", False,
     "纯数字/纯英文的散句不许动"),
    # 以下是不许误伤的：写坏了等于把记忆内容吃掉
    ("密码规则是 8 位含数字，别忘大写", False, "描述性内容"),
    ("token ranking 在评测里叫 present", False, "纯字母技术词"),
    ("这个 key 是公开的，随便看", False, "提到 key 但没有值"),
    ("密码在 PC 的 `~/.dsh-relay/mirror.ps1` 第 7 行", False, "路径不是密码"),
    ("权重：`DELETE FROM policy WHERE key='daily_weight'` 即回到 1.0", False,
     "SQL 里的 key='...'"),
    ("（RuleKey `J7LCnJAMTg4oeU4p`）新增子规则 Key `wolrrgdv9g65f7o`", False,
     "规则 id 不是凭据"),
    ("一条明文密码打码归档：`mem_344fa137a39e47b0` 原标题 `NAS 的 SSH 账号 ZG 密码 7611`", False,
     "记忆 id / 旧标题"),
    ("单测 `test_12`：缺任一项即 fail", False, "用例名"),
    ("普通一句话，里面没有任何凭据，只是提到恰好两个字", False, "无关句"),
]


def main() -> int:
    ok = 0
    for text, want, why in CASES:
        out, kinds = rc(text)
        changed = out != text
        good = changed == want
        ok += good
        print(f"{'PASS' if good else 'FAIL'} {why} | {kinds} | {out[:64]}")
    print(f"\n{ok}/{len(CASES)} 通过")
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
