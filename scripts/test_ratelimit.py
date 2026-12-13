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
import unittest
import urllib.error
from types import SimpleNamespace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("MNEMO_DATA_DIR", tempfile.mkdtemp(prefix="mnemo-rl-"))

from mnemo import ratelimit as rl  # noqa: E402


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
        self.tmp = Path(tempfile.mkdtemp(prefix="mnemo-fb-"))
        self.calls = []

    def tearDown(self):
        self.ev.urllib.request.urlopen = self.orig
        self.lf._CACHE.clear()
        self.lf.reset_preference()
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
