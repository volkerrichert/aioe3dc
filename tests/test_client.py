"""Tests for the high level client against the fake E3/DC."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
import struct
from typing import Literal

import pytest

from aioe3dc import (
    E3DCAccessDeniedError,
    E3DCClient,
    E3DCModel,
    E3DCNotAvailableError,
    E3DCNotSupportedError,
    E3DCRequestError,
    IdlePeriod,
    IdlePeriodType,
    PowerLimitsResult,
    PowermeterType,
    PowerMode,
    PviType,
    RscpError,
    RscpMessage,
    RscpTag,
    RscpType,
    SystemInfo,
    is_farm_controller_serial,
    model_from_serial,
)
from aioe3dc.rscp import response_tag

from .fake_server import FakeE3DC, error

M = RscpMessage
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def index_of(request: RscpMessage, tag: RscpTag) -> int:
    value = request.find_int(tag)
    assert value is not None
    return value


async def test_system_info(server: FakeE3DC, client: E3DCClient) -> None:
    server.value(RscpTag.INFO_REQ_SERIAL_NUMBER, RscpType.CString, "S10-723456789")
    server.value(RscpTag.INFO_REQ_MAC_ADDRESS, RscpType.CString, "00:11:22:33:44:55")
    server.value(RscpTag.INFO_REQ_SW_RELEASE, RscpType.CString, "S10_2026_01")
    server.value(RscpTag.EMS_REQ_DERATE_AT_PERCENT_VALUE, RscpType.Float32, 0.7)
    server.value(RscpTag.EMS_REQ_DERATE_AT_POWER_VALUE, RscpType.Float32, 7000.0)
    server.value(RscpTag.EMS_REQ_INSTALLED_PEAK_POWER, RscpType.Uint32, 10000)
    server.value(RscpTag.EMS_REQ_EXT_SRC_AVAILABLE, RscpType.UChar8, 1)

    def spec(name: str, value: int) -> RscpMessage:
        return M.container(
            RscpTag.EMS_SYS_SPEC,
            M(RscpTag.EMS_SYS_SPEC_NAME, RscpType.CString, name),
            M(RscpTag.EMS_SYS_SPEC_VALUE_INT, RscpType.Int32, value),
        )

    server.on(
        RscpTag.EMS_REQ_GET_SYS_SPECS,
        M.container(
            RscpTag.EMS_GET_SYS_SPECS,
            spec("installedBatteryCapacity", 13800),
            spec("maxAcPower", 12000),
            spec("maxBatChargePower", 6000),
            spec("maxBatDischargPower", 6500),
            spec("startDischargeDefault", 65),
            M.container(
                RscpTag.EMS_SYS_SPEC,
                M(RscpTag.EMS_SYS_SPEC_NAME, RscpType.CString, "hwVariant"),
                M(RscpTag.EMS_SYS_SPEC_VALUE_STRING, RscpType.CString, "X"),
            ),
        ),
    )
    info = await client.get_system_info()
    assert info.serial_number == "S10-723456789"
    assert info.model is E3DCModel.S10E
    assert info.mac_address == "00:11:22:33:44:55"
    assert info.software_release == "S10_2026_01"
    assert info.production_date is None  # not answered -> None, no exception
    assert info.derate_at_percent_value == pytest.approx(0.7)  # raw fraction
    assert info.derate_at_power_value == 7000.0
    assert info.installed_peak_power == 10000
    assert info.installed_battery_capacity == 13800
    assert info.max_battery_discharge_power == 6500
    assert info.start_discharge_default == 65
    assert info.external_source_available is True
    assert info.system_specs["hwVariant"] == "X"
    # everything was fetched in a single round trip
    assert server.connections == 1


async def test_system_info_requires_serial(client: E3DCClient) -> None:
    with pytest.raises(E3DCNotAvailableError):
        await client.get_system_info()


async def test_poll(server: FakeE3DC, client: E3DCClient) -> None:
    server.value(RscpTag.INFO_REQ_UTC_TIME, RscpType.Timestamp, NOW)
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 5000)
    server.value(RscpTag.EMS_REQ_POWER_BAT, RscpType.Int32, -1000)
    server.value(RscpTag.EMS_REQ_POWER_HOME, RscpType.Int32, 800)
    server.value(RscpTag.EMS_REQ_POWER_GRID, RscpType.Int32, -3200)
    server.value(RscpTag.EMS_REQ_POWER_ADD, RscpType.Int32, -150)
    server.value(RscpTag.EMS_REQ_POWER_WB_ALL, RscpType.Int32, 0)
    server.value(RscpTag.EMS_REQ_BAT_SOC, RscpType.UChar8, 77)
    server.value(RscpTag.EMS_REQ_AUTARKY, RscpType.Float32, 100.0)
    server.value(RscpTag.EMS_REQ_SELF_CONSUMPTION, RscpType.Float32, 42.5)
    live = await client.poll()
    assert live.timestamp == NOW
    assert live.solar_power == 5000
    assert live.battery_power == -1000
    assert live.grid_power == -3200
    assert live.additional_power == -150  # raw device sign
    assert live.wallbox_power == 0
    assert live.wallbox_solar_power is None
    assert live.state_of_charge == 77
    assert live.self_consumption == 42.5
    assert len(server.received) == 11


async def test_system_status(server: FakeE3DC, client: E3DCClient) -> None:
    raw = (1 << 0) | (1 << 7) | (0b10 << 8) | (1 << 15) | (1 << 21)
    server.value(RscpTag.EMS_REQ_SYS_STATUS, RscpType.Uint32, raw)
    status = await client.get_system_status()
    assert status.raw == raw
    assert status.dcdc_alive
    assert status.ems_alive
    assert not status.power_meter_alive
    assert status.ac_coupling_mode == 2
    assert status.power_save_enabled
    assert status.soc_sync_requested


async def test_time_info(server: FakeE3DC, client: E3DCClient) -> None:
    server.value(RscpTag.INFO_REQ_UTC_TIME, RscpType.Timestamp, NOW)
    server.value(RscpTag.INFO_REQ_TIME, RscpType.Timestamp, NOW + timedelta(hours=1))
    server.value(RscpTag.INFO_REQ_TIME_ZONE, RscpType.CString, "Europe/Berlin")
    info = await client.get_time_info()
    assert info.utc == NOW
    assert info.local == datetime(2026, 11, 28, 13, 0)
    assert info.timezone == "Europe/Berlin"
    assert info.utc_offset == timedelta(hours=1)


async def test_power_settings(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EMS_REQ_GET_POWER_SETTINGS,
        M.container(
            RscpTag.EMS_GET_POWER_SETTINGS,
            M(RscpTag.EMS_POWER_LIMITS_USED, RscpType.Bool, True),
            M(RscpTag.EMS_MAX_CHARGE_POWER, RscpType.Uint32, 3000),
            M(RscpTag.EMS_MAX_DISCHARGE_POWER, RscpType.Uint32, 4000),
            M(RscpTag.EMS_DISCHARGE_START_POWER, RscpType.Uint32, 65),
            M(RscpTag.EMS_POWERSAVE_ENABLED, RscpType.UChar8, 1),
            M(RscpTag.EMS_WEATHER_REGULATED_CHARGE_ENABLED, RscpType.UChar8, 0),
        ),
    )
    settings = await client.get_power_settings()
    assert settings.power_limits_used is True
    assert settings.max_charge_power == 3000
    assert settings.power_save_enabled is True
    assert settings.weather_regulated_charge_enabled is False
    assert settings.weather_forecast_mode is None


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ([0, 0, 0], PowerLimitsResult.SUCCESS),
        ([0, 1, 0], PowerLimitsResult.NON_OPTIMAL),
    ],
)
async def test_set_power_limits(
    server: FakeE3DC,
    client: E3DCClient,
    codes: list[int],
    expected: PowerLimitsResult,
) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        children = request.children
        assert [c.tag for c in children] == [
            RscpTag.EMS_POWER_LIMITS_USED,
            RscpTag.EMS_MAX_DISCHARGE_POWER,
            RscpTag.EMS_MAX_CHARGE_POWER,
        ]
        return M.container(
            RscpTag.EMS_SET_POWER_SETTINGS,
            *(
                M(response_tag(c.tag), RscpType.Char8, code)
                for c, code in zip(children, codes, strict=True)
            ),
        )

    server.on(RscpTag.EMS_REQ_SET_POWER_SETTINGS, handler)
    result = await client.set_power_limits(True, max_charge=3000, max_discharge=4000)
    assert result is expected


async def test_set_power_limits_rejected(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EMS_REQ_SET_POWER_SETTINGS,
        M.container(
            RscpTag.EMS_SET_POWER_SETTINGS,
            M(RscpTag.EMS_RES_POWER_LIMITS_USED, RscpType.Char8, -1),
        ),
    )
    with pytest.raises(E3DCRequestError):
        await client.set_power_limits(False)


async def test_powersave_and_weather(server: FakeE3DC, client: E3DCClient) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        return M.container(
            RscpTag.EMS_SET_POWER_SETTINGS,
            M(RscpTag.EMS_RES_POWERSAVE_ENABLED, RscpType.Char8, 0),
        )

    server.on(RscpTag.EMS_REQ_SET_POWER_SETTINGS, handler)
    assert await client.set_powersave(True) is PowerLimitsResult.SUCCESS
    assert await client.set_weather_regulated_charge(False) is PowerLimitsResult.SUCCESS
    sent = [r.children[0] for r in server.received]
    assert sent[0] == M(RscpTag.EMS_POWERSAVE_ENABLED, RscpType.UChar8, 1)
    assert sent[1] == M(
        RscpTag.EMS_WEATHER_REGULATED_CHARGE_ENABLED, RscpType.UChar8, 0
    )


async def test_power_mode(server: FakeE3DC, client: E3DCClient) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        assert request.find_int(RscpTag.EMS_REQ_SET_POWER_MODE) == PowerMode.CHARGE
        assert request.find_int(RscpTag.EMS_REQ_SET_POWER_VALUE) == 2500
        return M(RscpTag.EMS_SET_POWER, RscpType.Int32, 2500)

    server.on(RscpTag.EMS_REQ_SET_POWER, handler)
    server.value(RscpTag.EMS_REQ_MODE, RscpType.UChar8, 3)
    assert await client.set_power_mode(PowerMode.CHARGE, 2500) == 2500
    assert await client.get_power_mode() == 3


async def test_manual_charge(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EMS_REQ_GET_MANUAL_CHARGE,
        M.container(
            RscpTag.EMS_GET_MANUAL_CHARGE,
            M(RscpTag.EMS_MANUAL_CHARGE_ACTIVE, RscpType.Bool, True),
            M(RscpTag.EMS_MANUAL_CHARGE_ENERGY_COUNTER, RscpType.Double64, 1.5),
            M(RscpTag.EMS_MANUAL_CHARGE_LASTSTART, RscpType.Timestamp, NOW),
        ),
    )
    server.value(RscpTag.EMS_REQ_START_MANUAL_CHARGE, RscpType.Bool, True)
    state = await client.get_manual_charge()
    assert state.active is True
    assert state.energy_counter == 1.5
    assert state.last_start == NOW
    assert state.last_target is None
    assert await client.start_manual_charge(5000) is True
    assert server.received[-1] == M(
        RscpTag.EMS_REQ_START_MANUAL_CHARGE, RscpType.Uint32, 5000
    )
    with pytest.raises(ValueError, match="negative"):
        await client.start_manual_charge(-1)


def idle(
    kind: int, day: int, start: tuple[int, int], end: tuple[int, int]
) -> RscpMessage:
    def hhmm(tag: RscpTag, value: tuple[int, int]) -> RscpMessage:
        return M.container(
            tag,
            M(RscpTag.EMS_IDLE_PERIOD_HOUR, RscpType.UChar8, value[0]),
            M(RscpTag.EMS_IDLE_PERIOD_MINUTE, RscpType.UChar8, value[1]),
        )

    return M.container(
        RscpTag.EMS_IDLE_PERIOD,
        M(RscpTag.EMS_IDLE_PERIOD_TYPE, RscpType.UChar8, kind),
        M(RscpTag.EMS_IDLE_PERIOD_DAY, RscpType.UChar8, day),
        M(RscpTag.EMS_IDLE_PERIOD_ACTIVE, RscpType.Bool, True),
        hhmm(RscpTag.EMS_IDLE_PERIOD_START, start),
        hhmm(RscpTag.EMS_IDLE_PERIOD_END, end),
    )


async def test_idle_periods(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EMS_REQ_GET_IDLE_PERIODS,
        M.container(
            RscpTag.EMS_GET_IDLE_PERIODS,
            idle(0, 0, (8, 0), (12, 30)),
            idle(1, 6, (0, 0), (23, 59)),
        ),
    )
    periods = await client.get_idle_periods()
    assert periods[0] == IdlePeriod(
        type=IdlePeriodType.CHARGE,
        weekday=0,
        start=time(8, 0),
        end=time(12, 30),
        active=True,
    )
    assert periods[1].type is IdlePeriodType.DISCHARGE

    server.value(RscpTag.EMS_REQ_SET_IDLE_PERIODS, RscpType.UChar8, 1)
    assert await client.set_idle_periods(periods) is True
    sent = server.received[-1]
    assert sent.children == (idle(0, 0, (8, 0), (12, 30)), idle(1, 6, (0, 0), (23, 59)))

    # invalid periods are rejected when writing, before anything is sent
    sent_before = len(server.received)
    with pytest.raises(ValueError, match="before"):
        await client.set_idle_periods(
            [
                IdlePeriod(
                    type=IdlePeriodType.CHARGE,
                    weekday=1,
                    start=time(10),
                    end=time(9),
                    active=True,
                )
            ]
        )
    with pytest.raises(ValueError, match="weekday"):
        await client.set_idle_periods(
            [
                IdlePeriod(
                    type=IdlePeriodType.CHARGE,
                    weekday=7,
                    start=time(1),
                    end=time(2),
                    active=True,
                )
            ]
        )
    assert len(server.received) == sent_before
    with pytest.raises(ValueError, match="at least one"):
        await client.set_idle_periods([])


async def test_history(server: FakeE3DC, client: E3DCClient) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        assert request.find_int(RscpTag.DB_REQ_HISTORY_TIME_START) == int(
            NOW.timestamp()
        )
        assert request.find_int(RscpTag.DB_REQ_HISTORY_TIME_SPAN) == 86400
        return M.container(
            RscpTag.DB_HISTORY_DATA_DAY,
            M.container(
                RscpTag.DB_SUM_CONTAINER,
                M(RscpTag.DB_AUTARKY, RscpType.Float32, 80.0),
                M(RscpTag.DB_DC_POWER, RscpType.Float32, 25000.0),
                M(RscpTag.DB_GRID_POWER_OUT, RscpType.Float32, 1200.0),
            ),
        )

    server.on(RscpTag.DB_REQ_HISTORY_DATA_DAY, handler)
    data = await client.get_history(NOW.replace(tzinfo=None), timedelta(days=1))
    assert data.start == NOW.replace(tzinfo=None)
    assert data.autarky == 80.0
    assert data.solar_production == 25000.0
    assert data.grid_power_out == 1200.0
    assert data.consumption is None
    with pytest.raises(ValueError, match="positive"):
        await client.get_history(NOW.replace(tzinfo=None), timedelta(0))


async def test_history_rejects_aware_start(
    server: FakeE3DC, client: E3DCClient
) -> None:
    sent_before = len(server.received)
    with pytest.raises(ValueError, match="naive"):
        await client.get_history(NOW, timedelta(days=1))
    assert len(server.received) == sent_before


@pytest.mark.parametrize(
    "case",
    [
        ("day", date(2026, 3, 29), datetime(2026, 3, 29), 1),
        ("month", date(2028, 2, 17), datetime(2028, 2, 1), 29),
        ("month", date(2026, 12, 31), datetime(2026, 12, 1), 31),
        ("year", date(2028, 7, 4), datetime(2028, 1, 1), 366),
        ("year", date(2026, 7, 4), datetime(2026, 1, 1), 365),
    ],
)
async def test_period_history(
    server: FakeE3DC,
    client: E3DCClient,
    case: tuple[Literal["day", "month", "year"], date, datetime, int],
) -> None:
    period, day, start, days = case

    def handler(request: RscpMessage) -> RscpMessage:
        assert request.find_int(RscpTag.DB_REQ_HISTORY_TIME_START) == int(
            start.replace(tzinfo=UTC).timestamp()
        )
        assert request.find_int(RscpTag.DB_REQ_HISTORY_TIME_INTERVAL) == days * 86400
        assert request.find_int(RscpTag.DB_REQ_HISTORY_TIME_SPAN) == days * 86400
        return M.container(
            RscpTag.DB_HISTORY_DATA_DAY,
            M.container(
                RscpTag.DB_SUM_CONTAINER,
                M(RscpTag.DB_DC_POWER, RscpType.Float32, 25000.0),
            ),
        )

    server.on(RscpTag.DB_REQ_HISTORY_DATA_DAY, handler)
    data = await client.get_period_history(period, day)
    assert data.start == start
    assert data.span == timedelta(days=days)
    assert data.solar_production == 25000.0


async def test_history_invalid_span(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.DB_REQ_HISTORY_DATA_DAY,
        error(RscpTag.DB_HISTORY_DATA_DAY, RscpError.UNKNOWN),
    )
    with pytest.raises(E3DCRequestError):
        await client.get_history(NOW.replace(tzinfo=None), timedelta(days=1))


async def test_saved_errors(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EH_REQ_GET_SAVED_ERRORS,
        M.container(
            RscpTag.EH_GET_SAVED_ERRORS,
            M.container(
                RscpTag.EH_PARAM_ROW,
                M(RscpTag.EH_PARAM_ROW_ID, RscpType.Uint32, 1),
                M(RscpTag.EH_PARAM_ROW_TIME, RscpType.Timestamp, NOW),
                M(RscpTag.EH_PARAM_ROW_CODE, RscpType.Uint32, 4711),
                M(RscpTag.EH_PARAM_ROW_MSG, RscpType.CString, "Battery warm"),
                M(RscpTag.EH_PARAM_ROW_CLEARED, RscpType.Bool, False),
            ),
        ),
    )
    errors = await client.get_saved_errors()
    assert len(errors) == 1
    assert errors[0].code == 4711
    assert errors[0].message == "Battery warm"
    assert errors[0].time == NOW
    assert errors[0].cleared is False


async def test_saved_errors_access_denied(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EH_REQ_GET_SAVED_ERRORS,
        error(RscpTag.EH_GET_SAVED_ERRORS, RscpError.RSCP_ERR_ACCESS_DENIED),
    )
    with pytest.raises(E3DCAccessDeniedError):
        await client.get_saved_errors()
    # access denied for one request must not kill the session
    assert client.connected


async def test_sgready_and_ips(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.SGR_REQ_DATA,
        M.container(
            RscpTag.SGR_DATA,
            M(RscpTag.SGR_INDEX, RscpType.Uint16, 0),
            M(RscpTag.SGR_STATE, RscpType.UChar8, 2),
            M(RscpTag.SGR_AKTIV, RscpType.Bool, True),
        ),
    )
    server.value(RscpTag.EMS_REQ_IP_REMOTE_CONTROL, RscpType.CString, "")
    server.value(RscpTag.INFO_REQ_IP_ADDRESS, RscpType.CString, "192.168.1.10")
    state = await client.get_sgready_state()
    assert state.active is True
    assert state.state == 2
    assert await client.get_remote_control_ip() == ""  # raw: not configured
    assert await client.get_ip_address() == "192.168.1.10"


# --------------------------------------------------------------------------- wallbox


def wallbox_handler(request: RscpMessage) -> RscpMessage:
    index = index_of(request, RscpTag.WB_INDEX)
    alg = bytes([80, 3, 0b1010_1000, 16, 0, 1, 0, 0])
    sun = struct.pack("<hi", 3000, 12345) + b"\x00\x00"
    net = struct.pack("<hi", 1100, 2000) + b"\x00\x00"

    def extern(tag: RscpTag, data: bytes) -> RscpMessage:
        return M.container(
            tag,
            M(RscpTag.WB_EXTERN_DATA, RscpType.ByteArray, data),
            M(RscpTag.WB_EXTERN_DATA_LEN, RscpType.UChar8, len(data)),
        )

    answers = [M(RscpTag.WB_INDEX, RscpType.UChar8, index)]
    for child in request.children[1:]:
        if child.tag == RscpTag.WB_REQ_EXTERN_DATA_ALG:
            answers.append(extern(RscpTag.WB_EXTERN_DATA_ALG, alg))
        elif child.tag == RscpTag.WB_REQ_EXTERN_DATA_SUN:
            answers.append(extern(RscpTag.WB_EXTERN_DATA_SUN, sun))
        elif child.tag == RscpTag.WB_REQ_EXTERN_DATA_NET:
            answers.append(extern(RscpTag.WB_EXTERN_DATA_NET, net))
        elif child.tag == RscpTag.WB_REQ_APP_SOFTWARE:
            answers.append(M(RscpTag.WB_APP_SOFTWARE, RscpType.Uint32, 4))
        elif child.tag == RscpTag.WB_REQ_KEY_STATE:
            answers.append(M(RscpTag.WB_KEY_STATE, RscpType.UChar8, 1))
        elif child.tag == RscpTag.WB_REQ_DEVICE_NAME:
            answers.append(M(RscpTag.WB_DEVICE_NAME, RscpType.CString, "Easy Connect"))
        elif child.tag == RscpTag.WB_REQ_LOWER_CURRENT_LIMIT:
            answers.append(M(RscpTag.WB_LOWER_CURRENT_LIMIT, RscpType.UChar8, 6))
        elif child.tag in (
            RscpTag.WB_REQ_SET_EXTERN,
            RscpTag.WB_REQ_SET_PARAM_1,
        ):
            answers.append(M(response_tag(child.tag), RscpType.UChar8, 1))
        else:
            answers.append(
                error(response_tag(child.tag), RscpError.RSCP_ERR_NOT_AVAILABLE)
            )
    return M.container(RscpTag.WB_DATA, *answers)


async def test_wallbox_data(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(RscpTag.WB_REQ_DATA, wallbox_handler)
    data = await client.get_wallbox_data(1)
    assert data.index == 1
    assert data.sun_mode is True
    assert data.charging_canceled is False
    assert data.charging_active is True
    assert data.plugged is True
    assert data.plug_locked is False
    assert data.soc == 80
    assert data.phases == 3
    assert data.max_charge_current == 16
    assert data.schuko_on is True
    assert data.consumption_sun == 3000
    assert data.consumption_net == 1100
    assert data.consumption_total == 4100
    assert data.energy_total == 14345
    assert data.app_software == 4
    assert data.key_state == 1


async def test_wallbox_info(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(RscpTag.WB_REQ_DATA, wallbox_handler)
    info = await client.get_wallbox_info(0)
    assert info.device_name == "Easy Connect"
    assert info.lower_current_limit == 6
    assert info.serial is None


@pytest.mark.parametrize(
    ("call", "request_tag", "expected"),
    [
        (lambda c: c.set_wallbox_sun_mode(0, True), RscpTag.WB_REQ_SET_EXTERN, [1, 0, 0, 0, 0, 0]),
        (lambda c: c.set_wallbox_sun_mode(0, False), RscpTag.WB_REQ_SET_EXTERN, [2, 0, 0, 0, 0, 0]),
        (lambda c: c.set_wallbox_schuko(0, True), RscpTag.WB_REQ_SET_EXTERN, [0, 0, 0, 0, 0, 1]),
        (lambda c: c.toggle_wallbox_charging(0), RscpTag.WB_REQ_SET_EXTERN, [0, 0, 0, 0, 1, 0]),
        (lambda c: c.toggle_wallbox_phases(0), RscpTag.WB_REQ_SET_EXTERN, [0, 0, 0, 1, 0, 0]),
        (lambda c: c.set_wallbox_max_charge_current(0, 16), RscpTag.WB_REQ_SET_PARAM_1, [0, 0, 16, 0, 0, 0]),
    ],
)  # fmt: skip
async def test_wallbox_commands(
    server: FakeE3DC,
    client: E3DCClient,
    call: object,
    request_tag: RscpTag,
    expected: list[int],
) -> None:
    server.on(RscpTag.WB_REQ_DATA, wallbox_handler)
    assert await call(client) is True  # type: ignore[operator]
    sent = server.received[-1]
    command = sent.find(request_tag)
    assert command is not None
    assert command.find_bytes(RscpTag.WB_EXTERN_DATA) == bytes(expected)
    assert command.find_int(RscpTag.WB_EXTERN_DATA_LEN) == 6


async def test_wallbox_command_rejected(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.WB_REQ_DATA,
        M.container(
            RscpTag.WB_DATA,
            M(RscpTag.WB_INDEX, RscpType.UChar8, 0),
            error(RscpTag.WB_SET_EXTERN, RscpError.RSCP_ERR_FORMAT),
        ),
    )
    assert await client.toggle_wallbox_charging(0) is False
    with pytest.raises(ValueError, match="between"):
        await client.set_wallbox_max_charge_current(0, 300)


async def test_wallbox_ems_settings(server: FakeE3DC, client: E3DCClient) -> None:
    server.value(RscpTag.EMS_REQ_BATTERY_BEFORE_CAR_MODE, RscpType.UChar8, 0)
    server.value(RscpTag.EMS_REQ_BATTERY_TO_CAR_MODE, RscpType.UChar8, 1)
    server.on(
        RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL,
        M(RscpTag.EMS_GET_WB_DISCHARGE_BAT_UNTIL, RscpType.UChar8, 30),
    )
    server.on(
        RscpTag.EMS_REQ_GET_WALLBOX_ENFORCE_POWER_ASSIGNMENT,
        M(RscpTag.EMS_GET_WALLBOX_ENFORCE_POWER_ASSIGNMENT, RscpType.Bool, True),
    )
    settings = await client.get_wallbox_ems_settings()
    assert settings.battery_before_car is False
    assert settings.battery_to_car is True
    assert settings.discharge_battery_until == 30
    assert settings.enforce_power_assignment is True

    server.on(
        RscpTag.EMS_REQ_SET_WB_DISCHARGE_BAT_UNTIL,
        M(RscpTag.EMS_SET_WB_DISCHARGE_BAT_UNTIL, RscpType.Bool, True),
    )
    assert await client.set_wallbox_discharge_battery_until(30) == 30
    with pytest.raises(ValueError, match="between"):
        await client.set_wallbox_discharge_battery_until(101)


async def test_battery_car_modes(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.EMS_REQ_SET_BATTERY_TO_CAR_MODE,
        lambda r: M(RscpTag.EMS_SET_BATTERY_TO_CAR_MODE, RscpType.UChar8, r.value),
    )
    server.value(RscpTag.EMS_REQ_SET_BATTERY_BEFORE_CAR_MODE, RscpType.UChar8, 255)
    server.value(
        RscpTag.EMS_REQ_SET_WALLBOX_ENFORCE_POWER_ASSIGNMENT, RscpType.Bool, True
    )
    assert await client.set_battery_to_car_mode(True) is True
    assert await client.set_battery_to_car_mode(False) is False
    with pytest.raises(E3DCRequestError, match="rejected"):
        await client.set_battery_before_car_mode(True)
    assert await client.set_wallbox_enforce_power_assignment(True) is True


# --------------------------------------------------------------------------- devices


async def test_get_batteries_and_data(server: FakeE3DC, client: E3DCClient) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        index = index_of(request, RscpTag.BAT_INDEX)
        if index != 0:
            return error(RscpTag.BAT_DATA, RscpError.RSCP_ERR_NOT_AVAILABLE)
        if dcb_request := request.find(RscpTag.BAT_REQ_DCB_INFO):
            dcb = dcb_request.value
            return M.container(
                RscpTag.BAT_DATA,
                M(RscpTag.BAT_INDEX, RscpType.Uint16, 0),
                M.container(
                    RscpTag.BAT_DCB_ALL_CELL_TEMPERATURES,
                    M.container(
                        RscpTag.BAT_DATA,
                        *(M(RscpTag.BAT_DCB_CELL_TEMPERATURE, RscpType.Float32, 20.0 + i) for i in range(4)),
                    ),
                ),
                M.container(
                    RscpTag.BAT_DCB_ALL_CELL_VOLTAGES,
                    M.container(
                        RscpTag.BAT_DATA,
                        *(M(RscpTag.BAT_DCB_CELL_VOLTAGE, RscpType.Float32, 3.25) for _ in range(2)),
                    ),
                ),
                M.container(
                    RscpTag.BAT_DCB_INFO,
                    M(RscpTag.BAT_DCB_INDEX, RscpType.Uint16, dcb),
                    M(RscpTag.BAT_DCB_NR_SENSOR, RscpType.UChar8, 3),
                    M(RscpTag.BAT_DCB_SOH, RscpType.Float32, 98.5),
                    M(RscpTag.BAT_DCB_CYCLE_COUNT, RscpType.Uint32, 321),
                ),
            )  # fmt: skip
        return M.container(
            RscpTag.BAT_DATA,
            M(RscpTag.BAT_INDEX, RscpType.Uint16, 0),
            M(RscpTag.BAT_DCB_COUNT, RscpType.UChar8, 2),
            M(RscpTag.BAT_RSOC, RscpType.Float32, 55.0),
            M(RscpTag.BAT_DEVICE_NAME, RscpType.CString, "BAT"),
            M.container(
                RscpTag.BAT_DEVICE_STATE,
                M(RscpTag.BAT_DEVICE_CONNECTED, RscpType.Bool, True),
                M(RscpTag.BAT_DEVICE_WORKING, RscpType.Bool, True),
                M(RscpTag.BAT_DEVICE_IN_SERVICE, RscpType.Bool, False),
            ),
            error(RscpTag.BAT_TRAINING_MODE, RscpError.RSCP_ERR_NOT_AVAILABLE),
        )

    server.on(RscpTag.BAT_REQ_DATA, handler)
    batteries = await client.get_batteries()
    assert [(b.index, b.dcb_count) for b in batteries] == [(0, 2)]

    data = await client.get_battery_data(0)
    assert data.rsoc == 55.0
    assert data.device_name == "BAT"
    assert data.device_connected is True
    assert data.device_in_service is False
    assert data.training_mode is None
    assert sorted(data.dcbs) == [0, 1]
    dcb = data.dcbs[1]
    assert dcb.soh == 98.5
    assert dcb.cycle_count == 321
    assert dcb.temperatures == (20.0, 21.0, 22.0, 23.0)  # raw, incl. padding
    assert dcb.cell_temperatures == (20.0, 21.0, 22.0)  # sensor_count = 3
    assert dcb.voltages == (3.25, 3.25)

    only_pack = await client.get_battery_data(0, dcbs=())
    assert only_pack.dcbs == {}

    with pytest.raises(E3DCNotAvailableError):
        await client.get_battery_data(5)


async def test_pvis(server: FakeE3DC, client: E3DCClient) -> None:
    def value(tag: RscpTag, index: int, number: float) -> RscpMessage:
        return M.container(
            tag,
            M(RscpTag.PVI_INDEX, RscpType.Uint16, index),
            M(RscpTag.PVI_VALUE, RscpType.Float32, number),
        )

    def handler(request: RscpMessage) -> RscpMessage:
        index = index_of(request, RscpTag.PVI_INDEX)
        if index != 0:
            return M.container(
                RscpTag.PVI_DATA,
                M(RscpTag.PVI_INDEX, RscpType.Uint16, index),
                error(RscpTag.PVI_TYPE, RscpError.RSCP_ERR_NOT_AVAILABLE),
            )
        answers = [M(RscpTag.PVI_INDEX, RscpType.Uint16, 0)]
        for child in request.children[1:]:
            sub = child.value if isinstance(child.value, int) else 0
            match child.tag:
                case RscpTag.PVI_REQ_TYPE:
                    answers.append(M(RscpTag.PVI_TYPE, RscpType.UChar8, 3))
                case RscpTag.PVI_REQ_AC_MAX_PHASE_COUNT:
                    answers.append(
                        M(RscpTag.PVI_AC_MAX_PHASE_COUNT, RscpType.UChar8, 3)
                    )
                case RscpTag.PVI_REQ_USED_STRING_COUNT:
                    answers.append(M(RscpTag.PVI_USED_STRING_COUNT, RscpType.UChar8, 2))
                case RscpTag.PVI_REQ_TEMPERATURE_COUNT:
                    answers.append(M(RscpTag.PVI_TEMPERATURE_COUNT, RscpType.UChar8, 1))
                case RscpTag.PVI_REQ_SERIAL_NUMBER:
                    answers.append(
                        M(RscpTag.PVI_SERIAL_NUMBER, RscpType.CString, "PVI1")
                    )
                case RscpTag.PVI_REQ_TEMPERATURE:
                    answers.append(value(RscpTag.PVI_TEMPERATURE, sub, 41.0))
                case RscpTag.PVI_REQ_AC_POWER:
                    answers.append(value(RscpTag.PVI_AC_POWER, sub, 1000.0 + sub))
                case RscpTag.PVI_REQ_DC_POWER:
                    answers.append(value(RscpTag.PVI_DC_POWER, sub, 2000.0 + sub))
                case RscpTag.PVI_REQ_COS_PHI:
                    answers.append(
                        M.container(
                            RscpTag.PVI_COS_PHI,
                            M(RscpTag.PVI_COS_PHI_VALUE, RscpType.Float32, 1.0),
                            M(RscpTag.PVI_COS_PHI_IS_AKTIV, RscpType.Bool, False),
                        )
                    )
                case _:
                    answers.append(
                        error(response_tag(child.tag), RscpError.RSCP_ERR_NOT_AVAILABLE)
                    )
        return M.container(RscpTag.PVI_DATA, *answers)

    server.on(RscpTag.PVI_REQ_DATA, handler)
    pvis = await client.get_pvis()
    assert len(pvis) == 1
    assert pvis[0].type is PviType.PVI_TYPE_E3DC_E
    assert (pvis[0].phases, pvis[0].strings) == (3, 2)

    data = await client.get_pvi_data(0)
    assert data.serial_number == "PVI1"
    assert data.type is PviType.PVI_TYPE_E3DC_E
    assert data.temperatures == (41.0,)
    assert [p.power for p in data.phases.values()] == [1000.0, 1001.0, 1002.0]
    assert data.phases[0].voltage is None
    assert [s.power for s in data.strings.values()] == [2000.0, 2001.0]
    assert data.cos_phi_value == 1.0
    assert data.cos_phi_active is False
    assert data.frequency_under is None

    subset = await client.get_pvi_data(0, phases=[1], strings=[])
    assert list(subset.phases) == [1]
    assert subset.strings == {}


async def test_powermeters(server: FakeE3DC, client: E3DCClient) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        index = index_of(request, RscpTag.PM_INDEX)
        if index > 1:
            return error(RscpTag.PM_DATA, RscpError.RSCP_ERR_NOT_AVAILABLE)
        pm_type = 1 if index == 0 else 0x42
        return M.container(
            RscpTag.PM_DATA,
            M(RscpTag.PM_INDEX, RscpType.Uint16, index),
            M(RscpTag.PM_TYPE, RscpType.UChar8, pm_type),
            M(RscpTag.PM_POWER_L1, RscpType.Double64, 100.0),
            M(RscpTag.PM_POWER_L2, RscpType.Double64, 200.0),
            M(RscpTag.PM_POWER_L3, RscpType.Double64, -50.0),
            M(RscpTag.PM_ENERGY_L1, RscpType.Double64, 1.0),
            M(RscpTag.PM_ACTIVE_PHASES, RscpType.UChar8, 0b111),
        )

    server.on(RscpTag.PM_REQ_DATA, handler)
    meters = await client.get_powermeters()
    assert [(m.index, m.type) for m in meters] == [
        (0, PowermeterType.PM_TYPE_ROOT),
        (1, 0x42),  # unknown types are kept as int
    ]
    data = await client.get_powermeter_data(0)
    assert data.type is PowermeterType.PM_TYPE_ROOT
    assert data.power.total == 250.0
    assert data.energy.total is None
    assert data.active_phases == 0b111


async def test_switches(server: FakeE3DC, client: E3DCClient) -> None:
    server.on(
        RscpTag.HA_REQ_DATAPOINT_LIST,
        M.container(
            RscpTag.HA_DATAPOINT_LIST,
            M.container(
                RscpTag.HA_DATAPOINT,
                M(RscpTag.HA_DATAPOINT_INDEX, RscpType.Uint16, 1),
                M(RscpTag.HA_DATAPOINT_TYPE, RscpType.UChar8, 2),
                M(RscpTag.HA_DATAPOINT_NAME, RscpType.CString, "Pump"),
            ),
        ),
    )
    server.on(
        RscpTag.HA_REQ_ACTUATOR_STATES,
        M.container(
            RscpTag.HA_ACTUATOR_STATES,
            M.container(
                RscpTag.HA_DATAPOINT,
                M(RscpTag.HA_DATAPOINT_STATE, RscpType.CString, "on"),
            ),
        ),
    )
    server.value(RscpTag.HA_REQ_COMMAND_ACTUATOR, RscpType.Bool, True)
    switches = await client.get_switches()
    assert switches[0].name == "Pump"
    assert switches[0].status == "on"
    assert await client.set_switch(1, "off") is True


async def test_raw_access(server: FakeE3DC, client: E3DCClient) -> None:
    server.value(RscpTag.INFO_REQ_SW_RELEASE, RscpType.CString, "R1")
    assert await client.request_value(RscpTag.INFO_REQ_SW_RELEASE) == "R1"
    assert await client.get_software_release() == "R1"
    answers = await client.request(M.request(RscpTag.INFO_REQ_SW_RELEASE))
    assert answers[0].value == "R1"
    with pytest.raises(E3DCNotAvailableError):
        await client.request_value(RscpTag.INFO_REQ_MAC_ADDRESS)


async def test_context_manager(server: FakeE3DC) -> None:
    async with E3DCClient(
        "127.0.0.1", "user@example.com", "secret", "rscp-key", port=server.port
    ) as client:
        assert client.connected
        assert client.user_level == 10
        assert client.connection.port == server.port
    assert not client.connected


async def test_real_device_quirks(server: FakeE3DC, client: E3DCClient) -> None:
    """Shapes taken from a debug log of a real S10 E."""
    server.value(RscpTag.EMS_REQ_AUTARKY, RscpType.Float32, 2.802596928649634e-43)
    server.value(RscpTag.EMS_REQ_SELF_CONSUMPTION, RscpType.Float32, 21.38589859008789)
    live = await client.poll()
    assert live.autarky == pytest.approx(0.0)  # raw Float32 noise is kept
    assert live.self_consumption == pytest.approx(21.3859, abs=1e-4)

    server.on(
        RscpTag.EH_REQ_GET_SAVED_ERRORS,
        M.container(
            RscpTag.EH_GET_SAVED_ERRORS,
            M.container(
                RscpTag.EH_PARAM_ROW,
                M(RscpTag.EH_PARAM_ROW_ID, RscpType.Uint64, 402),
                M(RscpTag.EH_PARAM_ROW_TIME, RscpType.Uint64, 1787030694098),
                M(RscpTag.EH_PARAM_ROW_CODE, RscpType.Int32, 31),
                M(RscpTag.EH_PARAM_ROW_ERR_SRC, RscpType.CString, "E12"),
            ),
        ),
    )
    (row,) = await client.get_saved_errors()
    assert row.time == datetime.fromtimestamp(1787030694.098, tz=UTC)
    assert row.source == "E12"

    def battery(request: RscpMessage) -> RscpMessage:
        if request.find(RscpTag.BAT_REQ_DCB_INFO) is None:
            return M.container(
                RscpTag.BAT_DATA, M(RscpTag.BAT_DCB_COUNT, RscpType.UChar8, 1)
            )
        return M.container(
            RscpTag.BAT_DATA,
            M.container(
                RscpTag.BAT_DCB_ALL_CELL_VOLTAGES,
                M(RscpTag.BAT_DCB_INDEX, RscpType.Int32, 0),
                M.container(
                    RscpTag.BAT_DATA,
                    *(
                        M(RscpTag.BAT_DCB_CELL_VOLTAGE, RscpType.Float32, 3.5)
                        for _ in range(13)
                    ),
                    M(RscpTag.BAT_DCB_CELL_VOLTAGE, RscpType.Float32, 0.0),
                ),
            ),
            M.container(
                RscpTag.BAT_DCB_INFO,
                M(RscpTag.BAT_DCB_NR_SERIES_CELL, RscpType.Uint32, 13),
            ),
        )

    server.on(RscpTag.BAT_REQ_DATA, battery)
    data = await client.get_battery_data(0)
    assert data.dcbs[0].series_cell_count == 13
    assert data.dcbs[0].voltages == (3.5,) * 13 + (0.0,)  # raw incl. padding
    assert data.dcbs[0].cell_voltages == (3.5,) * 13


async def test_manual_charge_never_used(server: FakeE3DC, client: E3DCClient) -> None:
    """Answer of a real S10 E that never ran a manual charge."""
    server.on(
        RscpTag.EMS_REQ_GET_MANUAL_CHARGE,
        M.container(
            RscpTag.EMS_GET_MANUAL_CHARGE,
            M(RscpTag.EMS_MANUAL_CHARGE_ACTIVE, RscpType.Bool, False),
            M(
                RscpTag.EMS_MANUAL_CHARGE_START_COUNTER,
                RscpType.Int64,
                -9223372036854775,
            ),
            M(RscpTag.EMS_MANUAL_CHARGE_ENERGY_COUNTER, RscpType.Double64, 0.0),
            M(RscpTag.EMS_MANUAL_CHARGE_LASTSTART, RscpType.Timestamp, None),
            M(RscpTag.EMS_MANUAL_CHARGE_LASTTARGET, RscpType.Uint32, 0),
        ),
    )
    state = await client.get_manual_charge()
    assert state.active is False
    assert state.energy_counter == 0.0
    assert state.last_start is None
    assert state.last_target == 0


async def test_saved_errors_on_farm_master(
    server: FakeE3DC, client: E3DCClient
) -> None:
    """A farm master answers EH requests with RSCP_ERR_NOT_HANDLED."""
    server.on(
        RscpTag.EH_REQ_GET_SAVED_ERRORS,
        error(RscpTag.EH_GET_SAVED_ERRORS, RscpError.RSCP_ERR_NOT_HANDLED),
    )
    with pytest.raises(E3DCNotSupportedError) as info:
        await client.get_saved_errors()
    # still a "not available" for callers that do not care about the difference
    assert isinstance(info.value, E3DCNotAvailableError)
    assert client.connected


async def test_wallbox_discovery(server: FakeE3DC, client: E3DCClient) -> None:
    def handler(request: RscpMessage) -> RscpMessage:
        index = index_of(request, RscpTag.WB_INDEX)
        if index == 1:
            return wallbox_handler(request)
        # no wallbox: the device answers every sub request with an error
        return M.container(
            RscpTag.WB_DATA,
            M(RscpTag.WB_INDEX, RscpType.UChar8, index),
            *(
                error(response_tag(child.tag), RscpError.RSCP_ERR_NOT_AVAILABLE)
                for child in request.children[1:]
            ),
        )

    server.on(RscpTag.WB_REQ_DATA, handler)
    wallboxes = await client.get_wallboxes()
    assert [w.index for w in wallboxes] == [1]
    assert wallboxes[0].device_name == "Easy Connect"
    with pytest.raises(E3DCNotAvailableError, match="no wallbox with index 0"):
        await client.get_wallbox_data(0)
    assert (await client.get_wallbox_data(1)).charging_active is True


def test_farm_controller_detection() -> None:
    assert is_farm_controller_serial("S10-801234567") is False
    assert is_farm_controller_serial("S10-791234567") is False
    assert is_farm_controller_serial("H20-123100001") is True
    assert is_farm_controller_serial("123100001") is True
    assert is_farm_controller_serial("1") is False
    info = SystemInfo.from_answers({})
    assert info.is_farm_controller is False


async def test_unused_idle_periods_do_not_break_reading(
    server: FakeE3DC, client: E3DCClient
) -> None:
    """Real devices report unused periods as 00:00-00:00."""
    server.on(
        RscpTag.EMS_REQ_GET_IDLE_PERIODS,
        M.container(
            RscpTag.EMS_GET_IDLE_PERIODS,
            idle(0, 2, (0, 0), (0, 0)),
            idle(7, 3, (25, 61), (8, 0)),  # unknown type, corrupt time
        ),
    )
    unused, odd = await client.get_idle_periods()
    assert unused.start == unused.end == time(0, 0)
    assert odd.type == 7
    assert odd.start == time(23, 59)
    with pytest.raises(ValueError, match="before"):
        unused.validate()
    with pytest.raises(ValueError, match="type"):
        odd.validate()


async def test_aggregate_raises_when_nothing_readable(
    server: FakeE3DC, client: E3DCClient
) -> None:
    """poll() raises instead of returning a model full of None."""
    with pytest.raises(E3DCNotAvailableError):
        await client.poll()
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 100)
    live = await client.poll()  # partial answers are fine
    assert live.solar_power == 100
    assert live.grid_power is None


async def test_single_value_getters_raise(client: E3DCClient) -> None:
    for call in (
        client.get_power_mode,
        client.get_ip_address,
        client.get_remote_control_ip,
        client.get_software_release,
    ):
        with pytest.raises(E3DCNotAvailableError):
            await call()


def test_models_are_immutable_and_hashable() -> None:
    info = SystemInfo.from_answers(
        {
            RscpTag.EMS_REQ_GET_SYS_SPECS: M.container(
                RscpTag.EMS_GET_SYS_SPECS,
                M.container(
                    RscpTag.EMS_SYS_SPEC,
                    M(RscpTag.EMS_SYS_SPEC_NAME, RscpType.CString, "maxAcPower"),
                    M(RscpTag.EMS_SYS_SPEC_VALUE_INT, RscpType.Int32, 1),
                ),
            )
        }
    )
    assert info.system_specs["maxAcPower"] == 1
    with pytest.raises(TypeError):
        info.system_specs["x"] = 2  # type: ignore[index]
    hash(info)  # must not raise although it contains a mapping
    empty = SystemInfo.from_answers({})
    assert info != empty  # mappings still take part in equality
    assert empty == SystemInfo.from_answers({})
    assert hash(empty) == hash(SystemInfo.from_answers({}))


@pytest.mark.parametrize(
    ("serial", "model"),
    [
        ("S10-723456789", E3DCModel.S10E),
        ("412345678", E3DCModel.S10E),
        ("741234567", E3DCModel.S10E_COMPACT),
        ("P10-701234567", E3DCModel.S10E_PRO),
        ("751234567", E3DCModel.S10E_PRO_COMPACT),
        ("S10-512345678", E3DCModel.S10_MINI),
        ("Q10-612345678", E3DCModel.QUATTROPORTE),
        ("H20-812345678", E3DCModel.S10X),
        ("711234567", E3DCModel.UNKNOWN),
        ("", E3DCModel.UNKNOWN),
    ],
)
def test_model_from_serial(serial: str, model: E3DCModel) -> None:
    assert model_from_serial(serial) is model


async def test_farm_devices(server: FakeE3DC, client: E3DCClient) -> None:
    """Answer shape recorded from a real P10 farm controller."""

    def member(serial: str, ip: str) -> RscpMessage:
        return M.container(
            RscpTag.FARM_PARAM_DEVICE,
            M(RscpTag.FARM_PARAM_SERIALNO, RscpType.CString, serial),
            M(RscpTag.FARM_PARAM_CNAME, RscpType.CString, "      \x135033"),
            M(RscpTag.FARM_PARAM_PORT, RscpType.Int32, 5033),
            M(RscpTag.FARM_PARAM_IP_ADDRESS, RscpType.CString, ip),
            M(0x1A400006, RscpType.UChar8, 2),
        )

    server.on(
        RscpTag.FARM_REQ_CONNECTED_DEVICES,
        M.container(
            RscpTag.FARM_CONNECTED_DEVICES,
            member("P10-752343004523", "192.168.120.4"),
            member("S10-451507000144", "192.168.120.3"),
        ),
    )
    first, second = await client.get_farm_devices()
    assert first.serial_number == "P10-752343004523"
    assert first.ip_address == "192.168.120.4"
    assert first.port == 5033
    assert first.short_id is None  # not sent by real devices
    assert not hasattr(first, "cname")  # undocumented items are ignored
    assert second.ip_address == "192.168.120.3"
    hash(first)


async def test_farm_devices_single_unwrapped(
    server: FakeE3DC, client: E3DCClient
) -> None:
    server.on(
        RscpTag.FARM_REQ_CONNECTED_DEVICES,
        M.container(
            RscpTag.FARM_CONNECTED_DEVICES,
            M(RscpTag.FARM_PARAM_SERIALNO, RscpType.CString, "S10-1"),
        ),
    )
    (device,) = await client.get_farm_devices()
    assert device.serial_number == "S10-1"


async def test_request_value_accepts_tag_names(
    server: FakeE3DC, client: E3DCClient
) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 42)
    assert await client.request_value("EMS_REQ_POWER_PV") == 42
