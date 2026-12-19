"""Gen1 add-on probes and ADC on the Shelly Uni / Shelly 1 (#86).

``ext_temperature`` and ``adcs`` below are the shape @AndreasGreif reported
from a real Shelly Uni Gen1 (fw v1.14.0); the probe ids are replaced.
``ext_humidity`` has no measured entry (his was ``{}``), so its shape comes
from the vendor Gen1 docs (Shelly1/1PM ``/status``): ``"0": {"hwID": …,
"hum": 50}``, with ``999`` meaning "invalid", the same as for ``tC``.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass

from custom_components.shelly_cloud_diy import diagnostics
from custom_components.shelly_cloud_diy import sensor as sensor_platform

DEVICE_ID = "aabbccddeeff"
PROBE_A = "28aaaaaaaaaaaa01"
PROBE_B = "28bbbbbbbbbbbb02"


class _FakeCoordinator:
    def __init__(self, status: dict[str, Any]) -> None:
        self.devices = {
            DEVICE_ID: {"status": status, "device_code": "SHUNI-1", "online": True}
        }
        self.data = self.devices
        self.last_update_success = True

    def is_enabled(self, device_id: str) -> bool:
        return True


def _uni(**extra: Any) -> dict[str, Any]:
    status: dict[str, Any] = {
        "relays": [{"ison": False}, {"ison": False}],
        "inputs": [{"input": 1}, {"input": 0}],
        "adcs": [{"voltage": 26.53}],
        "ext_sensors": {"temperature_unit": "C"},
        "ext_temperature": {
            "0": {"hwID": PROBE_A, "tC": 6.69, "tF": 44.04},
            "1": {"hwID": PROBE_B, "tC": 12.75, "tF": 54.95},
        },
        "ext_humidity": {},
        "wifi_sta": {"connected": True, "rssi": -41},
    }
    status.update(extra)
    return status


def _build(status: dict[str, Any], created: set[str] | None = None) -> list[Any]:
    return sensor_platform._create_block_sensors(
        DEVICE_ID, status, set() if created is None else created,
        _FakeCoordinator(status),
    )


def _with_device_class(entities: list[Any], device_class: Any) -> list[Any]:
    return [e for e in entities if e.device_class == device_class]


def test_one_temperature_sensor_per_probe() -> None:
    temps = _with_device_class(_build(_uni()), SensorDeviceClass.TEMPERATURE)
    assert sorted(e.native_value for e in temps) == [6.69, 12.75]
    assert all(e.native_unit_of_measurement == "°C" for e in temps)


def test_probe_unique_id_follows_the_hardware_id() -> None:
    temps = _with_device_class(_build(_uni()), SensorDeviceClass.TEMPERATURE)
    assert {e.unique_id for e in temps} == {
        f"{DEVICE_ID}_ext_temperature_{PROBE_A}",
        f"{DEVICE_ID}_ext_temperature_{PROBE_B}",
    }


def test_a_failed_probe_does_not_shift_the_others() -> None:
    """Probe A drops out, Shelly renumbers: B now sits at index ``0``."""
    status = _uni()
    temps = {
        e.unique_id: e
        for e in _with_device_class(_build(status), SensorDeviceClass.TEMPERATURE)
    }
    status["ext_temperature"] = {"0": {"hwID": PROBE_B, "tC": 13.0, "tF": 55.4}}
    assert temps[f"{DEVICE_ID}_ext_temperature_{PROBE_B}"].native_value == 13.0
    assert temps[f"{DEVICE_ID}_ext_temperature_{PROBE_A}"].native_value is None


def test_invalid_reading_999_is_no_value() -> None:
    status = _uni(ext_temperature={"0": {"hwID": PROBE_A, "tC": 999, "tF": 999}})
    (temp,) = _with_device_class(_build(status), SensorDeviceClass.TEMPERATURE)
    assert temp.native_value is None


def test_probe_without_hwid_falls_back_to_its_index() -> None:
    status = _uni(ext_temperature={"0": {"tC": 20.5}})
    (temp,) = _with_device_class(_build(status), SensorDeviceClass.TEMPERATURE)
    assert temp.unique_id == f"{DEVICE_ID}_ext_temperature_0"
    assert temp.native_value == 20.5


def test_no_probe_no_entity() -> None:
    status = _uni(ext_temperature={})
    assert _with_device_class(_build(status), SensorDeviceClass.TEMPERATURE) == []


def test_humidity_from_the_documented_dht22_shape() -> None:
    status = _uni(
        ext_temperature={"0": {"hwID": PROBE_A, "tC": 21.0, "tF": 69.8}},
        ext_humidity={"0": {"hwID": PROBE_A, "hum": 54.3}},
    )
    (hum,) = _with_device_class(_build(status), SensorDeviceClass.HUMIDITY)
    assert hum.native_value == 54.3
    assert hum.native_unit_of_measurement == "%"
    assert hum.unique_id == f"{DEVICE_ID}_ext_humidity_{PROBE_A}"


def test_humidity_999_is_no_value() -> None:
    status = _uni(ext_humidity={"0": {"hwID": PROBE_A, "hum": 999}})
    (hum,) = _with_device_class(_build(status), SensorDeviceClass.HUMIDITY)
    assert hum.native_value is None


def test_empty_humidity_builds_nothing() -> None:
    assert _with_device_class(_build(_uni()), SensorDeviceClass.HUMIDITY) == []


def test_one_voltage_sensor_per_adc_channel() -> None:
    status = _uni(adcs=[{"voltage": 26.53}, {"voltage": 1.2}])
    volts = _with_device_class(_build(status), SensorDeviceClass.VOLTAGE)
    assert [e.native_value for e in volts] == [26.53, 1.2]
    assert all(e.native_unit_of_measurement == "V" for e in volts)
    assert len({e.unique_id for e in volts}) == 2


def test_second_build_creates_no_duplicates() -> None:
    created: set[str] = set()
    status = _uni()
    first = _build(status, created)
    assert first
    assert _build(status, created) == []


def test_names_tell_the_probes_apart() -> None:
    names = {e.name for e in _build(_uni())}
    assert "External temperature 1" in names
    assert "External temperature 2" in names


def test_coverage_report_counts_probes_adc_and_relays() -> None:
    status = _uni()
    report = diagnostics._coverage_diagnostics(
        _FakeCoordinator(status), DEVICE_ID, status
    )
    for key in ("ext_temperature", "adcs", "relays", "inputs", "wifi_sta"):
        assert key in report["covered_keys"], key
    assert "builder_errors" not in report
