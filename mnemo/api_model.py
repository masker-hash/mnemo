"""模型配置：唯一可以从网页改配置的一组入口（9 条路由）。

2026-12-12（结构收口第八刀）：从 api.create_app 整段搬出来。

为什么单独一块：这是全站唯一「改一个字符串就能立刻改变分诊/判重/摘要行为」的地方，
也是风险差最大的一组——换语言模型只是改三个字符串，换向量模型要删表重建。
把两种风险放在九行相邻的代码里，是这里最容易被误操作的地方，所以它值得有一份
自己的文件：读这一段就知道哪些操作会立刻生效、哪些会重建索引。

依赖四样：store（查当前向量维度与库状态）、settings（data_dir / model_dir / 当前配置）、
auth（每条都要求主令牌）、modelops（真正的读写实现）。端点、路径、参数、日志措辞不变。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException

from .api_models import ModelEmbedBody, ModelSaveBody, ModelTestBody

log = logging.getLogger("mnemo.api_model")


def register_model(app, *, store, settings, auth, model_module) -> None:
    st = store
    _model = model_module

    # ---------------------------------------------------------------- 模型配置（S21，读写）
    # 这一组是**唯一可以从网页改配置**的入口，所以每个都要 auth、都要把"改了什么"
    # 写进日志。设计见 mnemo/modelops.py 顶部：语言模型是"换三个字符串"，向量模型是
    # "删表重建"，两者风险差三个数量级，端点也分开，绝不合并成一个 save。
    @app.get("/v1/model/config", dependencies=[Depends(auth)])
    def model_config() -> dict[str, Any]:
        return {
            "llm": _model.llm_config(settings.data_dir, settings),
            "presets": _model.PRESETS,
            "data_dir": str(settings.data_dir),
        }

    @app.post("/v1/model/test", dependencies=[Depends(auth)])
    def model_test(body: "ModelTestBody") -> dict[str, Any]:
        res = _model.test_chat(body.base, body.key or "", body.model, timeout=body.timeout_s)
        if res.get("ok"):
            log.info("模型连通测试通过：%s → %s（%s ms）", body.base, res.get("model"), res.get("latency_ms"))
        else:
            log.warning("模型连通测试失败：%s → %s", body.base, res.get("error"))
        return res

    @app.get("/v1/model/models", dependencies=[Depends(auth)])
    def model_list(base: str = "", key: str = "") -> dict[str, Any]:
        return _model.list_models(base or str(settings.llm_url or ""), key or str(settings.llm_key or ""))

    @app.put("/v1/model/llm", dependencies=[Depends(auth)])
    def model_llm(body: "ModelSaveBody") -> dict[str, Any]:
        """保存并立即生效（不重启）。key 不传＝不动原密钥，传空串＝清空。"""
        try:
            res = _model.save_llm(settings.data_dir, settings,
                                  base=body.base, model=body.model, key=body.key, note=body.note or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        log.warning("面板改语言模型：%s model=%s（此操作立刻影响分诊/判重/摘要/提炼）", body.base, body.model)
        return res

    @app.post("/v1/model/off", dependencies=[Depends(auth)])
    def model_off(on: bool = True) -> dict[str, Any]:
        log.warning("面板切语言模型总闸：%s", "关" if on else "开")
        return _model.set_off(settings.data_dir, settings, on)

    @app.get("/v1/model/embed", dependencies=[Depends(auth)])
    def model_embed_info() -> dict[str, Any]:
        info = _model.embed_info(st, settings)
        cands = _model.scan_models(settings.model_dir, [str(getattr(settings, "embed_dir", "") or "")])
        for c in cands:
            c["is_current"] = c["dim"] == info["dim"] and c["dir"] == info["model_dir"]
        info["candidates"] = cands
        return info

    @app.post("/v1/model/embed/switch", dependencies=[Depends(auth)])
    def model_embed_switch(body: "ModelEmbedBody") -> dict[str, Any]:
        """换向量模型。

        三种走法：本地 onnx（dir 指向模型目录）、降级演练（backend=hash）、
        线上 http（base/key/model + consent=同意外发）。后两者都要重建索引。
        """
        if body.backend == "http":
            try:
                res = _model.switch_http_embed(
                    settings.data_dir, st, base=body.base, key=body.key or "",
                    model=body.model, consent=body.consent)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            log.warning("面板开通线上向量模型：%s / %s（%d 维）—— 正文开始外发",
                        body.base, body.model, res["new"]["dim"])
            return res
        if (body.confirm or "").strip() != "确认换模型":
            raise HTTPException(status_code=400, detail="换向量模型会重建索引，请求里必须带 confirm=确认换模型")
        try:
            res = _model.switch_embed(settings.data_dir, st, body.dir, backend=body.backend, dim=body.dim)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        log.warning("面板换了向量模型：%s dim=%d（后台重建已启动）", res["new"]["name"], res["new"]["dim"])
        return res

    @app.post("/v1/model/embed/http/test", dependencies=[Depends(auth)])
    def model_embed_http_test(body: "ModelEmbedBody") -> dict[str, Any]:
        """只探一条，确认能连、拿维度。不碰库里任何真实记忆。"""
        res = _model.probe_http_embed(body.base, body.key or "", body.model)
        log.info("线上向量模型探测：%s → %s", body.base, res)
        return res

    @app.get("/v1/model/embed/job", dependencies=[Depends(auth)])
    def model_embed_job() -> dict[str, Any]:
        return _model.job_state()
