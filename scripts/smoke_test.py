"""Read-only smoke test against a real E3/DC system.

Usage::

    export E3DC_HOST=192.168.1.10 E3DC_USER=me@example.com \
           E3DC_PASSWORD=... E3DC_KEY=...
    python3 scripts/smoke_test.py [--debug]
    python3 scripts/smoke_test.py --probe EMSPR    # dump raw answers of a tag group
    python3 scripts/smoke_test.py --probe EMSPR_REQ_GET_ACTIVE OVP_REQ_STATUS

Only *reading* calls are made (``--probe`` refuses tags that change state). Every call is run independently, so one
failing call does not hide the results of the others.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
import logging
import os
from pathlib import Path
import sys
import time

if sys.version_info < (3, 13):  # noqa: UP036
    sys.exit(f"aioe3dc needs Python 3.13+, this is {sys.version.split()[0]}")

# allow running from a plain checkout without `pip install -e .`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _dotenv import load_dotenv

from aioe3dc import E3DCClient, E3DCError, RscpMessage, RscpTag

# value-less request tags whose name suggests a side effect are never probed
_UNSAFE = (
    "SET",
    "RESET",
    "REMOVE",
    "CONFIRM",
    "START",
    "CANCEL",
    "SEARCH",
    "TRIGGER",
    "IDENTIFY",
    "SYNC",
    "VACUUM",
    "CLEAN",
    "ADD",
    "COMMAND",
    "WIPE",
)


def _probe_tags(names: list[str]) -> list[RscpTag]:
    """Expand group prefixes (``EMSPR``) to their safe ``*_REQ_*`` tags."""
    tags: list[RscpTag] = []
    for name in names:
        if name in RscpTag.__members__:
            candidates = [RscpTag[name]]
        else:
            candidates = [tag for tag in RscpTag if tag.name.startswith(f"{name}_REQ_")]
        for tag in candidates:
            if any(word in tag.name.split("_REQ_", 1)[-1] for word in _UNSAFE):
                print(f"- skipping {tag.name} (may change state)")
            elif tag not in tags:
                tags.append(tag)
    return tags


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true", help="log raw RSCP frames")
    parser.add_argument(
        "--probe",
        nargs="+",
        metavar="TAG",
        help="only send these read requests (or tag groups) and print raw answers",
    )
    args = parser.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)

    client = E3DCClient(
        os.environ["E3DC_HOST"],
        os.environ["E3DC_USER"],
        os.environ["E3DC_PASSWORD"],
        os.environ["E3DC_KEY"],
        port=int(os.environ.get("E3DC_PORT", "5033")),
    )
    failures = 0

    async def check(name: str, call: Callable[[], Awaitable[object]]) -> object:
        nonlocal failures
        start = time.perf_counter()
        try:
            result = await call()
        except E3DCError as err:
            failures += 1
            print(f"✗ {name}: {type(err).__name__}: {err}")
            return None
        print(f"✓ {name} ({(time.perf_counter() - start) * 1000:.0f} ms)\n  {result!r}")
        return result

    try:
        await client.connect()
    except E3DCError as err:
        print(f"✗ connect: {type(err).__name__}: {err}")
        return 2

    async with client:
        print(f"connected, user level {client.user_level}")
        if args.probe:
            for tag in _probe_tags(args.probe):
                (answer,) = await client.request(RscpMessage.request(tag))
                print(f"{tag.name}:\n  {answer!r}")
            return 0
        info = await check("get_system_info", client.get_system_info)
        farm = bool(getattr(info, "is_farm_controller", False))
        print(f"farm controller: {farm}")
        await check("poll", client.poll)
        await check("get_system_status", client.get_system_status)
        await check("get_time_info", client.get_time_info)
        await check("get_power_settings", client.get_power_settings)
        await check("get_power_mode", client.get_power_mode)
        await check("get_manual_charge", client.get_manual_charge)
        await check("get_idle_periods", client.get_idle_periods)
        await check("get_ip_address", client.get_ip_address)
        await check("get_remote_control_ip", client.get_remote_control_ip)
        await check("get_sgready_state", client.get_sgready_state)
        if farm:
            await check("get_farm_devices", client.get_farm_devices)
        else:  # a farm master has no error history, wallboxes or switches
            await check("get_switches", client.get_switches)
            await check("get_saved_errors", client.get_saved_errors)
            await check("get_wallbox_ems_settings", client.get_wallbox_ems_settings)
            wallboxes = await check("get_wallboxes", client.get_wallboxes) or []
            for wallbox in wallboxes:  # type: ignore[attr-defined]
                await check(
                    f"get_wallbox_data({wallbox.index})",
                    lambda w=wallbox: client.get_wallbox_data(w.index),
                )

        from datetime import UTC, datetime  # noqa: PLC0415

        # the device counts in its wall clock time, taken from the clock it reports
        time_info = await client.get_time_info()
        today = (time_info.local or datetime.now(UTC).replace(tzinfo=None)).date()
        for period in ("day", "month", "year"):
            await check(
                f"get_period_history({period})",
                lambda p=period: client.get_period_history(p, today),  # type: ignore[misc]
            )

        batteries = await check("get_batteries", client.get_batteries) or []
        for battery in batteries:  # type: ignore[attr-defined]
            await check(
                f"get_battery_data({battery.index})",
                lambda b=battery: client.get_battery_data(b.index),
            )
        pvis = await check("get_pvis", client.get_pvis) or []
        for pvi in pvis:  # type: ignore[attr-defined]
            await check(
                f"get_pvi_data({pvi.index})", lambda p=pvi: client.get_pvi_data(p.index)
            )
        meters = await check("get_powermeters", client.get_powermeters) or []
        for meter in meters:  # type: ignore[attr-defined]
            await check(
                f"get_powermeter_data({meter.index})",
                lambda m=meter: client.get_powermeter_data(m.index),
            )

        # concurrency: 20 parallel polls on one session
        start = time.perf_counter()
        await asyncio.gather(*(client.poll() for _ in range(20)))
        print(f"✓ 20 concurrent polls in {(time.perf_counter() - start) * 1000:.0f} ms")

    print(f"\n{failures} call(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
