"""The conversation entity that picks an underlying agent per request."""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
from collections import OrderedDict
from typing import Literal

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import TrackTemplate, async_track_template_result
from homeassistant.helpers.template import Template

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
    EVENT_PIPELINE_SWITCH,
    PROFILE_DEFAULT,
)

_LOGGER = logging.getLogger(__name__)

# Consumed by custom_components/gwen_feed. Kept as a literal so the router has
# no import-time dependency on that integration being installed.
EVENT_GWEN_REQUEST = "gwen_request"
# Fired after the agent has answered, with what it said. gwen_feed records it
# as a "response" alongside the request, so Gwen keeps whole exchanges - the
# question *and* Claude's answer - not just the service calls that followed.
EVENT_GWEN_RESPONSE = "gwen_response"

# Self-echo suppression.
#
# When the agent's reply ends in a question, Home Assistant sets
# continue_conversation and the satellite re-opens the microphone as soon as it
# has finished speaking. A satellite without acoustic echo cancellation (the
# M5Stack Atom Echo, for one) then hears its own TTS and Whisper transcribes it
# as the user's next turn. It reaches us as a genuine inbound utterance with a
# fresh context - there is nothing in the conversation API that marks it as an
# echo, so we compare it against what we just said.
#
# This only gates the learning record. The turn is still routed and answered
# exactly as before, so a false positive costs a missed recipe, never a missed
# command.
ECHO_WINDOW = 60.0  # seconds after a reply that an echo could still arrive
ECHO_MIN_WORDS = 6  # short answers ("the lounge lamp") are never treated as echo
ECHO_THRESHOLD = 0.75  # fraction of the utterance accounted for by our own reply
MAX_TRACKED_REPLIES = 8

# Fallback on failure (2026-12-11).
#
# The rules choose an agent BEFORE it runs, so they only catch an outage that a
# sensor already shows (internet down, budget flag). When Claude itself fails -
# "Error preparing LLM API", "Unable to get response", an exception or a hang -
# the person used to hear the error. Now the same sentence goes to the default
# agent instead. Only a rule-chosen agent falls back; if the default agent is
# what failed there is nothing further to try.
PRIMARY_TIMEOUT = 45.0  # Claude's slowest normal replies (research, briefings) are ~15 s
EVENT_FALLBACK = "conversation_router_fallback"

_NON_WORD = re.compile(r"[^a-z0-9]+")


def _normalise(text: str | None) -> str:
    return _NON_WORD.sub(" ", (text or "").lower()).strip()


def _echo_ratio(utterance: str, spoken: str) -> float:
    """How much of `utterance` is accounted for by `spoken`.

    Length-insensitive, so it catches both a full echo and a fragment where the
    microphone only caught the tail of the reply. Whisper's word-level errors
    ("Robs Lamp" -> "Rob's Lamb") break up contiguous runs, hence summing all
    matching blocks rather than taking the longest one.
    """
    if not utterance or not spoken:
        return 0.0
    matcher = difflib.SequenceMatcher(None, utterance, spoken, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(utterance)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([ConversationRouterEntity(entry)])


class ConversationRouterEntity(conversation.ConversationEntity, conversation.AbstractConversationAgent):
    """Forwards each request to whichever agent's condition currently matches."""

    _attr_has_entity_name = True
    _attr_name = "Conversation Router"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = entry.entry_id
        # conversation_id -> (when we said it, normalised text). "" holds the
        # most recent reply whatever the conversation, because a satellite that
        # has timed out starts the echoed turn under a fresh conversation_id.
        self._last_replies: OrderedDict[str, tuple[float, str]] = OrderedDict()
        # Speech profiles: serialise pipeline rewrites, remember what we did.
        self._sync_lock = asyncio.Lock()
        self._active_profile: str | None = None
        self._last_switch: dict | None = None

    # -- speech profiles: keep managed pipelines matched to the winning rule --

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if not self._entry.options.get(CONF_PIPELINES):
            return

        rules = self._entry.options.get(CONF_RULES, [])
        tracks = [
            TrackTemplate(Template(r[CONF_CONDITION], self.hass), None)
            for r in rules
            if r.get(CONF_CONDITION)
        ]
        if tracks:
            info = async_track_template_result(self.hass, tracks, self._conditions_changed)
            self.async_on_remove(info.async_remove)

        @callback
        def _started(_event=None) -> None:
            self.hass.async_create_task(self._async_sync_pipelines("startup"))

        if self.hass.state is CoreState.running:
            _started()
        else:
            self.async_on_remove(
                self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started)
            )

    @callback
    def _conditions_changed(self, event, updates) -> None:
        self.hass.async_create_task(self._async_sync_pipelines("condition changed"))

    def _profile_for(self, key: str) -> dict:
        options = self._entry.options
        if key == PROFILE_DEFAULT:
            return dict(options.get(CONF_DEFAULT_SPEECH) or {})
        rules = options.get(CONF_RULES, [])
        idx = int(key)
        return dict(rules[idx].get(CONF_SPEECH) or {}) if idx < len(rules) else {}

    def _profile_label(self, key: str) -> str:
        return "default" if key == PROFILE_DEFAULT else f"rule {int(key) + 1}"

    async def _async_sync_pipelines(self, reason: str) -> None:
        """Rewrite the managed pipelines' STT/TTS to the winning rule's profile.

        Fields a profile leaves empty are not touched. A profile with no
        engines at all leaves the pipelines exactly as they are.
        """
        managed = self._entry.options.get(CONF_PIPELINES) or []
        if not managed:
            return
        async with self._sync_lock:
            key, _agent = self._active_rule()
            profile = self._profile_for(key)
            previous, self._active_profile = self._active_profile, key
            wanted: dict = {}
            if profile.get(CONF_STT_ENGINE):
                wanted[CONF_STT_ENGINE] = profile[CONF_STT_ENGINE]
                wanted[CONF_STT_LANGUAGE] = profile.get(CONF_STT_LANGUAGE)
            if profile.get(CONF_TTS_ENGINE):
                wanted[CONF_TTS_ENGINE] = profile[CONF_TTS_ENGINE]
                wanted[CONF_TTS_LANGUAGE] = profile.get(CONF_TTS_LANGUAGE)
                wanted[CONF_TTS_VOICE] = profile.get(CONF_TTS_VOICE)
            if not wanted:
                if previous != key:
                    self.async_write_ha_state()
                return

            try:
                from homeassistant.components.assist_pipeline import (
                    async_get_pipeline,
                    async_update_pipeline,
                )
            except ImportError:
                _LOGGER.warning("Conversation Router: assist_pipeline is not available")
                return

            changed = []
            for pipeline_id in managed:
                try:
                    pipeline = async_get_pipeline(self.hass, pipeline_id)
                except Exception:  # noqa: BLE001 - deleted pipeline, store not loaded
                    _LOGGER.warning(
                        "Conversation Router: managed pipeline %s not found", pipeline_id
                    )
                    continue
                updates = {k: v for k, v in wanted.items() if getattr(pipeline, k, None) != v}
                if not updates:
                    continue
                try:
                    await async_update_pipeline(self.hass, pipeline, **updates)
                except Exception:  # noqa: BLE001 - never let this break routing
                    _LOGGER.exception(
                        "Conversation Router: could not update pipeline %s", pipeline.name
                    )
                    continue
                changed.append(pipeline.name)

            if changed:
                self._last_switch = {
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "profile": self._profile_label(key),
                    "agent": _agent,
                    "reason": reason,
                    "pipelines": changed,
                    **{k: v for k, v in wanted.items() if v},
                }
                _LOGGER.info(
                    "Conversation Router: %s -> %s speech on %s",
                    reason, self._profile_label(key), ", ".join(changed),
                )
                self.hass.bus.async_fire(EVENT_PIPELINE_SWITCH, self._last_switch)
            if changed or previous != key:
                self.async_write_ha_state()

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return "*"

    async def async_process(
        self, user_input: conversation.ConversationInput
    ) -> conversation.ConversationResult:
        agent_id = self._resolve_agent_id()

        # Belt and braces for the speech profiles: if a condition flipped
        # without the tracker noticing, put the pipelines right for next time.
        # (This request already has its engines - see const.py.)
        if self._entry.options.get(CONF_PIPELINES):
            key, _ = self._active_rule()
            if key != self._active_profile:
                self.hass.async_create_task(self._async_sync_pipelines("request"))

        if not agent_id:
            intent_response = conversation.intent.IntentResponse(language=user_input.language)
            intent_response.async_set_speech(
                "Conversation Router has no default agent configured yet."
            )
            return conversation.ConversationResult(
                response=intent_response, conversation_id=user_input.conversation_id
            )

        _LOGGER.debug("Conversation Router routing to %s", agent_id)

        # Hand the raw utterance to the Gwen learning feed before the agent runs.
        # The agent's service calls inherit this context, which is what lets the
        # feed tell voice-driven actions from automation churn and tie them back
        # to what was actually asked for. Fired unconditionally: if gwen_feed is
        # not loaded, nothing listens and nothing breaks.
        request_logged = False
        try:
            echo_of = self._echo_of_own_reply(user_input)
            if echo_of is None:
                self.hass.bus.async_fire(
                    EVENT_GWEN_REQUEST,
                    {
                        "utterance": user_input.text,
                        "context_id": user_input.context.id,
                        "conversation_id": user_input.conversation_id,
                        "agent_id": agent_id,
                        "device_id": user_input.device_id,
                        "language": user_input.language,
                    },
                    context=user_input.context,
                )
                request_logged = True
            else:
                _LOGGER.info(
                    "Conversation Router: not learning from %r - it is %.0f%% our "
                    "own last reply, so the satellite heard its own speech",
                    user_input.text,
                    echo_of * 100,
                )
        except Exception:  # noqa: BLE001 - learning must never block a command
            _LOGGER.exception("Conversation Router: failed to log request to gwen_feed")

        result, agent_id = await self._converse_with_fallback(user_input, agent_id)

        try:
            self._remember_reply(result, user_input)
        except Exception:  # noqa: BLE001 - never break a conversation
            _LOGGER.exception("Conversation Router: could not record the reply")

        # Only for turns whose request was logged: an echo of our own speech
        # has no request record, so its "answer" would be a reply to nothing.
        if request_logged:
            try:
                self._fire_response(result, user_input, agent_id)
            except Exception:  # noqa: BLE001 - learning must never block a reply
                _LOGGER.exception("Conversation Router: failed to log reply to gwen_feed")

        return result

    async def _converse(
        self, user_input: conversation.ConversationInput, agent_id: str
    ) -> conversation.ConversationResult:
        return await conversation.async_converse(
            self.hass,
            text=user_input.text,
            conversation_id=user_input.conversation_id,
            context=user_input.context,
            language=user_input.language,
            agent_id=agent_id,
            device_id=user_input.device_id,
        )

    async def _converse_with_fallback(
        self, user_input: conversation.ConversationInput, agent_id: str
    ) -> tuple[conversation.ConversationResult, str]:
        """Run the chosen agent; if it fails and it isn't the default, ask the default.

        Returns the result and the agent that actually answered.
        """
        default = self._entry.options.get(CONF_DEFAULT_AGENT)
        if not default or default == agent_id:
            return await self._converse(user_input, agent_id), agent_id

        result = None
        why = None
        try:
            result = await asyncio.wait_for(
                self._converse(user_input, agent_id), PRIMARY_TIMEOUT
            )
        except asyncio.TimeoutError:
            why = f"no answer in {PRIMARY_TIMEOUT:.0f} s"
        except Exception as err:  # noqa: BLE001 - any failure here is what fallback is for
            why = f"{type(err).__name__}: {err}"
        else:
            if self._is_error(result):
                why = "error reply: " + self._speech(result)[:120]

        if why is None:
            return result, agent_id

        _LOGGER.warning(
            "Conversation Router: %s failed (%s) on %r - asking %s instead",
            agent_id, why, user_input.text, default,
        )
        self._last_fallback = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "failed_agent": agent_id,
            "why": why,
            "text": user_input.text,
            "fallback_agent": default,
        }
        self.async_write_ha_state()
        self.hass.bus.async_fire(
            EVENT_FALLBACK,
            {**self._last_fallback, "device_id": user_input.device_id},
            context=user_input.context,
        )

        try:
            backup = await self._converse(user_input, default)
        except Exception:  # noqa: BLE001 - keep the original error if the fallback also dies
            _LOGGER.exception("Conversation Router: fallback agent %s also failed", default)
            backup = None
        if backup is not None and not self._is_error(backup):
            return backup, default
        if result is not None:
            return result, agent_id
        if backup is not None:
            return backup, default
        intent_response = conversation.intent.IntentResponse(language=user_input.language)
        intent_response.async_set_speech("Sorry, neither of my assistants is answering right now.")
        return (
            conversation.ConversationResult(
                response=intent_response, conversation_id=user_input.conversation_id
            ),
            agent_id,
        )

    @staticmethod
    def _speech(result: conversation.ConversationResult) -> str:
        return ((result.response.speech or {}).get("plain", {}) or {}).get("speech", "") or ""

    @staticmethod
    def _is_error(result: conversation.ConversationResult | None) -> bool:
        if result is None:
            return True
        response_type = getattr(result.response, "response_type", None)
        return getattr(response_type, "value", response_type) == "error"

    @property
    def extra_state_attributes(self) -> dict:
        attrs: dict = {}
        last = getattr(self, "_last_fallback", None)
        if last:
            attrs["last_fallback"] = last
        if self._entry.options.get(CONF_PIPELINES):
            if self._active_profile is not None:
                attrs["speech_profile"] = self._profile_label(self._active_profile)
            attrs["managed_pipelines"] = list(self._entry.options.get(CONF_PIPELINES) or [])
            if self._last_switch:
                attrs["last_pipeline_switch"] = self._last_switch
        return attrs

    def _fire_response(
        self,
        result: conversation.ConversationResult,
        user_input: conversation.ConversationInput,
        agent_id: str,
    ) -> None:
        """Hand the agent's answer to the Gwen learning feed.

        Shares the request's context_id, which is how the feed and Gwen pair a
        reply with the question that produced it.
        """
        response = result.response
        speech = (response.speech or {}).get("plain", {}).get("speech", "") or ""
        response_type = getattr(response, "response_type", None)
        error_code = getattr(response, "error_code", None)
        self.hass.bus.async_fire(
            EVENT_GWEN_RESPONSE,
            {
                "context_id": user_input.context.id,
                "conversation_id": result.conversation_id or user_input.conversation_id,
                "agent_id": agent_id,
                "device_id": user_input.device_id,
                "speech": speech,
                "response_type": getattr(response_type, "value", response_type),
                "error_code": getattr(error_code, "value", error_code),
                "continue_conversation": bool(
                    getattr(result, "continue_conversation", False)
                ),
            },
            context=user_input.context,
        )

    # -- self-echo suppression ---------------------------------------------

    def _remember_reply(
        self,
        result: conversation.ConversationResult,
        user_input: conversation.ConversationInput,
    ) -> None:
        """Keep what we just said, so we can recognise it coming back."""
        speech = (result.response.speech or {}).get("plain", {}).get("speech", "")
        spoken = _normalise(speech)
        if not spoken:
            return
        stamped = (time.monotonic(), spoken)
        for key in ("", result.conversation_id or user_input.conversation_id or ""):
            self._last_replies[key] = stamped
            self._last_replies.move_to_end(key)
        while len(self._last_replies) > MAX_TRACKED_REPLIES:
            self._last_replies.popitem(last=False)

    def _echo_of_own_reply(
        self, user_input: conversation.ConversationInput
    ) -> float | None:
        """Return the match ratio if this utterance is our own TTS coming back."""
        utterance = _normalise(user_input.text)
        if len(utterance.split()) < ECHO_MIN_WORDS:
            return None

        now = time.monotonic()
        for key in (user_input.conversation_id or "", ""):
            entry = self._last_replies.get(key)
            if not entry:
                continue
            said_at, spoken = entry
            if now - said_at > ECHO_WINDOW:
                continue
            ratio = _echo_ratio(utterance, spoken)
            if ratio >= ECHO_THRESHOLD:
                return ratio
        return None

    def _resolve_agent_id(self) -> str | None:
        return self._active_rule()[1]

    def _active_rule(self) -> tuple[str, str | None]:
        """(profile key, agent): the first rule whose condition is true, else default."""
        options = self._entry.options
        rules = options.get(CONF_RULES, [])

        for idx, rule in enumerate(rules):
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
            if self._truthy(result):
                return str(idx), agent

        return PROFILE_DEFAULT, options.get(CONF_DEFAULT_AGENT)

    @staticmethod
    def _truthy(value) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)
