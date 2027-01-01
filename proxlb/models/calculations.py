"""
The Calculations class is responsible for handling the balancing of virtual machines (VMs)
and containers (CTs) across all available nodes in a Proxmox cluster. It provides methods
to calculate the optimal distribution of VMs and CTs based on the provided data.
"""


__author__ = "Florian Paul Azim Hoberg <gyptazy>"
__copyright__ = "Copyright (C) 2025 Florian Paul Azim Hoberg (@gyptazy)"
__license__ = "GPL-3.0"


import sys
from typing import Optional, assert_never
from proxlb.models.cpu_compat import CpuCompat
from proxlb.models.move_history import MoveHistory
from proxlb.utils.logger import SystemdLogger
from proxlb.utils.proxlb_data import ProxLbData
from proxlb.utils.config_parser import Config

BalancingResource = Config.Balancing.Resource
BalancingMode = Config.Balancing.Mode

logger = SystemdLogger()


class Calculations:
    """
    The calculation class is responsible for handling the balancing of virtual machines (VMs)
    and containers (CTs) across all available nodes in a Proxmox cluster. It provides methods
    to calculate the optimal distribution of VMs and CTs based on the provided data.

    Methods:
    __init__(proxlb_data: Dict[str, Any]):
        Initializes the Calculation class with the provided ProxLB data.

    set_node_assignments(proxlb_data: Dict[str, Any]) -> Dict[str, Any]:
        Sets the assigned resources of the nodes based on the current assigned
        guest resources by their created groups as an initial base.

    get_balanciness(proxlb_data: Dict[str, Any]) -> Dict[str, Any]:
        Gets the balanciness for further actions where the highest and lowest
        usage or assignments of Proxmox nodes are compared.

    get_most_free_node(proxlb_data: Dict[str, Any], return_node: bool = False) -> Dict[str, Any]:
        Gets the name of the Proxmox node in the cluster with the most free resources based on
        the user-defined method (e.g., memory) and mode (e.g., used).

    relocate_guests_on_maintenance_nodes(proxlb_data: Dict[str, Any]):
        Relocates guests that are currently on nodes marked for maintenance to
        nodes with the most available resources.

    relocate_guests(proxlb_data: Dict[str, Any]):
        Relocates guests within the provided data structure to ensure affinity groups are
        placed on nodes with the most free resources.

    val_anti_affinity(proxlb_data: Dict[str, Any], guest_name: str):
        Validates and assigns nodes to guests based on anti-affinity rules.

    update_node_resources(proxlb_data):
        Updates the resource allocation and usage statistics for nodes when a guest
        is moved from one node to another.
    """

    def __init__(self, proxlb_data: ProxLbData):
        """
        Initializes the Calculation class with the provided ProxLB data.

        Args:
            proxlb_data (Dict[str, Any]): The data required for balancing VMs and CTs.
        """

    @staticmethod
    def set_node_assignments(proxlb_data: ProxLbData) -> None:
        """
        Set the assigned resources of the nodes based on the current assigned
        guest resources by their created groups as an initial base.

        Args:
            proxlb_data (Dict[str, Any]): The data holding all current statistics.

        Returns:
            Dict[str, Any]: Updated ProxLB data of nodes section with updated node assigned values.
        """
        logger.debug("Starting: set_node_assignments.")
        for group_name, group_meta in proxlb_data.groups.affinity.items():

            for guest_name in group_meta.guests:
                guest_node_current = proxlb_data.guests[guest_name].node_current
                # Update resource assignments
                # Update assigned values for the current node
                logger.debug(f"set_node_assignment of guest {guest_name} on node {guest_node_current} with cpu_total: {proxlb_data.guests[guest_name].cpu.total}, memory_total: {proxlb_data.guests[guest_name].memory.total}, disk_total: {proxlb_data.guests[guest_name].disk.total}.")
                proxlb_data.nodes[guest_node_current].cpu.assigned += proxlb_data.guests[guest_name].cpu.total
                proxlb_data.nodes[guest_node_current].memory.assigned += proxlb_data.guests[guest_name].memory.total
                proxlb_data.nodes[guest_node_current].disk.assigned += proxlb_data.guests[guest_name].disk.total
                # Update assigned percentage values for the current node
                proxlb_data.nodes[guest_node_current].cpu.assigned_percent = proxlb_data.nodes[guest_node_current].cpu.assigned / proxlb_data.nodes[guest_node_current].cpu.total * 100
                proxlb_data.nodes[guest_node_current].memory.assigned_percent = proxlb_data.nodes[guest_node_current].memory.assigned / proxlb_data.nodes[guest_node_current].memory.total * 100
                proxlb_data.nodes[guest_node_current].disk.assigned_percent = proxlb_data.nodes[guest_node_current].disk.assigned / proxlb_data.nodes[guest_node_current].disk.total * 100

        logger.debug("Finished: set_node_assignments.")

    @staticmethod
    def set_node_hot(proxlb_data: ProxLbData) -> ProxLbData:
        """
        Evaluates node 'full' pressure metrics for memory, cpu, and io
        against defined thresholds and sets <metric>_pressure_hot = True
        when a node is considered HOT.

        Returns the modified proxlb_data dict.
        """
        logger.debug("Starting: set_node_hot.")
        thresholds = proxlb_data.meta.balancing.psi.nodes if proxlb_data.meta.balancing.psi else {}
        nodes = proxlb_data.nodes

        for node_name, node in nodes.items():

            if node.maintenance:
                continue

            # PSI metrics are only availavble on Proxmox VE 9.0 and higher.
            if proxlb_data.meta.balancing.mode == BalancingMode.Psi:

                if tuple(map(int, proxlb_data.nodes[node.name].pve_version.split('.'))) < tuple(map(int, "9.0".split('.'))):
                    logger.critical(f"Proxmox node {node.name} runs Proxmox VE version {proxlb_data.nodes[node.name].pve_version}."
                                    " PSI metrics require Proxmox VE 9.0 or higher. Balancing deactivated!")

            for metric, threshold in thresholds.items():
                pressure_full = node.metric(metric).pressure_full_percent
                pressure_some = node.metric(metric).pressure_some_percent
                pressure_spikes = node.metric(metric).pressure_full_spikes_percent
                is_hot = (pressure_full >= threshold.pressure_full and pressure_some >= threshold.pressure_some) or (pressure_spikes >= threshold.pressure_spikes)

                if is_hot:
                    logger.debug(f"Set node {node.name} as hot based on {metric} pressure metrics.")
                    proxlb_data.nodes[node.name].metric(metric).pressure_hot = True
                    proxlb_data.nodes[node.name].pressure_hot = True
                else:
                    logger.debug(f"Node {node.name} is not hot based on {metric} pressure metrics.")

        logger.debug("Finished: set_node_hot.")
        return proxlb_data

    @staticmethod
    def set_guest_hot(proxlb_data: ProxLbData) -> ProxLbData:
        """
        Evaluates guest 'full' pressure metrics for memory, cpu, and io
        against defined thresholds and sets <metric>_pressure_hot = True
        when a guest is considered HOT.

        Returns the modified proxlb_data dict.
        """
        logger.debug("Starting: set_guest_hot.")
        thresholds = proxlb_data.meta.balancing.psi.guests if proxlb_data.meta.balancing.psi else {}
        guests = proxlb_data.guests

        for guest_name, guest in guests.items():
            if guest.ignore:
                continue

            for metric, threshold in thresholds.items():
                pressure_full: float = guest.metric(metric).pressure_full_percent
                pressure_some: float = guest.metric(metric).pressure_some_percent
                pressure_spikes: float = guest.metric(metric).pressure_full_spikes_percent
                is_hot = (pressure_full >= threshold.pressure_full and pressure_some >= threshold.pressure_some) or (pressure_spikes >= threshold.pressure_spikes)

                if is_hot:
                    logger.debug(f"Set guest {guest.name} as hot based on {metric} pressure metrics.")
                    proxlb_data.guests[guest.name].metric(metric).pressure_hot = True
                    proxlb_data.guests[guest.name].pressure_hot = True
                else:
                    logger.debug(f"guest {guest.name} is not hot based on {metric} pressure metrics.")

        logger.debug("Finished: set_guest_hot.")
        return proxlb_data

    @staticmethod
    def get_balanciness(proxlb_data: ProxLbData) -> Optional[ProxLbData]:
        """
        Get the blanaciness for further actions where the highest and lowest
        usage or assignments of Proxmox nodes are compared. Based on the users
        provided balanciness delta the balancing will be performed.

        Args:
            proxlb_data (Dict[str, Any]): The data holding all content of all objects.
        Returns:
            Dict[str, Any]: Updated meta data section of the balanciness action defined
                  as a bool.
        """
        logger.debug("Starting: get_balanciness.")
        proxlb_data.meta.balancing.balance = False

        if proxlb_data.groups:
            method = proxlb_data.meta.balancing.method
            mode = proxlb_data.meta.balancing.mode
            balanciness = proxlb_data.meta.balancing.balanciness

            if mode == BalancingMode.Assigned:
                method_value = [node_meta.metric(method).assigned_percent for node_meta in proxlb_data.nodes.values()]

                if threshold := proxlb_data.meta.balancing.threshold(method):
                    highest_usage_node = max(proxlb_data.nodes.values(), key=lambda x: x.metric(method).assigned_percent)
                    highest_node_value = highest_usage_node.metric(method).assigned_percent

                    if highest_node_value >= threshold:
                        logger.debug(f"Guest balancing is required. Highest {method} usage node {highest_usage_node.name} is above the defined threshold of {threshold}% with a value of {highest_node_value}%.")
                        proxlb_data.meta.balancing.balance = True
                    else:
                        logger.debug(f"Guest balancing is ok. Highest {method} usage node {highest_usage_node.name} is below the defined threshold of {threshold}% with a value of {highest_node_value}%.")
                        proxlb_data.meta.balancing.balance = False

                else:
                    logger.debug(f"No {method} threshold defined for balancing. Skipping threshold check.")

            elif mode == BalancingMode.Used:
                method_value = [node_meta.metric(method).used_percent for node_meta in proxlb_data.nodes.values()]

                if threshold := proxlb_data.meta.balancing.threshold(method):
                    highest_usage_node = max(proxlb_data.nodes.values(), key=lambda x: x.metric(method).used_percent)
                    highest_node_value = highest_usage_node.metric(method).used_percent

                    if highest_node_value >= threshold:
                        logger.debug(f"Guest balancing is required. Highest {method} usage node {highest_usage_node.name} is above the defined threshold of {threshold}% with a value of {highest_node_value}%.")
                        proxlb_data.meta.balancing.balance = True
                    else:
                        logger.debug(f"Guest balancing is ok. Highest {method} usage node {highest_usage_node.name} is below the defined threshold of {threshold}% with a value of {highest_node_value}%.")
                        proxlb_data.meta.balancing.balance = False

                else:
                    logger.debug(f"No {method} threshold defined for balancing. Skipping threshold check.")

            elif mode == BalancingMode.Psi:
                method_value = [node_meta.metric(method).pressure_full_spikes_percent for node_meta in proxlb_data.nodes.values()]
                any_node_hot = any(node.metric(method).pressure_hot for node in proxlb_data.nodes.values())
                any_guest_hot = any(node.metric(method).pressure_hot for node in proxlb_data.guests.values())

                if any_node_hot:
                    logger.debug(f"Guest balancing is required. A node is marked as HOT based on {method} pressure metrics.")
                    proxlb_data.meta.balancing.balance = True
                else:
                    logger.debug(f"Guest balancing is ok. No node is marked as HOT based on {method} pressure metrics.")

                if any_guest_hot:
                    logger.debug(f"Guest balancing is required. A guest is marked as HOT based on {method} pressure metrics.")
                    proxlb_data.meta.balancing.balance = True
                else:
                    logger.debug(f"Guest balancing is ok. No guest is marked as HOT based on {method} pressure metrics.")

                return proxlb_data

            else:
                logger.critical(f"Unknown balancing mode: {mode} provided. Cannot get balanciness.")
                sys.exit(1)

            method_value_highest = max(method_value)
            # Only nodes that may receive guests count as the low end: an empty
            # node being decommissioned (or excluded as a target) must not keep
            # the cluster "unbalanced" forever.
            receiving = [n for n in proxlb_data.nodes.values() if n.accepts_guests()]
            if receiving and len(receiving) < len(proxlb_data.nodes):
                if mode == BalancingMode.Assigned:
                    method_value = [n.metric(method).assigned_percent for n in receiving]
                else:
                    method_value = [n.metric(method).used_percent for n in receiving]
            method_value_lowest = min(method_value)

            if method_value_highest - method_value_lowest > balanciness:
                proxlb_data.meta.balancing.balance = True
                logger.debug(f"Guest balancing is required. Highest value: {method_value_highest}, lowest value: {method_value_lowest} balanced by {method} and {mode}.")
            else:
                logger.debug(f"Guest balancing is ok. Highest value: {method_value_highest}, lowest value: {method_value_lowest} balanced by {method} and {mode}.")

        else:
            logger.warning("No guests for balancing found.")

        logger.debug("Finished: get_balanciness.")
        return None

    @staticmethod
    def get_most_free_node(proxlb_data: ProxLbData, return_node: bool = False, guest_node_relation_list: Optional[list[str]] = None,
                           ignore_inflow: bool = False, guest_name: Optional[str] = None) -> Optional[ProxLbData.Node]:
        """
        Get the name of the Proxmox node in the cluster with the most free resources based on
        the user defined method (e.g.: memory) and mode (e.g.: used).

        Args:
            proxlb_data (Dict[str, Any]): The data holding all content of all objects.
            return_node (bool): The indicator to simply return the best node for further
                                assignments.
            guest_node_relation_list (list): A list of nodes that have a tag on the given
                                             guest relationship for pinning.
            ignore_inflow (bool): Maintenance evacuation: neither max_node_inflow nor
                                  cpu_target_max_percent restrict the targets.
            guest_name (str): The guest to place: nodes that cannot run it (CPU
                              instructions) or whose CPU it would overload are skipped.

        Returns:
            Dict[str, Any]: Updated meta data section of the node with the most free resources that should
                  be used for the next balancing action.
        """
        logger.debug("Starting: get_most_free_node.")
        proxlb_data.meta.balancing.balance_next_node = None

        # Filter and include nodes that given by a relationship between guest and node. This is only
        # used if the guest has a relationship to a node defined by "pin" tags.
        if guest_node_relation_list:
            filtered_nodes = [
                node
                for node in proxlb_data.nodes.values()
                if node.name in guest_node_relation_list and node.accepts_guests()
            ]
        else:
            # Filter and exclude nodes only that are in maintenance mode
            filtered_nodes = [
                node for node in proxlb_data.nodes.values() if node.accepts_guests()
            ]

        # max_node_inflow: a node that already receives that many guests in this
        # run is not a target any more (maintenance evacuations ignore it).
        inflow_limit = proxlb_data.meta.balancing.max_node_inflow
        if inflow_limit and not ignore_inflow and filtered_nodes:
            inflow = proxlb_data.meta.balancing.node_inflow
            open_nodes = [node for node in filtered_nodes if inflow.get(node.name, 0) < inflow_limit]
            if not open_nodes:
                logger.info(f"All candidate nodes already receive {inflow_limit} guest(s) in this run (max_node_inflow).")
                proxlb_data.meta.balancing.balance_next_node = None
                return None
            filtered_nodes = open_nodes

        # Nodes where CPU relief makes room (maintenance evacuations ignore it).
        if not ignore_inflow and proxlb_data.meta.balancing.reserved_nodes:
            filtered_nodes = [n for n in filtered_nodes if n.name not in proxlb_data.meta.balancing.reserved_nodes]

        if guest_name is not None and filtered_nodes:
            node_current = proxlb_data.guests[guest_name].node_current
            candidates = filtered_nodes
            filtered_nodes = [
                node for node in candidates
                if node.name == node_current
                or Calculations.cpu_refusal(proxlb_data, guest_name, node.name, ignore_ceiling=ignore_inflow) is None
            ]
            if not any(node.name != node_current for node in filtered_nodes):
                # Loaded cluster: second choice, see cpu_target_relaxed_percent.
                filtered_nodes += [
                    node for node in candidates
                    if node.name != node_current
                    and Calculations.cpu_refusal(proxlb_data, guest_name, node.name, relaxed=True) is None
                ]
            if not filtered_nodes:
                logger.info(f"No node can take {guest_name}: CPU ceiling reached or CPU type not supported.")
                return None

        if not filtered_nodes:
            # log an error if filtered_nodes is empty
            logger.critical("No possible target nodes found for balancing after applying maintenance and relationship filters.")
            proxlb_data.meta.balancing.balance_reason = "resources"
            proxlb_data.meta.balancing.balance_next_node = None
            return None

        # Filter by the defined methods and modes for balancing
        method = proxlb_data.meta.balancing.method
        mode = proxlb_data.meta.balancing.mode

        if mode == BalancingMode.Assigned:
            logger.debug(f"Get best node for balancing by assigned {method} resources.")
            lowest_usage_node = min(
                filtered_nodes, key=lambda x: x.metric(method).assigned_percent
            )

        elif mode == BalancingMode.Used:
            logger.debug(f"Get best node for balancing by used {method} resources.")
            lowest_usage_node = min(
                filtered_nodes, key=lambda x: x.metric(method).used_percent
            )

        elif mode == BalancingMode.Psi:
            logger.debug(f"Get best node for balancing by pressure of {method} resources.")
            lowest_usage_node = min(
                filtered_nodes, key=lambda x: x.metric(method).pressure_full_spikes_percent
            )

        else:
            assert_never(mode)

        if not lowest_usage_node:
            logger.critical("No suitable node found for balancing.")
            proxlb_data.meta.balancing.balance_reason = "resources"
            proxlb_data.meta.balancing.balance_next_node = None
        else:
            proxlb_data.meta.balancing.balance_reason = "resources"
            proxlb_data.meta.balancing.balance_next_node = lowest_usage_node.name
            logger.debug(f"Best node for balancing is: {lowest_usage_node.name}.")

        # If executed to simply get the best node for further usage, we return
        # the best node on stdout and gracefully exit here
        if return_node:
            print(lowest_usage_node.name)
            sys.exit(0)

        logger.debug("Finished: get_most_free_node.")
        return lowest_usage_node

    @staticmethod
    def relocate_guests_on_maintenance_nodes(proxlb_data: ProxLbData) -> None:
        """
        Relocates guests that are currently on nodes marked for maintenance to
        nodes with the most available resources.

        This function iterates over all guests on maintenance nodes and attempts
        to relocate them to nodes with the most free resources that are not in
        maintenance mode. It updates the node resources accordingly and logs
        warnings if the balancing may not be perfect due to the maintenance
        status of the original node.

        Args:
            proxlb_data (Dict[str, Any]): The data holding all content of all objects.
        Returns:
        None
        """
        logger.debug("Starting: relocate_guests_on_maintenance_nodes.")
        proxlb_data.meta.balancing.balance_next_guest = ""

        for guest_name in proxlb_data.groups.maintenance:
            # Update the node with the most free nodes which is
            # not in a maintenance
            proxlb_data.meta.balancing.balance_next_guest = guest_name
            if Calculations.get_most_free_node(proxlb_data, ignore_inflow=True, guest_name=guest_name):
                if Calculations.update_node_resources(proxlb_data):
                    proxlb_data.guests[guest_name].move_reason = "maintenance"
            else:
                logger.warning(f"Warning: Could not find a suitable node to relocate guest {guest_name} from a maintenance node.")
            logger.warning(f"Warning: Balancing may not be perfect because guest {guest_name} was located on a node which is in maintenance mode.")

        logger.debug("Finished: relocate_guests_on_maintenance_nodes.")

    @staticmethod
    def relocate_guests(proxlb_data: ProxLbData) -> None:
        """
        Relocates guests within the provided data structure to ensure affinity groups are
        placed on nodes with the most free resources.

        This function iterates over each affinity group in the provided data, identifies
        the node with the most free resources, and migrates all guests within the group
        to that node. It updates the node resources accordingly.

        Args:
            proxlb_data (Dict[str, Any]): The data holding all content of all objects.
        Returns:
        None
        """
        logger.debug("Starting: relocate_guests.")

        method: BalancingResource  # keep this for pyright

        # Balance only if it is required by:
        #  - balanciness
        #  - Affinity/Anti-Affinity rules
        # - Pinning rules
        if proxlb_data.meta.balancing.balance or proxlb_data.meta.balancing.enforce_affinity or proxlb_data.meta.balancing.enforce_pinning:

            if proxlb_data.meta.balancing.balance:
                logger.debug("Balancing of guests will be performed. Reason: balanciness")

            if proxlb_data.meta.balancing.enforce_affinity:
                logger.debug("Balancing of guests will be performed. Reason: enforce affinity balancing")

            if proxlb_data.meta.balancing.enforce_pinning:
                logger.debug("Balancing of guests will be performed. Reason: enforce pinning balancing")

            # Sort guests by used memory
            # Allows processing larger guests first or smaller guests first
            larger_first = proxlb_data.meta.balancing.balance_larger_guests_first

            if larger_first:
                logger.debug("Larger guests will be processed first. (Sorting descending by memory used)")
            else:
                logger.debug("Smaller guests will be processed first. (Sorting ascending by memory used)")

            # Sort affinity groups by number of guests to avoid creating more migrations than needed
            # because of affinity-groups and use afterwards memory for defining smaller/larger guests
            sorted_guest_usage_groups = sorted(
                proxlb_data.groups.affinity,
                key=lambda g: (
                    proxlb_data.groups.affinity[g].counter,
                    -proxlb_data.groups.affinity[g].memory.used
                    if larger_first
                    else proxlb_data.groups.affinity[g].memory.used,
                )
            )

            max_migrations = proxlb_data.meta.balancing.max_migrations_per_run

            # Iterate over all affinity groups
            for group_name in sorted_guest_usage_groups:

                if max_migrations and proxlb_data.meta.balancing.planned_migrations >= max_migrations:
                    logger.info(f"Reached max_migrations_per_run ({max_migrations}): remaining balancing left for the next run.")
                    break

                # Validate balanciness again before processing each group
                Calculations.get_balanciness(proxlb_data)
                logger.debug(str(proxlb_data.meta.balancing))

                if (not proxlb_data.meta.balancing.balance) and (not proxlb_data.meta.balancing.enforce_affinity) and (not proxlb_data.meta.balancing.enforce_pinning):
                    logger.debug("Skipping further guest relocations as balanciness is now ok.")
                    break

                # Recalculate the most free node before each group so that
                # migrations from a previous group are reflected in the target
                # selection (prevents stacking all guests on the same node).
                # A guest on its own is placed among the nodes able to take it (CPU);
                # the members of an affinity group are checked one by one below.
                group_guests = proxlb_data.groups.affinity[group_name].guests
                Calculations.get_most_free_node(
                    proxlb_data, guest_name=group_guests[0] if len(group_guests) == 1 else None)

                for guest_name in proxlb_data.groups.affinity[group_name].guests:

                    # Already planned in this run (maintenance, decommissioning).
                    if proxlb_data.guests[guest_name].node_target != proxlb_data.guests[guest_name].node_current:
                        continue

                    guest_id = proxlb_data.guests[guest_name].id
                    if MoveHistory.held(guest_id) or MoveHistory.recently_relieved(
                            guest_id, proxlb_data.meta.balancing.cpu_relief_cooldown_hours):
                        logger.debug(f"{guest_name} was moved to relieve a CPU or a disk recently: left alone.")
                        continue

                    # Stop moving guests if the source node is no longer the most loaded
                    source_node = proxlb_data.guests[guest_name].node_current
                    method = proxlb_data.meta.balancing.method
                    mode = proxlb_data.meta.balancing.mode
                    highest_node = max(proxlb_data.nodes.values(), key=lambda n: n.metric(method).used_percent)

                    if highest_node.name != source_node:
                        violates_anti_affinity = not Calculations.validate_current_anti_affinity(proxlb_data, guest_name)
                        if not (proxlb_data.meta.balancing.enforce_affinity and violates_anti_affinity):
                            logger.debug(f"Stopping relocation for guest {guest_name}: source node {source_node} is no longer the most loaded node.")
                            break

                    # (an enforced rule may still find another node further down)
                    if (proxlb_data.meta.balancing.balance_next_node == source_node
                            and not proxlb_data.meta.balancing.enforce_affinity
                            and not proxlb_data.meta.balancing.enforce_pinning):
                        logger.debug(f"No better node than {source_node} for guest {guest_name} in this run.")
                        continue

                    fits = Calculations.validate_node_resources(proxlb_data, guest_name)
                    if not fits or not Calculations.validate_balancing_move(proxlb_data, guest_name):
                        # Loaded cluster: the best node by CPU may have too little
                        # RAM left while a busier one can still take the guest.
                        preferred = proxlb_data.meta.balancing.balance_next_node
                        if (proxlb_data.meta.balancing.cpu_target_relaxed_percent is not None
                                and preferred is not None
                                and mode != BalancingMode.Psi and len(group_guests) == 1
                                and not (max_migrations and proxlb_data.meta.balancing.planned_migrations >= max_migrations)):
                            proxlb_data.meta.balancing.balance_next_guest = guest_name
                            if Calculations.place_on_next_node(proxlb_data, guest_name):
                                proxlb_data.guests[guest_name].move_reason = "balancing"
                                continue
                        if preferred is None:
                            logger.warning(f"Skipping relocation of guest {guest_name} due to no target node defined. This might affect affinity group {group_name}.")
                        elif not fits:
                            logger.warning(f"Skipping relocation of guest {guest_name} due to insufficient resources on target node {preferred}. This might affect affinity group {group_name}.")
                        continue

                    if max_migrations and proxlb_data.meta.balancing.planned_migrations >= max_migrations:
                        break

                    if mode == BalancingMode.Psi:
                        logger.debug(f"Evaluating guest relocation based on {mode} mode.")
                        method = proxlb_data.meta.balancing.method
                        processed_guests_psi = proxlb_data.meta.balancing.processed_guests_psi
                        unprocessed_guests_psi = [guest for guest in proxlb_data.guests.values() if guest.name not in processed_guests_psi]

                        # Filter by the defined methods and modes for balancing
                        highest_usage_guest = max(unprocessed_guests_psi, key=lambda x: x.metric(method).pressure_full_spikes_percent)

                        # Append guest to the psi based processed list of guests
                        if highest_usage_guest.name == guest_name and guest_name not in proxlb_data.meta.balancing.processed_guests_psi:
                            proxlb_data.meta.balancing.processed_guests_psi.append(guest_name)
                            proxlb_data.meta.balancing.balance_next_guest = guest_name

                    else:
                        logger.debug(f"Evaluating guest relocation based on {mode} mode.")
                        proxlb_data.meta.balancing.balance_next_guest = guest_name

                    Calculations.val_anti_affinity(proxlb_data, guest_name)
                    Calculations.val_node_relationships(proxlb_data, guest_name)
                    if Calculations.update_node_resources(proxlb_data) or Calculations.place_on_next_node(proxlb_data, guest_name):
                        guest = proxlb_data.guests[guest_name]
                        if guest.node_target != guest.node_current and not guest.move_reason:
                            guest.move_reason = "balancing"

        logger.debug("Finished: relocate_guests.")

    @staticmethod
    def relocate_guests_on_drain_nodes(proxlb_data: ProxLbData) -> list[str]:
        """
        Decommissioning of nodes (decommission.nodes): migrate a few guests per
        run (decommission.max_actions_per_run) away from the nodes being
        emptied, smallest first, with the balancing guard rails (RAM ceiling,
        node inflow, room for the local disks) but without the ping-pong guard.

        Returns:
            list[str]: The guests planned for a migration.
        """
        balancing = proxlb_data.meta.balancing
        limit = proxlb_data.meta.decommission.max_actions_per_run
        drain_nodes = {n.name for n in proxlb_data.nodes.values() if n.drain}
        planned: list[str] = []
        if not drain_nodes:
            return planned

        movable = sorted(
            (g for g in proxlb_data.guests.values()
             if g.node_current in drain_nodes and g.node_target == g.node_current),
            key=lambda g: g.memory.used,
        )
        for guest in movable:
            if len(planned) >= limit:
                break
            if guest.ignore or guest.lock or guest.type not in balancing.balance_types or MoveHistory.held(guest.id):
                continue
            balancing.balance_next_guest = guest.name
            Calculations.get_most_free_node(proxlb_data, guest_name=guest.name)
            placed = False
            if (balancing.balance_next_node is not None
                    and Calculations.validate_node_resources(proxlb_data, guest.name)
                    and Calculations.validate_balancing_move(proxlb_data, guest.name, evacuation=True)):
                Calculations.val_anti_affinity(proxlb_data, guest.name)
                Calculations.val_node_relationships(proxlb_data, guest.name)
                placed = Calculations.update_node_resources(proxlb_data)
            if not placed:
                placed = Calculations.place_on_next_node(proxlb_data, guest.name, evacuation=True)
            if placed and guest.node_target != guest.node_current:
                guest.move_reason = "drain"
                planned.append(guest.name)
                logger.info(f"Decommission: {guest.name} planned from {guest.node_current} to {guest.node_target}.")
            else:
                logger.info(f"Decommission: no node can take {guest.name} from {guest.node_current} in this run "
                            "(RAM ceiling, node inflow or storage room).")

        left = sum(1 for g in proxlb_data.guests.values() if g.node_current in drain_nodes) - len(planned)
        logger.info(f"Decommission: {left} guest(s) left on {', '.join(sorted(drain_nodes))} after this run.")
        return planned

    @staticmethod
    def place_on_next_node(proxlb_data: ProxLbData, guest_name: str, evacuation: bool = False) -> bool:
        """
        The preferred target was refused (typically: its storages cannot take the
        guest's local disks). Try the other nodes, most free first, with the same
        checks (maintenance, inflow, pinning, anti-affinity, RAM, ping-pong,
        storage) instead of giving up on the guest.
        """
        balancing = proxlb_data.meta.balancing
        guest = proxlb_data.guests[guest_name]
        tried = {guest.node_current}
        if balancing.balance_next_node:
            tried.add(balancing.balance_next_node)
        blocked = Calculations.get_anti_affinity_blocked_nodes(proxlb_data, guest_name)
        method, mode = balancing.method, balancing.mode

        def load(node: ProxLbData.Node) -> float:
            metric = node.metric(method)
            if mode == BalancingMode.Assigned:
                return metric.assigned_percent
            if mode == BalancingMode.Psi:
                return metric.pressure_full_spikes_percent
            return metric.used_percent

        candidates = sorted(
            (n for n in proxlb_data.nodes.values()
             if n.name not in tried and n.accepts_guests() and n.name not in blocked
             and n.name not in balancing.reserved_nodes
             and Calculations.cpu_refusal(proxlb_data, guest_name, n.name, relaxed=True) is None
             and (not guest.node_relationships or n.name in guest.node_relationships)
             and (not balancing.max_node_inflow or balancing.node_inflow.get(n.name, 0) < balancing.max_node_inflow)),
            # Nodes under the CPU ceiling first (False sorts before True).
            key=lambda n: (Calculations.cpu_refusal(proxlb_data, guest_name, n.name) is not None, load(n)),
        )
        for node in candidates:
            balancing.balance_next_node = node.name
            if not Calculations.validate_node_resources(proxlb_data, guest_name, node.name):
                continue
            if not Calculations.validate_balancing_move(proxlb_data, guest_name, evacuation):
                continue
            if Calculations.update_node_resources(proxlb_data):
                logger.info(f"{guest_name}: planned on {node.name} instead (the preferred target could not take it).")
                return True
        balancing.balance_next_node = None
        return False

    @staticmethod
    def get_anti_affinity_blocked_nodes(proxlb_data: ProxLbData, guest_name: str) -> set[str]:
        """
        Collects all nodes that a guest must not be placed on because they are
        already taken by another member of one of its anti-affinity groups.

        A node is blocked if another member of the same anti-affinity group is
        placed on it. The target node of a guest is pre-filled with its current
        node, so this covers guests that were already planned for a migration in
        this run as well as guests that are not moved at all. Nodes that were
        handed out to a group earlier in this run are blocked in addition, which
        also covers guests that are excluded from any target node assignment.

        Parameters:
            proxlb_data (Dict[str, Any]): The data holding all content of all objects.
            guest_name (str): The name of the guest to collect the blocked nodes for.

        Returns:
            set[str]: The names of all nodes that are blocked for the given guest.
        """
        blocked_nodes: set[str] = set()

        for group_meta in proxlb_data.groups.anti_affinity.values():

            if guest_name not in group_meta.guests:
                continue

            blocked_nodes.update(group_meta.used_nodes)

            for member_name in group_meta.guests:

                if member_name == guest_name or member_name not in proxlb_data.guests:
                    continue

                blocked_nodes.add(proxlb_data.guests[member_name].node_target)

        return blocked_nodes

    @staticmethod
    def val_anti_affinity(proxlb_data: ProxLbData, guest_name: str) -> None:
        """
        Validates and assigns nodes to guests based on anti-affinity rules.

        This function validates the target node that was chosen by the resource
        based balancing against the anti-affinity groups of the given guest. The
        target node is kept as long as no other member of the same anti-affinity
        group is placed on it. Otherwise, the most free node that is free of other
        group members, not in a maintenance mode and able to host the guest is
        used instead. If no such node is left, the guest is not relocated at all.

        Parameters:
            proxlb_data (Dict[str, Any]): The data holding all content of all objects.
            guest_name (str): The name of the guest to be validated and assigned a node.

        Returns:
            None
        """
        logger.debug("Starting: val_anti_affinity.")

        if proxlb_data.guests[guest_name].processed:
            logger.debug(f"Anti-Affinity: Guest: {guest_name} was already processed. Skipping.")
            logger.debug("Finished: val_anti_affinity.")
            return

        # Ignored guests are never relocated and therefore only act as a constraint
        # for the other members of their groups. Reserving a node for them would
        # keep a valid target node away from the guests that are really moved.
        if proxlb_data.guests[guest_name].ignore:
            logger.debug(f"Anti-Affinity: Guest: {guest_name} is marked as ignored. Skipping node calculation for the guest.")
            logger.debug("Finished: val_anti_affinity.")
            return

        # Groups with a single member cannot be violated and need no node assignment
        group_names = [
            group_name
            for group_name, group_meta in proxlb_data.groups.anti_affinity.items()
            if guest_name in group_meta.guests and group_meta.counter > 1
        ]

        if not group_names:
            logger.debug(f"Guest: {guest_name} is not included in any anti-affinity group with more than 1 member. Skipping.")
            logger.debug("Finished: val_anti_affinity.")
            return

        blocked_nodes = Calculations.get_anti_affinity_blocked_nodes(proxlb_data, guest_name)
        logger.debug(f"Anti-Affinity: Guest: {guest_name} is included in anti-affinity group(s): {','.join(group_names)}. Blocked node(s): {','.join(sorted(blocked_nodes)) or 'none'}.")

        node_target = proxlb_data.meta.balancing.balance_next_node

        if node_target is not None and node_target not in blocked_nodes:
            # The node that was chosen by the resource based balancing does not
            # violate any anti-affinity group and is therefore kept.
            logger.debug(f"Anti-Affinity: Keeping target node: {node_target} for guest: {guest_name}.")

        else:
            node_current = proxlb_data.guests[guest_name].node_current

            # The current node of the guest is always able to host it, therefore
            # it only needs to be validated for the remaining target nodes.
            candidate_nodes = [
                node_name
                for node_name, node_meta in proxlb_data.nodes.items()
                if node_name not in blocked_nodes
                and (node_meta.accepts_guests() or node_name == node_current)
                and (node_name == node_current or Calculations.validate_node_resources(proxlb_data, guest_name, node_name))
            ]

            if not candidate_nodes:
                logger.warning(f"Skipping relocation of guest {guest_name} because no node is left that satisfies its anti-affinity group(s): {','.join(group_names)}.")
                proxlb_data.meta.balancing.balance_next_node = None
                logger.debug("Finished: val_anti_affinity.")
                return

            Calculations.get_most_free_node(proxlb_data, False, candidate_nodes, guest_name=guest_name)
            node_target = proxlb_data.meta.balancing.balance_next_node
            logger.debug(f"Anti-Affinity: Replaced target node by node: {node_target} for guest: {guest_name}.")

        # Mark the node as used for all anti-affinity groups of the guest to keep
        # the next member of the same group away from it
        for group_name in group_names:

            if node_target is not None and node_target not in proxlb_data.groups.anti_affinity[group_name].used_nodes:
                proxlb_data.groups.anti_affinity[group_name].used_nodes.append(node_target)
                logger.debug(f"Node: {node_target} marked as used for anti-affinity group: {group_name} with guest {guest_name}")

        logger.debug("Finished: val_anti_affinity.")

    @staticmethod
    def val_node_relationships(proxlb_data: ProxLbData, guest_name: str) -> None:
        """
        Validates and assigns guests to nodes based on defined relationships based on tags.

        Parameters:
        proxlb_data (Dict[str, Any]): The data holding all content of all objects.
        guest_name (str): The name of the guest to be validated and assigned a node.

        Returns:
        None
        """
        logger.debug("Starting: val_node_relationships.")
        proxlb_data.guests[guest_name].processed = True

        if len(proxlb_data.guests[guest_name].node_relationships) > 0:
            logger.debug(f"Guest '{guest_name}' has relationships defined to node(s): {','.join(proxlb_data.guests[guest_name].node_relationships)}. Pinning to node.")

            # Get the list of nodes that are defined as relationship for the guest
            guest_node_relation_list = proxlb_data.guests[guest_name].node_relationships

            # Validate if strict relationships are defined. If not, we prefer
            # the most free node in addition to the relationship list.
            if proxlb_data.guests[guest_name].node_relationships_strict:
                logger.debug(f"Guest '{guest_name}' has strict node relationships defined. Only nodes in the relationship list will be considered for pinning.")
            else:
                logger.debug(f"Guest '{guest_name}' has non-strict node relationships defined. Prefering nodes in the relationship list for pinning.")
                Calculations.get_most_free_node(proxlb_data, guest_name=guest_name)
                most_free_node = proxlb_data.meta.balancing.balance_next_node
                if most_free_node:
                    guest_node_relation_list.append(most_free_node)

            # Get the most free node from the relationship list, or the most free node overall
            Calculations.get_most_free_node(proxlb_data, False, guest_node_relation_list, guest_name=guest_name)

            # Validate if the specified node name is really part of the cluster
            if proxlb_data.meta.balancing.balance_next_node in proxlb_data.nodes.keys():
                logger.debug(f"Guest '{guest_name}' has a specific relationship defined to node: {proxlb_data.meta.balancing.balance_next_node} is a known hypervisor node in the cluster.")
            else:
                logger.warning(f"Guest '{guest_name}' has a specific relationship defined to node: {proxlb_data.meta.balancing.balance_next_node} but this node name is not known in the cluster!")

        else:
            logger.debug(f"Guest '{guest_name}' does not have any specific node relationships.")

        logger.debug("Finished: val_node_relationships.")

    @staticmethod
    def update_node_resources(proxlb_data: ProxLbData, check_storage: bool = True) -> bool:
        """
        Updates the resource allocation and usage statistics for nodes when a guest
        is moved from one node to another.

        Parameters:
             proxlb_data (dict): A dictionary containing information about the nodes and
                guests, including their resource allocations and usage.

        The function performs the following steps:
        1. Retrieves the guest name, current node, and target node from the provided data.
        2. Updates the resource allocations and usage statistics for the target node by
           adding the resources of the moved guest.
        3. Updates the resource allocations and usage statistics for the current node by
           subtracting the resources of the moved guest.
        4. Logs the start and end of the resource update process, as well as the movement
           of the guest from the current node to the target node.
        """
        logger.debug("Starting: update_node_resources.")
        guest_name = proxlb_data.meta.balancing.balance_next_guest

        if guest_name is None or guest_name == "":
            logger.debug("No guest defined to update node resources for.")
            return False

        node_current = proxlb_data.guests[guest_name].node_current
        node_target = proxlb_data.meta.balancing.balance_next_node

        if node_target is None:
            logger.debug(f"No target node defined to update node resources for guest {guest_name}.")
            return False

        moving = node_target != node_current and not proxlb_data.guests[guest_name].ignore
        # Storage aware: the node-local disks must fit on the target node
        # (only when storage balancing collected the storages).
        if moving and check_storage and proxlb_data.storages:
            from proxlb.models.storage_balancing import StorageBalancing  # local import: avoid import cycle
            if not StorageBalancing.place_local_volumes(proxlb_data, proxlb_data.guests[guest_name], node_target):
                return False

        # Update resources for the target node by the moved guest resources
        # Add assigned resources to the target node
        proxlb_data.nodes[node_target].cpu.assigned += proxlb_data.guests[guest_name].cpu.total
        proxlb_data.nodes[node_target].memory.assigned += proxlb_data.guests[guest_name].memory.total
        proxlb_data.nodes[node_target].disk.assigned += proxlb_data.guests[guest_name].disk.total
        # Update the assigned percentages of assigned resources for the target node
        proxlb_data.nodes[node_target].cpu.assigned_percent = proxlb_data.nodes[node_target].cpu.assigned / proxlb_data.nodes[node_target].cpu.total * 100
        proxlb_data.nodes[node_target].memory.assigned_percent = proxlb_data.nodes[node_target].memory.assigned / proxlb_data.nodes[node_target].memory.total * 100
        proxlb_data.nodes[node_target].disk.assigned_percent = proxlb_data.nodes[node_target].disk.assigned / proxlb_data.nodes[node_target].disk.total * 100
        # Add used resources to the target node
        proxlb_data.nodes[node_target].cpu.used += proxlb_data.guests[guest_name].cpu_cores_used
        proxlb_data.nodes[node_target].memory.used += proxlb_data.guests[guest_name].memory.used
        proxlb_data.nodes[node_target].disk.used += proxlb_data.guests[guest_name].disk.used
        # Update the used percentages of usage resources for the target node
        proxlb_data.nodes[node_target].cpu.used_percent = proxlb_data.nodes[node_target].cpu.used / proxlb_data.nodes[node_target].cpu.total * 100
        proxlb_data.nodes[node_target].memory.used_percent = proxlb_data.nodes[node_target].memory.used / proxlb_data.nodes[node_target].memory.total * 100
        proxlb_data.nodes[node_target].disk.used_percent = proxlb_data.nodes[node_target].disk.used / proxlb_data.nodes[node_target].disk.total * 100

        # Update resources for the current node by the moved guest resources
        # Add assigned resources to the target node
        proxlb_data.nodes[node_current].cpu.assigned -= proxlb_data.guests[guest_name].cpu.total
        proxlb_data.nodes[node_current].memory.assigned -= proxlb_data.guests[guest_name].memory.total
        proxlb_data.nodes[node_current].disk.assigned -= proxlb_data.guests[guest_name].disk.total
        # Update the assigned percentages of assigned resources for the target node
        proxlb_data.nodes[node_current].cpu.assigned_percent = proxlb_data.nodes[node_current].cpu.assigned / proxlb_data.nodes[node_current].cpu.total * 100
        proxlb_data.nodes[node_current].memory.assigned_percent = proxlb_data.nodes[node_current].memory.assigned / proxlb_data.nodes[node_current].memory.total * 100
        proxlb_data.nodes[node_current].disk.assigned_percent = proxlb_data.nodes[node_current].disk.assigned / proxlb_data.nodes[node_current].disk.total * 100
        # Add used resources to the target node
        proxlb_data.nodes[node_current].cpu.used -= proxlb_data.guests[guest_name].cpu_cores_used
        proxlb_data.nodes[node_current].memory.used -= proxlb_data.guests[guest_name].memory.used
        proxlb_data.nodes[node_current].disk.used -= proxlb_data.guests[guest_name].disk.used
        # Update the used percentages of usage resources for the target node
        proxlb_data.nodes[node_current].cpu.used_percent = proxlb_data.nodes[node_current].cpu.used / proxlb_data.nodes[node_current].cpu.total * 100
        proxlb_data.nodes[node_current].memory.used_percent = proxlb_data.nodes[node_current].memory.used / proxlb_data.nodes[node_current].memory.total * 100
        proxlb_data.nodes[node_current].disk.used_percent = proxlb_data.nodes[node_current].disk.used / proxlb_data.nodes[node_current].disk.total * 100

        # Assign guest to the new target node
        if not proxlb_data.guests[guest_name].ignore:
            proxlb_data.guests[guest_name].node_target = node_target
            logger.debug(f"Set guest {guest_name} from node {node_current} to node {node_target}.")
        else:
            logger.debug(f"Guest {guest_name} is marked as ignored. Skipping target node assignment.")

        Calculations.recalc_node_statistics(proxlb_data, node_target)
        Calculations.recalc_node_statistics(proxlb_data, node_current)

        if moving:
            inflow = proxlb_data.meta.balancing.node_inflow
            inflow[node_target] = inflow.get(node_target, 0) + 1
            proxlb_data.meta.balancing.planned_migrations += 1

        logger.debug("Finished: update_node_resources.")
        return True

    @staticmethod
    def validate_affinity_map(proxlb_data: ProxLbData) -> None:
        """
        Validates the affinity and anti-affinity constraints for all guests in the ProxLB data structure.

        This function iterates through each guest and checks both affinity and anti-affinity rules.
        If any guest violates these constraints, it sets the enforce_affinity flag to trigger rebalancing
        and skips further validation for efficiency.

        Args:
            proxlb_data (Dict[str, Any]): A dictionary containing ProxLB configuration with the following structure:
                - "guests" (list): List of guest identifiers to validate
                - "meta" (dict): Metadata dictionary containing:
                    - "balancing" (dict): Balancing configuration with "enforce_affinity" flag

        Returns:
            None: Modifies proxlb_data in-place by updating the "enforce_affinity" flag in meta.balancing

        Raises:
            None: Function handles validation gracefully and logs outcomes
        """
        logger.debug("Starting: validate_current_affinity.")
        balancing_ok = True

        for guest in proxlb_data.guests:
            balancing_state_affinity = Calculations.validate_current_affinity(proxlb_data, guest)
            balancing_state_anti_affinity = Calculations.validate_current_anti_affinity(proxlb_data, guest)
            logger.debug(f"Affinity for guest {guest} is {'valid' if balancing_state_affinity else 'NOT valid'}")
            logger.debug(f"Anti-affinity for guest {guest} is {'valid' if balancing_state_anti_affinity else 'NOT valid'}")

            if not (balancing_state_affinity and balancing_state_anti_affinity):
                balancing_ok = False
                proxlb_data.meta.balancing.enforce_affinity = True
                logger.debug("Rebalancing based on affinity/anti-affinity map is required. Skipping further validation...")
                break

        if balancing_ok:
            logger.debug("Rebalancing based on affinity/anti-affinity map is not required.")
            proxlb_data.meta.balancing.enforce_affinity = False

        logger.debug("Finished: validate_current_affinity.")

    @staticmethod
    def get_guest_node(proxlb_data: ProxLbData, guest_name: str) -> str:
        """
        Return a currently assoicated PVE node where the guest is running on.

        Args:
            proxlb_data (Dict[str, Any]): A dictionary containing ProxLB configuration.

        Returns:
            node_name_current (str): The name of the current node where the guest runs on.

        """
        return proxlb_data.guests[guest_name].node_current

    @staticmethod
    def validate_current_affinity(proxlb_data: ProxLbData, guest_name: str) -> bool:
        """
        Validate that all guests in affinity groups containing the specified guest are on the same non-maintenance node.

        This function checks affinity group constraints for a given guest. It ensures that:
        1. All guests within an affinity group are located on the same physical node
        2. The node hosting the affinity group is not in maintenance mode

        Args:
            proxlb_data (Dict[str, Any]): A dictionary containing the complete ProxLB state including:
                - "groups": Dictionary with "affinity" key containing affinity group definitions
                - "guests": Dictionary with guest information
                - "nodes": Dictionary with node information including maintenance status
            guest_name (str): The name of the guest to validate affinity for

        Returns:
            bool: True if all affinity groups containing the guest are valid (all members on same
                non-maintenance node), False otherwise
        """
        logger.debug("Starting: validate_current_affinity.")
        for group_name, grp in proxlb_data.groups.affinity.items():
            if guest_name not in grp.guests:
                continue

            nodes = []
            for group in grp.guests:
                if group not in proxlb_data.guests:
                    continue

                node = Calculations.get_guest_node(proxlb_data, group)
                if proxlb_data.nodes[node].maintenance:
                    logger.debug(f"Group '{group_name}' invalid: node '{node}' in maintenance.")
                    return False
                nodes.append(node)

            if len(set(nodes)) != 1:
                logger.debug(f"Group '{group_name}' invalid: guests spread across nodes {set(nodes)}.")
                return False

        return True

    @staticmethod
    def validate_current_anti_affinity(proxlb_data: ProxLbData, guest_name: str) -> bool:
        """
        Validate that all guests in anti-affinity groups containing the specified guest are not on the same node.

        This function checks anti-affinity group constraints for a given guest. It ensures that:
        1. All guests within an anti-affinity group are located on the same physical node
        2. The node hosting the anti-affinity group is not in maintenance mode

        Args:
            proxlb_data (Dict[str, Any]): A dictionary containing the complete ProxLB state including:
                - "groups": Dictionary with "affinity" key containing affinity group definitions
                - "guests": Dictionary with guest information
                - "nodes": Dictionary with node information including maintenance status
            guest_name (str): The name of the guest to validate affinity for

        Returns:
            bool: True if all anti-affinity groups containing the guest are valid (all members on different
                non-maintenance node), False otherwise
        """
        logger.debug("Starting: validate_current_anti_affinity.")
        for group_name, grp in proxlb_data.groups.anti_affinity.items():
            if guest_name not in grp.guests:
                continue
            nodes = []
            for group in grp.guests:
                if group not in proxlb_data.guests:
                    continue

                node = Calculations.get_guest_node(proxlb_data, group)
                if proxlb_data.nodes[node].maintenance:
                    return False
                nodes.append(node)

            if len(nodes) != len(set(nodes)):
                return False

        return True

    @staticmethod
    def cpu_refusal(proxlb_data: ProxLbData, guest_name: str, node_name: str, ignore_ceiling: bool = False,
                    relaxed: bool = False) -> Optional[str]:
        """
        Why a node is ruled out as a target for a guest, or None (first its CPU):

        * cpu_compat_guard: the node lacks instructions required by the CPU type
          of the guest (the migration would fail);
        * cpu_target_max_percent: the CPU usage of the node with the guest would
          exceed the ceiling, whatever the balancing method. Without it, the
          'memory' method fills a node with free RAM but a saturated CPU;
        * cpu_target_max_load: the load average per thread is at the limit;
        * the bridge of the guest does not exist on the node (it would not start);
        * a shared storage of its disks is not available on the node (Proxmox
          never copies these disks);
        * the last migrations of the guest failed (see MoveHistory).

        With relaxed, the CPU ceiling is cpu_target_relaxed_percent for the
        guests allowed by cpu_relaxed().
        """
        balancing = proxlb_data.meta.balancing
        guest = proxlb_data.guests[guest_name]
        node = proxlb_data.nodes[node_name]
        if balancing.cpu_compat_guard and guest.node_current in proxlb_data.nodes:
            missing = CpuCompat.missing_flags(guest, proxlb_data.nodes[guest.node_current], node)
            if missing:
                return f"CPU type {guest.cpu_type} needs {', '.join(sorted(missing))}"
        # Same for a bridge that only exists on the current node.
        source = proxlb_data.nodes.get(guest.node_current)
        if source is not None and node.bridges:
            absent = (guest.bridges & source.bridges) - node.bridges
            if absent:
                return f"no network bridge {', '.join(sorted(absent))} on the node"
        for volume in guest.volumes:
            shared = proxlb_data.storages.get(f"shared::{volume.storage}")
            if (shared is not None and node_name not in shared.nodes
                    and f"{guest.node_current}::{volume.storage}" not in proxlb_data.storages):
                return f"shared storage {volume.storage} is not available on the node"
        if ignore_ceiling:
            return None
        failed = MoveHistory.refusal(guest.id, guest.node_current)
        if failed:
            return failed
        if not node.cpu.total:
            return None
        ceiling = balancing.cpu_target_max_percent
        if ceiling and relaxed and Calculations.cpu_relaxed(proxlb_data, guest_name, node_name):
            ceiling = max(ceiling, balancing.cpu_target_relaxed_percent or 0.0)
        if ceiling:
            after = (node.cpu.used + guest.cpu_cores_used) / node.cpu.total * 100
            if after > ceiling:
                return f"CPU would reach {after:.1f}% (ceiling {ceiling:g}%)"
        max_load = balancing.cpu_target_max_load
        if max_load and node.load_average is not None:
            load = (node.load_average + guest.cpu_cores_used) / node.cpu.total
            if load >= max_load:
                return f"load would reach {load:.2f} per thread (cpu_target_max_load {max_load:g})"
        return None

    @staticmethod
    def cpu_relaxed(proxlb_data: ProxLbData, guest_name: str, node_name: str) -> bool:
        """
        Loaded cluster: may this guest go to a node over cpu_target_max_percent?
        Only when the RAM of its current node is full, the guest uses RAM but
        little CPU, and the load of the target is known (cpu_refusal checks it).
        """
        balancing = proxlb_data.meta.balancing
        guest = proxlb_data.guests[guest_name]
        source = proxlb_data.nodes.get(guest.node_current)
        if balancing.cpu_target_relaxed_percent is None or source is None or not source.memory.total:
            return False
        return (
            source.memory.used / source.memory.total * 100 >= balancing.cpu_relaxed_source_memory_percent
            and guest.cpu_cores_used <= balancing.cpu_relaxed_guest_max_cores
            and guest.memory.used >= balancing.cpu_relaxed_guest_min_memory_gib * 1024 ** 3
            and (balancing.cpu_target_max_load is None or proxlb_data.nodes[node_name].load_average is not None)
        )

    @staticmethod
    def validate_balancing_move(proxlb_data: ProxLbData, guest_name: str, evacuation: bool = False) -> bool:
        """
        Guard rails of a balancing move (not applied to maintenance evacuations):

        * memory_target_max_percent: the target node's RAM usage with the guest
          must stay at or below this ceiling (headroom for swap / lost KSM
          sharing on clusters run close to full RAM);
        * CPU of the target node: see cpu_refusal();
        * no ping-pong: in 'used' / 'assigned' mode the target must not end up
          more loaded than the source after the move, otherwise the next run
          would simply move the guest back.
        """
        balancing = proxlb_data.meta.balancing
        node_target = balancing.balance_next_node
        guest = proxlb_data.guests[guest_name]
        if node_target is None or node_target == guest.node_current:
            return True
        target = proxlb_data.nodes[node_target]
        source = proxlb_data.nodes[guest.node_current]

        ceiling = balancing.memory_target_max_percent
        if ceiling and target.memory.total:
            after = (target.memory.used + guest.memory.used) / target.memory.total * 100
            if after > ceiling:
                logger.info(f"Not moving {guest_name} to {node_target}: RAM would reach {after:.1f}% "
                            f"(memory_target_max_percent {ceiling}%).")
                return False

        refusal = Calculations.cpu_refusal(proxlb_data, guest_name, node_target, relaxed=True)
        if refusal:
            logger.info(f"Not moving {guest_name} to {node_target}: {refusal}.")
            return False

        # Moves that fix an enforced (anti-)affinity or pinning rule are not
        # load balancing: they are never blocked by the ping-pong guard.
        fixes_rule = (
            (balancing.enforce_affinity and not Calculations.validate_current_anti_affinity(proxlb_data, guest_name))
            or (balancing.enforce_pinning and bool(guest.node_relationships)
                and guest.node_current not in guest.node_relationships)
        )
        # Evacuations (decommissioning) must leave the node whatever the load.
        if balancing.mode in (BalancingMode.Used, BalancingMode.Assigned) and not fixes_rule and not evacuation:
            method = balancing.method
            t, s, g = target.metric(method), source.metric(method), guest.metric(method)
            if balancing.mode == BalancingMode.Used:
                is_cpu = Config.Balancing.base_resource(method) == BalancingResource.Cpu
                g_used = guest.cpu_cores_used if is_cpu else g.used
                t_after = (t.used + g_used) / t.total * 100 if t.total else 0.0
                s_after = (s.used - g_used) / s.total * 100 if s.total else 0.0
            else:
                t_after = (t.assigned + g.total) / t.total * 100 if t.total else 0.0
                s_after = (s.assigned - g.total) / s.total * 100 if s.total else 0.0
            if t_after > s_after:
                logger.debug(f"Not moving {guest_name} to {node_target}: target would be more loaded "
                             f"({t_after:.1f}%) than the source ({s_after:.1f}%).")
                return False
        return True

    @staticmethod
    def validate_node_resources(proxlb_data: ProxLbData, guest_name: str, node_target: Optional[str] = None) -> bool:
        """
        Validate that the target node has sufficient resources to host the specified guest.

        This function checks if the target node, determined by the balancing logic,
        has enough CPU, memory, and disk resources available to accommodate the guest.

        Args:
            proxlb_data (Dict[str, Any]): A dictionary containing the complete ProxLB state including:
                - "nodes": Dictionary with node resource information
                - "guests": Dictionary with guest resource requirements
                - "meta": Dictionary with balancing information including target node
            guest_name (str): The name of the guest to validate resources for
            node_target (str): The name of the node to validate the resources on. Defaults
                               to the target node of the current balancing action.
        Returns:
            bool: True if the target node has sufficient resources, False otherwise
                  or if there is no target node defined.
        """
        logger.debug("Starting: validate_node_resources.")

        if node_target is None:
            node_target = proxlb_data.meta.balancing.balance_next_node

        if node_target is None:
            logger.debug(f"No target node defined to validate node resources for guest {guest_name}.")
            return False

        node_memory_free = proxlb_data.nodes[node_target].memory.free

        guest_memory_required = proxlb_data.guests[guest_name].memory.used

        if guest_memory_required < node_memory_free:
            logger.debug(f"Node '{node_target}' has sufficient resources ({node_memory_free / (1024 ** 3):.2f} GB free) for guest '{guest_name}'.")
            logger.debug("Finished: validate_node_resources.")
            return True
        else:
            logger.debug(f"Node '{node_target}' lacks sufficient resources ({node_memory_free / (1024 ** 3):.2f} GB free) for guest '{guest_name}'.")
            logger.debug("Finished: validate_node_resources.")
            return False

    @staticmethod
    def recalc_node_statistics(proxlb_data: ProxLbData, node_name: str) -> None:
        """
        Recalculates node statistics including free resources and usage percentages.

        This function updates the computed statistics for a node based on its current
        resource allocation and usage. It calculates free resources, usage percentages,
        and assigned percentages for CPU, memory, and disk.

        Args:
            proxlb_data (Dict[str, Any]): A dictionary containing the complete ProxLB state including:
            - "nodes": Dictionary with node resource information
            node_name (str): The name of the node to recalculate statistics for

        Returns:
            None: Modifies proxlb_data in-place by updating node statistics
        """
        n = proxlb_data.nodes[node_name]
        n.cpu.free = max(0, n.cpu.total - n.cpu.used)
        n.memory.free = max(0, n.memory.total - n.memory.used)
        n.disk.free = max(0, n.disk.total - n.disk.used)
        n.cpu.used_percent = (n.cpu.used / n.cpu.total * 100) if n.cpu.total else 0
        n.memory.used_percent = (n.memory.used / n.memory.total * 100) if n.memory.total else 0
        n.disk.used_percent = (n.disk.used / n.disk.total * 100) if n.disk.total else 0
        n.cpu.assigned_percent = (n.cpu.assigned / n.cpu.total * 100) if n.cpu.total else 0
        n.memory.assigned_percent = (n.memory.assigned / n.memory.total * 100) if n.memory.total else 0
        n.disk.assigned_percent = (n.disk.assigned / n.disk.total * 100) if n.disk.total else 0
