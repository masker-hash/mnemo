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
# 2026-12-12（T36）：分隔符补反引号 —— 实测「- 新密码：`zg76113`」因为"："后面跟的是 `，
# 原来的字符类里没有 `，整句直接漏掉。
_LABELED = re.compile(
    r"(?i)"
    r"(?P<label>密码|口令|验证码|passwd|password|pwd|token|api[\s_-]?key|apikey|"
    r"access[\s_-]?key|secret[\s_-]?key|secretkey|密钥|私钥|凭证)"
    r"(?P<sep>\s*[:：=]\s*[\"'「『`]?|\s*(?:改成了|改成|改为|改到|改了|变更了|变更|换成|替换成|设为|设置为|是|为)\s*[\"'「『`]?|\s+[\"'「『`]?|[\"'「『`])"
    r"(?P<val>[A-Za-z0-9!@#$%^&*._~+/=?\uFF1F\u002d\uFF10-\uFF19\uFF21-\uFF3A\uFF41-\uFF5A]{6,64})"
)

# 2026-12-12（T36）：智谱这类「32 位十六进制 . 一段 base64」的 key 形态。
# 实测库里 `智谱 GLM-4.7-Flash key：01e28d3e…4Xv7PnTy94JdnMUT` 整条漏检，
# 因为它是"key"（英文标签，原规则只认 api_key/secret_key）+ 全角冒号 + 这种形状。
# 这条不看标签，只看形状：32hex + "." + 10 位以上大小写混合，几乎不可能是别的东西。
_KEY_SHAPE = re.compile(
    r"(?<![0-9a-fA-F])[0-9a-f]{32}\.[A-Za-z0-9]{10,64}"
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

# 2026-12-12（T36）：同一句里提到「密码/口令」，还带着反引号包的**密码样**串 → 遮它。
# 漏的原话：「密码是我改的，你原来那个 `761103?zg` 跟控制台里存的」——
# 标签和值隔了半句，_LABELED 的"标签紧邻值"原则覆盖不到。
#
# 第一版写宽了，回扫 106 条里绝大多数是误伤，所以这里卡三件事：
#   1. 值只能是「字母数字 + ? ! 这类」，不含 / \ : . _ 和空格 —— 排除文件路径、
#      `mem_xxx` 这类 id、`~/.dsh-relay/mirror.ps1`、`test_12` 这种用例名；
#   2. 长度 6~24，且必须同时有字母和数字（纯词、纯号都不算密码）；
#   3. 「密码/口令」必须出现在这个反引号前 24 字之内，否则只是在讲流程。
_CN_PW_HINT = re.compile(r"(密码|口令)")
# 反引号联动也认 token / key（\b 保证不把 RuleKey、keyboard 这类词算进来）：
# 漏的原话还有「WebUI token 改短（`71b447c59dec` → 好记的短串）」—— token 和值之间
# 隔了"改短（"，标签紧邻规则同样抓不到。
_SEC_HINT = re.compile(r"(密码|口令|密钥|\btoken\b)", re.I)
_BACKTICK = re.compile(r"`([^`]{1,64})`")
_BT_VALUE = re.compile(r"[A-Za-z0-9!@#$%^&*~+?\u002d\uFF1F]{6,24}")
_BT_WIN = 24

# 2026-12-12（T36）：账号名 + 空格 + 密码 的裸写法，例如
# 「Tailscale现在打开了 。Lucky 的是 ZG zg?761103」——没有标签、没有反引号，
# 前面任何规则都抓不到。只认 ZG 这个账号名（这是 NAS 上实际用的那个），
# 值必须是 6~24 位、同时含字母和数字、且不含点斜杠（避免吃掉 IP、域名、路径）。
_USER_PW = re.compile(r"(?i)\b(ZG)\s+(?P<val>[A-Za-z0-9?\u002d]{6,24})")

MASK = "***"


def _mask_backtick_near_cn(text: str, kinds: list[str]) -> str:
    """句内联动：有「密码」字样 + 反引号密码样值（且窗口够近）→ 遮值。"""
    parts = re.split(r"([。！？\n])", text)
    for i in range(0, len(parts), 2):
        s = parts[i]
        if not s or not _SEC_HINT.search(s):
            continue

        def rep(m: re.Match) -> str:
            v = m.group(1)
            before = s[max(0, m.start() - _BT_WIN):m.start()]
            if not _SEC_HINT.search(before):
                return m.group(0)
            if (not _BT_VALUE.fullmatch(v)
                    or not any(c.isdigit() for c in v) or not any(c.isalpha() for c in v)):
                return m.group(0)
            kinds.append("backtick-near")
            return "`" + MASK + "`"

        parts[i] = _BACKTICK.sub(rep, s)
    return "".join(parts)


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

    def _keyshape(m: re.Match) -> str:
        kinds.append("key-shape")
        return MASK

    def _user_pw(m: re.Match) -> str:
        v = m.group("val")
        if not (any(ch.isdigit() for ch in v) and any(ch.isalpha() for ch in v)):
            return m.group(0)
        kinds.append("user-pw")
        return m.group(1) + " " + MASK

    out = _PEM.sub(_pem, text)
    out = _BEARER.sub(_bearer, out)
    out = _CMD_PW.sub(_cmd_pw, out)
    out = _PREFIXED.sub(_prefixed, out)
    out = _KEY_SHAPE.sub(_keyshape, out)
    out = _URL_CRED.sub(_url_cred, out)
    out = _SECRET_EQ.sub(_secret_eq, out)
    out = _LABELED.sub(_labeled, out)
    out = _mask_backtick_near_cn(out, kinds)
    out = _USER_PW.sub(_user_pw, out)
    return out, kinds
