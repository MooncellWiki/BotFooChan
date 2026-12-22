"""Worker 并发槽位池（借鉴 Super-110：普通槽 + 1 个专供人工推进/重试的保留槽）。"""

import asyncio
from dataclasses import dataclass, field
import heapq

_PRIORITY_RANK = {"urgent": 0, "normal": 1, "low": 2}


@dataclass(order=True)
class _Waiter:
    priority: int
    human_boost: int
    seq: int
    future: asyncio.Future[bool] = field(compare=False)
    from_person: bool = field(compare=False)


class WorkerPool:
    """按容量与保留槽管理 Worker 并发。

    - 普通新单最多占用 ``max_workers`` 个槽；
    - 额外保留 1 个槽专供 ``from_person=True``（人工推进/重试/纠偏），新单永远抢不走。
    """

    def __init__(self, max_workers: int = 3) -> None:
        self._max_workers = max(1, max_workers)
        self._normal_in_use = 0
        self._reserved_in_use = False
        self._seq = 0
        self._waiters: list[_Waiter] = []

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def set_max_workers(self, value: int) -> None:
        self._max_workers = max(1, value)
        self._drain()

    @property
    def active_count(self) -> int:
        return self._normal_in_use + (1 if self._reserved_in_use else 0)

    @property
    def queued_count(self) -> int:
        return sum(1 for w in self._waiters if not w.future.done())

    def try_acquire(self, *, from_person: bool = False) -> tuple[bool, bool]:
        """立即尝试占槽，返回 ``(acquired, used_reserved_slot)``。"""
        if self._normal_in_use < self._max_workers:
            self._normal_in_use += 1
            return True, False
        if from_person and not self._reserved_in_use:
            self._reserved_in_use = True
            return True, True
        return False, False

    async def acquire(
        self, *, priority: str = "normal", from_person: bool = False
    ) -> bool:
        """等待并获取槽位，返回是否使用了保留槽。"""
        ok, reserved = self.try_acquire(from_person=from_person)
        if ok:
            return reserved

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._seq += 1
        heapq.heappush(
            self._waiters,
            _Waiter(
                priority=_PRIORITY_RANK.get(priority, 1),
                human_boost=0 if from_person else 1,
                seq=self._seq,
                future=fut,
                from_person=from_person,
            ),
        )
        try:
            return await fut
        except BaseException:
            # 若 _drain() 在取消前已把槽位分配给 fut，则立刻归还避免槽位永久泄漏
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                self.release(used_reserved=fut.result())
            else:
                fut.cancel()
            raise

    def release(self, *, used_reserved: bool) -> None:
        if used_reserved:
            self._reserved_in_use = False
        else:
            self._normal_in_use = max(0, self._normal_in_use - 1)
        self._drain()

    def _drain(self) -> None:
        pending: list[_Waiter] = []
        while self._waiters:
            waiter = heapq.heappop(self._waiters)
            if waiter.future.done():
                continue
            ok, reserved = self.try_acquire(from_person=waiter.from_person)
            if ok:
                waiter.future.set_result(reserved)
            else:
                pending.append(waiter)
        for waiter in pending:
            heapq.heappush(self._waiters, waiter)
