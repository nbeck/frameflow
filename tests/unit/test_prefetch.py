"""Prefetcher scheduling: one worker, at most one job in flight per display (RM6b)."""

import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from typing import Any

import pytest

from frameflow.services.prefetch import Prefetcher

pytestmark = pytest.mark.unit


class InlineExecutor(Executor):
    """Runs each job at once on the caller's thread."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        future.set_result(fn(*args, **kwargs))
        return future


def test_submit_runs_the_job_and_frees_the_display() -> None:
    prefetcher = Prefetcher(InlineExecutor())
    ran: list[str] = []

    assert prefetcher.submit("kitchen", lambda: ran.append("first")) is True
    assert prefetcher.submit("kitchen", lambda: ran.append("second")) is True

    assert ran == ["first", "second"]


def test_a_failing_job_is_dropped_and_frees_the_display() -> None:
    prefetcher = Prefetcher(InlineExecutor())

    def boom() -> None:
        raise RuntimeError("synthetic")

    assert prefetcher.submit("kitchen", boom) is True
    assert prefetcher.submit("kitchen", lambda: None) is True


def test_at_most_one_job_in_flight_per_display() -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    prefetcher = Prefetcher(executor)
    started, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def blocking() -> None:
        calls.append("kitchen")
        started.set()
        release.wait(5)

    try:
        assert prefetcher.submit("kitchen", blocking) is True
        assert started.wait(5)
        assert prefetcher.submit("kitchen", lambda: calls.append("again")) is False
        assert prefetcher.submit("hall", lambda: calls.append("hall")) is True
    finally:
        release.set()
        executor.shutdown(wait=True)

    assert calls == ["kitchen", "hall"]


def test_close_cancels_queued_jobs_and_drops_later_submits() -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    prefetcher = Prefetcher(executor)
    started, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def blocking() -> None:
        started.set()
        release.wait(5)

    try:
        assert prefetcher.submit("kitchen", blocking) is True
        assert started.wait(5)
        assert prefetcher.submit("hall", lambda: calls.append("hall")) is True  # queued

        prefetcher.close()

        assert prefetcher.submit("porch", lambda: calls.append("porch")) is False
    finally:
        release.set()
        executor.shutdown(wait=True)

    assert calls == []


def test_close_before_any_submit_is_safe() -> None:
    prefetcher = Prefetcher()

    prefetcher.close()

    assert prefetcher.submit("kitchen", lambda: None) is False


def test_submit_to_an_executor_shut_down_meanwhile_is_dropped() -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    executor.shutdown()  # as if close() ran between the in-flight check and the submit
    prefetcher = Prefetcher(executor)

    assert prefetcher.submit("kitchen", lambda: None) is False
    assert prefetcher.submit("kitchen", lambda: None) is False  # not left in flight
    assert prefetcher._in_flight == set()


def test_default_pool_runs_jobs_on_a_prefetch_thread() -> None:
    prefetcher = Prefetcher()
    names: list[str] = []
    done = threading.Event()

    def job() -> None:
        names.append(threading.current_thread().name)
        done.set()

    try:
        assert prefetcher.submit("kitchen", job) is True
        assert done.wait(5)
    finally:
        prefetcher.close()

    assert names[0].startswith("frameflow-prefetch")
