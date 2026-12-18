import threading
import time

import pytest

from app import supabase_client
from app.concurrency import run_parallel


def test_results_come_back_in_order_and_run_concurrently():
    started = []

    def slow(n):
        def run():
            started.append(threading.get_ident())
            time.sleep(0.2)
            return n
        return run

    t0 = time.perf_counter()
    assert run_parallel(*[slow(n) for n in range(5)]) == [0, 1, 2, 3, 4]
    assert time.perf_counter() - t0 < 0.6          # 5 x 0.2 s sequentially would be 1.0 s
    assert len(set(started)) > 1


def test_the_first_error_is_raised():
    def boom():
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        run_parallel(lambda: 1, boom, lambda: 3)


def test_the_request_call_tally_follows_work_into_the_pool():
    stats = {"calls": 0, "seconds": 0.0}
    token = supabase_client.CALL_STATS.set(stats)
    try:
        run_parallel(lambda: supabase_client.CALL_STATS.get() is stats, lambda: supabase_client.CALL_STATS.get() is stats)
        assert all(run_parallel(lambda: supabase_client.CALL_STATS.get() is stats, lambda: supabase_client.CALL_STATS.get() is stats))
    finally:
        supabase_client.CALL_STATS.reset(token)


def test_a_single_task_just_runs_inline():
    assert run_parallel(lambda: 7) == [7]
