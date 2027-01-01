"""
CPU relief: empty a node whose CPU is saturated, whatever its RAM.

The 'memory' method only looks at the RAM: it no longer fills a node with a
saturated CPU (cpu_target_max_percent) but never empties it either. This step
runs before it and:

1. finds the nodes whose CPU stayed saturated for an hour and still is (a peak
   that is over is not worth a migration);
2. moves guests using much CPU and little RAM to the nodes with CPU to spare;
3. when such a node has no RAM left, first moves guests using much RAM and
   little CPU from it to a node with free RAM. The node is then kept free and
   the next run, requested right away, moves the CPU heavy guest there.
"""

__copyright__ = "Copyright (C) 2026 YorkHost"
__license__ = "GPL-3.0"


from typing import Optional

from proxlb.models.calculations import Calculations
from proxlb.models.move_history import MoveHistory
from proxlb.utils.control import ControlState
from proxlb.utils.logger import SystemdLogger
from proxlb.utils.proxlb_data import ProxLbData

logger = SystemdLogger()

GIB = 1024 ** 3
REASON_CPU = "cpu"
REASON_ROOM = "cpu_room"


class CpuRelief:

    # Below this margin under the trigger, a node counts as relieved.
    HYSTERESIS = 5.0
    # Guests moved away from a target to make room for one CPU heavy guest.
    MAX_ROOM_MOVES = 2
    # Runs requested in a row to finish a relief.
    MAX_FOLLOW_UPS = 3
    # Saturated nodes already reported as impossible to relieve.
    _reported: set[str] = set()

    @staticmethod
    def _saturated(proxlb_data: ProxLbData, cpu_percent: float, load_per_thread: Optional[float],
                   margin: float = 0.0) -> bool:
        """CPU over the trigger, or a high load on an already busy CPU."""
        balancing = proxlb_data.meta.balancing
        trigger = balancing.cpu_relief_source_percent
        if trigger is None:
            return False
        if cpu_percent >= trigger - margin:
            return True
        return (
            balancing.cpu_relief_source_load is not None
            and load_per_thread is not None
            and cpu_percent >= balancing.cpu_relief_target_percent
            and load_per_thread >= balancing.cpu_relief_source_load
        )

    @staticmethod
    def hot_nodes(proxlb_data: ProxLbData) -> list[ProxLbData.Node]:
        """Nodes saturated over the last hour and over the last minutes, worst first."""
        hot = []
        for node in proxlb_data.nodes.values():
            if node.maintenance or not node.cpu.total:
                continue
            load = None if node.load_average is None else node.load_average / node.cpu.total
            if not CpuRelief._saturated(proxlb_data, node.cpu.used_percent, load):
                continue
            if node.cpu_recent_percent is not None:
                recent = None if node.load_recent is None else node.load_recent / node.cpu.total
                if not CpuRelief._saturated(proxlb_data, node.cpu_recent_percent, recent):
                    logger.info(f"CPU relief: {node.name} was saturated, {node.cpu_recent_percent:.0f}% now: left alone.")
                    continue
            hot.append(node)
        return sorted(hot, key=lambda n: (n.cpu.used_percent, n.load_average or 0.0), reverse=True)

    @staticmethod
    def _movable(proxlb_data: ProxLbData, guest: ProxLbData.Guest) -> bool:
        balancing = proxlb_data.meta.balancing
        return (
            not guest.ignore
            and not guest.lock
            and guest.type in balancing.balance_types
            and guest.node_target == guest.node_current
            and not MoveHistory.recently_relieved(guest.id, balancing.cpu_relief_cooldown_hours)
            and not MoveHistory.held(guest.id)
            # Members of an affinity group only move together.
            and not any(guest.name in group.guests and len(group.guests) > 1
                        for group in proxlb_data.groups.affinity.values())
        )

    @staticmethod
    def _memory_room(proxlb_data: ProxLbData, node: ProxLbData.Node) -> float:
        """RAM a node may still receive, in bytes (negative: over the ceiling)."""
        balancing = proxlb_data.meta.balancing
        ceiling = min(balancing.cpu_relief_target_memory_percent, balancing.memory_target_max_percent or 100.0)
        return min(node.memory.total * ceiling / 100 - node.memory.used, node.memory.free)

    @staticmethod
    def _allowed(proxlb_data: ProxLbData, guest: ProxLbData.Guest, node: ProxLbData.Node) -> bool:
        """Every rule about the target, except its RAM."""
        balancing = proxlb_data.meta.balancing
        if node.name == guest.node_current or not node.accepts_guests() or node.name in balancing.reserved_nodes:
            return False
        if balancing.max_node_inflow and balancing.node_inflow.get(node.name, 0) >= balancing.max_node_inflow:
            return False
        if guest.node_relationships and node.name not in guest.node_relationships:
            return False
        if node.name in Calculations.get_anti_affinity_blocked_nodes(proxlb_data, guest.name):
            return False
        if Calculations.cpu_refusal(proxlb_data, guest.name, node.name) is not None:
            return False
        if not node.cpu.total:
            return False
        used = node.cpu.used
        if node.cpu_recent_percent is not None:
            used = max(used, node.cpu_recent_percent * node.cpu.total / 100)
        return (used + guest.cpu_cores_used) / node.cpu.total * 100 <= balancing.cpu_relief_target_percent

    @staticmethod
    def _move(proxlb_data: ProxLbData, guest: ProxLbData.Guest, node: ProxLbData.Node, reason: str) -> bool:
        """Plan the migration (False: its local disks do not fit on the node)."""
        source = guest.node_current
        balancing = proxlb_data.meta.balancing
        balancing.balance_next_guest = guest.name
        balancing.balance_next_node = node.name
        planned = Calculations.update_node_resources(proxlb_data)
        balancing.balance_next_node = None
        if not planned:
            return False
        for moved, sign in ((proxlb_data.nodes[source], -1), (node, 1)):
            if moved.load_average is not None:
                moved.load_average = max(0.0, moved.load_average + sign * guest.cpu_cores_used)
        guest.processed = True
        guest.move_reason = reason
        logger.info(f"CPU relief: {guest.name} planned from {source} to {node.name} "
                    f"({guest.cpu_cores_used:.1f} cores, {guest.memory.used / GIB:.1f} GiB, {reason}).")
        return True

    @staticmethod
    def _cost(guest: ProxLbData.Guest) -> float:
        """What a migration costs: RAM on the target and data to copy."""
        return 1.0 + guest.memory.used / GIB / 4 + guest.disk.total / GIB / 100

    @staticmethod
    def _make_room(proxlb_data: ProxLbData, guest: ProxLbData.Guest, target: ProxLbData.Node, limit: int) -> bool:
        """
        Free enough RAM on 'target' for 'guest' by moving guests using much RAM
        and little CPU to other nodes. Nothing is moved when that cannot be enough.
        """
        missing = guest.memory.used - CpuRelief._memory_room(proxlb_data, target)
        candidates = sorted(
            (g for g in proxlb_data.guests.values()
             if g.node_current == target.name and CpuRelief._movable(proxlb_data, g)
             and g.memory.used >= GIB and g.cpu_cores_used < guest.cpu_cores_used),
            key=lambda g: g.memory.used / (0.5 + g.cpu_cores_used), reverse=True)
        chosen: list[tuple[ProxLbData.Guest, ProxLbData.Node]] = []
        taken: dict[str, float] = {}
        cores: dict[str, float] = {}
        freed = lost = 0.0
        for candidate in candidates:
            if freed >= missing or len(chosen) >= min(limit, CpuRelief.MAX_ROOM_MOVES):
                break
            # The exchange must be worth it: less CPU leaves than arrives.
            if lost + candidate.cpu_cores_used >= guest.cpu_cores_used:
                continue
            hosts = sorted(
                (n for n in proxlb_data.nodes.values()
                 if n.name != guest.node_current and CpuRelief._allowed(proxlb_data, candidate, n)
                 and candidate.memory.used + taken.get(n.name, 0.0) <= CpuRelief._memory_room(proxlb_data, n)
                 and (n.cpu.used + cores.get(n.name, 0.0) + candidate.cpu_cores_used) / n.cpu.total * 100
                 <= proxlb_data.meta.balancing.cpu_relief_target_percent),
                key=lambda n: CpuRelief._memory_room(proxlb_data, n) - taken.get(n.name, 0.0), reverse=True)
            if not hosts:
                continue
            host = hosts[0]
            chosen.append((candidate, host))
            taken[host.name] = taken.get(host.name, 0.0) + candidate.memory.used
            cores[host.name] = cores.get(host.name, 0.0) + candidate.cpu_cores_used
            freed += candidate.memory.used
            lost += candidate.cpu_cores_used
        if freed < missing or not chosen:
            return False
        done = [CpuRelief._move(proxlb_data, g, host, REASON_ROOM) for g, host in chosen]
        if not any(done):
            return False
        # Keep the RAM for the CPU heavy guest: nothing else goes there in this run.
        proxlb_data.meta.balancing.reserved_nodes.append(target.name)
        logger.info(f"CPU relief: making room on {target.name} for {guest.name} "
                    f"({guest.cpu_cores_used:.1f} cores on {guest.node_current}).")
        return True

    @staticmethod
    def plan(proxlb_data: ProxLbData) -> list[str]:
        """
        Plan the relief of the saturated nodes.

        Returns:
            list[str]: The guests planned for a migration.
        """
        balancing = proxlb_data.meta.balancing
        if balancing.cpu_relief_source_percent is None:
            return []
        limit = balancing.cpu_relief_max_migrations
        planned: list[str] = []
        hot = CpuRelief.hot_nodes(proxlb_data)
        CpuRelief._reported &= {n.name for n in hot}

        for source in hot:
            if len(planned) >= limit:
                break
            logger.info(f"CPU relief: {source.name} is saturated ({source.cpu.used_percent:.0f}% CPU, "
                        f"load {source.load_average or 0:.0f} for {source.cpu.total} threads).")
            guests = sorted(
                (g for g in proxlb_data.guests.values()
                 if g.node_current == source.name and CpuRelief._movable(proxlb_data, g)
                 and g.cpu_cores_used >= balancing.cpu_relief_guest_min_cores),
                key=lambda g: g.cpu_cores_used / CpuRelief._cost(g), reverse=True)
            room_wanted: list[tuple[ProxLbData.Guest, ProxLbData.Node]] = []
            before = len(planned)

            for guest in guests:
                if len(planned) >= limit:
                    break
                load = None if source.load_average is None else source.load_average / source.cpu.total
                if not CpuRelief._saturated(proxlb_data, source.cpu.used_percent, load, CpuRelief.HYSTERESIS):
                    break
                targets = sorted((n for n in proxlb_data.nodes.values() if CpuRelief._allowed(proxlb_data, guest, n)),
                                 key=lambda n: n.cpu.used_percent)
                for target in targets:
                    after = (target.cpu.used + guest.cpu_cores_used) / target.cpu.total
                    if after > (source.cpu.used - guest.cpu_cores_used) / source.cpu.total:
                        continue
                    if guest.memory.used > CpuRelief._memory_room(proxlb_data, target):
                        room_wanted.append((guest, target))
                        continue
                    if CpuRelief._move(proxlb_data, guest, target, REASON_CPU):
                        planned.append(guest.name)
                        break

            if len(planned) == before and balancing.cpu_relief_swap:
                for guest, target in room_wanted:
                    if len(planned) >= limit:
                        break
                    if CpuRelief._make_room(proxlb_data, guest, target, limit - len(planned)):
                        planned += [g.name for g in proxlb_data.guests.values()
                                    if g.move_reason == REASON_ROOM and g.name not in planned]
                        break
            if len(planned) == before:
                message = f"{source.name} is saturated ({source.cpu.used_percent:.0f}% CPU) and no other node can relieve it."
                logger.warning(f"CPU relief: {message}")
                if source.name not in CpuRelief._reported:
                    CpuRelief._reported.add(source.name)
                    ControlState.event("cpu_relief", message, status="blocked", node=source.name)
            else:
                CpuRelief._reported.discard(source.name)

        return planned

    @staticmethod
    def request_follow_up(proxlb_data: ProxLbData) -> bool:
        """
        Room was made on a node: ask for a run now, to use it before the RAM
        balancer or a new VM does. Bounded, in case the plan never completes.
        """
        made_room = any(
            g.move_reason == REASON_ROOM and g.node_target != g.node_current
            and MoveHistory.refusal(g.id, g.node_current) is None
            for g in proxlb_data.guests.values())
        if not made_room or MoveHistory.follow_ups >= CpuRelief.MAX_FOLLOW_UPS:
            MoveHistory.follow_ups = 0
            return False
        MoveHistory.follow_ups += 1
        ControlState.request_run()
        return True
