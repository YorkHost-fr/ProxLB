"""
The Nodes class retrieves all running nodes in a Proxmox cluster
and collects their resource metrics.

Methods:
    __init__:
        Initializes the Nodes class.

    get_nodes(proxmox_api: ProxmoxApi, proxlb_config: Dict[str, Any]) -> Dict[str, Any]:
        Gets metrics of all nodes in a Proxmox cluster.

    set_node_maintenance(proxlb_config: Dict[str, Any], node_name: str) -> Dict[str, Any]:
        Sets Proxmox nodes to a maintenance mode if required.

    set_node_ignore(proxlb_config: Dict[str, Any], node_name: str) -> Dict[str, Any]:
        Sets Proxmox nodes to be ignored if requested.
"""

__author__ = "Florian Paul Azim Hoberg <gyptazy>"
__copyright__ = "Copyright (C) 2025 Florian Paul Azim Hoberg (@gyptazy)"
__license__ = "GPL-3.0"


from typing import TYPE_CHECKING, Any, Dict, Literal, Optional
from proxlb.utils.config_parser import Config
from proxlb.utils.control import ControlState
from proxlb.utils.helper import Helper
from proxlb.utils.logger import SystemdLogger
from proxlb.utils.proxlb_data import ProxLbData
from proxlb.utils.proxmox_api import ProxmoxApi
from proxlb.utils.rrd import NodeRrdKey, RrdDatasets

if TYPE_CHECKING:
    from proxlb.utils.rrd import NodeRrdDatasets

BalancingResource = Config.Balancing.Resource

logger = SystemdLogger()


class Nodes:
    """
    The Nodes class retrieves all running nodes in a Proxmox cluster
    and collects their resource metrics.
    """
    # CPU model of each node (read once: it does not change while ProxLB runs).
    cpu_models: Dict[str, str] = {}
    # Minutes behind the 'recent' averages.
    RECENT_MINUTES = 10
    # CPU flags of each node, read together with the model.
    cpu_flags: Dict[str, frozenset[str]] = {}
    # Nodes managed by this instance so far (None before the first run).
    known_managed: Optional[set[str]] = None
    # Nodes already reported with an unknown CPU.
    reported_unknown: set[str] = set()

    @staticmethod
    def cpu_vendor_of(model: str) -> str:
        """'intel', 'amd' or '' from a CPU model string."""
        text = model.lower()
        if "intel" in text or "xeon" in text:
            return "intel"
        if "amd" in text or "ryzen" in text or "epyc" in text:
            return "amd"
        return ""

    @staticmethod
    def detect_cpu_vendors(proxmox_api: ProxmoxApi, proxlb_config: Config) -> dict[str, Any]:
        """
        proxmox_cluster.cpu_vendor: read the CPU model of the online nodes and
        ignore the ones of another vendor (or of an unknown one). A node that
        becomes managed is reported once (control endpoint event 'node').

        Returns:
            dict: cpu_vendor, managed nodes and other nodes with their CPU model.
        """
        cluster = proxlb_config.proxmox_cluster
        if cluster.cpu_vendor is None:
            cluster.set_auto_ignored(set())
            return {}
        online = [n["node"] for n in proxmox_api.nodes.get() if n.get("status") == "online"]
        missing = [n for n in online if not Nodes.cpu_models.get(n)]

        def model(node: str) -> str:
            try:
                cpuinfo = proxmox_api.nodes(node).status.get().get("cpuinfo", {})
                Nodes.cpu_flags[node] = frozenset(str(cpuinfo.get("flags") or "").split())
                return str(cpuinfo.get("model", ""))
            except Exception as exc:
                logger.warning(f"Node: could not read the CPU model of {node}: {exc}")
                return ""

        for node, cpu in zip(missing, Helper.parallel_map(model, missing, proxlb_config.proxmox_api.parallel_requests)):
            if cpu:
                Nodes.cpu_models[node] = cpu

        wanted = str(cluster.cpu_vendor)
        vendor = {n: Nodes.cpu_vendor_of(Nodes.cpu_models.get(n, "")) for n in online}
        others = {n for n in online if vendor[n] != wanted}
        cluster.set_auto_ignored(others)
        managed = {n for n in online if vendor[n] == wanted} - set(cluster.ignore_nodes)

        for node in sorted(n for n in online if not vendor[n] and n not in Nodes.reported_unknown):
            Nodes.reported_unknown.add(node)
            logger.warning(f"Node: {node} has an unknown CPU ({Nodes.cpu_models.get(node) or 'not readable'}): ignored.")
            ControlState.event("node", f"Node {node}: CPU model unknown ({Nodes.cpu_models.get(node) or 'not readable'}), "
                                       "not managed by any instance.", status="unknown_cpu", node=node)
        if Nodes.known_managed is not None:
            for node in sorted(managed - Nodes.known_managed):
                logger.info(f"Node: new {wanted} node {node} detected ({Nodes.cpu_models.get(node)}): now managed.")
                ControlState.event("node", f"New {wanted} node {node} detected ({Nodes.cpu_models.get(node)}): "
                                           "now managed by this instance.", status="new_node", node=node)
            Nodes.known_managed |= managed
        else:
            Nodes.known_managed = set(managed)
        return {
            "cpu_vendor": wanted,
            "managed": sorted(managed),
            "others": {n: Nodes.cpu_models.get(n, "") for n in sorted(others)},
        }

    @staticmethod
    def is_managed(proxlb_config: Config, node_name: str) -> bool:
        """Managed by this instance: not ignored and of the right CPU vendor
        (a node never seen by a run yet is not managed)."""
        cluster = proxlb_config.proxmox_cluster
        if node_name in cluster.ignored_nodes():
            return False
        if cluster.cpu_vendor is None:
            return True
        return Nodes.cpu_vendor_of(Nodes.cpu_models.get(node_name, "")) == str(cluster.cpu_vendor)

    def __init__(self) -> None:
        """
        Initializes the Nodes class with the provided ProxLB data.
        """

    @staticmethod
    def get_nodes(proxmox_api: ProxmoxApi, proxlb_config: Config) -> Dict[str, ProxLbData.Node]:
        """
        Get metrics of all nodes in a Proxmox cluster.

        This method retrieves metrics for all available nodes in the Proxmox cluster.
        It iterates over each node and collects resource metrics including CPU, memory, and disk usage.

        Args:
            proxmox_api (any): The Proxmox API client instance.
            proxmox_config (Dict[str, Any]): A dictionary containing the ProxLB configuration.
            nodes (Dict[str, Any]): A dictionary containing information about the nodes in the Proxmox cluster.

        Returns:
            Dict[str, Any]: A dictionary containing metrics and information for all running nodes.
        """
        logger.debug("Starting: get_nodes.")
        nodes: dict[str, ProxLbData.Node] = {}

        # Ignoring a node results into ignoring all placed guests on the ignored node!
        online_nodes = [
            node for node in proxmox_api.nodes.get()
            if node["status"] == "online" and not Nodes.set_node_ignore(proxlb_config, node["node"])
        ]

        # The HA status is cluster wide: fetch it once instead of once per node.
        try:
            ha_status: Optional[list[Any]] = list(proxmox_api.cluster.ha.status.current.get())
        except Exception as exc:
            logger.warning(f"Could not retrieve HA status: {exc}")
            ha_status = []

        # Per node: version + RRD (AVERAGE, MAX). Nodes are queried concurrently.
        def fetch(node_name: str) -> tuple[str, 'NodeRrdDatasets', frozenset[str]]:
            return (
                Nodes.get_node_pve_version(proxmox_api, node_name),
                Nodes.get_node_rrd_datasets(proxmox_api, node_name),
                Nodes.get_node_bridges(proxmox_api, node_name),
            )

        fetched = Helper.parallel_map(
            fetch, [node["node"] for node in online_nodes], proxlb_config.proxmox_api.parallel_requests)

        for node, (pve_version, node_rrd, bridges) in zip(online_nodes, fetched):
            # node["cpu"] is a utilization fraction (0.0–1.0) of the last few
            # seconds: a momentary dip or peak must not decide where guests go,
            # so the hourly average is used whenever the RRD history provides it.
            cpu_average = Nodes.get_node_average(node_rrd, "cpu")
            cpu_used = (node["cpu"] if cpu_average is None else cpu_average) * node["maxcpu"]
            cpu_free = node["maxcpu"] - cpu_used
            disk_free = node["maxdisk"] - node["disk"]
            disk_used = node["disk"]
            memory_used = node["mem"]
            memory_free = node["maxmem"] - node["mem"]

            # The ZFS ARC is reported as used memory by PVE, but ZFS frees it when the memory is needed
            if proxlb_config.balancing.ignore_zfs_arc:
                memory_zfs_arc = Nodes.get_node_zfs_arc_size(node_rrd, node["node"])
                memory_used = memory_used - memory_zfs_arc
                memory_free = memory_free + memory_zfs_arc

            nodes[node["node"]] = ProxLbData.Node(
                name=node["node"],
                pve_version=pve_version,
                pressure_hot=False,
                maintenance=False,
                cpu=ProxLbData.Node.Metric(
                    total=node["maxcpu"],
                    assigned=0,
                    used=cpu_used,
                    free=cpu_free,
                    assigned_percent=0,
                    free_percent=cpu_free / node["maxcpu"] * 100,
                    used_percent=cpu_used / node["maxcpu"] * 100,
                    pressure_some_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressurecpusome"),
                    pressure_full_percent=0.0,  # There is no pressure_full for nodes, only for guests
                    pressure_some_spikes_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressurecpusome", spikes=True),
                    pressure_full_spikes_percent=0.0,
                    pressure_hot=False,
                ),
                disk=ProxLbData.Node.Metric(
                    total=node["maxdisk"],
                    assigned=0,
                    used=node["disk"],
                    free=disk_free,
                    assigned_percent=0,
                    free_percent=disk_free / node["maxdisk"] * 100,
                    used_percent=disk_used / node["maxdisk"] * 100,
                    pressure_some_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressureiosome"),
                    pressure_full_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressureiofull"),
                    pressure_some_spikes_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressureiosome", spikes=True),
                    pressure_full_spikes_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressureiofull", spikes=True),
                    pressure_hot=False,
                ),
                memory=ProxLbData.Node.Metric(
                    total=Nodes.set_node_resource_reservation(node["node"], node["maxmem"], proxlb_config, BalancingResource.Memory),
                    assigned=0,
                    used=memory_used,
                    free=memory_free,
                    assigned_percent=0,
                    free_percent=memory_free / node["maxmem"] * 100,
                    used_percent=memory_used / node["maxmem"] * 100,
                    pressure_some_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressurememorysome"),
                    pressure_full_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressurememoryfull"),
                    pressure_some_spikes_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressurememorysome", spikes=True),
                    pressure_full_spikes_percent=Nodes.get_node_rrd_value(node_rrd, node["node"], "pressurememoryfull", spikes=True),
                    pressure_hot=False,
                ),
            )

            # Evaluate if node should be set to maintenance mode
            if Nodes.set_node_maintenance(proxmox_api, proxlb_config, node["node"], ha_status):
                nodes[node["node"]].maintenance = True
            # Decommissioning / exceptions: never a target any more.
            nodes[node["node"]].drain = node["node"] in proxlb_config.decommission.nodes
            nodes[node["node"]].no_target = node["node"] in proxlb_config.proxmox_cluster.no_target_nodes
            nodes[node["node"]].load_average = Nodes.get_node_average(node_rrd, "loadavg")
            cpu_recent = Nodes.get_node_average(node_rrd, "cpu", last=Nodes.RECENT_MINUTES)
            nodes[node["node"]].cpu_recent_percent = None if cpu_recent is None else cpu_recent * 100
            nodes[node["node"]].load_recent = Nodes.get_node_average(node_rrd, "loadavg", last=Nodes.RECENT_MINUTES)
            nodes[node["node"]].bridges = bridges
            nodes[node["node"]].cpu_flags = Nodes.cpu_flags.get(node["node"], frozenset())

        logger.debug(f"Node metrics collected: {nodes}")
        logger.debug("Finished: get_nodes.")
        return nodes

    @staticmethod
    def set_node_maintenance(proxmox_api: ProxmoxApi, proxlb_config: Config, node_name: str,
                             ha_status: Optional[list[Any]] = None) -> bool:
        """
        Set nodes to maintenance mode based on the provided configuration.

        This method updates the nodes dictionary to mark certain nodes as being in maintenance mode
        based on the configuration provided in proxlb_config.

        Args:
            proxmox_api (any): The Proxmox API client instance.
            proxlb_config (Dict[str, Any]): A dictionary containing the ProxLB configuration, including maintenance nodes.
            node_name: (str): The current node name within the outer iteration.
            ha_status (list, optional): Pre-fetched cluster HA status (fetched when omitted).

        Returns:
            Bool: Returns a bool if the provided node name is present in the maintenance section of the config file.
        """
        logger.debug("Starting: set_node_maintenance.")

        # Evaluate maintenance mode by config
        if node_name in proxlb_config.proxmox_cluster.maintenance_nodes:
            logger.info(f"Node: {node_name} has been set to maintenance mode (by ProxLB config).")
            return True
        else:
            logger.debug(f"Node: {node_name} is not in maintenance mode by ProxLB config.")

        # Evaluate maintenance mode by Proxmox HA
        if ha_status is None:
            ha_status = list(proxmox_api.cluster.ha.status.current.get())
        for ha_element in ha_status:
            if ha_element.get("status"):
                if "maintenance mode" in str(ha_element.get("status")):
                    if ha_element.get("node") == node_name:
                        logger.info(f"Node: {node_name} has been set to maintenance mode (by Proxmox HA API).")
                        return True
                    else:
                        logger.debug(f"Node: {node_name} is not in maintenance mode by Proxmox HA API.")

        logger.debug("Finished: set_node_maintenance.")
        return False

    @staticmethod
    def set_node_ignore(proxlb_config: Config, node_name: str) -> bool:
        """
        Set nodes to be ignored based on the provided configuration.

        This method updates the nodes dictionary to mark certain nodes as being ignored
        based on the configuration provided in proxlb_config.

        Args:
            proxlb_config (Dict[str, Any]): A dictionary containing the ProxLB configuration, including maintenance nodes.
            node_name: (str): The current node name within the outer iteration.

        Returns:
            Bool: Returns a bool if the provided node name is present in the ignore section of the config file.
        """
        logger.debug("Starting: set_node_ignore.")

        # FIXME: This method does not actually update anything

        if node_name in proxlb_config.proxmox_cluster.ignore_nodes:
            logger.info(f"Node: {node_name} has been set to be ignored. Not adding node!")
            return True
        if node_name in proxlb_config.proxmox_cluster.ignored_nodes():
            logger.debug(f"Node: {node_name} has another CPU vendor than {proxlb_config.proxmox_cluster.cpu_vendor}. Not adding node!")
            return True

        logger.debug("Finished: set_node_ignore.")
        return False

    @staticmethod
    def get_node_rrd_datasets(proxmox_api: ProxmoxApi, node_name: str) -> 'NodeRrdDatasets':
        """
        Fetches the RRD data for a node once, covering both the average and maximum
        (spike) consolidation functions.

        A single Proxmox RRD response already contains every metric (cpu, memory, disk
        usage as well as all of their pressure figures) for the requested timeframe.
        Fetching it once per consolidation function (AVERAGE/MAX) and deriving all
        individual values from it via get_node_rrd_value() avoids querying the same
        endpoint repeatedly (previously up to 12 times per node).

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            node_name (str): The name of the node.

        Returns:
            NodeRrdDatasets: The average and maximum RRD data entries for the node.
        """
        logger.debug("Starting: get_node_rrd_datasets.")

        try:
            logger.debug(f"Getting average RRD data from node: {node_name}.")
            rrd_average = proxmox_api.nodes(node_name).rrddata.get(timeframe="hour", cf="AVERAGE")
        except Exception:
            logger.error(f"Failed to retrieve AVERAGE RRD data for node: {node_name}. Using 0.0 as value.")
            rrd_average = []

        try:
            logger.debug(f"Getting spike RRD data from node: {node_name}.")
            rrd_max = proxmox_api.nodes(node_name).rrddata.get(timeframe="hour", cf="MAX")
        except Exception:
            logger.error(f"Failed to retrieve MAX RRD data for node: {node_name}. Using 0.0 as value.")
            rrd_max = []

        logger.debug("Finished: get_node_rrd_datasets.")
        return RrdDatasets(average=rrd_average, maximum=rrd_max)

    @staticmethod
    def get_node_rrd_value(rrd_datasets: 'NodeRrdDatasets', node_name: str, rrd_key: NodeRrdKey, spikes: bool = False) -> float:
        """
        Derives a single rrd data metric (CPU, memory, disk pressure) of a node from the
        datasets already fetched via get_node_rrd_datasets(). This performs no API call
        itself.

        Args:
            rrd_datasets (NodeRrdDatasets): The RRD entries fetched for both consolidation functions.
            node_name (str): The name of the node.
            rrd_key (NodeRrdKey): The rrd field to read.
            spikes (bool, optional): Whether to consider spikes in the calculation. Defaults to False.

        Returns:
            float: The calculated average usage value for the specified resource.
        """
        logger.debug("Starting: get_node_rrd_value.")
        node_data_rrd = rrd_datasets.maximum if spikes else rrd_datasets.average

        if not node_data_rrd:
            logger.debug("Finished: get_node_rrd_value.")
            return 0.0

        if spikes:
            # RRD data is collected every minute, so we look at the last 6 entries
            # and take the maximum value to represent the spike
            rrd_data_value = max(
                [row[rrd_key] for row in node_data_rrd if rrd_key in row and row[rrd_key] is not None][-6:],  # pyright: ignore[reportTypedDictNotRequiredAccess]
                default=0.0,
            )
        else:
            # Calculate the average value from the RRD data entries
            rrd_data_value = sum(entry[rrd_key] for entry in node_data_rrd if rrd_key in entry and entry[rrd_key] is not None) / len(node_data_rrd)  # pyright: ignore[reportTypedDictNotRequiredAccess]

        logger.debug(f"RRD data (spike: {spikes}) for {rrd_key} from node: {node_name}: {rrd_data_value}")
        logger.debug("Finished: get_node_rrd_value.")
        return rrd_data_value

    @staticmethod
    def get_node_average(rrd_datasets: 'NodeRrdDatasets', key: Literal["cpu", "loadavg"],
                         last: Optional[int] = None) -> Optional[float]:
        """
        Hourly average of the CPU usage (fraction 0.0-1.0) or of the load of a
        node, or average of its 'last' values (one per minute). None when the RRD
        history holds no value.
        """
        values = [float(entry[key]) for entry in rrd_datasets.average if entry.get(key) is not None]  # pyright: ignore[reportTypedDictNotRequiredAccess]
        if last is not None:
            values = values[-last:]
        return sum(values) / len(values) if values else None

    @staticmethod
    def get_node_bridges(proxmox_api: ProxmoxApi, node_name: str) -> frozenset[str]:
        """
        Network interfaces a guest can be plugged into on a node, empty when they
        cannot be read (the migrations are then not restricted).
        """
        try:
            return frozenset(str(entry["iface"]) for entry in proxmox_api.nodes(node_name).network.get() if entry.get("iface"))
        except Exception as exc:
            logger.warning(f"Node: could not read the network bridges of {node_name}: {exc}")
            return frozenset()

    @staticmethod
    def get_node_zfs_arc_size(rrd_datasets: 'NodeRrdDatasets', node_name: str) -> float:
        """
        Gets the ZFS ARC size of a node from the datasets already fetched via get_node_rrd_datasets(). This performs no API call itself.

        The ARC size is only part of the node rrd data on PVE >= 9. The rrd data does not provide live values, so the latest entry holding a value is used.

        Args:
            rrd_datasets (NodeRrdDatasets): The RRD entries fetched for both consolidation functions.
            node_name (str): The name of the node.

        Returns:
            float: The ZFS ARC size in bytes or 0.0 if the node does not provide it.
        """
        logger.debug("Starting: get_node_zfs_arc_size.")

        # The newest rrd entries are not always populated yet
        for entry in reversed(rrd_datasets.average):
            zfs_arc_size = entry.get("arcsize")
            if zfs_arc_size is not None:
                logger.debug(f"ZFS ARC size from node: {node_name}: {zfs_arc_size}")
                logger.debug("Finished: get_node_zfs_arc_size.")
                return zfs_arc_size

        logger.warning(f"No ZFS ARC size found in RRD data for node: {node_name} (requires PVE >= 9). Using 0.0 as value.")
        logger.debug("Finished: get_node_zfs_arc_size.")
        return 0.0

    @staticmethod
    def get_node_pve_version(proxmox_api: ProxmoxApi, node_name: str) -> str:
        """
        Return the Proxmox VE (PVE) version for a given node by querying the Proxmox API.

        This function calls proxmox_api.nodes(node_name).version.get() and extracts the
        'version' field from the returned mapping.

        Args:
            proxmox_api (ProxmoxApi): The Proxmox API client instance.
            node_name (str): The name of the node hosting the guest.

        Returns:
            str: The PVE version for the specified node.

        Raises:
        Exception: If the proxmox_api call fails, returns an unexpected structure, or the
                   'version' field is missing or is not a string. Callers should
                    handle or propagate exceptions as appropriate.
        """
        logger.debug("Starting: get_node_pve_version.")

        try:
            logger.debug(f"Trying to get PVE version for node: {node_name}.")
            version = proxmox_api.nodes(node_name).version.get()
        except Exception:
            logger.error(f"Failed to get PVE version for node: {node_name}.")
            raise

        logger.debug(f"Got version {version['version']} for node {node_name}.")
        logger.debug("Finished: get_node_pve_version.")
        ret = version["version"]
        # https://pve.proxmox.com/pve-docs-7/api-viewer/#/nodes/{node}/version
        # https://pve.proxmox.com/pve-docs-8/api-viewer/#/nodes/{node}/version
        # https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/version
        assert isinstance(ret, str), f"{ret} is not a str"
        return ret

    @staticmethod
    def set_node_resource_reservation(node_name: str, resource_value: int, proxlb_config: Config, resource_type: BalancingResource) -> int:
        """
        Check if there is a configured resource reservation for the current node and apply it as needed.
        Checks for a node specific config first, then if there is any configured default and if neither then nothing is reserved.
        Reservations are applied by directly modifying the resource value.

        Args:
            node_name (str):                    The name of the node.
            resource_value (int):               The total resource value in bytes.
            proxlb_config (Dict[str, Any]):     A dictionary containing the ProxLB configuration.
            resource_type (str):                The type of resource ('memory', 'disk', etc.).

        Returns:
            int:                                The resource value after applying any configured reservations.
        """
        logger.debug("Starting: apply_resource_reservation")

        if reserve_cfg := proxlb_config.balancing.node_resource_reserve:
            node_resource_reservation = reserve_cfg.get(node_name, {}).get(resource_type, 0)
            default_resource_reservation = reserve_cfg.get("defaults", {}).get(resource_type, 0)
        else:
            node_resource_reservation = 0
            default_resource_reservation = 0

        # Apply node specific reservation if set
        if node_resource_reservation > 0:
            if resource_value < (node_resource_reservation * 1024 ** 3):
                logger.critical(f"Configured resource reservation for node {node_name} of type {resource_type} with {node_resource_reservation} GB is higher than available resource value {resource_value / (1024 ** 3):.2f} GB. Not applying...")
                return resource_value
            else:
                logger.debug(f"Applying node specific reservation for {node_name} of type {resource_type} with {node_resource_reservation} GB.")
                resource_value_new = resource_value - (node_resource_reservation * 1024 ** 3)
                logger.debug(f'Switched resource value for node {node_name} of type {resource_type} from {resource_value / (1024 ** 3):.2f} GB to {resource_value_new / (1024 ** 3):.2f} GB after applying reservation.')
                logger.debug(f"Before: {resource_value} | After: {resource_value_new}")
                return resource_value_new

        # Apply default reservation if set and no node specific reservation has been performed
        elif default_resource_reservation > 0:
            if resource_value < (default_resource_reservation * 1024 ** 3):
                logger.critical(f"Configured default reservation for node {node_name} of type {resource_type} with {default_resource_reservation} GB is higher than available resource value {resource_value / (1024 ** 3):.2f} GB. Not applying...")
                return resource_value
            else:
                logger.debug(f"Applying default reservation for {node_name} of type {resource_type} with {default_resource_reservation} GB.")
                resource_value_new = resource_value - (default_resource_reservation * 1024 ** 3)
                logger.debug(f'Switched resource value for node {node_name} of type {resource_type} from {resource_value / (1024 ** 3):.2f} GB to {resource_value_new / (1024 ** 3):.2f} GB after applying reservation.')
                logger.debug(f"Before: {resource_value} | After: {resource_value_new}")
                return resource_value_new

        else:
            logger.debug(f"No default or node specific resource reservation for node {node_name} found. Skipping...")
            logger.debug("Finished: apply_resource_reservation")
            return resource_value
