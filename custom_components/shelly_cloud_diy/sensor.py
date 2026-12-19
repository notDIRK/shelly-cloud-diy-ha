"""Sensor platform for Shelly Cloud DIY."""
from __future__ import annotations

import logging
import re
from typing import Any, Final

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricPotential,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from .const import (
    BLUTRV_KEY_RE,
    DOMAIN,
    SIGNAL_DEVICE_REMOVED,
    device_gen,
    is_gen2_status,
    plausible_temperature,
)
from .coordinator import ShellyCloudCoordinator, SIGNAL_NEW_DEVICE
from .entities.account import ShellyCloudServerSensor
from .entities.base import ShellyBaseEntity
from .entities.presence import PresenceZoneMixin, indexed_component_keys
from .entities.descriptions import (
    BLE_SENSORS,
    BLOCK_SENSORS,
    RPC_SENSORS,
    BleSensorDescription,
    BlockSensorDescription,
    RpcSensorDescription,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Shelly Cloud DIY sensors."""
    coordinator: ShellyCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    created_sensors: set[str] = set()

    def create_sensors(device_id: str) -> list[SensorEntity]:
        """Create sensor entities for a device."""
        entities: list[SensorEntity] = []
        if not coordinator.is_enabled(device_id):
            return entities
        device_data = coordinator.devices.get(device_id, {})
        status = device_data.get("status", {})

        if not status:
            return entities

        gen = device_gen(status)
        if gen == "GBLE":
            entities.extend(_create_ble_sensors(
                device_id, status, created_sensors, coordinator
            ))
        elif is_gen2_status(status):
            entities.extend(_create_rpc_sensors(
                device_id, status, created_sensors, coordinator
            ))
        else:
            entities.extend(_create_block_sensors(
                device_id, status, created_sensors, coordinator
            ))

        if entities:
            _LOGGER.info("Created %d sensors for %s", len(entities), device_id)

        return entities

    @callback
    def async_add_device(device_id: str) -> None:
        """Add entities for newly discovered device."""
        entities = create_sensors(device_id)
        if entities:
            async_add_entities(entities)

    @callback
    def async_forget_device(device_id: str) -> None:
        """Forget a deleted device so a later rediscovery rebuilds it."""
        for k in [k for k in created_sensors if k.startswith(device_id)]:
            created_sensors.discard(k)

    # The entry's account device (entities/account.py): one per entry,
    # independent of which Shelly devices the cloud reports.
    async_add_entities([ShellyCloudServerSensor(coordinator, entry)])

    # Add existing devices
    entities: list[SensorEntity] = []
    for device_id in list(coordinator.devices.keys()):
        entities.extend(create_sensors(device_id))

    if entities:
        async_add_entities(entities)

    # Listen for new devices
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_DEVICE, async_add_device)
    )
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_DEVICE_REMOVED, async_forget_device)
    )


def _create_block_sensors(
    device_id: str,
    status: dict[str, Any],
    created: set[str],
    coordinator: ShellyCloudCoordinator,
) -> list[SensorEntity]:
    """Create Gen1 Block sensors."""
    entities: list[SensorEntity] = []

    # Emeters
    for idx, emeter in enumerate(status.get("emeters", [])):
        for attr, key in [
            ("power", ("emeter", "power")),
            ("voltage", ("emeter", "voltage")),
            ("current", ("emeter", "current")),
            ("pf", ("emeter", "powerFactor")),
        ]:
            if attr in emeter and key in BLOCK_SENSORS:
                desc = BLOCK_SENSORS[key]
                uid = f"{device_id}_{desc.key}_{idx}"
                if uid not in created:
                    created.add(uid)
                    entities.append(BlockSensor(
                        coordinator, device_id, desc, idx, "emeters", attr
                    ))

        # Cumulative counters. Gen1 energy meters report consumption as
        # ``total`` and grid feed-in as ``total_returned`` (both watt-hours);
        # a description for the latter existed from the start but was never
        # instantiated, so PV owners on a Shelly 3EM got the consumption half
        # only (#38).
        for attr, key in [
            ("total", ("emeter", "energy")),
            ("total_returned", ("emeter", "energyReturned")),
        ]:
            if attr in emeter and key in BLOCK_SENSORS:
                desc = BLOCK_SENSORS[key]
                uid = f"{device_id}_{desc.key}_{idx}"
                if uid not in created:
                    created.add(uid)
                    entities.append(BlockSensor(
                        coordinator, device_id, desc, idx, "emeters", attr
                    ))

    # Meters
    for idx, meter in enumerate(status.get("meters", [])):
        if "power" in meter:
            desc = BLOCK_SENSORS.get(("relay", "power"))
            if desc:
                uid = f"{device_id}_meter_power_{idx}"
                if uid not in created:
                    created.add(uid)
                    entities.append(BlockSensor(
                        coordinator, device_id, desc, idx, "meters", "power"
                    ))

    # Gas sensor
    gas = status.get("gas_sensor", {})
    if gas and "sensor_state" in gas:
        desc = BLOCK_SENSORS.get(("sensor", "sensorOp"))
        if desc:
            uid = f"{device_id}_gas_sensor_state"
            if uid not in created:
                created.add(uid)
                entities.append(BlockSensor(
                    coordinator, device_id, desc, 0,
                    "gas_sensor", "sensor_state",
                ))

    # Concentration – always create the entity when data is
    # present; ``is_valid`` is used for availability, not entity
    # creation (sensor may still be warming up at start-up).
    conc = status.get("concentration", {})
    if conc and "ppm" in conc:
        desc = BLOCK_SENSORS.get(("sensor", "concentration"))
        if desc:
            uid = f"{device_id}_gas_concentration"
            if uid not in created:
                created.add(uid)
                entities.append(BlockSensor(
                    coordinator, device_id, desc, 0, "concentration", "ppm"
                ))

    # Temperature
    temp = status.get("tmp", {}) or status.get("temperature", {})
    if temp and "tC" in temp:
        desc = BLOCK_SENSORS.get(("sensor", "temp"))
        if desc:
            uid = f"{device_id}_temperature"
            if uid not in created:
                created.add(uid)
                key = "tmp" if "tmp" in status else "temperature"
                entities.append(BlockSensor(
                    coordinator, device_id, desc, 0, key, "tC"
                ))

    # Battery and valve position of a Gen1 Shelly TRV, in the shape measured
    # on real valves (#62): ``"bat": {"value": 100, "voltage": 4.118}`` and
    # ``"thermostats": [{"pos": 4.7, ...}]``. ``bat`` has the same shape on
    # the other Gen1 battery devices in the vendor documentation, so it is
    # read from any of them.
    bat = status.get("bat")
    if isinstance(bat, dict) and "value" in bat:
        desc = BLOCK_SENSORS.get(("device", "battery"))
        if desc:
            uid = f"{device_id}_battery"
            if uid not in created:
                created.add(uid)
                entities.append(BlockSensor(
                    coordinator, device_id, desc, 0, "bat", "value"
                ))

    thermostats = status.get("thermostats")
    if isinstance(thermostats, list):
        for idx, thermostat in enumerate(thermostats):
            if isinstance(thermostat, dict) and "pos" in thermostat:
                desc = BLOCK_SENSORS.get(("valve", "pos"))
                if desc:
                    uid = f"{device_id}_valve_pos_{idx}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(BlockSensor(
                            coordinator, device_id, desc, idx, "thermostats", "pos"
                        ))

    # Wi-Fi signal strength. The description has existed since the first
    # release but no builder ever looked it up, so the reading never became an
    # entity — the same dead-description gap as the returned energy in #38 and
    # the flood/smoke flags in #41/#42.
    #
    # ⚠ Shape taken from the vendor Gen1 API documentation
    # (https://shelly-api-docs.shelly.cloud/gen1/, /status), NOT measured: no
    # Gen1 device appears in any payload recorded from a real account. The
    # documented object is
    # ``"wifi_sta": {"connected": true, "ssid": …, "ip": …, "rssi": -54}``.
    wifi_sta = status.get("wifi_sta")
    if isinstance(wifi_sta, dict) and wifi_sta.get("rssi") is not None:
        desc = BLOCK_SENSORS.get(("wifi_sta", "rssi"))
        if desc:
            uid = f"{device_id}_wifi_sta_rssi"
            if uid not in created:
                created.add(uid)
                entities.append(BlockSensor(
                    coordinator, device_id, desc, 0, "wifi_sta", "rssi"
                ))

    # Add-on probes (#86). ``ext_temperature`` is measured on a real Shelly
    # Uni Gen1: ``{"0": {"hwID": "28…", "tC": 6.69, "tF": 44.04}, "1": …}``.
    # ``ext_humidity`` (DHT22 only) is the documented ``{"0": {"hwID": …,
    # "hum": 50}}``; nobody has sent one yet, so it is built only where an
    # entry exists and cannot invent an entity.
    for status_key, field, desc_key, label in (
        ("ext_temperature", "tC", ("sensor", "extTemp"), "External temperature"),
        ("ext_humidity", "hum", ("sensor", "humidity"), "External humidity"),
    ):
        probes = status.get(status_key)
        if not isinstance(probes, dict):
            continue
        desc = BLOCK_SENSORS.get(desc_key)
        if desc is None:
            continue
        numbered = len(probes) > 1
        for index, probe in sorted(probes.items(), key=lambda item: str(item[0])):
            if not isinstance(probe, dict) or field not in probe:
                continue
            hw_id = probe.get("hwID")
            hw_id = hw_id if isinstance(hw_id, str) and hw_id else None
            entity = BlockExtProbeSensor(
                coordinator, device_id, desc, status_key, field,
                str(index), hw_id,
                f"{label} {int(index) + 1}" if numbered and str(index).isdigit()
                else label,
            )
            if entity.unique_id not in created:
                created.add(entity.unique_id)
                entities.append(entity)

    # Voltage inputs of the Shelly Uni, measured (#86): ``"adcs":
    # [{"voltage": 26.53}]``.
    adcs = status.get("adcs")
    if isinstance(adcs, list):
        desc = BLOCK_SENSORS.get(("adc", "adc"))
        if desc:
            for idx, adc in enumerate(adcs):
                if not isinstance(adc, dict) or "voltage" not in adc:
                    continue
                uid = f"{device_id}_{desc.key}_{idx}"
                if uid not in created:
                    created.add(uid)
                    entities.append(BlockSensor(
                        coordinator, device_id, desc, idx, "adcs", "voltage"
                    ))

    return entities


def _create_rpc_sensors(
    device_id: str,
    status: dict[str, Any],
    created: set[str],
    coordinator: ShellyCloudCoordinator,
) -> list[SensorEntity]:
    """Create Gen2/Gen3 RPC sensors."""
    entities: list[SensorEntity] = []

    # The Gen2+ colour light components (#66) carry the same metering fields
    # where the hardware measures them — the RGBCCT docs list ``apower`` and
    # ``aenergy`` "if applicable" — and the native integration builds the
    # same five sensors for them. Same unique-id scheme, own component name.
    for key in status:
        if match := re.match(r"(switch|light|cover|rgbcct|rgbw|rgb|cct):(\d+)", key):
            component = match.group(1)
            idx = int(match.group(2))
            data = status[key]

            for attr, desc_key in [
                ("apower", "switch_power"),
                ("voltage", "switch_voltage"),
                ("current", "switch_current"),
                ("aenergy", "switch_energy"),
                ("temperature", "switch_temperature"),
            ]:
                if attr in data:
                    desc = RPC_SENSORS.get(desc_key)
                    if desc:
                        uid = f"{device_id}_{component}_{idx}_{attr}"
                        if uid not in created:
                            created.add(uid)
                            entities.append(RpcSensor(
                                coordinator, device_id, desc, idx, key, attr
                            ))

    # Temperature sensors
    for key in status:
        if match := re.match(r"temperature:(\d+)", key):
            idx = int(match.group(1))
            desc = RPC_SENSORS.get("temperature")
            if desc:
                uid = f"{device_id}_temperature_{idx}"
                if uid not in created:
                    created.add(uid)
                    entities.append(RpcSensor(
                        coordinator, device_id, desc, idx, key, "tC"
                    ))

    # Humidity sensors (e.g. Shelly H&T Gen3) — reading under ``rh``.
    for key in status:
        if match := re.match(r"humidity:(\d+)", key):
            idx = int(match.group(1))
            desc = RPC_SENSORS.get("humidity")
            if desc:
                uid = f"{device_id}_humidity_{idx}"
                if uid not in created:
                    created.add(uid)
                    entities.append(RpcSensor(
                        coordinator, device_id, desc, idx, key, "rh"
                    ))

    # Battery — ``devicepower:<idx>.battery.percent`` (nested shape). The
    # ``battery`` description's value_fn extracts ``percent`` from the dict
    # returned by ``component.get("battery")``.
    for key in status:
        if match := re.match(r"devicepower:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if isinstance(data, dict) and isinstance(data.get("battery"), dict):
                desc = RPC_SENSORS.get("battery")
                if desc:
                    uid = f"{device_id}_devicepower_{idx}_battery"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, "battery"
                        ))

    # Shelly BLU TRV — the valve's own battery and radio link, read off the
    # gateway component that carries it. Both are flat integers here, unlike
    # the nested ``devicepower`` shape above, so they need their own
    # descriptions rather than a reuse of ``battery``/``rssi``. The component
    # index doubles as the display index, so the first valve's sensors carry
    # no suffix and later ones do. (#48)
    for display_index, key in enumerate(
        sorted(
            (k for k in status if BLUTRV_KEY_RE.match(k)),
            key=lambda k: int(k.split(":", 1)[1]),
        )
    ):
        data = status[key]
        if not isinstance(data, dict):
            continue
        for field, desc_key in (("battery", "blutrv_battery"), ("rssi", "blutrv_rssi")):
            value = data.get(field)
            # ``bool`` is an ``int`` in Python, so a payload carrying
            # ``rssi: true`` would otherwise render as a signal of 1 dBm —
            # the same trap ``_usable_rssi`` exists for on the BLE path.
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            desc = RPC_SENSORS.get(desc_key)
            if not desc:
                continue
            uid = f"{device_id}_{key}_{field}"
            if uid in created:
                continue
            created.add(uid)
            entities.append(RpcSensor(
                coordinator, device_id, desc, display_index, key, field
            ))

    # Voltmeter — analog voltage input (e.g. Shelly Plus Uni, Plus Add-on).
    # The component id is in the add-on range (100+) but each device has a
    # single analog input, so name it cleanly without a channel suffix.
    for key in status:
        if match := re.match(r"voltmeter:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if isinstance(data, dict) and "voltage" in data:
                desc = RPC_SENSORS.get("voltmeter")
                if desc:
                    uid = f"{device_id}_voltmeter_{idx}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, 0, key, "voltage"
                        ))

    # Pulse counter — an ``input:<idx>`` configured in COUNT mode (e.g. the
    # Shelly Plus Uni COUNT IN terminal) carries a cumulative total under
    # ``counts.total`` and a live rate under ``freq``. A switch/button/analog
    # input carries neither, and we read cloud status (not device config), so
    # the presence of each field is the count-mode signal — gate on it.
    for key in status:
        if match := re.match(r"input:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if not isinstance(data, dict):
                continue
            counts = data.get("counts")
            if isinstance(counts, dict) and counts.get("total") is not None:
                desc = RPC_SENSORS.get("input_counter")
                if desc:
                    uid = f"{device_id}_input_{idx}_counter"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, "counts"
                        ))
            if data.get("freq") is not None:
                desc = RPC_SENSORS.get("input_frequency")
                if desc:
                    uid = f"{device_id}_input_{idx}_frequency"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, "freq"
                        ))

    # Energy meter — instantaneous 3-phase measurements (Shelly Pro 3EM
    # ``em:<idx>``). Each phase (a/b/c) plus the totals is a flat sub-key on
    # the component dict; every present, non-null field becomes its own entity
    # via a dedicated description. ``n_current`` is intentionally absent from
    # the table (null on installs without a neutral CT), and ``id`` /
    # ``user_calibrated_phase`` are metadata, not sensors.
    for key in status:
        if match := re.match(r"em:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if not isinstance(data, dict):
                continue
            for attr, desc_key in [
                ("a_act_power", "em_a_act_power"),
                ("a_aprt_power", "em_a_aprt_power"),
                ("a_current", "em_a_current"),
                ("a_voltage", "em_a_voltage"),
                ("a_freq", "em_a_freq"),
                ("a_pf", "em_a_pf"),
                ("b_act_power", "em_b_act_power"),
                ("b_aprt_power", "em_b_aprt_power"),
                ("b_current", "em_b_current"),
                ("b_voltage", "em_b_voltage"),
                ("b_freq", "em_b_freq"),
                ("b_pf", "em_b_pf"),
                ("c_act_power", "em_c_act_power"),
                ("c_aprt_power", "em_c_aprt_power"),
                ("c_current", "em_c_current"),
                ("c_voltage", "em_c_voltage"),
                ("c_freq", "em_c_freq"),
                ("c_pf", "em_c_pf"),
                ("total_act_power", "em_total_act_power"),
                ("total_aprt_power", "em_total_aprt_power"),
                ("total_current", "em_total_current"),
            ]:
                if data.get(attr) is None:
                    continue
                desc = RPC_SENSORS.get(desc_key)
                if desc:
                    uid = f"{device_id}_{key}_{attr}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, attr
                        ))

    # Energy meter — cumulative energy counters (``emdata:<idx>``). Values are
    # already in watt-hours; the descriptions carry no scaling value_fn.
    for key in status:
        if match := re.match(r"emdata:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if not isinstance(data, dict):
                continue
            for attr, desc_key in [
                ("a_total_act_energy", "emdata_a_total_act_energy"),
                ("a_total_act_ret_energy", "emdata_a_total_act_ret_energy"),
                ("b_total_act_energy", "emdata_b_total_act_energy"),
                ("b_total_act_ret_energy", "emdata_b_total_act_ret_energy"),
                ("c_total_act_energy", "emdata_c_total_act_energy"),
                ("c_total_act_ret_energy", "emdata_c_total_act_ret_energy"),
                ("total_act", "emdata_total_act"),
                ("total_act_ret", "emdata_total_act_ret"),
            ]:
                if data.get(attr) is None:
                    continue
                desc = RPC_SENSORS.get(desc_key)
                if desc:
                    uid = f"{device_id}_{key}_{attr}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, attr
                        ))

    # Energy meter — single-phase channels (``em1:<idx>`` instantaneous,
    # ``em1data:<idx>`` cumulative). The 2-channel meters (Shelly Pro EM-50)
    # use these instead of the phase-prefixed ``em``/``emdata`` fields of the
    # Pro 3EM, which is why a relay-plus-meter device previously surfaced only
    # its ``switch:0`` entities. Each channel is its own component index, so
    # the plain field names are unambiguous. ``calibration`` / ``errors`` /
    # ``id`` are metadata, not sensors.
    for key in status:
        if match := re.match(r"em1:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if not isinstance(data, dict):
                continue
            for attr, desc_key in [
                ("act_power", "em1_act_power"),
                ("aprt_power", "em1_aprt_power"),
                ("current", "em1_current"),
                ("voltage", "em1_voltage"),
                ("freq", "em1_freq"),
                ("pf", "em1_pf"),
            ]:
                if data.get(attr) is None:
                    continue
                desc = RPC_SENSORS.get(desc_key)
                if desc:
                    uid = f"{device_id}_{key}_{attr}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, attr
                        ))

    for key in status:
        if match := re.match(r"em1data:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if not isinstance(data, dict):
                continue
            for attr, desc_key in [
                ("total_act_energy", "em1data_total_act_energy"),
                ("total_act_ret_energy", "em1data_total_act_ret_energy"),
            ]:
                if data.get(attr) is None:
                    continue
                desc = RPC_SENSORS.get(desc_key)
                if desc:
                    uid = f"{device_id}_{key}_{attr}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, attr
                        ))

    # Power meter — ``pm1:<idx>`` (Shelly PM Mini Gen3 and metered channels of
    # other Gen3 devices). Field names differ from the energy meters: power is
    # ``apower``, and the two counters are nested dicts whose ``total`` the
    # description's ``value_fn`` unwraps — so presence, not ``is None``, is the
    # right gate here.
    for key in status:
        if match := re.match(r"pm1:(\d+)", key):
            idx = int(match.group(1))
            data = status[key]
            if not isinstance(data, dict):
                continue
            for attr, desc_key in [
                ("apower", "pm1_apower"),
                ("voltage", "pm1_voltage"),
                ("current", "pm1_current"),
                ("freq", "pm1_freq"),
                ("aenergy", "pm1_aenergy"),
                ("ret_aenergy", "pm1_ret_aenergy"),
            ]:
                if data.get(attr) is None:
                    continue
                desc = RPC_SENSORS.get(desc_key)
                if desc:
                    uid = f"{device_id}_{key}_{attr}"
                    if uid not in created:
                        created.add(uid)
                        entities.append(RpcSensor(
                            coordinator, device_id, desc, idx, key, attr
                        ))

    # Illuminance — ``illuminance:<id>`` (Shelly Presence Gen4, #74). Two
    # readings, each built only where its field is in the payload: the
    # device in #74 reported ``illumination`` and no ``lux`` at all, and an
    # entity for a field the device never sends could only read "unknown".
    # A field that is present but null (the docs' "no valid value") still
    # gets its entity, because that is a reading that comes and goes.
    for display_index, key in enumerate(indexed_component_keys(status, "illuminance")):
        data = status[key]
        if "lux" in data:
            desc = RPC_SENSORS.get("illuminance")
            if desc:
                uid = f"{device_id}_{key}_lux"
                if uid not in created:
                    created.add(uid)
                    entities.append(RpcSensor(
                        coordinator, device_id, desc, display_index, key, "lux"
                    ))
        if "illumination" in data:
            desc = RPC_SENSORS.get("illuminance_illumination")
            if desc:
                uid = f"{device_id}_{key}_illumination"
                if uid not in created:
                    created.add(uid)
                    entities.append(RpcSensor(
                        coordinator, device_id, desc, display_index, key,
                        "illumination",
                    ))

    # Presence zones — objects the radar tracks per ``presencezone:<id>``
    # (Shelly Presence Gen4, #74). Occupancy is in binary_sensor.py.
    for display_index, key in enumerate(indexed_component_keys(status, "presencezone")):
        if "num_objects" not in status[key]:
            continue
        desc = RPC_SENSORS.get("presencezone_num_objects")
        if desc:
            uid = f"{device_id}_{key}_num_objects"
            if uid not in created:
                created.add(uid)
                entities.append(RpcPresenceZoneSensor(
                    coordinator, device_id, desc, display_index, key,
                    "num_objects",
                ))

    # Virtual components (READ-ONLY) — Gen2/Gen3 "virtual" number/enum/text
    # components (e.g. created by a script or a Wall Display) surface their
    # current value under ``<type>:<id>.value`` in the cloud status. We expose
    # them read-only because the cloud status carries no component *config*
    # (name / min / max / options / writable-view) and the Cloud Control API
    # has no documented virtual-component write method — a controllable version
    # needs both. Boolean is handled in binary_sensor.py; button carries no
    # value (it is an action) and is skipped. (#9)
    for key in status:
        if match := re.match(r"(number|enum|text):(\d+)", key):
            comp_type = match.group(1)
            idx = int(match.group(2))
            data = status[key]
            if isinstance(data, dict) and "value" in data:
                uid = f"{device_id}_{key}_value"
                if uid not in created:
                    created.add(uid)
                    entities.append(RpcVirtualSensor(
                        coordinator, device_id, comp_type, idx, key
                    ))

    # Wi-Fi signal strength — ``wifi.rssi``. A top-level, non-indexed
    # component, so it is read directly rather than through a
    # ``<type>:<id>`` scan, the same way the Cloud binary sensor reads
    # ``cloud.connected``.
    #
    # Present on 35 of 35 Gen2+ devices in the recorded account snapshot, and
    # the description has existed since the first release — but no builder
    # ever looked it up, so the reading never became an entity. Same
    # dead-description gap as the returned energy in #38 and the flood alarms
    # in #41/#42.
    #
    # Gated on a non-null value, not on the key: a device running without
    # Wi-Fi (a Pro on Ethernet) still carries the component, and an entity
    # that can only ever read "unknown" is worse than no entity.
    wifi = status.get("wifi")
    if isinstance(wifi, dict) and wifi.get("rssi") is not None:
        desc = RPC_SENSORS.get("rssi")
        if desc:
            uid = f"{device_id}_wifi_rssi"
            if uid not in created:
                created.add(uid)
                entities.append(RpcSensor(
                    coordinator, device_id, desc, 0, "wifi", "rssi"
                ))

    return entities


class RpcVirtualSensor(ShellyBaseEntity, SensorEntity):
    """Read-only Gen2/Gen3 virtual component (number / enum / text).

    The cloud status exposes only the live ``value``. The component *config*
    (real name, number unit, enum options) is fetched lazily in the background
    via the v2 settings endpoint and cached on the coordinator; this entity
    enriches itself from that cache when it arrives. Until then — or if the
    config is missing entirely — it falls back to a generic name (e.g.
    "Number 200") with no unit, i.e. the original read-only behaviour. The
    live value is always mirrored read-only (no controllable write path in the
    Cloud Control API). (#9)
    """

    _VIRTUAL_ICONS = {
        "number": "mdi:numeric",
        "enum": "mdi:format-list-bulleted",
        "text": "mdi:text-short",
    }

    def __init__(
        self,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        comp_type: str,
        comp_id: int,
        component_key: str,
    ) -> None:
        """Initialize the virtual-component sensor."""
        super().__init__(coordinator, device_id, 0)
        self._comp_type = comp_type
        self._component_key = component_key
        self._attr_unique_id = f"{device_id}_{component_key}_value"
        # Generic fallback used until (or unless) the v2 config resolves. The
        # name is a PROPERTY, not baked into ``_attr_name``, because the config
        # arrives via a background task after the entity is created.
        self._generic_name = f"{comp_type.capitalize()} {comp_id}"
        icon = self._VIRTUAL_ICONS.get(comp_type)
        if icon:
            self._attr_icon = icon

    @property
    def name(self) -> str:
        """Return the resolved component name, or the generic fallback.

        On irrigation controllers this is the zone name from ``service:0``;
        otherwise the name set in the Shelly app. (#20)
        """
        return self.virtual_component_name(self._component_key) or self._generic_name

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the number component's unit from ``meta.ui.unit`` if present."""
        if self._comp_type != "number":
            return None
        config = self.virtual_component_config(self._component_key)
        if not isinstance(config, dict):
            return None
        meta = config.get("meta")
        if not isinstance(meta, dict):
            return None
        ui = meta.get("ui")
        if not isinstance(ui, dict):
            return None
        unit = ui.get("unit")
        if isinstance(unit, str) and unit:
            return unit
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose enum options / titles as attributes (safe, non-device-class).

        We deliberately keep the sensor a plain string sensor rather than a
        ``SensorDeviceClass.ENUM``: the live value might not be one of the
        configured options, which would spam HA with warnings. Surfacing the
        options as attributes gives dashboards the metadata without that risk.
        """
        if self._comp_type != "enum":
            return None
        config = self.virtual_component_config(self._component_key)
        if not isinstance(config, dict):
            return None
        attrs: dict[str, Any] = {}
        options = config.get("options")
        if isinstance(options, list):
            attrs["options"] = options
        meta = config.get("meta")
        if isinstance(meta, dict):
            ui = meta.get("ui")
            if isinstance(ui, dict):
                titles = ui.get("titles")
                if isinstance(titles, dict):
                    attrs["titles"] = titles
        return attrs or None

    @property
    def native_value(self) -> float | int | str | None:
        """Return the virtual component's current value."""
        component = self.device_status.get(self._component_key)
        if not isinstance(component, dict):
            return None
        return component.get("value")


def _plausible_reading(
    description: BlockSensorDescription | RpcSensorDescription | BleSensorDescription,
    value: Any,
) -> Any:
    """Drop a temperature below absolute zero; pass anything else through.

    Keyed on the device class rather than on field names (``tC``, ``value``,
    ``temperature``), so every temperature the three description tables
    describe is covered — including the BLE dew point and the nested
    ``switch:<n>.temperature.tC`` — and a temperature description added later
    is covered without anyone remembering this. (#51)
    """
    if description.device_class == SensorDeviceClass.TEMPERATURE:
        return plausible_temperature(
            value, description.native_unit_of_measurement
        )
    return value


class BlockSensor(ShellyBaseEntity, SensorEntity):
    """Gen1 Block sensor."""

    def __init__(
        self,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        description: BlockSensorDescription,
        channel: int,
        status_key: str,
        attr_key: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device_id, channel)
        self._description = description
        self._status_key = status_key
        self._attr_key = attr_key

        self._attr_unique_id = f"{device_id}_{description.key}_{channel}"
        name = description.name or "Sensor"
        self._attr_name = name if channel == 0 else f"{name} {channel + 1}"

        if description.device_class:
            self._attr_device_class = description.device_class
        if description.state_class:
            self._attr_state_class = description.state_class
        if description.native_unit_of_measurement:
            self._attr_native_unit_of_measurement = description.native_unit_of_measurement
        if description.entity_category:
            self._attr_entity_category = description.entity_category
        if description.icon:
            self._attr_icon = description.icon
        if description.suggested_display_precision is not None:
            self._attr_suggested_display_precision = description.suggested_display_precision

    @property
    def native_value(self) -> float | int | str | None:
        """Return sensor value."""
        status = self.device_status
        container = status.get(self._status_key)

        if container is None:
            return None

        if isinstance(container, list):
            if self._channel >= len(container):
                return None
            container = container[self._channel]

        value = container.get(self._attr_key) if isinstance(container, dict) else None

        if value is not None and self._description.value_fn:
            value = self._description.value_fn(value)

        return _plausible_reading(self._description, value)


# The add-on documents ``999`` as "invalid" for ``tC``, ``tF`` and ``hum``.
_EXT_PROBE_INVALID: Final = 999


class BlockExtProbeSensor(ShellyBaseEntity, SensorEntity):
    """One DS18B20 / DHT22 probe on a Gen1 add-on (#86).

    Shelly numbers the probes ``"0"``, ``"1"``, … in the order it finds them,
    so when one fails the next one takes its index. The probe is therefore
    tracked by its ``hwID``; the index is only the fallback for an entry
    without one.
    """

    def __init__(
        self,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        description: BlockSensorDescription,
        status_key: str,
        field: str,
        index: str,
        hw_id: str | None,
        name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device_id, 0)
        self._description = description
        self._status_key = status_key
        self._field = field
        self._index = index
        self._hw_id = hw_id
        self._attr_unique_id = f"{device_id}_{status_key}_{hw_id or index}"
        self._attr_name = name
        self._attr_device_class = description.device_class
        self._attr_state_class = description.state_class
        self._attr_native_unit_of_measurement = (
            description.native_unit_of_measurement
        )
        if description.suggested_display_precision is not None:
            self._attr_suggested_display_precision = (
                description.suggested_display_precision
            )

    def _probe(self) -> dict[str, Any] | None:
        probes = self.device_status.get(self._status_key)
        if not isinstance(probes, dict):
            return None
        if self._hw_id is None:
            probe = probes.get(self._index)
            return probe if isinstance(probe, dict) else None
        for probe in probes.values():
            if isinstance(probe, dict) and probe.get("hwID") == self._hw_id:
                return probe
        return None

    @property
    def native_value(self) -> float | int | None:
        """Return the probe's reading, or None while it is missing or invalid."""
        probe = self._probe()
        if probe is None:
            return None
        value = probe.get(self._field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if value == _EXT_PROBE_INVALID:
            return None
        return _plausible_reading(self._description, value)


def _usable_rssi(value: Any) -> int | float | None:
    """Return a signal reading, or ``None`` when the radio reported none.

    Two shapes mean "no measurement" and both would otherwise become an
    entity: a missing or null reading, and a non-negative one — a receiver
    that has not heard the transmitter yet reports ``0``, which as dBm would
    read as a perfect link. ``bool`` is rejected for the same reason
    ``device_health._as_number`` rejects it: a ``bool`` is an ``int`` in
    Python, so a payload carrying ``rssi: true`` would otherwise be treated
    as a number rather than as the malformed reading it is.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if value < 0 else None


def _create_ble_sensors(
    device_id: str,
    status: dict[str, Any],
    created: set[str],
    coordinator: ShellyCloudCoordinator,
) -> list[SensorEntity]:
    """Create sensors for BLE / Shelly-BLU-Gateway-bridged devices.

    These devices report each reading under a ``<type>:<channel>`` key,
    e.g. ``humidity:0``, ``temperature:0``, ``speed:0`` (wind, channel 0),
    ``speed:1`` (gust, channel 1). We iterate every such key and look up
    the BLE_SENSORS description table. Unknown sensor types are skipped.
    ``devicepower:0`` is special-cased into a battery percentage sensor.
    """
    entities: list[SensorEntity] = []

    for key, payload in status.items():
        if not isinstance(payload, dict):
            continue
        if ":" not in key:
            continue
        sensor_type, _, channel_s = key.partition(":")
        if not channel_s.isdigit():
            continue
        channel = int(channel_s)

        desc = BLE_SENSORS.get(sensor_type)
        if desc is None:
            continue
        if desc.value_field not in payload:
            continue

        uid = f"{device_id}_ble_{sensor_type}_{channel}"
        if uid in created:
            continue
        created.add(uid)
        entities.append(
            BleSensor(
                coordinator=coordinator,
                device_id=device_id,
                description=desc,
                sensor_type=sensor_type,
                channel=channel,
            )
        )

    # devicepower:0 → battery percentage / voltage (special nested shape)
    dp = status.get("devicepower:0")
    if isinstance(dp, dict) and isinstance(dp.get("battery"), dict):
        battery = dp["battery"]
        if "percent" in battery:
            uid = f"{device_id}_ble_battery_percent"
            if uid not in created:
                created.add(uid)
                entities.append(
                    BleBatteryPercentSensor(
                        coordinator=coordinator, device_id=device_id
                    )
                )
        if "V" in battery:
            uid = f"{device_id}_ble_battery_voltage"
            if uid not in created:
                created.add(uid)
                entities.append(
                    BleBatteryVoltageSensor(
                        coordinator=coordinator, device_id=device_id
                    )
                )

    # reporter.rssi — the bridging gateway's view of this device. A top-level
    # block, so it is read by name rather than through the ``<type>:<channel>``
    # scan above, the same way the Gen2 builder reads ``wifi.rssi``.
    #
    # Present on 29 of 29 gateway-bridged devices in the recorded account
    # snapshot (-43 … -84 dBm), and it is the only signal figure a BLU device
    # has at all. The health checks have been reading it since they were
    # written; nothing ever surfaced it — the same gap as ``wifi.rssi``.
    #
    # Gated on a usable reading rather than on the key, because the block is
    # also there before the gateway has heard the beacon.
    reporter = status.get("reporter")
    if isinstance(reporter, dict) and _usable_rssi(reporter.get("rssi")) is not None:
        uid = f"{device_id}_ble_reporter_rssi"
        if uid not in created:
            created.add(uid)
            entities.append(
                BleReporterSignalSensor(
                    coordinator=coordinator, device_id=device_id
                )
            )

    # fwversion:0.version — the firmware the BLU device itself runs. Read by
    # name for the same reason as ``reporter``: the loop above only reaches
    # keys with a BLE_SENSORS entry, and a version string is not a reading
    # that table can describe.
    #
    # In the recorded account snapshot the key is on 29 of 29 gateway-bridged
    # devices, but ``version`` is an empty string on 5 of them (2 of the
    # same SBMO-003Z model that reports 1.0.16 on 17 others). The empty value
    # is therefore not a model trait but a version the gateway has not
    # learned yet, so this gates the way the signal sensor does: on a usable
    # value, not on the key. An entity built for an empty string could only
    # ever say "unknown"; one built once the version is known says something.
    # The price is the same as there: a device whose version arrives later
    # gets its entity at the next start.
    fwversion = status.get("fwversion:0")
    if isinstance(fwversion, dict) and _usable_version(fwversion.get("version")):
        uid = f"{device_id}_firmware_version"
        if uid not in created:
            created.add(uid)
            entities.append(
                BleFirmwareVersionSensor(
                    coordinator=coordinator, device_id=device_id
                )
            )

    return entities


def _usable_version(value: Any) -> str | None:
    """Return a firmware version string, or ``None`` when none was reported.

    The cloud says "not known yet" with an empty string rather than a
    missing field, so emptiness — not presence — is the test. Anything that
    is not a string is treated as malformed rather than stringified: a
    version reading "None" or "0" would look like a real build.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


class RpcSensor(ShellyBaseEntity, SensorEntity):
    """Gen2/Gen3 RPC sensor."""

    def __init__(
        self,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        description: RpcSensorDescription,
        channel: int,
        component_key: str,
        attr_key: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device_id, channel)
        self._description = description
        self._component_key = component_key
        self._attr_key = attr_key

        self._attr_unique_id = f"{device_id}_{component_key}_{attr_key}"
        name = description.name or "Sensor"
        self._attr_name = name if channel == 0 else f"{name} {channel + 1}"

        if description.device_class:
            self._attr_device_class = description.device_class
        if description.state_class:
            self._attr_state_class = description.state_class
        if description.native_unit_of_measurement:
            self._attr_native_unit_of_measurement = description.native_unit_of_measurement
        if description.entity_category:
            self._attr_entity_category = description.entity_category
        if description.icon:
            self._attr_icon = description.icon
        if description.suggested_display_precision is not None:
            self._attr_suggested_display_precision = description.suggested_display_precision
        if description.translation_key:
            self._attr_translation_key = description.translation_key
        if description.options is not None:
            self._attr_options = list(description.options)

    @property
    def native_value(self) -> float | int | str | None:
        """Return sensor value."""
        component = self.device_status.get(self._component_key)
        if component is None:
            return None

        value = component.get(self._attr_key)

        if value is not None and self._description.value_fn:
            value = self._description.value_fn(value)

        return _plausible_reading(self._description, value)


class RpcPresenceZoneSensor(PresenceZoneMixin, RpcSensor):
    """Objects the radar tracks in one presence zone (#74).

    Named "<zone name> detected objects" once the zone's name is known,
    "Detected objects" (numbered after the first zone) until then.
    """

    _presence_part = "detected objects"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize, keeping the generic name the base class derived."""
        super().__init__(*args, **kwargs)
        self._generic_name = self._attr_name


class BleSensor(ShellyBaseEntity, SensorEntity):
    """BLE / Shelly-BLU-Gateway-bridged sensor.

    Reads a value from a ``<sensor_type>:<channel>`` status key using the
    metadata in :class:`BleSensorDescription` to shape the HA entity. One
    description applies to every channel of the same sensor type, so
    ``speed:0`` (wind) and ``speed:1`` (gust) share the "Wind Speed"
    description but each becomes its own entity with a unique channel.
    """

    def __init__(
        self,
        *,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        description: BleSensorDescription,
        sensor_type: str,
        channel: int,
    ) -> None:
        super().__init__(coordinator, device_id, channel)
        self._description = description
        self._sensor_type = sensor_type
        self._status_key = f"{sensor_type}:{channel}"

        self._attr_unique_id = f"{device_id}_ble_{sensor_type}_{channel}"
        base_name = description.name
        self._attr_name = base_name if channel == 0 else f"{base_name} {channel + 1}"

        if description.device_class:
            self._attr_device_class = description.device_class
        if description.state_class:
            self._attr_state_class = description.state_class
        if description.native_unit_of_measurement:
            self._attr_native_unit_of_measurement = description.native_unit_of_measurement
        if description.entity_category:
            self._attr_entity_category = description.entity_category
        if description.icon:
            self._attr_icon = description.icon
        if description.suggested_display_precision is not None:
            self._attr_suggested_display_precision = description.suggested_display_precision

    @property
    def native_value(self) -> float | int | str | None:
        """Return the numeric reading for this BLE sensor channel."""
        payload = self.device_status.get(self._status_key)
        if not isinstance(payload, dict):
            return None
        return _plausible_reading(
            self._description, payload.get(self._description.value_field)
        )


class BleBatteryPercentSensor(ShellyBaseEntity, SensorEntity):
    """Battery percentage reading from a BLE device's ``devicepower:0``."""

    _attr_name = "Battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Declared even though the reader below hard-codes it: this is the only
    # way an outside caller can ask an entity which status key it consumes,
    # which is how the diagnostics coverage report tells a surfaced part of
    # the payload from an ignored one.
    _status_key = "devicepower:0"

    def __init__(
        self,
        *,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
    ) -> None:
        super().__init__(coordinator, device_id, 0)
        self._attr_unique_id = f"{device_id}_ble_battery_percent"

    @property
    def native_value(self) -> float | int | None:
        dp = self.device_status.get("devicepower:0")
        if not isinstance(dp, dict):
            return None
        battery = dp.get("battery")
        if not isinstance(battery, dict):
            return None
        return battery.get("percent")


class BleBatteryVoltageSensor(ShellyBaseEntity, SensorEntity):
    """Battery voltage reading from a BLE device's ``devicepower:0``."""

    _attr_name = "Battery Voltage"
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 2
    # See BleBatteryPercentSensor: declared so the coverage report can see
    # that this entity is what makes ``devicepower:0`` a surfaced key.
    _status_key = "devicepower:0"

    def __init__(
        self,
        *,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
    ) -> None:
        super().__init__(coordinator, device_id, 0)
        self._attr_unique_id = f"{device_id}_ble_battery_voltage"

    @property
    def native_value(self) -> float | None:
        dp = self.device_status.get("devicepower:0")
        if not isinstance(dp, dict):
            return None
        battery = dp.get("battery")
        if not isinstance(battery, dict):
            return None
        return battery.get("V")


class BleReporterSignalSensor(ShellyBaseEntity, SensorEntity):
    """How well the bridging gateway hears this device (``reporter.rssi``).

    Named after the gateway on purpose. A BLU sensor has no IP link and no
    radio figure of its own; what the cloud carries is the *receiver's* view
    of the beacon. An entity called plain "Signal" sitting next to a battery
    reading would be read as the sensor's own transmitter, and a user acting
    on a bad number would move the wrong device.

    Deliberately not an entry in ``BLE_SENSORS``: that table is keyed by the
    component type of a ``<type>:<channel>`` key and is consumed by a loop
    over exactly those keys, so a ``reporter`` entry could never be reached
    from it. This follows the two battery sensors above instead, which are
    the other readings whose shape the table cannot express.
    """

    _attr_name = "Gateway signal"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # See BleBatteryPercentSensor: declared so the diagnostics coverage
    # report can tell that ``reporter`` is a surfaced key and not a gap.
    _status_key = "reporter"

    def __init__(
        self,
        *,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
    ) -> None:
        super().__init__(coordinator, device_id, 0)
        self._attr_unique_id = f"{device_id}_ble_reporter_rssi"

    @property
    def native_value(self) -> int | float | None:
        """Return the gateway's current signal reading for this device."""
        reporter = self.device_status.get("reporter")
        if not isinstance(reporter, dict):
            return None
        # Same filter the builder gates on, so a link that stops being
        # measurable reads as unknown rather than as a perfect 0 dBm.
        return _usable_rssi(reporter.get("rssi"))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Name the gateway the reading was taken at.

        One gateway relays for many BLU devices, and a device can be picked
        up by a different one after a move or a reboot — so a poor reading
        is only actionable together with the identity of the receiver that
        took it. It is free: the id sits in the same block as the value.
        """
        reporter = self.device_status.get("reporter")
        if not isinstance(reporter, dict):
            return None
        gateway = reporter.get("id")
        if gateway is None:
            return None
        return {"gateway_id": str(gateway)}


class BleFirmwareVersionSensor(ShellyBaseEntity, SensorEntity):
    """The firmware a BLU device runs (``fwversion:0.version``).

    Plain text, no device class: a version is not a measurement and has no
    unit, and HA's update platform would promise an install path this
    integration does not have. Flashing a BLU device stays with the Shelly
    app.

    It exists because a BLU device has nothing else to say about its
    firmware. The ``Firmware update`` flag reads ``sys.available_updates``,
    a block only Wi-Fi devices carry, and the device registry entry built in
    ``ShellyBaseEntity.device_info`` has no software version either. The
    recorded account shows why the number matters: 20 of 24 known versions
    are 1.0.16, while two devices are still on the release candidate
    1.0.9-rc3 — a fact no entity surfaced.

    Created enabled, for the reason the ``Firmware update`` flag gives: it
    is meaningful on every device that reports it, sits in the collapsed
    diagnostics section, and changes only when the firmware does, so it
    costs no recorder churn. Hidden by default, the rc3 devices above would
    have stayed as invisible as they were.
    """

    _attr_name = "Firmware version"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True
    # See BleBatteryPercentSensor: declared so the diagnostics coverage
    # report can tell that ``fwversion:0`` is a surfaced key and not a gap.
    # Unlike ``sys`` on the Firmware update flag, claiming the whole key is
    # honest here — besides ``id`` the block holds nothing but the version.
    _status_key = "fwversion:0"

    def __init__(
        self,
        *,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
    ) -> None:
        super().__init__(coordinator, device_id, 0)
        self._attr_unique_id = f"{device_id}_firmware_version"

    @property
    def native_value(self) -> str | None:
        """Return the firmware version, or ``None`` while none is reported."""
        fwversion = self.device_status.get("fwversion:0")
        if not isinstance(fwversion, dict):
            return None
        # Same filter the builder gated on, so a version that goes blank
        # reads as unknown rather than as an empty string.
        return _usable_version(fwversion.get("version"))
