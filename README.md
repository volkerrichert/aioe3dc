# aioe3dc

[![CI](https://github.com/volkerrichert/aioe3dc/actions/workflows/ci.yml/badge.svg)](https://github.com/volkerrichert/aioe3dc/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/aioe3dc.svg)](https://pypi.org/project/aioe3dc/)
[![Python](https://img.shields.io/pypi/pyversions/aioe3dc.svg)](https://pypi.org/project/aioe3dc/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Asynchronous Python client for the local **RSCP** interface of E3/DC home
power stations (S10 E, S10 X, S10 Mini, Quattroporte, ...).

Built as the foundation for a Home Assistant core integration:

- **asyncio native** – no threads, no executor jobs, no blocking sockets
- **safe for concurrent use** – one session per device, requests are
  serialized internally; cancellation or timeouts never desynchronize the stream
- **batched requests** – e.g. `poll()` fetches all live values in one round trip
- **fully typed** – frozen dataclass models, `py.typed`, `mypy --strict` clean
- **clean exception hierarchy** – distinguishes bad credentials, bad RSCP key,
  network problems and per-request errors
- **zero runtime dependencies** – includes a verified Rijndael-256 implementation
  (RSCP uses 256 bit *blocks*, which is not AES and not offered by `cryptography`)
- local RSCP only (TCP port 5033); the cloud/websocket path of python-e3dc is
  intentionally not supported

Requires Python 3.13+.

## Installation

```bash
pip install aioe3dc
```

## Usage

```python
import asyncio
from aioe3dc import E3DCClient, E3DCAuthenticationError


async def main() -> None:
    async with E3DCClient(
        "192.168.1.10",
        username="portal-user@example.com",
        password="portal-password",
        rscp_key="rscp-password-set-on-the-device",
    ) as e3dc:
        info = await e3dc.get_system_info()
        print(info.model, info.serial_number, info.software_release)

        live = await e3dc.poll()
        print(
            f"PV {live.solar_power} W, battery {live.battery_power} W, "
            f"grid {live.grid_power} W, SoC {live.state_of_charge} %"
        )

        for meter in await e3dc.get_powermeters():
            data = await e3dc.get_powermeter_data(meter.index)
            print(meter.type, data.power.total)


asyncio.run(main())
```

### Available calls

| Area | Methods |
|---|---|
| Farm | `get_farm_devices` (farm controller only) |
| System | `get_system_info`, `poll`, `get_system_status`, `get_time_info`, `get_software_release`, `get_ip_address`, `get_remote_control_ip`, `get_saved_errors`, `get_sgready_state` |
| EMS | `get_power_settings`, `set_power_limits`, `set_powersave`, `set_weather_regulated_charge`, `get_power_mode`, `set_power_mode`, `get_manual_charge`, `start_manual_charge`, `get_idle_periods`, `set_idle_periods`, `get_history`, `get_period_history` |
| Wallbox | `get_wallboxes`, `get_wallbox_data`, `get_wallbox_info`, `get_wallbox_ems_settings`, `set_wallbox_sun_mode`, `set_wallbox_schuko`, `set_wallbox_max_charge_current`, `toggle_wallbox_charging`, `toggle_wallbox_phases`, `set_battery_to_car_mode`, `set_battery_before_car_mode`, `set_wallbox_discharge_battery_until`, `set_wallbox_enforce_power_assignment` |
| Devices | `get_batteries`, `get_battery_data`, `get_pvis`, `get_pvi_data`, `get_powermeters`, `get_powermeter_data` |
| Home automation | `get_switches`, `set_switch` |
| Raw RSCP | `request`, `request_value` |

Anything not covered can be sent raw:

```python
from aioe3dc import RscpMessage, RscpTag, RscpType

answers = await e3dc.request(
    RscpMessage.request(RscpTag.EMS_REQ_POWER_PV),
    RscpMessage(RscpTag.EMS_REQ_SET_POWER_MODE, RscpType.UChar8, 0),
)
```

### Requests that can damage the device

A request without value is not automatically harmless. A value-less request to
the undocumented tag `0x00000014` wipes the device's RSCP password
([#5](https://github.com/volkerrichert/aioe3dc/issues/5)): the running session
keeps working, but every later login fails with `E3DCInvalidKeyError`.

aioe3dc therefore refuses, before anything is sent, requests to

- the tags in `UNSAFE_REQUEST_TAGS` (currently `RSCP_REQ_WIPE_RSCP_PASSWORD`)
- unknown tags of the RSCP base group (`0x00xxxxxx`, authentication and
  encryption)

with `E3DCUnsafeRequestError` (also a `ValueError`). To explore unknown tags
anyway, create the client with `allow_unsafe_requests=True`, and only on a
device whose RSCP password you can set again on its display.

If the RSCP password was wiped (verified on an S10 E Pro, firmware
P10_2026_442):

1. Reboot the device (about 5 minutes). Until the reboot the display still
   shows the RSCP password as set (green).
2. After the reboot the RSCP password shows a red dot. Set it again on the
   display.

Neither a reboot alone nor setting the password again without a reboot
restores the login.

### Errors

```
E3DCError
├── E3DCConnectionError        network problems, device unreachable
│   └── E3DCTimeoutError       no answer in time (also a TimeoutError)
├── E3DCAuthenticationError    username / password rejected
│   └── E3DCInvalidKeyError    RSCP key wrong
├── E3DCProtocolError          malformed data
├── E3DCUnsafeRequestError     request refused locally, nothing sent
└── E3DCRequestError           device rejected a single request
    ├── E3DCNotAvailableError  value currently not available
    │   └── E3DCNotSupportedError  device does not implement it (e.g. farm master)
    └── E3DCAccessDeniedError  user level too low (e.g. error history)
```

In Home Assistant, map `E3DCAuthenticationError` to `ConfigEntryAuthFailed`
and all other `E3DCError`s to `UpdateFailed` / `ConfigEntryNotReady`.

Error semantics:

- calls returning a single value raise if the device cannot deliver it
- calls that combine several values (`poll`, `get_system_info`, ...) set
  single missing values to `None`, but raise if *nothing* could be read
- once a RSCP key has worked, a dropped login is reported as
  `E3DCConnectionError` (device rebooting, too many RSCP clients); only three
  drops in a row are reported as `E3DCInvalidKeyError`

### Raw values

Following the Home Assistant library guidelines, models carry the values as
the device sends them: no unit conversion, rounding or sign changes. For
example `LiveData.additional_power` is negative for production and
`SystemInfo.derate_at_percent_value` is a fraction (0.7 = 70 %). Lossless
helpers such as `DcbData.cell_voltages` (padding removed) are provided as
properties next to the raw fields.

### Concurrency and threads

All coroutines of one client may run concurrently in the same event loop.
The client binds to the loop it is used on; from other threads use
`asyncio.run_coroutine_threadsafe(...)`. Calling it directly from a different
loop raises `E3DCError` instead of corrupting the session. After `close()`
the client may be reused on another loop (e.g. a second `asyncio.run()`).

If the device closes an idle session, the next request transparently
reconnects. A request that was answered partially, timed out or was
cancelled always tears down the session, so a late answer can never be
mistaken for the answer to the next request.

## Known device behaviour

Observed on real systems (S10 E, P10 farm controller):

- RSCP connections are only accepted from clients in the **same IP subnet** as
  the device. From another subnet / VLAN the device drops the session during
  login, which looks exactly like a wrong RSCP key; the error message names
  both IP addresses to make this visible.
- A farm controller runs as a separate RSCP endpoint on port **5034** of the
  master device (port 5033 is the master's own system). It has no error
  history, wallboxes or home automation switches (`E3DCNotSupportedError`).
- `get_farm_devices()` returns each member's serial number, IP and RSCP port,
  which allows connecting to the members directly. IP and port come from tags
  missing in the published tag table; aioe3dc names them
  `RscpTag.FARM_PARAM_IP_ADDRESS` (`0x1A400007`) and `RscpTag.FARM_PARAM_PORT`
  (`0x1A400005`) and marks them as undocumented, their meaning is derived from
  real answers. `FARM_PARAM_CNAME` and other
  undocumented items carry binary data of unknown meaning and are ignored.
- From a member, `get_remote_control_ip()` returns the farm controller as
  `"host:port"` (e.g. `"192.168.120.4:5034"`).

## Migrating from python-e3dc

| python-e3dc | aioe3dc |
|---|---|
| `E3DC(E3DC.CONNECT_LOCAL, ...)` (connects in constructor) | `E3DCClient(...)` + `await connect()` / `async with` |
| `keepAlive=True` everywhere | not needed, the session is kept open |
| dicts with camelCase keys | frozen dataclasses with snake_case attributes |
| `poll()` = 10 round trips | `poll()` = 1 round trip |
| `get_db_data_timestamp(ts, span)` | `get_history(datetime, timedelta)` |
| `get_db_data(date, "DAY" / "MONTH" / "YEAR")` | `get_period_history("day" / "month" / "year", date)` |
| `rscpFindTag(...)[2]` | `RscpMessage.find_value(...)` / `find_int(...)` |
| `"add": -add` (negated) | `additional_power` raw, negative = production |
| `deratePercent` (×100) | `derate_at_percent_value` raw fraction |
| `ThreadSafeE3DC` wrapper | built in |
| `AuthenticationError`, `RSCPKeyError`, `SendError`, ... | see hierarchy above |

## Development

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pre-commit install

pytest                         # tests against an in-process fake RSCP server
mypy                           # strict type check of src/ and tests/
ruff check . && ruff format --check .
```

No hardware is needed for the test suite (`tests/fake_server.py` emulates the
device, including encryption). The cipher is cross-checked against
`py3rijndael`, the implementation used by python-e3dc.

To check against a real system (read-only calls only):

```bash
export E3DC_HOST=192.168.1.10 E3DC_USER=… E3DC_PASSWORD=… E3DC_KEY=…
python3 scripts/smoke_test.py --debug
```

The debug log never contains the password or RSCP key.

### Continuous integration

Every push and pull request runs ruff, mypy, the test suite on Python 3.13 and
3.14 (Linux) and 3.13 (macOS) with a 90 % coverage gate, and builds and checks
the wheel and sdist.

### Releasing

1. Bump `__version__` in `src/aioe3dc/__init__.py` and update `CHANGELOG.md`.
2. Commit, then create a GitHub release with the tag `vX.Y.Z`.
3. The release workflow verifies the tag against `__version__`, builds,
   publishes to PyPI via trusted publishing and attaches the files to the
   release.

One-time PyPI setup: add a *pending trusted publisher* on pypi.org for project
`aioe3dc`, repository `volkerrichert/aioe3dc`, workflow `release.yml`,
environment `pypi`, and create the environment `pypi` in the GitHub repository
settings.

## Credits

The RSCP tag table and much of the protocol knowledge come from
[python-e3dc](https://github.com/fsantini/python-e3dc) by Francesco Santini and
contributors (MIT).
