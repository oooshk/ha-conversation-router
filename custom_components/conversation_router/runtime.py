"""Shared state for the router's conversation, STT and TTS entities.

One object per config entry (entry.runtime_data). It owns the rule
evaluation, so the conversation agent and the two speech engines always agree
on which rule is winning, and it tells them when that changes.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.event import TrackTemplate, async_track_template_result
from homeassistant.helpers.template import Template

from .const import (
    CONF_AGENT,
    CONF_CONDITION,
    CONF_DEFAULT_AGENT,
    CONF_DEFAULT_SPEECH,
    CONF_RULES,
    CONF_SPEECH,
    PROFILE_DEFAULT,
)

_LOGGER = logging.getLogger(__name__)


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


class RouterRuntime:
    """Rule evaluation and change notification for one router."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._listeners: list[Callable[[str], None]] = []

    @property
    def options(self):
        return self.entry.options

    # -- which rule wins ----------------------------------------------------

    @callback
    def active_rule(self) -> tuple[str, str | None]:
        """(profile key, agent): the first rule whose condition is true, else default."""
        for idx, rule in enumerate(self.options.get(CONF_RULES, [])):
            condition = rule.get(CONF_CONDITION)
            agent = rule.get(CONF_AGENT)
            if not condition or not agent:
                continue
            try:
                result = Template(condition, self.hass).async_render()
            except TemplateError as err:
                _LOGGER.warning(
                    "Conversation Router: error evaluating condition %r: %s", condition, err
                )
                continue
            if _truthy(result):
                return str(idx), agent
        return PROFILE_DEFAULT, self.options.get(CONF_DEFAULT_AGENT)

    @callback
    def profile_for(self, key: str) -> dict:
        if key == PROFILE_DEFAULT:
            return dict(self.options.get(CONF_DEFAULT_SPEECH) or {})
        rules = self.options.get(CONF_RULES, [])
        idx = int(key)
        return dict(rules[idx].get(CONF_SPEECH) or {}) if idx < len(rules) else {}

    @callback
    def active_profile(self) -> tuple[str, dict]:
        key, _agent = self.active_rule()
        return key, self.profile_for(key)

    @callback
    def all_profiles(self) -> list[dict]:
        profiles = [self.profile_for(PROFILE_DEFAULT)]
        profiles += [self.profile_for(str(i)) for i in range(len(self.options.get(CONF_RULES, [])))]
        return [p for p in profiles if p]

    @staticmethod
    def label(key: str | None) -> str | None:
        if key is None:
            return None
        return "default" if key == PROFILE_DEFAULT else f"rule {int(key) + 1}"

    # -- change notification ------------------------------------------------

    @callback
    def async_add_listener(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """listener(reason) is called when a condition changes and once HA has started."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def _notify(self, reason: str) -> None:
        for listener in list(self._listeners):
            try:
                listener(reason)
            except Exception:  # noqa: BLE001 - one bad listener must not stop the rest
                _LOGGER.exception("Conversation Router: listener failed")

    @callback
    def async_start(self) -> None:
        tracks = [
            TrackTemplate(Template(r[CONF_CONDITION], self.hass), None)
            for r in self.options.get(CONF_RULES, [])
            if r.get(CONF_CONDITION)
        ]
        if tracks:

            @callback
            def _changed(event, updates) -> None:
                self._notify("condition changed")

            info = async_track_template_result(self.hass, tracks, _changed)
            self.entry.async_on_unload(info.async_remove)

        unsub: list = []

        @callback
        def _started(_event=None) -> None:
            # Speech engines load at their own pace; re-read them once all is up.
            unsub.clear()  # a fired one-time listener must not be removed again
            self._notify("startup")

        if self.hass.state is CoreState.running:
            self.hass.loop.call_soon(_started)
        else:
            unsub.append(self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started))

            @callback
            def _unload() -> None:
                while unsub:
                    unsub.pop()()

            self.entry.async_on_unload(_unload)
