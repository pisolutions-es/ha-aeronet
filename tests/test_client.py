"""Tests for the HTTP retry/backoff behaviour of AeronetClient.

The host test environment has no aiohttp, so a minimal sys.modules stub
stands in: a scripted session whose responses/errors are popped per GET,
and an asyncio.sleep spy that records the backoff schedule.
"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest


# --- minimal aiohttp stub (installed before importing client) -------------
class _StubClientError(Exception):
    pass


class _StubContent:
    """Minimal aiohttp StreamReader stand-in (v0.7.0: client reads content)."""

    def __init__(self, body=""):
        self._raw = body.encode("utf-8")

    async def read(self, n=-1):
        return self._raw if n < 0 else self._raw[:n]


class _StubPayloadError(_StubClientError):
    """aiohttp.ClientPayloadError stand-in (it subclasses ClientError)."""


class _StubConnectorError(_StubClientError):
    """aiohttp.ClientConnectorError stand-in (host refused / unreachable)."""


class _StubServerTimeout(_StubClientError):
    """aiohttp.ServerTimeoutError stand-in (read/total timeout)."""


class _StubConnectionTimeout(_StubServerTimeout):
    """aiohttp.ConnectionTimeoutError stand-in (connect phase expired).

    Real hierarchy: ConnectionTimeoutError -> ServerTimeoutError ->
    ClientError + asyncio.TimeoutError.
    """


class _StubResp:
    def __init__(self, status=200, body="", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.content = _StubContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise _StubClientError(f"HTTP {self.status}")

    async def text(self, errors="replace"):
        return self._body


class _TruncatedResp(_StubResp):
    """A response whose chunked stream was cut before the last chunk (v0.7.1).

    Reproduces the real aiohttp pair verified against a local chunked server:
    `content.read(n)` returns the buffered partial body with
    `content.exception()` still None, while `text()` (-> `read()`) raises
    ClientPayloadError("Response payload is not completed").
    """

    async def text(self, errors="replace"):
        raise _StubPayloadError("Response payload is not completed")


class _StubSession:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.timeouts = []

    def get(self, url, timeout=None, headers=None):
        self.requests.append(url)
        self.timeouts.append(timeout)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _TimeoutSpy:
    """aiohttp.ClientTimeout stand-in recording the requested budget."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs


def _install_stub():
    mod = types.ModuleType("aiohttp")
    mod.ClientError = _StubClientError
    mod.ClientPayloadError = _StubPayloadError
    setattr(mod, "ClientConnectorError", _StubConnectorError)
    setattr(mod, "ServerTimeoutError", _StubServerTimeout)
    setattr(mod, "ConnectionTimeoutError", _StubConnectionTimeout)
    mod.ClientSession = _StubSession
    setattr(mod, "ClientTimeout", _TimeoutSpy)
    sys.modules["aiohttp"] = mod


_install_stub()

import os
from custom_components.aeronet import client as client_mod  # noqa: E402

# v0.7.0 (review M6): client.py may have been imported earlier by another
# module while a *different* aiohttp stub (tests/ha_stubs.py, whose
# ClientError is Exception) was installed. Rebinding the module reference
# here keeps the retry semantics meaningful: only real aiohttp errors are
# retried, so a permanent 4xx / oversize body fails fast.
client_mod.aiohttp = sys.modules["aiohttp"]
from custom_components.aeronet.client import AeronetClient, _retry_after_seconds  # noqa: E402
from custom_components.aeronet.const import MAX_RETRIES, RETRY_AFTER_MAX, RETRY_BACKOFF  # noqa: E402
from custom_components.aeronet.parsers import AeronetError  # noqa: E402


class RetrySpy:
    """asyncio.sleep replacement recording requested delays."""

    def __init__(self):
        self.delays = []

    async def __call__(self, delay):
        self.delays.append(delay)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class ClientRetryTests(unittest.TestCase):
    def setUp(self):
        self._real_sleep = asyncio.sleep
        self.spy = RetrySpy()
        asyncio.sleep = self.spy
        client_mod.random.random = lambda: 0.5  # deterministic jitter

    def tearDown(self):
        asyncio.sleep = self._real_sleep

    def _client(self, script):
        return AeronetClient(_StubSession(script))

    def test_success_first_try_no_sleep(self):
        c = self._client([_StubResp(body="ok")])
        out = _run(c._get_text("http://x"))
        self.assertEqual(out, "ok")
        self.assertEqual(self.spy.delays, [])

    def test_transient_error_uses_exponential_backoff_with_jitter(self):
        c = self._client([
            _StubClientError("boom"),
            _StubClientError("boom"),
            _StubResp(body="ok"),
        ])
        out = _run(c._get_text("http://x"))
        self.assertEqual(out, "ok")
        # RETRY_BACKOFF=5: 5*2^0+0.5, 5*2^1+0.5
        self.assertEqual(self.spy.delays, [5.5, 10.5])

    def test_retries_bounded(self):
        c = self._client([
            _StubClientError("boom"),
            _StubClientError("boom"),
            _StubClientError("boom"),
        ])
        with self.assertRaises(AeronetError):
            _run(c._get_text("http://x"))
        self.assertEqual(len(c._session.requests), MAX_RETRIES + 1)

    def test_429_honors_retry_after_seconds(self):
        c = self._client([
            _StubResp(status=429, headers={"Retry-After": "42"}),
            _StubResp(body="ok"),
        ])
        out = _run(c._get_text("http://x"))
        self.assertEqual(out, "ok")
        self.assertEqual(self.spy.delays, [42.0])

    def test_429_retry_after_is_clamped(self):
        c = self._client([
            _StubResp(status=429, headers={"Retry-After": "99999"}),
            _StubResp(body="ok"),
        ])
        _run(c._get_text("http://x"))
        self.assertEqual(self.spy.delays, [float(RETRY_AFTER_MAX)])

    def test_429_without_retry_after_falls_back_to_schedule(self):
        c = self._client([
            _StubResp(status=429),
            _StubResp(body="ok"),
        ])
        _run(c._get_text("http://x"))
        self.assertEqual(self.spy.delays, [10.5])  # 5*2^0*2 + jitter 0.5

    def test_429_on_last_attempt_raises(self):
        c = self._client([
            _StubResp(status=429), _StubResp(status=429),
            _StubResp(status=429),
        ])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        self.assertIn("429", str(ctx.exception))

    def test_permanent_4xx_fails_fast_without_retry(self):
        """v0.7.0 (review M1): a 404 will fail identically on every retry."""
        c = self._client([_StubResp(status=404)])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        self.assertIn("404", str(ctx.exception))
        self.assertEqual(len(c._session.requests), 1)
        self.assertEqual(self.spy.delays, [])

    def test_408_is_still_retried(self):
        """408 (request timeout) is transient, not a permanent rejection."""
        c = self._client([_StubResp(status=408), _StubResp(body="ok")])
        self.assertEqual(_run(c._get_text("http://x")), "ok")
        self.assertEqual(len(c._session.requests), 2)

    def test_oversized_response_is_rejected_without_retry(self):
        """v0.7.0 (review M1): the body is capped before parsing."""
        self.addCleanup(setattr, client_mod, "MAX_RESPONSE_BYTES",
                        client_mod.MAX_RESPONSE_BYTES)
        client_mod.MAX_RESPONSE_BYTES = 8
        c = self._client([_StubResp(body="x" * 64)])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        self.assertIn("exceeds", str(ctx.exception))
        self.assertEqual(len(c._session.requests), 1)


class TruncatedChunkedResponseTests(unittest.TestCase):
    """v0.7.1 regression: a truncated chunked body must never be accepted.

    NASA's print_web_data_v3 answers with `Transfer-Encoding: chunked` and no
    `Content-Length`. When the stream is cut mid-body, aiohttp behaves like
    this (verified against a local chunked server):

      - `resp.content.read(n)` returns the buffered partial body and
        `resp.content.exception()` is None -> no error, no retry;
      - `resp.read()` (what `resp.text()` uses) raises ClientPayloadError
        ("Response payload is not completed").

    v0.7.0 switched to `resp.content.read(MAX_RESPONSE_BYTES + 1)`, which
    therefore published a 0/4/8-row partial CSV as valid data (empty graphs).
    These stubs reproduce exactly that pair of behaviours.
    """

    def setUp(self):
        self._real_sleep = asyncio.sleep
        self.spy = RetrySpy()
        asyncio.sleep = self.spy
        client_mod.random.random = lambda: 0.5  # deterministic jitter

    def tearDown(self):
        asyncio.sleep = self._real_sleep

    def _client(self, script):
        return AeronetClient(_StubSession(script))

    def test_truncated_body_is_detected_and_retried(self):
        """A cut chunked stream must raise, not return the partial CSV."""
        partial = _TruncatedResp(
            body="AERONET_Site,Date(dd:mm:yyyy)\nValladolid,02:10:2026\n"
                 "Valladolid,02:10:2026\n"
        )
        c = self._client([partial, partial, partial])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        # ClientPayloadError is an aiohttp.ClientError -> the retry path runs.
        self.assertIn("request failed after retries", str(ctx.exception))
        self.assertIn("payload is not completed", str(ctx.exception))
        self.assertEqual(len(c._session.requests), MAX_RETRIES + 1)
        self.assertEqual(self.spy.delays, [5.5, 10.5])

    def test_truncated_body_is_never_returned_as_text(self):
        """The partial body must not leak out of _get_text on any attempt."""
        partial = _TruncatedResp(body="partial")
        c = self._client([partial, partial, partial])
        try:
            out = _run(c._get_text("http://x"))
        except AeronetError:
            out = None
        self.assertNotEqual(out, "partial")
        self.assertIsNone(out)

    def test_truncation_then_complete_response_recovers(self):
        """The retry after a cut stream returns the full, valid body."""
        c = self._client([
            _TruncatedResp(body="AERONET_Site,Date(dd:mm:yyyy)\n"),
            _StubResp(body="full,body"),
        ])
        self.assertEqual(_run(c._get_text("http://x")), "full,body")
        self.assertEqual(len(c._session.requests), 2)
        self.assertEqual(self.spy.delays, [5.5])

    def test_size_cap_still_applied_after_read(self):
        """v0.7.0 M1 guard kept: no Content-Length, so the cap is post-read."""
        self.addCleanup(setattr, client_mod, "MAX_RESPONSE_BYTES",
                        client_mod.MAX_RESPONSE_BYTES)
        client_mod.MAX_RESPONSE_BYTES = 8
        c = self._client([_StubResp(body="x" * 64)])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        self.assertIn("exceeds", str(ctx.exception))
        self.assertEqual(len(c._session.requests), 1)


class RetryAfterParsingTests(unittest.TestCase):
    def test_numeric(self):
        self.assertEqual(_retry_after_seconds("30"), 30.0)

    def test_bounded_and_floor(self):
        self.assertEqual(_retry_after_seconds("0"), 1.0)
        self.assertEqual(_retry_after_seconds("99999"), float(RETRY_AFTER_MAX))

    def test_garbage_falls_back_positive(self):
        for bad in (None, "Wed, 21 Oct 2026 07:28:00 GMT", ""):
            self.assertGreater(_retry_after_seconds(bad), 0.0)


class LogRedactionTests(unittest.TestCase):
    """v0.5.0 F4: the request URL carries the user's configured email as a
    query param; debug logs must never leak it (HA debug logs get shared in
    issue reports)."""

    def test_debug_log_redacts_email_param(self):
        import datetime as dt
        with self.assertLogs(client_mod._LOGGER, level="DEBUG") as cap:
            try:
                _run(client_mod.AeronetClient(
                    _StubSession([_StubResp(
                        body="AERONET_Site,Date(dd:mm:yyyy)\n")]),
                    email="juan@example.com",
                ).fetch_data("Madrid", dt.datetime(
                    2026, 9, 17, tzinfo=dt.timezone.utc)))
            except AeronetError:
                pass  # body is a stub with no rows; the debug log is the point
        joined = "\n".join(cap.output)
        self.assertNotIn("juan@example.com", joined)
        self.assertNotIn("email=", joined)
        # the URL itself is still logged for debugging, just sanitized
        self.assertIn("AERONET fetch", joined)


class EmailParamTests(unittest.TestCase):
    """v0.5.0 F9 (live bug 2026-09-17): print_web_data_v3 REJECTS any
    `email` query parameter with its HTML help page ('Error: Not enough
    parameters'). Users who filled the optional Email field got every poll
    failing. Contact info must travel in the User-Agent header instead."""

    def test_no_email_param_in_any_url(self):
        import datetime as dt
        from custom_components.aeronet import urls as urls_mod
        now = dt.datetime(2026, 9, 17, tzinfo=dt.timezone.utc)
        for fn in (urls_mod.build_data_url, urls_mod.build_daily_url,
                   urls_mod.build_sda_url):
            u = fn("Madrid", now, email="j@x.com")
            self.assertNotIn("email", u, f"{fn.__name__} leaked email param")
        u = urls_mod.build_inversion_url("Madrid", now, product="SSA",
                                         email="j@x.com")
        self.assertNotIn("email", u)

    def test_email_travels_in_user_agent(self):
        requests_headers = []

        class HeaderSpy(_StubSession):
            def get(self, url, timeout=None, headers=None):
                requests_headers.append(headers or {})
                return super().get(url, timeout=timeout, headers=headers)

        c = AeronetClient(HeaderSpy([_StubResp(body="x")]),
                          email="j@x.com")
        _run(c._get_text("http://x"))
        ua = requests_headers[0]["User-Agent"]
        self.assertIn("j@x.com", ua)
        self.assertNotIn("  ", ua)  # well-formed, no double spaces

    def test_user_agent_without_email_unchanged(self):
        requests_headers = []

        class HeaderSpy(_StubSession):
            def get(self, url, timeout=None, headers=None):
                requests_headers.append(headers or {})
                return super().get(url, timeout=timeout, headers=headers)

        c = AeronetClient(HeaderSpy([_StubResp(body="x")]))
        _run(c._get_text("http://x"))
        from custom_components.aeronet.const import USER_AGENT
        self.assertEqual(requests_headers[0]["User-Agent"], USER_AGENT)


class RetryAfterEdgeCaseTests(unittest.TestCase):
    """v0.5.0 T6: edge cases in Retry-After header parsing.

    The parser (client._retry_after_seconds) accepts only the delta-seconds
    form, bounded to [1, RETRY_AFTER_MAX] (const.py). Anything unparseable
    (missing, HTTP-date, garbage) falls back to RETRY_BACKOFF * 2 plus
    0..1s of uniform jitter.
    """

    def test_numeric_within_bounds_returned_verbatim(self):
        self.assertEqual(_retry_after_seconds("60"), 60.0)
        self.assertEqual(_retry_after_seconds("5"), 5.0)
        self.assertEqual(_retry_after_seconds("1"), 1.0)

    def test_numeric_clamped_to_range(self):
        # Floor: 0 and negatives clamp up to 1.0.
        self.assertEqual(_retry_after_seconds("0"), 1.0)
        self.assertEqual(_retry_after_seconds("-30"), 1.0)
        # Ceiling: values above RETRY_AFTER_MAX clamp down to the cap.
        self.assertEqual(_retry_after_seconds("600"), float(RETRY_AFTER_MAX))
        self.assertEqual(_retry_after_seconds("99999"), float(RETRY_AFTER_MAX))

    def test_http_date_falls_back_to_backoff_schedule(self):
        # RFC 1123 dates are not parseable as delta-seconds: the fallback
        # is RETRY_BACKOFF * 2 + jitter (jitter in [0, 1) -> ~10-11s).
        from custom_components.aeronet.const import RETRY_BACKOFF
        seconds = _retry_after_seconds("Wed, 21 Oct 2026 07:28:00 GMT")
        self.assertIsInstance(seconds, float)
        self.assertGreaterEqual(seconds, RETRY_BACKOFF * 2)
        self.assertLess(seconds, RETRY_BACKOFF * 2 + 1.0)

    def test_garbage_falls_back_to_backoff_schedule(self):
        from custom_components.aeronet.const import RETRY_BACKOFF
        for bad in (None, "", "not-a-number", "120 seconds", "3.14x"):
            seconds = _retry_after_seconds(bad)
            self.assertIsInstance(seconds, float)
            self.assertGreaterEqual(seconds, RETRY_BACKOFF * 2)
            self.assertLess(seconds, RETRY_BACKOFF * 2 + 1.0)

    def test_floating_point_numeric_accepted(self):
        # float("3.5") parses fine; it is clamped like any numeric value.
        self.assertEqual(_retry_after_seconds("3.5"), 3.5)


class FailFastOnUnreachableHostTests(unittest.TestCase):
    """v0.7.2: an unreachable host must not burn the retry budget.

    During the NASA outage of 2026-11-03 the CGI answered no TCP connection
    at all, yet the client spent MAX_RETRIES extra attempts (and the connect
    timeout) on every poll. A refused connection or an expired connect phase
    cannot be fixed by a retry seconds later, so those fail immediately;
    read/body errors and 429/5xx answers keep the retry path.
    """

    def setUp(self):
        self._real_sleep = asyncio.sleep
        self.spy = RetrySpy()
        asyncio.sleep = self.spy
        client_mod.random.random = lambda: 0.5

    def tearDown(self):
        asyncio.sleep = self._real_sleep

    def _client(self, script, **kwargs):
        return AeronetClient(_StubSession(script), **kwargs)

    def test_connector_error_is_not_retried(self):
        c = self._client([_StubConnectorError(
            "Cannot connect to host aeronet.gsfc.nasa.gov:443 ssl:default "
            "[Connect call failed]")])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        self.assertIn("not retried", str(ctx.exception))
        self.assertEqual(len(c._session.requests), 1)
        self.assertEqual(self.spy.delays, [])

    def test_connect_timeout_is_not_retried(self):
        c = self._client([_StubConnectionTimeout(
            "Connection timeout to host https://aeronet.gsfc.nasa.gov/")])
        with self.assertRaises(AeronetError) as ctx:
            _run(c._get_text("http://x"))
        self.assertIn("not retried", str(ctx.exception))
        self.assertIn("Connection timeout", str(ctx.exception))
        self.assertEqual(len(c._session.requests), 1)
        self.assertEqual(self.spy.delays, [])

    def test_read_timeout_still_retries(self):
        """A slow-but-reachable host may well answer on the second attempt."""
        c = self._client([
            _StubServerTimeout("Timeout on reading data from socket"),
            _StubResp(body="ok"),
        ])
        self.assertEqual(_run(c._get_text("http://x")), "ok")
        self.assertEqual(len(c._session.requests), 2)
        self.assertEqual(self.spy.delays, [5.5])

    def test_truncated_body_still_retries(self):
        """ClientPayloadError is a read error, not an unreachable host."""
        partial = _TruncatedResp(body="partial")
        c = self._client([partial, _StubResp(body="full")])
        self.assertEqual(_run(c._get_text("http://x")), "full")
        self.assertEqual(len(c._session.requests), 2)


class ConfigurableHttpBudgetTests(unittest.TestCase):
    """v0.7.2: timeouts/retries are per-instance, defaults unchanged."""

    def setUp(self):
        self._real_sleep = asyncio.sleep
        self.spy = RetrySpy()
        asyncio.sleep = self.spy
        client_mod.random.random = lambda: 0.5

    def tearDown(self):
        asyncio.sleep = self._real_sleep

    def test_defaults_match_const(self):
        from custom_components.aeronet import const
        c = AeronetClient(_StubSession([]))
        self.assertEqual(c._timeout_total, float(const.REQUEST_TIMEOUT_TOTAL))
        self.assertEqual(c._timeout_connect,
                         float(const.REQUEST_TIMEOUT_CONNECT))
        self.assertEqual(c._max_retries, const.MAX_RETRIES)

    def test_overrides_reach_the_timeout_object(self):
        session = _StubSession([_StubResp(body="ok")])
        c = AeronetClient(session, timeout_total=42, timeout_connect=7)
        _run(c._get_text("http://x"))
        self.assertEqual(session.timeouts[0].kwargs,
                         {"total": 42.0, "connect": 7.0})

    def test_connect_timeout_is_clamped_to_total(self):
        """aiohttp rejects connect > total; clamp instead of crashing setup."""
        c = AeronetClient(_StubSession([]), timeout_total=10,
                          timeout_connect=99)
        self.assertEqual(c._timeout_connect, 10.0)

    def test_invalid_overrides_fall_back_to_defaults(self):
        from custom_components.aeronet import const
        c = AeronetClient(_StubSession([]), timeout_total=0,
                          timeout_connect="nope", max_retries="x")
        self.assertEqual(c._timeout_total, float(const.REQUEST_TIMEOUT_TOTAL))
        self.assertEqual(c._timeout_connect,
                         float(const.REQUEST_TIMEOUT_CONNECT))
        self.assertEqual(c._max_retries, const.MAX_RETRIES)

    def test_zero_retries_means_one_attempt(self):
        c = AeronetClient(_StubSession([_StubClientError("boom")]),
                          max_retries=0)
        with self.assertRaises(AeronetError):
            _run(c._get_text("http://x"))
        self.assertEqual(len(c._session.requests), 1)
        self.assertEqual(self.spy.delays, [])

    def test_negative_retries_are_clamped_to_zero(self):
        c = AeronetClient(_StubSession([_StubClientError("boom")]),
                          max_retries=-3)
        with self.assertRaises(AeronetError):
            _run(c._get_text("http://x"))
        self.assertEqual(len(c._session.requests), 1)

    def test_retry_schedule_follows_configured_budget(self):
        c = AeronetClient(_StubSession([
            _StubClientError("boom"), _StubClientError("boom"),
            _StubClientError("boom"), _StubResp(body="ok"),
        ]), max_retries=3)
        self.assertEqual(_run(c._get_text("http://x")), "ok")
        self.assertEqual(len(c._session.requests), 4)
        self.assertEqual(self.spy.delays, [5.5, 10.5, 20.5])


if __name__ == "__main__":
    unittest.main()
