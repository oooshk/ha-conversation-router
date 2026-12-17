"""Speech-to-text engine that hands each request to the winning rule's engine.

Pick "Conversation Router" as a pipeline's speech-to-text engine and the
router decides, at the moment you start speaking, which real engine hears you:
the one in the speech profile of the rule that is currently winning (see
const.py). The pipeline's own language setting is replaced by the profile's.
"""
from __future__ import annotations

import dataclasses
import logging
from collections.abc import AsyncGenerator, AsyncIterable

from homeassistant.components.stt import (
    DEFAULT_AUDIO_PROCESSING,
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    PartialSpeechResult,
    SpeechAudioProcessing,
    SpeechMetadata,
    SpeechResult,
    SpeechResultState,
    SpeechToTextEntity,
    async_get_speech_to_text_engine,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_STT_ENGINE, CONF_STT_LANGUAGE

_LOGGER = logging.getLogger(__name__)

# What every Assist satellite and the browser send: 16 kHz, 16-bit mono PCM WAV.
# Used when no profile engine can be asked (not loaded yet).
_FALLBACK = {
    "formats": [AudioFormats.WAV],
    "codecs": [AudioCodecs.PCM],
    "bit_rates": [AudioBitRates.BITRATE_16],
    "sample_rates": [AudioSampleRates.SAMPLERATE_16000],
    "channels": [AudioChannels.CHANNEL_MONO],
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([RouterSpeechToText(entry)])


class RouterSpeechToText(SpeechToTextEntity):
    """Forwards audio to the active speech profile's STT engine."""

    _attr_has_entity_name = True
    _attr_name = "Conversation Router"
    _attr_icon = "mdi:microphone-message"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_stt"

    @property
    def _runtime(self):
        return self._entry.runtime_data

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _changed(_reason: str) -> None:
            self.async_write_ha_state()

        self.async_on_remove(self._runtime.async_add_listener(_changed))

    # -- which engine ---------------------------------------------------------

    def _engine(self, engine_id: str | None):
        if not engine_id or engine_id == self.entity_id:
            return None
        try:
            return async_get_speech_to_text_engine(self.hass, engine_id)
        except Exception:  # noqa: BLE001 - stt not loaded
            return None

    @callback
    def _target(self):
        """(engine, engine_id, language, profile key) for the winning rule."""
        key, profile = self._runtime.active_profile()
        engine_id = profile.get(CONF_STT_ENGINE)
        return self._engine(engine_id), engine_id, profile.get(CONF_STT_LANGUAGE), key

    def _profile_engines(self) -> list:
        engines = []
        for profile in self._runtime.all_profiles():
            engine = self._engine(profile.get(CONF_STT_ENGINE))
            if engine is not None:
                engines.append(engine)
        return engines

    def _capability(self, attr: str) -> list:
        engine = self._target()[0]
        if engine is not None:
            try:
                return list(getattr(engine, attr))
            except Exception:  # noqa: BLE001
                pass
        return list(_FALLBACK[attr.removeprefix("supported_")])

    # -- what the pipeline checks before it starts -----------------------------

    @property
    def supported_languages(self) -> list[str]:
        # Every language any profile's engine accepts: the pipeline only checks
        # its own setting against this; the profile's language is what is used.
        languages: set[str] = set()
        for engine in self._profile_engines():
            try:
                languages.update(engine.supported_languages or [])
            except Exception:  # noqa: BLE001
                continue
        for profile in self._runtime.all_profiles():
            if profile.get(CONF_STT_LANGUAGE):
                languages.add(profile[CONF_STT_LANGUAGE])
        return sorted(languages) or ["en"]

    @property
    def supported_formats(self) -> list[AudioFormats]:
        return self._capability("supported_formats")

    @property
    def supported_codecs(self) -> list[AudioCodecs]:
        return self._capability("supported_codecs")

    @property
    def supported_bit_rates(self) -> list[AudioBitRates]:
        return self._capability("supported_bit_rates")

    @property
    def supported_sample_rates(self) -> list[AudioSampleRates]:
        return self._capability("supported_sample_rates")

    @property
    def supported_channels(self) -> list[AudioChannels]:
        return self._capability("supported_channels")

    @callback
    def async_get_audio_processing(self, metadata: SpeechMetadata) -> SpeechAudioProcessing:
        engine, _id, language, _key = self._target()
        getter = getattr(engine, "async_get_audio_processing", None)
        if getter is not None:
            try:
                return getter(self._metadata_for(metadata, language))
            except Exception:  # noqa: BLE001
                pass
        return getattr(engine, "audio_processing", None) or DEFAULT_AUDIO_PROCESSING

    @property
    def extra_state_attributes(self) -> dict:
        _engine, engine_id, language, key = self._target()
        return {
            "speech_profile": self._runtime.label(key),
            "active_engine": engine_id,
            "active_language": language,
        }

    # -- the work ---------------------------------------------------------------

    @staticmethod
    def _metadata_for(metadata: SpeechMetadata, language: str | None) -> SpeechMetadata:
        return dataclasses.replace(metadata, language=language) if language else metadata

    async def async_process_audio_stream_with_progress(
        self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> AsyncGenerator[PartialSpeechResult | SpeechResult]:
        engine, engine_id, language, key = self._target()
        if engine is None:
            _LOGGER.warning(
                "Conversation Router STT: the %s profile has no usable speech-to-text "
                "engine (%s)", self._runtime.label(key), engine_id or "none set",
            )
            yield SpeechResult(None, SpeechResultState.ERROR)
            return

        target_meta = self._metadata_for(metadata, language)
        _LOGGER.debug(
            "Conversation Router STT: %s -> %s (%s)",
            self._runtime.label(key), engine_id, target_meta.language,
        )
        if isinstance(engine, SpeechToTextEntity):
            async for result in engine.internal_async_process_audio_stream_with_progress(
                metadata=target_meta, stream=stream
            ):
                yield result
        else:  # legacy provider
            yield await engine.async_process_audio_stream(target_meta, stream)

    async def async_process_audio_stream(
        self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> SpeechResult:
        result = SpeechResult(None, SpeechResultState.ERROR)
        async for item in self.async_process_audio_stream_with_progress(metadata, stream):
            if isinstance(item, SpeechResult):
                result = item
        return result
