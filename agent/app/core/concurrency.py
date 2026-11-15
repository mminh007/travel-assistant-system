# app/core/concurrency.py
# ISS-013 FIX: Replaced asyncio.Semaphore (FIFO) with PrioritySemaphore (SRPT).
#
# ROOT CAUSE (Vòng 2 — 1,000 VUs): Standard asyncio.Semaphore is FIFO. When
# 1,010 concurrent sessions each held a slot at node N and released it, they were
# all placed at the end of the global FIFO queue. New arrivals to node N+1 were
# interleaved with requests still at node N, causing breadth-first traversal of
# the graph. Only 16 sessions (1.6%) reached final_synthesizer in 18 minutes.
#
# FIX: PrioritySemaphore uses a min-heap (heapq). Requests closest to completion
# get the highest priority (lowest heap value → scheduled first).
# This implements Shortest Remaining Processing Time (SRPT) scheduling:
# sessions deeper in the graph are always preferred over new arrivals.
#
# PRIORITY LEVELS (lower number = higher priority):
#   0 → final_synthesizer       (last node — almost done, highest priority)
#   1 → travel_react_agent/extractor at task 3-4  (deep multi-task)
#   2 → travel_react_agent/extractor at task 1-2  (early multi-task)
#   3 → planner / support / clarification         (planning phase)
#   4 → input_guardrail                           (new arrivals)
#   5 → background workers (ShadowEval, FactExtraction)  (lowest priority)

import asyncio
import heapq
import time
from typing import Optional
from app.core.settings import settings

# ─── Node → Priority mapping ────────────────────────────────────────────────
# Used by invoke_llm_with_limit() in config.py to pass a priority hint.
NODE_PRIORITY: dict[str, int] = {
    # Closest to completion — always finish these first
    "final_synthesizer":  0,
    # Deep graph nodes (task 3-4 range handled dynamically via task_index offset)
    "finding_extractor":  1,
    "output_guardrail":   1,
    # Mid-graph executor (priority set dynamically by task index in config.py)
    "travel_react_agent": 2,
    # Planning phase nodes
    "planner_agent":      3,
    "support_agent":      3,
    "clarification_agent": 3,
    # Entry point — newest arrivals
    "input_guardrail":    4,
    # Background — never starve foreground users
    "shadow_eval_worker": 5,
    "fact_extractor_worker": 5,
}

_DEFAULT_PRIORITY = 3  # Fallback for any node not in the mapping above


class _WaiterEntry:
    """
    Heap entry for PrioritySemaphore.

    Ordering: (priority, sequence_number)
    - Lower priority number = higher urgency = served first.
    - sequence_number is a monotonically increasing counter used as a
      tiebreaker so that the heap is a stable sort (FIFO within same priority).
    """
    __slots__ = ("priority", "seq", "future")

    def __init__(self, priority: int, seq: int, future: asyncio.Future):
        self.priority = priority
        self.seq = seq
        self.future = future

    def __lt__(self, other: "_WaiterEntry") -> bool:
        if self.priority != other.priority:
            return self.priority < other.priority
        return self.seq < other.seq


class PrioritySemaphore:
    """
    asyncio-compatible semaphore with SRPT (priority) scheduling.

    API is intentionally compatible with asyncio.Semaphore so it can be used
    as a drop-in replacement with `async with sem:` or `await sem.acquire()`.

    Usage:
        async with priority_semaphore.acquire(priority=0):
            ...  # critical path
    """

    def __init__(self, value: int):
        if value < 0:
            raise ValueError("Semaphore initial value must be >= 0")
        self._value = value
        self._waiters: list[_WaiterEntry] = []  # min-heap
        self._seq = 0  # monotonic tiebreaker
        self._lock = asyncio.Lock()

    # ── Context-manager acquire with explicit priority ────────────────────
    class _AcquireContextManager:
        """Returned by PrioritySemaphore.acquire() — supports `async with`."""
        def __init__(self, sem: "PrioritySemaphore", priority: int):
            self._sem = sem
            self._priority = priority

        async def __aenter__(self):
            await self._sem._acquire(self._priority)
            return self

        async def __aexit__(self, *_):
            self._sem.release()

    def acquire(self, priority: int = _DEFAULT_PRIORITY) -> "_AcquireContextManager":
        """Return an async context manager for `async with sem.acquire(priority=N):`."""
        return self._AcquireContextManager(self, priority)

    # ── Support legacy `async with sem:` (uses default priority) ─────────
    async def __aenter__(self):
        await self._acquire(_DEFAULT_PRIORITY)
        return self

    async def __aexit__(self, *_):
        self.release()

    # ── Core acquire / release ────────────────────────────────────────────
    async def _acquire(self, priority: int) -> None:
        loop = asyncio.get_running_loop()
        async with self._lock:
            if self._value > 0:
                self._value -= 1
                return
            # No slot available — park the caller in the priority queue
            fut: asyncio.Future = loop.create_future()
            self._seq += 1
            entry = _WaiterEntry(priority, self._seq, fut)
            heapq.heappush(self._waiters, entry)

        # Wait outside the lock so release() can proceed
        try:
            await fut
        except asyncio.CancelledError:
            # Caller was cancelled (ISS-014: gRPC stream cancelled).
            # Remove the waiter from the heap to avoid a leaked Future.
            async with self._lock:
                try:
                    self._waiters.remove(entry)
                    heapq.heapify(self._waiters)
                except ValueError:
                    pass  # Already removed by a concurrent release()
            raise

    def release(self) -> None:
        """Release one slot, waking the highest-priority waiter."""
        # NOTE: release() is called from __aexit__ which may not hold the lock.
        # We use call_soon_threadsafe-compatible logic via asyncio internals.
        loop = asyncio.get_event_loop()
        loop.call_soon(self._release_soon)

    def _release_soon(self) -> None:
        """Scheduled via loop.call_soon() — always runs in the event-loop thread."""
        if self._waiters:
            entry = heapq.heappop(self._waiters)
            if not entry.future.done():
                entry.future.set_result(None)
        else:
            self._value += 1

    @property
    def _value_snapshot(self) -> int:
        """Read-only snapshot of available slots (for diagnostics/tests only)."""
        return self._value


# ─── CONCURRENCY CONFIGURATION ───────────────────────────────────────────────
_CONCURRENCY = {
    "nine_router": {"tier1": 8,  "tier2": 8},
    "vllm":        {"tier1": 24, "tier2": 24},
    "claude":      {"tier1": 4,  "tier2": 2},
}

_cfg = _CONCURRENCY.get(settings.llm_provider, {"tier1": 4, "tier2": 2})

# ISS-013: PrioritySemaphore replaces asyncio.Semaphore
TIER1_SEMAPHORE = PrioritySemaphore(_cfg["tier1"])
TIER2_SEMAPHORE = PrioritySemaphore(_cfg["tier2"])


def get_semaphore(tier: int) -> PrioritySemaphore:
    return TIER2_SEMAPHORE if tier >= 2 else TIER1_SEMAPHORE


def get_node_priority(node_name: str, task_index: int = 0) -> int:
    """
    Returns SRPT priority for a given node.

    task_index (0-based) is used to adjust priority for travel_react_agent:
    tasks later in the sequence (higher index) are closer to completion and
    therefore receive higher priority (lower number).
    """
    base = NODE_PRIORITY.get(node_name, _DEFAULT_PRIORITY)
    if node_name == "travel_react_agent" and task_index > 1:
        # Tasks 2+ are deeper — bump priority one level higher
        return max(0, base - 1)
    return base
