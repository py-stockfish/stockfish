from __future__ import annotations

import os
import threading
from collections import deque
from collections.abc import Iterator
from typing import IO

from .types import StockfishException


class StreamState:
    """State shared between a `Stockfish` object and its streaming thread. It's deliberately separate
    from the `Stockfish` object, so the thread doesn't keep that object alive: otherwise `__del__`
    would never run, and a stream that's been forgotten about would search forever."""

    def __init__(self, multipv: int = 1, done: bool = True) -> None:
        self.cond = threading.Condition()
        # Completed depths: each entry is the list of raw info lines (one per multipv line) for one depth.
        self.history: deque[list[str]] = deque(maxlen=256)
        # Total number of depths completed, including any evicted from the deque.
        self.seq = 0
        # multipv number -> line, for the depth in progress.
        self.pending: dict[int, str] = {}
        self.pending_depth = 0
        self.multipv = multipv
        self.error: Exception | None = None
        self.done = done

    def finish_depth(self) -> None:
        """Must be called with `self.cond` held."""
        if self.pending:
            self.history.append([self.pending[i] for i in sorted(self.pending)])
            self.seq += 1
            self.pending = {}
            self.cond.notify_all()

    def snapshots(self) -> Iterator[list[str]]:
        """Yields the lines of each completed depth in order, blocking until the next one is ready.
        Ends once the stream is done and everything has been yielded."""
        next_seq = 0
        while True:
            with self.cond:
                while self.seq <= next_seq and not self.done:
                    self.cond.wait()
                if self.seq > next_seq:
                    oldest = self.seq - len(self.history)
                    next_seq = max(next_seq, oldest)
                    snapshot = list(self.history[next_seq - oldest])
                    next_seq += 1
                elif self.error is not None:
                    raise self.error
                else:
                    return
            yield snapshot


def stream_reader(stdout: IO[str], state: StreamState, debug_view: bool) -> None:
    """Runs in the streaming thread, and is the only thing reading stdout while streaming.

    This reads from the file descriptor with `os.read`, instead of calling `stdout.readline()`. A daemon
    thread that's blocked in `readline()` holds the buffered reader's lock, and Python 3.11 and 3.12
    kill daemon threads at interpreter exit without releasing it, which later makes Python abort."""
    try:
        buffer = b""
        while True:
            chunk = os.read(stdout.fileno(), 65536)
            if not chunk:
                raise StockfishException("The Stockfish process ended while streaming.")
            *lines, buffer = (buffer + chunk).split(b"\n")
            for raw_line in lines:
                if handle_line(raw_line.decode().strip(), state, debug_view):
                    return
    # Any failure has to reach the consumer, so catch everything.
    except Exception as e:  # noqa: BLE001
        state.error = e
    finally:
        with state.cond:
            state.done = True
            state.cond.notify_all()


def handle_line(line: str, state: StreamState, debug_view: bool) -> bool:
    """Returns whether `line` is the final "bestmove" line of the search."""
    if debug_view:
        print(line)
    tokens = line.split()
    if tokens[:1] == ["bestmove"]:
        return True
    if (
        tokens[:1] != ["info"]
        or not all(t in tokens for t in ("depth", "score", "pv"))
        or "lowerbound" in tokens
        or "upperbound" in tokens
    ):
        return False
    depth = int(tokens[tokens.index("depth") + 1])
    multipv = int(tokens[tokens.index("multipv") + 1]) if "multipv" in tokens else 1
    with state.cond:
        if depth != state.pending_depth:
            state.finish_depth()
            state.pending_depth = depth
        state.pending[multipv] = line
        if len(state.pending) >= state.multipv:
            state.finish_depth()
    return False
