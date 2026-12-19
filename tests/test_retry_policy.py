from __future__ import annotations

import json
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from support import CREDENTIAL, MODEL, Clock, accepted, client, completed, refused, sync_upload

import machinera as m
from machinera._contract import (
    ERROR_CODES,
    SYNC_CAP_FALLBACK_CODES,
    SYNC_FALLBACK_CODES,
    SYNC_REPLAYABLE_CODES,
)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_busy_burst_replays_identical_sync_body(asynchronous: bool) -> None:
    bodies = []
    clock = Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/transcriptions"
        bodies.append(request.content)
        if len(bodies) <= 3:
            return refused(4001)
        return httpx.Response(200, json={"text": "done"})

    with client(handler, clock, asynchronous=asynchronous) as sdk:
        assert sync_upload(sdk).text == "done"
    assert len(bodies) == 4 and len(set(bodies)) == 1
    assert clock.sleeps == [0.25, 0.5, 1.0]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("keyed", [False, True])
def test_transfer_failure_needs_a_key(keyed: bool, asynchronous: bool) -> None:
    posts = []
    clock = Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return completed()
        posts.append((request.content, request.headers.get("idempotency-key")))
        if len(posts) == 1:
            return httpx.Response(502, json={"error": {"code": 4004}}, headers={"Retry-After": "3"})
        return accepted()

    with client(handler, clock, asynchronous=asynchronous) as sdk:
        if keyed:
            assert sync_upload(sdk, idempotency_key="saved").job_id == "job-1"
            assert posts == [posts[0]] * 2 and posts[0][1] == "saved"
            assert clock.sleeps == [3]
        else:
            with pytest.raises(m.InternalServerError) as caught:
                sync_upload(sdk)
            assert caught.value.attempts == len(posts) == 1
            assert caught.value.code == 4004 and not caught.value.is_transient
            assert not clock.sleeps


@pytest.mark.parametrize("asynchronous", [False, True])
def test_budget_retains_refusal_details(asynchronous: bool) -> None:
    clock = Clock()

    def handler(_: httpx.Request) -> httpx.Response:
        response = refused(4001)
        response.headers["Retry-After"] = "2"
        return response

    with client(
        handler, clock, asynchronous=asynchronous, timeout=m.TimeoutPolicy(deadline=3)
    ) as sdk:
        with pytest.raises(m.DeadlineExceededError) as caught:
            sync_upload(sdk)
    error = caught.value
    assert clock.sleeps == [2] and error.attempts == 2
    assert (error.status, error.code, error.request_id) == (503, 4001, "r-1")
    assert error.retryable is False


@pytest.mark.parametrize("hint", ["61", "86400", "9" * 400])
def test_excessive_minimum_stops_without_early_retry(hint: str) -> None:
    clock = Clock()
    response = refused(4001)
    response.headers["Retry-After"] = hint
    with client(lambda _: response, clock) as sdk:
        with pytest.raises(m.InternalServerError) as caught:
            sdk.get_job("job-1")
    assert caught.value.attempts == 1 and not clock.sleeps


def test_certificate_verification_is_permanent() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("TLS") from ssl.SSLCertVerificationError()

    with client(handler) as sdk:
        with pytest.raises(m.APIConnectionError) as caught:
            sdk.get_job("job-1")
    assert caught.value.attempts == 1 and caught.value.retryable is False


def test_public_code_veto_cannot_be_overridden() -> None:
    with client(lambda _: pytest.fail("unexpected HTTP")) as sdk:
        for code, entry in ERROR_CODES.items():
            response = httpx.Response(
                entry.status, json={"error": {"code": code, "retryable": True}}
            )
            assert sdk._error(response, terminal=entry.status == 200).retryable is entry.retryable


def test_attempts_belong_to_the_failing_poll() -> None:
    responses = iter([refused(4001), accepted(), refused(4001), refused(4001), refused(4001)])
    with client(lambda _: next(responses), max_retries=2) as sdk:
        with pytest.raises(m.InternalServerError) as caught:
            sdk.transcribe_url("https://example.org/a", model=MODEL)
    error = caught.value
    assert (error.phase, error.job_id, error.attempts) == ("poll", "job-1", 3)
    assert (error.code, error.retryable, error.status, error.request_id) == (4001, True, 503, "r-1")


def test_concurrent_url_retries_isolate_keys_and_bodies() -> None:
    barrier = threading.Barrier(32, timeout=15)
    lock = threading.Lock()
    posts: dict[str, list[tuple[str, bytes]]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return completed(job=request.url.path.split("/")[-1])
        job = json.loads(request.content)["url"].split("/")[-1]
        with lock:
            entries = posts.setdefault(job, [])
            entries.append((request.headers["idempotency-key"], request.content))
            attempt = len(entries)
        if attempt == 1:
            barrier.wait()
            return refused(4001)
        if attempt == 2:
            raise httpx.ReadError("connection reset")
        return httpx.Response(202, json={"id": job})

    with (
        m.Machinera(
            api_key=CREDENTIAL, transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as sdk,
        ThreadPoolExecutor(32) as pool,
    ):
        jobs = [f"job-{i}" for i in range(32)]
        results = pool.map(
            lambda job: sdk.transcribe_url(f"https://example.org/{job}", model=MODEL).job_id,
            jobs,
        )
        assert list(results) == jobs
    assert len({entries[0][0] for entries in posts.values()}) == len(jobs)
    assert all(len(entries) == 3 and len(set(entries)) == 1 for entries in posts.values())


@pytest.mark.parametrize("key", [None, "saved"])
def test_long_deadline_cannot_replay_after_key_retention(key: str | None) -> None:
    clock = Clock()
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        clock.now += m.DEFAULT_IDEMPOTENCY_REPLAY_WINDOW_S
        raise httpx.ReadError("reset")

    with client(handler, clock) as sdk:
        with pytest.raises(m.DeadlineExceededError) as caught:
            sdk.transcribe_url(
                "https://example.org/a", model=MODEL, deadline=200000, idempotency_key=key
            )
    assert len(attempts) == caught.value.attempts == 1
    assert not caught.value.is_transient
    assert clock.sleeps == []


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "code,status",
    [
        (code, 500)
        for code in sorted(
            SYNC_REPLAYABLE_CODES
            | SYNC_FALLBACK_CODES
            | SYNC_CAP_FALLBACK_CODES
            | {code for code, entry in ERROR_CODES.items() if entry.status == 429}
        )
    ]
    + [(4004, 429), (4001, 502), (4999, 429), (4002, 503), (4008, 502), (4008, 413), (4999, 413)],
)
def test_mismatched_or_unknown_code_does_not_prove_sync_refusal(
    asynchronous: bool, code: int, status: int
) -> None:
    requests = []
    clock = Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        return httpx.Response(status, json={"error": {"code": code, "retryable": True}})

    with client(handler, clock, asynchronous=asynchronous) as sdk:
        with pytest.raises(m.APIStatusError) as caught:
            sync_upload(sdk)
    assert requests == [("POST", "/v1/audio/transcriptions")]
    assert not clock.sleeps
    assert (caught.value.status, caught.value.code, caught.value.phase) == (
        status,
        code,
        "sync_submit",
    )
    assert caught.value.attempts == 1 and not caught.value.is_transient
