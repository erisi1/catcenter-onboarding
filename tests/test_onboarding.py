"""End-to-end and unit tests for catcenter_onboarding.py against the local Catalyst Center mock.

Run with:  python3 -m unittest discover -s tests -v
"""
import csv
import glob
import ipaddress
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "catcenter_onboarding.py")
MIXED_INPUT = os.path.join(HERE, "mock_input.csv")
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import catcenter_onboarding as onboarding  # noqa: E402
import mock_catc  # noqa: E402


class MockServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), mock_catc.Handler)
        cls.host = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        mock_catc.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # An empty settings file keeps any developer .env next to the script out of the tests.
        self.env_file = self.write("empty.env", "")

    def write(self, name, content):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def run_script(self, *args, env_file=None, extra_env=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("DNAC_")}
        env.update({"DNAC_USER": "tester", "DNAC_PASSWORD": "secret"})
        env.update(extra_env or {})
        cmd = [sys.executable, SCRIPT, "--env-file", env_file or self.env_file,
               "--ping", "off", "--poll-interval", "1", *args]
        proc = subprocess.run(cmd, cwd=self.tmp.name, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
        reports = sorted(glob.glob(os.path.join(self.tmp.name, "catalyst_center_onboarding_audit_*.csv")))
        rows = []
        if reports:
            with open(reports[-1], newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            for path in reports:
                os.remove(path)
        return proc, {r["Row"]: r for r in rows}


class ClassificationTests(MockServerTest):
    def test_dry_run_classifies_every_row(self):
        proc, rows = self.run_script("--input", MIXED_INPUT, "--host", self.host, "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        expected = {
            "2": "Already Managed",      # matched by IP
            "3": "Already Managed",      # matched by hostname (case and domain ignored)
            "4": "Ready (Dry-Run)",
            "5": "Ready (Dry-Run)",      # no site
            "6": "Ready (Dry-Run)",
            "7": "Blocked",              # unknown CLI credential
            "8": "Blocked",              # area, not building/floor
            "9": "Blocked",              # site name case mismatch
            "10": "Duplicate In Input",
            "11": "Invalid Input",
        }
        self.assertEqual({k: v["Status"] for k, v in rows.items()}, expected)
        self.assertIn("Matched by hostname", rows["3"]["Detail"])
        self.assertIn("'wrong_cli' not found", rows["7"]["Detail"])
        self.assertIn("type 'area'", rows["8"]["Detail"])
        self.assertIn("case mismatch", rows["9"]["Detail"])
        self.assertEqual(mock_catc.DISCOVERIES, {}, "a dry run must not start discoveries")


class LiveRunTests(MockServerTest):
    def test_live_run_onboards_and_rerun_skips(self):
        proc, rows = self.run_script("--input", MIXED_INPUT, "--host", self.host, "--yes",
                                     "--cleanup-discoveries")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(rows["4"]["Status"], "Managed - Site Assigned")
        self.assertEqual(rows["5"]["Status"], "Managed")
        self.assertEqual(rows["6"]["Status"], "Discovery Failed")
        self.assertIn("Reachability: Unreachable", rows["6"]["Detail"])

        proc, rows = self.run_script("--input", MIXED_INPUT, "--host", self.host, "--dry-run")
        self.assertEqual(rows["4"]["Status"], "Already Managed")
        self.assertEqual(rows["5"]["Status"], "Already Managed")
        self.assertEqual(rows["6"]["Status"], "Ready (Dry-Run)")

    def test_discovery_with_no_devices_found(self):
        path = self.write("dead.csv", "ip_address,hostname,cli_profile,snmp_profile\n"
                                      "10.0.0.12,dead,dnac_cli,DNACAES128_SNMP\n")
        proc, rows = self.run_script("--input", path, "--host", self.host, "--yes")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("[ERROR]", proc.stdout)
        self.assertEqual(rows["2"]["Status"], "Discovery Failed")
        self.assertIn("Device not found by discovery", rows["2"]["Detail"])

    def test_max_devices_defers_the_rest(self):
        proc, rows = self.run_script("--input", MIXED_INPUT, "--host", self.host, "--yes", "--max-devices", "1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        statuses = [rows[r]["Status"] for r in ("4", "5", "6")]
        self.assertEqual(statuses, ["Managed - Site Assigned", "Deferred", "Deferred"])

    def test_confirmation_prompt_requires_uppercase_yes(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("DNAC_")}
        env.update({"DNAC_USER": "tester", "DNAC_PASSWORD": "secret"})
        proc = subprocess.run([sys.executable, SCRIPT, "--env-file", self.env_file, "--ping", "off",
                               "--input", MIXED_INPUT, "--host", self.host],
                              cwd=self.tmp.name, env=env, input="Yes\n",
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Cancelled by user", proc.stdout)
        self.assertEqual(mock_catc.DISCOVERIES, {})


class EnvFileTests(MockServerTest):
    def test_settings_from_env_file(self):
        env_file = self.write("lab.env", f'export DNAC_HOST="{self.host}"\n'
                                         "DNAC_DEFAULT_CLI_PROFILE=dnac_cli\n"
                                         "DNAC_DEFAULT_SNMP_PROFILE=DNACAES128_SNMP  # comment\n")
        path = self.write("min.csv", "ip_address,hostname\n10.0.0.1,lab-sw-1\n10.0.0.10,new-sw-10\n")
        proc, rows = self.run_script("--input", path, "--dry-run", env_file=env_file)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("loaded DNAC_HOST, DNAC_DEFAULT_CLI_PROFILE, DNAC_DEFAULT_SNMP_PROFILE", proc.stdout)
        self.assertEqual(rows["2"]["Status"], "Already Managed")
        self.assertEqual(rows["3"]["Status"], "Ready (Dry-Run)")

    def test_command_line_overrides_env_file(self):
        env_file = self.write("bad-host.env", "DNAC_HOST=http://127.0.0.1:1\n")
        proc, _ = self.run_script("--input", MIXED_INPUT, "--host", self.host, "--dry-run", env_file=env_file)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"Authenticating to Catalyst Center at {self.host}", proc.stdout)

    def test_missing_host_is_reported(self):
        proc, _ = self.run_script("--input", MIXED_INPUT, "--dry-run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("No Catalyst Center host", proc.stdout)

    def test_password_is_never_logged(self):
        proc, _ = self.run_script("--input", MIXED_INPUT, "--host", self.host, "--dry-run")
        self.assertNotIn("secret", proc.stdout + proc.stderr)
        for log in glob.glob(os.path.join(self.tmp.name, "*.log")):
            with open(log, encoding="utf-8") as f:
                self.assertNotIn("secret", f.read())


class UnitTests(unittest.TestCase):
    def test_load_env_file_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.env")
            with open(path, "w", encoding="utf-8") as f:
                f.write("# comment\n\nexport A_ONE='quoted value'\nA_TWO=p@ss#word=1   # trailing\nA_THREE=\n")
            saved = {k: os.environ.pop(k, None) for k in ("A_ONE", "A_TWO", "A_THREE")}
            try:
                onboarding.load_env_file(path)
                self.assertEqual(os.environ["A_ONE"], "quoted value")
                self.assertEqual(os.environ["A_TWO"], "p@ss#word=1")
                self.assertEqual(os.environ["A_THREE"], "")
            finally:
                for k, v in saved.items():
                    os.environ.pop(k, None)
                    if v is not None:
                        os.environ[k] = v

    def test_build_jobs_collapses_consecutive_ips(self):
        def dev(ip):
            return onboarding.Device(row=0, ip=ip, hostname="", serials=[], device_type="", site="",
                                     cli_profile="c", snmp_profile="s", cli_id="c1", snmp_id="s1")
        ips = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.7", "10.0.1.1"]
        jobs = onboarding.build_jobs([dev(ip) for ip in ips], max_ranges=8, max_ips=64)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].ip_list, "10.0.0.1-10.0.0.3,10.0.0.7-10.0.0.7,10.0.1.1-10.0.1.1")

    def test_build_jobs_respects_batch_limits(self):
        def dev(ip, cli="c1"):
            return onboarding.Device(row=0, ip=ip, hostname="", serials=[], device_type="", site="",
                                     cli_profile="c", snmp_profile="s", cli_id=cli, snmp_id="s1")
        devices = [dev(str(ipaddress.ip_address("10.0.0.0") + 2 * i)) for i in range(20)]
        devices.append(dev("10.9.9.9", cli="c2"))
        jobs = onboarding.build_jobs(devices, max_ranges=8, max_ips=64)
        self.assertEqual([len(j.devices) for j in jobs], [8, 8, 4, 1])
        self.assertEqual(jobs[-1].cred_ids, ["c2", "s1"])

    def test_column_aliases(self):
        row = {onboarding.normalize_header(k): v for k, v in
               {"IP_Address": "10.1.1.1", "Caption": "sw1.corp", "SerialNumber": "abc def"}.items()}
        self.assertEqual(onboarding.pick(row, "ip"), "10.1.1.1")
        self.assertEqual(onboarding.pick(row, "hostname"), "sw1.corp")
        self.assertEqual(onboarding.split_serials(onboarding.pick(row, "serial")), ["ABC", "DEF"])


if __name__ == "__main__":
    unittest.main()
