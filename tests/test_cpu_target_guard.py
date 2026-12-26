"""
CPU guard rails of the target nodes (YorkHost, 25/12/2026: the 'memory' method
sent guests to pve8, 95 % CPU, because it had the most free RAM):
cpu_target_max_percent and cpu_compat_guard.
"""

from types import SimpleNamespace
from typing import Any, Optional

import pytest
from pydantic import ValidationError

from proxlb.models.calculations import Calculations
from proxlb.models.cpu_compat import CpuCompat
from proxlb.models.guests import Guests
from proxlb.models.nodes import Nodes
from proxlb.models.storage_balancing import StorageBalancing
from proxlb.models.storages import Storages
from proxlb.utils.config_parser import Config, ConfigParser
from proxlb.utils.helper import Helper
from proxlb.utils.proxlb_data import ProxLbData
from tests.test_calculations_relocate_guests import _make_affinity_group, _make_guest, _make_node

GIB = 1024 ** 3
AVX2 = frozenset({"aes", "avx", "avx2"})
E5V2 = frozenset({"aes", "avx"})
GOLD = AVX2 | {"avx512f"}


def _node(name: str, ram: float, cpu: float, flags: frozenset[str] = AVX2, cores: int = 32) -> ProxLbData.Node:
    """100 GB node with the RAM and CPU usage given in percent."""
    node = _make_node(name, total_gb=100.0, used_gb=ram)
    node.cpu.total = cores
    node.cpu.used = cores * cpu / 100
    node.cpu.used_percent = cpu
    node.cpu_flags = flags
    return node


def _guest(name: str, node: str, cpu_type: str = "x86-64-v3", vcpus: int = 4, cpu: float = 0.1) -> ProxLbData.Guest:
    guest = _make_guest(name, node, memory_gb=2.0, guest_id=100)
    guest.cpu.total = vcpus
    guest.cpu.used = cpu
    guest.cpu_type = cpu_type
    return guest


def _data(nodes: list[ProxLbData.Node], guest: ProxLbData.Guest, ceiling: Optional[float] = 80.0, **balancing: Any) -> ProxLbData:
    return ProxLbData(
        guests={guest.name: guest}, ha_rules={}, nodes={n.name: n for n in nodes}, pools={},
        groups=ProxLbData.Groups(affinity={guest.name: _make_affinity_group(guest.name, memory_gb=2.0)}),
        meta=ProxLbData.Meta(
            proxmox_api=Config.ProxmoxAPI(hosts=[], user=""),
            cluster_non_pve9=False,
            balancing=ProxLbData.Meta.Balancing(
                method=Config.Balancing.Resource.Memory, mode=Config.Balancing.Mode.Used,
                balanciness=3, enable=True, balance=True, balance_types=[Config.GuestType.Vm],
                max_node_inflow=3, cpu_target_max_percent=ceiling, **balancing,
            ),
        ),
    )


def _pve7_case(ceiling: Optional[float]) -> ProxLbData:
    """pve8 has the most free RAM but a saturated CPU, pve12 has no AVX2."""
    return _data([
        _node("pve7", ram=99, cpu=65, flags=GOLD),
        _node("pve8", ram=84, cpu=94, flags=GOLD),
        _node("pve12", ram=60, cpu=30, flags=E5V2),
        _node("pve9", ram=90, cpu=35),
    ], _guest("39836", "pve7", cpu_type="Haswell-noTSX-IBRS"), ceiling)


def test_saturated_cpu_is_never_a_target() -> None:
    data = _pve7_case(80.0)
    Calculations.relocate_guests(data)
    assert data.guests["39836"].node_target == "pve9"
    assert data.guests["39836"].move_reason == "balancing"


def test_without_ceiling_only_the_ram_counts() -> None:
    data = _pve7_case(None)
    Calculations.relocate_guests(data)
    assert data.guests["39836"].node_target == "pve8"


def test_guest_stays_when_every_cpu_is_saturated() -> None:
    data = _data([_node("a", 99, 50), _node("b", 60, 90), _node("c", 60, 95)], _guest("g", "a"))
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "a"


def test_ceiling_counts_the_guest_in_cores() -> None:
    # 8 vCPUs at 50 % = 4 cores = 12.5 % of 32 cores: 70 % -> 82.5 %.
    data = _data([_node("a", 99, 50), _node("b", 60, 70)], _guest("g", "a", vcpus=8, cpu=0.5))
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "a"
    data.meta.balancing.cpu_target_max_percent = 83.0
    data.meta.balancing.balance = True
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "b"
    assert data.nodes["b"].cpu.used_percent == pytest.approx(82.5)
    assert data.nodes["a"].cpu.used_percent == pytest.approx(37.5)


def test_maintenance_ignores_the_ceiling_but_not_the_cpu_type() -> None:
    data = _data([_node("a", 50, 50), _node("b", 60, 95), _node("old", 10, 5, flags=E5V2)], _guest("g", "a"))
    data.nodes["a"].maintenance = True
    data.groups.maintenance = ["g"]
    Calculations.relocate_guests_on_maintenance_nodes(data)
    assert data.guests["g"].node_target == "b"


def test_decommissioned_node_respects_the_ceiling() -> None:
    data = _data([_node("a", 50, 50), _node("b", 60, 95), _node("c", 80, 40)], _guest("g", "a"))
    data.nodes["a"].drain = True
    assert Calculations.relocate_guests_on_drain_nodes(data) == ["g"]
    assert data.guests["g"].node_target == "c"


def test_pinned_guest_respects_the_ceiling() -> None:
    data = _data([_node("a", 99, 50), _node("b", 60, 95)], _guest("g", "a"))
    data.guests["g"].node_relationships = ["b"]
    data.guests["g"].node_relationships_strict = True
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "a"


@pytest.mark.parametrize("cpu_type, source, target, missing", [
    ("x86-64-v3", GOLD, E5V2, {"avx2"}),
    ("Haswell-noTSX-IBRS", GOLD, E5V2, {"avx2"}),
    ("x86-64-v2-AES", GOLD, E5V2, set()),
    ("x86-64-v4", GOLD, AVX2, {"avx512f"}),
    ("", GOLD, E5V2, set()),
    ("host", GOLD, AVX2, {"avx512f"}),
    ("host", AVX2, GOLD, set()),
    ("x86-64-v3", GOLD, frozenset(), set()),   # flags not known: not blocked
])
def test_cpu_compat(cpu_type: str, source: frozenset[str], target: frozenset[str], missing: set[str]) -> None:
    guest = _guest("g", "a", cpu_type=cpu_type)
    assert CpuCompat.missing_flags(guest, _node("a", 1, 1, source), _node("b", 1, 1, target)) == missing


def test_parse_cpu_type() -> None:
    assert CpuCompat.parse_type({"cpu": "host,flags=+aes;+pdpe1gb"}) == "host"
    assert CpuCompat.parse_type({"cpu": "cputype=x86-64-v3"}) == "x86-64-v3"
    assert CpuCompat.parse_type({"cpu": "flags=+aes"}) == ""
    assert CpuCompat.parse_type({}) == ""


def _storage_case(used_percent: float, cool_cpu: float) -> tuple[ProxLbData, ProxLbData.Storage]:
    data = _data([_node("full", 50, 50), _node("hot", 40, 95), _node("cool", 80, cool_cpu)], _guest("g", "full"))
    cfg = Config.StorageBalancing(enable=True, forecast=False)
    data.meta.storage_balancing = cfg
    data.guests["g"].volumes = [
        ProxLbData.Guest.Volume(key="scsi0", storage="local", volid="local:vm-100-disk-0", size=50 * GIB)]
    for node, used in (("full", used_percent * 10), ("hot", 100.0), ("cool", 400.0)):
        storage = ProxLbData.Storage(
            key=f"{node}::local", name="local", node=node, nodes=[node], type="dir", content=["images"],
            total=1000 * GIB, used=int(used * GIB), avail=int((1000 - used) * GIB))
        Storages.classify(storage, cfg)
        data.storages[storage.key] = storage
    return data, data.storages["full::local"]


def test_storage_migration_prefers_a_node_under_the_ceiling() -> None:
    data, source = _storage_case(95, cool_cpu=40)
    action = StorageBalancing._try_migrate(data, data.guests["g"], source)
    assert action is not None and action.target_node == "cool"


def test_storage_migration_to_a_saturated_cpu_only_when_full() -> None:
    data, source = _storage_case(95, cool_cpu=90)
    assert source.status == "critical"
    action = StorageBalancing._try_migrate(data, data.guests["g"], source)
    assert action is not None and action.target_node == "hot"
    data, source = _storage_case(85, cool_cpu=90)
    assert source.status == "warning"
    assert StorageBalancing._try_migrate(data, data.guests["g"], source) is None


def test_node_cpu_hourly_average() -> None:
    rrd: Any = SimpleNamespace(average=[{"cpu": 0.9}, {"cpu": 0.7}, {"cpu": None}, {}], maximum=[])
    assert Nodes.get_node_average(rrd, "cpu") == pytest.approx(0.8)
    assert Nodes.get_node_average(rrd, "loadavg") is None
    rrd.average = [{"loadavg": "60.5"}, {"loadavg": 61.5}]
    assert Nodes.get_node_average(rrd, "loadavg") == pytest.approx(61.0)
    assert Nodes.get_node_average(rrd, "cpu") is None


def test_env_ceiling_is_a_default() -> None:
    env = {"PROXLB_CPU_TARGET_MAX_PERCENT": "80"}
    base = {"proxmox_api": {"hosts": ["h"], "user": "u"}}
    assert Config(**ConfigParser.apply_env_overrides(dict(base), env)).balancing.cpu_target_max_percent == 80.0
    own = {**base, "balancing": {"cpu_target_max_percent": 70}}
    assert Config(**ConfigParser.apply_env_overrides(own, env)).balancing.cpu_target_max_percent == 70.0
    with pytest.raises(ValidationError):
        Config(**ConfigParser.apply_env_overrides(dict(base), {"PROXLB_CPU_TARGET_MAX_PERCENT": "abc"}))


def test_json_output_stays_serialisable(capsys: pytest.CaptureFixture[str]) -> None:
    Helper.print_json(_pve7_case(80.0), True)
    assert "pve12" in capsys.readouterr().out


def _loaded(source_ram: float = 99, target_cpu: float = 83, load: Optional[float] = 50.0, cpu: float = 0.02,
            relaxed: Optional[float] = 85.0, **balancing: Any) -> ProxLbData:
    """Every node is over 80 % CPU: 'b' (32 threads) still has RAM."""
    data = _data([_node("a", source_ram, 85), _node("b", 80, target_cpu)], _guest("g", "a", cpu=cpu),
                 cpu_target_relaxed_percent=relaxed, cpu_target_max_load=2.0, **balancing)
    data.nodes["b"].load_average = load
    return data


@pytest.mark.parametrize("case, moved", [
    ({}, True),                         # RAM full, light guest, load 1.6 per thread
    ({"relaxed": None}, False),         # rule disabled
    ({"source_ram": 90}, False),        # the RAM of the source is not full
    ({"target_cpu": 86}, False),        # over the relaxed ceiling
    ({"load": 64.0}, False),            # load at twice the threads
    ({"load": None}, False),            # load not known
    ({"cpu": 0.5}, False),              # 2 cores: not a light guest
    ({"cpu_relaxed_guest_min_memory_gib": 4.0}, False),   # frees too little RAM
])
def test_relaxed_ceiling_on_a_loaded_cluster(case: dict[str, Any], moved: bool) -> None:
    data = _loaded(**case)
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == ("b" if moved else "a")


def test_node_under_the_ceiling_stays_the_first_choice() -> None:
    data = _loaded()
    data.nodes["c"] = _node("c", 90, 40)
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "c"


def test_busier_node_when_the_first_choice_has_no_ram_left() -> None:
    data = _loaded()
    data.nodes["c"] = _node("c", 98, 40)   # would end up as full as the source
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "b"


def test_load_limit_applies_under_the_ceiling() -> None:
    # pve5 on 26/12/2026: 79 % CPU but a load of twice its threads.
    data = _loaded(target_cpu=60, load=64.0)
    Calculations.relocate_guests(data)
    assert data.guests["g"].node_target == "a"


def test_relaxed_rule_needs_the_hourly_cpu_of_the_guests() -> None:
    base = {"proxmox_api": {"hosts": ["h"], "user": "u"}}
    assert Guests.needs_rrd(Config(**ConfigParser.apply_env_overrides(dict(base), {}))) is False
    config = Config(**ConfigParser.apply_env_overrides(
        dict(base), {"PROXLB_CPU_TARGET_RELAXED_PERCENT": "85", "PROXLB_CPU_TARGET_MAX_LOAD": "2"}))
    assert Guests.needs_rrd(config) is True
    assert config.balancing.cpu_target_max_load == 2.0
