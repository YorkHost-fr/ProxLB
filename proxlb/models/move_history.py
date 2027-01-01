"""
Memory of the migrations ProxLB ran, kept between two runs (lost on restart).

* A guest whose migration failed is not proposed again before a delay that
  doubles with every failure: the same impossible migration would otherwise be
  retried at every run (YorkHost: VM 39709, 20 failures in three weeks).
* A guest moved to relieve a CPU is left alone for a while: the RAM balancer
  would otherwise move it back at the next run.
* A guest moved away from a saturated disk is held: no automatic move of this
  guest (balancing, CPU or storage relief, decommissioning) for a day. Only the
  evacuation of a node in maintenance still moves it.
"""

__copyright__ = "Copyright (C) 2026 YorkHost"
__license__ = "GPL-3.0"


import time
from typing import Optional

from pydantic import BaseModel


class MoveHistory:

    class Failure(BaseModel):
        node: str
        count: int
        until: float

    FIRST_DELAY: float = 6 * 3600
    MAX_DELAY: float = 7 * 86400

    _failures: dict[int, 'MoveHistory.Failure'] = {}
    _relief_moves: dict[int, float] = {}
    # guest id -> end of its hold (time.time()).
    _holds: dict[int, float] = {}
    # Runs requested in a row to follow up on CPU relief.
    follow_ups: int = 0

    @classmethod
    def reset(cls) -> None:
        cls._failures = {}
        cls._relief_moves = {}
        cls._holds = {}
        cls.follow_ups = 0

    @classmethod
    def record_failure(cls, guest_id: int, node: str, now: Optional[float] = None) -> None:
        """The migration of a guest away from 'node' ended with an error."""
        now = time.time() if now is None else now
        previous = cls._failures.get(guest_id)
        count = previous.count + 1 if previous is not None and previous.node == node else 1
        delay = min(cls.FIRST_DELAY * 2 ** (count - 1), cls.MAX_DELAY)
        cls._failures[guest_id] = cls.Failure(node=node, count=count, until=now + delay)

    @classmethod
    def refusal(cls, guest_id: int, node: str, now: Optional[float] = None) -> Optional[str]:
        """
        Why a guest must not be migrated now, or None. A guest that is no longer
        on the node of the failure did move: Proxmox also reports an error when
        only the final fstrim failed.
        """
        failure = cls._failures.get(guest_id)
        if failure is None:
            return None
        if failure.node != node:
            del cls._failures[guest_id]
            return None
        now = time.time() if now is None else now
        if now >= failure.until:
            return None
        return f"{failure.count} failed migration(s), next attempt in {(failure.until - now) / 3600:.1f} h"

    @classmethod
    def record_relief(cls, guest_id: int, now: Optional[float] = None) -> None:
        cls._relief_moves[guest_id] = time.time() if now is None else now

    @classmethod
    def recently_relieved(cls, guest_id: int, hours: float, now: Optional[float] = None) -> bool:
        moved = cls._relief_moves.get(guest_id)
        if moved is None:
            return False
        now = time.time() if now is None else now
        return now - moved < hours * 3600

    @classmethod
    def hold(cls, guest_id: int, until: float) -> None:
        cls._holds[guest_id] = max(until, cls._holds.get(guest_id, 0.0))

    @classmethod
    def held(cls, guest_id: int, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        return now < cls._holds.get(guest_id, 0.0)
