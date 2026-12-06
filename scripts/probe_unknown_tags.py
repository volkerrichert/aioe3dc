"""Probe *unknown* RSCP request tags and check whether the login survives.

Written to reproduce issue #5: a value-less request to an undocumented tag of
the RSCP base group (0x00) seems to wipe the device's RSCP password. Every run
of this script is one test case: it logs in, sends the given tags (value-less,
40 items per frame like the original scan), checks the running session, then
logs in again with fresh clients after the given delays.

Usage::

    export E3DC_HOST=192.168.1.10 E3DC_USER=me@example.com \
           E3DC_PASSWORD=... E3DC_KEY=...
    python3 scripts/probe_unknown_tags.py --check-only --label T0
    python3 scripts/probe_unknown_tags.py 0x00000014 --label T1 --accept-risk
    python3 scripts/probe_unknown_tags.py 0x0B-0x0400 --exclude 0x12,0x14 \
           --label T3.0 --accept-risk

WARNING: this sends requests to tags nobody documented. They may change the
device's configuration; issue #5 lost the RSCP password this way. Only run it
on a system whose RSCP password you can set again on the display, with all
other RSCP clients (Home Assistant, rscp2mqtt, ...) stopped.

Known tags (``RscpTag`` without ``UNSAFE_REQUEST_TAGS``) and response tags are never sent. Every
run appends one JSON line to ``probe_log.jsonl`` (see ``--log``).
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys

if sys.version_info < (3, 13):  # noqa: UP036
    sys.exit(f"aioe3dc needs Python 3.13+, this is {sys.version.split()[0]}")

# allow running from a plain checkout without `pip install -e .`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _dotenv import load_dotenv

from aioe3dc import (
    UNSAFE_REQUEST_TAGS,
    E3DCClient,
    E3DCError,
    RscpMessage,
    RscpTag,
)

# known unsafe tags (e.g. 0x14 from #5) stay probeable to re-check them
_KNOWN = frozenset(int(tag) for tag in RscpTag) - UNSAFE_REQUEST_TAGS
_RESPONSE_FLAG = 0x00800000
_FRAME_SIZE = 40  # items per frame, as in the scan of issue #5


def _parse_tags(specs: list[str], exclude: list[str]) -> list[int]:
    """Expand ``0x14`` / ``0x0B-0x0400`` into unknown request tags."""
    tags: list[int] = []
    for spec in specs:
        low, _, high = spec.partition("-")
        start = int(low, 16)
        tags.extend(range(start, (int(high, 16) if high else start) + 1))
    skip = _KNOWN | {int(tag, 16) for tag in exclude}
    return [
        tag
        for tag in dict.fromkeys(tags)
        if tag not in skip and not tag & _RESPONSE_FLAG
    ]


def _client(*, allow_unsafe_requests: bool = False) -> E3DCClient:
    """Return a new client; every login check needs its own session."""
    return E3DCClient(
        os.environ["E3DC_HOST"],
        os.environ["E3DC_USER"],
        os.environ["E3DC_PASSWORD"],
        os.environ["E3DC_KEY"],
        port=int(os.environ.get("E3DC_PORT", "5033")),
        allow_unsafe_requests=allow_unsafe_requests,
    )


async def _login_check(retry_wait: float) -> str:
    """Log in with a fresh client, retry once.

    The device drops a login both for a wrong RSCP key and when too many RSCP
    clients are connected, so a single drop is not yet a wiped password.
    """
    result = ""
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(retry_wait)
        try:
            async with _client() as client:
                return f"OK (level {client.user_level})"
        except E3DCError as err:
            result = f"FAIL {type(err).__name__}: {err}"
    return result


async def _send(tags: list[int]) -> tuple[list[str], str]:
    """Send ``tags`` in one session, then check that session is still usable."""
    answers: list[str] = []
    try:
        async with _client(allow_unsafe_requests=True) as client:
            for start in range(0, len(tags), _FRAME_SIZE):
                chunk = tags[start : start + _FRAME_SIZE]
                reply = await client.request(*map(RscpMessage.request, chunk))
                answers.extend(repr(item) for item in reply)
            (health,) = await client.request(
                RscpMessage.request(RscpTag.RSCP_REQ_USER_LEVEL)
            )
    except E3DCError as err:
        return answers, f"FAIL {type(err).__name__}: {err}"
    return answers, f"OK {health!r}"


def _write_log(path: Path, record: dict[str, object]) -> None:
    """Append ``record`` as one JSON line to ``path``."""
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(record, ensure_ascii=False) + "\n")
    print("logged to", path)


async def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "tags", nargs="*", help="hex request tag or range, e.g. 0x14 or 0x0B-0x0400"
    )
    parser.add_argument("--exclude", default="", help="comma separated hex tags")
    parser.add_argument(
        "--check-only", action="store_true", help="only check the login (T0)"
    )
    parser.add_argument(
        "--accept-risk",
        action="store_true",
        help="required to send tags: they may wipe the RSCP password",
    )
    parser.add_argument(
        "--waits", default="10,120", help="seconds after sending until each login"
    )
    parser.add_argument("--retry-wait", type=float, default=30)
    parser.add_argument("--label", default="", help="test case id, e.g. T1")
    parser.add_argument("--log", type=Path, default=Path("probe_log.jsonl"))
    args = parser.parse_args()
    load_dotenv()

    tags = _parse_tags(args.tags, [tag for tag in args.exclude.split(",") if tag])
    if not args.check_only:
        if not tags:
            print("nothing to send (all tags known or excluded)")
            return 2
        if not args.accept_risk:
            print(
                f"refusing to send {len(tags)} unknown tag(s) without --accept-risk: "
                "they may wipe the RSCP password (issue #5)"
            )
            return 2

    record: dict[str, object] = {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "label": args.label,
        "tags": [f"0x{tag:08X}" for tag in tags] if not args.check_only else [],
        "login_before": await _login_check(args.retry_wait),
    }
    print("login before:", record["login_before"])
    if not str(record["login_before"]).startswith("OK"):
        print("login already fails before the test, aborting")
        _write_log(args.log, record)
        return 2

    if not args.check_only:
        print(f"sending {len(tags)} tag(s): 0x{tags[0]:08X} .. 0x{tags[-1]:08X}")
        record["answers"], record["session_after"] = await _send(tags)
        print("session after:", record["session_after"])

    elapsed = 0.0
    failed = False
    for wait in (float(value) for value in args.waits.split(",")):
        delay = max(0.0, wait - elapsed)
        if delay:
            print(f"waiting {delay:g}s for the login at +{wait:g}s ...", flush=True)
        await asyncio.sleep(delay)
        elapsed = wait
        result = await _login_check(args.retry_wait)
        record[f"login_after_{wait:g}s"] = result
        failed = failed or not result.startswith("OK")
        print(f"login after {wait:g}s:", result)

    _write_log(args.log, record)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
