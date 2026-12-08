"""Constants for aioe3dc."""

from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Final

DEFAULT_PORT: Final = 5033
"""Default TCP port of the RSCP service."""

DEFAULT_TIMEOUT: Final = 10.0
"""Default timeout in seconds for connecting and for a single request."""

MAX_BATTERIES: Final = 8
MAX_PVIS: Final = 8
MAX_POWERMETERS: Final = 8
MAX_WALLBOXES: Final = 8
"""Number of indexes probed when scanning for devices."""


class E3DCModel(StrEnum):
    """E3/DC product family, derived from the serial number."""

    S10E = "S10E"
    S10E_COMPACT = "S10E_Compact"
    S10E_PRO = "S10E_Pro"
    S10E_PRO_COMPACT = "S10E_Pro_Compact"
    S10_MINI = "S10_Mini"
    S10X = "S10X"
    QUATTROPORTE = "Quattroporte"
    UNKNOWN = "unknown"


class UserLevel(IntEnum):
    """RSCP user levels as reported after login."""

    NO_AUTH = 0
    USER = 10
    INSTALLER = 20
    PARTNER = 30
    E3DC = 40
    E3DC_ADMIN = 50
    E3DC_ROOT = 60


class PowerMode(IntEnum):
    """Values for ``EMS_REQ_SET_POWER_MODE``."""

    AUTO = 0
    IDLE = 1
    DISCHARGE = 2
    CHARGE = 3
    GRID_CHARGE = 4


class IdlePeriodType(IntEnum):
    """Type of an idle period."""

    CHARGE = 0
    DISCHARGE = 1


class PowerLimitsResult(IntEnum):
    """Aggregated result of a power settings change."""

    SUCCESS = 0
    NON_OPTIMAL = 1
    ERROR = -1


def _plain_serial(serial: str) -> str:
    return serial if serial[:1].isdigit() else serial[4:]


def is_farm_controller_serial(serial: str) -> bool:
    """Return True if the serial number belongs to a farm controller (master).

    Same rule as the existing HACS integration: the 6th digit from the end is 1.
    """
    number = _plain_serial(serial)
    return len(number) >= 6 and number[-6] == "1"


def model_from_serial(serial: str) -> E3DCModel:
    """Derive the product family from the serial number.

    Accepts the plain number as well as prefixed forms like ``S10-123456789``.
    """
    number = _plain_serial(serial)
    prefixes: tuple[tuple[str, E3DCModel], ...] = (
        ("70", E3DCModel.S10E_PRO),
        ("72", E3DCModel.S10E),
        ("74", E3DCModel.S10E_COMPACT),
        ("75", E3DCModel.S10E_PRO_COMPACT),
        ("4", E3DCModel.S10E),
        ("5", E3DCModel.S10_MINI),
        ("6", E3DCModel.QUATTROPORTE),
        ("8", E3DCModel.S10X),
    )
    for prefix, model in prefixes:
        if number.startswith(prefix):
            return model
    return E3DCModel.UNKNOWN
