#!/usr/bin/env python3
"""Minimal HTTP mock of the Catalyst Center APIs used by catcenter_onboarding.py.

Run standalone for manual testing:  python3 tests/mock_catc.py 8765
then point the script at it with:    --host http://127.0.0.1:8765
"""
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SITES = {"Global/Lab/BLD1": ("site-bld1", "building"), "Global/Lab": ("site-area", "area")}
REACHABLE = {"10.0.0.10", "10.0.0.11"}
INVENTORY = []
DISCOVERIES = {}
TASKS = {}


def reset():
    """Restore the initial mock state (one managed device, no discoveries)."""
    INVENTORY[:] = [{"id": "dev-1", "managementIpAddress": "10.0.0.1", "hostname": "lab-sw-1.corp.local",
                     "serialNumber": "FOC111", "collectionStatus": "Managed"}]
    DISCOVERIES.clear()
    TASKS.clear()


reset()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/dna/system/api/v1/auth/token":
            return self.send({"Token": "tok"})
        if path == "/dna/intent/api/v1/discovery":
            b = self.body()
            did = str(len(DISCOVERIES) + 100)
            ips = []
            for rng in b["ipAddressList"].split(","):
                start, end = rng.split("-")
                a, z = int(start.split(".")[-1]), int(end.split(".")[-1])
                prefix = start.rsplit(".", 1)[0]
                ips += [f"{prefix}.{i}" for i in range(a, z + 1)]
            DISCOVERIES[did] = {"name": b["name"], "ips": ips}
            TASKS["t" + did] = {"progress": did, "endTime": 1}
            return self.send({"response": {"taskId": "t" + did}})
        if path == "/dna/intent/api/v1/networkDevices/assignToSite/apply":
            TASKS["assign"] = {"progress": "done", "endTime": 1}
            return self.send({"response": {"taskId": "assign"}})
        self.send({"error": path}, 404)

    def do_DELETE(self):
        self.send({"response": {}})

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path == "/dna/intent/api/v1/network-device":
            if "managementIpAddress" in q:
                return self.send({"response": [d for d in INVENTORY if d["managementIpAddress"] in q["managementIpAddress"]]})
            return self.send({"response": INVENTORY})
        if path == "/dna/intent/api/v2/global-credential":
            return self.send({"response": {"cliCredential": [{"id": "cli-1", "description": "dnac_cli"}],
                                           "snmpV2cRead": [],
                                           "snmpV3": [{"id": "snmp-1", "description": "DNACAES128_SNMP"}]}})
        if path == "/dna/intent/api/v1/sites":
            name = q.get("nameHierarchy", [""])[0]
            hits = [{"id": i, "nameHierarchy": n, "type": t} for n, (i, t) in SITES.items() if n.lower() == name.lower()]
            return self.send({"response": hits})
        if path == "/dna/intent/api/v1/networkDevices/deviceControllability/settings":
            return self.send({"response": {"deviceControllability": True}})
        m = re.match(r"/dna/intent/api/v1/task/(.+)", path)
        if m:
            return self.send({"response": TASKS[m.group(1)]})
        m = re.match(r"/dna/intent/api/v1/discovery/(\d+)/network-device/\d+/\d+", path)
        if m:
            res = []
            for ip in DISCOVERIES[m.group(1)]["ips"]:
                ok = ip in REACHABLE
                res.append({"managementIpAddress": ip, "id": "new-" + ip if ok else "",
                            "reachabilityStatus": "Success" if ok else "Unreachable",
                            "cliStatus": "Success" if ok else "Not Checked", "snmpStatus": "Success" if ok else "Not Checked"})
                if ok and not any(d["managementIpAddress"] == ip for d in INVENTORY):
                    INVENTORY.append({"id": "new-" + ip, "managementIpAddress": ip, "hostname": ip,
                                      "collectionStatus": "Managed"})
            # Real Catalyst Center returns "response": null when a discovery found no devices.
            return self.send({"response": res if any(r["id"] for r in res) else None})
        m = re.match(r"/dna/intent/api/v1/discovery/(\d+)$", path)
        if m:
            return self.send({"response": {"discoveryCondition": "Complete"}})
        self.send({"error": path}, 404)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8765), Handler).serve_forever()
