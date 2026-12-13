"""Rate limiting. The clock is fake (see the `clock` fixture): a "sleep" only moves it forward."""

from __future__ import annotations

import asyncio
import json
from email.utils import formatdate

import pytest

import server
from conftest import OTHER_PDF_BYTES, PDF_BYTES, all_files, run

HOUR = 3600


def download(**kwargs):
    return run(server.download_pdf(**kwargs))


def counts():
    return server.rate_status()["global"]


# --------------------------------------------------------------------------
# 1. Spacing between requests to one host
# --------------------------------------------------------------------------
def test_second_call_to_the_same_host_waits(mock, area, allow_loopback, clock):
    first = download(url=mock.url("/ok.pdf"), filename="a.pdf")
    clock.advance(2)
    second = download(url=mock.url("/other.pdf"), filename="b.pdf")

    assert first["status"] == second["status"] == "saved"
    assert first["waited_s"] == 0
    assert second["waited_s"] == 3  # 5 s after the START of the first request
    assert clock.sleeps == [3]
    assert first["retry_after_s"] is None and second["retry_after_s"] is None

    clock.advance(5)
    assert download(url=mock.url("/ok.pdf"), filename="c.pdf")["waited_s"] == 0
    assert clock.sleeps == [3]


def test_a_wait_longer_than_15_s_is_throttled_instead(mock, area, allow_loopback, clock, monkeypatch):
    monkeypatch.setenv("PDF_HOST_INTERVAL_S", "60")
    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "saved"
    clock.advance(10)

    result = download(url=mock.url("/ok.pdf"), filename="b.pdf")
    assert result["status"] == "throttled"
    assert result["retry_after_s"] == 50
    assert result["waited_s"] == 0
    assert clock.sleeps == []
    assert len(mock.targets) == 1  # no request was made
    assert all_files(area.default) == ["a.pdf"]

    clock.advance(35)  # 15 s left: short enough to sleep
    result = download(url=mock.url("/ok.pdf"), filename="b.pdf")
    assert result["status"] == "saved"
    assert result["waited_s"] == 15
    assert len(mock.targets) == 2


def test_different_hosts_do_not_wait_on_each_other(mock, area, allow_loopback, fake_dns, clock):
    a = download(url=mock.at("a.test", "/ok.pdf"), filename="a.pdf")
    b = download(url=mock.at("b.test", "/ok.pdf"), filename="b.pdf")
    a_again = download(url=mock.at("a.test", "/ok.pdf"), filename="a2.pdf")

    assert a["status"] == b["status"] == a_again["status"] == "saved"
    assert a["waited_s"] == 0 and b["waited_s"] == 0
    assert a_again["waited_s"] == 5
    assert clock.sleeps == [5]


def test_host_names_are_compared_without_case(mock, area, allow_loopback, fake_dns, clock):
    download(url=mock.at("a.test", "/ok.pdf"), filename="a.pdf")
    assert download(url=mock.at("A.TEST", "/ok.pdf"), filename="b.pdf")["waited_s"] == 5


def test_redirect_hops_count_as_requests(mock, area, allow_loopback, clock):
    result = download(url=mock.url("/redirect"), filename="a.pdf")  # three requests to one host

    assert result["status"] == "saved"
    assert result["waited_s"] == 10
    assert clock.sleeps == [5, 5]
    assert counts() == {"requests_last_minute": 3, "requests_last_hour": 3}


# --------------------------------------------------------------------------
# 2. One request at a time per host; hosts run side by side
# --------------------------------------------------------------------------
def test_one_request_at_a_time_per_host(mock, area, allow_loopback, clock):
    async def both():
        return await asyncio.gather(
            server.download_pdf(url=mock.url("/slow.pdf"), filename="a.pdf"),
            server.download_pdf(url=mock.url("/slow.pdf"), filename="b.pdf"),
        )

    results = run(both())

    assert [r["status"] for r in results] == ["saved", "saved"]
    assert mock.httpd.max_inflight == 1
    assert sorted(r["waited_s"] for r in results) == [0, 5]
    assert clock.sleeps == [5]


def test_different_hosts_run_at_the_same_time(mock, area, allow_loopback, fake_dns, clock):
    # /together.pdf answers only while two requests are in flight at once.
    async def both():
        return await asyncio.gather(
            server.download_pdf(url=mock.at("a.test", "/together.pdf"), filename="a.pdf"),
            server.download_pdf(url=mock.at("b.test", "/together.pdf"), filename="b.pdf"),
        )

    results = run(both())

    assert [r["status"] for r in results] == ["saved", "saved"]
    assert clock.sleeps == []


# --------------------------------------------------------------------------
# 3. Global caps
# --------------------------------------------------------------------------
def test_eleventh_request_in_a_minute_is_throttled(mock, area, allow_loopback, fake_dns, clock):
    for i in range(10):
        clock.advance(1)
        assert download(url=mock.at(f"h{i}.test", "/ok.pdf"), filename=f"f{i}.pdf")["status"] == "saved"
    clock.advance(1)

    result = download(url=mock.at("h10.test", "/ok.pdf"), filename="f10.pdf")
    assert result["status"] == "throttled"
    assert result["retry_after_s"] == 50  # the first request leaves the minute in 50 s
    assert "10 requests per minute" in result["message"]
    assert len(mock.targets) == 10
    assert counts()["requests_last_minute"] == 10

    clock.advance(49)
    assert download(url=mock.at("h10.test", "/ok.pdf"), filename="f10.pdf")["retry_after_s"] == 1
    clock.advance(1)
    assert download(url=mock.at("h10.test", "/ok.pdf"), filename="f10.pdf")["status"] == "saved"
    assert len(mock.targets) == 11
    assert clock.sleeps == []


def test_sixty_first_request_in_an_hour_is_throttled(mock, area, allow_loopback, fake_dns, clock):
    start = clock.now()
    for i in range(60):
        if i and i % 10 == 0:
            clock.advance(61)  # stay under the per-minute cap
        result = download(url=mock.at(f"h{i % 10}.test", "/ok.pdf"), filename="f.pdf", overwrite=True)
        assert result["status"] == "saved"
    clock.advance(61)
    elapsed = clock.now() - start
    assert elapsed == 6 * 61

    result = download(url=mock.at("h0.test", "/ok.pdf"), filename="f.pdf", overwrite=True)
    assert result["status"] == "throttled"
    assert result["retry_after_s"] == HOUR - elapsed  # when the first request turns an hour old
    assert "60 requests per hour" in result["message"]
    assert len(mock.targets) == 60
    assert counts() == {"requests_last_minute": 0, "requests_last_hour": 60}

    clock.advance(HOUR - elapsed)
    result = download(url=mock.at("h0.test", "/ok.pdf"), filename="f.pdf", overwrite=True)
    assert result["status"] == "saved"
    assert len(mock.targets) == 61


def test_caps_are_configurable(mock, area, allow_loopback, fake_dns, monkeypatch):
    monkeypatch.setenv("PDF_MAX_PER_MIN", "2")
    statuses = [
        download(url=mock.at(f"h{i}.test", "/ok.pdf"), filename=f"f{i}.pdf")["status"] for i in range(3)
    ]
    assert statuses == ["saved", "saved", "throttled"]


def test_cap_reached_in_the_middle_of_a_redirect_chain(mock, area, allow_loopback, monkeypatch):
    monkeypatch.setenv("PDF_MAX_PER_MIN", "2")
    result = download(url=mock.url("/redirect"), filename="a.pdf")  # needs three requests

    assert result["status"] == "throttled"
    assert result["retry_after_s"] >= 1
    assert len(mock.targets) == 2
    assert all_files(area.allowed) == []


# --------------------------------------------------------------------------
# 4. Cooldown after a refusal
# --------------------------------------------------------------------------
def test_403_puts_the_host_in_cooldown_until_it_expires(mock, area, allow_loopback, fake_dns, clock):
    refused = download(url=mock.url("/forbidden"), filename="a.pdf")
    assert refused["status"] == "http_error"
    assert refused["http_status"] == 403
    assert refused["retry_after_s"] == 900
    assert "cooldown for 15 min" in refused["message"]

    clock.advance(60)
    blocked = download(url=mock.url("/ok.pdf"), filename="a.pdf")
    assert blocked["status"] == "cooldown"
    assert blocked["retry_after_s"] == 840
    assert blocked["reason"] == 'HTTP 403 "Access Denied"'
    assert 'HTTP 403 "Access Denied"' in blocked["message"]
    assert blocked["waited_s"] == 0
    assert len(mock.targets) == 1  # the network was not touched
    assert counts()["requests_last_hour"] == 1
    assert all_files(area.allowed) == []

    # Another host is not affected.
    assert download(url=mock.at("other.test", "/ok.pdf"), filename="o.pdf")["status"] == "saved"

    clock.advance(839)
    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["retry_after_s"] == 1
    clock.advance(1)
    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "saved"


@pytest.mark.parametrize("code", [403, 429, 503])
def test_statuses_that_start_a_cooldown(mock, area, allow_loopback, code):
    assert download(url=mock.url(f"/status?code={code}"), filename="a.pdf")["retry_after_s"] == 900

    blocked = download(url=mock.url("/ok.pdf"), filename="a.pdf")
    assert blocked["status"] == "cooldown"
    assert blocked["reason"] == f'HTTP {code} "Slow Down"'


@pytest.mark.parametrize("code", [400, 401, 404, 410, 500, 502])
def test_other_error_statuses_do_not_start_a_cooldown(mock, area, allow_loopback, code):
    result = download(url=mock.url(f"/status?code={code}"), filename="a.pdf")
    assert result["status"] == "http_error"
    assert result["retry_after_s"] is None

    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "saved"


def test_cooldown_length_is_configurable(mock, area, allow_loopback, monkeypatch):
    monkeypatch.setenv("PDF_COOLDOWN_MIN", "2")
    assert download(url=mock.url("/forbidden"), filename="a.pdf")["retry_after_s"] == 120


def test_retry_after_longer_than_the_cooldown_is_honoured(mock, area, allow_loopback, clock):
    result = download(url=mock.url("/status?code=503&retry=3600"), filename="a.pdf")
    assert result["retry_after_s"] == 3600

    clock.advance(901)  # the plain 15-minute cooldown would be over by now
    blocked = download(url=mock.url("/ok.pdf"), filename="a.pdf")
    assert blocked["status"] == "cooldown"
    assert blocked["retry_after_s"] == 2699
    assert len(mock.targets) == 1

    clock.advance(2699)
    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "saved"


def test_retry_after_shorter_than_the_cooldown_does_not_shorten_it(mock, area, allow_loopback):
    assert download(url=mock.url("/status?code=429&retry=30"), filename="a.pdf")["retry_after_s"] == 900


def test_retry_after_is_capped_at_24_hours(mock, area, allow_loopback):
    result = download(url=mock.url("/status?code=503&retry=99999999"), filename="a.pdf")
    assert result["retry_after_s"] == 24 * HOUR


def test_parse_retry_after(clock):
    now = clock.now()
    assert server._parse_retry_after("120", now) == 120
    assert server._parse_retry_after(" 7 ", now) == 7
    assert server._parse_retry_after(formatdate(now + 1800, usegmt=True), now) == 1800
    assert server._parse_retry_after(formatdate(now - 60, usegmt=True), now) is None  # in the past
    for junk in (None, "", "0", "-5", "soon", "1e9", "12.5"):
        assert server._parse_retry_after(junk, now) is None


def test_redirect_into_a_host_in_cooldown_stops_there(mock, area, allow_loopback, fake_dns):
    download(url=mock.at("cold.test", "/forbidden"), filename="a.pdf")
    target = mock.at("cold.test", "/ok.pdf")

    result = download(url=mock.url(f"/redirect-to?to={target}"), filename="a.pdf")

    assert result["status"] == "cooldown"
    assert "cold.test" in result["message"]
    assert mock.targets == ["/forbidden", f"/redirect-to?to={target}"]


# --------------------------------------------------------------------------
# 4b. The rewrite fallback
# --------------------------------------------------------------------------
def test_fallback_still_runs_once_after_a_403_then_the_host_is_in_cooldown(
    mock, area, allow_loopback, mock_rule, clock
):
    url = mock.url("/cd/system/files?file=dam/a.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"  # the second attempt went ahead despite the 403
    assert mock.targets == ["/cd/system/files/dam/a.pdf", "/cd/system/files?file=dam/a.pdf"]
    assert result["waited_s"] == 5  # the fallback is a request like any other
    assert clock.sleeps == [5]
    first, second = result["attempts"]
    assert (first["status"], first["http_status"], first["retry_after_s"]) == ("http_error", 403, 900)
    assert (second["status"], second["http_status"]) == ("saved", 200)
    assert (area.default / "a.pdf").read_bytes() == OTHER_PDF_BYTES

    # ...but the host is in cooldown now, for either form of the URL.
    for again in (url, mock.url("/ok.pdf")):
        blocked = download(url=again, filename="b.pdf")
        assert blocked["status"] == "cooldown"
        assert blocked["retry_after_s"] == 895
        assert "attempts" not in blocked
    assert len(mock.targets) == 2
    assert counts()["requests_last_hour"] == 2


def test_fallback_that_is_also_refused_leaves_the_host_in_cooldown(
    mock, area, allow_loopback, mock_rule, clock
):
    result = download(url=mock.url("/dd/system/files?file=dam/a.pdf"), filename="a.pdf")

    assert result["status"] == "http_error"
    assert result["http_status"] == 403
    assert result["retry_after_s"] == 900
    assert [a["http_status"] for a in result["attempts"]] == [403, 403]
    assert len(mock.targets) == 2  # the original URL was tried once, not more

    assert download(url=mock.url("/ok.pdf"), filename="b.pdf")["status"] == "cooldown"
    assert len(mock.targets) == 2


def test_no_fallback_when_the_host_was_already_in_cooldown(mock, area, allow_loopback, mock_rule):
    download(url=mock.url("/forbidden"), filename="a.pdf")

    result = download(url=mock.url("/cd/system/files?file=dam/a.pdf"), filename="a.pdf")

    assert result["status"] == "cooldown"
    assert result["rewritten_url"] == mock.url("/cd/system/files/dam/a.pdf")
    assert "attempts" not in result
    assert mock.targets == ["/forbidden"]


# --------------------------------------------------------------------------
# 5. What does not count
# --------------------------------------------------------------------------
def test_exists_makes_no_request_and_does_not_count(mock, area, allow_loopback, clock):
    (area.default / "a.pdf").write_bytes(b"already here")

    for _ in range(25):  # more than either the spacing or the per-minute cap would allow
        result = download(url=mock.url("/ok.pdf"), filename="a.pdf")
        assert result["status"] == "exists"
        assert result["waited_s"] == 0
        assert result["retry_after_s"] is None

    assert mock.targets == []
    assert clock.sleeps == []
    assert counts() == {"requests_last_minute": 0, "requests_last_hour": 0}
    assert server.rate_status()["hosts"] == {}
    assert not server.STATE_PATH.exists()


def test_refused_and_invalid_urls_do_not_count(mock, area, allow_loopback, clock):
    for kwargs in (
        {"url": mock.url("/ok.pdf"), "folder": str(area.outside)},
        {"url": "ftp://example.com/a.pdf"},
        {"url": "http://10.1.2.3/a.pdf"},
        {"url": "http://[::1]/a.pdf"},
        {"url": "https://product.tdk.com/en/system/files?file=../a.pdf"},
        {"url": ""},
    ):
        for _ in range(12):
            result = download(filename="a.pdf", **kwargs)
            assert result["status"] == "refused"
            assert result["waited_s"] == 0 and result["retry_after_s"] is None

    assert mock.targets == []
    assert clock.sleeps == []
    assert counts() == {"requests_last_minute": 0, "requests_last_hour": 0}
    assert server.rate_status()["hosts"] == {}


def test_refused_redirect_target_is_not_counted(mock, area, allow_loopback):
    result = download(url=mock.url("/redirect-to?to=http://10.1.2.3/x.pdf"), filename="a.pdf")

    assert result["status"] == "refused"
    assert counts()["requests_last_hour"] == 1  # only the request that was really sent
    assert list(server.rate_status()["hosts"]) == ["127.0.0.1"]


# --------------------------------------------------------------------------
# State: state.json and rate_status
# --------------------------------------------------------------------------
def test_cooldown_survives_a_restart(mock, area, allow_loopback, clock, restart):
    download(url=mock.url("/forbidden"), filename="a.pdf")
    saved = json.loads(server.STATE_PATH.read_text(encoding="utf-8"))
    assert saved["hosts"]["127.0.0.1"]["cooldown"]["reason"] == 'HTTP 403 "Access Denied"'
    assert not server.STATE_PATH.with_name("state.json.tmp").exists()

    restart()
    clock.advance(300)
    blocked = download(url=mock.url("/ok.pdf"), filename="a.pdf")

    assert blocked["status"] == "cooldown"
    assert blocked["retry_after_s"] == 600
    assert blocked["reason"] == 'HTTP 403 "Access Denied"'
    assert len(mock.targets) == 1

    restart()
    clock.advance(600)
    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "saved"


def test_last_request_time_survives_a_restart(mock, area, allow_loopback, clock, restart):
    download(url=mock.url("/ok.pdf"), filename="a.pdf")
    restart()
    clock.advance(1)

    assert download(url=mock.url("/ok.pdf"), filename="b.pdf")["waited_s"] == 4


def test_global_counts_are_memory_only(mock, area, allow_loopback, restart):
    download(url=mock.url("/ok.pdf"), filename="a.pdf")
    assert counts()["requests_last_hour"] == 1
    restart()
    assert counts()["requests_last_hour"] == 0


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{not json",
        b"\xff\xfe\x00garbage",
        b"[]",
        b"null",
        b'{"hosts": 5}',
        b'{"version": 1}',
        b'{"hosts": {"127.0.0.1": "soon"}}',
        b'{"hosts": {"127.0.0.1": {"last_request": "yesterday", "cooldown": []}}}',
        b'{"hosts": {"127.0.0.1": {"cooldown": {"until": "never", "since": null}}}}',
        b'{"hosts": {"127.0.0.1": {"last_request": NaN, "cooldown": {"until": Infinity, "since": true}}}}',
    ],
)
def test_corrupt_state_file_is_ignored(mock, area, allow_loopback, clock, content):
    server.STATE_PATH.write_bytes(content)

    result = download(url=mock.url("/ok.pdf"), filename="a.pdf")

    assert result["status"] == "saved"
    assert result["waited_s"] == 0
    assert clock.sleeps == []
    rewritten = json.loads(server.STATE_PATH.read_text(encoding="utf-8"))  # valid again
    assert rewritten["hosts"]["127.0.0.1"]["last_request"] == clock.now()


def test_state_entries_older_than_24_hours_are_ignored(clock):
    now = clock.now()
    state = {
        "version": 1,
        "hosts": {
            # set 25 h ago: ignored, even though its end is still in the future
            "old.test": {
                "last_request": now - 25 * HOUR,
                "cooldown": {"until": now + HOUR, "since": now - 25 * HOUR, "reason": "HTTP 503"},
            },
            # set 23 h ago: kept
            "recent.test": {
                "last_request": now - 23 * HOUR,
                "cooldown": {"until": now + HOUR, "since": now - 23 * HOUR, "reason": "HTTP 503"},
            },
            # already over: dropped
            "expired.test": {"cooldown": {"until": now - 1, "since": now - HOUR, "reason": "HTTP 403"}},
            # timestamps from the future (clock changed): dropped
            "future.test": {
                "last_request": now + HOUR,
                "cooldown": {"until": now + 2 * HOUR, "since": now + HOUR, "reason": "HTTP 403"},
            },
        },
    }
    server.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")

    hosts = server.rate_status()["hosts"]

    assert list(hosts) == ["recent.test"]
    assert hosts["recent.test"]["cooldown"]["retry_after_s"] == HOUR
    assert hosts["recent.test"]["seconds_since_last_request"] == 23 * HOUR


def test_rate_status(mock, area, allow_loopback, fake_dns, clock):
    empty = server.rate_status()
    assert empty["hosts"] == {}
    assert empty["global"] == {"requests_last_minute": 0, "requests_last_hour": 0}
    assert empty["limits"] == {
        "host_interval_s": 5,
        "max_wait_s": 15,
        "max_per_min": 10,
        "max_per_hour": 60,
        "cooldown_min": 15,
    }

    download(url=mock.at("good.test", "/ok.pdf"), filename="a.pdf")
    clock.advance(90)
    download(url=mock.at("bad.test", "/forbidden"), filename="b.pdf")
    clock.advance(30)
    status = server.rate_status()

    assert list(status["hosts"]) == ["bad.test", "good.test"]
    good, bad = status["hosts"]["good.test"], status["hosts"]["bad.test"]
    assert good["seconds_since_last_request"] == 120
    assert good["last_request"]
    assert good["cooldown"] is None
    assert bad["seconds_since_last_request"] == 30
    assert bad["cooldown"]["retry_after_s"] == 870
    assert bad["cooldown"]["reason"] == 'HTTP 403 "Access Denied"'
    assert bad["cooldown"]["until"]
    assert status["global"] == {"requests_last_minute": 1, "requests_last_hour": 2}
    assert "bad.test" in status["message"]
    json.dumps(status)

    via_mcp = run(server.mcp.call_tool("rate_status", {}))
    assert via_mcp is not None


def test_limits_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("PDF_HOST_INTERVAL_S", "2.5")
    monkeypatch.setenv("PDF_MAX_PER_MIN", "4")
    monkeypatch.setenv("PDF_MAX_PER_HOUR", "20")
    monkeypatch.setenv("PDF_COOLDOWN_MIN", "30")
    assert server.rate_status()["limits"] == {
        "host_interval_s": 2.5,
        "max_wait_s": 15,
        "max_per_min": 4,
        "max_per_hour": 20,
        "cooldown_min": 30,
    }

    for name in ("PDF_HOST_INTERVAL_S", "PDF_MAX_PER_MIN", "PDF_MAX_PER_HOUR", "PDF_COOLDOWN_MIN"):
        monkeypatch.setenv(name, "nonsense")
    assert server.rate_status()["limits"]["max_per_min"] == 10  # bad values fall back to defaults
    assert server.rate_status()["limits"]["host_interval_s"] == 5


# --------------------------------------------------------------------------
# Result fields and the timeout
# --------------------------------------------------------------------------
def test_every_result_has_retry_after_and_waited(mock, area, allow_loopback, clock):
    (area.default / "here.pdf").write_bytes(b"x")
    results = [
        download(url=mock.url("/ok.pdf"), filename="a.pdf"),  # saved
        download(url=mock.url("/ok.pdf"), filename="here.pdf"),  # exists
        download(url=mock.url("/html"), filename="b.pdf"),  # not_pdf
        download(url=mock.url("/missing"), filename="c.pdf"),  # http_error
        download(url=mock.url("/big-declared"), filename="d.pdf"),  # too_large
        download(url="ftp://example.com/a.pdf", filename="e.pdf"),  # refused
        download(url=mock.url("/loop"), filename="f.pdf"),  # throttled (per-minute cap)
        download(url=mock.url("/forbidden"), filename="g.pdf"),  # throttled as well
    ]
    clock.advance(120)
    results.append(download(url=mock.url("/forbidden"), filename="g.pdf"))  # http_error + cooldown
    results.append(download(url=mock.url("/ok.pdf"), filename="h.pdf"))  # cooldown

    assert [r["status"] for r in results] == [
        "saved", "exists", "not_pdf", "http_error", "too_large", "refused",
        "throttled", "throttled", "http_error", "cooldown",
    ]
    for result in results:
        assert "retry_after_s" in result and "waited_s" in result
        assert list(result)[0] == "status" and list(result)[-1] == "message"
        assert "\n" not in result["message"]
        assert (result["retry_after_s"] is not None) == (
            result["status"] in ("throttled", "cooldown") or result.get("http_status") == 403
        )
        json.dumps(result)


def test_waiting_is_not_charged_to_the_timeout(mock, area, allow_loopback, monkeypatch):
    # The one test with a real pause (0.3 s): the spacing wait is longer than
    # PDF_TIMEOUT_S, and the download must still go through.
    monkeypatch.setenv("PDF_TIMEOUT_S", "0.2")
    real_sleep = asyncio.sleep
    slept = []

    async def slow_sleep(seconds):
        slept.append(seconds)
        await real_sleep(0.3)

    monkeypatch.setattr(server, "_sleep", slow_sleep)

    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "saved"
    result = download(url=mock.url("/ok.pdf"), filename="b.pdf")

    assert slept == [5]
    assert result["status"] == "saved"
    assert (area.default / "b.pdf").read_bytes() == PDF_BYTES
