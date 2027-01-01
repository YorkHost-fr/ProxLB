"""
Unit tests for the relief of the disks saturated in activity: detection, search
of the guest causing it, guards, choice of the destination and execution.
"""

__license__ = "GPL-3.0"

from collections.abc import Iterator
from typing import Any, Callable, Optional
from unittest.mock import MagicMock

import pytest
import requests

from proxlb.models.balancing import Balancing
from proxlb.models.calculations import Calculations
from proxlb.models.cpu_relief import CpuRelief
from proxlb.models.move_history import MoveHistory
from proxlb.models.storage_activity import Layout, StorageActivity
from proxlb.models.storage_balancing import StorageBalancing
from proxlb.utils.config_parser import Config, ConfigParser
from proxlb.utils.control import ControlState
from proxlb.utils.helper import Helper
from proxlb.utils.proxlb_data import ProxLbData
from proxlb.utils.zabbix import DiskItem, Zabbix, ZabbixError
from tests.test_storage_balancing import GIB, _data, _storage, _vm

MIB = 1024 ** 2
START = 1_800_000_000.0
NODE = "pve1"
REAL_COLLECT = StorageActivity._collect


class Clock:
    def __init__(self) -> None:
        self.now = START

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


class FakeZabbix:
    """Utilisation of the disks: constant, or a function of the time."""
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.disks_percent: dict[tuple[str, str], Any] = {}
        self.fail = False
        self.hole: Optional[tuple[float, float]] = None

    def value(self, key: tuple[str, str], at: float) -> float:
        percent: Any = self.disks_percent[key]
        return float(percent if isinstance(percent, (int, float)) else percent(at))

    def hosts(self, nodes: list[str]) -> dict[str, str]:
        return {n: n for n in nodes}

    def disks(self, hosts: dict[str, str]) -> dict[tuple[str, str], DiskItem]:
        if self.fail:
            raise ZabbixError("down")
        return {k: DiskItem("/".join(k), self.value(k, self.clock.now), self.clock.now)
                for k in self.disks_percent if k[0] in hosts}

    def history(self, item_ids: list[str], since: float) -> dict[str, list[tuple[float, float]]]:
        result = {}
        for item_id in item_ids:
            node, device = item_id.split("/")
            times = [t for t in range(int(since) // 60 * 60, int(self.clock.now) + 1, 60) if t >= since]
            result[item_id] = [(float(t), self.value((node, device), t)) for t in times
                               if not (self.hole and self.hole[0] <= t <= self.hole[1])]
        return result


class Cluster:
    """Fake Proxmox API, addressed by path."""
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.rates: dict[int, dict[str, float]] = {}       # guest -> drive -> bytes/s
        self.configs: dict[int, dict[str, Any]] = {}
        self.nodes_of: dict[int, str] = {}
        self.containers: set[int] = set()
        self.tasks: list[dict[str, Any]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.failing: set[str] = set()
        self.move_result = "OK"
        self.storages: list[dict[str, Any]] = [
            {"storage": "NVME01", "type": "lvmthin", "vgname": "vg1", "thinpool": "data", "content": "images,rootdir"},
            {"storage": "NVME02", "type": "lvmthin", "vgname": "vg2", "thinpool": "data", "content": "images,rootdir"},
            {"storage": "ssd-nfs", "type": "nfs", "shared": 1, "content": "images"},
        ]

    def guest(self, guest_id: int, mib_per_second: float, storage: str = "NVME01", **config: Any) -> None:
        self.nodes_of[guest_id] = NODE
        self.rates[guest_id] = {"scsi0": mib_per_second * MIB}
        self.configs[guest_id] = {"scsi0": f"{storage}:vm-{guest_id}-disk-0,size=50G", **config}

    def task(self, kind: str, guest: Any, start: float, end: Optional[float], node: str = NODE, status: str = "OK") -> None:
        self.tasks.append({"type": kind, "id": str(guest), "node": node, "starttime": start,
                           **({"endtime": end, "status": status} if end else {})})

    def request(self, method: str, path: str, params: dict[str, Any]) -> Any:
        for part in self.failing:
            if part in path:
                raise RuntimeError(f"{path} failed")
        parts = path.split("/")
        if method == "post":
            self.posts.append((path, params))
            return "UPID:move"
        if path == "nodes":
            return [{"node": n, "status": "online"} for n in ("pve1", "pve2")]
        if path == "storage":
            return self.storages
        node, rest = parts[1], parts[2:]
        if rest == ["tasks"]:
            return [t for t in self.tasks if t["node"] == node and (
                "endtime" not in t if params["source"] == "active" else t["starttime"] >= params["since"])]
        if rest[0] == "tasks":
            return {"status": "stopped", "exitstatus": self.move_result} if rest[-1] == "status" else []
        if rest == ["disks", "list"]:
            return [{"devpath": f"/dev/nvme{i}n1", "type": "nvme", "serial": f"S4EVNX0{i}"} for i in range(2)]
        if rest == ["disks", "lvm"]:
            return {"children": [
                {"name": f"vg{i + 1}", "children": [{"name": f"/dev/nvme{i}n1p3", "leaf": 1}]} for i in range(2)]}
        if len(rest) == 1:
            kind = [g for g in self.nodes_of if (g in self.containers) == (rest[0] == "lxc")]
            return [{"vmid": g, "status": "running"} for g in kind if self.nodes_of[g] == node]
        guest_id = int(rest[1])
        if rest[2] == "config":
            return self.configs[guest_id]
        elapsed = self.clock.now - START + 1000
        if guest_id in self.containers:
            return {"diskread": self.rates[guest_id][""] * elapsed, "diskwrite": 0}
        return {"blockstat": {
            d: {"rd_bytes": r * elapsed, "wr_bytes": 0, "rd_operations": r * elapsed / 4096, "wr_operations": 0}
            for d, r in self.rates[guest_id].items()}}

    def api(self) -> Any:
        return Resource(self, "")


class Resource:
    def __init__(self, cluster: Cluster, path: str) -> None:
        self._cluster = cluster
        self._path = path

    def __getattr__(self, name: str) -> Any:
        if name in ("get", "post"):
            return lambda **params: self._cluster.request(name, self._path, params)
        return Resource(self._cluster, f"{self._path}/{name}".strip("/"))

    def __call__(self, name: Any) -> 'Resource':
        return Resource(self._cluster, f"{self._path}/{name}")


class Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = Clock()
        self.cluster = Cluster(self.clock)
        self.zabbix = FakeZabbix(self.clock)
        self.zabbix.disks_percent = {
            (n, d): 10.0 for n in ("pve1", "pve2") for d in ("nvme0n1", "nvme1n1")}
        self.zabbix.disks_percent[(NODE, "nvme0n1")] = 100.0
        self.config = Config(
            proxmox_api=Config.ProxmoxAPI(hosts=[], user=""),
            storage_balancing=Config.StorageBalancing(enable=True, activity=True),
            balancing=Config.Balancing(balance_types=[Config.GuestType.Vm]))
        self.storages: Callable[[], list[ProxLbData.Storage]] = lambda: [
            _storage("pve1::NVME01", 1000, 300), _storage("pve1::NVME02", 1000, 300),
            _storage("shared::ssd-nfs", 9000, 10, shared=True, type_="nfs")]
        self.edit: Callable[[ProxLbData], None] = lambda data: None
        for guest_id, rate in ((101, 300), (102, 20), (103, 10)):
            self.cluster.guest(guest_id, rate)
        for module in ("storage_activity", "storage_balancing", "move_history"):
            monkeypatch.setattr(f"proxlb.models.{module}.time", self.clock)
        monkeypatch.setattr(Zabbix, "from_env", staticmethod(lambda: self.zabbix))

        def collect(api: Any, config: Config) -> ProxLbData:
            return self.collect()
        monkeypatch.setattr(StorageActivity, "_collect", staticmethod(collect))
        ControlState._events.clear()

    def collect(self) -> ProxLbData:
        guests = []
        for guest_id, config in self.cluster.configs.items():
            volumes = [(k, str(v).split(":")[0], 50.0) for k, v in config.items() if k.startswith("scsi")]
            guests.append(_vm(f"vm{guest_id}", self.cluster.nodes_of[guest_id], volumes, vmid=guest_id))
        data = _data(self.storages(), guests, activity=True,
                     exclude_storages=self.config.storage_balancing.exclude_storages)
        self.edit(data)
        return data

    def run(self, minutes: int, dry_run: bool = False) -> None:
        for _ in range(minutes):
            StorageActivity.run(self.cluster.api(), self.config, dry_run=dry_run)
            self.clock.now += 60

    def events(self, status: str) -> list[dict[str, Any]]:
        return [e for e in ControlState._events if e["kind"] == "storage_activity" and e["status"] == status]

    def blocked(self) -> list[str]:
        return [e["reason"] for e in self.events("blocked")]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    StorageActivity.reset()
    MoveHistory.reset()
    yield Env(monkeypatch)
    StorageActivity.reset()
    MoveHistory.reset()


# ---------------------------------------------------------------------- #
# Nominal case                                                            #
# ---------------------------------------------------------------------- #
def test_moves_the_busiest_guest_to_the_quiet_local_storage(env: Env) -> None:
    env.run(10)
    assert env.cluster.posts == [("nodes/pve1/qemu/101/move_disk",
                                  {"disk": "scsi0", "storage": "NVME02", "delete": 1})]
    assert len(env.events("started")) == len(env.events("done")) == 1
    done = env.events("done")[0]
    assert (done["vmid"], done["source"], done["target"], done["share"]) == (101, "pve1::NVME01", "pve1::NVME02", 91)
    active = env.events("active")[0]
    assert active["watched"] == ["pve1::NVME01", "pve1::NVME02", "pve2::NVME01", "pve2::NVME02"]


def test_same_guest_is_not_moved_again_and_only_one_move_at_a_time(env: Env) -> None:
    env.run(120)     # still saturated: the first guest may not move again
    assert len(env.cluster.posts) == 1
    assert "recent_move" in env.blocked()
    assert MoveHistory.held(101, env.clock.now)


def test_saturation_must_last(env: Env) -> None:
    env.zabbix.disks_percent[(NODE, "nvme0n1")] = lambda t: 100 if START - 300 <= t < START + 600 else 10
    env.run(60)
    assert not env.cluster.posts and not env.events("blocked")


def test_short_dip_does_not_hide_a_plateau(env: Env) -> None:
    env.zabbix.disks_percent[(NODE, "nvme0n1")] = lambda t: 20 if t % 1200 == 0 else 99
    env.run(10)
    assert len(env.cluster.posts) == 1


def test_plateau_measured_on_pve7(env: Env) -> None:
    """Utilisation of nvme0n1 on pve7, 31/12/2026 from 12:31 to 13:20: moved during the plateau."""
    measured = [10.3, 9.6, 10.8, 10.3, 9.48, 8.63, 11.2, 8.01, 8.7, 7.67, 8.16, 8.32, 7.46, 8.88, 8.56, 6.79, 7.49,
                45.3, 78.8, 93.3] + [99.9] * 24 + [91.7, 63.8, 19.2, 33.5, 25.5, 9.79]
    env.zabbix.disks_percent[(NODE, "nvme0n1")] = lambda t: measured[max(0, min(int((t - START) // 60), 49))]
    env.run(36)
    assert not env.cluster.posts
    env.run(14)
    assert len(env.cluster.posts) == 1


def test_disabled_does_nothing(env: Env) -> None:
    env.config.storage_balancing.activity = False
    env.run(60)
    env.config.storage_balancing.activity = True
    env.config.storage_balancing.enable = False
    env.run(60)
    assert not env.cluster.posts and not ControlState._events


def test_dry_run_moves_nothing(env: Env) -> None:
    env.run(60, dry_run=True)
    assert not env.cluster.posts and not env.events("started")


# ---------------------------------------------------------------------- #
# Destinations                                                            #
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("percent", [55.0, 100.0])
def test_never_to_a_busy_storage_nor_to_nfs(env: Env, percent: float) -> None:
    env.zabbix.disks_percent[(NODE, "nvme1n1")] = percent
    env.run(30)
    assert not env.cluster.posts
    assert "no_target" in env.blocked()


def test_destination_busy_a_moment_ago_is_refused(env: Env) -> None:
    env.zabbix.disks_percent[(NODE, "nvme1n1")] = lambda t: 5 if t % 300 == 0 else 90
    env.run(40)
    assert not env.cluster.posts


def test_destination_without_activity_data_is_refused(env: Env) -> None:
    del env.zabbix.disks_percent[(NODE, "nvme1n1")]
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["no_target"]


def test_never_to_slower_disks(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = Layout({"NVME01": ["nvme0n1"], "NVME02": ["nvme1n1"]}, {"nvme0n1": "nvme", "nvme1n1": "hdd"}, [])
    monkeypatch.setattr(StorageActivity, "_layout", classmethod(lambda cls, *a, **k: layout))
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["no_target"]


def test_full_or_no_target_storage_is_refused(env: Env) -> None:
    env.storages = lambda: [_storage("pve1::NVME01", 1000, 300), _storage("pve1::NVME02", 1000, 740)]
    env.run(20)
    assert not env.cluster.posts

    def no_target(data: ProxLbData) -> None:
        data.storages["pve1::NVME02"].role = "no_target"
    env.storages = lambda: [_storage("pve1::NVME01", 1000, 300), _storage("pve1::NVME02", 1000, 300)]
    env.edit = no_target
    env.run(20)
    assert not env.cluster.posts


def test_migrates_to_another_node_when_the_node_has_no_quiet_storage(
        env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.storages = lambda: [_storage("pve1::NVME01", 1000, 300), _storage("pve2::NVME02", 1000, 300)]
    moved: list[Any] = []

    def balance(api: Any, data: ProxLbData, guest_names: list[str]) -> bool:
        moved.append((guest_names, data.guests["vm101"].node_target, data.guests["vm101"].target_storage))
        env.cluster.nodes_of[101] = "pve2"
        return True
    monkeypatch.setattr(Balancing, "balance", balance)
    env.run(10)
    assert moved == [(["vm101"], "pve2", "NVME02")]
    assert len(env.events("done")) == 1


def test_migration_that_never_started_is_reported_as_failed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.storages = lambda: [_storage("pve1::NVME01", 1000, 300), _storage("pve2::NVME02", 1000, 300)]
    monkeypatch.setattr(Balancing, "balance", lambda *a, **k: True)
    env.run(10)
    assert len(env.events("failed")) == 1 and not env.events("done")


def test_whole_chain_from_the_proxmox_answers(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without any shortcut: nodes, guests and storages as returned by the Proxmox API."""
    monkeypatch.setattr(StorageActivity, "_collect", staticmethod(REAL_COLLECT))
    simple = env.cluster.request

    def request(method: str, path: str, params: dict[str, Any]) -> Any:
        if path in ("pools", "cluster/ha/rules", "cluster/ha/status/current") or path.endswith(("rrddata", "network", "lvmthin")):
            return []
        if path.endswith("version"):
            return {"version": "9.0.3"}
        if method == "get" and path in ("nodes/pve1/storage", "nodes/pve2/storage"):
            return [{**d, "active": 1, "total": 1000 * GIB, "used": 300 * GIB, "avail": 700 * GIB} for d in env.cluster.storages]
        answer = simple(method, path, params)
        if path == "nodes":
            return [{**n, "cpu": 0.2, "maxcpu": 32, "disk": GIB, "maxdisk": 100 * GIB, "mem": 64 * GIB, "maxmem": 256 * GIB}
                    for n in answer]
        if path.endswith("/qemu"):
            return [{**g, "name": f"vm{g['vmid']}", "cpus": 4, "cpu": 0.1, "maxdisk": 50 * GIB, "disk": 0,
                     "maxmem": 8 * GIB, "mem": 4 * GIB} for g in answer]
        return answer
    monkeypatch.setattr(env.cluster, "request", request)
    env.run(10)
    assert env.cluster.posts == [("nodes/pve1/qemu/101/move_disk",
                                  {"disk": "scsi0", "storage": "NVME02", "delete": 1})]


# ---------------------------------------------------------------------- #
# Guards                                                                  #
# ---------------------------------------------------------------------- #
def test_protected_guest_is_never_touched(env: Env) -> None:
    env.config.balancing.protected_guests = [101]
    env.run(60)
    assert not env.cluster.posts and env.blocked() == ["protected"]


def test_ignored_guest_is_not_moved(env: Env) -> None:
    def ignore(data: ProxLbData) -> None:
        data.guests["vm101"].ignore = True
    env.edit = ignore
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["protected"]


@pytest.mark.parametrize("config, reason", [({"lock": "backup"}, "locked"), ({"parent": "before"}, "snapshots")])
def test_locked_guest_or_snapshots(env: Env, config: dict[str, str], reason: str) -> None:
    env.cluster.configs[101].update(config)
    env.run(30)
    assert not env.cluster.posts and env.blocked() == [reason]


@pytest.mark.parametrize("node", ["pve1", "pve2"])
def test_waits_while_any_move_runs_in_the_cluster(env: Env, node: str) -> None:
    env.cluster.task("qmmove", 990110, START - 3 * 86400, None, node=node)   # started days ago
    env.run(60)
    assert not env.cluster.posts and env.blocked() == ["waiting"]
    env.cluster.tasks.clear()
    env.run(10)
    assert len(env.cluster.posts) == 1


def test_backup_on_the_node_is_not_blamed_on_a_guest(env: Env) -> None:
    env.cluster.task("vzdump", "", START - 600, None)
    env.run(20)
    assert not env.cluster.posts
    env.cluster.tasks.clear()
    env.cluster.task("vzdump", "", START - 600, None, node="pve2")
    env.run(10)
    assert len(env.cluster.posts) == 1


def test_guest_moved_by_hand_today_is_left_alone(env: Env) -> None:
    env.cluster.task("qmigrate", 101, START - 20 * 3600, START - 19 * 3600, node="pve2")
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["recent_move"]


@pytest.mark.parametrize("path", ["tasks", "config", "status/current", "lxc", "disks"])
def test_missing_proxmox_data_moves_nothing(env: Env, path: str) -> None:
    env.cluster.failing = {path}
    env.run(60)
    assert not env.cluster.posts


def test_hole_in_the_zabbix_samples_moves_nothing(env: Env) -> None:
    env.zabbix.hole = (START - 900, START - 200)
    env.run(10)
    assert not env.cluster.posts


def test_zabbix_down_is_reported_once_and_recovers(env: Env) -> None:
    env.zabbix.fail = True
    env.run(30)
    assert not env.cluster.posts and len(env.events("blind")) == 1
    env.zabbix.fail = False
    env.run(2)
    assert len(env.events("active")) == 2   # first announcement and recovery


def test_zabbix_not_configured_is_reported(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> Zabbix:
        raise ZabbixError("not set")
    monkeypatch.setattr(Zabbix, "from_env", staticmethod(missing))
    env.run(10)
    assert len(env.events("blind")) == 1


def test_no_guest_stands_out(env: Env) -> None:
    for guest_id in range(101, 111):
        env.cluster.guest(guest_id, 20)
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["no_culprit"]


def test_tiny_load_is_not_a_culprit(env: Env) -> None:
    for guest_id in (101, 102, 103):
        env.cluster.guest(guest_id, 0.01)
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["no_culprit"]


def test_load_on_another_disk_is_not_counted(env: Env) -> None:
    env.cluster.guest(104, 900, storage="NVME02")
    env.run(10)
    assert env.cluster.posts[0][0] == "nodes/pve1/qemu/101/move_disk"


def test_bigger_load_on_an_unknown_disk_is_a_doubt(env: Env) -> None:
    env.cluster.storages.append({"storage": "local", "type": "dir", "path": "/var/lib/vz", "content": "images"})
    env.cluster.guest(104, 900, storage="local")
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["unsure"]


def test_restarted_guest_starts_the_measure_again(env: Env) -> None:
    env.run(3)
    env.cluster.rates[102]["scsi0"] = 0.0     # counters back to zero
    env.run(5)
    assert not env.cluster.posts
    env.run(10)
    assert len(env.cluster.posts) == 1


def test_container_with_disks_elsewhere_is_a_doubt(env: Env) -> None:
    env.cluster.nodes_of[105] = NODE
    env.cluster.containers.add(105)
    env.cluster.rates[105] = {"": 900 * MIB}
    env.cluster.configs[105] = {"rootfs": "NVME01:vm-105-disk-0,size=8G", "mp0": "NVME02:vm-105-disk-1,mp=/d,size=8G"}
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["unsure"]


def test_excluded_storage_is_left_alone(env: Env) -> None:
    def exclude(data: ProxLbData) -> None:
        data.storages["pve1::NVME01"].role = "excluded"
    env.edit = exclude
    env.run(30)
    assert not env.cluster.posts and env.blocked() == ["excluded"]


def test_failed_move_is_reported_and_not_retried(env: Env) -> None:
    env.cluster.move_result = "storage migration failed"
    env.run(120)
    assert len(env.cluster.posts) == 1
    assert len(env.events("failed")) == 1 and not env.events("done")
    assert "storage migration failed" in env.events("failed")[0]["error"]


def test_move_started_meanwhile_by_the_other_instance(env: Env) -> None:
    def other(data: ProxLbData) -> None:
        env.cluster.task("qmigrate", 500, env.clock.now, None, node="pve2")
    env.edit = other
    env.run(10)
    assert not env.cluster.posts


@pytest.mark.parametrize("vendor, first", [("intel", 0), ("amd", 30)])
def test_instances_start_in_their_own_part_of_the_minute(env: Env, vendor: str, first: int) -> None:
    env.config.proxmox_cluster.cpu_vendor = Config.ProxmoxCluster.CpuVendor(vendor)
    for second in range(60):
        env.clock.now = START // 60 * 60 + second
        StorageActivity._wait_turn(env.config)
        assert 0 <= (env.clock.now - first) % 60 < 15


# ---------------------------------------------------------------------- #
# Hold of 24 hours, for the other automatic moves and after a restart     #
# ---------------------------------------------------------------------- #
def test_holds_are_restored_from_the_proxmox_tasks(env: Env) -> None:
    env.cluster.task("qmmove", 101, START - 7200, START - 3600)
    env.cluster.task("qmigrate", 102, START - 7200, START - 3600, status="migration aborted")
    env.cluster.task("vzdump", 103, START - 7200, START - 3600)
    StorageActivity.restore_holds(env.cluster.api(), env.config)
    assert [MoveHistory.held(g) for g in (101, 102, 103)] == [True, False, False]
    assert not MoveHistory.held(101, START + 23.5 * 3600)


def test_restore_never_stops_the_start(env: Env) -> None:
    env.cluster.failing = {"tasks"}
    StorageActivity.restore_holds(env.cluster.api(), env.config)
    assert not StorageActivity._restored


def test_held_guest_is_left_alone_by_the_storage_and_cpu_relief(env: Env) -> None:
    data = env.collect()
    guest = data.guests["vm101"]
    assert StorageBalancing._eligible(guest, True) and CpuRelief._movable(data, guest)
    MoveHistory.hold(101, START + 86400)
    assert not StorageBalancing._eligible(guest, True) and not CpuRelief._movable(data, guest)
    data.nodes["pve1"].drain = True
    data.guests = {"vm101": guest}
    assert Calculations.relocate_guests_on_drain_nodes(data) == []


def test_protected_guest_gets_no_fstrim() -> None:
    guest = _vm("vm1", "pve1", [("scsi0", "full", 100)], vmid=990110, discard=True, agent=True)
    data = _data([_storage("pve1::full", 100, 95)], [guest])
    assert len(StorageBalancing.plan_fstrim(data)) == 1
    data.meta.balancing.protected_guests = [990110]
    assert StorageBalancing.plan_fstrim(data) == []


# ---------------------------------------------------------------------- #
# Disks of the storages                                                   #
# ---------------------------------------------------------------------- #
def test_device_of_partitions_and_zfs_members() -> None:
    disks = [
        {"devpath": "/dev/sda", "serial": "S3Z8NB0K"},
        {"devpath": "/dev/nvme0n1", "serial": "S4EVNX01", "by_id_link": "/dev/disk/by-id/nvme-SAMSUNG_S4EVNX01"},
        {"devpath": "/dev/nvme1n1", "serial": "unknown", "wwn": "eui.00253851"},
    ]
    device = StorageActivity._device
    assert device("/dev/sda3", disks) == "sda"
    assert device("/dev/nvme0n1", disks) == "nvme0n1"
    assert device("/dev/nvme0n1p3", disks) == "nvme0n1"
    assert device("nvme-SAMSUNG_S4EVNX01-part3", disks) == "nvme0n1"
    assert device("nvme-eui.00253851-part3", disks) == "nvme1n1"
    assert device("/dev/sdab", disks) is None
    assert device("/dev/md0", disks) is None


def test_layout_zfs_directory_and_multi_disk_lvm(env: Env) -> None:
    api = MagicMock()
    api.storage.get.return_value = [
        {"storage": "tank", "type": "zfspool", "pool": "tank/vm", "content": "images"},
        {"storage": "big", "type": "lvm", "vgname": "big", "content": "images"},
        {"storage": "dir1", "type": "dir", "path": "/mnt/a", "content": "images"},
        {"storage": "dir2", "type": "dir", "path": "/mnt/b", "content": "images"},
        {"storage": "elsewhere", "type": "lvm", "vgname": "x", "nodes": "pve9", "content": "images"},
        {"storage": "iso", "type": "dir", "path": "/iso", "content": "iso"},
    ]
    disks = api.nodes.return_value.disks
    disks.list.get.return_value = [{"devpath": f"/dev/sd{c}", "type": "ssd"} for c in "abcd"]
    disks.lvm.get.return_value = {"children": [{"name": "big", "children": [{"name": "/dev/sdc"}, {"name": "/dev/sdd"}]}]}
    disks.zfs.return_value.get.return_value = {"name": "tank", "children": [
        {"name": "tank", "children": [{"name": "mirror-0", "children": [{"name": "/dev/sda1"}, {"name": "sdb1"}]}]}]}
    env.config.storage_balancing.activity_devices = {"pve1::dir2": ["sdd"]}
    layout = StorageActivity._layout(api, env.config, "pve1")
    assert layout.storages == {"tank": ["sda", "sdb"], "dir2": ["sdd"]}
    assert layout.unmapped == ["big", "dir1"]


# ---------------------------------------------------------------------- #
# Zabbix client and configuration                                         #
# ---------------------------------------------------------------------- #
def _answers(monkeypatch: pytest.MonkeyPatch, *answers: dict[str, Any]) -> list[dict[str, Any]]:
    bodies: list[dict[str, Any]] = []
    queue = list(answers)

    def post(url: str, json: dict[str, Any], **kwargs: Any) -> MagicMock:
        bodies.append(json)
        response = MagicMock()
        response.json.return_value = queue.pop(0)
        return response
    monkeypatch.setattr(requests, "post", post)
    return bodies


def test_zabbix_host_names(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, {"result": [
        {"hostid": "1", "host": "HV-7", "name": "pve7 (Xeon Gold NVMe)"}, {"hostid": "2", "host": "pve-16", "name": "x"},
        {"hostid": "3", "host": "a", "name": "pve8"}, {"hostid": "4", "host": "b", "name": "pve8 (old)"},
        {"hostid": "5", "host": "c", "name": "pve70"}]})
    assert Zabbix("http://z", "t").hosts(["pve7", "pve-16", "pve8"]) == {"pve7": "1", "pve-16": "2"}


def test_zabbix_disks_and_history(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, {"result": [
        {"itemid": "9", "hostid": "1", "key_": "vfs.dev.util[nvme0n1]", "lastvalue": "99.5", "lastclock": "1000"}]},
        {"result": [{"itemid": "9", "clock": "60", "value": "2"}, {"itemid": "9", "clock": "0", "value": "1"}]})
    client = Zabbix("http://z", "t")
    assert client.disks({"pve7": "1"}) == {("pve7", "nvme0n1"): DiskItem("9", 99.5, 1000.0)}
    assert client.history(["9"], 0) == {"9": [(0.0, 1.0), (60.0, 2.0)]}


def test_zabbix_logs_in_again_once_and_hides_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    expired = {"error": {"data": "Session terminated, re-login, please."}}
    bodies = _answers(monkeypatch, {"result": "s1"}, expired, {"result": "s2"}, {"result": []})
    assert Zabbix("http://z", user="u", password="p").call("host.get", {}) == []
    assert [b.get("auth") for b in bodies] == [None, "s1", None, "s2"]
    _answers(monkeypatch, {"error": {"data": "No permissions"}})
    with pytest.raises(ZabbixError, match="No permissions"):
        Zabbix("http://z", "t").call("host.get", {})


def test_environment_defaults_and_configuration_file_first() -> None:
    env = {"PROXLB_STORAGE_ACTIVITY": "true", "PROXLB_PROTECTED_GUESTS": "990110"}
    base: dict[str, Any] = {"proxmox_api": {"hosts": [], "user": ""}}
    config = Config(**ConfigParser.apply_env_overrides({**base, "storage_balancing": {"enable": True}}, env))
    assert StorageActivity.enabled(config) and config.balancing.protected_guests == [990110]
    config = Config(**ConfigParser.apply_env_overrides(
        {**base, "storage_balancing": {"enable": True, "activity": False}}, env))
    assert not StorageActivity.enabled(config)
    assert not Config(**base).storage_balancing.activity


def test_watchdog_runs_for_the_disk_activity_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Helper, "daemon_tick", 30)
    monkeypatch.setattr("proxlb.utils.helper.time.sleep", lambda s: None)
    monkeypatch.setattr(ConfigParser, "changed_on_disk", staticmethod(lambda: False))
    config = Config(
        proxmox_api=Config.ProxmoxAPI(hosts=[], user=""),
        service=Config.Service(schedule=Config.Service.Schedule(interval=10, format="minutes")))   # type: ignore[arg-type]
    calls: list[int] = []

    def watchdog() -> bool:
        calls.append(1)
        return False
    Helper.get_daemon_mode(config, watchdog)
    assert not calls
    config.storage_balancing = Config.StorageBalancing(enable=True, activity=True)
    Helper.get_daemon_mode(config, watchdog)
    assert len(calls) == 9
