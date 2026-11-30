#!/usr/bin/env python3
"""
Catalyst Center Bulk Onboarding from a SolarWinds Export
Repository: https://github.com/erisi1/catcenter-onboarding
License: MIT (see LICENSE)
Tested API surface: Catalyst Center 2.3.7.x and 3.x (legacy fallbacks for older releases)

Workflow:
  1. Reads a SolarWinds node export (CSV or XLSX). Optionally restricts the run
     to a list of serial numbers (for example the unplatformed device report).
  2. Reads the live Catalyst Center inventory and skips anything already
     managed, matched by management IP, serial number, or hostname.
  3. Validates every remaining device: IP format, credential profiles, and the
     target site (must exist and be a building or floor).
  4. Optionally pings each candidate from the machine running the script.
  5. Runs batched "Multi Range" discovery jobs, a few at a time, and records
     the per-device result reported by Catalyst Center.
  6. Waits for inventory collection, then assigns managed devices to their site.
  7. Writes a timestamped CSV audit report.

Connection settings (DNAC_HOST, DNAC_USER, DNAC_PASSWORD, ...) can be stored in a
.env file next to the script; see .env.example. Command-line options and variables
already set in the environment override the file.

Always run with --dry-run first: it performs read-only API calls only.
Runs on Windows, macOS and Linux with Python 3.8+ and the 'requests' package
('openpyxl' is only needed for .xlsx inputs).
"""
from __future__ import annotations

import argparse
import csv
import getpass
import ipaddress
import logging
import os
import platform
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple

try:
    import requests
    import urllib3
except ImportError:
    sys.exit("The 'requests' package is required: pip install requests")

__version__ = "2.1.0"
RUN_ID = datetime.now().strftime("%Y%m%d_%H%M%S")
logger = logging.getLogger("CatCenterOnboarder")

COLUMN_ALIASES = {
    "ip": ["ip_address", "ipaddress", "ip", "management_ip", "mgmt_ip", "node_ip", "management_ip_address"],
    "hostname": ["hostname", "host_name", "caption", "nodename", "node_name", "sysname", "dns", "name"],
    "serial": ["serial_number", "serialnumber", "serial", "service_tag", "servicetag", "serial_no"],
    "device_type": ["device_type", "machinetype", "machine_type", "model", "vendor_model"],
    "site": ["site_hierarchy", "site", "catc_site", "catalyst_center_site"],
    "cli_profile": ["cli_profile", "cli_credential"],
    "snmp_profile": ["snmp_profile", "snmp_credential"],
}

INVENTORY_IN_PROGRESS = {"", "in progress", "synchronizing", "not started", "in_progress"}
INVENTORY_ASSIGNABLE = {"managed", "partial collection failure"}
DISCOVERY_FINISHED = {"complete", "completed", "aborted", "failed", "error"}

REPORT_FIELDS = ["Row", "IP", "Hostname", "Serial", "Device Type", "Site", "Status", "Detail",
                 "Discovery ID", "Device ID"]


class ApiError(Exception):
    def __init__(self, method: str, path: str, status: int, body: str):
        super().__init__(f"{method} {path} returned HTTP {status}: {body}")
        self.status = status


@dataclass
class Device:
    row: int
    ip: str
    hostname: str
    serials: List[str]
    device_type: str
    site: str
    cli_profile: str
    snmp_profile: str
    status: str = ""
    details: List[str] = field(default_factory=list)
    cli_id: Optional[str] = None
    snmp_id: Optional[str] = None
    site_id: Optional[str] = None
    discovery_id: str = ""
    device_id: str = ""

    def note(self, message: str) -> None:
        if message:
            self.details.append(message)

    def report_row(self) -> Dict[str, str]:
        return {
            "Row": str(self.row), "IP": self.ip, "Hostname": self.hostname,
            "Serial": " ".join(self.serials), "Device Type": self.device_type, "Site": self.site,
            "Status": self.status, "Detail": " | ".join(self.details),
            "Discovery ID": self.discovery_id, "Device ID": self.device_id,
        }


@dataclass
class DiscoveryJob:
    name: str
    ip_list: str
    cred_ids: List[str]
    devices: List[Device]
    discovery_id: str = ""
    started: float = 0.0


class CatalystCenterClient:
    """REST API wrapper for Cisco Catalyst Center with token refresh and retries."""

    TOKEN_REFRESH_SECONDS = 45 * 60
    RETRY_STATUSES = {429, 502, 503, 504}
    MAX_ATTEMPTS = 5

    def __init__(self, base_url: str, username: str, password: str, verify):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.session.verify = verify
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        self.token_time = 0.0
        self._site_cache: Dict[str, Tuple[Optional[str], str]] = {}
        self.authenticate()

    def authenticate(self) -> None:
        logger.info("Authenticating to Catalyst Center at %s ...", self.base_url)
        res = self.session.post(f"{self.base_url}/dna/system/api/v1/auth/token",
                                auth=(self.username, self.password), timeout=30)
        if not res.ok:
            raise ApiError("POST", "/dna/system/api/v1/auth/token", res.status_code, res.text[:300])
        token = res.json().get("Token")
        if not token:
            raise RuntimeError("Authentication response did not contain a token")
        self.session.headers["X-Auth-Token"] = token
        self.token_time = time.time()
        logger.info("Authentication successful.")

    def request(self, method: str, path: str, *, params=None, json_body=None,
                timeout: int = 60, allow_404: bool = False):
        if time.time() - self.token_time > self.TOKEN_REFRESH_SECONDS:
            self.authenticate()
        url = f"{self.base_url}{path}"
        reauthenticated = False
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                res = self.session.request(method, url, params=params, json=json_body, timeout=timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == self.MAX_ATTEMPTS:
                    raise
                logger.warning("%s %s failed (%s); retrying", method, path, e)
                time.sleep(min(2 ** attempt, 30))
                continue
            if res.status_code == 401 and not reauthenticated:
                self.authenticate()
                reauthenticated = True
                continue
            if res.status_code in self.RETRY_STATUSES and attempt < self.MAX_ATTEMPTS:
                try:
                    wait = int(res.headers.get("Retry-After", "0"))
                except ValueError:
                    wait = 0
                time.sleep(wait or min(2 ** attempt, 30))
                continue
            if res.status_code == 404 and allow_404:
                return None
            if not res.ok:
                raise ApiError(method, path, res.status_code, res.text[:500])
            return res.json() if res.content else {}
        raise ApiError(method, path, res.status_code, res.text[:500])

    # ----- Read-only calls -----

    def get_inventory(self) -> List[Dict]:
        devices: List[Dict] = []
        offset, limit = 1, 500
        while True:
            data = self.request("GET", "/dna/intent/api/v1/network-device",
                                params={"offset": offset, "limit": limit}).get("response") or []
            devices.extend(data)
            if len(data) < limit:
                return devices
            offset += limit

    def get_devices_by_ip(self, ips: List[str]) -> Dict[str, Dict]:
        found: Dict[str, Dict] = {}
        for chunk in chunked(ips, 40):
            data = self.request("GET", "/dna/intent/api/v1/network-device",
                                params={"managementIpAddress": chunk}).get("response") or []
            for dev in data:
                if dev.get("managementIpAddress"):
                    found[dev["managementIpAddress"]] = dev
        return found

    def get_credentials(self) -> Dict[str, Dict[str, str]]:
        """Return {"cli": {name_or_id: id}, "snmp": {...}}; ambiguous names map to ""."""
        creds: Dict[str, Dict[str, str]] = {"cli": {}, "snmp": {}}
        body = self.request("GET", "/dna/intent/api/v2/global-credential", allow_404=True)
        groups = (body or {}).get("response")
        if isinstance(groups, dict):
            sources = [("cli", groups.get("cliCredential") or []),
                       ("snmp", groups.get("snmpV2cRead") or []),
                       ("snmp", groups.get("snmpV3") or [])]
        else:
            # The v2 API is missing on releases before 2.3.5.
            sources = [(kind, self.request("GET", "/dna/intent/api/v1/global-credential",
                                           params={"credentialSubType": subtype}).get("response") or [])
                       for subtype, kind in (("CLI", "cli"), ("SNMPV2_READ_COMMUNITY", "snmp"),
                                             ("SNMPV3", "snmp"))]
        for kind, items in sources:
            for item in items:
                cred_id = item.get("id")
                if not cred_id:
                    continue
                creds[kind][cred_id] = cred_id
                for key in ("description", "comments"):
                    name = (item.get(key) or "").strip()
                    if name:
                        existing = creds[kind].get(name)
                        creds[kind][name] = cred_id if existing in (None, cred_id) else ""
        logger.info("Loaded %d CLI and %d SNMP credential entries.",
                    len(set(creds["cli"].values()) - {""}), len(set(creds["snmp"].values()) - {""}))
        return creds

    def resolve_site(self, hierarchy: str) -> Tuple[Optional[str], str]:
        """Return (site id, error message). Devices can only be assigned to buildings or floors."""
        if hierarchy in self._site_cache:
            return self._site_cache[hierarchy]
        try:
            body = self.request("GET", "/dna/intent/api/v1/sites",
                                params={"nameHierarchy": hierarchy}, allow_404=True)
            if body is None:
                result = self._resolve_site_legacy(hierarchy)
            else:
                sites = [(s.get("id"), s.get("nameHierarchy", ""), s.get("type", ""))
                         for s in body.get("response") or []]
                result = self._pick_site(hierarchy, sites)
        except ApiError as e:
            result = (None, f"Site lookup failed: {e}")
        self._site_cache[hierarchy] = result
        return result

    def _resolve_site_legacy(self, hierarchy: str) -> Tuple[Optional[str], str]:
        try:
            body = self.request("GET", "/dna/intent/api/v1/site", params={"name": hierarchy})
        except ApiError as e:
            if e.status in (400, 404):
                return None, f"Site '{hierarchy}' not found in Catalyst Center"
            raise
        sites = []
        for s in body.get("response") or []:
            site_type = ""
            for info in s.get("additionalInfo", []):
                site_type = (info.get("attributes") or {}).get("type", site_type)
            sites.append((s.get("id"), s.get("siteNameHierarchy", ""), site_type))
        return self._pick_site(hierarchy, sites)

    @staticmethod
    def _pick_site(hierarchy: str, sites: List[Tuple[str, str, str]]) -> Tuple[Optional[str], str]:
        exact = [s for s in sites if s[1] == hierarchy]
        if not exact:
            near = [s[1] for s in sites if s[1].lower() == hierarchy.lower()]
            if near:
                return None, f"Site name case mismatch: Catalyst Center has '{near[0]}'"
            return None, f"Site '{hierarchy}' not found in Catalyst Center (names are case-sensitive)"
        site_id, _, site_type = exact[0]
        if (site_type or "").lower() not in ("building", "floor"):
            return None, (f"Site '{hierarchy}' is of type '{site_type or 'unknown'}'; "
                          "devices can only be assigned to a building or floor")
        return site_id, ""

    def get_device_controllability(self) -> Optional[bool]:
        try:
            body = self.request("GET", "/dna/intent/api/v1/networkDevices/deviceControllability/settings",
                                allow_404=True)
        except ApiError:
            return None
        if not body:
            return None
        return (body.get("response") or {}).get("deviceControllability")

    # ----- Task helpers -----

    def wait_for_task(self, task_id: str, timeout: int = 600, poll: int = 5) -> Dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = self.request("GET", f"/dna/intent/api/v1/task/{task_id}").get("response") or {}
            if task.get("isError"):
                raise RuntimeError(task.get("failureReason") or task.get("progress") or "Task failed")
            if task.get("endTime"):
                return task
            time.sleep(poll)
        raise TimeoutError(f"Task {task_id} did not finish within {timeout}s")

    # ----- Discovery -----

    def start_discovery(self, job: DiscoveryJob, timeout: int, retry: int) -> str:
        payload = {
            "name": job.name,
            "discoveryType": "Multi Range",
            "ipAddressList": job.ip_list,
            "protocolOrder": "ssh",
            "timeout": timeout,
            "retry": retry,
            "globalCredentialIdList": job.cred_ids,
            "preferredMgmtIPMethod": "None",
        }
        task_id = ((self.request("POST", "/dna/intent/api/v1/discovery", json_body=payload)
                    .get("response") or {}).get("taskId"))
        if not task_id:
            raise RuntimeError("Catalyst Center did not return a task ID for the discovery")
        # The create task reports the new discovery ID in its "progress" field.
        deadline = time.time() + 180
        while time.time() < deadline:
            task = self.request("GET", f"/dna/intent/api/v1/task/{task_id}").get("response") or {}
            if task.get("isError"):
                raise RuntimeError(task.get("failureReason") or task.get("progress") or "Discovery task failed")
            progress = str(task.get("progress") or "").strip()
            if progress.isdigit():
                return progress
            if task.get("endTime"):
                break
            time.sleep(3)
        discovery_id = self.find_discovery_id(job.name)
        if not discovery_id:
            raise RuntimeError(f"Could not determine the discovery ID for job {job.name}")
        return discovery_id

    def find_discovery_id(self, name: str) -> Optional[str]:
        count = self.request("GET", "/dna/intent/api/v1/discovery/count").get("response", 0) or 0
        start = max(1, int(count) - 499)
        for item in self.request("GET", f"/dna/intent/api/v1/discovery/{start}/500").get("response") or []:
            if item.get("name") == name:
                return str(item.get("id"))
        return None

    def get_discovery(self, discovery_id: str) -> Dict:
        return self.request("GET", f"/dna/intent/api/v1/discovery/{discovery_id}").get("response") or {}

    def get_discovery_devices(self, discovery_id: str) -> List[Dict]:
        devices: List[Dict] = []
        start, page = 1, 500
        while True:
            data = self.request("GET", f"/dna/intent/api/v1/discovery/{discovery_id}/network-device/{start}/{page}"
                                ).get("response") or []
            devices.extend(data)
            if len(data) < page:
                return devices
            start += page

    def delete_discovery(self, discovery_id: str) -> None:
        self.request("DELETE", f"/dna/intent/api/v1/discovery/{discovery_id}")

    # ----- Site assignment -----

    def assign_to_site(self, site_id: str, devices: List[Device]) -> Tuple[bool, str]:
        try:
            body = self.request("POST", "/dna/intent/api/v1/networkDevices/assignToSite/apply",
                                json_body={"deviceIds": [d.device_id for d in devices], "siteId": site_id},
                                allow_404=True)
            if body is None:
                return self._assign_to_site_legacy(site_id, devices)
            task_id = (body.get("response") or {}).get("taskId")
            if not task_id:
                return False, f"Unexpected response from site assignment API: {body}"
            self.wait_for_task(task_id, timeout=900)
            return True, ""
        except Exception as e:
            return False, f"Site assignment failed: {e}"

    def _assign_to_site_legacy(self, site_id: str, devices: List[Device]) -> Tuple[bool, str]:
        body = self.request("POST", f"/dna/intent/api/v1/assign-device-to-site/{site_id}/device",
                            json_body={"device": [{"ip": d.ip} for d in devices]})
        status_url = body.get("executionStatusUrl")
        if not status_url:
            return False, f"Unexpected response from legacy site assignment API: {body}"
        deadline = time.time() + 900
        while time.time() < deadline:
            status = self.request("GET", status_url)
            state = (status.get("status") or "").upper()
            if state == "SUCCESS":
                return True, ""
            if state == "FAILURE":
                return False, f"Site assignment failed: {status.get('bapiError') or status}"
            time.sleep(5)
        return False, "Site assignment did not finish within 900s"


# ----- Input handling -----

def normalize_header(header: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (header or "").strip().lower()).strip("_")


def read_table(path: str) -> List[Dict[str, str]]:
    """Read a CSV or XLSX file into a list of dicts keyed by normalized header."""
    if path.lower().endswith((".xlsx", ".xlsm")):
        try:
            import openpyxl
        except ImportError:
            sys.exit("Reading .xlsx files requires openpyxl (pip install openpyxl), or save the sheet as CSV.")
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = workbook.active.iter_rows(values_only=True)
        header = next(rows, None) or []
        keys = [normalize_header(str(h)) if h is not None else "" for h in header]
        table = []
        for values in rows:
            if values is None or all(v is None for v in values):
                continue
            table.append({k: ("" if v is None else str(v)).strip() for k, v in zip(keys, values) if k})
        workbook.close()
        return table
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{normalize_header(k): (v or "").strip() for k, v in row.items() if k is not None}
                for row in csv.DictReader(f)]


def pick(row: Dict[str, str], key: str) -> str:
    for alias in COLUMN_ALIASES[key]:
        if row.get(alias):
            return row[alias]
    return ""


def split_serials(value: str) -> List[str]:
    return [s.upper() for s in re.split(r"[\s,;]+", value or "") if s]


def short_hostname(name: str) -> str:
    name = (name or "").strip().lower()
    try:
        ipaddress.ip_address(name)
        return ""
    except ValueError:
        return name.split(".")[0]


def load_devices(path: str, default_cli: str, default_snmp: str) -> List[Device]:
    table = read_table(path)
    if table and not any(pick(r, "ip") for r in table):
        sys.exit(f"No IP address column found in {path}. Expected one of: {', '.join(COLUMN_ALIASES['ip'])}")
    devices = []
    for index, row in enumerate(table, start=2):
        devices.append(Device(
            row=index,
            ip=pick(row, "ip"),
            hostname=pick(row, "hostname"),
            serials=split_serials(pick(row, "serial")),
            device_type=pick(row, "device_type"),
            site=pick(row, "site").strip("/"),
            cli_profile=pick(row, "cli_profile") or default_cli,
            snmp_profile=pick(row, "snmp_profile") or default_snmp,
        ))
    return devices


def load_serial_filter(path: str) -> set:
    table = read_table(path)
    serials = set()
    for row in table:
        serials.update(split_serials(pick(row, "serial")))
    if not serials:
        sys.exit(f"No serial number column found in {path}. Expected one of: {', '.join(COLUMN_ALIASES['serial'])}")
    return serials


def chunked(items: List, size: int) -> Iterable[List]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ----- Pre-checks -----

def ping(ip: str, timeout_s: int = 2) -> bool:
    system = platform.system().lower()
    if system == "windows":
        cmd = ["ping", "-n", "1", "-w", str(timeout_s * 1000), ip]
    elif system == "darwin":
        cmd = ["ping", "-c", "1", "-W", str(timeout_s * 1000), ip]
    else:
        cmd = ["ping", "-c", "1", "-W", str(timeout_s), ip]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout_s + 5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if system == "windows":
        # Windows ping exits 0 on "Destination host unreachable" replies; a real echo reply has a TTL.
        return res.returncode == 0 and b"ttl=" in res.stdout.lower()
    return res.returncode == 0


def classify(devices: List[Device], inventory: List[Dict], creds: Dict[str, Dict[str, str]],
             client: CatalystCenterClient) -> None:
    by_ip, by_serial, by_host = {}, {}, {}
    for dev in inventory:
        if dev.get("managementIpAddress"):
            by_ip[dev["managementIpAddress"]] = dev
        for serial in split_serials(dev.get("serialNumber", "")):
            by_serial[serial] = dev
        host = short_hostname(dev.get("hostname", ""))
        if host:
            by_host[host] = dev

    seen_ips: Dict[str, int] = {}
    for d in devices:
        if d.status:
            continue
        if not d.ip:
            d.status = "Invalid Input"
            d.note("Missing IP address")
            continue
        try:
            d.ip = str(ipaddress.ip_address(d.ip))
        except ValueError:
            d.status = "Invalid Input"
            d.note(f"'{d.ip}' is not a valid IP address")
            continue
        if d.ip in seen_ips:
            d.status = "Duplicate In Input"
            d.note(f"Same IP as row {seen_ips[d.ip]}")
            continue
        seen_ips[d.ip] = d.row

        match, how = by_ip.get(d.ip), "management IP"
        if not match:
            match, how = next(((by_serial[s], "serial number") for s in d.serials if s in by_serial), (None, ""))
        if not match and short_hostname(d.hostname) in by_host:
            match, how = by_host[short_hostname(d.hostname)], "hostname"
        if match:
            d.status = "Already Managed"
            d.device_id = match.get("id", "")
            d.note(f"Matched by {how}: {match.get('hostname', 'N/A')} ({match.get('managementIpAddress', 'N/A')})")
            continue

        problems = []
        for kind, profile, label in (("cli", d.cli_profile, "CLI"), ("snmp", d.snmp_profile, "SNMP")):
            if not profile:
                problems.append(f"No {label} credential profile (set the column or --default-{kind}-profile)")
                continue
            cred_id = creds[kind].get(profile)
            if cred_id is None:
                problems.append(f"{label} credential '{profile}' not found in Catalyst Center global credentials")
            elif cred_id == "":
                problems.append(f"{label} credential name '{profile}' is used by more than one credential; use its ID")
            elif kind == "cli":
                d.cli_id = cred_id
            else:
                d.snmp_id = cred_id

        if d.site:
            d.site_id, error = client.resolve_site(d.site)
            if error:
                problems.append(error)
        else:
            d.note("No site in input; device will be onboarded but not assigned to a site")

        if problems:
            d.status = "Blocked"
            for p in problems:
                d.note(p)
        else:
            d.status = "Ready"


def run_ping_checks(devices: List[Device], mode: str) -> None:
    targets = [d for d in devices if d.status == "Ready"]
    if mode == "off" or not targets:
        return
    logger.info("Pinging %d candidates from this machine (mode: %s) ...", len(targets), mode)
    with ThreadPoolExecutor(max_workers=32) as pool:
        results = list(pool.map(lambda d: ping(d.ip), targets))
    for d, ok in zip(targets, results):
        if ok:
            continue
        if mode == "enforce":
            d.status = "Unreachable From Script Host"
            d.note("No ICMP reply from the machine running the script; discovery skipped (--ping enforce)")
        else:
            d.note("Warning: no ICMP reply from the machine running the script")


# ----- Discovery and onboarding -----

def build_jobs(devices: List[Device], max_ranges: int, max_ips: int) -> List[DiscoveryJob]:
    groups: Dict[Tuple[str, str], List[Device]] = {}
    for d in devices:
        groups.setdefault((d.cli_id, d.snmp_id), []).append(d)

    jobs: List[DiscoveryJob] = []
    for (cli_id, snmp_id), group in groups.items():
        by_ip = {d.ip: d for d in group}
        ranges: List[List] = []
        for addr in sorted((ipaddress.ip_address(ip) for ip in by_ip), key=lambda a: (a.version, int(a))):
            last = ranges[-1] if ranges else None
            if (last and addr.version == last[1].version and int(addr) == int(last[1]) + 1
                    and len(last[2]) < max_ips):
                last[1] = addr
                last[2].append(by_ip[str(addr)])
            else:
                ranges.append([addr, addr, [by_ip[str(addr)]]])

        batch: List[List] = []
        for r in ranges + [None]:
            if r is None or len(batch) >= max_ranges or (batch and sum(len(b[2]) for b in batch) + len(r[2]) > max_ips):
                if batch:
                    jobs.append(DiscoveryJob(
                        name=f"SW_Onboard_{RUN_ID}_{len(jobs) + 1:03d}",
                        ip_list=",".join(f"{b[0]}-{b[1]}" for b in batch),
                        cred_ids=[cli_id, snmp_id],
                        devices=[d for b in batch for d in b[2]],
                    ))
                batch = []
            if r is not None:
                batch.append(r)
    return jobs


def record_discovery_results(client: CatalystCenterClient, job: DiscoveryJob, timed_out: bool) -> None:
    found: Dict[str, Dict] = {}
    try:
        for item in client.get_discovery_devices(job.discovery_id):
            if item.get("managementIpAddress"):
                found[item["managementIpAddress"]] = item
    except Exception as e:
        logger.error("Could not read results for discovery %s: %s", job.discovery_id, e)

    for d in job.devices:
        d.discovery_id = job.discovery_id
        item = found.get(d.ip)
        if not item:
            d.status = "Discovery Failed"
            d.note("Discovery timed out before this device was reported" if timed_out else
                   "Device not found by discovery; check reachability from Catalyst Center to the device")
            continue
        reachability = item.get("reachabilityStatus") or "Unknown"
        if reachability.lower() != "success":
            d.status = "Discovery Failed"
            d.note(f"Reachability: {reachability}")
            d.note(item.get("reachabilityFailureReason") or "")
            d.note(f"CLI: {item.get('cliStatus', 'N/A')}, SNMP: {item.get('snmpStatus', 'N/A')}")
            continue
        d.status = "Discovered"
        d.device_id = item.get("id", "")


def run_discoveries(client: CatalystCenterClient, jobs: List[DiscoveryJob], args) -> None:
    pending, active = list(jobs), []
    total, done = len(jobs), 0
    while pending or active:
        while pending and len(active) < args.parallel_jobs:
            job = pending.pop(0)
            try:
                job.discovery_id = client.start_discovery(job, args.discovery_ssh_timeout, args.discovery_retry)
                job.started = time.time()
                active.append(job)
                logger.info("Started %s (discovery %s): %d device(s) [%s]",
                            job.name, job.discovery_id, len(job.devices), job.ip_list)
            except Exception as e:
                done += 1
                logger.error("Could not start %s: %s", job.name, e)
                for d in job.devices:
                    d.status = "Discovery Failed"
                    d.note(f"Could not start discovery job: {e}")
        if not active:
            continue
        time.sleep(args.poll_interval)
        for job in list(active):
            try:
                info = client.get_discovery(job.discovery_id)
            except Exception as e:
                logger.warning("Could not poll discovery %s: %s", job.discovery_id, e)
                info = {}
            condition = (info.get("discoveryCondition") or "").lower()
            timed_out = time.time() - job.started > args.discovery_timeout
            if condition not in DISCOVERY_FINISHED and not timed_out:
                continue
            active.remove(job)
            done += 1
            record_discovery_results(client, job, timed_out and condition not in DISCOVERY_FINISHED)
            ok = sum(1 for d in job.devices if d.status == "Discovered")
            logger.info("Finished %s (%d/%d jobs): %d of %d device(s) discovered",
                        job.name, done, total, ok, len(job.devices))
            if args.cleanup_discoveries:
                try:
                    client.delete_discovery(job.discovery_id)
                except Exception as e:
                    logger.warning("Could not delete discovery %s: %s", job.discovery_id, e)


def wait_for_inventory(client: CatalystCenterClient, devices: List[Device], timeout: int, poll: int) -> None:
    pending = {d.ip: d for d in devices}
    if not pending:
        return
    logger.info("Waiting for inventory collection on %d device(s) (up to %ds) ...", len(pending), timeout)
    deadline = time.time() + timeout
    while pending:
        try:
            found = client.get_devices_by_ip(list(pending))
        except Exception as e:
            logger.warning("Inventory poll failed: %s", e)
            found = {}
        for ip, inv in found.items():
            status = (inv.get("collectionStatus") or "").strip()
            if status.lower() in INVENTORY_IN_PROGRESS:
                continue
            d = pending.pop(ip)
            d.device_id = inv.get("id") or d.device_id
            if status.lower() in INVENTORY_ASSIGNABLE:
                d.status = "Managed"
                if status.lower() != "managed":
                    d.note(f"Inventory collection status: {status}")
            else:
                d.status = "Discovered - Inventory Issue"
                d.note(f"Inventory collection status: {status}; site not assigned")
        if not pending:
            return
        if time.time() > deadline:
            for d in pending.values():
                d.status = "Discovered - Sync Pending"
                d.note("Inventory collection still running at timeout; site not assigned, assign it manually")
            return
        time.sleep(poll)


def assign_sites(client: CatalystCenterClient, devices: List[Device]) -> None:
    by_site: Dict[str, List[Device]] = {}
    for d in devices:
        if d.site_id and d.device_id:
            by_site.setdefault(d.site_id, []).append(d)
        elif not d.site:
            d.note("Assign to a site manually")
    for site_id, group in by_site.items():
        for chunk in chunked(group, 50):
            ok, error = client.assign_to_site(site_id, chunk)
            for d in chunk:
                if ok:
                    d.status = "Managed - Site Assigned"
                    d.note(f"Assigned to {d.site}")
                else:
                    d.status = "Managed - Site Assignment Failed"
                    d.note(error)
            logger.info("Site %s: %s for %d device(s)", group[0].site, "assigned" if ok else "FAILED", len(chunk))


# ----- Reporting -----

def write_report(path: str, devices: List[Device]) -> None:
    with open(path, mode="w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        writer.writerows(d.report_row() for d in sorted(devices, key=lambda d: d.row))


def log_summary(devices: List[Device]) -> None:
    counts: Dict[str, int] = {}
    for d in devices:
        counts[d.status] = counts.get(d.status, 0) + 1
    logger.info("Summary:")
    for status, count in sorted(counts.items(), key=lambda kv: -kv[1]):
        logger.info("  %-35s %d", status, count)


def setup_logging(log_file: str) -> None:
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(log_file, encoding="utf-8")):
        handler.setFormatter(formatter)
        logger.addHandler(handler)


ENV_KEYS = ("DNAC_HOST", "DNAC_USER", "DNAC_PASSWORD", "DNAC_CA_BUNDLE", "DNAC_VERIFY_SSL",
            "DNAC_DEFAULT_CLI_PROFILE", "DNAC_DEFAULT_SNMP_PROFILE")


def find_env_file(explicit: Optional[str]) -> Optional[str]:
    if explicit:
        if not os.path.isfile(explicit):
            sys.exit(f"Environment file not found: {explicit}")
        return explicit
    for candidate in (os.path.join(os.getcwd(), ".env"),
                      os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
        if os.path.isfile(candidate):
            return candidate
    return None


def load_env_file(path: str) -> List[str]:
    """Load KEY=VALUE lines into os.environ. Variables already set in the environment take precedence."""
    loaded = []
    with open(path, encoding="utf-8-sig") as f:
        for number, line in enumerate(f, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                sys.exit(f"{path} line {number}: expected KEY=VALUE")
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            if key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Bulk-onboard switches and routers from a SolarWinds export into Cisco Catalyst Center.",
        epilog="Connection settings can come from a .env file (see .env.example), environment variables "
               "(DNAC_HOST, DNAC_USER, DNAC_PASSWORD), or the command line; the command line wins. "
               "Always run with --dry-run first.")
    p.add_argument("--input", "--csv", dest="input", required=True,
                   help="SolarWinds export (CSV or XLSX) with IP, hostname and optional serial/site/credential columns")
    p.add_argument("--host", default="", help="Catalyst Center FQDN or IP (or a full https:// URL) (default: $DNAC_HOST)")
    p.add_argument("--user", default="", help="Catalyst Center username (default: $DNAC_USER)")
    p.add_argument("--env-file", metavar="FILE",
                   help="Settings file with DNAC_HOST, DNAC_USER, DNAC_PASSWORD, ... "
                        "(default: .env in the current folder, then next to this script)")
    p.add_argument("--dry-run", action="store_true", help="Read-only: validate and report, no discovery or site changes")
    p.add_argument("--yes", action="store_true", help="Skip the confirmation prompt before a live run")

    scope = p.add_argument_group("scope")
    scope.add_argument("--only-serials", metavar="FILE",
                       help="CSV/XLSX with a serial number column; only devices with a matching serial are processed")
    scope.add_argument("--site-filter", metavar="PREFIX",
                       help="Only process devices whose site hierarchy starts with PREFIX (for site-by-site waves)")
    scope.add_argument("--max-devices", type=int, metavar="N",
                       help="Discover at most N devices in this run (wave size); re-run for the next wave")
    scope.add_argument("--default-cli-profile", default="", help="CLI credential name used when the row has none")
    scope.add_argument("--default-snmp-profile", default="", help="SNMP credential name used when the row has none")

    disc = p.add_argument_group("discovery")
    disc.add_argument("--ping", choices=["warn", "enforce", "off"], default="warn",
                      help="Ping candidates from this machine: warn only (default), skip unreachable, or don't ping")
    disc.add_argument("--parallel-jobs", type=int, default=2, help="Discovery jobs running at once (default 2)")
    disc.add_argument("--max-ranges-per-job", type=int, default=8,
                      help="IP ranges per discovery job (default 8, same as the GUI limit)")
    disc.add_argument("--max-ips-per-job", type=int, default=64, help="Devices per discovery job (default 64)")
    disc.add_argument("--discovery-ssh-timeout", type=int, default=5, help="Per-device timeout in seconds (default 5)")
    disc.add_argument("--discovery-retry", type=int, default=2, help="Per-device retries (default 2)")
    disc.add_argument("--discovery-timeout", type=int, default=1800, help="Max seconds per discovery job (default 1800)")
    disc.add_argument("--sync-timeout", type=int, default=1800,
                      help="Max seconds to wait for inventory collection before site assignment (default 1800)")
    disc.add_argument("--poll-interval", type=int, default=15, help="Seconds between status polls (default 15)")
    disc.add_argument("--cleanup-discoveries", action="store_true",
                      help="Delete discovery jobs after reading their results (devices stay in inventory)")

    tls = p.add_argument_group("TLS")
    tls.add_argument("--ca-bundle", metavar="PEM", help="Verify the Catalyst Center certificate with this CA bundle")
    tls.add_argument("--verify-ssl", action="store_true", help="Verify the certificate with the system trust store")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    log_file = f"catalyst_center_onboarding_{RUN_ID}.log"
    report_file = f"catalyst_center_onboarding_audit_{RUN_ID}.csv"
    setup_logging(log_file)
    logger.info("Catalyst Center onboarding script v%s (%s, Python %s) - %s",
                __version__, platform.system(), platform.python_version(),
                "DRY RUN (read-only)" if args.dry_run else "LIVE RUN")

    env_file = find_env_file(args.env_file)
    if env_file:
        loaded = [k for k in load_env_file(env_file) if k in ENV_KEYS and os.environ[k]]
        logger.info("Settings file %s: loaded %s", env_file, ", ".join(loaded) or "no DNAC_* settings")
        if os.name == "posix" and os.stat(env_file).st_mode & 0o077 and "DNAC_PASSWORD" in loaded:
            logger.warning("%s contains a password and is readable by other users; run: chmod 600 %s",
                           env_file, env_file)
    args.host = args.host or os.getenv("DNAC_HOST", "").strip()
    if not args.host:
        logger.error("No Catalyst Center host: use --host or set DNAC_HOST in the .env file.")
        return 2
    args.user = args.user or os.getenv("DNAC_USER", "").strip()
    args.ca_bundle = args.ca_bundle or os.getenv("DNAC_CA_BUNDLE", "").strip() or None
    args.verify_ssl = args.verify_ssl or env_flag("DNAC_VERIFY_SSL")
    args.default_cli_profile = args.default_cli_profile or os.getenv("DNAC_DEFAULT_CLI_PROFILE", "").strip()
    args.default_snmp_profile = args.default_snmp_profile or os.getenv("DNAC_DEFAULT_SNMP_PROFILE", "").strip()

    devices = load_devices(args.input, args.default_cli_profile, args.default_snmp_profile)
    logger.info("Loaded %d rows from %s", len(devices), args.input)

    if args.only_serials:
        wanted = load_serial_filter(args.only_serials)
        in_scope = [d for d in devices if wanted.intersection(d.serials)]
        seen = {s for d in devices for s in d.serials}
        missing = sorted(wanted - seen)
        logger.info("Serial filter: %d serials in %s, %d matching rows in the input, %d serials not in the input",
                    len(wanted), args.only_serials, len(in_scope), len(missing))
        if missing:
            missing_file = f"serials_not_in_input_{RUN_ID}.csv"
            with open(missing_file, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([["Serial Number"]] + [[s] for s in missing])
            logger.info("Serials with no matching row in the input written to %s", missing_file)
        devices = in_scope

    if args.site_filter:
        prefix = args.site_filter.strip("/").lower()
        devices = [d for d in devices if d.site.lower().startswith(prefix)]
        logger.info("Site filter '%s': %d rows in scope", args.site_filter, len(devices))

    if not devices:
        logger.warning("Nothing to process.")
        return 0

    user = args.user or input("Catalyst Center username: ").strip()
    password = os.getenv("DNAC_PASSWORD") or getpass.getpass("Catalyst Center password: ")
    verify = args.ca_bundle or args.verify_ssl
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        logger.warning("TLS certificate verification is disabled (use --ca-bundle or --verify-ssl to enable).")
    base_url = args.host if "://" in args.host else f"https://{args.host}"

    try:
        client = CatalystCenterClient(base_url, user, password, verify)
        inventory = client.get_inventory()
        logger.info("Catalyst Center inventory: %d devices", len(inventory))
        creds = client.get_credentials()
        controllability = client.get_device_controllability()
        if controllability:
            logger.warning("Device Controllability is ENABLED: Catalyst Center will push configuration to devices "
                           "at discovery and site assignment. Run live waves inside a change window.")

        classify(devices, inventory, creds, client)
        run_ping_checks(devices, args.ping)

        ready = [d for d in devices if d.status == "Ready"]
        if args.max_devices is not None and len(ready) > args.max_devices:
            for d in ready[args.max_devices:]:
                d.status = "Deferred"
                d.note(f"Outside this wave (--max-devices {args.max_devices}); re-run to continue")
            ready = ready[:args.max_devices]

        if args.dry_run or not ready:
            for d in ready:
                d.status = "Ready (Dry-Run)" if args.dry_run else d.status
            jobs = build_jobs(ready, args.max_ranges_per_job, args.max_ips_per_job)
            logger.info("%d device(s) ready; a live run would create %d discovery job(s).", len(ready), len(jobs))
            return 0

        jobs = build_jobs(ready, args.max_ranges_per_job, args.max_ips_per_job)
        logger.info("%d device(s) ready for onboarding in %d discovery job(s).", len(ready), len(jobs))
        if not args.yes:
            answer = input(f"Start discovery of {len(ready)} device(s) on {base_url}? Type YES to continue: ")
            if answer.strip() != "YES":
                for d in ready:
                    d.status = "Ready (Not Run)"
                    d.note("Live run cancelled at the confirmation prompt")
                logger.info("Cancelled by user.")
                return 1

        run_discoveries(client, jobs, args)
        wait_for_inventory(client, [d for d in ready if d.status == "Discovered"], args.sync_timeout,
                           args.poll_interval)
        assign_sites(client, [d for d in ready if d.status == "Managed"])
        return 0
    except KeyboardInterrupt:
        logger.error("Interrupted. Discovery jobs already started keep running on Catalyst Center.")
        return 130
    except (ApiError, requests.RequestException, RuntimeError) as e:
        logger.error("Aborting: %s", e)
        return 2
    finally:
        for d in devices:
            if not d.status:
                d.status = "Not Processed"
        write_report(report_file, devices)
        log_summary(devices)
        logger.info("Audit report: %s | Log: %s", report_file, log_file)


if __name__ == "__main__":
    sys.exit(main())
