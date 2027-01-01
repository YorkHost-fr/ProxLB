"""
Migration of guests with disks on a shared storage: these disks stay in place.
"""

__license__ = "GPL-3.0"

from typing import Any, Optional
from unittest.mock import MagicMock

from proxlb.models.balancing import Balancing
from proxlb.models.calculations import Calculations
from proxlb.models.storage_balancing import StorageBalancing
from proxlb.utils.config_parser import Config
from tests.test_storage_balancing import GIB, _data, _storage, _vm

GuestType = Config.GuestType


def _migrate(volumes: list[tuple[str, str, float]], guest_type: GuestType = GuestType.Vm,
             nfs_nodes: Optional[list[str]] = None, ssd_gib: float = 2000, known: bool = True,
             cloudinit: Optional[str] = None, target_local: str = "") -> Optional[dict[str, Any]]:
    """Options given to Proxmox for the migration of a guest from pve1 to pve2 (None: not started)."""
    guest = _vm("web", "pve1", volumes, guest_type=guest_type)
    guest.node_target = "pve2"
    guest.disk.total = int(sum(size for _, _, size in volumes) * GIB)
    nfs = _storage("shared::nfs", 1000, 990, shared=True, type_="nfs")
    nfs.nodes = nfs_nodes or nfs.nodes
    storages = [nfs, _storage("pve1::local", 1000, 100), _storage("pve2::ssd", ssd_gib, 10)]
    if target_local:
        storages.append(_storage("pve2::local", 100, 10, type_=target_local))
    data = _data(storages, [guest])
    data.meta.balancing.target_storage_auto = True
    api = MagicMock()
    nodes = {n: MagicMock() for n in ("pve1", "pve2")}
    for name, node in nodes.items():
        node.storage.get.return_value = [
            {"storage": s.name, "type": s.type, "shared": int(s.shared), "active": 1, "content": "images,rootdir",
             "total": s.total, "used": s.used, "avail": s.avail} for s in storages if name in s.nodes]
    api.nodes.side_effect = lambda n: nodes[n]
    kind = nodes["pve1"].qemu if guest_type == GuestType.Vm else nodes["pve1"].lxc
    config = {v.key: f"{v.volid},size=10G" for v in guest.volumes}
    if cloudinit:
        config["ide2"] = f"{cloudinit},media=cdrom,size=4M"
    kind.return_value.config.get.return_value = config
    if not known:
        data.storages = {}
    Balancing._exec_rebalancing(api, data, "web")
    post = kind.return_value.migrate.return_value.post
    return dict(post.call_args.kwargs) if post.called else None


def test_shared_disks_need_no_room_on_the_target() -> None:
    for known in (True, False):
        for guest_type, disk in ((GuestType.Vm, "scsi0"), (GuestType.Ct, "rootfs")):
            # 500 GiB on the NFS, 20 GiB free at most on the target node.
            options = _migrate([(disk, "nfs", 500)], guest_type=guest_type, ssd_gib=30, known=known)
            assert options is not None and options["target"] == "pve2"


def test_local_disks_still_need_room() -> None:
    assert _migrate([("scsi0", "nfs", 500), ("scsi1", "local", 100)]) is not None
    assert _migrate([("scsi0", "nfs", 500), ("scsi1", "local", 100)], ssd_gib=30) is None
    assert _migrate([("scsi1", "local", 100)], ssd_gib=30) is None


def test_node_without_the_nfs_is_not_a_target() -> None:
    assert _migrate([("scsi0", "nfs", 50)], nfs_nodes=["pve1"]) is None
    guest = _vm("web", "pve1", [("scsi0", "nfs", 50)])
    nfs = _storage("shared::nfs", 1000, 100, shared=True, type_="nfs")
    data = _data([nfs], [guest])
    assert Calculations.cpu_refusal(data, "web", "pve2") is None
    nfs.nodes = ["pve1"]
    assert "nfs" in str(Calculations.cpu_refusal(data, "web", "pve2", ignore_ceiling=True))


def test_disks_leave_the_nfs_only_when_it_is_full() -> None:
    def planned(used: float) -> list[str]:
        nfs = _storage("shared::nfs", 1000, used, shared=True, type_="nfs", growth_gib_day=20)
        data = _data([nfs, _storage("pve1::local", 1000, 100)], [_vm("web", "pve1", [("scsi0", "nfs", 200)])])
        assert nfs.status == ("critical" if used > 900 else "forecast")
        return [a.action for a in StorageBalancing.plan(data)]
    assert planned(800) == []
    assert planned(960) == ["move_disk"]


def test_local_cloudinit_keeps_its_storage() -> None:
    for known in (True, False):
        options = _migrate([("scsi0", "nfs", 50)], cloudinit="local:100/vm-100-cloudinit.qcow2", target_local="dir", known=known)
        assert options is not None and options["targetstorage"] == "ssd,local:local"
        assert options["with-local-disks"] == 1


def test_local_cloudinit_joins_the_vm_on_the_nfs() -> None:
    # No 'local' on the target node, or one that cannot take a qcow2 image.
    for target_local in ("", "lvmthin"):
        options = _migrate([("scsi0", "nfs", 50)], cloudinit="local:100/vm-100-cloudinit.qcow2", target_local=target_local)
        assert options is not None and options["targetstorage"] == "ssd,local:nfs"


def test_cloudinit_apart_from_local_disks() -> None:
    options = _migrate([("scsi0", "other", 50)], cloudinit="local:100/vm-100-cloudinit.qcow2", target_local="dir")
    assert options is not None and options["targetstorage"] == "ssd,local:local"


def test_cloudinit_next_to_its_disks_or_shared_changes_nothing() -> None:
    for disk, drive in (("local", "local:vm-100-cloudinit"), ("nfs", "nfs:100/vm-100-cloudinit.qcow2"),
                        ("nfs", "local:iso/debian.iso"), ("nfs", None)):
        options = _migrate([("scsi0", disk, 50)], cloudinit=drive)
        assert options is not None and options["targetstorage"] == "ssd"


def test_cloudinit_without_a_possible_storage_changes_nothing() -> None:
    options = _migrate([("scsi0", "other", 5)], cloudinit="local:100/vm-100-cloudinit.qcow2", nfs_nodes=["pve1"])
    assert options is not None and options["targetstorage"] == "ssd"
