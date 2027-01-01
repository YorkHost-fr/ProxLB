"""
The StorageActivity class finds the disks saturated in activity (I/O), whatever
their fill level, and the guest causing it. The move itself is planned and
executed by the storage balancer (StorageBalancing), with its rules about room,
CPU, RAM, pinning and affinity.

It runs between two balancing runs (daemon watchdog):

    1. Zabbix gives the utilisation of every disk. A disk saturated for
       storage_balancing.activity_window_minutes is relieved;
    2. meanwhile the I/O counters of the guests of the node (Proxmox) are read
       twice, at least MEASURE_SECONDS apart: the guest doing most of the I/O
       on that disk is the one to move;
    3. it goes to a local storage known to be quiet, never to a shared one (NFS)
       nor to slower disks. No such storage: nothing is moved.

One move at a time in the whole cluster, a guest is not moved twice within
activity_cooldown_hours, and nothing is done when any data is missing.
"""

__copyright__ = "Copyright (C) 2026 YorkHost"
__license__ = "GPL-3.0"


import re
import time
from typing import Any, NamedTuple, Optional

from proxlb.models.balancing import Balancing
from proxlb.models.calculations import Calculations
from proxlb.models.features import Features
from proxlb.models.groups import Groups
from proxlb.models.guests import Guests
from proxlb.models.ha_rules import HaRules
from proxlb.models.move_history import MoveHistory
from proxlb.models.nodes import Nodes
from proxlb.models.pools import Pools
from proxlb.models.storage_balancing import StorageBalancing, clean_error
from proxlb.models.storages import Storages
from proxlb.utils.config_parser import Config
from proxlb.utils.control import ControlState
from proxlb.utils.helper import Helper
from proxlb.utils.logger import SystemdLogger
from proxlb.utils.proxlb_data import ProxLbData
from proxlb.utils.proxmox_api import ProxmoxApi
from proxlb.utils.zabbix import DiskItem, Sample, Zabbix, ZabbixError

GuestType = Config.GuestType
StorageConfig = Config.StorageBalancing

logger = SystemdLogger()

MIB = 1024 ** 2
DAY = 86400

CHECK_INTERVAL = 50        # at most one check per watchdog tick
RECENT_SECONDS = 300       # a disk is watched once saturated for that long
MAX_GAP = 300              # longest hole in the samples, and oldest last sample
HOT_SHARE = 0.9            # share of the samples of the window over the threshold
RECENT_HOT_SHARE = 0.6     # same for RECENT_SECONDS: one dip does not restart the measure
MEASURE_SECONDS = 300      # shortest time between the two readings of the counters
LAYOUT_TTL = 3600
RETRY_SECONDS = 600        # after a refusal
WAIT_ALERT_SECONDS = 1800  # waiting for that long is worth an alert
ALERT_TTL = 6 * 3600       # same disk, same refusal: one alert
MAX_FAILURES = 5           # failed checks in a row before an alert
TASK_LIMIT = 5000

MOVE_TASKS = {"qmmove", "move_volume", "qmigrate", "vzmigrate", "hamigrate"}
# Tasks loading the disks of their node: the guests are not the (only) cause.
HEAVY_TASKS = MOVE_TASKS | {"vzdump", "qmclone", "vzclone", "qmrestore", "vzrestore", "imgcopy", "download"}

NETWORK_TYPES = {"nfs", "cifs", "cephfs", "rbd", "glusterfs", "pbs", "iscsi", "iscsidirect", "esxi"}
MEDIA_RANK = {"hdd": 1, "ssd": 2, "nvme": 3}

_DATA_DISK = re.compile(r"^(scsi|virtio|sata|ide)\d+$")

DiskKey = tuple[str, str]                                  # (node, device)
Counters = dict[str, tuple[float, Optional[float]]]        # drive -> (bytes, operations)


class Layout(NamedTuple):
    """Local storages of a node and the disks they live on."""
    storages: dict[str, list[str]]     # storage id -> devices (several: RAID, load shared)
    media: dict[str, str]              # device -> nvme | ssd | hdd
    unmapped: list[str]                # local storages whose disks are not known


class Task(NamedTuple):
    type: str
    guest: str
    node: str
    start: float
    end: Optional[float]               # None: still running
    status: str


class Reading(NamedTuple):
    """I/O counters of every running guest of a node."""
    at: float
    guests: dict[int, tuple[GuestType, Counters]]


class Culprit(NamedTuple):
    guest_id: int
    type: GuestType
    volume: str                        # its busiest disk on the saturated device
    storage: str
    share: float                       # percent of the load
    mib_per_second: float
    config: dict[str, Any]


class Watch:
    """A disk currently saturated."""
    def __init__(self) -> None:
        self.baseline: Optional[Reading] = None
        self.next_attempt: float = 0.0
        self.waiting_since: Optional[float] = None


class Wait(Exception):
    """Not now: retried at the next check."""


class Blocked(Exception):
    """This disk cannot be relieved: reported, retried later."""
    def __init__(self, code: str, text: str, guest_id: int = 0) -> None:
        super().__init__(text)
        self.code = code
        self.guest_id = guest_id


class StorageActivity:

    _zabbix: Optional[Zabbix] = None
    _hosts: tuple[float, dict[str, str]] = (0.0, {})
    _layouts: dict[str, tuple[float, Layout]] = {}
    _watches: dict[DiskKey, Watch] = {}
    _alerts: dict[tuple[str, str, str], float] = {}
    _last_action: dict[str, float] = {}
    _last_check: float = 0.0
    _failures: int = 0
    _blind: bool = False
    _announced: bool = False
    _restored: bool = False

    @classmethod
    def reset(cls) -> None:
        cls._zabbix = None
        cls._hosts = (0.0, {})
        cls._layouts = {}
        cls._watches = {}
        cls._alerts = {}
        cls._last_action = {}
        cls._last_check = 0.0
        cls._failures = 0
        cls._blind = False
        cls._announced = False
        cls._restored = False

    # ------------------------------------------------------------------ #
    # Entry points                                                        #
    # ------------------------------------------------------------------ #
    @staticmethod
    def enabled(config: Config) -> bool:
        return config.storage_balancing.enable and config.storage_balancing.activity

    @classmethod
    def run(cls, proxmox_api: ProxmoxApi, config: Config, dry_run: bool = False) -> None:
        """One check; never raises (the watchdog must go on)."""
        if not cls.enabled(config):
            cls._watches = {}
            return
        now = time.time()
        if now - cls._last_check < CHECK_INTERVAL:
            return
        cls._last_check = now
        try:
            if not cls._restored:
                cls.restore_holds(proxmox_api, config)
            cls._check(proxmox_api, config, dry_run)
            cls._failures = 0
            if cls._blind:
                cls._blind = False
                cls._event("active", "Disk activity is monitored again.")
        except Exception as exc:
            # Nothing measured across a hole in the data.
            cls._watches = {}
            cls._zabbix = None
            cls._failures += 1
            logger.warning(f"Storage activity: check failed, nothing is moved: {clean_error(exc)}")
            if cls._failures >= MAX_FAILURES and not cls._blind:
                cls._blind = True
                cls._event("blind", f"Disk activity cannot be read, no saturated disk is relieved: {clean_error(exc)}",
                           error=clean_error(exc))

    @classmethod
    def restore_holds(cls, proxmox_api: ProxmoxApi, config: Config) -> None:
        """
        After a restart, hold the guests moved recently according to the
        Proxmox task logs.
        """
        if not cls.enabled(config):
            return
        try:
            hold = config.storage_balancing.activity_cooldown_hours * 3600
            for task in cls._tasks(proxmox_api, config, time.time() - hold):
                moved = task.end is None or task.status.startswith(("OK", "WARNINGS"))
                if task.type in MOVE_TASKS and task.guest.isdigit() and moved:
                    MoveHistory.hold(int(task.guest), (task.end or time.time()) + hold)
            cls._restored = True
        except Exception as exc:
            logger.warning(f"Storage activity: could not read the recent moves: {clean_error(exc)}")

    @staticmethod
    def _event(status: str, message: str, **details: Any) -> None:
        ControlState.event("storage_activity", message, status=status, **details)

    # ------------------------------------------------------------------ #
    # Detection                                                           #
    # ------------------------------------------------------------------ #
    @staticmethod
    def covered(samples: list[Sample], start: float, now: float) -> bool:
        """Do the samples describe the whole period, without a hole?"""
        times = [start] + [t for t, _ in samples if start <= t <= now] + [now]
        return len(times) > 2 and all(b - a <= MAX_GAP for a, b in zip(times, times[1:]))

    @staticmethod
    def saturated(samples: list[Sample], now: float, seconds: float, percent: float,
                  hot_share: float = HOT_SHARE) -> bool:
        """At or over `percent` during the last `seconds` (at least hot_share of the samples)."""
        start = now - seconds
        if not StorageActivity.covered(samples, start, now):
            return False
        values = [v for t, v in samples if start <= t <= now]
        # A few samples per period at least: two points are not a plateau.
        return len(values) >= 3 and sum(v >= percent for v in values) >= hot_share * len(values)

    @staticmethod
    def quiet(samples: list[Sample], now: float, cfg: StorageConfig) -> bool:
        """Known activity, under the limit of a destination, over the window and right now."""
        for seconds in (cfg.activity_window_minutes * 60, 2 * RECENT_SECONDS):
            start = now - seconds
            if not StorageActivity.covered(samples, start, now):
                return False
            values = [v for t, v in samples if start <= t <= now]
            if sum(values) / len(values) > cfg.activity_target_max_percent:
                return False
        return True

    @classmethod
    def _disks(cls, config: Config, nodes: list[str]) -> dict[DiskKey, DiskItem]:
        if cls._zabbix is None:
            cls._zabbix = Zabbix.from_env()
        now = time.time()
        read_at, hosts = cls._hosts
        if now - read_at > LAYOUT_TTL or not hosts:
            hosts = cls._zabbix.hosts(nodes)
            cls._hosts = (now, hosts)
        disks = cls._zabbix.disks({n: h for n, h in hosts.items() if n in nodes})
        if not disks:
            raise ZabbixError("no disk utilisation item found for the nodes")
        return disks

    @classmethod
    def _check(cls, proxmox_api: ProxmoxApi, config: Config, dry_run: bool) -> None:
        cfg = config.storage_balancing
        nodes = [str(n["node"]) for n in proxmox_api.nodes.get()
                 if n.get("status") == "online" and Nodes.is_managed(config, n["node"])]
        if not nodes:
            return
        disks = cls._disks(config, nodes)
        assert cls._zabbix is not None
        if not cls._announced:
            cls._announce(proxmox_api, config, nodes, disks)

        now = time.time()
        window = cfg.activity_window_minutes * 60
        hot = {key: item for key, item in disks.items()
               if key in cls._watches or item.last_value >= cfg.activity_percent}
        history = cls._zabbix.history([i.item_id for i in hot.values()], now - window - MAX_GAP)

        due: list[DiskKey] = []
        for key, item in hot.items():
            samples = history.get(item.item_id, [])
            if not cls.saturated(samples, now, RECENT_SECONDS, cfg.activity_percent, RECENT_HOT_SHARE):
                cls._watches.pop(key, None)
                continue
            node, device = key
            try:
                layout = cls._layout(proxmox_api, config, node)
            except Exception as exc:
                logger.warning(f"Storage activity: could not read the disks of {node}: {clean_error(exc)}")
                continue
            if not any(device in devices for devices in layout.storages.values()):
                continue   # no known storage of guests on this disk
            watch = cls._watches.setdefault(key, Watch())
            if watch.baseline is None:
                watch.baseline = cls._read(proxmox_api, config, node)
            elif (cls.saturated(samples, now, window, cfg.activity_percent)
                  and now - watch.baseline.at >= MEASURE_SECONDS
                  and now >= watch.next_attempt
                  and now - cls._last_action.get(node, 0.0) >= window):
                due.append(key)
        for key in [k for k in cls._watches if k not in hot]:
            del cls._watches[key]

        for key in due:
            if cls._attempt(proxmox_api, config, key, disks, dry_run):
                return   # one move at a time, the measures are outdated

    @classmethod
    def _attempt(cls, proxmox_api: ProxmoxApi, config: Config, key: DiskKey,
                 disks: dict[DiskKey, DiskItem], dry_run: bool) -> bool:
        """Relieve one disk. Returns True when a move was attempted."""
        node, device = key
        watch = cls._watches[key]
        now = time.time()
        try:
            return cls._relieve(proxmox_api, config, key, watch, disks, dry_run)
        except Wait as reason:
            logger.info(f"Storage activity: {node} {device} is saturated, waiting: {reason}.")
            # Measure again from scratch.
            watch.baseline = None
            watch.waiting_since = watch.waiting_since or now
            if now - watch.waiting_since >= WAIT_ALERT_SECONDS:
                cls._alert(key, "waiting", str(reason))
        except Blocked as reason:
            watch.baseline = None
            watch.next_attempt = now + RETRY_SECONDS
            logger.warning(f"Storage activity: {node} {device} is saturated, nothing moved: {reason}.")
            cls._alert(key, reason.code, str(reason), reason.guest_id)
        return False

    @classmethod
    def _alert(cls, key: DiskKey, code: str, text: str, guest_id: int = 0) -> None:
        node, device = key
        now = time.time()
        if now - cls._alerts.get((node, device, code), 0.0) < ALERT_TTL:
            return
        cls._alerts[(node, device, code)] = now
        layout = cls._layouts.get(node)
        names = [s for s, devices in layout[1].storages.items() if device in devices] if layout else []
        source = f"{node}::{'+'.join(sorted(names)) or device}"
        cls._event("blocked", f"{source} is saturated, nothing moved: {text}",
                   source=source, device=device, reason=code, detail=text, vmid=guest_id)

    # ------------------------------------------------------------------ #
    # Disks behind the storages                                           #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _device(path: str, disks: list[dict[str, Any]]) -> Optional[str]:
        """
        Whole disk behind a device or partition: '/dev/nvme0n1p3' or a ZFS
        member such as 'nvme-SAMSUNG_MZ_S4EV-part3' -> 'nvme0n1' (None: not sure).
        """
        name = path.rsplit("/", 1)[-1]
        member = re.sub(r"-part\d+$", "", name).lower()
        found: set[str] = set()
        for disk in disks:
            device = str(disk.get("devpath", "")).rsplit("/", 1)[-1]
            if not device:
                continue
            partition = r"p\d+" if device[-1].isdigit() else r"\d+"
            if re.fullmatch(re.escape(device) + f"({partition})?", name):
                return device
            ids = [str(disk.get(k) or "").lower() for k in ("serial", "wwn")]
            link = str(disk.get("by_id_link") or "").rsplit("/", 1)[-1].lower()
            if (link and link == member) or any(len(i) >= 6 and i != "unknown" and i in member for i in ids):
                found.add(device)
        return found.pop() if len(found) == 1 else None

    @staticmethod
    def _leaves(tree: Any) -> list[str]:
        """Names of the leaves of a disks/lvm or disks/zfs/{name} answer."""
        if isinstance(tree, list):
            return [leaf for child in tree for leaf in StorageActivity._leaves(child)]
        if not isinstance(tree, dict):
            return []
        if tree.get("children"):
            return StorageActivity._leaves(tree["children"])
        return [str(tree["name"])] if tree.get("name") else []

    @classmethod
    def _layout(cls, proxmox_api: ProxmoxApi, config: Config, node: str, fresh: bool = False) -> Layout:
        known = cls._layouts.get(node)
        if known is not None and not fresh and time.time() - known[0] < LAYOUT_TTL:
            return known[1]
        api = proxmox_api.nodes(node).disks
        listed = list(api.list.get(skipsmart=1))
        media = {str(d.get("devpath", "")).rsplit("/", 1)[-1]: str(d.get("type", "")) for d in listed}
        groups: Optional[dict[str, list[str]]] = None
        storages: dict[str, list[str]] = {}
        unmapped: list[str] = []
        for definition in proxmox_api.storage.get():
            name, kind = str(definition.get("storage")), str(definition.get("type"))
            content = str(definition.get("content") or "").split(",")
            only = str(definition.get("nodes") or "")
            if (int(definition.get("disable") or 0) or int(definition.get("shared") or 0) or kind in NETWORK_TYPES
                    or (only and node not in only.split(",")) or not {"images", "rootdir"} & set(content)):
                continue
            explicit = config.storage_balancing.activity_devices.get(f"{node}::{name}")
            members: list[str] = []
            if explicit:
                members = list(explicit)
            elif kind in ("lvm", "lvmthin"):
                if groups is None:
                    answer = api.lvm.get()
                    rows = answer.get("children", []) if isinstance(answer, dict) else answer
                    groups = {str(g.get("name")): cls._leaves(g.get("children") or []) for g in rows}
                members = groups.get(str(definition.get("vgname")), [])
                if len(members) > 1:
                    members = []   # the disk holding a given volume is not known
            elif kind == "zfspool":
                pool = str(definition.get("pool", "")).split("/")[0]
                try:
                    members = cls._leaves(api.zfs(pool).get().get("children") or [])
                except Exception as exc:
                    logger.debug(f"Storage activity: could not read the ZFS pool {pool} of {node}: {exc}")
            devices = [cls._device(m, listed) for m in members]
            if devices and None not in devices:
                storages[name] = sorted({d for d in devices if d is not None})
            else:
                unmapped.append(name)
        layout = Layout(storages, media, sorted(unmapped))
        cls._layouts[node] = (time.time(), layout)
        return layout

    @classmethod
    def _announce(cls, proxmox_api: ProxmoxApi, config: Config, nodes: list[str],
                  disks: dict[DiskKey, DiskItem]) -> None:
        """Once after the start: which storages are watched, and which are not."""
        watched: list[str] = []
        ignored: list[str] = []

        def read(node: str) -> Optional[Layout]:
            try:
                return cls._layout(proxmox_api, config, node)
            except Exception as exc:
                logger.warning(f"Storage activity: could not read the disks of {node}: {clean_error(exc)}")
                return None

        for node, layout in zip(nodes, Helper.parallel_map(read, nodes, config.proxmox_api.parallel_requests)):
            if layout is None:
                ignored.append(node)
                continue
            for name, devices in layout.storages.items():
                known = all((node, d) in disks for d in devices)
                (watched if known else ignored).append(f"{node}::{name}")
            ignored += [f"{node}::{name}" for name in layout.unmapped]
        cls._announced = True
        text = f"Disk activity: {len(watched)} storages watched"
        text += f", {len(ignored)} not watched ({', '.join(sorted(ignored))})" if ignored else ""
        logger.info(f"Storage activity: {text}. Watched: {', '.join(sorted(watched))}.")
        cls._event("active", text, watched=sorted(watched), ignored=sorted(ignored))

    # ------------------------------------------------------------------ #
    # Who loads the disk?                                                 #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _counters(status: dict[str, Any], kind: GuestType) -> Counters:
        if kind == GuestType.Ct:
            return {"": (float(status["diskread"]) + float(status["diskwrite"]), None)}
        return {
            str(drive): (float(s["rd_bytes"]) + float(s["wr_bytes"]),
                         float(s["rd_operations"]) + float(s["wr_operations"]))
            for drive, s in status["blockstat"].items()
        }

    @staticmethod
    def _guest_api(proxmox_api: ProxmoxApi, node: str, kind: GuestType, guest_id: int) -> Any:
        return (proxmox_api.nodes(node).qemu if kind == GuestType.Vm else proxmox_api.nodes(node).lxc)(guest_id)

    @classmethod
    def _read(cls, proxmox_api: ProxmoxApi, config: Config, node: str) -> Optional[Reading]:
        """Counters of every running guest, None when one of them is missing."""
        try:
            running = [(GuestType.Vm, int(g["vmid"])) for g in proxmox_api.nodes(node).qemu.get()
                       if g.get("status") == "running"]
            running += [(GuestType.Ct, int(g["vmid"])) for g in proxmox_api.nodes(node).lxc.get()
                        if g.get("status") == "running"]
            # Before the counters: the measured period is never overstated by much.
            at = time.time()
            counters = Helper.parallel_map(
                lambda g: cls._counters(dict(cls._guest_api(proxmox_api, node, *g).status.current.get()), g[0]),
                running, config.proxmox_api.parallel_requests)
        except Exception as exc:
            logger.info(f"Storage activity: incomplete I/O counters on {node}: {clean_error(exc)}")
            return None
        return Reading(at, {guest_id: (kind, c) for (kind, guest_id), c in zip(running, counters)})

    @classmethod
    def _culprit(cls, proxmox_api: ProxmoxApi, config: Config, key: DiskKey, before: Reading) -> Culprit:
        """Guest doing most of the I/O of the disk between the two readings."""
        cfg = config.storage_balancing
        node, device = key
        layout = cls._layout(proxmox_api, config, node, fresh=True)
        names = {name for name, devices in layout.storages.items() if device in devices}
        after = cls._read(proxmox_api, config, node)
        if after is None or set(after.guests) != set(before.guests):
            raise Wait("the I/O counters of the guests are incomplete")
        seconds = after.at - before.at
        if seconds < MEASURE_SECONDS:
            raise Wait("the I/O counters were read too recently")
        try:
            configs = dict(zip(after.guests, Helper.parallel_map(
                lambda g: dict(cls._guest_api(proxmox_api, node, after.guests[g][0], g).config.get()),
                list(after.guests), config.proxmox_api.parallel_requests)))
        except Exception as exc:
            raise Wait(f"a guest configuration could not be read ({clean_error(exc)})") from exc

        loads: dict[int, dict[str, tuple[float, float]]] = {}   # guest -> volume -> (bytes, operations)
        places: dict[tuple[int, str], str] = {}
        ambiguous: set[int] = set()
        hidden = 0.0     # busiest guest disk on a storage whose device is unknown
        with_operations = True
        for guest_id, (kind, counters) in after.guests.items():
            old = before.guests[guest_id][1]
            volumes, _ = Storages.parse_guest_volumes(configs[guest_id], kind)
            deltas: dict[str, tuple[float, float]] = {}
            for drive, (total, operations) in counters.items():
                if drive not in old:
                    raise Wait(f"the disks of guest {guest_id} changed")
                delta = (total - old[drive][0], (operations or 0.0) - (old[drive][1] or 0.0))
                if min(delta) < 0:
                    raise Wait(f"guest {guest_id} was restarted")
                deltas[drive] = delta
            if kind == GuestType.Ct:
                mine = [v for v in volumes if v.storage in names]
                if not mine:
                    if any(v.storage in layout.unmapped for v in volumes):
                        hidden = max(hidden, deltas[""][0])
                    continue
                with_operations = False
                loads[guest_id] = {mine[0].key: deltas[""]}
                places[(guest_id, mine[0].key)] = mine[0].storage
                if len(mine) < len(volumes):
                    # One counter for the whole container.
                    ambiguous.add(guest_id)
                continue
            for volume in volumes:
                if volume.storage in names:
                    if volume.key not in deltas:
                        if _DATA_DISK.match(volume.key):
                            raise Wait(f"no I/O counter for {volume.key} of guest {guest_id}")
                        continue
                    loads.setdefault(guest_id, {})[volume.key] = deltas[volume.key]
                    places[(guest_id, volume.key)] = volume.storage
                elif volume.storage in layout.unmapped and volume.key in deltas:
                    hidden = max(hidden, deltas[volume.key][0])

        all_bytes = sum(b for load in loads.values() for b, _ in load.values())
        all_operations = sum(o for load in loads.values() for _, o in load.values())

        def share(load: tuple[float, float]) -> float:
            parts = [load[0] / all_bytes] if all_bytes else []
            if with_operations and all_operations:
                parts.append(load[1] / all_operations)
            return sum(parts) / len(parts) * 100 if parts else 0.0

        scores = {g: sum(share(part) for part in load.values()) for g, load in loads.items()}
        if not scores:
            raise Blocked("no_culprit", "no running guest has a disk on it")
        top = max(scores, key=lambda g: scores[g])
        rate = sum(b for b, _ in loads[top].values()) / seconds / MIB
        iops = sum(o for _, o in loads[top].values()) / seconds
        if scores[top] < cfg.activity_min_share_percent or (
                rate < cfg.activity_min_mib_per_second and iops < cfg.activity_min_iops):
            raise Blocked("no_culprit", f"no guest stands out (first: {top}, {scores[top]:.0f}% of the load, "
                                        f"{rate:.1f} MiB/s, {iops:.0f} IO/s)")
        if top in ambiguous or hidden > sum(b for b, _ in loads[top].values()):
            raise Blocked("unsure", f"the load of guest {top} cannot be attributed to this disk for sure", top)
        volume_key = max(loads[top], key=lambda k: share(loads[top][k]))
        return Culprit(top, after.guests[top][0], volume_key, places[(top, volume_key)], scores[top], rate, configs[top])

    # ------------------------------------------------------------------ #
    # Guards                                                              #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _tasks(proxmox_api: ProxmoxApi, config: Config, since: float) -> list[Task]:
        """
        Running tasks, and those started since this time, on every online node
        of the cluster (managed or not). Raises when one cannot be read.
        """
        nodes = [str(n["node"]) for n in proxmox_api.nodes.get() if n.get("status") == "online"]

        def read(node: str) -> list[Task]:
            api = proxmox_api.nodes(node).tasks
            recent = list(api.get(source="all", since=int(since), limit=TASK_LIMIT))
            # Not filtered by date: a long move may have started before.
            active = [t for t in api.get(source="active", limit=TASK_LIMIT) if not t.get("endtime")]
            if len(recent) >= TASK_LIMIT:
                raise ValueError(f"too many tasks on {node}")
            return [Task(str(t["type"]), str(t.get("id") or "").split(":")[-1], node, float(t["starttime"]),
                         float(t["endtime"]) if t.get("endtime") else None, str(t.get("status") or ""))
                    for t in recent + active]

        return [t for tasks in Helper.parallel_map(read, nodes, config.proxmox_api.parallel_requests) for t in tasks]

    @classmethod
    def _checked_tasks(cls, proxmox_api: ProxmoxApi, config: Config) -> list[Task]:
        """Recent tasks, provided no guest is being moved anywhere in the cluster."""
        cooldown = config.storage_balancing.activity_cooldown_hours * 3600
        try:
            tasks = cls._tasks(proxmox_api, config, time.time() - max(cooldown, DAY))
        except Exception as exc:
            raise Wait(f"the Proxmox tasks could not be read ({clean_error(exc)})") from exc
        for task in tasks:
            if task.end is None and task.type in MOVE_TASKS:
                raise Wait(f"guest {task.guest} is already being moved on {task.node}")
        return tasks

    @staticmethod
    def _check_guest(config: Config, culprit: Culprit, guest_config: dict[str, Any], tasks: list[Task]) -> None:
        guest_id = culprit.guest_id
        label = f"guest {guest_id} ({culprit.share:.0f}% of the load)"
        if guest_id in config.balancing.protected_guests:
            raise Blocked("protected", f"{label} is in balancing.protected_guests", guest_id)
        since = time.time() - config.storage_balancing.activity_cooldown_hours * 3600
        if MoveHistory.held(guest_id) or any(
                t.type in MOVE_TASKS and t.guest == str(guest_id) and (t.end or t.start) >= since for t in tasks):
            raise Blocked("recent_move", f"{label} was already moved recently", guest_id)
        if guest_config.get("lock"):
            raise Blocked("locked", f"{label} is locked ({guest_config['lock']})", guest_id)
        if guest_config.get("parent"):
            raise Blocked("snapshots", f"{label} has snapshots, its disks cannot be moved live", guest_id)
        volumes, _ = Storages.parse_guest_volumes(guest_config, culprit.type)
        if not any(v.key == culprit.volume and v.storage == culprit.storage and v.size > 0 for v in volumes):
            raise Wait(f"the disks of guest {guest_id} changed")

    @staticmethod
    def _wait_turn(config: Config) -> None:
        """
        Two instances (Intel / AMD) share the cluster: each starts its moves in
        its own part of the minute, so the second one sees the task of the first.
        """
        vendor = config.proxmox_cluster.cpu_vendor
        if vendor is None:
            return
        first = 0 if vendor == Config.ProxmoxCluster.CpuVendor.Intel else 30
        position = (time.time() - first) % 60
        if position >= 15:
            time.sleep(60 - position)

    # ------------------------------------------------------------------ #
    # Relief                                                              #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _collect(proxmox_api: ProxmoxApi, config: Config) -> ProxLbData:
        """Same view of the cluster as a balancing run."""
        nodes = Nodes.get_nodes(proxmox_api, config)
        meta = Features.validate_any_non_pve9_node(config, nodes)
        pools = Pools.get_pools(proxmox_api)
        ha_rules = HaRules.get_ha_rules(proxmox_api, meta)
        guests = Guests.get_guests(proxmox_api, pools, ha_rules, nodes, config)
        data = ProxLbData(meta=meta, nodes=nodes, guests=guests, pools=pools, ha_rules=ha_rules,
                          groups=Groups.get_groups(guests, nodes))
        data.storages = Storages.get_storages(
            proxmox_api, list(nodes), config.storage_balancing, config.proxmox_api.parallel_requests)
        Storages.apply_roles(data.storages, config.storage_balancing, config.decommission)
        Features.validate_available_features(data)
        Calculations.set_node_assignments(data)
        return data

    @classmethod
    def _destinations(cls, proxmox_api: ProxmoxApi, config: Config, key: DiskKey, disks: dict[DiskKey, DiskItem],
                      storages: dict[str, ProxLbData.Storage]) -> set[str]:
        """Keys of the local storages known to be quiet, on disks at least as fast."""
        assert cls._zabbix is not None
        cfg = config.storage_balancing
        now = time.time()
        calm = {k: i for k, i in disks.items() if i.last_value <= cfg.activity_target_max_percent}
        history = cls._zabbix.history([i.item_id for i in calm.values()],
                                      now - cfg.activity_window_minutes * 60 - MAX_GAP)
        quiet = {k for k, i in calm.items() if cls.quiet(history.get(i.item_id, []), now, cfg)}
        source_rank = MEDIA_RANK.get(cls._layout(proxmox_api, config, key[0]).media.get(key[1], ""), 0)
        accepted: set[str] = set()
        for storage in storages.values():
            if storage.shared or storage.type in NETWORK_TYPES or not source_rank:
                continue
            try:
                layout = cls._layout(proxmox_api, config, storage.node)
            except Exception as exc:
                logger.debug(f"Storage activity: could not read the disks of {storage.node}: {exc}")
                continue
            devices = layout.storages.get(storage.name, [])
            if devices and all(
                    (storage.node, d) in quiet and (storage.node, d) != key
                    and MEDIA_RANK.get(layout.media.get(d, ""), 0) >= source_rank for d in devices):
                accepted.add(storage.key)
        return accepted

    @classmethod
    def _plan(cls, proxmox_api: ProxmoxApi, config: Config, key: DiskKey, culprit: Culprit,
              disks: dict[DiskKey, DiskItem], data: ProxLbData) -> ProxLbData.StorageAction:
        node = key[0]
        guest = next((g for g in data.guests.values() if g.id == culprit.guest_id), None)
        source = data.storages.get(f"{node}::{culprit.storage}")
        if guest is None or source is None or guest.node_current != node:
            raise Wait(f"guest {culprit.guest_id} or its storage is no longer on {node}")
        if guest.ignore:
            raise Blocked("protected", f"guest {guest.id} ({culprit.share:.0f}% of the load) is ignored by ProxLB", guest.id)
        if guest.lock:
            raise Blocked("locked", f"guest {guest.id} is locked ({guest.lock})", guest.id)
        if source.role == "excluded":
            raise Blocked("excluded", f"{source.key} is in storage_balancing.exclude_storages")
        volume = next((v for v in guest.volumes if v.key == culprit.volume), None)
        if volume is None or any(v.size <= 0 for v in guest.volumes):
            raise Blocked("unsure", f"the size of the disks of guest {guest.id} is not known", guest.id)

        accepted = cls._destinations(proxmox_api, config, key, disks, data.storages)
        reason = (f"{source.key} saturated for {config.storage_balancing.activity_window_minutes} min, "
                  f"{culprit.share:.0f}% of its load comes from this guest")
        for step in StorageBalancing._steps(config.storage_balancing):
            action = (
                StorageBalancing._try_disk_move(data, guest, volume, source, reason, lambda s: s.key in accepted)
                if step == "move_disk" else
                StorageBalancing._try_migrate(data, guest, source, reason, lambda s: s.key in accepted))
            if action is not None:
                return action
        raise Blocked("no_target", f"no quiet storage can take guest {guest.id} ({culprit.share:.0f}% of the load)", guest.id)

    @classmethod
    def _relieve(cls, proxmox_api: ProxmoxApi, config: Config, key: DiskKey, watch: Watch,
                 disks: dict[DiskKey, DiskItem], dry_run: bool) -> bool:
        node, _ = key
        before = watch.baseline
        if before is None:
            raise Wait("no I/O counters yet")
        tasks = cls._checked_tasks(proxmox_api, config)
        for task in tasks:
            heavy = task.type in MOVE_TASKS or (task.node == node and task.type in HEAVY_TASKS)
            if heavy and (task.end is None or task.end >= before.at):
                raise Wait(f"{task.type} on {task.node} distorts the measure")
        culprit = cls._culprit(proxmox_api, config, key, before)
        cls._check_guest(config, culprit, culprit.config, tasks)
        data = cls._collect(proxmox_api, config)
        action = cls._plan(proxmox_api, config, key, culprit, disks, data)

        if dry_run:
            watch.next_attempt = time.time() + RETRY_SECONDS
            logger.info(f"Storage activity: [dry-run] would move {action.guest} ({action.guest_id}) from "
                        f"{action.source_storage} to {action.target_node}::{action.target_storage}: {action.reason}.")
            return False

        # Last look right before the start: collecting the data took a while.
        cls._wait_turn(config)
        tasks = cls._checked_tasks(proxmox_api, config)
        try:
            current = dict(cls._guest_api(proxmox_api, node, culprit.type, culprit.guest_id).config.get())
        except Exception as exc:
            raise Wait(f"guest {culprit.guest_id} is no longer on {node}") from exc
        cls._check_guest(config, culprit, current, tasks)
        cls._execute(proxmox_api, config, data, action, culprit)
        return True

    @classmethod
    def _execute(cls, proxmox_api: ProxmoxApi, config: Config, data: ProxLbData,
                 action: ProxLbData.StorageAction, culprit: Culprit) -> None:
        hold = config.storage_balancing.activity_cooldown_hours * 3600
        details = {
            "vm": action.guest, "vmid": action.guest_id, "action": action.action, "source": action.source_storage,
            "target": f"{action.target_node}::{action.target_storage}", "share": round(culprit.share),
            "window_minutes": config.storage_balancing.activity_window_minutes,
        }
        move = f"{action.guest} ({action.guest_id}) from {action.source_storage} to {details['target']}"
        logger.warning(f"Storage activity: moving {move}: {action.reason}.")
        cls._event("started", f"Moving {move}: {action.reason}", **details)
        # Also after a failure: no second attempt on the same guest today.
        MoveHistory.hold(action.guest_id, time.time() + hold)
        try:
            if action.action == "migrate":
                Balancing.balance(proxmox_api, data, guest_names=[action.guest])
                # balance() also returns True when nothing was started.
                there = getattr(proxmox_api.nodes(action.target_node),
                                "qemu" if action.guest_type == GuestType.Vm else "lxc").get()
                moved = any(int(g["vmid"]) == action.guest_id for g in there)
                action.status = "done" if moved else "failed"
                action.error = "" if moved else "the guest is not on the target node, see the Proxmox task log"
            else:
                data.storage_actions = [action]
                StorageBalancing.execute_disk_moves(proxmox_api, data)
        except Exception as exc:
            action.status = "failed"
            action.error = clean_error(exc)
        finally:
            cls._last_action[action.node] = time.time()
            cls._watches = {}
            MoveHistory.hold(action.guest_id, time.time() + hold)
        if action.status == "done":
            logger.info(f"Storage activity: moved {move}.")
            cls._event("done", f"Moved {move}", **details)
        else:
            logger.critical(f"Storage activity: could not move {move}: {action.error}")
            cls._event("failed", f"Could not move {move}: {action.error}", error=action.error, **details)
