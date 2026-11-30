# Catalyst Center Bulk Onboarding

[![tests](https://github.com/erisi1/catcenter-onboarding/actions/workflows/tests.yml/badge.svg)](https://github.com/erisi1/catcenter-onboarding/actions/workflows/tests.yml)

Onboard switches and routers into **Cisco Catalyst Center** (formerly DNA Center) in bulk from a CSV or Excel
device list, such as a SolarWinds node export.

The script compares the list with the live Catalyst Center inventory, discovers **only the devices that are
missing**, optionally assigns them to a site, and writes an audit report that explains what happened to every row.
It is safe to re-run: devices that are already managed are skipped.

## Features

- **Dry-run first**: `--dry-run` makes read-only API calls and reports exactly what a live run would do.
- **Reconciliation**: skips devices already in Catalyst Center, matched by management IP, serial number or hostname.
- **Pre-validation**: checks IP format, duplicate rows, credential names and site paths before anything is changed.
  Problem rows are reported as `Blocked` with the reason.
- **Batched discovery**: groups devices by credential pair into Multi Range discovery jobs (consecutive IPs collapsed
  into ranges), runs a few jobs in parallel, and reads the per-device result (reachability, CLI and SNMP status).
- **Inventory-aware site assignment**: waits for inventory collection to finish, then assigns devices to their
  building or floor and confirms the assignment task.
- **Waves**: `--max-devices`, `--site-filter` and `--only-serials` limit the scope of a run.
- **Operationally safe**: confirmation prompt before live changes, token renewal, retries on 429/5xx with back-off,
  and a warning when Device Controllability is enabled.
- **Settings file**: host, username and (optionally) password in a `.env` file.
- No dependencies beyond `requests` (`openpyxl` only for `.xlsx` inputs). Runs on Windows, macOS and Linux.

## Requirements

| Item | Requirement |
|---|---|
| Script host | Python 3.8+, HTTPS (443) to Catalyst Center |
| Catalyst Center | 2.3.7.x or 3.x (older releases use legacy API fallbacks) |
| Account | Catalyst Center user with the `NETWORK-ADMIN-ROLE` or `SUPER-ADMIN-ROLE` role |
| Credentials | The CLI and SNMP credentials named in the input must exist under **Design > Network Settings > Device Credentials** |
| Network | SSH (22) and SNMP (161/UDP) from the Catalyst Center enterprise interfaces to every device. Discovery runs from Catalyst Center, not from the script host |
| Sites (optional) | Target buildings and floors must exist under **Design > Network Hierarchy**. Names are case-sensitive |

**Multi-node (HA) clusters** work the same way. Set `DNAC_HOST` to the cluster VIP or FQDN, not to a single
node, so the script follows a failover; it retries connection errors and 5xx responses and logs in again when
needed. Discovery traffic can come from any node's enterprise interface, so device ACLs and SNMP views must allow
the VIP **and every node's enterprise IP**. If only the VIP is allowed, discovery fails intermittently.

Devices that have never been managed by Catalyst Center also need SSH v2 with an RSA key of at least 2048 bits, a
user matching the CLI credential, and an SNMP user/community matching the SNMP credential.

## Quick start

```bash
git clone https://github.com/erisi1/catcenter-onboarding.git
cd catcenter-onboarding
pip install -r requirements.txt

cp .env.example .env
chmod 600 .env          # edit DNAC_HOST and DNAC_USER

python3 catcenter_onboarding.py --input devices.csv --dry-run
```

On Windows use `py -3` instead of `python3` and `copy` instead of `cp`.

Open the generated `catalyst_center_onboarding_audit_<timestamp>.csv`, fix any `Blocked` rows, and repeat the dry
run until the `Ready` list is what you expect. Then run a small pilot:

```bash
python3 catcenter_onboarding.py --input devices.csv --max-devices 1
```

Type `YES` (uppercase) at the prompt. Check the device in Catalyst Center, then continue in waves:

```bash
python3 catcenter_onboarding.py --input devices.csv --max-devices 150 --cleanup-discoveries
```

Re-running the same command picks up the next devices, because onboarded devices are then skipped as managed.

## Input file

A CSV or XLSX file with one row per device and a header row. Column names are case-insensitive and common
SolarWinds export names are recognised.

| Field | Required | Accepted column names | Notes |
|---|---|---|---|
| Management IP | Yes | `ip_address`, `IP_Address`, `ip`, `management_ip`, `mgmt_ip`, `node_ip` | IP Catalyst Center should manage the device on |
| Hostname | Recommended | `hostname`, `Caption`, `NodeName`, `SysName`, `DNS`, `name` | Used for matching (domain stripped) and in the report |
| Serial number | Recommended | `serial_number`, `SerialNumber`, `serial`, `ServiceTag` | Used for matching and `--only-serials`. Stack serials separated by spaces or commas |
| Site | Optional | `site_hierarchy`, `site` | Full path to a building or floor, e.g. `Global/USA/Texas/Austin/BLD1`. If empty, the device is onboarded without a site |
| CLI credential | Yes* | `cli_profile`, `cli_credential` | Name/description or ID of a global CLI credential |
| SNMP credential | Yes* | `snmp_profile`, `snmp_credential` | Name/description or ID of a global SNMPv2c read or SNMPv3 credential |
| Device type | Optional | `device_type`, `MachineType`, `model` | Shown in the report only |

\* Can be omitted when `DNAC_DEFAULT_CLI_PROFILE` / `DNAC_DEFAULT_SNMP_PROFILE` (or the matching command-line
options) are set, which is convenient when one credential set is used everywhere.

Examples:

| File | Columns | Use when |
|---|---|---|
| [`examples/solarwinds_input_template.csv`](examples/solarwinds_input_template.csv) | IP, hostname, CLI and SNMP credential | Standard case. Devices are onboarded without a site and assigned to sites later in Catalyst Center |
| [`examples/minimal_input.csv`](examples/minimal_input.csv) | IP and hostname | One credential set for all devices, given with `DNAC_DEFAULT_CLI_PROFILE` / `DNAC_DEFAULT_SNMP_PROFILE` |
| [`examples/input_with_sites.csv`](examples/input_with_sites.csv) | All columns, including site and serial | The site hierarchy already exists and the script should also assign sites |

## Configuration

Settings are read in this order, first match wins:

1. Command-line options (`--host`, `--user`, ...)
2. Environment variables already set in the shell
3. The `.env` file: `--env-file FILE`, otherwise `.env` in the current folder, otherwise `.env` next to the script

| Variable | Purpose |
|---|---|
| `DNAC_HOST` | Catalyst Center FQDN or IP (or a full `https://` URL) |
| `DNAC_USER` | Username |
| `DNAC_PASSWORD` | Password. Leave empty to be prompted (recommended for interactive use) |
| `DNAC_DEFAULT_CLI_PROFILE` | CLI credential name used when a row has none |
| `DNAC_DEFAULT_SNMP_PROFILE` | SNMP credential name used when a row has none |
| `DNAC_CA_BUNDLE` | CA bundle (PEM) to verify the Catalyst Center certificate |
| `DNAC_VERIFY_SSL` | `true` to verify the certificate against the system trust store |

See [`.env.example`](.env.example). The password is never written to the log. If you store it in `.env`, restrict
the file to your user (`chmod 600 .env`); the script warns if other users can read it. For scheduled runs, use a
dedicated API account and `--yes`.

## Command-line options

| Option | Purpose (default) |
|---|---|
| `--input`, `--csv FILE` | Device list, CSV or XLSX (required) |
| `--host` | Catalyst Center FQDN or IP (`$DNAC_HOST`) |
| `--user` | Username (`$DNAC_USER`, otherwise prompted) |
| `--env-file FILE` | Settings file (`.env`) |
| `--dry-run` | Read-only validation and report |
| `--yes` | Skip the `YES` confirmation prompt |
| `--only-serials FILE` | Process only rows whose serial appears in FILE (CSV/XLSX) |
| `--site-filter PREFIX` | Process only rows whose site starts with PREFIX |
| `--max-devices N` | Wave size; remaining devices are reported as `Deferred` |
| `--default-cli-profile`, `--default-snmp-profile` | Credential names used when a row has none |
| `--ping warn\|enforce\|off` | Ping from the script host: warn only (default), skip unreachable, or don't ping |
| `--parallel-jobs` | Discovery jobs running at once (2) |
| `--max-ranges-per-job`, `--max-ips-per-job` | Discovery batch size (8 ranges / 64 devices) |
| `--discovery-ssh-timeout`, `--discovery-retry` | Per-device timeout in seconds and retries (5 / 2) |
| `--discovery-timeout`, `--sync-timeout` | Max wait per discovery job and for inventory collection (1800 s each) |
| `--poll-interval` | Seconds between status polls (15) |
| `--cleanup-discoveries` | Delete finished discovery jobs (devices stay in inventory) |
| `--ca-bundle PEM`, `--verify-ssl` | Verify the Catalyst Center certificate (off by default, with a warning) |

## Audit report

Every run writes `catalyst_center_onboarding_audit_<timestamp>.csv` and `catalyst_center_onboarding_<timestamp>.log`.
Every input row appears in the report with a status and the reason.

| Status | Meaning and next step |
|---|---|
| `Already Managed` | Already in Catalyst Center. Detail shows whether it matched by IP, serial or hostname |
| `Ready (Dry-Run)` | Passed all checks; will be discovered in a live run |
| `Blocked` | Credential or site problem; Detail says which. Fix the input or Catalyst Center Design and re-run |
| `Invalid Input` / `Duplicate In Input` | Bad or repeated IP in the file |
| `Deferred` | Ready, but outside this wave (`--max-devices`); picked up by the next run |
| `Unreachable From Script Host` | Only with `--ping enforce` |
| `Discovery Failed` | Catalyst Center could not reach or log in to the device. Detail shows reachability, CLI and SNMP status |
| `Discovered - Inventory Issue` | Discovered, but inventory collection failed (e.g. Could Not Synchronize). Resync in Inventory |
| `Discovered - Sync Pending` | Inventory collection still running at `--sync-timeout`. Assign the site manually once Managed |
| `Managed` | Onboarded; no site in the input. Assign the site in Catalyst Center |
| `Managed - Site Assigned` | Fully onboarded and assigned to its building or floor |
| `Managed - Site Assignment Failed` | Onboarded, but the assignment task failed; Detail has the reason |
| `Ready (Not Run)` / `Not Processed` | The run was cancelled at the prompt or stopped before reaching the device |

## Recommended rollout

1. **Lab**: dry run, then a one-device pilot (`--max-devices 1`), then the remaining test devices, then a re-run
   that should report everything as `Already Managed`. Include an unused IP and a wrong credential name in the test
   file to see the failure reporting.
2. **Production**: take a backup, then a dry run, then a pilot of about 10 devices inside a change window, then
   waves of 100 to 200 devices. Check system health between waves.

Before live runs, clear pending work items under **Activities > Work Items**; they block configuration changes on
Catalyst Center. If **Device Controllability** is enabled (the script logs this), Catalyst Center pushes configuration
to devices at discovery and site assignment (for example SNMP trap server, certificates, telemetry and
`netconf-yang`), so run live waves in an approved change window.

## Testing

The test suite runs the script end to end against a local mock of the Catalyst Center API. It needs no lab and no
extra packages:

```bash
python3 -m unittest discover -s tests -v
```

To experiment by hand, start the mock with `python3 tests/mock_catc.py 8765` and run the script with
`--host http://127.0.0.1:8765 --input tests/mock_input.csv`.

## Known limitations

- Hostname matching assumes hostnames are unique. Check any "Matched by hostname" rows whose IP differs from the input.
- Devices that are already managed but not assigned to a site are reported as `Already Managed` and are not assigned.
- Devices that are part of an SD-Access fabric cannot be deleted or re-onboarded until removed from the fabric site.
  The script never deletes devices.
- If the script is interrupted, discovery jobs already started continue on Catalyst Center. The report records
  everything processed up to that point.

## Disclaimer

This is not an official Cisco product and is not supported by Cisco TAC. Always run `--dry-run` first and test in a
lab before production. See [LICENSE](LICENSE).
