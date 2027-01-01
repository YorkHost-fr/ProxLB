"""
Minimal read-only client of the Zabbix API, used to read the utilisation of the
disks of the nodes (Proxmox does not expose it).

Credentials come from the environment (or PROXLB_ENV_FILE): ZABBIX_URL (the
api_jsonrpc.php endpoint) and ZABBIX_API_TOKEN, or ZABBIX_USER and
ZABBIX_PASSWORD.
"""

__copyright__ = "Copyright (C) 2026 YorkHost"
__license__ = "GPL-3.0"


from typing import Any, NamedTuple, Optional

import requests

from proxlb.utils.config_parser import ConfigParser

UTIL_PREFIX = "vfs.dev.util["
TIMEOUT = 20


class ZabbixError(Exception):
    """Zabbix is not configured, not reachable or answered with an error."""


class DiskItem(NamedTuple):
    item_id: str
    last_value: float      # utilisation in percent
    last_clock: float


Sample = tuple[float, float]     # (time, utilisation in percent)


class Zabbix:

    def __init__(self, url: str, token: str = "", user: str = "", password: str = "") -> None:
        self.url = url
        self.user = user
        self.password = password
        self._static = bool(token)
        self._token = token

    @staticmethod
    def from_env() -> 'Zabbix':
        env = ConfigParser.environment()
        url, token, user, password = (
            env.get(name, "").strip() for name in ("ZABBIX_URL", "ZABBIX_API_TOKEN", "ZABBIX_USER", "ZABBIX_PASSWORD"))
        if not url or not (token or (user and password)):
            raise ZabbixError("ZABBIX_URL and its credentials are not set")
        return Zabbix(url, token, user, password)

    def _post(self, method: str, params: dict[str, Any], auth: Optional[str]) -> dict[str, Any]:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
        if auth:
            body["auth"] = auth
        try:
            response = requests.post(
                self.url, json=body, headers={"Content-Type": "application/json-rpc"}, timeout=TIMEOUT)
            response.raise_for_status()
            answer = response.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            # The class only: the text may hold the URL.
            raise ZabbixError(f"{method}: {type(exc).__name__}") from exc
        if not isinstance(answer, dict):
            raise ZabbixError(f"{method}: unexpected answer")
        return answer

    def call(self, method: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        for attempt in (1, 2):
            if not self._token:
                login = self._post("user.login", {"username": self.user, "password": self.password}, None)
                if not isinstance(login.get("result"), str) or not login["result"]:
                    raise ZabbixError("user.login refused")
                self._token = login["result"]
            answer = self._post(method, params, self._token)
            if "error" not in answer:
                result = answer.get("result")
                if not isinstance(result, list):
                    raise ZabbixError(f"{method}: unexpected result")
                return result
            if self._static or attempt == 2:
                break
            self._token = ""   # expired session: log in again once
        error = answer.get("error")
        detail = error.get("data") or error.get("message") if isinstance(error, dict) else error
        raise ZabbixError(f"{method}: {str(detail)[:200]}")

    def hosts(self, nodes: list[str]) -> dict[str, str]:
        """
        Proxmox node -> Zabbix host id. The host is named after the node,
        possibly followed by a description: 'pve7 (Xeon Gold NVMe)'. A node
        matching several hosts is left out.
        """
        found: dict[str, set[str]] = {}
        for host in self.call("host.get", {"output": ["hostid", "host", "name"], "filter": {"status": 0}}):
            names = {str(host.get("host", "")), str(host.get("name", "")).split(" (")[0].strip()}
            for node in nodes:
                if node in names:
                    found.setdefault(node, set()).add(str(host["hostid"]))
        return {node: ids.pop() for node, ids in found.items() if len(ids) == 1}

    def disks(self, hosts: dict[str, str]) -> dict[tuple[str, str], DiskItem]:
        """(node, device) -> utilisation item, e.g. ('pve7', 'nvme0n1')."""
        if not hosts:
            return {}
        nodes = {host_id: node for node, host_id in hosts.items()}
        rows = self.call("item.get", {
            "output": ["itemid", "hostid", "key_", "lastvalue", "lastclock"],
            "hostids": list(nodes), "search": {"key_": UTIL_PREFIX}, "startSearch": True,
            "filter": {"status": 0, "state": 0},
        })
        disks: dict[tuple[str, str], DiskItem] = {}
        for row in rows:
            key = str(row.get("key_", ""))
            node = nodes.get(str(row.get("hostid")))
            if node is None or not key.startswith(UTIL_PREFIX) or not key.endswith("]"):
                continue
            device = key[len(UTIL_PREFIX):-1].split(",")[0].strip('"')
            disks[(node, device)] = DiskItem(
                str(row["itemid"]), float(row.get("lastvalue") or 0), float(row.get("lastclock") or 0))
        return disks

    def history(self, item_ids: list[str], since: float) -> dict[str, list[Sample]]:
        """Item id -> samples since this time, oldest first."""
        samples: dict[str, list[Sample]] = {item_id: [] for item_id in item_ids}
        if not item_ids:
            return samples
        rows = self.call("history.get", {
            "output": ["itemid", "clock", "value"], "history": 0, "itemids": item_ids,
            "time_from": int(since), "sortfield": "clock", "sortorder": "ASC",
        })
        for row in rows:
            samples.setdefault(str(row["itemid"]), []).append((float(row["clock"]), float(row["value"])))
        for values in samples.values():
            values.sort()
        return samples
