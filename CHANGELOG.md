# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/).

## [Unreleased]

### Added

- `scripts/probe_unknown_tags.py` to check whether requests to unknown tags
  break the RSCP login; `.env` support for the scripts (template `.env.dist`)
- `RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD` (`0x00000014`): undocumented tag that
  wipes the device's RSCP password (#5)

### Changed

- requests to tags in `UNSAFE_REQUEST_TAGS` and to unknown tags of the RSCP
  base group (`0x00xxxxxx`) are refused with `E3DCUnsafeRequestError` before
  anything is sent; opt in with `allow_unsafe_requests=True` (#5)

## [0.1.0] - 2026-11-29

Initial release: asyncio rewrite of the local RSCP part of python-e3dc.

### Added
- `get_period_history`: database totals of a calendar day, month or year in
  device wall clock time, with real month lengths and leap years
- `RscpConnection`: encrypted, authenticated, concurrency safe session with
  transparent reconnect and strict cancellation handling
- `E3DCClient`: typed high level API (system, EMS, wallbox, batteries,
  PV inverters, power meters, home automation, history, error history)
- several requests per frame, e.g. `poll()` needs a single round trip
- wallbox discovery (`get_wallboxes`) and farm controller detection
  (`SystemInfo.is_farm_controller`)
- dependency free Rijndael-256 implementation, verified against py3rijndael
- exception hierarchy incl. `E3DCNotSupportedError` for features a device does
  not implement (e.g. error history on a farm controller)

### Design decisions

- models carry raw device values (no conversion, rounding, sign changes), as
  required by the Home Assistant library guidelines
- single value calls raise on device errors, aggregate calls only if nothing
  could be read
- a dropped login after the key once worked is a connection error; only
  repeated drops are reported as invalid key (avoids needless reauth flows)
- a reset/closed idle session is transparently re-opened once
- models are fully immutable and hashable (read-only mappings)
- `get_farm_devices()` for farm controllers, incl. member IP and RSCP port
  (undocumented tags, added to `RscpTag` as `FARM_PARAM_PORT` = `0x1A400005`
  and `FARM_PARAM_IP_ADDRESS` = `0x1A400007`); `FARM_PARAM_CNAME` and
  other undocumented items are ignored (binary data of unknown meaning)
- login drop errors name both IP addresses; devices refuse RSCP clients from
  other IP subnets, which otherwise looks like a wrong RSCP key

### Device quirks handled (verified on S10 E and farm controller)

- Timestamp sub-seconds are sent as microseconds, not nanoseconds
- unset timestamps are encoded as INT64_MIN and decoded as `None`
- error history times are epoch milliseconds (`Uint64`)
- DCB serial codes are padded with `0xFF`; cell lists contain padding slots
  (raw lists kept, `cell_voltages` / `cell_temperatures` strip them)
- unused idle periods are reported as 00:00-00:00 (validated only on write)
- some response tags in the published tag table have mismatching names;
  answers are matched by tag number
