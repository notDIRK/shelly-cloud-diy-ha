"""Light platform for Shelly Cloud DIY."""
from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    COLOR_LIGHT_KEY_RE,
    COLOR_LIGHT_MAX_KELVIN,
    COLOR_LIGHT_MIN_KELVIN,
    DOMAIN,
    SIGNAL_DEVICE_REMOVED,
)
from .coordinator import ShellyCloudCoordinator, SIGNAL_NEW_DEVICE
from .entities.base import ShellyBaseEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Shelly Cloud DIY lights."""
    coordinator: ShellyCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    created_entities: set[str] = set()

    def create_lights(device_id: str) -> list[LightEntity]:
        """Create light entities for a device."""
        entities: list[LightEntity] = []
        if not coordinator.is_enabled(device_id):
            return entities
        device_data = coordinator.devices.get(device_id, {})
        status = device_data.get("status", {})

        if not status:
            return entities

        # Gen1: lights array
        for idx, _ in enumerate(status.get("lights", [])):
            unique_id = f"{device_id}_light_{idx}"
            if unique_id not in created_entities:
                created_entities.add(unique_id)
                entities.append(ShellyLight(
                    coordinator, device_id, idx, f"lights.{idx}", is_gen2=False
                ))

        # Gen2: light:N pattern
        for key in status:
            if match := re.match(r"light:(\d+)", key):
                idx = int(match.group(1))
                unique_id = f"{device_id}_light_{idx}"
                if unique_id not in created_entities:
                    created_entities.add(unique_id)
                    entities.append(ShellyLight(
                        coordinator, device_id, idx, key, is_gen2=True
                    ))

        # Gen2+ colour lights: rgb:N / rgbw:N / cct:N / rgbcct:N (#66). Own
        # unique ids (``<device>_<kind>_<N>``), so they can never collide with
        # the ``<device>_light_<N>`` ids above. Only a dict payload counts, as
        # for every other component: without one there is nothing to read.
        #
        # On a device with more than one light component of any kind, the
        # colour lights carry their kind in the name ("RGB light", "CCT
        # light") so they cannot share a name with each other or with a
        # plain ``light:N``. A device with one light — the bulb — keeps
        # plain "Light". The plain ``light:N`` names above never change.
        light_components = sum(
            1
            for key, value in status.items()
            if re.match(r"light:\d+$", key)
            or (COLOR_LIGHT_KEY_RE.match(key) and isinstance(value, dict))
        )
        for key, value in status.items():
            if (match := COLOR_LIGHT_KEY_RE.match(key)) and isinstance(value, dict):
                unique_id = f"{device_id}_{match.group(1)}_{match.group(2)}"
                if unique_id not in created_entities:
                    created_entities.add(unique_id)
                    entities.append(ShellyColorLight(
                        coordinator, device_id, key,
                        name_with_kind=light_components > 1,
                    ))

        if entities:
            _LOGGER.info("Created %d lights for %s", len(entities), device_id)

        return entities

    @callback
    def async_add_device(device_id: str) -> None:
        """Add entities for newly discovered device."""
        entities = create_lights(device_id)
        if entities:
            async_add_entities(entities)

    @callback
    def async_forget_device(device_id: str) -> None:
        """Forget a deleted device so a later rediscovery rebuilds it."""
        for k in [k for k in created_entities if k.startswith(device_id)]:
            created_entities.discard(k)

    # Add existing devices
    entities: list[LightEntity] = []
    for device_id in list(coordinator.devices.keys()):
        entities.extend(create_lights(device_id))

    if entities:
        async_add_entities(entities)

    # Listen for new devices
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_DEVICE, async_add_device)
    )
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_DEVICE_REMOVED, async_forget_device)
    )


class ShellyLight(ShellyBaseEntity, LightEntity):
    """Shelly light entity."""

    def __init__(
        self,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        channel: int,
        key: str,
        is_gen2: bool,
    ) -> None:
        """Initialize the light."""
        super().__init__(coordinator, device_id, channel)
        self._key = key
        self._is_gen2 = is_gen2
        self._attr_unique_id = f"{device_id}_light_{channel}"
        self._attr_name = "Light" if channel == 0 else f"Light {channel + 1}"
        # An RGBW2 (Gen1) in color mode is a true RGBW fixture: red/green/blue/
        # white channels plus `gain` as the master brightness. Expose full
        # colour control for it. Every other light (Gen2 channels, RGBW2 white
        # mode) stays brightness-only. This mirrors the native HA Shelly
        # integration's RGBW handling. (#6)
        if not is_gen2 and self._component().get("mode") == "color":
            self._attr_color_mode = ColorMode.RGBW
            self._attr_supported_color_modes = {ColorMode.RGBW}
        else:
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def _component(self) -> dict[str, Any]:
        """Return this channel's raw status component (Gen1 or Gen2)."""
        status = self.device_status
        if self._is_gen2:
            return status.get(self._key, {})
        lights = status.get("lights", [])
        if len(lights) > self._channel:
            return lights[self._channel]
        return {}

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        component = self._apply_optimistic(self._component())
        if not component:
            return None
        key = "output" if self._is_gen2 else "ison"
        return component.get(key, False)

    @property
    def brightness(self) -> int | None:
        """Return brightness level (0-255)."""
        component = self._apply_optimistic(self._component())
        if not component:
            return None
        if component.get("mode") == "color":
            # RGBW2 color mode has no `brightness` field. `gain` (0-100) is the
            # master dimmer for ALL channels including the white LED (Shelly
            # Gen1 API: "gain — Gain for all channels, applies in mode=color").
            # The per-channel `white`/RGB values only set the mix/base level,
            # not the perceived brightness — so the visible level is always
            # `gain`, whether the channel is lit by RGB or the white LED. (#6)
            return int(component.get("gain", 0) * 255 / 100)
        return int(component.get("brightness", 0) * 255 / 100)

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the (red, green, blue, white) colour of an RGBW2 channel."""
        if self._attr_color_mode != ColorMode.RGBW:
            return None
        component = self._apply_optimistic(self._component())
        if not component:
            return None
        return (
            int(component.get("red", 0)),
            int(component.get("green", 0)),
            int(component.get("blue", 0)),
            int(component.get("white", 0)),
        )

    def _brightness_fields(self, brightness: int) -> dict[str, Any]:
        """Map an HA brightness (0-255) to the Shelly field(s) that carry it.

        RGBW2 color mode dims via `gain` (0-100), the master multiplier over
        ALL channels including the white LED (Shelly Gen1 API: "gain — Gain for
        all channels, applies in mode=color"). Writing the per-channel `white`
        level does NOT dim the output, so brightness always maps to `gain` in
        color mode. White / Gen2 channels use plain `brightness` (0-100). (#6)
        """
        component = self._component()
        if component.get("mode") == "color":
            # Floor at 1: gain 0 reads as off, and a brightness command here
            # always means "on at some level", never off.
            return {"gain": max(1, int(brightness * 100 / 255))}
        return {"brightness": int(brightness * 100 / 255)}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        rgbw = kwargs.get(ATTR_RGBW_COLOR)
        response = await self._send_light_command(
            on=True, brightness=brightness, rgbw=rgbw,
        )
        if not self._is_command_ok(response):
            return
        self._update_local_state(True, brightness=brightness, rgbw=rgbw)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        response = await self._send_light_command(on=False)
        if not self._is_command_ok(response):
            return
        self._update_local_state(False)

    async def _send_light_command(
        self,
        on: bool,
        brightness: int | None = None,
        rgbw: tuple[int, int, int, int] | None = None,
    ) -> dict:
        """Send the appropriate command for Gen1 or Gen2 light.

        NOTE: When using Shelly Cloud Integrator API, even Gen2 devices
        use CommandRequest (cmd: "light") format, not JrpcRequest.
        """
        # Build a single action dict. The coordinator's _light_kwargs()
        # maps {"on": ...} -> turn and passes the colour/brightness field(s)
        # through; there is no separate `params` argument. Brightness picks
        # the right field (gain / brightness) from the channel state, and an
        # RGBW2 colour is sent as red/green/blue/white. (#6)
        action: dict[str, Any] = {"on": on}
        if rgbw is not None:
            red, green, blue, white = rgbw
            action.update(
                {"red": red, "green": green, "blue": blue, "white": white}
            )
        if brightness is not None:
            action.update(self._brightness_fields(brightness))
        return await self.coordinator.send_command(
            device_id=self._device_id,
            cmd="light",
            channel=self._channel,
            action=action,
        )

    @staticmethod
    def _is_command_ok(response: dict) -> bool:
        """Check a response ``send_command`` returned, i.e. Shelly accepted.

        ``send_command`` raises for every failed command, so this only looks
        for a refusal inside an accepted answer (a JRPC ``error`` or
        ``isok: false`` in ``data``); the caller writes its optimistic state
        only when this returns True.
        """
        # Check for JRPC error response (Gen2/Gen3)
        jrpc_response = response.get("response", {})
        if "error" in jrpc_response:
            error = jrpc_response.get("error")
            if error == "UNAUTHORIZED":
                _LOGGER.error(
                    "Light command UNAUTHORIZED - check logs for access "
                    "diagnostics. You may need to grant control "
                    "permissions at "
                    "https://my.shelly.cloud/integrator.html"
                )
            else:
                _LOGGER.error("Light JRPC error: %s", error)
            return False

        # Check for CommandResponse (Gen1)
        data = response.get("data", {})
        if isinstance(data, dict) and "isok" in data:
            if not data["isok"]:
                _LOGGER.error("Light command rejected: %s", data.get("res"))
                return False

        return True

    def _update_local_state(
        self,
        is_on: bool,
        brightness: int | None = None,
        rgbw: tuple[int, int, int, int] | None = None,
    ) -> None:
        """Record the commanded state optimistically until the cloud confirms."""
        key = "output" if self._is_gen2 else "ison"
        values: dict[str, Any] = {key: is_on}
        if rgbw is not None:
            red, green, blue, white = rgbw
            values.update(
                {"red": red, "green": green, "blue": blue, "white": white}
            )
        if brightness is not None:
            # Same field mapping the command used, so the optimistic overlay
            # and the brightness/colour readers agree on gain/brightness. (#6)
            values.update(self._brightness_fields(brightness))
        self._set_optimistic(values)


def _percent_to_brightness(value: Any) -> int | None:
    """Shelly's 0..100 % brightness as Home Assistant's 0..255, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(255 * min(max(value, 0), 100) / 100)


def _brightness_to_percent(value: int) -> int:
    """Home Assistant's 0..255 as Shelly's 1..100 %.

    Floored at 1: a turn-on that carries a brightness always means "on at
    some level", and 0 % would read as off.
    """
    return min(100, max(1, round(value * 100 / 255)))


class ShellyColorLight(ShellyBaseEntity, LightEntity):
    """A Gen2+ colour light component: ``rgb``, ``rgbw``, ``cct`` or ``rgbcct``.

    Built for the Shelly Multicolor Bulb Gen3 (#66), whose one light output is
    ``rgbcct:0``. The other three kinds share the reader and the command
    builder, because their status is the same shape minus fields.

    **State** is read as the Gen2+ API documents the component status, and
    mapped as Home Assistant's own Shelly integration maps it
    (``homeassistant/components/shelly/light.py``, ``RpcShellyLightBase`` and
    its RGB/RGBW/CCT/RGBCCT subclasses): ``output`` is on/off, ``brightness``
    is a percentage, ``rgb`` is ``[r, g, b]``, ``white`` (RGBW) 0..255, ``ct``
    Kelvin, and an ``rgbcct`` component reports ``mode`` ``rgb`` or ``cct`` —
    only the fields of the current mode are valid.

    **Commands** go to the documented Cloud Control API v2 ``set/light``
    endpoint, which works without the opt-in cloud relay. Its parameters are
    split by mode, per the docs: ``mode: white`` with ``temperature`` and
    ``brightness``; ``mode: color`` with ``red``/``green``/``blue``
    (+ ``white`` on RGBW) and ``gain`` as the brightness. ``mode`` is sent
    only to ``rgbcct``, the one kind that has two. How the cloud maps this
    onto a Gen3 component is not documented and not yet confirmed on a real
    bulb — so a refusal is raised, not logged.

    **Addressing is by channel only.** ``set/light`` takes ``id`` (the
    device) and ``channel``, nothing that names the component kind. On a
    device with one light component that is unambiguous. On a device with
    several light components of different kinds sharing an index (e.g. a
    ``light:0`` beside an ``rgb:0``) the docs do not say which one channel 0
    reaches — unverified, and no documented device is known to do this.

    **State after a command** is written optimistically once Shelly accepted
    it (any 2xx), as the existing lights do, and a refresh is asked for
    after two seconds. The overlay holds until the poll confirms it or the
    grace window of the base class runs out; a command the cloud accepted
    and the bulb ignored therefore snaps back at the first poll after that.
    """

    #: Kind label used in the name on devices with several light components.
    _KIND_LABEL = {"rgb": "RGB", "rgbw": "RGBW", "cct": "CCT", "rgbcct": "RGBCCT"}

    def __init__(
        self,
        coordinator: ShellyCloudCoordinator,
        device_id: str,
        component_key: str,
        *,
        name_with_kind: bool = False,
    ) -> None:
        """Initialise the light for one colour component key."""
        match = COLOR_LIGHT_KEY_RE.match(component_key)
        if match is None:
            raise ValueError(f"{component_key} is not a colour light component")
        kind, index = match.group(1), int(match.group(2))
        super().__init__(coordinator, device_id, index)
        self._kind = kind
        # Named ``_component_key`` because the diagnostics coverage report
        # reads that attribute to tell which status key an entity covers.
        self._component_key = component_key
        self._attr_unique_id = f"{device_id}_{kind}_{index}"
        base = f"{self._KIND_LABEL[kind]} light" if name_with_kind else "Light"
        self._attr_name = base if index == 0 else f"{base} {index + 1}"
        self._attr_min_color_temp_kelvin = COLOR_LIGHT_MIN_KELVIN
        self._attr_max_color_temp_kelvin = COLOR_LIGHT_MAX_KELVIN
        self._attr_supported_color_modes = {
            "rgb": {ColorMode.RGB},
            "rgbw": {ColorMode.RGBW},
            "cct": {ColorMode.COLOR_TEMP},
            "rgbcct": {ColorMode.RGB, ColorMode.COLOR_TEMP},
        }[kind]

    def _component(self) -> dict[str, Any]:
        """This component's status, with any pending optimistic overlay."""
        component = self.device_status.get(self._component_key)
        return self._apply_optimistic(
            component if isinstance(component, dict) else {}
        )

    @staticmethod
    def _expected_status(command: dict[str, Any]) -> dict[str, Any]:
        """The status fields an accepted ``set/light`` command should produce.

        The inverse of :meth:`_turn_on_command`, in the component's own field
        names, so the overlay sits on the dict the readers already read.
        """
        expected: dict[str, Any] = {"output": command["on"]}
        for field in ("gain", "brightness"):
            if field in command:
                expected["brightness"] = command[field]
        if "red" in command:
            expected["rgb"] = [command["red"], command["green"], command["blue"]]
        if "white" in command:
            expected["white"] = command["white"]
        if "temperature" in command:
            expected["ct"] = command["temperature"]
        if "mode" in command:
            expected["mode"] = "cct" if command["mode"] == "white" else "rgb"
        return expected

    async def _send(self, command: dict[str, Any]) -> None:
        """Send, and on acceptance show the expected state until confirmed.

        ``async_set_light`` raises on every refusal, so reaching the overlay
        means Shelly answered 2xx.
        """
        await self.coordinator.async_set_light(
            self._device_id, self._channel, command
        )
        self._set_optimistic(self._expected_status(command))

    def _in_white_mode(self) -> bool:
        """Whether the light is currently showing its white (CCT) channel."""
        if self._kind == "cct":
            return True
        return self._kind == "rgbcct" and self._component().get("mode") == "cct"

    @property
    def color_mode(self) -> ColorMode:
        """The mode the bulb reports; an ``rgbcct`` without one reads as RGB.

        RGB as the fallback is the native integration's choice too, and the
        safe one: the docs say the ``rgb`` fields are the valid ones unless
        ``mode`` says ``cct``.
        """
        if self._kind == "rgbw":
            return ColorMode.RGBW
        if self._kind == "rgb":
            return ColorMode.RGB
        return ColorMode.COLOR_TEMP if self._in_white_mode() else ColorMode.RGB

    @property
    def is_on(self) -> bool | None:
        """``output`` as the poll last saw it; unknown if it is missing."""
        output = self._component().get("output")
        return None if output is None else bool(output)

    @property
    def brightness(self) -> int | None:
        """``brightness`` (percent) as 0..255."""
        return _percent_to_brightness(self._component().get("brightness"))

    def _rgb(self) -> tuple[int, int, int] | None:
        rgb = self._component().get("rgb")
        if (
            isinstance(rgb, (list, tuple))
            and len(rgb) == 3
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in rgb)
        ):
            return (int(rgb[0]), int(rgb[1]), int(rgb[2]))
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """``rgb`` while the light is in an RGB mode."""
        if self.color_mode != ColorMode.RGB:
            return None
        return self._rgb()

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """``rgb`` plus ``white`` on an RGBW component."""
        if self._kind != "rgbw":
            return None
        rgb = self._rgb()
        white = self._component().get("white")
        if rgb is None or isinstance(white, bool) or not isinstance(white, (int, float)):
            return None
        return (*rgb, int(white))

    @property
    def color_temp_kelvin(self) -> int | None:
        """``ct`` while the light is in its white mode."""
        if not self._in_white_mode():
            return None
        ct = self._component().get("ct")
        if isinstance(ct, bool) or not isinstance(ct, (int, float)):
            return None
        return int(ct)

    def _turn_on_command(self, **kwargs: Any) -> dict[str, Any]:
        """Translate Home Assistant's turn-on arguments to ``set/light``."""
        command: dict[str, Any] = {"on": True}
        kind = self._kind

        if ATTR_COLOR_TEMP_KELVIN in kwargs and kind in ("cct", "rgbcct"):
            command["temperature"] = min(
                COLOR_LIGHT_MAX_KELVIN,
                max(COLOR_LIGHT_MIN_KELVIN, int(kwargs[ATTR_COLOR_TEMP_KELVIN])),
            )
            if kind == "rgbcct":
                command["mode"] = "white"
            white_mode = True
        elif ATTR_RGB_COLOR in kwargs and kind in ("rgb", "rgbcct"):
            red, green, blue = kwargs[ATTR_RGB_COLOR]
            command.update({"red": red, "green": green, "blue": blue})
            if kind == "rgbcct":
                command["mode"] = "color"
            white_mode = False
        elif ATTR_RGBW_COLOR in kwargs and kind == "rgbw":
            red, green, blue, white = kwargs[ATTR_RGBW_COLOR]
            command.update(
                {"red": red, "green": green, "blue": blue, "white": white}
            )
            white_mode = False
        else:
            # Brightness alone (or a plain turn-on) stays in the current mode.
            white_mode = self._in_white_mode()

        if ATTR_BRIGHTNESS in kwargs:
            # The docs give brightness to white mode and gain to colour mode.
            field = "brightness" if white_mode else "gain"
            command[field] = _brightness_to_percent(kwargs[ATTR_BRIGHTNESS])
        return command

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on, optionally with brightness, colour or white."""
        await self._send(self._turn_on_command(**kwargs))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        await self._send({"on": False})
