"""页面与静态资源路由：/、/start、/help、/who、/panel、/star、/bench、/lib。

2026-12-12（结构收口第三刀）：从 api.create_app 里整段搬出来。
这一段不碰写路径、自己不做鉴权（页面带着令牌去问 /v1），只做三件事：
把 html 原样吐出去、把题库目录当只读静态站点、/start 读一次 store.stats()。
所以它跟路由、鉴权、写路径没有耦合，是 api.py 里最适合整段切走的一块。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse


def register_pages(app: FastAPI, *, store: Any, tools: list[dict[str, Any]]) -> None:
    """注册页面与静态资源路由。调用点保持原顺序（页面先注册，再注册 API）。"""
    base = Path(__file__).resolve().parent
    _PANEL_FILE = base / "panel.html"
    _HELP_FILE = base / "help.html"
    _WHO_FILE = base / "who.html"
    # 进站门面：2026-12-13 起是自研的 star3.html（纯 Canvas 2D、不引三方库）。
    # 旧的 star.html 与 lib/ 里两个脚本留在仓库里只为回滚，路由不再指它们。
    _STAR_FILE = base / "star3.html"
    # 旧页用的两个第三方脚本：白名单，别让它变成任意文件读取
    _STAR_LIB_ALLOW = {"three.min.js", "OrbitControls.js"}

    @app.get("/", response_class=HTMLResponse)
    def root() -> str:
        """进站首页＝星图（2026-12-12 决定：主人要的是"星图当门面"）。

        原来的文字版首页没删，挪到 /start：给排障用（一眼看条数、向量后端、接口清单），
        也给 star3.html 万一缺失时当兜底。
        """
        try:
            return _STAR_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            return index()

    @app.get("/start", response_class=HTMLResponse)
    def index() -> str:
        stats = store.stats()
        tools_html = "".join(f"<li><code>{t['name']}</code> — {t['description']}</li>" for t in tools)
        return f"""<!doctype html><meta charset="utf-8"><title>mnemo</title>
<style>body{{font:14px/1.7 -apple-system,Segoe UI,Roboto,sans-serif;max-width:860px;margin:40px auto;padding:0 18px;color:#222}}
h1{{font-size:22px}}code{{background:#f4f4f5;padding:1px 5px;border-radius:4px}}li{{margin:4px 0}}.k{{color:#666}}</style>
<h1>mnemo · 自托管长期记忆库</h1>
<p style="margin:14px 0 22px"><a href="/" style="display:inline-block;padding:10px 18px;border-radius:10px;background:#111827;color:#fff;text-decoration:none">→ 进入星图（3D，现在就是首页）</a>
<a href="/panel" style="margin-left:10px">管理面板</a></p>
<p class="k">单文件 SQLite（本地数据库文件）真源 · 向量+全文+图关联混合检索 · 自动遗忘 · 自我升级 · MCP（模型接入协议）/ REST（普通网页接口）双协议</p>
<p>当前：<b>{sum(stats['counts'].values())} 条记忆</b> / {sum(stats['edges'].values())} 条关联边 /
向量后端（检索插件） <code>{stats['vector_backend']}</code> / 模型（中文向量模型） <code>{stats['embed_model']}</code> / 模式 <code>{stats['embed_quality']}</code></p>
<h2>管理面板</h2>
<p><a href="/panel">打开管理面板（/panel）</a> — 图形化管理：浏览 / 检索 / 编辑 / 联想 / 遗忘 / 巩固 / 策略。</p>
<p><a href="/bench/">题库：测你自己的库、看别人跑出来多少（/bench/）</a> — 118 条语料、74 道题，点几下出分。</p>
<p><a href="/help">中文接口说明书（/help）</a> — 每条接口干嘛、要填什么，页面上能直接点“发送试试”。</p>
<h2>REST 接口（网页直接调用）</h2>
<ul><li><code>POST /v1/memories</code> 写入</li><li><code>POST /v1/search</code> 混合检索</li>
<li><code>POST /v1/associate</code> 联想</li><li><code>POST /v1/grow</code> 自我升级</li>
<li><code>POST /v1/gc</code> 自动遗忘分级</li><li><code>GET /v1/stats</code> 状态</li>
<li>接口文档 <code>/docs</code>（英文调试台，按钮含义：Authorize＝填令牌、Try it out＝试一试、Execute＝执行、Schemas＝数据结构）</li></ul>
<h2>MCP 工具（模型接入协议，地址 POST /mcp）</h2><ul>{tools_html}</ul>
<p class="k">鉴权（带令牌才能调用）：请求头里写 <code>Authorization: Bearer &lt;MNEMO_TOKEN&gt;</code>，或简写 <code>X-Mnemo-Token</code>（两种写法二选一，令牌就是部署时写在 <code>.env</code> 里的 MNEMO_TOKEN）</p>"""

    @app.get("/help", response_class=HTMLResponse)
    def help_page() -> str:
        """中文接口说明书（每条接口怎么填、能直接试）。"""
        try:
            return _HELP_FILE.read_text(encoding="utf-8")
        except OSError:
            return "<meta charset=utf-8><p>说明书文件 help.html 不在，先把它放回程序目录。</p>"

    @app.get("/who", response_class=HTMLResponse)
    def who_page() -> str:
        """谁在用记忆库（按端看检索留痕，中文页）。"""
        try:
            return _WHO_FILE.read_text(encoding="utf-8")
        except OSError:
            return "<meta charset=utf-8><p>页面文件 who.html 不在，先把它放回程序目录。</p>"

    @app.get("/panel", response_class=HTMLResponse)
    def panel() -> str:
        """管理面板（静态单页，数据接口仍走 /v1，需要 Bearer Token）。"""
        try:
            return _PANEL_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise HTTPException(status_code=500, detail="panel.html 缺失")

    @app.get("/star", response_class=HTMLResponse)
    def star_page() -> str:
        """星图（进站首页，同一份 star3.html）。单页自包含：
        数据只打 /v1/panel/graph（只读、走 auth），页面自己不写库。"""
        try:
            return _STAR_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise HTTPException(status_code=500, detail="star3.html 缺失")

    # ---------------------------------------------------------------- 题库（只读静态，21cy）
    # 题库是三个单文件网页 + 题目语料（v2/）+ 实测结果（results/），放在 mnemo/bench_site/。
    # 只读、不碰库、不需要令牌：它自己拿 /v1 去问（问的时候页面里填地址与令牌）。
    _BENCH_SITE = Path(__file__).resolve().parent / "bench_site"

    def _bench_resolve(rest: str) -> Path:
        base = _BENCH_SITE.resolve()
        p = (base / (rest or "index.html")).resolve()
        if p != base and base not in p.parents:
            raise HTTPException(status_code=400, detail="路径不合法")
        if p.is_dir():
            p = p / "index.html"
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="题库里没有这个文件")
        return p

    def _bench_media(name: str) -> str:
        low = name.lower()
        if low.endswith(".html"):
            return "text/html; charset=utf-8"
        if low.endswith(".json"):
            return "application/json"
        if low.endswith(".jsonl") or low.endswith(".txt") or low.endswith(".md"):
            return "text/plain; charset=utf-8"
        if low.endswith(".png"):
            return "image/png"
        return "application/octet-stream"

    @app.get("/bench", response_class=HTMLResponse)
    def bench_fix_slash() -> str:
        """题库首页固定带尾斜杠：否则页内相对链接会跑到站点根上去。"""
        return ('<meta charset="utf-8"><title>题库</title>'
                '<meta http-equiv="refresh" content="0;url=/bench/">'
                '<p style="font:15px/1.7 -apple-system,Segoe UI,sans-serif;padding:26px">'
                '正在打开题库…<a href="/bench/">点这里继续</a></p>')

    @app.get("/bench/", response_class=HTMLResponse)
    def bench_home() -> FileResponse:
        p = _bench_resolve("index.html")
        return FileResponse(str(p), media_type="text/html; charset=utf-8")

    @app.get("/bench/{rest:path}")
    def bench_file(rest: str) -> FileResponse:
        p = _bench_resolve(rest)
        return FileResponse(str(p), media_type=_bench_media(p.name))
    @app.get("/lib/{name}")
    def star_lib(name: str) -> FileResponse:
        """旧星图页用的两个第三方脚本（现仅回滚时用）。名字必须命中白名单，否则 404。"""
        if name not in _STAR_LIB_ALLOW:
            raise HTTPException(status_code=404, detail="not found")
        path = _STAR_FILE.with_name("lib") / name
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"{name} 缺失")
        return FileResponse(path, media_type="application/javascript")
