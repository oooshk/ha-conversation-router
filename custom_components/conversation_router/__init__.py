"""Conversation Router - picks a conversation agent based on configurable conditions.

Since 1.2.0 it also provides a speech-to-text and a text-to-speech engine,
both called "Conversation Router", that hand each request to the engines of
the rule that is currently winning. Put Conversation Router in all three
fields of a pipeline and everything else is set in the router's options.
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .runtime import RouterRuntime

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["conversation", "stt", "tts"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entry.runtime_data = RouterRuntime(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.runtime_data.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the router whenever its options change so new rules take effect."""
    await hass.config_entries.async_reload(entry.entry_id)
