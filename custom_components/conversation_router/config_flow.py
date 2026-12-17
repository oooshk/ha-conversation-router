"""Config flow for Conversation Router."""
from __future__ import annotations

import copy
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .const import (
    CONF_AGENT,
    CONF_CONDITION,
    CONF_DEFAULT_AGENT,
    CONF_DEFAULT_SPEECH,
    CONF_PIPELINES,
    CONF_RULES,
    CONF_SPEECH,
    CONF_STT_ENGINE,
    CONF_STT_LANGUAGE,
    CONF_TTS_ENGINE,
    CONF_TTS_LANGUAGE,
    CONF_TTS_VOICE,
    DOMAIN,
    MAX_RULES,
    PROFILE_DEFAULT,
)

_LOGGER = logging.getLogger(__name__)


def _agent_selector() -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain="conversation"))


def _template_selector() -> selector.TemplateSelector:
    return selector.TemplateSelector()


def _dropdown(options: list[Any], multiple: bool = False) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            multiple=multiple,
            custom_value=not multiple,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


# -- what the speech engines on this system offer --------------------------


def _pipelines(hass: HomeAssistant) -> list:
    try:
        from homeassistant.components.assist_pipeline import async_get_pipelines

        return async_get_pipelines(hass)
    except Exception:  # noqa: BLE001 - assist_pipeline not loaded
        return []


def _stt_languages(hass: HomeAssistant, engine_id: str) -> list[str]:
    try:
        from homeassistant.components.stt import async_get_speech_to_text_engine

        engine = async_get_speech_to_text_engine(hass, engine_id)
        return sorted(engine.supported_languages or []) if engine else []
    except Exception:  # noqa: BLE001
        return []


def _tts_engine(hass: HomeAssistant, engine_id: str):
    try:
        from homeassistant.components.tts.helper import get_engine_instance

        return get_engine_instance(hass, engine_id)
    except Exception:  # noqa: BLE001
        return None


def _tts_languages(hass: HomeAssistant, engine_id: str) -> list[str]:
    engine = _tts_engine(hass, engine_id)
    try:
        return sorted(engine.supported_languages or []) if engine else []
    except Exception:  # noqa: BLE001
        return []


def _tts_voices(hass: HomeAssistant, engine_id: str, language: str) -> list[dict]:
    engine = _tts_engine(hass, engine_id)
    try:
        voices = engine.async_get_supported_voices(language) if engine else None
    except Exception:  # noqa: BLE001
        voices = None
    return [{"value": v.voice_id, "label": v.name or v.voice_id} for v in voices or []]


def _pick_language(wanted: str | None, offered: list[str], hint: str = "en-GB") -> str | None:
    """Best guess for a language field: the current value, else one like en-GB."""
    if wanted and (not offered or wanted in offered):
        return wanted
    if not offered:
        return wanted
    norm = {o.lower().replace("_", "-"): o for o in offered}
    for want in (wanted, hint, hint.split("-")[0], "en"):
        if want and want.lower().replace("_", "-") in norm:
            return norm[want.lower().replace("_", "-")]
    return offered[0]


class ConversationRouterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial (one-time) setup. All real config lives in options."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        if user_input is not None:
            return self.async_create_entry(title="Conversation Router", data={})

        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ConversationRouterOptionsFlow()


class ConversationRouterOptionsFlow(config_entries.OptionsFlow):
    """Agents and rules; which pipelines to manage; a speech profile per rule."""

    _profile: str = PROFILE_DEFAULT
    _engines: dict[str, Any]
    _languages: dict[str, Any]

    def _options(self) -> dict[str, Any]:
        return copy.deepcopy(dict(self.config_entry.options))

    def _agent_label(self, agent: str | None) -> str:
        state = self.hass.states.get(agent) if agent else None
        return (state and state.attributes.get("friendly_name")) or agent or "?"

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(step_id="init", menu_options=["routing", "pipelines", "speech"])

    # -- agents and rules (unchanged behaviour) -----------------------------

    async def async_step_routing(self, user_input=None):
        current = self._options()
        current_rules = current.get(CONF_RULES, [])

        if user_input is not None:
            rules = []
            for i in range(1, MAX_RULES + 1):
                condition = (user_input.get(f"rule{i}_condition") or "").strip()
                agent = user_input.get(f"rule{i}_agent")
                if condition and agent:
                    rule = {CONF_CONDITION: condition, CONF_AGENT: agent}
                    # The speech profile belongs to the rule shown in this slot.
                    if len(current_rules) >= i and current_rules[i - 1].get(CONF_SPEECH):
                        rule[CONF_SPEECH] = current_rules[i - 1][CONF_SPEECH]
                    rules.append(rule)
            current[CONF_DEFAULT_AGENT] = user_input[CONF_DEFAULT_AGENT]
            current[CONF_RULES] = rules
            return self.async_create_entry(data=current)

        def rule_condition(i: int) -> str:
            return current_rules[i - 1][CONF_CONDITION] if len(current_rules) >= i else ""

        def rule_agent(i: int) -> str | None:
            return current_rules[i - 1][CONF_AGENT] if len(current_rules) >= i else None

        schema_dict: dict = {
            vol.Required(
                CONF_DEFAULT_AGENT,
                description={"suggested_value": current.get(CONF_DEFAULT_AGENT)},
            ): _agent_selector(),
        }
        for i in range(1, MAX_RULES + 1):
            schema_dict[
                vol.Optional(f"rule{i}_condition", description={"suggested_value": rule_condition(i)})
            ] = _template_selector()
            schema_dict[
                vol.Optional(f"rule{i}_agent", description={"suggested_value": rule_agent(i)})
            ] = _agent_selector()

        return self.async_show_form(step_id="routing", data_schema=vol.Schema(schema_dict))

    # -- which pipelines the router keeps in step ---------------------------

    async def async_step_pipelines(self, user_input=None):
        current = self._options()
        if user_input is not None:
            current[CONF_PIPELINES] = list(user_input.get(CONF_PIPELINES) or [])
            return self.async_create_entry(data=current)

        options = [{"value": p.id, "label": p.name} for p in _pipelines(self.hass)]
        known = {o["value"] for o in options}
        return self.async_show_form(
            step_id="pipelines",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_PIPELINES,
                        description={
                            "suggested_value": [p for p in current.get(CONF_PIPELINES, []) if p in known]
                        },
                    ): _dropdown(options, multiple=True),
                }
            ),
        )

    # -- speech profile: which rule -> engines -> languages -> voice --------

    def _profile_get(self, options: dict, key: str) -> dict:
        if key == PROFILE_DEFAULT:
            return dict(options.get(CONF_DEFAULT_SPEECH) or {})
        rules = options.get(CONF_RULES, [])
        idx = int(key)
        return dict(rules[idx].get(CONF_SPEECH) or {}) if idx < len(rules) else {}

    def _profile_save(self, profile: dict):
        current = self._options()
        if self._profile == PROFILE_DEFAULT:
            current[CONF_DEFAULT_SPEECH] = profile
        else:
            idx = int(self._profile)
            if idx < len(current.get(CONF_RULES, [])):
                current[CONF_RULES][idx][CONF_SPEECH] = profile
        return self.async_create_entry(data=current)

    def _managed_pipeline(self):
        """The first managed pipeline, used to pre-fill an empty profile."""
        current = self.config_entry.options
        for p in _pipelines(self.hass):
            if p.id in (current.get(CONF_PIPELINES) or []):
                return p
        return None

    async def async_step_speech(self, user_input=None):
        current = self._options()
        if user_input is not None:
            self._profile = user_input["profile"]
            return await self.async_step_speech_engines()

        options = [
            {"value": str(i), "label": f"Rule {i + 1}: {self._agent_label(r.get(CONF_AGENT))}"}
            for i, r in enumerate(current.get(CONF_RULES, []))
        ]
        options.append(
            {"value": PROFILE_DEFAULT, "label": f"Default: {self._agent_label(current.get(CONF_DEFAULT_AGENT))}"}
        )
        return self.async_show_form(
            step_id="speech",
            data_schema=vol.Schema({vol.Required("profile"): _dropdown(options)}),
            description_placeholders={
                "managed": ", ".join(
                    p.name for p in _pipelines(self.hass) if p.id in (current.get(CONF_PIPELINES) or [])
                )
                or "none yet - choose them under Managed pipelines"
            },
        )

    async def async_step_speech_engines(self, user_input=None):
        current = self._options()
        profile = self._profile_get(current, self._profile)

        if user_input is not None:
            self._engines = {
                CONF_STT_ENGINE: user_input.get(CONF_STT_ENGINE) or None,
                CONF_TTS_ENGINE: user_input.get(CONF_TTS_ENGINE) or None,
            }
            if not self._engines[CONF_STT_ENGINE] and not self._engines[CONF_TTS_ENGINE]:
                # Nothing chosen: this rule leaves the pipelines as they are.
                return self._profile_save({})
            return await self.async_step_speech_languages()

        base = self._managed_pipeline() if not profile else None
        stt = profile.get(CONF_STT_ENGINE) or (base.stt_engine if base else None)
        tts = profile.get(CONF_TTS_ENGINE) or (base.tts_engine if base else None)
        return self.async_show_form(
            step_id="speech_engines",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_STT_ENGINE, description={"suggested_value": stt}): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="stt")
                    ),
                    vol.Optional(CONF_TTS_ENGINE, description={"suggested_value": tts}): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="tts")
                    ),
                }
            ),
        )

    async def async_step_speech_languages(self, user_input=None):
        current = self._options()
        profile = self._profile_get(current, self._profile)
        stt, tts = self._engines[CONF_STT_ENGINE], self._engines[CONF_TTS_ENGINE]

        if user_input is not None:
            self._languages = {
                CONF_STT_LANGUAGE: user_input.get(CONF_STT_LANGUAGE) if stt else None,
                CONF_TTS_LANGUAGE: user_input.get(CONF_TTS_LANGUAGE) if tts else None,
            }
            if tts and _tts_voices(self.hass, tts, self._languages[CONF_TTS_LANGUAGE] or ""):
                return await self.async_step_speech_voice()
            return self._profile_save({**self._engines, **self._languages, CONF_TTS_VOICE: None})

        base = self._managed_pipeline()
        schema: dict = {}
        if stt:
            offered = _stt_languages(self.hass, stt)
            want = profile.get(CONF_STT_LANGUAGE) if profile.get(CONF_STT_ENGINE) == stt else None
            want = want or (base.stt_language if base and base.stt_engine == stt else None)
            schema[
                vol.Required(CONF_STT_LANGUAGE, description={"suggested_value": _pick_language(want, offered)})
            ] = _dropdown(offered)
        if tts:
            offered = _tts_languages(self.hass, tts)
            want = profile.get(CONF_TTS_LANGUAGE) if profile.get(CONF_TTS_ENGINE) == tts else None
            want = want or (base.tts_language if base and base.tts_engine == tts else None)
            schema[
                vol.Required(CONF_TTS_LANGUAGE, description={"suggested_value": _pick_language(want, offered)})
            ] = _dropdown(offered)
        return self.async_show_form(step_id="speech_languages", data_schema=vol.Schema(schema))

    async def async_step_speech_voice(self, user_input=None):
        current = self._options()
        profile = self._profile_get(current, self._profile)
        tts = self._engines[CONF_TTS_ENGINE]
        language = self._languages[CONF_TTS_LANGUAGE] or ""

        if user_input is not None:
            return self._profile_save(
                {**self._engines, **self._languages, CONF_TTS_VOICE: user_input.get(CONF_TTS_VOICE) or None}
            )

        voices = _tts_voices(self.hass, tts, language)
        base = self._managed_pipeline()
        want = profile.get(CONF_TTS_VOICE) if profile.get(CONF_TTS_ENGINE) == tts else None
        want = want or (base.tts_voice if base and base.tts_engine == tts else None)
        if want not in {v["value"] for v in voices}:
            want = voices[0]["value"] if voices else None
        return self.async_show_form(
            step_id="speech_voice",
            data_schema=vol.Schema(
                {vol.Required(CONF_TTS_VOICE, description={"suggested_value": want}): _dropdown(voices)}
            ),
            description_placeholders={"engine": tts, "language": language},
        )
