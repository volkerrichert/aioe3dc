"""Typed data models returned by :class:`aioe3dc.E3DCClient`.

All models are frozen dataclasses. Values the device did not deliver are
``None``. Values are passed through as the device reports them (no unit
conversion, rounding or sign changes); that is left to the consumer. Mapping
fields are read-only views and excluded from ``hash()``.

Units as sent by the device: power in W, energy in Wh, voltage in V, current
in A, temperature in °C, percentages in % (0-100) unless stated otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from enum import IntEnum
import struct
from types import MappingProxyType
from typing import TYPE_CHECKING, Self

from .const import (
    E3DCModel,
    IdlePeriodType,
    is_farm_controller_serial,
    model_from_serial,
)
from .rscp.tags import PowermeterType, PviType, RscpTag

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .rscp.message import RscpMessage

    type Answers = Mapping[RscpTag | int, RscpMessage]
    """Answer items keyed by the *request* tag (see ``pair_answers``)."""

# ------------------------------------------------------------------------ helpers


def _int(answers: Answers, tag: RscpTag) -> int | None:
    return answers[tag].as_int() if tag in answers else None


def _float(answers: Answers, tag: RscpTag) -> float | None:
    return answers[tag].as_float() if tag in answers else None


def _bool(answers: Answers, tag: RscpTag) -> bool | None:
    return answers[tag].as_bool() if tag in answers else None


def _str(answers: Answers, tag: RscpTag) -> str | None:
    return answers[tag].as_str() if tag in answers else None


def _datetime(answers: Answers, tag: RscpTag) -> datetime | None:
    return answers[tag].as_datetime() if tag in answers else None


def _frozen[K, V](items: Mapping[K, V] | None = None) -> Mapping[K, V]:
    """Return a read-only copy (models must not be mutable)."""
    return MappingProxyType(dict(items or {}))


def _timestamp(message: RscpMessage, tag: RscpTag) -> datetime | None:
    """Read a point in time sent either as Timestamp or as epoch milliseconds."""
    value = message.find_value(tag)
    if isinstance(value, datetime):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    return None


def coerce_enum[E: IntEnum](enum: type[E], value: int) -> E | int:
    """Return ``enum(value)`` or the plain int for values unknown to the enum."""
    try:
        return enum(value)
    except ValueError:
        return value


def _enum_or_int[E: IntEnum](enum: type[E], value: int | None) -> E | int | None:
    return None if value is None else coerce_enum(enum, value)


# ------------------------------------------------------------------------ system


@dataclass(frozen=True, slots=True, kw_only=True)
class SystemInfo:
    """Static information about the system (changes rarely)."""

    serial_number: str
    model: E3DCModel
    mac_address: str | None
    software_release: str | None
    production_date: str | None
    installed_peak_power: int | None
    """Installed PV peak power in Wp."""
    installed_battery_capacity: int | None
    """Installed battery capacity in Wh."""
    derate_at_percent_value: float | None
    """Feed-in limit as fraction of the installed peak power (0.7 = 70 %)."""
    derate_at_power_value: float | None
    """Feed-in limit in W."""
    external_source_available: bool | None
    max_ac_power: int | None
    max_battery_charge_power: int | None
    max_battery_discharge_power: int | None
    start_discharge_default: int | None
    system_specs: Mapping[str, int | str] = field(default_factory=_frozen, hash=False)
    """Raw ``EMS_SYS_SPEC`` entries by name (read-only)."""

    @property
    def is_farm_controller(self) -> bool:
        """True for the master of an E3/DC farm (no wallboxes, no error history)."""
        return is_farm_controller_serial(self.serial_number)

    @classmethod
    def from_answers(cls, answers: Answers) -> Self:
        """Parse the answers to the requests sent by ``get_system_info``."""
        specs: dict[str, int | str] = {}
        sys_specs = answers.get(RscpTag.EMS_REQ_GET_SYS_SPECS)
        if sys_specs is not None:
            for spec in sys_specs.iter_children(RscpTag.EMS_SYS_SPEC):
                name = spec.find_str(RscpTag.EMS_SYS_SPEC_NAME)
                if name is None:
                    continue
                int_value = spec.find_int(RscpTag.EMS_SYS_SPEC_VALUE_INT)
                str_value = spec.find_str(RscpTag.EMS_SYS_SPEC_VALUE_STRING)
                if int_value is not None:
                    specs[name] = int_value
                elif str_value is not None:
                    specs[name] = str_value

        def spec_int(name: str) -> int | None:
            value = specs.get(name)
            return value if isinstance(value, int) else None

        serial = _str(answers, RscpTag.INFO_REQ_SERIAL_NUMBER) or ""
        return cls(
            serial_number=serial,
            model=model_from_serial(serial),
            mac_address=_str(answers, RscpTag.INFO_REQ_MAC_ADDRESS),
            software_release=_str(answers, RscpTag.INFO_REQ_SW_RELEASE),
            production_date=_str(answers, RscpTag.INFO_REQ_PRODUCTION_DATE),
            installed_peak_power=_int(answers, RscpTag.EMS_REQ_INSTALLED_PEAK_POWER),
            installed_battery_capacity=spec_int("installedBatteryCapacity"),
            derate_at_percent_value=_float(
                answers, RscpTag.EMS_REQ_DERATE_AT_PERCENT_VALUE
            ),
            derate_at_power_value=_float(
                answers, RscpTag.EMS_REQ_DERATE_AT_POWER_VALUE
            ),
            external_source_available=_bool(answers, RscpTag.EMS_REQ_EXT_SRC_AVAILABLE),
            max_ac_power=spec_int("maxAcPower"),
            max_battery_charge_power=spec_int("maxBatChargePower"),
            # sic: the device really spells it "Discharg"
            max_battery_discharge_power=spec_int("maxBatDischargPower"),
            start_discharge_default=spec_int("startDischargeDefault"),
            system_specs=_frozen(specs),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class LiveData:
    """Current power flow, the data of ``E3DCClient.poll()``.

    All values are passed through as the device reports them. Sign
    conventions of the device: ``battery_power`` > 0 charging, ``grid_power``
    > 0 drawing from the grid, ``additional_power`` < 0 production of an
    additional (external) source.
    """

    timestamp: datetime | None
    solar_power: int | None
    battery_power: int | None
    house_power: int | None
    grid_power: int | None
    additional_power: int | None
    wallbox_power: int | None
    wallbox_solar_power: int | None
    state_of_charge: float | None
    autarky: float | None
    self_consumption: float | None

    @classmethod
    def from_answers(cls, answers: Answers) -> Self:
        """Parse the answers to the requests sent by ``poll``."""
        return cls(
            timestamp=_datetime(answers, RscpTag.INFO_REQ_UTC_TIME),
            solar_power=_int(answers, RscpTag.EMS_REQ_POWER_PV),
            battery_power=_int(answers, RscpTag.EMS_REQ_POWER_BAT),
            house_power=_int(answers, RscpTag.EMS_REQ_POWER_HOME),
            grid_power=_int(answers, RscpTag.EMS_REQ_POWER_GRID),
            additional_power=_int(answers, RscpTag.EMS_REQ_POWER_ADD),
            wallbox_power=_int(answers, RscpTag.EMS_REQ_POWER_WB_ALL),
            wallbox_solar_power=_int(answers, RscpTag.EMS_REQ_POWER_WB_SOLAR),
            state_of_charge=_float(answers, RscpTag.EMS_REQ_BAT_SOC),
            autarky=_float(answers, RscpTag.EMS_REQ_AUTARKY),
            self_consumption=_float(answers, RscpTag.EMS_REQ_SELF_CONSUMPTION),
        )


_STATUS_BITS: dict[str, int] = {
    "dcdc_alive": 0,
    "power_meter_alive": 1,
    "battery_module_alive": 2,
    "pv_module_alive": 3,
    "pv_inverter_inited": 4,
    "server_connection_alive": 5,
    "pv_derated": 6,
    "ems_alive": 7,
    "ac_mode_blocked": 10,
    "sys_conf_checked": 11,
    "emergency_power_started": 12,
    "emergency_power_override": 13,
    "wallbox_alive": 14,
    "power_save_enabled": 15,
    "charge_idle_period_active": 16,
    "discharge_idle_period_active": 17,
    "wait_for_weather_breakthrough": 18,
    "rescue_battery_enabled": 19,
    "emergency_reserve_reached": 20,
    "soc_sync_requested": 21,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class SystemStatus:
    """Decoded ``EMS_SYS_STATUS`` bit field."""

    raw: int
    dcdc_alive: bool
    power_meter_alive: bool
    battery_module_alive: bool
    pv_module_alive: bool
    pv_inverter_inited: bool
    server_connection_alive: bool
    pv_derated: bool
    ems_alive: bool
    ac_coupling_mode: int
    ac_mode_blocked: bool
    sys_conf_checked: bool
    emergency_power_started: bool
    emergency_power_override: bool
    wallbox_alive: bool
    power_save_enabled: bool
    charge_idle_period_active: bool
    discharge_idle_period_active: bool
    wait_for_weather_breakthrough: bool
    """Weather regulated charge is waiting for PV power above derating power."""
    rescue_battery_enabled: bool
    emergency_reserve_reached: bool
    soc_sync_requested: bool

    @classmethod
    def from_raw(cls, raw: int) -> Self:
        """Decode the bit field."""
        flags = {name: bool(raw >> bit & 1) for name, bit in _STATUS_BITS.items()}
        return cls(raw=raw, ac_coupling_mode=raw >> 8 & 0b11, **flags)


@dataclass(frozen=True, slots=True, kw_only=True)
class PowerSettings:
    """Battery power limits and SmartPower / SmartCharge settings."""

    power_limits_used: bool | None
    max_charge_power: int | None
    max_discharge_power: int | None
    discharge_start_power: int | None
    power_save_enabled: bool | None
    weather_regulated_charge_enabled: bool | None
    weather_forecast_mode: int | None

    @classmethod
    def from_message(cls, root: RscpMessage) -> Self:
        """Parse an ``EMS_GET_POWER_SETTINGS`` answer."""
        return cls(
            power_limits_used=root.find_bool(RscpTag.EMS_POWER_LIMITS_USED),
            max_charge_power=root.find_int(RscpTag.EMS_MAX_CHARGE_POWER),
            max_discharge_power=root.find_int(RscpTag.EMS_MAX_DISCHARGE_POWER),
            discharge_start_power=root.find_int(RscpTag.EMS_DISCHARGE_START_POWER),
            power_save_enabled=root.find_bool(RscpTag.EMS_POWERSAVE_ENABLED),
            weather_regulated_charge_enabled=root.find_bool(
                RscpTag.EMS_WEATHER_REGULATED_CHARGE_ENABLED
            ),
            weather_forecast_mode=root.find_int(RscpTag.EMS_WEATHER_FORECAST_MODE),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ManualChargeState:
    """State of a manual (grid) charge."""

    active: bool | None
    energy_counter: float | None
    """Raw ``EMS_MANUAL_CHARGE_ENERGY_COUNTER`` value as reported by the device."""
    last_start: datetime | None
    """Start of the last manual charge (None if there never was one)."""
    last_target: int | None
    """Energy in Wh requested for the last manual charge."""

    @classmethod
    def from_message(cls, root: RscpMessage) -> Self:
        """Parse an ``EMS_GET_MANUAL_CHARGE`` answer."""
        return cls(
            active=root.find_bool(RscpTag.EMS_MANUAL_CHARGE_ACTIVE),
            energy_counter=root.find_float(RscpTag.EMS_MANUAL_CHARGE_ENERGY_COUNTER),
            last_start=root.find_datetime(RscpTag.EMS_MANUAL_CHARGE_LASTSTART),
            last_target=root.find_int(RscpTag.EMS_MANUAL_CHARGE_LASTTARGET),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class IdlePeriod:
    """A weekly idle period (charge or discharge lock)."""

    type: IdlePeriodType | int
    weekday: int
    """0 = Monday ... 6 = Sunday."""
    start: time
    end: time
    active: bool

    def validate(self) -> None:
        """Check that the period can be written to the device.

        Not applied when reading: the device reports unused periods as
        00:00-00:00, which must not break ``get_idle_periods``.

        Raises:
            ValueError: if weekday or times are out of range.
        """
        if self.type not in tuple(IdlePeriodType):
            msg = f"unknown idle period type {self.type}"
            raise ValueError(msg)
        if not 0 <= self.weekday <= 6:
            msg = f"weekday must be 0..6, got {self.weekday}"
            raise ValueError(msg)
        if (self.start.hour, self.start.minute) >= (self.end.hour, self.end.minute):
            msg = "start must be before end"
            raise ValueError(msg)

    @classmethod
    def from_message(cls, period: RscpMessage) -> Self:
        """Parse an ``EMS_IDLE_PERIOD`` container."""
        start = period.find(RscpTag.EMS_IDLE_PERIOD_START)
        end = period.find(RscpTag.EMS_IDLE_PERIOD_END)

        def hhmm(item: RscpMessage | None) -> time:
            if item is None:
                return time(0, 0)
            hour = item.find_int(RscpTag.EMS_IDLE_PERIOD_HOUR) or 0
            minute = item.find_int(RscpTag.EMS_IDLE_PERIOD_MINUTE) or 0
            # clamp, a corrupt value must not make the whole list unreadable
            return time(min(max(hour, 0), 23), min(max(minute, 0), 59))

        return cls(
            type=coerce_enum(
                IdlePeriodType, period.find_int(RscpTag.EMS_IDLE_PERIOD_TYPE) or 0
            ),
            weekday=period.find_int(RscpTag.EMS_IDLE_PERIOD_DAY) or 0,
            start=hhmm(start),
            end=hhmm(end) if end is not None else time(23, 59),
            active=bool(period.find_bool(RscpTag.EMS_IDLE_PERIOD_ACTIVE)),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoryData:
    """Aggregated values from the internal database for a time span."""

    start: datetime
    """Start of the span as naive wall clock time of the device."""
    span: timedelta
    autarky: float | None
    battery_power_in: float | None
    """Energy charged into the battery in Wh."""
    battery_power_out: float | None
    """Energy discharged from the battery in Wh."""
    consumed_production: float | None
    consumption: float | None
    grid_power_in: float | None
    """Energy fed into the grid in Wh."""
    grid_power_out: float | None
    """Energy drawn from the grid in Wh."""
    state_of_charge: float | None
    solar_production: float | None
    pm0_production: float | None
    pm1_production: float | None

    @classmethod
    def from_message(cls, root: RscpMessage, start: datetime, span: timedelta) -> Self:
        """Parse a ``DB_HISTORY_DATA_*`` answer."""
        return cls(
            start=start,
            span=span,
            autarky=root.find_float(RscpTag.DB_AUTARKY),
            battery_power_in=root.find_float(RscpTag.DB_BAT_POWER_IN),
            battery_power_out=root.find_float(RscpTag.DB_BAT_POWER_OUT),
            consumed_production=root.find_float(RscpTag.DB_CONSUMED_PRODUCTION),
            consumption=root.find_float(RscpTag.DB_CONSUMPTION),
            grid_power_in=root.find_float(RscpTag.DB_GRID_POWER_IN),
            grid_power_out=root.find_float(RscpTag.DB_GRID_POWER_OUT),
            state_of_charge=root.find_float(RscpTag.DB_BAT_CHARGE_LEVEL),
            solar_production=root.find_float(RscpTag.DB_DC_POWER),
            pm0_production=root.find_float(RscpTag.DB_PM_0_POWER),
            pm1_production=root.find_float(RscpTag.DB_PM_1_POWER),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SavedError:
    """An entry of the device error history (``EH_*``)."""

    id: int | None
    time: datetime | None
    code: int | None
    type: int | None
    source: str | None
    message: str | None
    cleared: bool | None

    @classmethod
    def from_message(cls, row: RscpMessage) -> Self:
        """Parse an ``EH_PARAM_ROW`` container."""
        source = row.find_value(RscpTag.EH_PARAM_ROW_ERR_SRC)
        return cls(
            id=row.find_int(RscpTag.EH_PARAM_ROW_ID),
            time=_timestamp(row, RscpTag.EH_PARAM_ROW_TIME),
            code=row.find_int(RscpTag.EH_PARAM_ROW_CODE),
            type=row.find_int(RscpTag.EH_PARAM_ROW_TYPE),
            source=None if source is None else str(source),
            message=row.find_str(RscpTag.EH_PARAM_ROW_MSG),
            cleared=row.find_bool(RscpTag.EH_PARAM_ROW_CLEARED),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SGReadyState:
    """SG Ready (heat pump) state."""

    index: int
    active: bool | None
    state: int | None

    @classmethod
    def from_message(cls, root: RscpMessage, index: int) -> Self:
        """Parse an ``SGR_DATA`` answer."""
        return cls(
            index=index,
            active=root.find_bool(RscpTag.SGR_AKTIV),
            state=root.find_int(RscpTag.SGR_STATE),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TimeInfo:
    """Clock and time zone of the device."""

    utc: datetime | None
    """Current time (timezone aware, UTC)."""
    local: datetime | None
    """Local wall clock time of the device (naive datetime)."""
    timezone: str | None
    """IANA time zone name configured on the device."""

    @property
    def utc_offset(self) -> timedelta | None:
        """Offset of the device wall clock to UTC, rounded to minutes."""
        if self.utc is None or self.local is None:
            return None
        delta = self.local - self.utc.replace(tzinfo=None)
        return timedelta(minutes=round(delta.total_seconds() / 60))

    @classmethod
    def from_answers(cls, answers: Answers) -> Self:
        """Parse the answers to the requests sent by ``get_time_info``."""
        local = _datetime(answers, RscpTag.INFO_REQ_TIME)
        return cls(
            utc=_datetime(answers, RscpTag.INFO_REQ_UTC_TIME),
            local=local.replace(tzinfo=None) if local is not None else None,
            timezone=_str(answers, RscpTag.INFO_REQ_TIME_ZONE),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class FarmDevice:
    """A member of an E3/DC farm as reported by the farm controller."""

    serial_number: str | None
    ip_address: str | None
    """IP address of the member (undocumented ``FARM_PARAM_IP_ADDRESS``)."""
    port: int | None
    """RSCP port of the member (undocumented ``FARM_PARAM_PORT``)."""
    short_id: int | None

    @classmethod
    def from_message(cls, device: RscpMessage) -> Self:
        """Parse a ``FARM_PARAM_DEVICE`` container.

        ``FARM_PARAM_CNAME`` and other undocumented items are ignored: real
        devices send binary data there whose meaning is unknown.
        """
        serial = device.find_value(RscpTag.FARM_PARAM_SERIALNO)
        return cls(
            serial_number=None if serial is None else str(serial),
            ip_address=device.find_str(RscpTag.FARM_PARAM_IP_ADDRESS),
            port=device.find_int(RscpTag.FARM_PARAM_PORT),
            short_id=device.find_int(RscpTag.FARM_PARAM_SHORT_ID),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class HomeAutomationSwitch:
    """A switch of the built-in home automation (``HA_*``)."""

    id: int | None
    type: int | None
    name: str | None
    status: str | int | None


# ------------------------------------------------------------------------ wallbox


@dataclass(frozen=True, slots=True, kw_only=True)
class WallboxData:
    """Live data of a wallbox."""

    index: int
    app_software: int | None
    sun_mode: bool | None
    """True: sun-only charging, False: mixed mode."""
    charging_canceled: bool | None
    charging_active: bool | None
    plug_locked: bool | None
    plugged: bool | None
    soc: int | None
    phases: int | None
    max_charge_current: int | None
    schuko_on: bool | None
    consumption_sun: int | None
    """Power taken from PV in W."""
    consumption_net: int | None
    """Power taken from the grid in W."""
    energy_sun: int | None
    """Energy from PV in Wh (current month)."""
    energy_net: int | None
    """Energy from the grid in Wh (current month)."""
    key_state: int | None

    @property
    def consumption_total(self) -> int | None:
        """Total charging power in W."""
        if self.consumption_sun is None or self.consumption_net is None:
            return None
        return self.consumption_sun + self.consumption_net

    @property
    def energy_total(self) -> int | None:
        """Total charged energy in Wh (current month)."""
        if self.energy_sun is None or self.energy_net is None:
            return None
        return self.energy_sun + self.energy_net

    @classmethod
    def from_message(cls, root: RscpMessage, index: int) -> Self:
        """Parse a ``WB_DATA`` answer."""
        alg = _extern_data(root, RscpTag.WB_EXTERN_DATA_ALG)
        sun = _extern_data(root, RscpTag.WB_EXTERN_DATA_SUN)
        net = _extern_data(root, RscpTag.WB_EXTERN_DATA_NET)
        status = alg[2] if alg is not None and len(alg) > 2 else None

        def bit(mask: int) -> bool | None:
            return None if status is None else bool(status & mask)

        def byte(position: int) -> int | None:
            return alg[position] if alg is not None and len(alg) > position else None

        consumption_sun, energy_sun = _power_energy(sun)
        consumption_net, energy_net = _power_energy(net)
        schuko = byte(5)
        return cls(
            index=index,
            app_software=root.find_int(RscpTag.WB_APP_SOFTWARE),
            sun_mode=bit(0x80),
            charging_canceled=bit(0x40),
            charging_active=bit(0x20),
            plug_locked=bit(0x10),
            plugged=bit(0x08),
            soc=byte(0),
            phases=byte(1),
            max_charge_current=byte(3),
            schuko_on=None if schuko is None else schuko != 0,
            consumption_sun=consumption_sun,
            consumption_net=consumption_net,
            energy_sun=energy_sun,
            energy_net=energy_net,
            key_state=root.find_int(RscpTag.WB_KEY_STATE),
        )


def _extern_data(root: RscpMessage, tag: RscpTag) -> bytes | None:
    container = root.find(tag)
    if container is None or container.is_error:
        return None
    return container.find_bytes(RscpTag.WB_EXTERN_DATA)


def _power_energy(data: bytes | None) -> tuple[int | None, int | None]:
    if data is None or len(data) < 6:
        return None, None
    power, energy = struct.unpack_from("<hi", data)
    return power, energy


@dataclass(frozen=True, slots=True, kw_only=True)
class WallboxInfo:
    """Identification data of a wallbox."""

    index: int
    device_name: str | None
    serial: str | None
    firmware_version: str | None
    mac_address: str | None
    wallbox_type: int | None
    lower_current_limit: int | None
    upper_current_limit: int | None

    @property
    def present(self) -> bool:
        """True if a wallbox answered on this index."""
        return any(
            value not in (None, "")
            for value in (self.device_name, self.serial, self.wallbox_type)
        )

    @classmethod
    def from_message(cls, root: RscpMessage, index: int) -> Self:
        """Parse a ``WB_DATA`` answer."""
        firmware = root.find_value(RscpTag.WB_FIRMWARE_VERSION)
        return cls(
            index=index,
            device_name=root.find_str(RscpTag.WB_DEVICE_NAME),
            serial=root.find_str(RscpTag.WB_SERIAL),
            firmware_version=None if firmware is None else str(firmware),
            mac_address=root.find_str(RscpTag.WB_MAC_ADDRESS),
            wallbox_type=root.find_int(RscpTag.WB_WALLBOX_TYPE),
            lower_current_limit=root.find_int(RscpTag.WB_LOWER_CURRENT_LIMIT),
            upper_current_limit=root.find_int(RscpTag.WB_UPPER_CURRENT_LIMIT),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class WallboxEmsSettings:
    """EMS settings that control how wallboxes may use the battery."""

    battery_before_car: bool | None
    battery_to_car: bool | None
    discharge_battery_until: int | None
    """Battery may be discharged for the car down to this SoC in %."""
    enforce_power_assignment: bool | None

    @classmethod
    def from_answers(cls, answers: Answers) -> Self:
        """Parse the answers to the requests of ``get_wallbox_ems_settings``."""
        return cls(
            battery_before_car=_bool(answers, RscpTag.EMS_REQ_BATTERY_BEFORE_CAR_MODE),
            battery_to_car=_bool(answers, RscpTag.EMS_REQ_BATTERY_TO_CAR_MODE),
            discharge_battery_until=_int(
                answers, RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL
            ),
            enforce_power_assignment=_bool(
                answers, RscpTag.EMS_REQ_GET_WALLBOX_ENFORCE_POWER_ASSIGNMENT
            ),
        )


# ------------------------------------------------------------------------ battery


@dataclass(frozen=True, slots=True, kw_only=True)
class BatteryInfo:
    """A battery found by :meth:`E3DCClient.get_batteries`."""

    index: int
    dcb_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class DcbData:
    """Data of a single battery module (DCB)."""

    index: int
    current: float | None
    current_avg_30s: float | None
    cycle_count: int | None
    design_capacity: float | None
    design_voltage: float | None
    device_name: str | None
    end_of_discharge: float | None
    error: int | None
    full_charge_capacity: float | None
    fw_version: int | None
    manufacture_date: int | None
    manufacture_name: str | None
    max_charge_current: float | None
    max_charge_temperature: float | None
    max_charge_voltage: float | None
    max_discharge_current: float | None
    min_charge_temperature: float | None
    parallel_cell_count: int | None
    series_cell_count: int | None
    sensor_count: int | None
    pcb_version: int | None
    protocol_version: int | None
    remaining_capacity: float | None
    serial_code: str | None
    serial_no: int | None
    soc: float | None
    soh: float | None
    status: int | None
    voltage: float | None
    voltage_avg_30s: float | None
    warning: int | None
    temperatures: tuple[float, ...] = ()
    """All sensor slots as reported; slots beyond ``sensor_count`` are padding."""
    voltages: tuple[float, ...] = ()
    """All cell slots as reported; slots beyond ``series_cell_count`` are padding."""

    @property
    def cell_temperatures(self) -> tuple[float, ...]:
        """Temperatures of the sensors that exist (``sensor_count``)."""
        if self.sensor_count is None:
            return self.temperatures
        return self.temperatures[: self.sensor_count]

    @property
    def cell_voltages(self) -> tuple[float, ...]:
        """Voltages of the cells that exist (``series_cell_count``)."""
        if not self.series_cell_count:
            return self.voltages
        return self.voltages[: self.series_cell_count]

    @classmethod
    def from_message(cls, root: RscpMessage, index: int) -> Self | None:
        """Parse the per-DCB answer; returns None if the DCB has no info."""
        info = root.find(RscpTag.BAT_DCB_INFO)
        if info is None or info.is_error:
            return None
        sensor_count = info.find_int(RscpTag.BAT_DCB_NR_SENSOR)
        temperatures = _float_list(root.find(RscpTag.BAT_DCB_ALL_CELL_TEMPERATURES))
        series_cells = info.find_int(RscpTag.BAT_DCB_NR_SERIES_CELL)
        voltages = _float_list(root.find(RscpTag.BAT_DCB_ALL_CELL_VOLTAGES))
        return cls(
            index=index,
            current=info.find_float(RscpTag.BAT_DCB_CURRENT),
            current_avg_30s=info.find_float(RscpTag.BAT_DCB_CURRENT_AVG_30S),
            cycle_count=info.find_int(RscpTag.BAT_DCB_CYCLE_COUNT),
            design_capacity=info.find_float(RscpTag.BAT_DCB_DESIGN_CAPACITY),
            design_voltage=info.find_float(RscpTag.BAT_DCB_DESIGN_VOLTAGE),
            device_name=info.find_str(RscpTag.BAT_DCB_DEVICE_NAME),
            end_of_discharge=info.find_float(RscpTag.BAT_DCB_END_OF_DISCHARGE),
            error=info.find_int(RscpTag.BAT_DCB_ERROR),
            full_charge_capacity=info.find_float(RscpTag.BAT_DCB_FULL_CHARGE_CAPACITY),
            fw_version=info.find_int(RscpTag.BAT_DCB_FW_VERSION),
            manufacture_date=info.find_int(RscpTag.BAT_DCB_MANUFACTURE_DATE),
            manufacture_name=info.find_str(RscpTag.BAT_DCB_MANUFACTURE_NAME),
            max_charge_current=info.find_float(RscpTag.BAT_DCB_MAX_CHARGE_CURRENT),
            max_charge_temperature=info.find_float(
                RscpTag.BAT_DCB_CHARGE_HIGH_TEMPERATURE
            ),
            max_charge_voltage=info.find_float(RscpTag.BAT_DCB_MAX_CHARGE_VOLTAGE),
            max_discharge_current=info.find_float(
                RscpTag.BAT_DCB_MAX_DISCHARGE_CURRENT
            ),
            min_charge_temperature=info.find_float(
                RscpTag.BAT_DCB_CHARGE_LOW_TEMPERATURE
            ),
            parallel_cell_count=info.find_int(RscpTag.BAT_DCB_NR_PARALLEL_CELL),
            series_cell_count=series_cells,
            sensor_count=sensor_count,
            pcb_version=info.find_int(RscpTag.BAT_DCB_PCB_VERSION),
            protocol_version=info.find_int(RscpTag.BAT_DCB_PROTOCOL_VERSION),
            remaining_capacity=info.find_float(RscpTag.BAT_DCB_REMAINING_CAPACITY),
            serial_code=info.find_str(RscpTag.BAT_DCB_SERIALCODE),
            serial_no=info.find_int(RscpTag.BAT_DCB_SERIALNO),
            soc=info.find_float(RscpTag.BAT_DCB_SOC),
            soh=info.find_float(RscpTag.BAT_DCB_SOH),
            status=info.find_int(RscpTag.BAT_DCB_STATUS),
            voltage=info.find_float(RscpTag.BAT_DCB_VOLTAGE),
            voltage_avg_30s=info.find_float(RscpTag.BAT_DCB_VOLTAGE_AVG_30S),
            warning=info.find_int(RscpTag.BAT_DCB_WARNING),
            temperatures=temperatures,
            voltages=voltages,
        )


def _float_list(container: RscpMessage | None) -> tuple[float, ...]:
    if container is None or container.is_error:
        return ()
    data = container.find(RscpTag.BAT_DATA)
    if data is None:
        return ()
    return tuple(
        float(child.value)
        for child in data.children
        if isinstance(child.value, (int, float)) and not isinstance(child.value, bool)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BatteryData:
    """Data of a battery (pack of DCBs)."""

    index: int
    asoc: float | None
    """Absolute state of charge in %."""
    rsoc: float | None
    """Relative state of charge in %."""
    rsoc_real: float | None
    charge_cycles: int | None
    current: float | None
    dcb_count: int | None
    design_capacity: float | None
    device_name: str | None
    device_connected: bool | None
    device_in_service: bool | None
    device_working: bool | None
    eod_voltage: float | None
    error_code: int | None
    fcc: float | None
    """Full charge capacity in Ah."""
    max_battery_voltage: float | None
    max_charge_current: float | None
    max_discharge_current: float | None
    max_dcb_cell_temperature: float | None
    min_dcb_cell_temperature: float | None
    module_voltage: float | None
    rc: float | None
    """Remaining capacity in Ah."""
    ready_for_shutdown: bool | None
    status_code: int | None
    terminal_voltage: float | None
    total_use_time: int | None
    total_discharge_time: int | None
    training_mode: int | None
    usable_capacity: float | None
    usable_remaining_capacity: float | None
    dcbs: Mapping[int, DcbData] = field(default_factory=_frozen, hash=False)

    @classmethod
    def from_message(
        cls, root: RscpMessage, index: int, dcbs: Mapping[int, DcbData] | None = None
    ) -> Self:
        """Parse a ``BAT_DATA`` answer."""
        state = root.find(RscpTag.BAT_DEVICE_STATE)

        def state_flag(tag: RscpTag) -> bool | None:
            return state.find_bool(tag) if state is not None else None

        return cls(
            index=index,
            asoc=root.find_float(RscpTag.BAT_ASOC),
            rsoc=root.find_float(RscpTag.BAT_RSOC),
            rsoc_real=root.find_float(RscpTag.BAT_RSOC_REAL),
            charge_cycles=root.find_int(RscpTag.BAT_CHARGE_CYCLES),
            current=root.find_float(RscpTag.BAT_CURRENT),
            dcb_count=root.find_int(RscpTag.BAT_DCB_COUNT),
            design_capacity=root.find_float(RscpTag.BAT_DESIGN_CAPACITY),
            device_name=root.find_str(RscpTag.BAT_DEVICE_NAME),
            device_connected=state_flag(RscpTag.BAT_DEVICE_CONNECTED),
            device_in_service=state_flag(RscpTag.BAT_DEVICE_IN_SERVICE),
            device_working=state_flag(RscpTag.BAT_DEVICE_WORKING),
            eod_voltage=root.find_float(RscpTag.BAT_EOD_VOLTAGE),
            error_code=root.find_int(RscpTag.BAT_ERROR_CODE),
            fcc=root.find_float(RscpTag.BAT_FCC),
            max_battery_voltage=root.find_float(RscpTag.BAT_MAX_BAT_VOLTAGE),
            max_charge_current=root.find_float(RscpTag.BAT_MAX_CHARGE_CURRENT),
            max_discharge_current=root.find_float(RscpTag.BAT_MAX_DISCHARGE_CURRENT),
            max_dcb_cell_temperature=root.find_float(
                RscpTag.BAT_MAX_DCB_CELL_TEMPERATURE
            ),
            min_dcb_cell_temperature=root.find_float(
                RscpTag.BAT_MIN_DCB_CELL_TEMPERATURE
            ),
            module_voltage=root.find_float(RscpTag.BAT_MODULE_VOLTAGE),
            rc=root.find_float(RscpTag.BAT_RC),
            ready_for_shutdown=root.find_bool(RscpTag.BAT_READY_FOR_SHUTDOWN),
            status_code=root.find_int(RscpTag.BAT_STATUS_CODE),
            terminal_voltage=root.find_float(RscpTag.BAT_TERMINAL_VOLTAGE),
            total_use_time=root.find_int(RscpTag.BAT_TOTAL_USE_TIME),
            total_discharge_time=root.find_int(RscpTag.BAT_TOTAL_DISCHARGE_TIME),
            training_mode=root.find_int(RscpTag.BAT_TRAINING_MODE),
            usable_capacity=root.find_float(RscpTag.BAT_USABLE_CAPACITY),
            usable_remaining_capacity=root.find_float(
                RscpTag.BAT_USABLE_REMAINING_CAPACITY
            ),
            dcbs=_frozen(dcbs),
        )


# ------------------------------------------------------------------------ PV inverter


@dataclass(frozen=True, slots=True, kw_only=True)
class PviInfo:
    """A PV inverter found by :meth:`E3DCClient.get_pvis`."""

    index: int
    type: PviType | int | None
    phases: int
    strings: int


@dataclass(frozen=True, slots=True, kw_only=True)
class PviPhase:
    """AC values of one inverter phase."""

    index: int
    power: float | None
    voltage: float | None
    current: float | None
    apparent_power: float | None
    reactive_power: float | None
    energy_all: float | None
    energy_grid_consumption: float | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PviString:
    """DC values of one PV string."""

    index: int
    power: float | None
    voltage: float | None
    current: float | None
    energy_all: float | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PviData:
    """Data of a PV inverter."""

    index: int
    type: PviType | int | None
    serial_number: str | None
    version: str | None
    on_grid: bool | None
    state: str | None
    last_error: str | None
    max_phase_count: int | None
    max_string_count: int | None
    used_string_count: int | None
    temperature_count: int | None
    power_mode: int | None
    system_mode: int | None
    ac_max_apparent_power: float | None
    temperature_max: float | None
    temperature_min: float | None
    cos_phi_active: bool | None
    cos_phi_value: float | None
    cos_phi_excited: int | None
    frequency_under: float | None
    frequency_over: float | None
    voltage_threshold_top: float | None
    voltage_threshold_bottom: float | None
    voltage_slope_up: float | None
    voltage_slope_down: float | None
    device_connected: bool | None
    device_working: bool | None
    device_in_service: bool | None
    temperatures: tuple[float | None, ...] = ()
    phases: Mapping[int, PviPhase] = field(default_factory=_frozen, hash=False)
    strings: Mapping[int, PviString] = field(default_factory=_frozen, hash=False)

    @classmethod
    def from_message(
        cls,
        root: RscpMessage,
        index: int,
        *,
        temperatures: tuple[float | None, ...] = (),
        phases: Mapping[int, PviPhase] | None = None,
        strings: Mapping[int, PviString] | None = None,
    ) -> Self:
        """Parse the general ``PVI_DATA`` answer."""
        cos_phi = root.find(RscpTag.PVI_COS_PHI)
        frequency = root.find(RscpTag.PVI_FREQUENCY_UNDER_OVER)
        monitoring = root.find(RscpTag.PVI_VOLTAGE_MONITORING)
        device_state = root.find(RscpTag.PVI_DEVICE_STATE)
        version = root.find(RscpTag.PVI_VERSION)
        main_version = version.find_value(RscpTag.PVI_VERSION_MAIN) if version else None
        state = root.find_value(RscpTag.PVI_STATE)
        last_error = root.find_value(RscpTag.PVI_LAST_ERROR)

        def sub(container: RscpMessage | None, tag: RscpTag) -> float | None:
            return container.find_float(tag) if container is not None else None

        def flag(container: RscpMessage | None, tag: RscpTag) -> bool | None:
            return container.find_bool(tag) if container is not None else None

        return cls(
            index=index,
            type=_enum_or_int(PviType, root.find_int(RscpTag.PVI_TYPE)),
            serial_number=root.find_str(RscpTag.PVI_SERIAL_NUMBER),
            version=None if main_version is None else str(main_version),
            on_grid=root.find_bool(RscpTag.PVI_ON_GRID),
            state=None if state is None else str(state),
            last_error=None if last_error is None else str(last_error),
            max_phase_count=root.find_int(RscpTag.PVI_AC_MAX_PHASE_COUNT),
            max_string_count=root.find_int(RscpTag.PVI_DC_MAX_STRING_COUNT),
            used_string_count=root.find_int(RscpTag.PVI_USED_STRING_COUNT),
            temperature_count=root.find_int(RscpTag.PVI_TEMPERATURE_COUNT),
            power_mode=root.find_int(RscpTag.PVI_POWER_MODE),
            system_mode=root.find_int(RscpTag.PVI_SYSTEM_MODE),
            ac_max_apparent_power=_pvi_value(root, RscpTag.PVI_AC_MAX_APPARENTPOWER),
            temperature_max=_pvi_value(root, RscpTag.PVI_MAX_TEMPERATURE),
            temperature_min=_pvi_value(root, RscpTag.PVI_MIN_TEMPERATURE),
            cos_phi_active=flag(cos_phi, RscpTag.PVI_COS_PHI_IS_AKTIV),
            cos_phi_value=sub(cos_phi, RscpTag.PVI_COS_PHI_VALUE),
            cos_phi_excited=(
                cos_phi.find_int(RscpTag.PVI_COS_PHI_EXCITED) if cos_phi else None
            ),
            frequency_under=sub(frequency, RscpTag.PVI_FREQUENCY_UNDER),
            frequency_over=sub(frequency, RscpTag.PVI_FREQUENCY_OVER),
            voltage_threshold_top=sub(
                monitoring, RscpTag.PVI_VOLTAGE_MONITORING_THRESHOLD_TOP
            ),
            voltage_threshold_bottom=sub(
                monitoring, RscpTag.PVI_VOLTAGE_MONITORING_THRESHOLD_BOTTOM
            ),
            voltage_slope_up=sub(monitoring, RscpTag.PVI_VOLTAGE_MONITORING_SLOPE_UP),
            voltage_slope_down=sub(
                monitoring, RscpTag.PVI_VOLTAGE_MONITORING_SLOPE_DOWN
            ),
            device_connected=flag(device_state, RscpTag.PVI_DEVICE_CONNECTED),
            device_working=flag(device_state, RscpTag.PVI_DEVICE_WORKING),
            device_in_service=flag(device_state, RscpTag.PVI_DEVICE_IN_SERVICE),
            temperatures=temperatures,
            phases=_frozen(phases),
            strings=_frozen(strings),
        )


def _pvi_value(root: RscpMessage, tag: RscpTag) -> float | None:
    """Values of PVI sub requests are wrapped as ``tag { PVI_INDEX, PVI_VALUE }``."""
    container = root.find(tag)
    if container is None or container.is_error:
        return None
    return container.find_float(RscpTag.PVI_VALUE)


def parse_pvi_phase(root: RscpMessage, index: int) -> PviPhase:
    """Parse the answer of a per phase PVI request."""
    return PviPhase(
        index=index,
        power=_pvi_value(root, RscpTag.PVI_AC_POWER),
        voltage=_pvi_value(root, RscpTag.PVI_AC_VOLTAGE),
        current=_pvi_value(root, RscpTag.PVI_AC_CURRENT),
        apparent_power=_pvi_value(root, RscpTag.PVI_AC_APPARENTPOWER),
        reactive_power=_pvi_value(root, RscpTag.PVI_AC_REACTIVEPOWER),
        energy_all=_pvi_value(root, RscpTag.PVI_AC_ENERGY_ALL),
        energy_grid_consumption=_pvi_value(
            root, RscpTag.PVI_AC_ENERGY_GRID_CONSUMPTION
        ),
    )


def parse_pvi_string(root: RscpMessage, index: int) -> PviString:
    """Parse the answer of a per string PVI request."""
    return PviString(
        index=index,
        power=_pvi_value(root, RscpTag.PVI_DC_POWER),
        voltage=_pvi_value(root, RscpTag.PVI_DC_VOLTAGE),
        current=_pvi_value(root, RscpTag.PVI_DC_CURRENT),
        energy_all=_pvi_value(root, RscpTag.PVI_DC_STRING_ENERGY_ALL),
    )


def parse_pvi_temperature(root: RscpMessage) -> float | None:
    """Parse the answer of a per sensor temperature request."""
    return _pvi_value(root, RscpTag.PVI_TEMPERATURE)


# ------------------------------------------------------------------------ power meter


@dataclass(frozen=True, slots=True, kw_only=True)
class PowermeterInfo:
    """A power meter found by :meth:`E3DCClient.get_powermeters`."""

    index: int
    type: PowermeterType | int


@dataclass(frozen=True, slots=True, kw_only=True)
class PhaseValues:
    """Per phase values (L1-L3)."""

    l1: float | None
    l2: float | None
    l3: float | None

    @property
    def total(self) -> float | None:
        """Sum of all phases (None if any phase is missing)."""
        if self.l1 is None or self.l2 is None or self.l3 is None:
            return None
        return self.l1 + self.l2 + self.l3


@dataclass(frozen=True, slots=True, kw_only=True)
class PowermeterData:
    """Data of a power meter."""

    index: int
    type: PowermeterType | int | None
    mode: int | None
    active_phases: int | None
    """Bit mask of active phases (bit 0 = L1)."""
    max_phase_power: float | None
    power: PhaseValues
    """Power per phase in W."""
    energy: PhaseValues
    """Energy per phase in Wh."""
    voltage: PhaseValues
    """Voltage per phase in V."""

    @classmethod
    def from_message(cls, root: RscpMessage, index: int) -> Self:
        """Parse a ``PM_DATA`` answer."""
        return cls(
            index=index,
            type=_enum_or_int(PowermeterType, root.find_int(RscpTag.PM_TYPE)),
            mode=root.find_int(RscpTag.PM_MODE),
            active_phases=root.find_int(RscpTag.PM_ACTIVE_PHASES),
            max_phase_power=root.find_float(RscpTag.PM_MAX_PHASE_POWER),
            power=PhaseValues(
                l1=root.find_float(RscpTag.PM_POWER_L1),
                l2=root.find_float(RscpTag.PM_POWER_L2),
                l3=root.find_float(RscpTag.PM_POWER_L3),
            ),
            energy=PhaseValues(
                l1=root.find_float(RscpTag.PM_ENERGY_L1),
                l2=root.find_float(RscpTag.PM_ENERGY_L2),
                l3=root.find_float(RscpTag.PM_ENERGY_L3),
            ),
            voltage=PhaseValues(
                l1=root.find_float(RscpTag.PM_VOLTAGE_L1),
                l2=root.find_float(RscpTag.PM_VOLTAGE_L2),
                l3=root.find_float(RscpTag.PM_VOLTAGE_L3),
            ),
        )
