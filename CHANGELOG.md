# Changelog

## 2.1.0 (2026-11-30)

- Connection settings can be stored in a `.env` file (`DNAC_HOST`, `DNAC_USER`, `DNAC_PASSWORD`,
  default credential profiles, TLS options). `--host` is no longer required when `DNAC_HOST` is set.
- New `--env-file` option. Command-line options and existing environment variables override the file.
- Warns when a `.env` file containing a password is readable by other users.
- Automated test suite against a local Catalyst Center mock, and GitHub Actions CI.
- Validated on a lab Catalyst Center: discovery, inventory sync and site assignment of a 9300 stack
  (`Managed - Site Assigned`), plus area and wrong-case site paths correctly reported as `Blocked`.
- Validated batching on a lab Catalyst Center: consecutive IPs collapsed into one range, two discovery
  jobs run in parallel with mixed results, multi-device inventory wait, and clean-up of finished jobs.

## 2.0.1 (2026-11-30)

- Fixed `'NoneType' object is not iterable` when a discovery finds no devices: Catalyst Center
  returns `"response": null` in that case. All API responses now tolerate a null `response`.
- Validated end to end on a lab Catalyst Center: dry run, single-device pilot, unreachable IP,
  and re-run.

## 2.0.0

- Discovery ID is read from the task, and per-device results are read from
  `/discovery/{id}/network-device`.
- Batched Multi Range discovery jobs, run in parallel.
- Credentials through the v2 API with v1 fallback; unknown or ambiguous names block the device.
- Exact, case-sensitive site lookup through `/sites`; only buildings and floors are accepted.
- Waits for inventory collection before site assignment and confirms the assignment task.
- Token renewal, retries on 429/5xx, matching on IP, serial or hostname, timestamped audit report.

## 1.0.0

- Initial version (one discovery job per device). Not compatible with Catalyst Center 2.3.7.
