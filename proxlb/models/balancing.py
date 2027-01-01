"""
The Balancing class is responsible for processing workloads on Proxmox clusters.
It processes the previously generated data (held in proxlb_data) and moves guests
and other supported types across Proxmox clusters based on the defined values by an operator.
"""


__author__ = "Florian Paul Azim Hoberg <gyptazy>"
__copyright__ = "Copyright (C) 2025 Florian Paul Azim Hoberg (@gyptazy)"
__license__ = "GPL-3.0"


import proxmoxer
import re
import time
from proxlb.models.move_history import MoveHistory
from proxlb.models.storages import Storages
from proxlb.utils.helper import Helper, NodeUnavailableError
from proxlb.utils.logger import SystemdLogger
from proxlb.utils.proxmox_api import ProxmoxApi
from proxlb.utils.config_parser import Config
from proxlb.utils.proxlb_data import ProxLbData
from pydantic import BaseModel
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional, assert_never
from requests.exceptions import ConnectionError

if TYPE_CHECKING:
    from proxmoxer_types.v9.core import ProxmoxAPI
    TaskListEntry = ProxmoxAPI.Nodes.Node.Tasks._Get.TypedDict
    TaskStatus = ProxmoxAPI.Nodes.Node.Tasks.Upid.Status._Get.TypedDict

GuestType = Config.GuestType

logger = SystemdLogger()

# Cloud-init drive in a VM configuration, e.g. 'ide2: local:vm-101-cloudinit,media=cdrom'.
CLOUDINIT_DRIVE = re.compile(r"^(?:ide|sata|scsi)\d+: [^:,]+:(?:[^,]*/)?vm-\d+-cloudinit(?:\.\w+)?(?:,|$)")
CLOUDINIT_RESERVE = 1024 ** 3  # free space required for it (4 MiB), with a wide margin
# Storages able to hold a qcow2 image sent by a migration.
FILE_STORAGES = {"dir", "nfs", "cifs", "cephfs", "glusterfs", "btrfs"}


class InsufficientTargetStorageError(Exception):
    """
    Raised when the capacity guard finds no storage on the target node able to
    hold a guest's disk plus the configured safety margin. The migration of that
    guest is skipped for the current pass rather than being forced onto a storage
    that would overcommit and risk a disk-full / IO-error condition.
    """


class Balancing:
    """
    The balancing class is responsible for processing workloads on Proxmox clusters.
    The previously generated data (hold in proxlb_data) will processed and guests and
    other supported types will be moved across Proxmox clusters based on the defined
    values by an operator.

    Methods:
    balance(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData) -> bool:
        Runs the streaming migration queue: starts migrations up to the parallel job limit and
        immediately fills each free slot as a job completes, rather than waiting for an entire
        batch to finish. Returns True if all migrations completed successfully, False otherwise.

    _exec_rebalancing(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest_name: str) -> Optional[str]:
        Dispatches a single guest to the appropriate migration method based on its type.
        Returns the Proxmox job ID on success, None otherwise.

    _exec_rebalancing_vm(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest_name: str) -> Optional[str]:
        Executes the rebalancing of a virtual machine (VM) to a new node within the cluster.

    _exec_rebalancing_ct(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest_name: str) -> Optional[str]:
        Executes the rebalancing of a container (CT) to a new node within the cluster.

    _handle_job_status(proxmox_api: ProxmoxApi, job: RebalancingJob, jobs_to_wait: list, max_retries: int) -> bool:
        Checks a single in-flight job and removes it from jobs_to_wait when done.
        Returns True if the job entered an error state.

    _get_rebalancing_job_status(proxmox_api: ProxmoxApi, job: RebalancingJob) -> BalancingStatus:
        Returns the current BalancingStatus of a migration job.

    get_parallel_job_limit(proxlb_data_meta_balancing: ProxLbData.Meta.Balancing) -> int:
        Returns the maximum number of parallel migration jobs from the balancing config.
    """

    class BalancingStatus(Enum):
        """
        Represents the current status of an in-flight rebalancing operation.
        Used to update the streaming job queue after each status poll.
        """
        RUNNING = "running"
        FINISHED = "finished"
        FAILED = "failed"

    class RebalancingJob(BaseModel):
        """
        Holds tracking information for a single in-flight migration job.
        """
        name: str
        id: int
        current_node: str
        job_id: str
        retry_counter: int = 0
        resolved_job_id: Optional[str] = None
        hamigrate_starttime: Optional[int] = None

    @staticmethod
    def balance(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData,
                guest_names: Optional[list[str]] = None) -> bool:
        """
        Runs the streaming migration queue.

        Keeps up to parallel_job_limit migrations in flight at once and immediately
        submits the next guest as soon as a slot becomes free, rather than waiting
        for an entire chunk to finish. Before dispatching a guest that will actually
        be migrated, all cluster nodes are re-checked for availability so a node
        that disappeared mid-run aborts the run instead of migrating guests onto a
        stale target. Guests that would not be migrated anyway (already on their
        target node, ignored, or of a type excluded from balancing) skip this check.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            proxlb_data (ProxLbData): ProxLB load balancing data.
            guest_names (list, optional): Restrict the run to these guests (used to
                execute storage-driven migrations when resource balancing is off).

        Returns:
            bool: True if all migrations completed successfully, False otherwise.

        Raises:
            NodeUnavailableError: If a cluster node is no longer online.
        """
        logger.debug("Starting: balance.")
        parallel_job_limit = Balancing.get_parallel_job_limit(proxlb_data.meta.balancing)
        logger.debug(f"Balancing: parallel_job_limit resolved to {parallel_job_limit}.")

        # Reset in-flight storage reservations for this pass.
        proxlb_data.meta.balancing.storage_reservations = {}

        jobs_to_wait: list[Balancing.RebalancingJob] = []
        max_retries = proxlb_data.meta.balancing.max_job_validation
        error_occurred = False

        logger.debug("Starting: Balancing loop for guests.")
        for guest_name, guest_meta in proxlb_data.guests.items():
            if guest_names is not None and guest_name not in guest_names:
                continue
            while len(jobs_to_wait) >= parallel_job_limit:
                if Balancing._check_jobs_and_release(proxmox_api, proxlb_data, jobs_to_wait, max_retries):
                    error_occurred = True
                if len(jobs_to_wait) >= parallel_job_limit:
                    time.sleep(5)

            guest_will_move = (
                guest_meta.node_current != guest_meta.node_target
                and not guest_meta.ignore
                and guest_meta.type in proxlb_data.meta.balancing.balance_types)

            if guest_will_move and not Helper.check_nodes_available(proxmox_api, proxlb_data.nodes):
                logger.critical(
                    "Balancing: At least one cluster node is no longer online. "
                    "Aborting the current balancing run.")
                raise NodeUnavailableError(
                    "At least one cluster node became unavailable during balancing.")

            job_id = Balancing._exec_rebalancing(proxmox_api, proxlb_data, guest_name)
            logger.debug(f"Balancing: job_id for {guest_name}: {job_id!r}, jobs_to_wait len: {len(jobs_to_wait)}")
            if job_id is not None:
                jobs_to_wait.append(Balancing.RebalancingJob(
                    name=guest_name,
                    id=guest_meta.id,
                    current_node=guest_meta.node_current,
                    job_id=job_id,
                ))
                if guest_meta.move_reason in ("cpu", "cpu_room"):
                    MoveHistory.record_relief(guest_meta.id)

        while jobs_to_wait:
            if Balancing._check_jobs_and_release(proxmox_api, proxlb_data, jobs_to_wait, max_retries):
                error_occurred = True
            if jobs_to_wait:
                time.sleep(5)

        if error_occurred:
            logger.warning(
                "Balancing: Some migrations did not complete successfully. "
                "Please check the logs and Proxmox cluster manually.")
            logger.debug("Finished: balance.")
            return False

        logger.info("Finished: Balancing loop for guests. All guests processed and migrations completed.")
        return True

    @staticmethod
    def _exec_rebalancing(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest_name: str) -> Optional[str]:
        """
        Dispatches a single guest to the appropriate migration method based on its type.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            proxlb_data (ProxLbData): ProxLB load balancing data.
            guest_name (str): The name of the guest to be migrated.

        Returns:
            Optional[str]: The Proxmox job ID if a migration was started, None otherwise.
        """
        logger.debug("Starting: _exec_rebalancing.")
        guest_meta = proxlb_data.guests[guest_name]
        job_id = None

        logger.debug(f"Balancing: Processing guest {guest_name} for potential rebalancing.")

        if guest_meta.node_current != guest_meta.node_target:
            if not guest_meta.ignore:
                if guest_meta.type == GuestType.Vm:
                    if GuestType.Vm in proxlb_data.meta.balancing.balance_types:
                        logger.debug(f"Balancing: Balancing for guest {guest_name} of type VM started.")
                        job_id = Balancing._exec_rebalancing_vm(proxmox_api, proxlb_data, guest_name)
                    else:
                        logger.debug(
                            f"Balancing: Balancing for guest {guest_name} will not be performed. "
                            "Guest is of type VM which is not included in allowed balancing types.")

                elif guest_meta.type == GuestType.Ct:
                    if GuestType.Ct in proxlb_data.meta.balancing.balance_types:
                        logger.debug(f"Balancing: Balancing for guest {guest_name} of type CT started.")
                        job_id = Balancing._exec_rebalancing_ct(proxmox_api, proxlb_data, guest_name)
                    else:
                        logger.debug(
                            f"Balancing: Balancing for guest {guest_name} will not be performed. "
                            "Guest is of type CT which is not included in allowed balancing types.")

                else:
                    logger.critical(
                        f"Balancing: Got unexpected guest type: {guest_meta.type}. "
                        f"Cannot proceed guest: {guest_meta.name}.")
                    assert_never(guest_meta.type)
            else:
                logger.debug(f"Balancing: Guest {guest_name} is ignored and will not be rebalanced.")
        else:
            logger.debug(
                f"Balancing: Guest {guest_name} is already on the target node "
                f"{guest_meta.node_target} and will not be rebalanced.")

        logger.debug("Finished: _exec_rebalancing.")
        return job_id

    @staticmethod
    def _reserved_bytes(proxlb_data: ProxLbData, target_node: str, storage_id: str) -> int:
        """
        Sum the bytes reserved on a given (node, storage) by other migrations that
        are still in flight during the current balancing pass. Used by the
        capacity guard so that several concurrent migrations targeting the same
        node-local storage do not collectively overcommit it.

        Args:
            proxlb_data (ProxLbData): ProxLB load balancing data.
            target_node (str): The destination node.
            storage_id (str): The destination storage id.

        Returns:
            int: The number of bytes already reserved on that storage.
        """
        key = f"{target_node}::{storage_id}"
        reservations = proxlb_data.meta.balancing.storage_reservations
        return sum(size for (res_key, size) in reservations.values() if res_key == key)

    @staticmethod
    def _reserve_target_storage(proxlb_data: ProxLbData, guest_name: str,
                                target_node: str, storage_id: str, size_bytes: int) -> None:
        """
        Record an in-flight reservation of `size_bytes` on (target_node,
        storage_id) for `guest_name`, so concurrent migrations in the same pass
        account for space that is being consumed but not yet reflected in the
        storage's reported free space.

        Args:
            proxlb_data (ProxLbData): ProxLB load balancing data.
            guest_name (str): The migrating guest (reservation key).
            target_node (str): The destination node.
            storage_id (str): The destination storage id.
            size_bytes (int): The provisioned disk size being moved.
        """
        proxlb_data.meta.balancing.storage_reservations[guest_name] = (
            f"{target_node}::{storage_id}", size_bytes)

    @staticmethod
    def _release_target_storage(proxlb_data: ProxLbData, guest_name: str) -> None:
        """
        Release the in-flight storage reservation held for `guest_name` once its
        migration has finished (successfully or not) and the destination storage's
        reported free space reflects the change.

        Args:
            proxlb_data (ProxLbData): ProxLB load balancing data.
            guest_name (str): The guest whose reservation to release.
        """
        proxlb_data.meta.balancing.storage_reservations.pop(guest_name, None)

    @staticmethod
    def _storage_fits(storage: dict[str, Any], required_bytes: int, reserved_bytes: int,
                      balancing: "ProxLbData.Meta.Balancing") -> bool:
        """
        Decide whether a storage can hold an additional `required_bytes` while
        keeping the configured safety margin free, after subtracting space
        already reserved by in-flight migrations.

        The margin is max(min_free_percent of the storage total capacity,
        min_free_gib). When the storage does not report a total capacity, the
        currently available space is used as the basis for the percentage.

        Args:
            storage (dict): A storage entry from the Proxmox storage status API.
            required_bytes (int): Provisioned disk size of the guest to migrate.
            reserved_bytes (int): Bytes already reserved on this storage in-flight.
            balancing (ProxLbData.Meta.Balancing): Balancing configuration.

        Returns:
            bool: True if the storage can safely accept the guest.
        """
        avail = int(storage.get("avail") or 0)
        total = int(storage.get("total") or 0) or avail
        percent = float(getattr(balancing, "target_storage_min_free_percent", 10.0) or 0)
        floor_gib = int(getattr(balancing, "target_storage_min_free_gib", 0) or 0)
        margin = max(int(total * percent / 100), floor_gib * (1024 ** 3))
        effective_free = avail - reserved_bytes
        return (effective_free - required_bytes) >= margin

    @staticmethod
    def _resolve_target_storage(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData,
                                target_node: str, content: str,
                                required_bytes: int = 0,
                                preferred: Optional[str] = None) -> Optional[str]:
        """
        Resolves a storage on the target node for guests living on node-local
        (non-shared) storage, whose source storage id may not exist on the target.

        Resolution order:
            1. an explicit mapping from the config (balancing.target_storage_map);
            2. if balancing.target_storage_auto is enabled, the active and enabled
               storage on the target node that accepts the given content type and
               has enough free space (capacity guard) with the most headroom;
            3. otherwise None, keeping Proxmox' default behaviour (same storage id
               as the source), which is correct for shared-storage clusters.

        When `required_bytes` is provided and the capacity guard is enabled, every
        candidate (including an explicitly mapped one) must keep its safety margin
        free after accounting for the guest's disk and other in-flight migrations.
        If none qualifies, InsufficientTargetStorageError is raised so the caller
        skips the guest instead of overcommitting the storage.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            proxlb_data (ProxLbData): ProxLB load balancing data.
            target_node (str): The node the guest is being migrated to.
            content (str): The required storage content type ('images' for VMs,
                'rootdir' for CTs).
            required_bytes (int): Provisioned disk size of the guest. When 0 the
                capacity guard is skipped (size unknown).
            preferred (str, optional): Storage chosen by the storage balancer for
                this guest; handled like an explicit mapping entry.

        Returns:
            Optional[str]: The resolved target storage id, or None.

        Raises:
            InsufficientTargetStorageError: When the guard is active and no
                candidate storage can safely hold the guest.
        """
        balancing = proxlb_data.meta.balancing
        guard = required_bytes > 0 and bool(
            getattr(balancing, "target_storage_capacity_guard", True))

        storage_map = dict(balancing.target_storage_map or {})
        if preferred:
            storage_map[target_node] = preferred
        if target_node in storage_map:
            mapped = storage_map[target_node]
            if guard:
                try:
                    storages = proxmox_api.nodes(target_node).storage.get()
                except proxmoxer.core.ResourceException as proxmox_api_error:
                    logger.debug(
                        f"Balancing: could not verify mapped storage '{mapped}' on node "
                        f"{target_node}: {proxmox_api_error}; trusting the explicit mapping.")
                    return mapped
                entry = next(
                    (s for s in storages if s.get("storage") == mapped), None)
                if entry is not None:
                    reserved = Balancing._reserved_bytes(proxlb_data, target_node, mapped)
                    if not Balancing._storage_fits(entry, required_bytes, reserved, balancing):
                        raise InsufficientTargetStorageError(
                            f"mapped storage '{mapped}' on node {target_node} cannot hold "
                            f"{required_bytes // (1024 ** 3)} GiB plus margin "
                            f"(avail {int(entry.get('avail') or 0) // (1024 ** 3)} GiB, "
                            f"reserved {reserved // (1024 ** 3)} GiB).")
            return mapped

        if not balancing.target_storage_auto:
            return None

        try:
            storages = proxmox_api.nodes(target_node).storage.get()
        except proxmoxer.core.ResourceException as proxmox_api_error:
            logger.debug(
                f"Balancing: could not enumerate storages on node {target_node}: "
                f"{proxmox_api_error}")
            return None

        candidates = [
            storage for storage in storages
            if int(storage.get("active", 0)) == 1
            and int(storage.get("enabled", 1)) == 1
            and content in (storage.get("content") or "")
            and storage.get("avail") is not None
        ]
        if not candidates:
            logger.debug(
                f"Balancing: no active '{content}' storage found on node "
                f"{target_node}; keeping source storage id.")
            return None

        if guard:
            fitting = [
                storage for storage in candidates
                if Balancing._storage_fits(
                    storage, required_bytes,
                    Balancing._reserved_bytes(proxlb_data, target_node, storage["storage"]),
                    balancing)
            ]
            if not fitting:
                raise InsufficientTargetStorageError(
                    f"no '{content}' storage on node {target_node} can hold "
                    f"{required_bytes // (1024 ** 3)} GiB plus the configured margin "
                    f"(checked {len(candidates)} candidate(s)).")
            # Most headroom first, accounting for in-flight reservations.
            target_storage = max(
                fitting,
                key=lambda storage: int(storage.get("avail", 0)) - Balancing._reserved_bytes(
                    proxlb_data, target_node, storage["storage"]))
        else:
            target_storage = max(candidates, key=lambda storage: int(storage.get("avail", 0)))

        logger.debug(
            f"Balancing: selected target storage '{target_storage['storage']}' on node "
            f"{target_node} ({int(target_storage.get('avail', 0)) // (1024 ** 3)} GiB free).")
        return str(target_storage["storage"])

    @staticmethod
    def _cloudinit_option(proxmox_api: ProxmoxApi, storages: dict[str, ProxLbData.Storage],
                          guest: ProxLbData.Guest, default: Optional[str]) -> Optional[str]:
        """
        Target storage option of a VM migration with its cloud-init drive
        handled apart: Proxmox copies this small image (4 MiB) like a local
        disk, but refuses the whole migration when its storage does not exist on
        the target node, or cannot take its format (qcow2 to LVM).

        The drive goes to, in this order: the storage with the same name on the
        target node; the shared storage already holding the disks of the VM; any
        other storage of the target node able to take it.
        """
        try:
            config = proxmox_api.nodes(guest.node_current).qemu(guest.id).config.get()
        except Exception as exc:
            logger.warning(f"Balancing: could not read the configuration of {guest.name} ({exc}).")
            return default
        volid = next((raw.split(",")[0] for key, raw in (config if isinstance(config, dict) else {}).items()
                      if isinstance(raw, str) and CLOUDINIT_DRIVE.match(f"{key}: {raw}")), None)
        if volid is None:
            return default
        source = volid.split(":", 1)[0]
        key = Storages.volume_storage_key(storages, guest.node_current, source)
        if key is None or storages[key].shared or any(v.storage == source for v in guest.volumes):
            # Shared: stays there. Next to local disks: follows them.
            return default

        qcow2 = volid.endswith(".qcow2")
        usable = [s for s in storages.values()
                  if guest.node_target in (s.nodes if s.shared else [s.node]) and s.active and s.status != "inactive"
                  and s.role not in ("excluded", "drain") and "images" in s.content
                  and s.avail > CLOUDINIT_RESERVE and (not qcow2 or s.type in FILE_STORAGES)]
        own = {v.storage for v in guest.volumes}
        choice = (next((s for s in usable if s.name == source), None)
                  or next((s for s in usable if s.shared and s.name in own), None)
                  or next((s for s in usable if s.name == default), None)
                  or max((s for s in usable if not s.shared and not s.role), key=lambda s: s.avail, default=None))
        if choice is None:
            return default
        if choice.name == (default or source):
            return default
        return f"{default + ',' if default else ''}{source}:{choice.name}"

    @staticmethod
    def _migration_storage(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest: ProxLbData.Guest,
                           content: str) -> tuple[Optional[str], Optional[str], int]:
        """
        Target storage of a migration: (option for Proxmox, storage receiving the
        local disks, bytes it receives).

        Proxmox leaves the disks on a shared storage (NFS...) where they are and
        only copies the local ones: the shared disks need no room on the target,
        but their storage must be available there.

        Raises:
            InsufficientTargetStorageError: See _resolve_target_storage; also
                when a shared storage of the guest is missing on the target node.
        """
        required_bytes = int(guest.disk.total or 0)
        shared: set[str] = set()
        storages: dict[str, ProxLbData.Storage] = {}
        if guest.volumes:
            storages = proxlb_data.storages or Storages.get_storages(
                proxmox_api, [guest.node_current, guest.node_target], proxlb_data.meta.storage_balancing,
                with_forecast=False)
            for volume in guest.volumes:
                key = Storages.volume_storage_key(storages, guest.node_current, volume.storage)
                if key is None or not storages[key].shared:
                    continue
                if guest.node_target not in storages[key].nodes:
                    raise InsufficientTargetStorageError(
                        f"shared storage '{volume.storage}' is not available on node {guest.node_target}")
                shared.add(volume.storage)
        if shared:
            required_bytes = sum(v.size for v in guest.volumes if v.storage not in shared)
        target: Optional[str] = None
        try:
            target = Balancing._resolve_target_storage(
                proxmox_api, proxlb_data, guest.node_target, content, required_bytes, preferred=guest.target_storage)
        except InsufficientTargetStorageError:
            if not shared or required_bytes:
                raise
            # Nothing to copy, except perhaps the cloud-init drive.
        option = target
        if guest.volumes and guest.type == GuestType.Vm:
            option = Balancing._cloudinit_option(proxmox_api, storages, guest, target)
        return option, target, required_bytes

    @staticmethod
    def _exec_rebalancing_vm(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest_name: str) -> Optional[str]:
        """
        Executes the rebalancing of a virtual machine (VM) to a new node within the cluster.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            proxlb_data (ProxLbData): ProxLB load balancing data.
            guest_name (str): The name of the guest VM to be migrated.

        Returns:
            Optional[str]: The Proxmox job ID if the migration was started, None otherwise.
        """
        logger.debug("Starting: _exec_rebalancing_vm.")
        guest_id = proxlb_data.guests[guest_name].id
        guest_node_current = proxlb_data.guests[guest_name].node_current
        guest_node_target = proxlb_data.guests[guest_name].node_target
        job_id = None

        online_migration = 1 if proxlb_data.meta.balancing.live else 0
        with_local_disks = 1 if proxlb_data.meta.balancing.with_local_disks else 0

        migration_options = {
            'target': guest_node_target,
            'online': online_migration,
            'with-local-disks': with_local_disks,
        }

        # Conntrack state aware migrations are not supported in older
        # PVE versions, so we should not add it by default.
        if proxlb_data.meta.balancing.with_conntrack_state:
            migration_options['with-conntrack-state'] = 1

        # On node-local storage clusters the source storage id may not exist on
        # the target node. Remap to a suitable target storage when configured.
        # The capacity guard skips this guest if no target storage can safely
        # hold its disk, preventing disk-full / IO errors from overcommit.
        # Disks on a shared storage stay there.
        try:
            storage_option, target_storage, required_bytes = Balancing._migration_storage(
                proxmox_api, proxlb_data, proxlb_data.guests[guest_name], "images")
        except InsufficientTargetStorageError as storage_error:
            logger.warning(
                f"Balancing: Skipping migration of VM guest {guest_name} to "
                f"{guest_node_target}: {storage_error}")
            logger.debug("Finished: _exec_rebalancing_vm.")
            return None
        if storage_option:
            migration_options['targetstorage'] = storage_option

        try:
            logger.info(
                f"Balancing: Starting to migrate VM guest {guest_name} "
                f"from {guest_node_current} to {guest_node_target}.")
            job_id = proxmox_api.nodes(guest_node_current).qemu(guest_id).migrate().post(**migration_options)
            if job_id is not None and target_storage and required_bytes > 0:
                Balancing._reserve_target_storage(
                    proxlb_data, guest_name, guest_node_target, target_storage, required_bytes)
        except proxmoxer.core.ResourceException as proxmox_api_error:
            logger.critical(
                f"Balancing: Failed to migrate guest {guest_name} of type VM due to some Proxmox errors. "
                "Please check if resource is locked or similar.")
            logger.debug(
                f"Balancing: Failed to migrate guest {guest_name} of type VM due to "
                f"some Proxmox errors: {proxmox_api_error}")

        logger.debug("Finished: _exec_rebalancing_vm.")
        return job_id

    @staticmethod
    def _exec_rebalancing_ct(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData, guest_name: str) -> Optional[str]:
        """
        Executes the rebalancing of a container (CT) to a new node within the cluster.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            proxlb_data (ProxLbData): ProxLB load balancing data.
            guest_name (str): The name of the guest CT to be migrated.

        Returns:
            Optional[str]: The Proxmox job ID if the migration was started, None otherwise.
        """
        logger.debug("Starting: _exec_rebalancing_ct.")
        guest_id = proxlb_data.guests[guest_name].id
        guest_node_current = proxlb_data.guests[guest_name].node_current
        guest_node_target = proxlb_data.guests[guest_name].node_target
        job_id = None

        ct_migration_options = {
            'target': guest_node_target,
            'restart': 1,
        }

        # On node-local storage clusters the source storage id may not exist on
        # the target node. Remap to a suitable target storage when configured.
        # Note: LXC migration uses 'target-storage' (hyphenated) where QEMU uses
        # 'targetstorage'. The capacity guard skips this guest if no target
        # storage can safely hold its disk.
        # Disks on a shared storage stay there.
        try:
            storage_option, target_storage, required_bytes = Balancing._migration_storage(
                proxmox_api, proxlb_data, proxlb_data.guests[guest_name], "rootdir")
        except InsufficientTargetStorageError as storage_error:
            logger.warning(
                f"Balancing: Skipping migration of CT guest {guest_name} to "
                f"{guest_node_target}: {storage_error}")
            logger.debug("Finished: _exec_rebalancing_ct.")
            return None
        if storage_option:
            ct_migration_options['target-storage'] = storage_option

        try:
            logger.info(
                f"Balancing: Starting to migrate CT guest {guest_name} "
                f"from {guest_node_current} to {guest_node_target}.")
            job_id = proxmox_api.nodes(guest_node_current).lxc(guest_id).migrate().post(
                **ct_migration_options)
            if job_id is not None and target_storage and required_bytes > 0:
                Balancing._reserve_target_storage(
                    proxlb_data, guest_name, guest_node_target, target_storage, required_bytes)
        except proxmoxer.core.ResourceException as proxmox_api_error:
            logger.critical(
                f"Balancing: Failed to migrate guest {guest_name} of type CT due to some Proxmox errors. "
                "Please check if resource is locked or similar.")
            logger.debug(
                f"Balancing: Failed to migrate guest {guest_name} of type CT due to some Proxmox errors: "
                f"{proxmox_api_error}")

        logger.debug("Finished: _exec_rebalancing_ct.")
        return job_id

    @staticmethod
    def _check_jobs_and_release(proxmox_api: ProxmoxApi, proxlb_data: ProxLbData,
                                jobs_to_wait: list['Balancing.RebalancingJob'],
                                max_retries: int) -> bool:
        """
        Wraps _check_jobs_and_update and releases the in-flight storage
        reservation of every job that left the queue (finished, failed or timed
        out) during the check, so freed space becomes available to subsequent
        migrations in the same pass.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            proxlb_data (ProxLbData): ProxLB load balancing data.
            jobs_to_wait (list): The list of currently in-flight jobs (mutated in place).
            max_retries (int): Maximum number of status checks before timeout.

        Returns:
            bool: True if any job entered an error state, False otherwise.
        """
        before = {job.name for job in jobs_to_wait}
        error_occurred = Balancing._check_jobs_and_update(proxmox_api, jobs_to_wait, max_retries)
        for completed_name in before - {job.name for job in jobs_to_wait}:
            Balancing._release_target_storage(proxlb_data, completed_name)
        return error_occurred

    @staticmethod
    def _check_jobs_and_update(proxmox_api: ProxmoxApi, jobs_to_wait: list['Balancing.RebalancingJob'], max_retries: int) -> bool:
        """
        Checks the status of all in-flight jobs and updates the jobs_to_wait list accordingly.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            jobs_to_wait (list): The list of currently in-flight jobs (mutated in place).
            max_retries (int): Maximum number of status checks before the job is timed out.

        Returns:
            bool: True if any job entered an error state (FAILED or timed out), False otherwise.
        """
        error_occurred = False
        for job in list(jobs_to_wait):
            if Balancing._handle_job_status(proxmox_api, job, jobs_to_wait, max_retries):
                error_occurred = True
        return error_occurred

    @staticmethod
    def _handle_job_status(
            proxmox_api: ProxmoxApi,
            job: 'Balancing.RebalancingJob',
            jobs_to_wait: list['Balancing.RebalancingJob'],
            max_retries: int,
    ) -> bool:
        """
        Checks the current status of a single in-flight migration job and updates jobs_to_wait.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            job (RebalancingJob): The job whose status to check.
            jobs_to_wait (list): The list of currently in-flight jobs (mutated in place).
            max_retries (int): Maximum number of status checks before the job is timed out.

        Returns:
            bool: True if the job entered an error state (FAILED or timed out), False otherwise.
        """
        try:
            time.sleep(0.1)
            status = Balancing._get_rebalancing_job_status(proxmox_api, job)
        except ConnectionError as exc:
            logger.warning(str(exc))
            status = None
        if status == Balancing.BalancingStatus.FINISHED:
            jobs_to_wait.remove(job)
            return False
        if status == Balancing.BalancingStatus.FAILED:
            logger.critical(
                f"Balancing: Job ID {job.job_id} (guest: {job.name}) "
                "for migration went into an error! Please check manually.")
            MoveHistory.record_failure(job.id, job.current_node)
            jobs_to_wait.remove(job)
            return True
        # RUNNING
        job.retry_counter += 1
        if job.retry_counter >= max_retries:
            logger.warning(
                f"Balancing: Job ID {job.job_id} (guest: {job.name}) for migration "
                f"is still running. Retry counter: {job.retry_counter} exceeded.")
            jobs_to_wait.remove(job)
            return True
        return False

    @staticmethod
    def _get_rebalancing_job_status(
            proxmox_api: ProxmoxApi,
            job: 'Balancing.RebalancingJob',
    ) -> 'Balancing.BalancingStatus':
        """
        Returns the current BalancingStatus of a migration job by polling the Proxmox API.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            job (RebalancingJob): The job to poll.

        Returns:
            BalancingStatus: RUNNING, FINISHED, or FAILED.
        """
        logger.debug("Starting: _get_rebalancing_job_status.")

        if job.resolved_job_id is not None:
            task: 'TaskStatus' = proxmox_api.nodes(job.current_node).tasks(job.resolved_job_id).status().get()
            return Balancing._interpret_task_status(task, job.resolved_job_id, job.name)

        task = proxmox_api.nodes(job.current_node).tasks(job.job_id).status().get()

        if task["type"] != "hamigrate":
            logger.debug(
                f"Balancing: Job ID {job.job_id} (guest: {job.name}) is a standard migration job. "
                "Proceeding with status check.")
            return Balancing._interpret_task_status(task, job.job_id, job.name)

        if task["status"] == "running":
            logger.debug(
                f"Balancing: HA migration request {job.job_id} (guest: {job.name}) "
                "is still being processed by the HA manager...")
            return Balancing.BalancingStatus.RUNNING

        if task.get("exitstatus") != "OK":
            logger.critical(
                f"Balancing: HA migration request {job.job_id} (guest: {job.name}) "
                f"was rejected by the HA manager: {task.get('exitstatus')!r}. "
                "Please check manually.")
            return Balancing.BalancingStatus.FAILED

        if job.hamigrate_starttime is None:
            job.hamigrate_starttime = task["starttime"]

        qm_task = Balancing._find_qmigrate_task(proxmox_api, job)
        if qm_task is None:
            logger.debug(
                f"Balancing: HA migration request {job.job_id} (guest: {job.name}) "
                "was accepted but the underlying qmigrate task is not visible yet. Waiting...")
            return Balancing.BalancingStatus.RUNNING

        job.resolved_job_id = qm_task["upid"]
        logger.debug(
            f"Balancing: Resolved hamigrate {job.job_id} to qmigrate "
            f"{job.resolved_job_id} for guest {job.name}.")

        task = proxmox_api.nodes(job.current_node).tasks(job.resolved_job_id).status().get()
        return Balancing._interpret_task_status(task, job.resolved_job_id, job.name)

    @staticmethod
    def _find_qmigrate_task(
            proxmox_api: ProxmoxApi,
            job: 'Balancing.RebalancingJob',
    ) -> Optional['TaskListEntry']:
        """
        Looks up the qmigrate task spawned by the HA manager for this job's VM.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            job (RebalancingJob): The job whose qmigrate task to find.

        Returns:
            Optional[TaskListEntry]: The matching task entry (its ``upid`` field
            is pinned onto the job by the caller) or None if the qmigrate has not
            appeared yet.
        """
        vmid_str = str(job.id)
        starttime = job.hamigrate_starttime or 0

        qm_migrate_jobs: list['TaskListEntry'] = proxmox_api.nodes(job.current_node).tasks.get(
            typefilter="qmigrate",
            vmid=job.id,
            since=starttime,
            source="all",
            start=0,
            limit=10,
        )
        for candidate in qm_migrate_jobs:
            if candidate["id"] == vmid_str and candidate["starttime"] >= starttime:
                return candidate
        return None

    @staticmethod
    def _interpret_task_status(
            task: 'TaskStatus',
            job_id: str,
            guest_name: str,
    ) -> 'Balancing.BalancingStatus':
        if task["status"] == "running":
            logger.debug(f"Balancing: Job ID {job_id} (guest: {guest_name}) for migration is still running...")
            return Balancing.BalancingStatus.RUNNING

        if task.get("exitstatus") == "OK":
            logger.debug(f"Balancing: Job ID {job_id} (guest: {guest_name}) was successfully.")
            logger.debug("Finished: _get_rebalancing_job_status.")
            return Balancing.BalancingStatus.FINISHED

        logger.critical(
            f"Balancing: Job ID {job_id} (guest: {guest_name}) went into an error! "
            "Please check manually.")
        logger.debug("Finished: _get_rebalancing_job_status.")
        return Balancing.BalancingStatus.FAILED

    @staticmethod
    def get_parallel_job_limit(proxlb_data_meta_balancing: ProxLbData.Meta.Balancing) -> int:
        """
        Returns the maximum number of parallel migration jobs from the balancing config.

        Args:
            proxlb_data_meta_balancing (ProxLbData.Meta.Balancing): The balancing sub-config.

        Returns:
            int: The parallel job limit (always >= 1).
        """
        if not proxlb_data_meta_balancing.parallel:
            logger.debug("Balancing: Parallel balancing is disabled. Running sequentially.")
            return 1

        limit = proxlb_data_meta_balancing.parallel_jobs
        if limit < 1:
            logger.warning(
                "Balancing: Invalid parallel_jobs value. Parallel job limit must be at least 1. "
                "Defaulting to 1.")
            return 1

        logger.debug(f"Balancing: Parallel balancing is enabled. Running with {limit} parallel jobs.")
        return limit
