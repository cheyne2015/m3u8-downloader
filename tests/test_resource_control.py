import threading

import pytest

from m3u8_downloader.resource_control import NetworkBudget, merge_slot
from m3u8_downloader.downloader import DownloadCancelled


def test_limit_is_local_and_recovers_gradually():
    budget = NetworkBudget()
    a, b = "a.test", "b.test"
    budget.feedback(a, 8, 429)
    assert budget.limit(a, 8) == 4
    assert budget.limit(b, 8) == 8
    assert budget.limit(a, 2) <= 2
    for _ in range(8):
        budget.feedback(a, 8, 200)
    assert budget.limit(a, 8) == 5
    for _ in range(80):
        budget.feedback(a, 8, 200)
    assert budget.limit(a, 8) == 8


def test_merge_slot_wait_is_cancellable_and_does_not_leak():
    stop = threading.Event()
    with merge_slot(stop):
        stop.set()
        with pytest.raises(DownloadCancelled):
            with merge_slot(stop):
                pytest.fail("不应进入合并")
    stop.clear()
    with merge_slot(stop):
        pass


def test_limited_host_waits_but_other_sites_can_start():
    budget = NetworkBudget()
    stop = threading.Event()
    budget.feedback("a", 2, 429)
    started = threading.Event()
    def run():
        with budget.slot("a", 2, stop):
            started.set()
    with budget.slot("a", 2, stop):
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        with budget.slot("b", 2, stop):
            assert not started.wait(0.1)
    worker.join(2)
    assert started.is_set()


def test_timeout_budget_keeps_site_limit_for_smaller_parallel_task():
    budget = NetworkBudget()
    budget.feedback("slow", 8, 504)
    assert budget.limit("slow", 8) == 4
    budget.feedback("slow", 2, 200)
    assert budget.limit("slow", 8) == 4
    assert budget.limit("slow", 2) == 2
    assert budget.limit("other", 8) == 8


def test_merge_cost_logged_even_when_validation_fails():
    messages = []
    with pytest.raises(ValueError):
        with merge_slot(None, messages.append):
            raise ValueError()
    assert any("耗时" in line and "内存" in line for line in messages)
    with merge_slot(None):
        pass
