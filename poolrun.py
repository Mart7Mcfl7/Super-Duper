"""One process-pool runner for the four matchers (music, pictures, videos, models).

Each matcher carried a copy of the same ~50 lines: a spawn-context
ProcessPoolExecutor with an inline fallback, a result -> info dict handler, a
batched cache store flushed mid-run, progress reporting at a fixed interval,
and the cancel handshake (shutdown with cancel_futures, flush the partial
batch, return empty). They differed only in the batch sizes (200/200/50/25),
the report intervals (25/25/5/2), the chunk sizes (4/8/2/1) and the pool
thresholds - all of which are parameters here.

The matchers keep their own compute_one (the worker-process entry), their
accept(result) (what to remember from one result) and their store(rows)
(how a batch of raw results becomes cache rows). This module owns the pool,
the batching, the reporting and the cancellation.

A BrokenProcessPool from a hard worker crash propagates to the caller: the
matchers' workers already report per-file errors in their result tuples, so
a broken pool means something worse than one bad file.

Standard library only.
"""

from __future__ import annotations

import multiprocessing
import threading
from concurrent.futures import ProcessPoolExecutor
from typing import Callable, Optional, Sequence


def run(
    paths: Sequence[str],
    compute: Callable[[str], tuple],
    accept: Callable[[tuple], None],
    store: Callable[[list], None],
    *,
    workers: int,
    chunksize: int,
    pool_min: int,
    batch_size: int,
    report_every: int,
    phase: str,
    report: Optional[Callable[[str, int, int], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> bool:
    """Compute over `paths`; returns True when the caller's cancel flag fired.

    - `workers == 0` or at most `pool_min` paths: run inline, no pool (a pool
      costs seconds to start; tiny batches do not pay for it).
    - Otherwise: ProcessPoolExecutor with a spawn context (the bundled app
      relies on spawn; see selftest_workers.py), `chunksize` tasks per worker
      submission, results consumed in order.
    - Every result goes to accept() in order; the raw results are also
      buffered and flushed through store() every `batch_size` of them, and
      the final partial batch is flushed at the end - ALSO when cancelled, so
      a cancelled search still caches what it computed.
    - report(phase, done, total) is called once at the start and every
      `report_every` results, and once more when the last result arrives.
    - Cancellation is checked after every result: the pool is shut down with
      cancel_futures=True (queued work is dropped, running work finishes).
    """
    total = len(paths)
    if report is not None:
        report(phase, 0, total)
    done = 0
    batch: list = []

    def cancelled() -> bool:
        return cancel_flag is not None and cancel_flag.is_set()

    def handle(result: tuple) -> None:
        nonlocal done
        accept(result)
        batch.append(result)
        done += 1
        if report is not None and (done % report_every == 0 or done == total):
            report(phase, done, total)
        if len(batch) >= batch_size:
            store(batch[:])
            batch.clear()

    if workers and total > pool_min:
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(workers, mp_context=ctx) as pool:
            for result in pool.map(compute, list(paths), chunksize=chunksize):
                handle(result)
                if cancelled():
                    pool.shutdown(wait=True, cancel_futures=True)
                    break
    else:
        for path in paths:
            handle(compute(path))
            if cancelled():
                break
    store(batch)                                  # also when cancelled: cache the partial work
    return cancel_flag is not None and cancel_flag.is_set()


# --- self-test helpers (module level so spawn can pickle them) ----------------

def _selftest_compute(path: str) -> tuple:
    """(path, path doubled, length, computing pid) - a stand-in compute_one."""
    import os

    return (path, path + path, len(path), os.getpid())


def _selftest_crash(path: str) -> tuple:
    """Dies mid-task: the pool must report BrokenProcessPool, not hang."""
    import os

    os._exit(1)


if __name__ == "__main__":
    import os
    from concurrent.futures.process import BrokenProcessPool

    paths = [f"p{i}" for i in range(5)]
    expected = [_selftest_compute(p) for p in paths]

    # --- inline path: order, batching, reporting, final flush ---------------
    accepted: list = []
    events: list = []
    batches: list = []
    cancelled = run(
        paths, _selftest_compute, accepted.append,
        lambda rows: batches.append(list(rows)),
        workers=0, chunksize=4, pool_min=8, batch_size=2, report_every=2,
        phase="Phase", report=lambda ph, d, t: events.append((ph, d, t)),
    )
    assert cancelled is False
    assert accepted == expected, accepted
    assert batches == [expected[0:2], expected[2:4], expected[4:5]], batches
    assert events == [("Phase", 0, 5), ("Phase", 2, 5), ("Phase", 4, 5), ("Phase", 5, 5)], events
    assert all(pid == os.getpid() for _p, _d, _l, pid in accepted)

    # --- cancel before start: the first result is still accepted and cached --
    flag = threading.Event()
    flag.set()
    accepted, batches = [], []
    cancelled = run(paths, _selftest_compute, accepted.append, batches.append,
                    workers=0, chunksize=4, pool_min=8, batch_size=2, report_every=2,
                    phase="Phase", cancel_flag=flag)
    assert cancelled is True
    assert accepted == expected[0:1], accepted
    assert batches == [expected[0:1]], batches

    # --- pool path: same results, in order, in real worker processes ---------
    accepted, batches = [], []
    cancelled = run(paths + ["p5", "p6"], _selftest_compute, accepted.append,
                    lambda rows: batches.append(list(rows)),
                    workers=2, chunksize=1, pool_min=0, batch_size=3, report_every=2,
                    phase="Phase", cancel_flag=None)
    assert cancelled is False
    assert [(p, d, l) for p, d, l, _pid in accepted] == \
        [(p, p + p, len(p)) for p in paths + ["p5", "p6"]], accepted
    assert batches == [accepted[0:3], accepted[3:6], accepted[6:7]], batches
    assert all(pid != os.getpid() for _p, _d, _l, pid in accepted), "pool must not run inline"

    # --- pool cancel: first result kept, then stop ---------------------------
    flag = threading.Event()
    flag.set()
    accepted = []
    cancelled = run(paths, _selftest_compute, accepted.append, lambda rows: None,
                    workers=2, chunksize=1, pool_min=0, batch_size=2, report_every=2,
                    phase="Phase", cancel_flag=flag)
    assert cancelled is True
    assert [(p, d, l) for p, d, l, _pid in accepted] == \
        [(p, p + p, len(p)) for p in paths[:1]], accepted

    # --- a worker that dies mid-task surfaces as BrokenProcessPool -----------
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(1, mp_context=ctx) as pool:
        future = pool.submit(_selftest_crash, "boom")
        try:
            future.result(timeout=60)
            raise AssertionError("a dead worker must break the pool, not return a result")
        except BrokenProcessPool:
            pass

    print("poolrun OK")
