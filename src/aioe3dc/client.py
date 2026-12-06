"""High level asynchronous client for E3/DC systems."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
import logging
from typing import TYPE_CHECKING, Literal, Self

from .connection import RscpConnection, raise_for_error
from .const import (
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    MAX_BATTERIES,
    MAX_POWERMETERS,
    MAX_PVIS,
    MAX_WALLBOXES,
    PowerLimitsResult,
    PowerMode,
)
from .exceptions import E3DCNotAvailableError, E3DCProtocolError, E3DCRequestError
from .models import (
    BatteryData,
    BatteryInfo,
    DcbData,
    FarmDevice,
    HistoryData,
    HomeAutomationSwitch,
    IdlePeriod,
    LiveData,
    ManualChargeState,
    PowermeterData,
    PowermeterInfo,
    PowerSettings,
    PviData,
    PviInfo,
    PviPhase,
    PviString,
    SavedError,
    SGReadyState,
    SystemInfo,
    SystemStatus,
    TimeInfo,
    WallboxData,
    WallboxEmsSettings,
    WallboxInfo,
    _enum_or_int,
    coerce_enum,
    parse_pvi_phase,
    parse_pvi_string,
    parse_pvi_temperature,
)
from .rscp.message import RscpMessage, RscpValue, pair_answers, response_tag, to_tag
from .rscp.tags import PowermeterType, PviType, RscpError, RscpTag, RscpType

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from types import TracebackType

_LOGGER = logging.getLogger(__name__)

_M = RscpMessage
_req = RscpMessage.request


def _root(items: Sequence[RscpMessage]) -> RscpMessage:
    """Wrap a list of answer items so they can be searched as one tree."""
    return RscpMessage.container(0, *items)


def _u16(tag: RscpTag, value: int) -> RscpMessage:
    return RscpMessage(tag, RscpType.Uint16, value)


class E3DCClient:
    """Asynchronous client for the local RSCP interface of an E3/DC system.

    Example::

        async with E3DCClient("192.168.1.10", "user@example.com", "pw", "key") as e3dc:
            info = await e3dc.get_system_info()
            live = await e3dc.poll()

    The client holds exactly one TCP session. All methods may be called
    concurrently from the same event loop; requests are serialized internally.
    See :class:`~aioe3dc.connection.RscpConnection` for details on connection
    handling and thread safety.
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        rscp_key: str,
        *,
        port: int = DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
        allow_unsafe_requests: bool = False,
    ) -> None:
        """Initialize the client (no I/O happens here).

        See :class:`~aioe3dc.connection.RscpConnection` for
        ``allow_unsafe_requests``.
        """
        self._connection = RscpConnection(
            host,
            username,
            password,
            rscp_key,
            port=port,
            timeout=timeout,
            allow_unsafe_requests=allow_unsafe_requests,
        )

    # ------------------------------------------------------------------ lifecycle

    @property
    def connection(self) -> RscpConnection:
        """The underlying RSCP connection."""
        return self._connection

    @property
    def connected(self) -> bool:
        """Return True while an authenticated session is open."""
        return self._connection.connected

    @property
    def user_level(self) -> int | None:
        """RSCP user level reported at login."""
        return self._connection.user_level

    async def connect(self) -> None:
        """Connect and authenticate. Raises on wrong credentials or key."""
        await self._connection.connect()

    async def close(self) -> None:
        """Close the session."""
        await self._connection.close()

    async def __aenter__(self) -> Self:
        """Connect when used as async context manager."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close on exit."""
        await self.close()

    # ------------------------------------------------------------------ raw access

    async def request(self, *messages: RscpMessage) -> tuple[RscpMessage, ...]:
        """Send raw RSCP items in one frame and return the raw answer items."""
        return await self._connection.request(*messages)

    async def request_value(self, tag: RscpTag | int | str) -> RscpValue:
        """Request a single value-less tag and return its (error checked) value.

        ``tag`` may be given as enum, raw number or name (``"EMS_REQ_POWER_PV"``).
        """
        return (await self._connection.request_one(_req(to_tag(tag)))).value

    async def _request_root(self, *messages: RscpMessage) -> RscpMessage:
        return _root(await self._connection.request(*messages))

    async def _query(self, *messages: RscpMessage) -> dict[RscpTag | int, RscpMessage]:
        """Send all messages in one frame; return answers keyed by request tag.

        Error semantics of aggregate calls: single values the device cannot
        deliver become ``None`` in the model, but if *no* item could be read at
        all, the error of the first item is raised. That way a coordinator gets
        an exception (entities unavailable) instead of a model full of ``None``.
        """
        answers = await self._connection.request(*messages)
        if not answers:
            msg = "device sent an empty answer frame"
            raise E3DCProtocolError(msg)
        if all(answer.is_error for answer in answers):
            raise_for_error(answers[0])
        return pair_answers(messages, answers)

    async def _request_checked(self, message: RscpMessage) -> RscpMessage:
        return await self._connection.request_one(message)

    # ------------------------------------------------------------------ system

    async def get_system_info(self) -> SystemInfo:
        """Return static system information (serial number, model, specs ...)."""
        answers = await self._query(
            _req(RscpTag.INFO_REQ_SERIAL_NUMBER),
            _req(RscpTag.INFO_REQ_MAC_ADDRESS),
            _req(RscpTag.INFO_REQ_SW_RELEASE),
            _req(RscpTag.INFO_REQ_PRODUCTION_DATE),
            _req(RscpTag.EMS_REQ_DERATE_AT_PERCENT_VALUE),
            _req(RscpTag.EMS_REQ_DERATE_AT_POWER_VALUE),
            _req(RscpTag.EMS_REQ_INSTALLED_PEAK_POWER),
            _req(RscpTag.EMS_REQ_EXT_SRC_AVAILABLE),
            _req(RscpTag.EMS_REQ_GET_SYS_SPECS),
        )
        serial = answers.get(RscpTag.INFO_REQ_SERIAL_NUMBER)
        if serial is None:
            msg = "device did not answer INFO_REQ_SERIAL_NUMBER"
            raise E3DCProtocolError(msg)
        raise_for_error(serial)
        return SystemInfo.from_answers(answers)

    async def get_software_release(self) -> str | None:
        """Return the firmware version."""
        answer = await self._request_checked(_req(RscpTag.INFO_REQ_SW_RELEASE))
        return answer.as_str()

    async def poll(self) -> LiveData:
        """Return the current power flow in a single round trip."""
        answers = await self._query(
            _req(RscpTag.INFO_REQ_UTC_TIME),
            _req(RscpTag.EMS_REQ_POWER_PV),
            _req(RscpTag.EMS_REQ_POWER_BAT),
            _req(RscpTag.EMS_REQ_POWER_HOME),
            _req(RscpTag.EMS_REQ_POWER_GRID),
            _req(RscpTag.EMS_REQ_POWER_ADD),
            _req(RscpTag.EMS_REQ_POWER_WB_ALL),
            _req(RscpTag.EMS_REQ_POWER_WB_SOLAR),
            _req(RscpTag.EMS_REQ_BAT_SOC),
            _req(RscpTag.EMS_REQ_AUTARKY),
            _req(RscpTag.EMS_REQ_SELF_CONSUMPTION),
        )
        return LiveData.from_answers(answers)

    async def get_system_status(self) -> SystemStatus:
        """Return the decoded EMS status flags."""
        answer = await self._request_checked(_req(RscpTag.EMS_REQ_SYS_STATUS))
        raw = answer.as_int()
        if raw is None:
            msg = f"unexpected answer to EMS_REQ_SYS_STATUS: {answer!r}"
            raise E3DCProtocolError(msg)
        return SystemStatus.from_raw(raw)

    async def get_time_info(self) -> TimeInfo:
        """Return UTC time, local time and time zone of the device."""
        answers = await self._query(
            _req(RscpTag.INFO_REQ_UTC_TIME),
            _req(RscpTag.INFO_REQ_TIME),
            _req(RscpTag.INFO_REQ_TIME_ZONE),
        )
        return TimeInfo.from_answers(answers)

    async def get_ip_address(self) -> str | None:
        """Return the IP address the device reports for itself."""
        answer = await self._request_checked(_req(RscpTag.INFO_REQ_IP_ADDRESS))
        return answer.as_str()

    async def get_remote_control_ip(self) -> str | None:
        """Return the IP of an external EMS remote control.

        The device reports an empty string when none is configured.
        """
        answer = await self._request_checked(_req(RscpTag.EMS_REQ_IP_REMOTE_CONTROL))
        return answer.as_str()

    async def get_saved_errors(self) -> list[SavedError]:
        """Return the error history.

        Raises:
            E3DCAccessDeniedError: if the user level is not sufficient.
            E3DCNotSupportedError: if the device has no error history
                (e.g. the master of an E3/DC farm).
        """
        answer = await self._request_checked(_req(RscpTag.EH_REQ_GET_SAVED_ERRORS))
        return [
            SavedError.from_message(row)
            for row in answer.iter_children(RscpTag.EH_PARAM_ROW)
        ]

    async def get_sgready_state(self, index: int = 0) -> SGReadyState:
        """Return the SG Ready state."""
        answer = await self._request_checked(
            _M.container(
                RscpTag.SGR_REQ_DATA,
                _u16(RscpTag.SGR_INDEX, index),
                _req(RscpTag.SGR_REQ_STATE),
            )
        )
        return SGReadyState.from_message(answer, index)

    # ------------------------------------------------------------------ EMS settings

    async def get_power_settings(self) -> PowerSettings:
        """Return power limits and SmartPower / SmartCharge settings."""
        answer = await self._request_checked(_req(RscpTag.EMS_REQ_GET_POWER_SETTINGS))
        return PowerSettings.from_message(answer)

    async def set_power_limits(
        self,
        enabled: bool,
        *,
        max_charge: int | None = None,
        max_discharge: int | None = None,
        discharge_start: int | None = None,
    ) -> PowerLimitsResult:
        """Enable/disable battery power limits and optionally set the values (W).

        Returns ``NON_OPTIMAL`` if the device accepted but adjusted a value.

        Raises:
            E3DCRequestError: if the device rejected the change.
        """
        items = [_M(RscpTag.EMS_POWER_LIMITS_USED, RscpType.Bool, enabled)]
        if enabled:
            for tag, value in (
                (RscpTag.EMS_MAX_DISCHARGE_POWER, max_discharge),
                (RscpTag.EMS_MAX_CHARGE_POWER, max_charge),
                (RscpTag.EMS_DISCHARGE_START_POWER, discharge_start),
            ):
                if value is not None:
                    items.append(_M(tag, RscpType.Uint32, value))
        return await self._set_power_settings(*items)

    async def set_powersave(self, enabled: bool) -> PowerLimitsResult:
        """Enable or disable SmartPower power save mode."""
        return await self._set_power_settings(
            _M(RscpTag.EMS_POWERSAVE_ENABLED, RscpType.UChar8, int(enabled))
        )

    async def set_weather_regulated_charge(self, enabled: bool) -> PowerLimitsResult:
        """Enable or disable SmartCharge weather regulated charging."""
        return await self._set_power_settings(
            _M(
                RscpTag.EMS_WEATHER_REGULATED_CHARGE_ENABLED,
                RscpType.UChar8,
                int(enabled),
            )
        )

    async def _set_power_settings(self, *items: RscpMessage) -> PowerLimitsResult:
        answer = await self._request_checked(
            _M.container(RscpTag.EMS_REQ_SET_POWER_SETTINGS, *items)
        )
        result = PowerLimitsResult.SUCCESS
        for child in answer.children:
            if child.is_error or child.value == -1:
                raise E3DCRequestError(
                    child.tag, child.error, f"device rejected power setting {child!r}"
                )
            if child.value == 1:
                result = PowerLimitsResult.NON_OPTIMAL
        return result

    async def get_power_mode(self) -> int | None:
        """Return the current EMS mode (``EMS_MODE``)."""
        answer = await self._request_checked(_req(RscpTag.EMS_REQ_MODE))
        return answer.as_int()

    async def set_power_mode(self, mode: PowerMode | int, value: int = 0) -> int | None:
        """Force the battery into a power mode.

        Args:
            mode: see :class:`PowerMode`. ``AUTO`` returns to normal operation.
            value: power in W for charge / discharge modes.

        The mode has to be refreshed periodically (the device falls back to
        ``AUTO`` after a short time). Returns the device answer
        (``EMS_SET_POWER``).
        """
        answer = await self._request_checked(
            _M.container(
                RscpTag.EMS_REQ_SET_POWER,
                _M(RscpTag.EMS_REQ_SET_POWER_MODE, RscpType.UChar8, int(mode)),
                _M(RscpTag.EMS_REQ_SET_POWER_VALUE, RscpType.Int32, value),
            )
        )
        return answer.as_int()

    async def get_manual_charge(self) -> ManualChargeState:
        """Return the state of the manual charge function."""
        answer = await self._request_checked(_req(RscpTag.EMS_REQ_GET_MANUAL_CHARGE))
        return ManualChargeState.from_message(answer)

    async def start_manual_charge(self, energy_wh: int) -> bool:
        """Start a manual grid charge of ``energy_wh``; 0 stops it.

        Returns True if the device accepted the request.
        """
        if energy_wh < 0:
            msg = "energy must not be negative"
            raise ValueError(msg)
        answer = await self._request_checked(
            _M(RscpTag.EMS_REQ_START_MANUAL_CHARGE, RscpType.Uint32, energy_wh)
        )
        return bool(answer.as_bool())

    async def get_idle_periods(self) -> list[IdlePeriod]:
        """Return all configured idle periods."""
        answer = await self._request_checked(_req(RscpTag.EMS_REQ_GET_IDLE_PERIODS))
        return [
            IdlePeriod.from_message(period)
            for period in answer.iter_children(RscpTag.EMS_IDLE_PERIOD)
        ]

    async def set_idle_periods(self, periods: Iterable[IdlePeriod]) -> bool:
        """Write idle periods. Periods not included are left unchanged.

        Raises:
            ValueError: if a period is invalid (see :meth:`IdlePeriod.validate`).
        """
        periods = list(periods)
        for period in periods:
            period.validate()
        items = [
            _M.container(
                RscpTag.EMS_IDLE_PERIOD,
                _M(RscpTag.EMS_IDLE_PERIOD_TYPE, RscpType.UChar8, int(period.type)),
                _M(RscpTag.EMS_IDLE_PERIOD_DAY, RscpType.UChar8, period.weekday),
                _M(RscpTag.EMS_IDLE_PERIOD_ACTIVE, RscpType.Bool, period.active),
                _M.container(
                    RscpTag.EMS_IDLE_PERIOD_START,
                    _M(
                        RscpTag.EMS_IDLE_PERIOD_HOUR, RscpType.UChar8, period.start.hour
                    ),
                    _M(
                        RscpTag.EMS_IDLE_PERIOD_MINUTE,
                        RscpType.UChar8,
                        period.start.minute,
                    ),
                ),
                _M.container(
                    RscpTag.EMS_IDLE_PERIOD_END,
                    _M(RscpTag.EMS_IDLE_PERIOD_HOUR, RscpType.UChar8, period.end.hour),
                    _M(
                        RscpTag.EMS_IDLE_PERIOD_MINUTE,
                        RscpType.UChar8,
                        period.end.minute,
                    ),
                ),
            )
            for period in periods
        ]
        if not items:
            msg = "at least one idle period is required"
            raise ValueError(msg)
        answer = await self._request_checked(
            _M.container(RscpTag.EMS_REQ_SET_IDLE_PERIODS, *items)
        )
        return answer.as_int() == 1

    async def get_history(
        self, start: datetime, span: timedelta, interval: timedelta | None = None
    ) -> HistoryData:
        """Return aggregated database values for ``span`` beginning at ``start``.

        The database counts in the wall clock time of the device and expects the
        start as that wall clock time encoded like UTC. ``start`` must therefore
        be a naive datetime holding the wall clock time as seen by the device.

        Raises:
            ValueError: if ``start`` is timezone aware or ``span`` is not positive.
        """
        if start.tzinfo is not None:
            msg = "start must be a naive datetime in the wall clock time of the device"
            raise ValueError(msg)
        if span <= timedelta(0):
            msg = "span must be positive"
            raise ValueError(msg)
        seconds = int(span.total_seconds())
        step = int(interval.total_seconds()) if interval is not None else seconds
        answer = await self._request_checked(
            _M.container(
                RscpTag.DB_REQ_HISTORY_DATA_DAY,
                _M(
                    RscpTag.DB_REQ_HISTORY_TIME_START,
                    RscpType.Uint64,
                    int(start.replace(tzinfo=UTC).timestamp()),
                ),
                _M(RscpTag.DB_REQ_HISTORY_TIME_INTERVAL, RscpType.Uint64, step),
                _M(RscpTag.DB_REQ_HISTORY_TIME_SPAN, RscpType.Uint64, seconds),
            )
        )
        summary = answer.find(RscpTag.DB_SUM_CONTAINER) or answer
        return HistoryData.from_message(summary, start, span)

    async def get_period_history(
        self, period: Literal["day", "month", "year"], day: date
    ) -> HistoryData:
        """Return the database totals of the calendar day, month or year of ``day``.

        The database counts in the wall clock time of the device and expects the
        start as that wall clock time, so ``day`` must be the date as seen by the
        device. The span follows the calendar (month length, leap years).
        """
        if period == "day":
            first = day
            end = day + timedelta(days=1)
        elif period == "month":
            first = day.replace(day=1)
            end = (first + timedelta(days=32)).replace(day=1)
        else:
            first = date(day.year, 1, 1)
            end = date(day.year + 1, 1, 1)
        start = datetime.combine(first, time())
        return await self.get_history(start, end - first)

    # ------------------------------------------------------------------ farm

    async def get_farm_devices(self) -> list[FarmDevice]:
        """Return the members of an E3/DC farm (only on the farm controller)."""
        answer = await self._request_checked(_req(RscpTag.FARM_REQ_CONNECTED_DEVICES))
        devices = list(answer.iter_children(RscpTag.FARM_PARAM_DEVICE))
        if not devices and answer.find(RscpTag.FARM_PARAM_SERIALNO) is not None:
            devices = [answer]  # a single member without wrapping container
        return [FarmDevice.from_message(device) for device in devices]

    # ------------------------------------------------------------------ home automation

    async def get_switches(self) -> list[HomeAutomationSwitch]:
        """Return the switches of the built-in home automation."""
        answers = await self._query(
            _req(RscpTag.HA_REQ_DATAPOINT_LIST), _req(RscpTag.HA_REQ_ACTUATOR_STATES)
        )
        descriptions = answers.get(RscpTag.HA_REQ_DATAPOINT_LIST)
        states = answers.get(RscpTag.HA_REQ_ACTUATOR_STATES)
        state_list = states.children if states is not None else ()
        result = []
        for position, item in enumerate(descriptions.children if descriptions else ()):
            state = (
                state_list[position].find_value(RscpTag.HA_DATAPOINT_STATE)
                if position < len(state_list)
                else None
            )
            result.append(
                HomeAutomationSwitch(
                    id=item.find_int(RscpTag.HA_DATAPOINT_INDEX),
                    type=item.find_int(RscpTag.HA_DATAPOINT_TYPE),
                    name=item.find_str(RscpTag.HA_DATAPOINT_NAME),
                    status=state if isinstance(state, (str, int)) else None,
                )
            )
        return result

    async def set_switch(self, switch_id: int, command: Literal["on", "off"]) -> bool:
        """Switch a home automation actuator."""
        answer = await self._request_checked(
            _M.container(
                RscpTag.HA_REQ_COMMAND_ACTUATOR,
                _u16(RscpTag.HA_DATAPOINT_INDEX, switch_id),
                _M(RscpTag.HA_REQ_COMMAND, RscpType.CString, command),
            )
        )
        return bool(answer.as_bool())

    # ------------------------------------------------------------------ wallbox

    async def get_wallbox_data(self, index: int = 0) -> WallboxData:
        """Return live data of the wallbox with ``index``."""
        answer = await self._request_checked(
            self._wallbox_request(
                index,
                _req(RscpTag.WB_REQ_EXTERN_DATA_ALG),
                _req(RscpTag.WB_REQ_EXTERN_DATA_SUN),
                _req(RscpTag.WB_REQ_EXTERN_DATA_NET),
                _req(RscpTag.WB_REQ_APP_SOFTWARE),
                _req(RscpTag.WB_REQ_KEY_STATE),
            )
        )
        if not any(
            not child.is_error
            for child in answer.children
            if child.tag != RscpTag.WB_INDEX
        ):
            raise E3DCNotAvailableError(
                RscpTag.WB_DATA,
                RscpError.RSCP_ERR_NOT_AVAILABLE,
                f"no wallbox with index {index}",
            )
        return WallboxData.from_message(answer, index)

    async def get_wallboxes(self) -> list[WallboxInfo]:
        """Scan for connected wallboxes and return their identification data.

        Farm controllers have no wallboxes of their own (they belong to the
        farm members), check ``SystemInfo.is_farm_controller`` before calling.
        """
        found = []
        for index in range(MAX_WALLBOXES):
            try:
                info = await self.get_wallbox_info(index)
            except E3DCRequestError:
                continue
            if info.present:
                found.append(info)
        return found

    async def get_wallbox_info(self, index: int = 0) -> WallboxInfo:
        """Return identification data of the wallbox with ``index``."""
        answer = await self._request_checked(
            self._wallbox_request(
                index,
                _req(RscpTag.WB_REQ_FIRMWARE_VERSION),
                _req(RscpTag.WB_REQ_MAC_ADDRESS),
                _req(RscpTag.WB_REQ_DEVICE_NAME),
                _req(RscpTag.WB_REQ_SERIAL),
                _req(RscpTag.WB_REQ_WALLBOX_TYPE),
                _req(RscpTag.WB_REQ_LOWER_CURRENT_LIMIT),
                _req(RscpTag.WB_REQ_UPPER_CURRENT_LIMIT),
            )
        )
        return WallboxInfo.from_message(answer, index)

    async def get_wallbox_ems_settings(self) -> WallboxEmsSettings:
        """Return how wallboxes may use the battery."""
        answers = await self._query(
            _req(RscpTag.EMS_REQ_BATTERY_BEFORE_CAR_MODE),
            _req(RscpTag.EMS_REQ_BATTERY_TO_CAR_MODE),
            _req(RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL),
            _req(RscpTag.EMS_REQ_GET_WALLBOX_ENFORCE_POWER_ASSIGNMENT),
        )
        return WallboxEmsSettings.from_answers(answers)

    async def set_wallbox_sun_mode(self, index: int, enabled: bool) -> bool:
        """Switch between sun-only (True) and mixed (False) charging."""
        return await self._wallbox_extern(index, 0, 1 if enabled else 2)

    async def set_wallbox_schuko(self, index: int, on: bool) -> bool:
        """Switch the schuko socket of the wallbox."""
        return await self._wallbox_extern(index, 5, 1 if on else 0)

    async def set_wallbox_max_charge_current(self, index: int, current: int) -> bool:
        """Set the maximum charge current in A (the wallbox may clip it)."""
        if not 0 <= current <= 255:
            msg = "current must be between 0 and 255 A"
            raise ValueError(msg)
        return await self._wallbox_extern(
            index, 2, current, request=RscpTag.WB_REQ_SET_PARAM_1
        )

    async def toggle_wallbox_charging(self, index: int) -> bool:
        """Start or stop charging."""
        return await self._wallbox_extern(index, 4, 1)

    async def toggle_wallbox_phases(self, index: int) -> bool:
        """Toggle between 1 and 3 phase charging (not in automatic phase mode)."""
        return await self._wallbox_extern(index, 3, 1)

    async def set_battery_to_car_mode(self, enabled: bool) -> bool:
        """Allow wallboxes to discharge the battery. Returns the new state."""
        return await self._set_uchar_mode(
            RscpTag.EMS_REQ_SET_BATTERY_TO_CAR_MODE, enabled
        )

    async def set_battery_before_car_mode(self, enabled: bool) -> bool:
        """Charge the battery before the car. Returns the new state.

        Note: E3/DC only accepts this if battery-to-car mode is disabled.
        """
        return await self._set_uchar_mode(
            RscpTag.EMS_REQ_SET_BATTERY_BEFORE_CAR_MODE, enabled
        )

    async def set_wallbox_discharge_battery_until(self, percent: int) -> int | None:
        """Set the SoC down to which wallboxes may discharge the battery.

        Returns the value read back from the device.
        """
        if not 0 <= percent <= 100:
            msg = "percent must be between 0 and 100"
            raise ValueError(msg)
        answers = await self._query(
            _M(RscpTag.EMS_REQ_SET_WB_DISCHARGE_BAT_UNTIL, RscpType.Uint32, percent),
            _req(RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL),
        )
        if (
            answer := answers.get(RscpTag.EMS_REQ_SET_WB_DISCHARGE_BAT_UNTIL)
        ) is not None:
            raise_for_error(answer)
        current = answers.get(RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL)
        return current.as_int() if current is not None else None

    async def set_wallbox_enforce_power_assignment(self, enabled: bool) -> bool:
        """Enforce the configured power assignment for wallboxes."""
        answer = await self._request_checked(
            _M(
                RscpTag.EMS_REQ_SET_WALLBOX_ENFORCE_POWER_ASSIGNMENT,
                RscpType.Bool,
                enabled,
            )
        )
        return bool(answer.as_bool())

    async def _set_uchar_mode(self, tag: RscpTag, enabled: bool) -> bool:
        answer = await self._request_checked(_M(tag, RscpType.UChar8, int(enabled)))
        value = answer.value
        if value == 255 or not isinstance(value, int):
            raise E3DCRequestError(tag, None, f"device rejected {tag.name}={enabled}")
        return bool(value)

    @staticmethod
    def _wallbox_request(index: int, *items: RscpMessage) -> RscpMessage:
        return _M.container(
            RscpTag.WB_REQ_DATA, _M(RscpTag.WB_INDEX, RscpType.UChar8, index), *items
        )

    async def _wallbox_extern(
        self,
        index: int,
        position: int,
        value: int,
        *,
        request: RscpTag = RscpTag.WB_REQ_SET_EXTERN,
    ) -> bool:
        """Send a 6 byte ``WB_EXTERN_DATA`` command with one byte set."""
        data = bytearray(6)
        data[position] = value
        answer = await self._request_checked(
            self._wallbox_request(
                index,
                _M.container(
                    request,
                    _M(RscpTag.WB_EXTERN_DATA, RscpType.ByteArray, bytes(data)),
                    _M(RscpTag.WB_EXTERN_DATA_LEN, RscpType.UChar8, len(data)),
                ),
            )
        )
        result = answer.find(response_tag(request))
        return result is not None and not result.is_error

    # ------------------------------------------------------------------ batteries

    async def get_batteries(self) -> list[BatteryInfo]:
        """Scan for installed batteries."""
        found = []
        for index in range(MAX_BATTERIES):
            root = await self._request_root(
                _M.container(
                    RscpTag.BAT_REQ_DATA,
                    _u16(RscpTag.BAT_INDEX, index),
                    _req(RscpTag.BAT_REQ_DCB_COUNT),
                )
            )
            dcb_count = root.find_int(RscpTag.BAT_DCB_COUNT)
            if dcb_count is not None:
                found.append(BatteryInfo(index=index, dcb_count=dcb_count))
        return found

    async def get_battery_data(
        self, index: int = 0, dcbs: Iterable[int] | None = None
    ) -> BatteryData:
        """Return data of battery ``index`` including its DCB modules.

        Args:
            index: battery index (see :meth:`get_batteries`).
            dcbs: DCB indexes to read; defaults to all modules. Pass ``()`` to
                skip the per module requests.
        """
        tags = (
            RscpTag.BAT_REQ_ASOC,
            RscpTag.BAT_REQ_CHARGE_CYCLES,
            RscpTag.BAT_REQ_CURRENT,
            RscpTag.BAT_REQ_DCB_COUNT,
            RscpTag.BAT_REQ_DESIGN_CAPACITY,
            RscpTag.BAT_REQ_DEVICE_NAME,
            RscpTag.BAT_REQ_DEVICE_STATE,
            RscpTag.BAT_REQ_EOD_VOLTAGE,
            RscpTag.BAT_REQ_ERROR_CODE,
            RscpTag.BAT_REQ_FCC,
            RscpTag.BAT_REQ_MAX_BAT_VOLTAGE,
            RscpTag.BAT_REQ_MAX_CHARGE_CURRENT,
            RscpTag.BAT_REQ_MAX_DISCHARGE_CURRENT,
            RscpTag.BAT_REQ_MAX_DCB_CELL_TEMPERATURE,
            RscpTag.BAT_REQ_MIN_DCB_CELL_TEMPERATURE,
            RscpTag.BAT_REQ_MODULE_VOLTAGE,
            RscpTag.BAT_REQ_RC,
            RscpTag.BAT_REQ_READY_FOR_SHUTDOWN,
            RscpTag.BAT_REQ_RSOC,
            RscpTag.BAT_REQ_RSOC_REAL,
            RscpTag.BAT_REQ_STATUS_CODE,
            RscpTag.BAT_REQ_TERMINAL_VOLTAGE,
            RscpTag.BAT_REQ_TOTAL_USE_TIME,
            RscpTag.BAT_REQ_TOTAL_DISCHARGE_TIME,
            RscpTag.BAT_REQ_TRAINING_MODE,
            RscpTag.BAT_REQ_USABLE_CAPACITY,
            RscpTag.BAT_REQ_USABLE_REMAINING_CAPACITY,
        )
        answer = await self._request_checked(
            _M.container(
                RscpTag.BAT_REQ_DATA,
                _u16(RscpTag.BAT_INDEX, index),
                *(_req(tag) for tag in tags),
            )
        )
        if dcbs is None:
            dcbs = range(answer.find_int(RscpTag.BAT_DCB_COUNT) or 0)

        modules: dict[int, DcbData] = {}
        for dcb in dcbs:
            dcb_answer = await self._request_root(
                _M.container(
                    RscpTag.BAT_REQ_DATA,
                    _u16(RscpTag.BAT_INDEX, index),
                    _u16(RscpTag.BAT_REQ_DCB_ALL_CELL_TEMPERATURES, dcb),
                    _u16(RscpTag.BAT_REQ_DCB_ALL_CELL_VOLTAGES, dcb),
                    _u16(RscpTag.BAT_REQ_DCB_INFO, dcb),
                )
            )
            if (module := DcbData.from_message(dcb_answer, dcb)) is not None:
                modules[dcb] = module
        return BatteryData.from_message(answer, index, modules)

    # ------------------------------------------------------------------ PV inverters

    async def get_pvis(self) -> list[PviInfo]:
        """Scan for installed PV inverters."""
        found = []
        for index in range(MAX_PVIS):
            root = await self._request_root(
                _M.container(
                    RscpTag.PVI_REQ_DATA,
                    _u16(RscpTag.PVI_INDEX, index),
                    _req(RscpTag.PVI_REQ_TYPE),
                    _req(RscpTag.PVI_REQ_USED_STRING_COUNT),
                    _req(RscpTag.PVI_REQ_AC_MAX_PHASE_COUNT),
                )
            )
            pvi_type = root.find_int(RscpTag.PVI_TYPE)
            if pvi_type is None:
                continue
            found.append(
                PviInfo(
                    index=index,
                    type=_enum_or_int(PviType, pvi_type),
                    phases=root.find_int(RscpTag.PVI_AC_MAX_PHASE_COUNT) or 0,
                    strings=root.find_int(RscpTag.PVI_USED_STRING_COUNT) or 0,
                )
            )
        return found

    async def get_pvi_data(
        self,
        index: int = 0,
        *,
        phases: Iterable[int] | None = None,
        strings: Iterable[int] | None = None,
    ) -> PviData:
        """Return data of PV inverter ``index``.

        ``phases`` / ``strings`` default to all phases / used strings.
        """
        tags = (
            RscpTag.PVI_REQ_AC_MAX_PHASE_COUNT,
            RscpTag.PVI_REQ_TEMPERATURE_COUNT,
            RscpTag.PVI_REQ_DC_MAX_STRING_COUNT,
            RscpTag.PVI_REQ_USED_STRING_COUNT,
            RscpTag.PVI_REQ_TYPE,
            RscpTag.PVI_REQ_SERIAL_NUMBER,
            RscpTag.PVI_REQ_VERSION,
            RscpTag.PVI_REQ_ON_GRID,
            RscpTag.PVI_REQ_STATE,
            RscpTag.PVI_REQ_LAST_ERROR,
            RscpTag.PVI_REQ_COS_PHI,
            RscpTag.PVI_REQ_VOLTAGE_MONITORING,
            RscpTag.PVI_REQ_POWER_MODE,
            RscpTag.PVI_REQ_SYSTEM_MODE,
            RscpTag.PVI_REQ_FREQUENCY_UNDER_OVER,
            RscpTag.PVI_REQ_MAX_TEMPERATURE,
            RscpTag.PVI_REQ_MIN_TEMPERATURE,
            RscpTag.PVI_REQ_AC_MAX_APPARENTPOWER,
            RscpTag.PVI_REQ_DEVICE_STATE,
        )
        answer = await self._request_checked(
            _M.container(
                RscpTag.PVI_REQ_DATA,
                _u16(RscpTag.PVI_INDEX, index),
                *(_req(tag) for tag in tags),
            )
        )

        temperatures: list[float | None] = []
        for sensor in range(answer.find_int(RscpTag.PVI_TEMPERATURE_COUNT) or 0):
            root = await self._pvi_sub_request(
                index, _u16(RscpTag.PVI_REQ_TEMPERATURE, sensor)
            )
            temperatures.append(parse_pvi_temperature(root))

        if phases is None:
            phases = range(answer.find_int(RscpTag.PVI_AC_MAX_PHASE_COUNT) or 0)
        phase_data: dict[int, PviPhase] = {}
        for phase in phases:
            root = await self._pvi_sub_request(
                index,
                *(
                    _u16(tag, phase)
                    for tag in (
                        RscpTag.PVI_REQ_AC_POWER,
                        RscpTag.PVI_REQ_AC_VOLTAGE,
                        RscpTag.PVI_REQ_AC_CURRENT,
                        RscpTag.PVI_REQ_AC_APPARENTPOWER,
                        RscpTag.PVI_REQ_AC_REACTIVEPOWER,
                        RscpTag.PVI_REQ_AC_ENERGY_ALL,
                        RscpTag.PVI_REQ_AC_ENERGY_GRID_CONSUMPTION,
                    )
                ),
            )
            phase_data[phase] = parse_pvi_phase(root, phase)

        if strings is None:
            strings = range(answer.find_int(RscpTag.PVI_USED_STRING_COUNT) or 0)
        string_data: dict[int, PviString] = {}
        for string in strings:
            root = await self._pvi_sub_request(
                index,
                *(
                    _u16(tag, string)
                    for tag in (
                        RscpTag.PVI_REQ_DC_POWER,
                        RscpTag.PVI_REQ_DC_VOLTAGE,
                        RscpTag.PVI_REQ_DC_CURRENT,
                        RscpTag.PVI_REQ_DC_STRING_ENERGY_ALL,
                    )
                ),
            )
            string_data[string] = parse_pvi_string(root, string)

        return PviData.from_message(
            answer,
            index,
            temperatures=tuple(temperatures),
            phases=phase_data,
            strings=string_data,
        )

    async def _pvi_sub_request(self, index: int, *items: RscpMessage) -> RscpMessage:
        return await self._request_root(
            _M.container(RscpTag.PVI_REQ_DATA, _u16(RscpTag.PVI_INDEX, index), *items)
        )

    # ------------------------------------------------------------------ power meters

    async def get_powermeters(self) -> list[PowermeterInfo]:
        """Scan for installed power meters."""
        found = []
        for index in range(MAX_POWERMETERS):
            root = await self._request_root(
                _M.container(
                    RscpTag.PM_REQ_DATA,
                    _u16(RscpTag.PM_INDEX, index),
                    _req(RscpTag.PM_REQ_TYPE),
                )
            )
            pm_type = root.find_int(RscpTag.PM_TYPE)
            if pm_type is not None:
                found.append(
                    PowermeterInfo(
                        index=index, type=coerce_enum(PowermeterType, pm_type)
                    )
                )
        return found

    async def get_powermeter_data(self, index: int = 0) -> PowermeterData:
        """Return data of power meter ``index``."""
        tags = (
            RscpTag.PM_REQ_POWER_L1,
            RscpTag.PM_REQ_POWER_L2,
            RscpTag.PM_REQ_POWER_L3,
            RscpTag.PM_REQ_VOLTAGE_L1,
            RscpTag.PM_REQ_VOLTAGE_L2,
            RscpTag.PM_REQ_VOLTAGE_L3,
            RscpTag.PM_REQ_ENERGY_L1,
            RscpTag.PM_REQ_ENERGY_L2,
            RscpTag.PM_REQ_ENERGY_L3,
            RscpTag.PM_REQ_MAX_PHASE_POWER,
            RscpTag.PM_REQ_ACTIVE_PHASES,
            RscpTag.PM_REQ_TYPE,
            RscpTag.PM_REQ_MODE,
        )
        answer = await self._request_checked(
            _M.container(
                RscpTag.PM_REQ_DATA,
                _u16(RscpTag.PM_INDEX, index),
                *(_req(tag) for tag in tags),
            )
        )
        return PowermeterData.from_message(answer, index)

    def __repr__(self) -> str:
        """Return a short description without secrets."""
        return f"E3DCClient({self._connection.host}:{self._connection.port})"
