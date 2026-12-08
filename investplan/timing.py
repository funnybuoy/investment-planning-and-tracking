import time
from contextlib import contextmanager


@contextmanager
def timed_phase(name: str):
    """
    Prints a timestamped start/end + elapsed duration around a pipeline
    phase. Needed because these phases run as background or containerized
    processes with Python's stdout fully buffered (no TTY attached) — a
    plain print() with no timestamp and no flush gives no way to
    reconstruct where time actually went after the fact, confirmed real
    this session on both a local background run and a Docker container.
    flush=True bypasses Python's own buffering; the timestamp is what lets
    phases be compared after the fact even if the output is only visible
    once the whole run finishes.
    """
    start = time.time()
    print(f"[{time.strftime('%H:%M:%S')}] START {name}", flush=True)
    yield
    elapsed = time.time() - start
    print(f"[{time.strftime('%H:%M:%S')}] END   {name} ({elapsed:.1f}s)", flush=True)


def mark(label: str):
    """
    A lighter-weight alternative to timed_phase for an inline fetch loop
    that isn't factored into its own function — wrapping those in a `with`
    block would mean re-indenting the whole loop body. Two calls (before
    and after the loop) give the same timestamped phase boundary; the
    elapsed time is just the difference between the two printed clock
    times, read by eye rather than computed automatically.
    """
    print(f"[{time.strftime('%H:%M:%S')}] {label}", flush=True)
