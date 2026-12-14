"""模型限流闸 mnemo/ratelimit.py，以及它接进取数链路后的行为。

2026-12-14 线上实测的起因：`docker logs` 里 06:26~06:31 连着几十行
`HTTP Error 429: Too Many Requests`，提取队列连中 5 次就把会话行删了（那几段对话的抽取就丢了），
画像抽取还在写路径上陪着重试。修法是「记住冷却时间，冷却期内不打网络，
调用方在批次层面停下，不算单条失败」。

六条断言：
1. 冷却期内 guard() 抛 RateLimited；reset() 之后放行。
2. 并发多次 note() 取最晚的截止（不能因为后到的小值把冷却提前结束）。
3. Retry-After 解析：正常数字照用；缺省/非法/HTTP-date 走默认；过小/过大夹到上下限。
4. `_llm()` 遇到 429 → 抛 RateLimited，而不是当普通异常重试一次（否则就是越急越糟）。
5. 被 429 之后，紧跟着的 `_llm()` 不再打网络（冷却期内直接抛），
   证明"越打越久打不通"这条被掐掉了。
6. 普通异常（比如 500）仍按原来的方式重试一次——限流是特例，不能顺手改掉别的重试。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import types
import unittest
import urllib.error
from types import SimpleNamespace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("MNEMO_DATA_DIR", tempfile.mkdtemp(prefix="mnemo-rl-"))

from mnemo import ratelimit as rl  # noqa: E402
from mnemo import llmfallback as lf  # noqa: E402


class GateTest(unittest.TestCase):
    def setUp(self):
        rl.reset()

    def tearDown(self):
        rl.reset()

    def test_guard_blocks_until_reset(self):
        rl.note(3.0)
        self.assertGreater(rl.remaining(), 2.0)
        with self.assertRaises(rl.RateLimited):
            rl.guard()
        rl.reset()
        self.assertEqual(rl.remaining(), 0.0)
        rl.guard()  # 不抛

    def test_latest_deadline_wins(self):
        rl.note(1.0)
        rl.note(5.0)
        self.assertGreater(rl.remaining(), 4.0, "后来的小值把冷却提前结束了")
        self.assertGreaterEqual(rl.remaining(), rl.remaining())

    def test_retry_after_parsing(self):
        self.assertAlmostEqual(rl.retry_after_seconds({"Retry-After": "7"}), 7.0)
        self.assertAlmostEqual(rl.retry_after_seconds(None), rl.DEFAULT_WAIT)
        self.assertAlmostEqual(rl.retry_after_seconds({"Retry-After": "abc"}), rl.DEFAULT_WAIT)
        self.assertAlmostEqual(rl.retry_after_seconds({"Retry-After": "-1"}), rl.MIN_WAIT)
        self.assertAlmostEqual(rl.retry_after_seconds({"Retry-After": "99999"}), rl.MAX_WAIT)
        # HTTP-date 形式不解析，用默认值
        self.assertAlmostEqual(
            rl.retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}),
            rl.DEFAULT_WAIT)


class LlmPathTest(unittest.TestCase):
    """_llm() 接到闸上的行为。用假 urlopen，不碰网络。"""

    def setUp(self):
        rl.reset()
        from mnemo import extract_v2
        self.ev = extract_v2
        self.orig = extract_v2.urllib.request.urlopen
        self.calls = 0

    def tearDown(self):
        self.ev.urllib.request.urlopen = self.orig
        rl.reset()

    def _settings(self):
        return SimpleNamespace(llm_url="http://127.0.0.1:9/v1", llm_model="m", llm_key="k")

    def _fake(self, exc_factory):
        def _open(req, timeout=None):
            self.calls += 1
            raise exc_factory()
        return _open

    def test_429_raises_ratelimited_not_generic_retry(self):
        def boom():
            return urllib.error.HTTPError(
                "http://127.0.0.1:9/v1/chat/completions", 429, "Too Many Requests",
                {"Retry-After": "2"}, None)
        self.ev.urllib.request.urlopen = self._fake(boom)
        with self.assertRaises(rl.RateLimited):
            self.ev._llm(self._settings(), "p", "t")
        self.assertEqual(self.calls, 1, "429 还按普通异常重试了一次（越急越糟）")
        self.assertGreater(rl.remaining(), 0.0, "429 之后没设冷却")

    def test_second_call_skips_network_during_cooldown(self):
        self.ev.urllib.request.urlopen = self._fake(
            lambda: urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "5"}, None))
        self.assertRaises(rl.RateLimited, self.ev._llm, self._settings(), "p", "t")
        before = self.calls
        self.assertRaises(rl.RateLimited, self.ev._llm, self._settings(), "p", "t")
        self.assertEqual(self.calls, before, "冷却期内还在打网络")

    def test_other_error_still_retries_once(self):
        self.ev.urllib.request.urlopen = self._fake(
            lambda: urllib.error.HTTPError("u", 500, "Server Error", {}, None))
        with self.assertRaises(urllib.error.HTTPError):
            self.ev._llm(self._settings(), "p", "t")
        self.assertEqual(self.calls, 2, "普通错误的重试被改掉了")

    def test_queue_tick_skips_without_touching_db(self):
        """冷却期内一拍都不该进循环，更不该查表——线上实测每 15 秒刷 4 行 INFO。"""
        class _Db:
            def q(self, *a, **k):
                raise AssertionError("冷却期间还在查 extract_queue")
        store = SimpleNamespace(db=_Db())
        rl.note(30.0)
        res = self.ev.consume_queue_once(store, limit=3)
        self.assertIn("rate_limited", res)
        self.assertEqual(res["sessions"], 0)
        rl.reset()
        # 解冻后应当真的去查表（查询异常会被函数自己收成 res["error"]）
        res2 = self.ev.consume_queue_once(store, limit=3)
        self.assertIn("error", res2, "解冻后没走到查表那一步")


class FallbackTest(unittest.TestCase):
    """降级链：主模型 429 时换 /data/llm_models.json 里的候选，全部被限流才记冷却。"""

    def setUp(self):
        rl.reset()
        from mnemo import extract_v2, llmfallback
        self.ev = extract_v2
        self.lf = llmfallback
        self.orig = extract_v2.urllib.request.urlopen
        self.lf._CACHE.clear()
        self.lf.reset_preference()
        self.lf.reset_demotion()
        self.tmp = Path(tempfile.mkdtemp(prefix="mnemo-fb-"))
        self.calls = []

    def tearDown(self):
        self.ev.urllib.request.urlopen = self.orig
        self.lf._CACHE.clear()
        self.lf.reset_preference()
        self.lf.reset_demotion()
        rl.reset()

    def _settings(self, fallbacks=None):
        if fallbacks is not None:
            (self.tmp / "llm_models.json").write_text(
                __import__("json").dumps(fallbacks), encoding="utf-8")
        return SimpleNamespace(llm_url="http://127.0.0.1:9/v1", llm_model="primary",
                               llm_key="k", data_dir=self.tmp)

    def _fake(self, limit_models):
        class _Resp:
            def __init__(self, payload):
                self._b = __import__("json").dumps(payload).encode()

            def read(self):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _open(req, timeout=None):
            model = __import__("json").loads(req.data.decode())["model"]
            self.calls.append(model)
            if model in limit_models:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                             {"Retry-After": "30"}, None)
            return _Resp({"choices": [{"message": {"content": "[]"}}], "usage": {"total_tokens": 3}})
        return _open

    def test_429_then_fallback_succeeds(self):
        self.ev.urllib.request.urlopen = self._fake({"primary"})
        settings = self._settings(["group/never-stuck"])
        content, ms, toks = self.ev._llm(settings, "p", "t")
        self.assertEqual(content, "[]")
        self.assertEqual(self.calls, ["primary", "group/never-stuck"])
        self.assertEqual(rl.remaining(), 0.0, "换模型成功之后不该还挂着冷却")

    def test_all_limited_sets_cooldown(self):
        self.ev.urllib.request.urlopen = self._fake({"primary", "group/free-fallback"})
        settings = self._settings(["group/free-fallback"])
        with self.assertRaises(rl.RateLimited):
            self.ev._llm(settings, "p", "t")
        self.assertEqual(self.calls, ["primary", "group/free-fallback"])
        self.assertGreater(rl.remaining(), 0.0)

    def test_no_fallback_file_keeps_single_model(self):
        self.ev.urllib.request.urlopen = self._fake({"primary"})
        settings = self._settings(None)
        with self.assertRaises(rl.RateLimited):
            self.ev._llm(settings, "p", "t")
        self.assertEqual(self.calls, ["primary"])

    def test_timeout_falls_to_next_model(self):
        """超时也要换候选：线上主模型判官一次 24.6 秒，候选 1.3 秒就回。"""
        import json as _json
        import socket as _s

        class _Resp:
            def read(self):
                return _json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake(req, timeout=None):
            model = _json.loads(req.data.decode("utf-8"))["model"]
            self.calls.append(model)
            if model == "primary":
                raise _s.timeout("timed out")
            return _Resp()

        self.ev.urllib.request.urlopen = _fake
        settings = self._settings(["group/never-stuck"])
        content, ms, toks = self.ev._llm(settings, "p", "t")
        self.assertEqual(content, "[]")
        self.assertEqual(self.calls, ["primary", "group/never-stuck"])

    def test_all_timeout_raises(self):
        import json as _json
        import socket as _s

        def _fake(req, timeout=None):
            self.calls.append(_json.loads(req.data.decode("utf-8"))["model"])
            raise _s.timeout("timed out")

        self.ev.urllib.request.urlopen = _fake
        settings = self._settings(["group/never-stuck"])
        with self.assertRaises(_s.timeout):
            self.ev._llm(settings, "p", "t")
        # 全候选超时 → 抛给 _llm 的既有"非限流错误重试一次"，所以两轮各打两次
        self.assertEqual(self.calls, ["primary", "group/never-stuck"] * 2)

    def test_two_timeouts_demote_primary(self):
        """连续两次传输失败就把主模型沉到最后：别再每次调用都白等一个超时。"""
        import json as _json
        import socket as _s

        class _Resp:
            def read(self):
                return _json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake(req, timeout=None):
            model = _json.loads(req.data.decode("utf-8"))["model"]
            self.calls.append(model)
            if model == "primary":
                raise _s.timeout("timed out")
            return _Resp()

        self.ev.urllib.request.urlopen = _fake
        settings = self._settings(["group/never-stuck"])
        self.ev._llm(settings, "p", "t")          # 第 1 次：primary 超时 → 候选
        self.lf.reset_preference()                # 只留"挨罚"记忆，排除粘性干扰
        self.ev._llm(settings, "p", "t")          # 第 2 次：primary 再次超时
        self.assertEqual(self.lf.demoted_models(), ["primary"], "两次超时后没沉底")
        self.lf.reset_preference()
        self.calls.clear()
        self.ev._llm(settings, "p", "t")          # 第 3 次：应直接先打候选
        self.assertEqual(self.calls, ["group/never-stuck"], "沉底后还在先打主模型")

    def test_success_clears_demotion(self):
        self.lf._DEMOTE["primary"] = {"n": 5, "until": 60 + time.time()}
        self.assertEqual(self.lf.demoted_models(), ["primary"])
        self.lf._note_ok("primary")
        self.assertEqual(self.lf.demoted_models(), [], "成功一次没清掉惩罚")

    def test_budget_caps_total_wait(self):
        """整轮预算到点就不打下一个候选：两轮各 6 秒的陪等比拿不到判决更伤。"""
        import json as _json
        import socket as _s

        def _fake(req, timeout=None):
            self.calls.append(_json.loads(req.data.decode("utf-8"))["model"])
            self.assertLessEqual(timeout, 0.6, "每次超时没有按剩余预算收紧")
            time.sleep(0.6)
            raise _s.timeout("timed out")

        self.ev.urllib.request.urlopen = _fake
        settings = self._settings(["group/never-stuck"])
        t0 = time.time()
        with self.assertRaises(_s.timeout):
            self.lf.post(settings, {"model": "primary", "messages": []},
                         timeout=0.6, budget=0.6)
        self.assertEqual(self.calls, ["primary"], "预算用完了还在打候选")
        self.assertLess(time.time() - t0, 1.6)

    def test_primary_override_from_file(self):
        """文件里的 primary 接管第一顺位；环境变量那个模型顺延成候选（不丢）。"""
        import json as _json
        import urllib.error as _ue

        (self.tmp / "llm_models.json").write_text(_json.dumps(
            {"primary": "good", "models": ["backup"]}), encoding="utf-8")
        settings = self._settings()          # llm_model=primary（环境里那个）

        def _fake(req, timeout=None):
            self.calls.append(_json.loads(req.data.decode("utf-8"))["model"])
            raise _ue.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "5"}, None)

        self.ev.urllib.request.urlopen = _fake
        with self.assertRaises(rl.RateLimited):
            self.lf.post(settings, {"model": "primary", "messages": []}, timeout=1)
        self.assertEqual(self.calls, ["good", "primary", "backup"], "覆盖后的顺序不对")
        rl.reset()

    def test_plain_list_file_has_no_override(self):
        settings = self._settings(["group/never-stuck"])
        self.assertEqual(self.lf.primary_override(settings), "")
        self.assertEqual(self.lf.fallback_models(settings), ["group/never-stuck"])

    def test_fallback_is_sticky_for_a_while(self):
        """降级成功一次之后就记着它：别每次调用都先撞正在限流的主模型。"""
        self.ev.urllib.request.urlopen = self._fake({"primary"})
        settings = self._settings(["group/never-stuck"])
        self.ev._llm(settings, "p", "t")
        self.ev._llm(settings, "p", "t")
        self.assertEqual(self.calls, ["primary", "group/never-stuck", "group/never-stuck"])
        self.assertEqual(self.lf.preferred_model(), "group/never-stuck")
        # 偏好有时效（600 秒）：过期后回到"先打主模型"
        self.lf._PREFER["until"] = 0.0
        self.ev.urllib.request.urlopen = self._fake(set())
        self.ev._llm(settings, "p", "t")
        self.assertEqual(self.calls[-1], "primary")
        self.assertEqual(self.lf.preferred_model(), "")


class CallSiteRoutingTest(unittest.TestCase):
    """判官/absent/巩固这三处都该走 llm_post：限流时跳过，而不是当"模型坏了"。"""

    def setUp(self):
        rl.reset()
        lf.reset_preference()

    def _settings(self):
        s = types.SimpleNamespace(
            llm_url="http://gw/v1", llm_model="primary", llm_key="k",
            judge_timeout_ms=6000,
        )
        return s

    def test_judge_skips_on_rate_limit(self):
        import mnemo.judge as judge
        s = self._settings()

        def _boom(*a, **kw):
            raise rl.RateLimited("all limited")

        old = judge.llm_post
        judge.llm_post = _boom
        try:
            self.assertIsNone(judge.llm_verdict(s, "旧", "新"))
            self.assertEqual(getattr(s, "_last_judge_fail", ""), "rate_limited")
        finally:
            judge.llm_post = old

    def test_judge_parses_when_post_ok(self):
        import mnemo.judge as judge
        s = self._settings()
        old = judge.llm_post
        judge.llm_post = lambda *a, **kw: {
            "choices": [{"message": {"content": '{"verdict":"complement","reason":"两侧面"}'}}]
        }
        try:
            got = judge.llm_verdict(s, "旧", "新")
            self.assertEqual(got["verdict"], "complement")
        finally:
            judge.llm_post = old

    def test_absent_reports_rate_limited(self):
        import mnemo.absent as absent
        s = self._settings()

        class _Store:
            def __init__(self):
                self.s = s

            class db:
                @staticmethod
                def policy():
                    return {}

        def _boom(*a, **kw):
            raise rl.RateLimited("all limited")

        old = absent.llm_post
        absent.llm_post = _boom
        try:
            got = absent.review(_Store(), "问法", [{"title": "t", "content": "c"}])
            self.assertEqual(got["verdict"], "skip")
            self.assertTrue(got["why"].startswith("rate_limited"))
        finally:
            absent.llm_post = old

    def test_growth_does_not_mark_dead_on_rate_limit(self):
        import mnemo.growth as growth
        s = self._settings()

        class _Store:
            def __init__(self):
                self.s = s
                self.db = None

        eng = growth.GrowthEngine(_Store())

        def _boom(*a, **kw):
            raise rl.RateLimited("all limited")

        old = growth.llm_post
        growth.llm_post = _boom
        try:
            self.assertIsNone(eng._llm_summary(["a", "b"], "主题"))
            self.assertFalse(getattr(eng, "_llm_dead", False), "限流不该判死巩固")
        finally:
            growth.llm_post = old


if __name__ == "__main__":
    unittest.main(verbosity=2)

