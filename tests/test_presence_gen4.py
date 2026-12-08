"""Unit tests for the Shelly Presence Gen4 (S4SN-0U61X), issue #74.

The report: the device was polled, its diagnostics listed ``presence``,
``presencezone:200``, ``illuminance:0``, ``wifi``, ``sys`` and ``matter`` as
uncovered, and ``entities_built`` was 0 — not even the Wi-Fi signal every
other Gen2+ device gets.

Two causes, both guarded here:

* **Routing.** None of those keys matched the structural Gen2+ detection, so
  the device went to the Gen1 block builders, which find nothing in an RPC
  status. That is why ``wifi`` produced nothing either.
* **Mapping.** ``presencezone:<id>`` and ``illuminance:<id>`` had no builder.
  Mapped as the native integration does: occupancy and detected objects per
  zone, illuminance in lux and as a dark/twilight/bright level.

The status below is the reported excerpt. What the report did not show —
the contents of ``wifi``, ``sys`` and ``matter`` — is filled with the usual
Gen2+ shape and marked as such.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from custom_components.shelly_cloud_diy import binary_sensor as binary_sensor_platform
from custom_components.shelly_cloud_diy import sensor as sensor_platform
from custom_components.shelly_cloud_diy.api import cloud_control
from custom_components.shelly_cloud_diy import coordinator as coordinator_module
from custom_components.shelly_cloud_diy.const import device_gen, is_gen2_status
from custom_components.shelly_cloud_diy.diagnostics import _coverage_diagnostics

DEVICE_ID = "a0dd6cff7401"


class _FakeCoordinator:
    """Minimal coordinator: entities read ``.devices`` and the config cache."""

    def __init__(
        self,
        status: dict[str, Any],
        virtual_configs: dict[str, dict] | None = None,
        online: bool = True,
    ) -> None:
        self.devices = {
            DEVICE_ID: {"status": status, "device_code": "S4SN-0U61X", "online": online}
        }
        self.data = self.devices
        self.last_update_success = True
        self.virtual_configs = (
            {DEVICE_ID: virtual_configs} if virtual_configs is not None else {}
        )


def _reported_status(**zone: Any) -> dict[str, Any]:
    """The #74 payload. ``zone`` overrides fields of ``presencezone:200``."""
    return {
        # Verbatim from the report.
        "presence": {"live_track": {"interval": 1, "timer_duration": 60}, "sensor_ver": "1.0"},
        "presencezone:200": {"id": 200, "value": False, "num_objects": 0, **zone},
        "illuminance:0": {"id": 0, "illumination": "dark"},
        # Not in the report's excerpt: the ordinary Gen2+ shapes.
        "wifi": {"sta_ip": "192.0.2.10", "status": "got ip", "rssi": -61},
        "sys": {"mac": "A0DD6CFF7401", "available_updates": {}},
        "matter": {},
        # Status envelope.
        "_updated": "2026-12-01 10:00:00",
        "serial": 1,
    }


def _sensors(
    status: dict[str, Any], configs: dict[str, dict] | None = None, online: bool = True
):
    coord = _FakeCoordinator(status, configs, online)
    entities = sensor_platform._create_rpc_sensors(DEVICE_ID, status, set(), coord)
    return {e.unique_id: e for e in entities}


def _binary_sensors(
    status: dict[str, Any], configs: dict[str, dict] | None = None, online: bool = True
):
    coord = _FakeCoordinator(status, configs, online)
    entities = binary_sensor_platform._create_rpc_sensors(DEVICE_ID, status, set(), coord)
    return {e.unique_id: e for e in entities}


# ── Routing ────────────────────────────────────────────────────────


def test_the_reported_device_is_routed_to_the_gen2_builders() -> None:
    status = _reported_status()
    assert is_gen2_status(status) is True
    assert device_gen(status) == "G2"


def test_presence_components_alone_are_gen2() -> None:
    assert is_gen2_status({"presencezone:200": {"value": False}}) is True
    assert is_gen2_status({"illuminance:0": {"illumination": "dark"}}) is True


def test_a_bare_presence_block_is_not_a_component() -> None:
    """Negative control for the line above: only the indexed key counts."""
    assert is_gen2_status({"presence": {"sensor_ver": "1.0"}}) is False


def test_the_gen2_wifi_block_alone_decides() -> None:
    """A device whose every component is new here still gets its Gen2+ route."""
    assert is_gen2_status({"wifi": {"rssi": -61}}) is True


def test_the_gen1_wifi_block_does_not() -> None:
    """Negative control: the same block under its Gen1 name ``wifi_sta``."""
    assert is_gen2_status({"wifi_sta": {"rssi": -61}}) is False


@pytest.mark.parametrize(
    "gen1_key", ["wifi_sta", "relays", "meters", "emeters", "lights", "rollers",
                 "inputs", "thermostats"],
)
def test_a_gen1_key_vetoes_the_wifi_marker(gen1_key: str) -> None:
    """Negative control: the payload above with one Gen1 status key added."""
    assert is_gen2_status({"wifi": {"rssi": -61}, gen1_key: {}}) is False


def test_a_ble_illuminance_stays_ble() -> None:
    """``illuminance:0`` is a BLU reading too; ``_dev_info`` still wins."""
    status = {"illuminance:0": {"lux": 5}, "_dev_info": {"gen": "GBLE"}}
    assert device_gen(status) == "GBLE"


# ── Entities for the reported payload ──────────────────────────────


def test_the_reported_payload_builds_these_entities() -> None:
    sensors = _sensors(_reported_status())
    binaries = _binary_sensors(_reported_status())

    assert set(sensors) == {
        f"{DEVICE_ID}_wifi_rssi",
        f"{DEVICE_ID}_presencezone:200_num_objects",
        f"{DEVICE_ID}_illuminance:0_illumination",
    }
    assert set(binaries) == {
        f"{DEVICE_ID}_presencezone:200_value",
        f"{DEVICE_ID}_firmware_update",
    }

    occupancy = binaries[f"{DEVICE_ID}_presencezone:200_value"]
    assert occupancy.device_class is BinarySensorDeviceClass.OCCUPANCY
    assert occupancy.name == "Occupancy"
    assert occupancy.is_on is False

    objects = sensors[f"{DEVICE_ID}_presencezone:200_num_objects"]
    assert objects.name == "Detected objects"
    assert objects.state_class is SensorStateClass.MEASUREMENT
    assert objects.translation_key == "detected_objects"
    assert objects.native_value == 0

    level = sensors[f"{DEVICE_ID}_illuminance:0_illumination"]
    assert level.device_class is SensorDeviceClass.ENUM
    assert level.options == ["dark", "twilight", "bright"]
    assert level.translation_key == "illuminance_level"
    assert level.native_value == "dark"


def test_no_lux_entity_without_a_lux_field() -> None:
    """The reported device sends no ``lux``; an entity could only read unknown."""
    assert f"{DEVICE_ID}_illuminance:0_lux" not in _sensors(_reported_status())


def test_a_lux_field_builds_the_lux_sensor() -> None:
    """Same payload, one change: ``lux`` present."""
    status = _reported_status()
    status["illuminance:0"]["lux"] = 42

    lux = _sensors(status)[f"{DEVICE_ID}_illuminance:0_lux"]
    assert lux.device_class is SensorDeviceClass.ILLUMINANCE
    assert lux.native_unit_of_measurement == "lx"
    assert lux.native_value == 42


def test_a_null_lux_keeps_its_entity_and_reads_unknown() -> None:
    """The docs' "no valid value" is null — a reading that comes and goes."""
    status = _reported_status()
    status["illuminance:0"]["lux"] = None

    assert _sensors(status)[f"{DEVICE_ID}_illuminance:0_lux"].native_value is None


def test_an_occupied_zone_is_mirrored() -> None:
    """Same payload, the zone's two readings changed."""
    status = _reported_status(value=True, num_objects=2)

    assert _binary_sensors(status)[f"{DEVICE_ID}_presencezone:200_value"].is_on is True
    assert _sensors(status)[f"{DEVICE_ID}_presencezone:200_num_objects"].native_value == 2


def test_an_undocumented_illumination_level_reads_unknown() -> None:
    """An ENUM sensor must not be handed a state it does not declare."""
    status = _reported_status()
    status["illuminance:0"]["illumination"] = "dusk"
    assert _sensors(status)[f"{DEVICE_ID}_illuminance:0_illumination"].native_value is None


def test_a_null_illumination_reads_unknown() -> None:
    status = _reported_status()
    status["illuminance:0"]["illumination"] = None
    assert _sensors(status)[f"{DEVICE_ID}_illuminance:0_illumination"].native_value is None


def test_a_zone_without_readings_builds_nothing() -> None:
    status = _reported_status()
    status["presencezone:200"] = {"id": 200}

    assert f"{DEVICE_ID}_presencezone:200_value" not in _binary_sensors(status)
    assert f"{DEVICE_ID}_presencezone:200_num_objects" not in _sensors(status)


# ── Zone names and the enable flag ─────────────────────────────────


def test_a_named_zone_names_its_entities() -> None:
    configs = {"presencezone:200": {"id": 200, "name": "Desk", "enable": True}}
    status = _reported_status()

    assert _binary_sensors(status, configs)[
        f"{DEVICE_ID}_presencezone:200_value"
    ].name == "Desk occupancy"
    assert _sensors(status, configs)[
        f"{DEVICE_ID}_presencezone:200_num_objects"
    ].name == "Desk detected objects"


def test_a_second_zone_is_numbered_until_named() -> None:
    status = _reported_status()
    status["presencezone:201"] = {"id": 201, "value": True, "num_objects": 1}

    binaries = _binary_sensors(status)
    assert binaries[f"{DEVICE_ID}_presencezone:200_value"].name == "Occupancy"
    assert binaries[f"{DEVICE_ID}_presencezone:201_value"].name == "Occupancy 2"
    assert binaries[f"{DEVICE_ID}_presencezone:201_value"].is_on is True


def test_a_zone_disabled_in_its_config_stays_available() -> None:
    """The config is fetched once per start and never refreshed, so it must
    not decide availability: a zone re-enabled later would stay unavailable
    until a restart. The zone reports, so the entity is available."""
    configs = {"presencezone:200": {"id": 200, "name": None, "enable": False}}
    status = _reported_status()

    assert _binary_sensors(status, configs)[
        f"{DEVICE_ID}_presencezone:200_value"
    ].available is True
    assert _sensors(status, configs)[
        f"{DEVICE_ID}_presencezone:200_num_objects"
    ].available is True


def test_a_zone_on_an_offline_device_is_unavailable() -> None:
    """Negative control for the line above: only the device's online flag changed."""
    configs = {"presencezone:200": {"id": 200, "name": None, "enable": False}}
    status = _reported_status()

    assert _binary_sensors(status, configs, online=False)[
        f"{DEVICE_ID}_presencezone:200_value"
    ].available is False
    assert _sensors(status, configs, online=False)[
        f"{DEVICE_ID}_presencezone:200_num_objects"
    ].available is False


def test_the_zone_config_is_fetched_and_kept() -> None:
    """Both filters must let ``presencezone:<id>`` through, or no name arrives."""
    for pattern in (
        coordinator_module._VIRTUAL_COMPONENT_KEY_RE,
        cloud_control._VIRTUAL_COMPONENT_KEY_RE,
    ):
        assert isinstance(pattern, re.Pattern)
        assert pattern.match("presencezone:200")
        assert not pattern.match("presence")


# ── Diagnostics ────────────────────────────────────────────────────


def test_the_coverage_report_no_longer_lists_what_is_mapped() -> None:
    status = _reported_status()
    report = _coverage_diagnostics(_FakeCoordinator(status), DEVICE_ID, status)

    assert report["generation"] == "G2"
    assert report["entities_built"] == 5
    assert {"presencezone:200", "illuminance:0", "wifi"} <= set(report["covered_keys"])
    # ``presence`` is radar config/tracking state, ``matter`` a transport
    # block; ``sys`` stays a gap on purpose (see STRUCTURAL_STATUS_KEYS).
    assert report["uncovered_keys"] == ["matter", "presence", "sys"]


# ── Translations ───────────────────────────────────────────────────

_COMPONENT_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / "shelly_cloud_diy"
)
_TRANSLATION_FILES = ("strings.json", "translations/en.json", "translations/de.json")


def _sensor_translations(relative: str) -> dict[str, Any]:
    data = json.loads((_COMPONENT_DIR / relative).read_text(encoding="utf-8"))
    return data["entity"]["sensor"]


@pytest.mark.parametrize("relative", _TRANSLATION_FILES)
def test_the_new_sensor_translations_exist_in_every_file(relative: str) -> None:
    """Same keys everywhere; the states are exactly the documented levels."""
    sensors = _sensor_translations(relative)

    assert set(sensors["detected_objects"]) == {"name", "unit_of_measurement"}
    assert sensors["detected_objects"]["unit_of_measurement"]
    assert set(sensors["illuminance_level"]) == {"name", "state"}
    assert set(sensors["illuminance_level"]["state"]) == {"dark", "twilight", "bright"}
    assert all(sensors["illuminance_level"]["state"].values())


def test_strings_and_english_translation_agree() -> None:
    assert _sensor_translations("strings.json") == _sensor_translations(
        "translations/en.json"
    )
