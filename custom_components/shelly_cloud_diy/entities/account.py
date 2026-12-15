"""Account-level diagnostic entities: which server, and is it still the right one.

One service device per config entry ("Shelly Cloud account <entry title>")
carries two diagnostic entities:

* **Cloud server** — the host this entry polls, as configured.
* **Server move suspected** — a problem sensor that is on while either
  server-move signal holds: the device-count verdict that raises the repair
  card, or a cloud-control token naming another server. It reads the
  coordinator, never the repair card, so clicking "Ignore" on the card does
  not switch it off (a user ignored the card and had nothing left to
  tell him why his new device never appeared).

The device's identifier is deliberately NOT ``(DOMAIN, …)``. Every walk over
this integration's devices — the server-move check itself, the orphan
finder, replace_device, the device-diagnostics download, device removal —
treats ``(DOMAIN, <id>)`` as a Shelly device id. An account device in that
namespace would count as a Shelly device that the cloud never reports, and
would trip exactly the check it is meant to display. Its own namespace
(``ACCOUNT_DEVICE_DOMAIN``) keeps it out of all of them without a special
case in each.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..const import ACCOUNT_DEVICE_DOMAIN, CONF_SERVER_URI
from ..repair_issues import server_host

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from ..coordinator import ShellyCloudCoordinator


def account_device_info(entry: ConfigEntry) -> DeviceInfo:
    """The per-entry service device both account entities belong to."""
    return DeviceInfo(
        identifiers={(ACCOUNT_DEVICE_DOMAIN, entry.entry_id)},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Shelly",
        model="Cloud account",
        translation_key="account",
        # getattr: test doubles of the platforms' setup carry no title.
        translation_placeholders={"entry_title": str(getattr(entry, "title", ""))},
    )


class _AccountEntity(CoordinatorEntity["ShellyCloudCoordinator"]):
    """Shared plumbing: naming, category, device, availability."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _key: str

    def __init__(
        self, coordinator: ShellyCloudCoordinator, entry: ConfigEntry
    ) -> None:
        """Bind the entity to its entry's account device."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{self._key}"
        self._attr_translation_key = self._key
        self._attr_device_info = account_device_info(entry)

    @property
    def available(self) -> bool:
        """Always available: neither value depends on the last poll working.

        The configured server is configuration, and a token can name another
        server while the poll fails — a failed poll must not hide either.
        """
        return True


class ShellyCloudServerSensor(_AccountEntity, SensorEntity):
    """The cloud server host this entry polls."""

    _key = "cloud_server"
    _attr_icon = "mdi:cloud-outline"

    @property
    def native_value(self) -> str | None:
        """The configured host, reduced like the server-move check sees it."""
        configured = self._entry.data.get(CONF_SERVER_URI)
        return server_host(configured) or (configured or None)


class ShellyServerMoveSuspectedSensor(_AccountEntity, BinarySensorEntity):
    """On while Shelly may have moved this account to another server."""

    _key = "server_move_suspected"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def is_on(self) -> bool:
        """Either signal, regardless of the repair card's state."""
        return bool(self.coordinator.server_move_suspected)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The server a token named (if any) and the device counts."""
        counts = self.coordinator.account_device_counts
        reported, known = counts if counts is not None else (0, 0)
        return {
            "reported_server": self.coordinator.token_reported_server,
            "missing_devices": known - reported,
            "known_devices": known,
        }
