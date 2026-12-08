"""Shared behaviour of the Shelly Presence Gen4 zone entities (#74).

A ``presencezone:<id>`` component is one detection area of the radar. Two
entities read it: occupancy (``value``) and the number of tracked objects
(``num_objects``). Both are named after the zone and both follow the zone's
``enable`` flag, the way the native Home Assistant Shelly integration does
(``occupancy_with_channel_name`` / ``detected_objects_with_channel_name`` and
``RpcPresenceBinarySensor.available``).

The zone's config (``name``, ``enable``) is not in the cloud status. It
arrives with the lazily fetched v2 ``settings`` the virtual components use, so
until then — or when the cloud does not carry it — the entity keeps its
generic name and stays available.
"""
from __future__ import annotations

from typing import Any


class PresenceZoneMixin:
    """Name and availability of an entity built from ``presencezone:<id>``.

    Needs ``_component_key``, ``_presence_part`` (the reading, appended to a
    zone name) and ``_generic_name`` (used while the zone has no name), and a
    ``ShellyBaseEntity`` further down the MRO for the config cache.
    """

    _component_key: str
    _presence_part: str
    _generic_name: str

    @property
    def name(self) -> str:
        """``"<zone name> <part>"``, or the generic name while none is known."""
        zone = self.virtual_component_name(self._component_key)  # type: ignore[attr-defined]
        if zone:
            return f"{zone} {self._presence_part}"
        return self._generic_name

    @property
    def available(self) -> bool:
        """Unavailable while the zone is switched off in its config.

        Only an explicit ``enable: false`` counts. A config that has not
        arrived, or carries no such flag, says nothing about the zone.
        """
        if not super().available:  # type: ignore[misc]
            return False
        config: Any = self.virtual_component_config(self._component_key)  # type: ignore[attr-defined]
        return not (isinstance(config, dict) and config.get("enable") is False)


def indexed_component_keys(status: dict[str, Any], component: str) -> list[str]:
    """``<component>:<id>`` keys of ``status`` whose value is a dict, by id.

    The position in this list is the display index: the first zone (or
    illuminance channel) gets the plain name, later ones a number, the same
    convention every other multi-channel entity here follows.
    """
    prefix = f"{component}:"
    keys = [
        key
        for key, value in status.items()
        if isinstance(key, str)
        and key.startswith(prefix)
        and key[len(prefix):].isdigit()
        and isinstance(value, dict)
    ]
    return sorted(keys, key=lambda key: int(key[len(prefix):]))
