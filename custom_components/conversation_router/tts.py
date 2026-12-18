"""Text-to-speech engine that hands each reply to the winning rule's engine.

Pick "Conversation Router" as a pipeline's text-to-speech engine (voice:
"Chosen by Conversation Router") and every reply is spoken by the engine,
language and voice in the speech profile of the rule that is currently
winning (see const.py).

Home Assistant caches spoken replies by engine + options. The router puts the
real engine/language/voice into its default options ("route"), so a cached
reply in one voice is never replayed when another profile is active.
"""
from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from typing import Any

from homeassistant.components.tts import (
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    TtsAudioType,
    Voice,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_TTS_ENGINE, CONF_TTS_LANGUAGE, CONF_TTS_VOICE

_LOGGER = logging.getLogger(__name__)

AUTO_VOICE = "router"
ROUTE_OPTION = "route"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([RouterTextToSpeech(entry)])


class RouterTextToSpeech(TextToSpeechEntity):
    """Forwards replies to the active speech profile's TTS engine."""

    _attr_has_entity_name = True
    _attr_name = "Conversation Router"
    _attr_icon = "mdi:account-voice"
    _attr_supported_options = ["voice", ROUTE_OPTION]

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_tts"
        self._attr_supported_languages = ["en"]
        self._attr_default_language = "en"
        self._attr_default_options = {ROUTE_OPTION: "-"}

    @property
    def _runtime(self):
        return self._entry.runtime_data

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._refresh()

        @callback
        def _changed(_reason: str) -> None:
            self._refresh()
            self.async_write_ha_state()

        self.async_on_remove(self._runtime.async_add_listener(_changed))

    # -- which engine ---------------------------------------------------------

    def _engine(self, engine_id: str | None):
        if not engine_id or engine_id == self.entity_id:
            return None
        try:
            from homeassistant.components.tts.helper import get_engine_instance

            return get_engine_instance(self.hass, engine_id)
        except Exception:  # noqa: BLE001 - tts not loaded
            return None

    @callback
    def _target(self):
        """(engine, engine_id, language, voice, profile key) for the winning rule."""
        key, profile = self._runtime.active_profile()
        engine_id = profile.get(CONF_TTS_ENGINE)
        engine = self._engine(engine_id)
        language = profile.get(CONF_TTS_LANGUAGE)
        if engine is not None and not language:
            language = getattr(engine, "default_language", None)
        return engine, engine_id, language, profile.get(CONF_TTS_VOICE), key

    @callback
    def _refresh(self) -> None:
        """Re-read the profiles. Setting _attr_* clears HA's cached properties."""
        languages: set[str] = set()
        for profile in self._runtime.all_profiles():
            engine = self._engine(profile.get(CONF_TTS_ENGINE))
            if engine is not None:
                try:
                    languages.update(engine.supported_languages or [])
                except Exception:  # noqa: BLE001
                    pass
            if profile.get(CONF_TTS_LANGUAGE):
                languages.add(profile[CONF_TTS_LANGUAGE])
        _engine, engine_id, language, voice, _key = self._target()
        self._attr_supported_languages = sorted(languages) or ["en"]
        self._attr_default_language = (
            language if language in languages else self._attr_supported_languages[0]
        )
        self._attr_default_options = {ROUTE_OPTION: f"{engine_id}|{language}|{voice}"}

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        return [Voice(AUTO_VOICE, "Chosen by Conversation Router")]

    @property
    def extra_state_attributes(self) -> dict:
        _engine, engine_id, language, voice, key = self._target()
        return {
            "speech_profile": self._runtime.label(key),
            "active_engine": engine_id,
            "active_language": language,
            "active_voice": voice,
        }

    # -- the work ---------------------------------------------------------------

    def _target_options(self, engine, options: dict[str, Any], voice: str | None) -> dict[str, Any]:
        # The real engine's own defaults (e.g. Home Assistant Cloud's audio
        # output) first, then what the pipeline asked for, minus our own keys.
        merged = dict(getattr(engine, "default_options", None) or {})
        merged.update({k: v for k, v in (options or {}).items() if k not in (ROUTE_OPTION, "voice")})
        if voice:
            merged["voice"] = voice
        return merged

    def _require(self):
        engine, engine_id, language, voice, key = self._target()
        if engine is None:
            raise HomeAssistantError(
                f"Conversation Router: the {self._runtime.label(key)} profile has no usable "
                f"text-to-speech engine ({engine_id or 'none set'})"
            )
        _LOGGER.debug(
            "Conversation Router TTS: %s -> %s (%s, %s)",
            self._runtime.label(key), engine_id, language, voice,
        )
        return engine, language, voice

    async def async_stream_tts_audio(self, request: TTSAudioRequest) -> TTSAudioResponse:
        engine, language, voice = self._require()
        options = self._target_options(engine, request.options, voice)
        if isinstance(engine, TextToSpeechEntity):
            return await engine.async_stream_tts_audio(
                TTSAudioRequest(language=language, options=options, message_gen=request.message_gen)
            )
        # legacy provider: no streaming input
        message = "".join([chunk async for chunk in request.message_gen])
        extension, data = await engine.async_get_tts_audio(message, language, options)
        if extension is None or data is None:
            raise HomeAssistantError("Conversation Router: the TTS engine returned no audio")

        async def data_gen() -> AsyncGenerator[bytes]:
            yield data

        return TTSAudioResponse(extension, data_gen())

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> TtsAudioType:
        engine, target_language, voice = self._require()
        return await engine.async_get_tts_audio(
            message, target_language, self._target_options(engine, options, voice)
        )
