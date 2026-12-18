import contextvars
from concurrent.futures import ThreadPoolExecutor

# Each Supabase call is a network round trip, so a handler that needs ten independent queries should wait for one
# round trip, not ten. Tasks submitted here must not submit further tasks (no nesting), or a busy pool could deadlock.
_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="fanout")


def run_parallel(*thunks):
    """Run independent no-argument callables concurrently and return their results in the same order.

    The caller's context (the per-request call tally) is carried into each task. The first error is raised.
    """
    if len(thunks) == 1:
        return [thunks[0]()]
    futures = [_pool.submit(contextvars.copy_context().run, thunk) for thunk in thunks]
    return [f.result() for f in futures]
