"""Entity descriptions for Shelly Cloud DIY.

Based on the official Home Assistant Shelly integration patterns.
See: https://github.com/home-assistant/core/blob/dev/homeassistant/components/shelly/sensor.py

Uses aioshelly library for device model definitions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Final

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfApparentPower,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfReactivePower,
    UnitOfTemperature,
)

from aioshelly.const import MODEL_NAMES

# Parts-per-million unit, resolved per Home Assistant version. (#26)
#
# ``CONCENTRATION_PARTS_PER_MILLION`` is deprecated and scheduled for removal in
# Core 2027.8; merely importing it on a recent HA logs a deprecation warning at
# every start, for every user, whether or not they own a gas sensor — the table
# below is built at import time. ``UnitOfRatio`` is the replacement, but it does
# NOT exist on the oldest HA this integration supports (verified: ImportError on
# 2025.1.4), so a straight swap would trade one group of users for another.
#
# Both resolve to the same value, ``"ppm"``, so preferring the new name and
# falling back to the old one is behaviourally identical on every version. The
# order matters: the fallback must only be reached when the new name is absent,
# because the deprecation fires on import, not on use.
try:
    from homeassistant.const import UnitOfRatio

    _PARTS_PER_MILLION: Final = UnitOfRatio.PARTS_PER_MILLION
except ImportError:  # HA older than the rename
    from homeassistant.const import (  # noqa: F401
        CONCENTRATION_PARTS_PER_MILLION as _PARTS_PER_MILLION,
    )


def get_model_name(device_code: str) -> str:
    """Get friendly model name from device code.
    
    Uses MODEL_NAMES from aioshelly library which contains all official
    Shelly device model codes and their friendly names.
    """
    return MODEL_NAMES.get(device_code, device_code)


# ============================================================================
# Sensor Descriptions (Gen1 Block devices)
# ============================================================================
@dataclass(frozen=True, kw_only=True)
class BlockSensorDescription:
    """Describe a Gen1 Block sensor."""
    
    key: str  # Status key path like "emeter|power" or "sensor|concentration"
    name: str | None = None
    native_unit_of_measurement: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    entity_category: EntityCategory | None = None
    icon: str | None = None
    suggested_display_precision: int | None = None
    value_fn: Callable[[Any], Any] | None = None  # Transform value
    available_fn: Callable[[dict], bool] | None = None  # Check availability


def _valve_position(value: Any) -> float | int | None:
    """A Gen1 TRV's opening in percent, or None if it is no position."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value <= 100 else None


# Gen1 Block sensors - based on official HA implementation
BLOCK_SENSORS: Final[dict[tuple[str, str], BlockSensorDescription]] = {
    # Battery
    ("device", "battery"): BlockSensorDescription(
        key="device|battery",
        name="Battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Gen1 Shelly TRV: how far the valve is open (#62)
    ("valve", "pos"): BlockSensorDescription(
        key="valve|pos",
        name="Valve Position",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:pipe-valve",
        value_fn=_valve_position,
    ),
    # Device temperature
    ("device", "deviceTemp"): BlockSensorDescription(
        key="device|deviceTemp",
        name="Device Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
    ),
    # Emeter sensors (Shelly EM, 3EM)
    ("emeter", "power"): BlockSensorDescription(
        key="emeter|power",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("emeter", "voltage"): BlockSensorDescription(
        key="emeter|voltage",
        name="Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("emeter", "current"): BlockSensorDescription(
        key="emeter|current",
        name="Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    ("emeter", "energy"): BlockSensorDescription(
        key="emeter|energy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    ("emeter", "energyReturned"): BlockSensorDescription(
        key="emeter|energyReturned",
        name="Energy Returned",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    ("emeter", "powerFactor"): BlockSensorDescription(
        key="emeter|powerFactor",
        name="Power Factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    ("emeter", "reactive"): BlockSensorDescription(
        key="emeter|reactive",
        name="Reactive Power",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Relay/device power and energy
    ("relay", "power"): BlockSensorDescription(
        key="relay|power",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("relay", "energy"): BlockSensorDescription(
        key="relay|energy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda value: value / 60,  # Convert Watt-minutes to Wh
        suggested_display_precision=2,
    ),
    ("device", "power"): BlockSensorDescription(
        key="device|power",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("device", "energy"): BlockSensorDescription(
        key="device|energy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda value: value / 60,  # Convert Watt-minutes to Wh
        suggested_display_precision=2,
    ),
    # Light power and energy
    ("light", "power"): BlockSensorDescription(
        key="light|power",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("light", "energy"): BlockSensorDescription(
        key="light|energy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda value: value / 60,
        suggested_display_precision=2,
    ),
    # Roller power and energy
    ("roller", "rollerPower"): BlockSensorDescription(
        key="roller|rollerPower",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("roller", "rollerEnergy"): BlockSensorDescription(
        key="roller|rollerEnergy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda value: value / 60,
        suggested_display_precision=2,
    ),
    # Gas sensor (Shelly Gas)
    ("sensor", "concentration"): BlockSensorDescription(
        key="sensor|concentration",
        name="Gas Concentration",
        native_unit_of_measurement=_PARTS_PER_MILLION,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:molecule",
    ),
    ("sensor", "sensorOp"): BlockSensorDescription(
        key="sensor|sensorOp",
        name="Sensor Operation",
        device_class=SensorDeviceClass.ENUM,
        icon="mdi:gas-cylinder",
    ),
    ("sensor", "gas"): BlockSensorDescription(
        key="sensor|gas",
        name="Gas Detected",
        device_class=SensorDeviceClass.ENUM,
        icon="mdi:alarm-light",
    ),
    ("sensor", "selfTest"): BlockSensorDescription(
        key="sensor|selfTest",
        name="Self Test",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Temperature sensors
    ("sensor", "temp"): BlockSensorDescription(
        key="sensor|temp",
        name="Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    ("sensor", "extTemp"): BlockSensorDescription(
        key="sensor|extTemp",
        name="External Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    # Humidity sensor
    ("sensor", "humidity"): BlockSensorDescription(
        key="sensor|humidity",
        name="Humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    # Illuminance sensor
    ("sensor", "luminosity"): BlockSensorDescription(
        key="sensor|luminosity",
        name="Illuminance",
        native_unit_of_measurement="lx",
        device_class=SensorDeviceClass.ILLUMINANCE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Tilt sensor
    ("sensor", "tilt"): BlockSensorDescription(
        key="sensor|tilt",
        name="Tilt",
        native_unit_of_measurement="°",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Valve status
    ("valve", "valve"): BlockSensorDescription(
        key="valve|valve",
        name="Valve Status",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ADC (Shelly UNI)
    ("adc", "adc"): BlockSensorDescription(
        key="adc|adc",
        name="ADC",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    # RSSI
    ("wifi_sta", "rssi"): BlockSensorDescription(
        key="wifi_sta|rssi",
        name="RSSI",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
}


# ============================================================================
# Sensor Descriptions (Gen2/Gen3 RPC devices)
# ============================================================================
@dataclass(frozen=True, kw_only=True)
class RpcSensorDescription:
    """Describe a Gen2/Gen3 RPC sensor."""
    
    key: str  # Component key like "switch", "em", "temperature"
    sub_key: str  # Status sub-key like "apower", "voltage", "tC"
    name: str | None = None
    native_unit_of_measurement: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    entity_category: EntityCategory | None = None
    icon: str | None = None
    suggested_display_precision: int | None = None
    value_fn: Callable[[Any], Any] | None = None
    # Only for readings whose state or unit is translated (``strings.json``,
    # ``entity.sensor.<translation_key>``). The entity name stays ``name``.
    translation_key: str | None = None
    # The closed value set of a ``SensorDeviceClass.ENUM`` reading.
    options: list[str] | None = None


# Shelly's documented ``illumination`` levels (Illuminance component, Gen2+
# API docs), the same three the native integration lists. A value outside
# them is no reading: an ENUM sensor must not be handed a state it does not
# declare.
ILLUMINATION_LEVELS: Final[list[str]] = ["dark", "twilight", "bright"]


def _illumination_level(value: Any) -> str | None:
    """The documented level, or None for null and anything undocumented."""
    return value if value in ILLUMINATION_LEVELS else None


# Gen2/Gen3 RPC sensors - based on official HA implementation
RPC_SENSORS: Final[dict[str, RpcSensorDescription]] = {
    # Switch power/energy/voltage/current
    "switch_power": RpcSensorDescription(
        key="switch",
        sub_key="apower",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "switch_voltage": RpcSensorDescription(
        key="switch",
        sub_key="voltage",
        name="Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "switch_current": RpcSensorDescription(
        key="switch",
        sub_key="current",
        name="Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "switch_energy": RpcSensorDescription(
        key="switch",
        sub_key="aenergy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda status: status.get("total"),
        suggested_display_precision=2,
    ),
    "switch_temperature": RpcSensorDescription(
        key="switch",
        sub_key="temperature",
        name="Device Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda status: status.get("tC"),
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
    ),
    # Temperature sensor
    "temperature": RpcSensorDescription(
        key="temperature",
        sub_key="tC",
        name="Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    # Voltmeter — analog voltage input on the Shelly Plus Uni and the
    # Plus/Pro Add-on. Reported as a ``voltmeter:<id>`` component whose
    # ``voltage`` field carries the measured potential in volts.
    "voltmeter": RpcSensorDescription(
        key="voltmeter",
        sub_key="voltage",
        name="Voltmeter",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    # Pulse counter — an input configured in COUNT mode (e.g. the Shelly Plus
    # Uni COUNT IN terminal) reports its cumulative pulse total under
    # ``input:<id>.counts.total`` and the current pulse rate under
    # ``input:<id>.freq``. State class TOTAL (not TOTAL_INCREASING) because the
    # counter can be reset on the device.
    "input_counter": RpcSensorDescription(
        key="input",
        sub_key="counts",
        name="Pulse Counter",
        native_unit_of_measurement="pulse",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda status: status.get("total"),
    ),
    "input_frequency": RpcSensorDescription(
        key="input",
        sub_key="freq",
        name="Pulse Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    # Humidity sensor
    "humidity": RpcSensorDescription(
        key="humidity",
        sub_key="rh",
        name="Humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    # Illuminance — ``illuminance:<id>.lux`` and ``.illumination`` (#74).
    # Both as in the native integration (``illuminance`` /
    # ``illuminance_illumination``). The Shelly Presence Gen4 in #74 reported
    # only the level, no ``lux``; the lux reading is wired from the docs and
    # the native integration and only built where the field is present.
    "illuminance": RpcSensorDescription(
        key="illuminance",
        sub_key="lux",
        name="Illuminance",
        native_unit_of_measurement="lx",
        device_class=SensorDeviceClass.ILLUMINANCE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "illuminance_illumination": RpcSensorDescription(
        key="illuminance",
        sub_key="illumination",
        name="Illuminance level",
        device_class=SensorDeviceClass.ENUM,
        translation_key="illuminance_level",
        options=ILLUMINATION_LEVELS,
        value_fn=_illumination_level,
    ),
    # Shelly Presence Gen4 — objects the radar tracks inside one zone,
    # ``presencezone:<id>.num_objects`` (#74). The unit "objects" is a
    # translated one, as in the native integration (``detected_objects``).
    "presencezone_num_objects": RpcSensorDescription(
        key="presencezone",
        sub_key="num_objects",
        name="Detected objects",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:account-multiple",
        translation_key="detected_objects",
    ),
    # Battery
    "battery": RpcSensorDescription(
        key="devicepower",
        sub_key="battery",
        name="Battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda status: status.get("percent"),
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # RSSI
    "rssi": RpcSensorDescription(
        key="wifi",
        sub_key="rssi",
        name="RSSI",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ------------------------------------------------------------------
    # Shelly BLU TRV, seen through a BLU Gateway Gen3 (``blutrv:<id>``).
    # The valve is a BLE device with no cloud presence of its own; the
    # gateway carries its whole state flat in the component, so battery and
    # signal are read straight off it rather than from the ``devicepower``
    # and ``wifi`` blocks, which belong to the gateway. (#48)
    # ------------------------------------------------------------------
    "blutrv_battery": RpcSensorDescription(
        key="blutrv",
        sub_key="battery",
        name="Battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "blutrv_rssi": RpcSensorDescription(
        key="blutrv",
        sub_key="rssi",
        name="Signal Strength",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ------------------------------------------------------------------
    # Energy Meter — 3-phase measurement (Shelly Pro 3EM ``em:<id>``).
    # Every phase shares component index 0, so each measurement needs its
    # own description with a distinct name to disambiguate the entities.
    # ------------------------------------------------------------------
    "em_a_act_power": RpcSensorDescription(
        key="em",
        sub_key="a_act_power",
        name="Phase A Active Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_a_aprt_power": RpcSensorDescription(
        key="em",
        sub_key="a_aprt_power",
        name="Phase A Apparent Power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_a_current": RpcSensorDescription(
        key="em",
        sub_key="a_current",
        name="Phase A Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em_a_voltage": RpcSensorDescription(
        key="em",
        sub_key="a_voltage",
        name="Phase A Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_a_freq": RpcSensorDescription(
        key="em",
        sub_key="a_freq",
        name="Phase A Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_a_pf": RpcSensorDescription(
        key="em",
        sub_key="a_pf",
        name="Phase A Power Factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em_b_act_power": RpcSensorDescription(
        key="em",
        sub_key="b_act_power",
        name="Phase B Active Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_b_aprt_power": RpcSensorDescription(
        key="em",
        sub_key="b_aprt_power",
        name="Phase B Apparent Power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_b_current": RpcSensorDescription(
        key="em",
        sub_key="b_current",
        name="Phase B Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em_b_voltage": RpcSensorDescription(
        key="em",
        sub_key="b_voltage",
        name="Phase B Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_b_freq": RpcSensorDescription(
        key="em",
        sub_key="b_freq",
        name="Phase B Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_b_pf": RpcSensorDescription(
        key="em",
        sub_key="b_pf",
        name="Phase B Power Factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em_c_act_power": RpcSensorDescription(
        key="em",
        sub_key="c_act_power",
        name="Phase C Active Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_c_aprt_power": RpcSensorDescription(
        key="em",
        sub_key="c_aprt_power",
        name="Phase C Apparent Power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_c_current": RpcSensorDescription(
        key="em",
        sub_key="c_current",
        name="Phase C Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em_c_voltage": RpcSensorDescription(
        key="em",
        sub_key="c_voltage",
        name="Phase C Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_c_freq": RpcSensorDescription(
        key="em",
        sub_key="c_freq",
        name="Phase C Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_c_pf": RpcSensorDescription(
        key="em",
        sub_key="c_pf",
        name="Phase C Power Factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em_total_act_power": RpcSensorDescription(
        key="em",
        sub_key="total_act_power",
        name="Total Active Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_total_aprt_power": RpcSensorDescription(
        key="em",
        sub_key="total_aprt_power",
        name="Total Apparent Power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em_total_current": RpcSensorDescription(
        key="em",
        sub_key="total_current",
        name="Total Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    # ------------------------------------------------------------------
    # Energy Meter — cumulative energy counters (``emdata:<id>``).
    # Values are already in watt-hours; do not scale.
    # ------------------------------------------------------------------
    "emdata_a_total_act_energy": RpcSensorDescription(
        key="emdata",
        sub_key="a_total_act_energy",
        name="Phase A Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_a_total_act_ret_energy": RpcSensorDescription(
        key="emdata",
        sub_key="a_total_act_ret_energy",
        name="Phase A Returned Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_b_total_act_energy": RpcSensorDescription(
        key="emdata",
        sub_key="b_total_act_energy",
        name="Phase B Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_b_total_act_ret_energy": RpcSensorDescription(
        key="emdata",
        sub_key="b_total_act_ret_energy",
        name="Phase B Returned Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_c_total_act_energy": RpcSensorDescription(
        key="emdata",
        sub_key="c_total_act_energy",
        name="Phase C Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_c_total_act_ret_energy": RpcSensorDescription(
        key="emdata",
        sub_key="c_total_act_ret_energy",
        name="Phase C Returned Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_total_act": RpcSensorDescription(
        key="emdata",
        sub_key="total_act",
        name="Total Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "emdata_total_act_ret": RpcSensorDescription(
        key="emdata",
        sub_key="total_act_ret",
        name="Total Returned Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    # ------------------------------------------------------------------
    # Energy Meter — single-phase channels (``em1:<id>`` measurement,
    # ``em1data:<id>`` counters). Used by the 2-channel meters such as the
    # Shelly Pro EM-50, which report per-channel values instead of the
    # phase-prefixed fields of the 3-phase ``em`` component. Each channel is
    # its own component index, so one description per field suffices —
    # ``RpcSensor`` appends the channel number to the name for index > 0.
    # ------------------------------------------------------------------
    "em1_act_power": RpcSensorDescription(
        key="em1",
        sub_key="act_power",
        name="Active Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em1_aprt_power": RpcSensorDescription(
        key="em1",
        sub_key="aprt_power",
        name="Apparent Power",
        native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
        device_class=SensorDeviceClass.APPARENT_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em1_current": RpcSensorDescription(
        key="em1",
        sub_key="current",
        name="Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em1_voltage": RpcSensorDescription(
        key="em1",
        sub_key="voltage",
        name="Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em1_freq": RpcSensorDescription(
        key="em1",
        sub_key="freq",
        name="Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "em1_pf": RpcSensorDescription(
        key="em1",
        sub_key="pf",
        name="Power Factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "em1data_total_act_energy": RpcSensorDescription(
        key="em1data",
        sub_key="total_act_energy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    "em1data_total_act_ret_energy": RpcSensorDescription(
        key="em1data",
        sub_key="total_act_ret_energy",
        name="Returned Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
    # ------------------------------------------------------------------
    # Power meter — ``pm1:<id>``, used by the dedicated meters (Shelly PM
    # Mini Gen3) and by metered channels of some Gen3 devices.
    #
    # Field names differ from the energy-meter components and are taken from
    # the native HA Shelly integration (``sensor.py``, ``*_pm1``): power is
    # ``apower`` (not ``act_power``), and the two energy counters are
    # *nested* dicts — ``aenergy.total`` / ``ret_aenergy.total`` — rather
    # than flat values, hence the ``value_fn``. There is no ``pm1data``
    # component; the totals live inside ``pm1`` itself.
    # ------------------------------------------------------------------
    "pm1_apower": RpcSensorDescription(
        key="pm1",
        sub_key="apower",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "pm1_voltage": RpcSensorDescription(
        key="pm1",
        sub_key="voltage",
        name="Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "pm1_current": RpcSensorDescription(
        key="pm1",
        sub_key="current",
        name="Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "pm1_freq": RpcSensorDescription(
        key="pm1",
        sub_key="freq",
        name="Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "pm1_aenergy": RpcSensorDescription(
        key="pm1",
        sub_key="aenergy",
        name="Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda value: value.get("total") if isinstance(value, dict) else None,
    ),
    "pm1_ret_aenergy": RpcSensorDescription(
        key="pm1",
        sub_key="ret_aenergy",
        name="Returned Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda value: value.get("total") if isinstance(value, dict) else None,
    ),
}


# ============================================================================
# Binary Sensor Descriptions
# ============================================================================
@dataclass(frozen=True, kw_only=True)
class BlockBinarySensorDescription:
    """Describe a Gen1 Block binary sensor."""
    
    key: str
    name: str | None = None
    device_class: BinarySensorDeviceClass | None = None
    entity_category: EntityCategory | None = None
    icon: str | None = None
    value_fn: Callable[[Any], bool] | None = None


BLOCK_BINARY_SENSORS: Final[dict[str, BlockBinarySensorDescription]] = {
    # Input
    "input": BlockBinarySensorDescription(
        key="input",
        name="Input",
        device_class=BinarySensorDeviceClass.POWER,
    ),
    # Motion
    "motion": BlockBinarySensorDescription(
        key="motion",
        name="Motion",
        device_class=BinarySensorDeviceClass.MOTION,
    ),
    # Door/Window
    "sensor_state": BlockBinarySensorDescription(
        key="sensor|state",
        name="Door",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda value: value == "open",
    ),
    # Gen1 Shelly TRV: the valve's own open-window detection (#62)
    "window_open": BlockBinarySensorDescription(
        key="thermostat|window_open",
        name="Window",
        device_class=BinarySensorDeviceClass.WINDOW,
    ),
    # Flood
    "flood": BlockBinarySensorDescription(
        key="flood",
        name="Flood",
        device_class=BinarySensorDeviceClass.MOISTURE,
    ),
    # Smoke
    "smoke": BlockBinarySensorDescription(
        key="smoke",
        name="Smoke",
        device_class=BinarySensorDeviceClass.SMOKE,
    ),
    # Gas alarm (binary version)
    "gas_alarm": BlockBinarySensorDescription(
        key="gas_sensor|alarm_state",
        name="Gas Alarm",
        device_class=BinarySensorDeviceClass.GAS,
        value_fn=lambda value: value not in ("none", "unknown"),
        icon="mdi:alarm-light",
    ),
    # Overtemperature
    "overtemperature": BlockBinarySensorDescription(
        key="overtemperature",
        name="Overtemperature",
        device_class=BinarySensorDeviceClass.HEAT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Overpower
    "overpower": BlockBinarySensorDescription(
        key="overpower",
        name="Overpower",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Vibration
    "vibration": BlockBinarySensorDescription(
        key="vibration",
        name="Vibration",
        device_class=BinarySensorDeviceClass.VIBRATION,
    ),
}


@dataclass(frozen=True, kw_only=True)
class RpcBinarySensorDescription:
    """Describe a Gen2/Gen3 RPC binary sensor."""
    
    key: str
    sub_key: str
    name: str | None = None
    device_class: BinarySensorDeviceClass | None = None
    entity_category: EntityCategory | None = None
    entity_registry_enabled_default: bool = True


RPC_BINARY_SENSORS: Final[dict[str, RpcBinarySensorDescription]] = {
    "input": RpcBinarySensorDescription(
        key="input",
        sub_key="state",
        name="Input",
        device_class=BinarySensorDeviceClass.POWER,
    ),
    "flood": RpcBinarySensorDescription(
        key="flood",
        sub_key="alarm",
        name="Flood",
        device_class=BinarySensorDeviceClass.MOISTURE,
    ),
    # Smoke alarm on Gen2+ hardware (Shelly Plus Smoke and friends), which
    # reports its detection as an RPC component rather than a Gen1 status flag.
    # The Gen1 spelling lives in BLOCK_BINARY_SENSORS above under the same
    # name; both exist because both generations exist. Modelled on the native
    # integration, which uses the identical key/sub_key pair. (#47)
    "smoke": RpcBinarySensorDescription(
        key="smoke",
        sub_key="alarm",
        name="Smoke",
        device_class=BinarySensorDeviceClass.SMOKE,
    ),
    # Disabled by default, matching HA core's native Shelly integration. On a
    # deep-sleep device this flag is a boot-timing artifact rather than a state:
    # the cached snapshot is captured seconds after wake, before the cloud
    # session is established, so it reads false forever while the device is
    # demonstrably reaching the cloud. (#13)
    "cloud": RpcBinarySensorDescription(
        key="cloud",
        sub_key="connected",
        name="Cloud",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # Shelly Presence Gen4 — whether anyone is in the zone,
    # ``presencezone:<id>.value`` (#74). Same key, field and device class as
    # the native integration's ``presencezone_state``.
    "presencezone": RpcBinarySensorDescription(
        key="presencezone",
        sub_key="value",
        name="Occupancy",
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    ),
}


# ============================================================================
# BLE / Gateway-bridged sensors
# ============================================================================
# Devices with ``_dev_info.gen == "GBLE"`` are reported to the Shelly Cloud
# via a Shelly BLU Gateway. Examples: Shelly BLU H&T (SBHT-*), SBWS-90CM
# weather station (bridged ECOWITT WS90), Shelly BLU Button, Shelly BLU
# Motion. The /device/all_status response gives each sensor its own
# top-level key shaped ``<type>:<channel>`` with a small payload that
# carries a single reading.
#
# The mapping below is keyed by the sensor type (the part before the
# colon) and yields:
#   - ``value_field``: which dict field holds the numeric reading
#   - the usual HA metadata (name, unit, device_class, state_class)
# Keep this list lean — only add entries we have actually seen in the
# wild so we do not invent entities that will always be ``None``.


@dataclass(frozen=True, kw_only=True)
class BleSensorDescription:
    """Describe a BLE / gateway-bridged sensor key (``<type>:<channel>``)."""

    name: str
    value_field: str  # Which sub-key of the payload carries the reading
    native_unit_of_measurement: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    entity_category: EntityCategory | None = None
    icon: str | None = None
    suggested_display_precision: int | None = None


# Sensor types that map cleanly to a single HA sensor entity.
BLE_SENSORS: Final[dict[str, BleSensorDescription]] = {
    "temperature": BleSensorDescription(
        name="Temperature",
        value_field="tC",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "humidity": BleSensorDescription(
        name="Humidity",
        value_field="rh",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    "pressure": BleSensorDescription(
        name="Pressure",
        value_field="value",
        native_unit_of_measurement="hPa",
        device_class=SensorDeviceClass.ATMOSPHERIC_PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "dewpoint": BleSensorDescription(
        name="Dew Point",
        value_field="value",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "UV": BleSensorDescription(
        name="UV Index",
        value_field="value",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:sun-wireless-outline",
        suggested_display_precision=1,
    ),
    "illuminance": BleSensorDescription(
        name="Illuminance",
        value_field="lux",
        native_unit_of_measurement="lx",
        device_class=SensorDeviceClass.ILLUMINANCE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "precipitation": BleSensorDescription(
        name="Precipitation",
        value_field="value",
        native_unit_of_measurement="mm",
        device_class=SensorDeviceClass.PRECIPITATION,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "speed": BleSensorDescription(
        name="Wind Speed",
        value_field="value",
        native_unit_of_measurement="m/s",
        device_class=SensorDeviceClass.WIND_SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    "direction": BleSensorDescription(
        name="Wind Direction",
        value_field="value",
        native_unit_of_measurement="°",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:compass-outline",
    ),
    # Shelly BLU Door/Window (SBDW-002C), bridged via a BLU gateway. Reports a
    # ``tilt:0`` key with an ``angle`` field (opening angle in degrees). HA has
    # no device_class for a raw angle, so we mirror the native Shelly Gen1
    # tilt sensor: degrees + MEASUREMENT, no device_class. (Its ``window:0``
    # open/closed contact is a binary sensor; battery is covered above.)
    "tilt": BleSensorDescription(
        name="Tilt",
        value_field="angle",
        native_unit_of_measurement="°",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:angle-acute",
    ),
}


# BLE devicepower:0 carries a nested battery object — treated specially in
# sensor.py because its shape ``{"battery": {"V": 5.3, "percent": 100}}``
# does not match the generic ``value_field`` pattern above.


@dataclass(frozen=True, kw_only=True)
class BleBinarySensorDescription:
    """Describe a BLE / gateway-bridged binary sensor key."""

    name: str
    value_field: str
    device_class: BinarySensorDeviceClass | None = None


BLE_BINARY_SENSORS: Final[dict[str, BleBinarySensorDescription]] = {
    "moisture_alarm": BleBinarySensorDescription(
        name="Moisture Alarm",
        value_field="value",
        device_class=BinarySensorDeviceClass.MOISTURE,
    ),
    # Shelly BLU Motion (SBMO-003Z), bridged via a BLU gateway. Reports a
    # ``motion:0`` key with a boolean ``motion`` field. (Its illuminance
    # and battery readings are already covered by BLE_SENSORS.)
    "motion": BleBinarySensorDescription(
        name="Motion",
        value_field="motion",
        device_class=BinarySensorDeviceClass.MOTION,
    ),
    # Shelly BLU Door/Window (SBDW-002C), bridged via a BLU gateway. Reports a
    # ``window:0`` key with an ``open`` field (true = open). We mirror the
    # native Shelly Door/Window device_class (OPENING). ``is_on`` already
    # coerces bool or numeric, so a 0/1 payload is handled too.
    "window": BleBinarySensorDescription(
        name="Door/Window",
        value_field="open",
        device_class=BinarySensorDeviceClass.OPENING,
    ),
}
