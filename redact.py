"""写入侧凭据脱敏（P2.24）。

背景：2026-11-25 在库里查出 10 条明文含 NAS 密码（含同一密码的几种写法变体）、
2 条含 bearer token，都是历史对话里「主人说：密码 xxx」被原样存下来的。
事后清理只解决当下，下次同一句话还会存进去 —— 所以把掩码挪到写入路径上。

设计原则（都是为了避免"打码打过头反而损坏记忆"）：
1. 只有在「标签 + 紧邻值」时才动手（密码 / token / api_key 后面紧跟一串凭证样字符），
   不碰「密码规则是 8 位含数字」这类描述性内容。
2. 命中就整体换成 ***，不保留前几位 —— 8 位密码露前 6 位等于没遮。
3. 返回命中的类型名（只用于 oplog 计数），不回传原值。
4. 脱敏放在 normalize / 摘要之后再也不需要补丁：调用方保证掩码先于 hash、embed、entities。
"""
from __future__ import annotations

import re

# 标签 + 紧邻值。值限定为凭证字符集（含 ? 以覆盖 zg?761103 这种，长度 6~64）。
_LABELED = re.compile(
    r"(?i)"
    r"(?P<label>密码|口令|验证码|passwd|password|pwd|token|api[\s_-]?key|apikey|"
    r"access[\s_-]?key|secret[\s_-]?key|secretkey|密钥|私钥|凭证)"
    r"(?P<sep>\s*[:：=]\s*[\"'「『]?|\s*(?:改成了|改成|改了|变更了|变更|换成|设为|设置为|是|为)\s*[\"'「『]?|\s+[\"'「『]?|[\"'「『])"
    r"(?P<val>[A-Za-z0-9!@#$%^&*._~+/=?\uFF1F\u002d\uFF10-\uFF19\uFF21-\uFF3A\uFF41-\uFF5A]{6,64})"
)

# 裸 secret=value 形态：必须带显式分隔符才动手，
# 避免误伤 "secret weapon" / "secret sauce" 这类普通英文短语。
_SECRET_EQ = re.compile(
    r"(?i)(?P<label>\bsecret)\s*[:：=]\s*"
    r"(?P<val>[A-Za-z0-9!@#$%^&*._~+/=?\u002d]{6,64})"
)

# 连接串内嵌凭据：scheme://user:password@host —— 只遮 password 段
_URL_CRED = re.compile(r"(?P<scheme>[a-z][a-z0-9+.\u002d]*://)(?P<user>[^:/@\s]+):(?P<val>[^@\s]{4,64})@")

# PEM 私钥块：整块替换，避免只啃掉 BEGIN 头留下半截标记
_PEM = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)

# 有固定前缀、本身即凭据形态的串
_PREFIXED = re.compile(
    r"(?i)(?:(?:sk-|ghp_|gho_|ghu_|ghs_|xox[abprs]-|AKIA[0-9A-Z]{12,}|"
    r"mgw-|cfut_|glpat-)[A-Za-z0-9._\u002d]{8,}|hf_[A-Za-z0-9]{20,}|"
    r"psn_ro_[A-Za-z0-9._\u002d]{6,}|desk_[0-9a-f]{16,})"
)

# 2026-12-07（T-332）：命令行里传密码的形态。
# 这是存量 118 条漏网的根因——原话是「ssh -pw <密码> -batch 用户名@主机」，
# 前后没有「密码/token」这种标签，_LABELED 认不出来，于是原样入库。
# 只认这几个几乎不会误伤的开关；不碰 ssh 自己的 -p（那是端口号）。
_CMD_PW = re.compile(
    r"(?i)(?P<flag>sshpass\s+-p\s+|(?<![\w-])-pw\s+|--password[=\s]+|--passwd[=\s]+|"
    r"--pw[=\s]+|(?<![\w-])-password[=\s]+)"
    r"(?P<val>[\"']?[A-Za-z0-9!@#$%^&*._~+/=?\u002d]{4,64}[\"']?)"
)

# Bearer 头
_BEARER = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\u002d]{12,}")

MASK = "***"


def redact_credentials(text: str) -> tuple[str, list[str]]:
    """返回 (脱敏后文本, 命中类型名列表)。命中类型不含原值。"""
    if not text:
        return text, []
    kinds: list[str] = []

    def _bearer(m: re.Match) -> str:
        kinds.append("bearer")
        return "Bearer " + MASK

    def _prefixed(m: re.Match) -> str:
        kinds.append("prefixed")
        return MASK

    def _labeled(m: re.Match) -> str:
        # 纯字母的值是技术词（token ranking / present / incorrect），不是凭据
        _v = m.group("val")
        if _v.isalpha() or _v.startswith("/") or _v.startswith("\\"):
            return m.group(0)
        kinds.append(m.group("label").lower())
        return m.group("label") + (m.group("sep") or "") + MASK

    def _secret_eq(m: re.Match) -> str:
        kinds.append("secret")
        return m.group("label") + "=" + MASK

    def _url_cred(m: re.Match) -> str:
        kinds.append("urlcred")
        return m.group("scheme") + m.group("user") + ":" + MASK + "@"

    def _pem(m: re.Match) -> str:
        kinds.append("pem")
        return MASK + "（私钥块已脱敏）"

    def _cmd_pw(m: re.Match) -> str:
        _bare = m.group("val").strip("\"'")
        # 纯数字且短（22 / 2222 这种）多半是端口，不是密码，放过
        if _bare.isdigit() and len(_bare) <= 5:
            return m.group(0)
        kinds.append("cmd-pw")
        return m.group("flag") + MASK

    out = _PEM.sub(_pem, text)
    out = _BEARER.sub(_bearer, out)
    out = _CMD_PW.sub(_cmd_pw, out)
    out = _PREFIXED.sub(_prefixed, out)
    out = _URL_CRED.sub(_url_cred, out)
    out = _SECRET_EQ.sub(_secret_eq, out)
    out = _LABELED.sub(_labeled, out)
    return out, kinds
