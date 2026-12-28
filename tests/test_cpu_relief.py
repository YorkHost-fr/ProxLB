"""
CPU relief, from the evening of 26/12/2026: pve-16 at 95 % CPU, pve9 at 31 %
but without free RAM, pve5 with free RAM but a busy CPU.
"""

from types import SimpleNamespace
from typing import Any, Iterator, Optional

import pytest

from proxlb.models.balancing import Balancing
from proxlb.models.calculations import Calculations
from proxlb.models.cpu_relief import CpuRelief
from proxlb.models.guests import Guests
from proxlb.models.move_history import MoveHistory
from proxlb.models.nodes import Nodes
from proxlb.utils.config_parser import Config, ConfigParser
from proxlb.utils.control import ControlState
from proxlb.utils.proxlb_data import ProxLbData
from proxlb.utils.rrd import RrdDatasets
from tests.test_calculations_relocate_guests import _make_affinity_group, _make_guest, _make_node

AVX2 = frozenset({"aes", "avx", "avx2"})
E5V2 = frozenset({"aes", "avx"})


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    CpuRelief._reported = set()
    MoveHistory.reset()
    ControlState.consume_run_request()
    yield
    MoveHistory.reset()
    ControlState.consume_run_request()


def _node(name: str, total_gb: float, free_gb: float, cpu: float, cores: int = 32, load: Optional[float] = None,
          flags: frozenset[str] = AVX2, recent: Optional[float] = None) -> ProxLbData.Node:
    node = _make_node(name, total_gb=total_gb, used_gb=total_gb - free_gb)
    node.cpu.total = cores
    node.cpu.used = cores * cpu / 100
    node.cpu.used_percent = cpu
    node.cpu_flags = flags
    node.load_average = load if load is not None else node.cpu.used
    node.cpu_recent_percent = cpu if recent is None else recent
    node.load_recent = node.load_average
    return node


def _guest(guest_id: int, node: str, cores: float, ram: float, cpu_type: str = "x86-64-v3") -> ProxLbData.Guest:
    guest = _make_guest(str(guest_id), node, memory_gb=ram, guest_id=guest_id)
    guest.cpu.total = 8
    guest.cpu.used = cores / 8
    guest.cpu_type = cpu_type
    return guest


def _data(nodes: list[ProxLbData.Node], guests: list[ProxLbData.Guest], **balancing: Any) -> ProxLbData:
    options: dict[str, Any] = {"cpu_relief_source_percent": 85.0, "cpu_target_max_percent": 80.0,
                               "cpu_target_max_load": 2.0, "max_node_inflow": 3}
    options.update(balancing)
    return ProxLbData(
        guests={g.name: g for g in guests}, ha_rules={}, nodes={n.name: n for n in nodes}, pools={},
        groups=ProxLbData.Groups(affinity={
            g.name: _make_affinity_group(g.name, memory_gb=g.memory.used / 1024 ** 3) for g in guests}),
        meta=ProxLbData.Meta(
            proxmox_api=Config.ProxmoxAPI(hosts=[], user=""), cluster_non_pve9=False,
            balancing=ProxLbData.Meta.Balancing(
                method=Config.Balancing.Resource.Memory, mode=Config.Balancing.Mode.Used, balanciness=3,
                enable=True, balance_types=[Config.GuestType.Vm], **options)),
    )


def _evening(pve9_free: float) -> ProxLbData:
    return _data([
        _node("pve-16", 365, 44, 95, load=85),
        _node("pve9", 153, pve9_free, 31, cores=72),
        _node("pve5", 437, 44, 73.5, cores=48),
        _node("pve12", 114, 40, 17, flags=E5V2),
    ], [
        _guest(801532, "pve-16", 1.4, 35), _guest(990157, "pve-16", 1.0, 2.7), _guest(990062, "pve-16", 1.2, 4.6),
        _guest(800904, "pve-16", 2.1, 8.4, "x86-64-v2"), _guest(990123, "pve-16", 0.3, 25),
        _guest(990206, "pve9", 0.6, 13.2), _guest(801042, "pve9", 2.1, 7),
    ])


def test_cpu_heavy_guests_go_to_the_idle_cpu() -> None:
    data = _evening(pve9_free=30)
    planned = CpuRelief.plan(data)
    assert set(planned) == {"800904", "990157", "990062"}
    assert data.guests["800904"].node_target == "pve12"      # no AVX2 needed, coolest CPU
    assert data.guests["990157"].node_target == "pve9"       # x86-64-v3: never pve12
    assert all(data.guests[g].move_reason == "cpu" for g in planned)
    assert data.nodes["pve-16"].cpu.used_percent == pytest.approx(95 - 4.3 / 32 * 100)


def test_room_is_made_first_when_the_idle_cpu_has_no_ram() -> None:
    data = _evening(pve9_free=6)
    data.nodes["pve12"].no_target = True
    assert CpuRelief.plan(data) == ["990206"]
    assert data.guests["990206"].node_target == "pve5"
    assert data.guests["990206"].move_reason == "cpu_room"
    # The RAM made free is not given to another guest in the same run.
    assert data.meta.balancing.reserved_nodes == ["pve9"]
    best = Calculations.get_most_free_node(data, guest_name="990123")
    assert best is None or best.name != "pve9"
    # A new run starts right away, a bounded number of times.
    for _ in range(CpuRelief.MAX_FOLLOW_UPS):
        assert CpuRelief.request_follow_up(data) and ControlState.consume_run_request()
    assert not CpuRelief.request_follow_up(data)


def test_swap_can_be_disabled() -> None:
    data = _evening(pve9_free=6)
    data.nodes["pve12"].no_target = True
    data.meta.balancing.cpu_relief_swap = False
    assert CpuRelief.plan(data) == []


def test_disabled_by_default() -> None:
    data = _evening(pve9_free=30)
    data.meta.balancing.cpu_relief_source_percent = None
    assert CpuRelief.plan(data) == []


def test_a_peak_that_is_over_moves_nothing() -> None:
    data = _evening(pve9_free=30)
    data.nodes["pve-16"].cpu_recent_percent = 58
    data.nodes["pve-16"].load_recent = 24
    assert CpuRelief.plan(data) == []


def test_high_load_triggers_below_the_cpu_threshold() -> None:
    nodes = [_node("pve8", 286, 24, 79, load=50), _node("pve9", 153, 30, 31, cores=72)]
    data = _data(nodes, [_guest(1, "pve8", 2.6, 10)])
    assert CpuRelief.plan(data) == ["1"]
    data = _data([_node("pve8", 286, 24, 60, load=50), nodes[1]], [_guest(1, "pve8", 2.6, 10)])
    assert CpuRelief.plan(data) == []


def test_never_saturates_the_target() -> None:
    data = _data([_node("a", 100, 10, 95), _node("b", 100, 50, 70)], [_guest(1, "a", 2.0, 4)])
    before = len(ControlState.snapshot()["events"])
    assert CpuRelief.plan(data) == []       # b would reach 76 %
    assert CpuRelief.plan(data) == []       # reported once while it lasts
    events = ControlState.snapshot()["events"]
    assert len(events) == before + 1 and events[0]["kind"] == "cpu_relief" and events[0]["node"] == "a"


def test_protected_guests_are_left_alone() -> None:
    data = _evening(pve9_free=30)
    data.guests["800904"].ignore = True
    data.guests["990062"].lock = "backup"
    data.guests["990157"].affinity_groups = ["g"]
    data.groups.affinity["990157"].guests = ["990157", "990123"]
    planned = CpuRelief.plan(data)
    assert not {"800904", "990062", "990157"} & set(planned)


def test_moved_guest_is_not_moved_again() -> None:
    data = _evening(pve9_free=30)
    for guest_id in (800904, 990157, 990062):
        MoveHistory.record_relief(guest_id)
    assert not {"800904", "990157", "990062"} & set(CpuRelief.plan(data))
    # Nor by the RAM balancer.
    ram = _data([_node("a", 100, 1, 40), _node("b", 100, 50, 40)], [_guest(1, "a", 1.0, 4)], balance=True)
    MoveHistory.record_relief(1)
    Calculations.relocate_guests(ram)
    assert ram.guests["1"].node_target == "a"
    MoveHistory.reset()
    ram.meta.balancing.balance = True
    Calculations.relocate_guests(ram)
    assert ram.guests["1"].node_target == "b"


def test_missing_bridge_rules_the_node_out() -> None:
    # VM 39709: vmbr3 only exists on pve-r630-stevan, every migration failed.
    data = _data([_node("stevan", 100, 1, 40), _node("pve7", 100, 50, 40)], [_guest(39709, "stevan", 0.1, 2)])
    data.guests["39709"].bridges = {"vmbr3"}
    assert Calculations.cpu_refusal(data, "39709", "pve7") is None      # bridges not known
    data.nodes["stevan"].bridges = frozenset({"vmbr1", "vmbr3"})
    data.nodes["pve7"].bridges = frozenset({"vmbr1"})
    refusal = Calculations.cpu_refusal(data, "39709", "pve7", ignore_ceiling=True)
    assert refusal is not None and "vmbr3" in refusal
    data.guests["39709"].bridges = {"vmbr1"}
    assert Calculations.cpu_refusal(data, "39709", "pve7") is None


def test_parse_bridges() -> None:
    assert Guests.parse_bridges({
        "net0": "virtio=58:BB:79:2B:32:43,bridge=vmbr3,firewall=1,tag=82", "net1": "name=eth0,bridge=vnet1",
        "nameserver": "1.1.1.1", "scsi0": "x:bridge"}) == {"vmbr3", "vnet1"}


def test_failed_migration_waits_longer_each_time() -> None:
    hour = 3600.0
    MoveHistory.record_failure(1, "a", now=0)
    assert MoveHistory.refusal(1, "a", now=5 * hour)
    assert MoveHistory.refusal(1, "a", now=6 * hour) is None
    MoveHistory.record_failure(1, "a", now=6 * hour)
    assert MoveHistory.refusal(1, "a", now=17 * hour)
    assert MoveHistory.refusal(1, "a", now=18 * hour) is None
    # Proxmox reported an error (fstrim) but the guest did move.
    MoveHistory.record_failure(1, "a", now=20 * hour)
    assert MoveHistory.refusal(1, "b", now=20 * hour) is None
    assert MoveHistory.refusal(1, "a", now=20 * hour) is None


def test_failure_is_recorded_from_the_proxmox_task(monkeypatch: pytest.MonkeyPatch) -> None:
    job = Balancing.RebalancingJob(name="g", id=39709, current_node="stevan", job_id="UPID")
    monkeypatch.setattr(Balancing, "_get_rebalancing_job_status", lambda *_: Balancing.BalancingStatus.FAILED)
    assert Balancing._handle_job_status(SimpleNamespace(), job, [job], 5)  # type: ignore[arg-type]
    data = _data([_node("stevan", 100, 1, 40), _node("pve7", 100, 50, 40)], [_guest(39709, "stevan", 0.1, 2)])
    assert Calculations.cpu_refusal(data, "39709", "pve7") is not None
    # An evacuation is still attempted.
    assert Calculations.cpu_refusal(data, "39709", "pve7", ignore_ceiling=True) is None


def test_recent_average() -> None:
    rrd: Any = RrdDatasets(average=[{"cpu": 0.9}] * 50 + [{"cpu": 0.5}] * 10 + [{}], maximum=[])
    assert Nodes.get_node_average(rrd, "cpu", last=10) == pytest.approx(0.5)
    assert Nodes.get_node_average(rrd, "cpu") == pytest.approx(50 / 60)


def test_enabled_by_the_environment() -> None:
    raw = {"proxmox_api": {"hosts": ["h"], "user": "u", "token_id": "t", "token_secret": "s"}}
    config = Config(**ConfigParser.apply_env_overrides(raw, {"PROXLB_CPU_RELIEF_SOURCE_PERCENT": "85"}))
    assert config.balancing.cpu_relief_source_percent == 85
    assert Guests.needs_rrd(config)
