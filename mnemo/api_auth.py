"""令牌与授权层：谁在调用、能不能写、能看谁的白板。

2026-12-12（结构收口第六刀）：从 api.create_app 里搬出来，做成 Identity 类。

原来 auth / scoped / guard_read / guard_write / guard_talker / bind_talker 六个函数
以闭包形式埋在两千行路由里，几乎每个接口都 Depends 它们——想核对"到底谁能写"
要通读全文。现在实现只有一份，api.py 里保留同名别名，路由上的 Depends 一字不改。

范围只到「令牌判定与授权」。端名识别（client_of / _client_of_raw）仍留在 api.py：
它靠 IP 映射和 UA 解析，和鉴权是两件事，混进来只会让这一层变模糊。
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from .config import Settings

log = logging.getLogger("mnemo.api_auth")


class Identity:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # 分区令牌文件（默认与库同目录的 acl_tokens.json）
        self._acl_path = os.environ.get("MNEMO_ACL_FILE") or str(
            Path(settings.db_path).parent / "acl_tokens.json")
        self._acl_state: dict[str, Any] = {"mtime": None, "tokens": []}
        self.extra_tokens = self._load_extra_tokens()
        if self.extra_tokens:
            log.info("extra-tokens loaded: %s", ", ".join(sorted(self.extra_tokens.values())))

    def _load_extra_tokens(self) -> dict:
        """2026-12-06（T-248）：一个客户端一枚钥匙，钥匙本身就能说明「我是谁」。

        起因：AutoClaw 和 CodeBuddy 都在同一台电脑上，来源地址一样，浏览器标识
        一个 "node" 一个 "undici"，靠这两样分不开，「谁在用」页上糊成一团 "pc"。
        这里读 /data/extra_tokens.json（{"autoclaw": "<令牌>", ...}）。
        专属令牌的权限等同主令牌，只是多带一个名字——这是主人自己机器上的分工。
        """
        _p = os.environ.get("MNEMO_EXTRA_TOKENS_FILE") or str(
            Path(self.settings.db_path).parent / "extra_tokens.json")
        try:
            _obj = json.loads(Path(_p).read_text(encoding="utf-8"))
            return {str(v).strip(): str(k).strip().lower() for k, v in _obj.items() if v}
        except Exception:
            return {}

    def auth(self, request: Request) -> None:
        if not self.settings.auth_required:
            return
        if not self.settings.token:
            # 没设 token 时只允许本机访问，避免把记忆库裸奔到局域网
            client = request.client.host if request.client else ""
            if client in ("127.0.0.1", "::1", "localhost"):
                return
            raise HTTPException(status_code=403, detail="MNEMO_TOKEN 未配置，仅允许本机访问")
        token = ""
        authz = request.headers.get("authorization", "")
        if authz.lower().startswith("bearer "):
            token = authz[7:].strip()
        token = token or request.headers.get("x-mnemo-token", "") or request.query_params.get("token", "")
        if token and token in self.extra_tokens:
            # 专属令牌：认人但不降权，名字留给后面的记账用
            try:
                request.state.mnemo_client = self.extra_tokens[token]
            except Exception:
                pass
            return
        if not token or not hmac.compare_digest(token, self.settings.token):
            # 2026-12-06（T-247）：客户端报「认证失败」时，光看 401 猜不出来是令牌错、
            # 还是把 "Bearer " 一起粘进了令牌框（那样会变成 Bearer Bearer ...）。
            # 只记长度、前 4 位和请求头长什么样，整串令牌绝不落日志。
            try:
                log.warning("mcp-auth-fail len=%d head=%r authz_head=%r xmnemo=%r ua=%r path=%s",
                            len(token), token[:4], authz[:16],
                            (request.headers.get("x-mnemo-token") or "")[:4],
                            (request.headers.get("user-agent") or "-")[:40],
                            request.url.path)
            except Exception:
                pass
            raise HTTPException(status_code=401, detail="令牌不对（invalid token）：请求头要带 Authorization: Bearer <令牌>。令牌在库的面板首页能看到，忘了就重启时重新设一个。")

    def _acl_tokens(self) -> list[dict[str, Any]]:
        try:
            mtime = os.stat(self._acl_path).st_mtime
        except OSError:
            return []
        if mtime != self._acl_state.get("mtime"):
            try:
                with open(self._acl_path, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                self._acl_state["tokens"] = [t for t in (data.get("tokens") or []) if t.get("token")]
                self._acl_state["mtime"] = mtime
            except Exception:
                log.exception("acl file load failed: %s", self._acl_path)
                return list(self._acl_state.get("tokens") or [])
        return list(self._acl_state.get("tokens") or [])

    def _bearer(self, request: Request) -> str:
        authz = request.headers.get("authorization", "")
        token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
        return token or request.headers.get("x-mnemo-token", "") or request.query_params.get("token", "")

    def scoped(self, request: Request) -> dict[str, Any]:
        """主令牌＝全权；acl_tokens.json 里的＝只该 scope 读/写；其余一律 401。"""
        token = self._bearer(request)
        if self.settings.auth_required and self.settings.token and token and hmac.compare_digest(token, self.settings.token):
            return {"full": True, "name": "full", "scope": "", "talker": "",
                    "read": True, "write": True}
        for ent in self._acl_tokens():
            if token and hmac.compare_digest(str(ent.get("token")), token):
                # 2026-12-08：acl 里标了 "full": true 的令牌＝全权（等同主令牌），
                # 但可以单独吊销、单独换，专门给 MCP 客户端用。
                # 老的分区令牌（不带 full 字段）行为一字未变。
                if ent.get("full"):
                    return {"full": True, "name": str(ent.get("name") or "full-acl"),
                            "scope": "", "talker": str(ent.get("talker") or ""),
                            "read": True, "write": True}
                return {"full": False, "name": str(ent.get("name") or "scoped"),
                        "scope": str(ent.get("scope") or ""),
                        "talker": str(ent.get("talker") or ""),   # 绑定对象（谁的白板）
                        "read": bool(ent.get("read", True)),
                        "write": bool(ent.get("write", False))}
        self.auth(request)                      # 原来的门禁：401 / 403
        return {"full": True, "name": "local", "scope": "", "talker": "",
                "read": True, "write": True}

    def guard_read(self, info: dict[str, Any], scope: str | None) -> str | None:
        """分区令牌只能读自己的 scope；请求里指定别的 scope 直接 403。"""
        if info["full"]:
            return scope
        if not info["read"] or not info["scope"]:
            raise HTTPException(403, "scope token: read not allowed")
        if scope and scope not in ("", "default") and scope != info["scope"]:
            raise HTTPException(403, f"scope token 只允许 scope={info['scope']}")
        return info["scope"]

    def guard_write(self, info: dict[str, Any], scope: str) -> str:
        """分区令牌只能写自己的 scope；显式写别的 scope 直接 403。"""
        if info["full"]:
            return scope
        if not info["write"] or not info["scope"]:
            raise HTTPException(403, "scope token: write not allowed")
        if scope and scope not in ("", "default") and scope != info["scope"]:
            raise HTTPException(403, f"scope token 只允许写 scope={info['scope']}")
        return info["scope"]

    def guard_talker(self, info: dict[str, Any], talker: str | None,
                     all_talkers: bool) -> tuple[str | None, bool]:
        """令牌绑了对象（acl 里的 talker 字段）就只能看这一份白板（2026-11-27 #13）。

        archive / search / window / read 这些接口都能传 all=true 跨对象读。
        以前只靠调用方自觉按 talker 过滤，持令牌的人传 all=true 就能把别人的原话
        全捞走。现在改成服务端硬拦：绑定过的令牌，请求里的 talker 被覆盖、
        all=true 直接失效。
        没绑 talker 的令牌（主令牌、现役 persona 令牌）行为完全不变，不会影响现网。
        """
        bound = str(info.get("talker") or "").strip()
        if bound:
            return bound, False
        return talker, all_talkers

    def bind_talker(self, info: dict[str, Any], talker: str | None) -> str | None:
        """写侧：令牌绑了对象就只能往这一份里写（2026-11-27 #16）。

        读侧靠 guard_talker 拦，写侧原来没管——持令牌的人传别人的 talker 就能
        往别人档里塞东西，比读更危险（能伪造"她说过"）。这里同样覆盖。
        """
        bound = str(info.get("talker") or "").strip()
        if bound:
            return bound
        return talker
