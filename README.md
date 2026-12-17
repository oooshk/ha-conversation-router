# Conversation Router — Home Assistant integration

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

Adds one conversation agent that forwards each Assist request to whichever
underlying conversation agent you configure — picked dynamically by
condition, not fixed in your pipeline. Assign it once as your Assist
pipeline's conversation agent, and you never have to touch pipeline
configuration again to change which "brain" handles a request.

The original use case: keep a cloud LLM (e.g. an Anthropic/Claude
conversation agent) as your normal Assist brain, but automatically fall back
to a locally-hosted LLM agent when your internet drops or fails over to a
4G/LTE backup — all driven off whatever connectivity sensor you already have,
no pipeline editing, no manual switching.

## How it works

- **Default agent** — used whenever no rule matches. This is your normal,
  everyday agent.
- **Rules** (up to 3, checked in order) — each rule pairs a **condition**
  (a Jinja template, e.g. checking a connectivity `binary_sensor`) with an
  **agent** to use when that condition evaluates true. The first matching
  rule wins; if none match, the default agent is used.

Every incoming request is evaluated against the rules at the moment it
arrives, so the routing can change request-to-request as your conditions
change — no restart, no manual pipeline swap.

This isn't limited to online/offline failover — any Jinja-expressible
condition works: time of day, an `input_boolean` toggle, occupancy, a
specific device's state, etc. Pair it with as many or as few rules as you
need.

## Installation (HACS)

1. HACS → **⋮** → **Custom repositories**.
2. Add `https://github.com/oooshk/ha-conversation-router` with category
   **Integration**.
3. Install **Conversation Router**, then **restart** Home Assistant.
4. **Settings → Devices & Services → Add Integration → Conversation Router**.
5. Open its **Configure** dialog: **Agents and rules** sets the default agent
   and your rules; **Managed pipelines** and **Speech profile for a rule** are
   optional (see below).
6. **Settings → Voice assistants** → edit your pipeline → set **Conversation
   agent** to **Conversation Router**.

## Example: fall back to a local LLM when offline

Default agent: your cloud conversation agent (e.g. `conversation.claude_conversation`).

| Rule | Condition | Agent |
|---|---|---|
| 1 | `{% raw %}{{ is_state('binary_sensor.router_internet', 'off') }}{% endraw %}` | your local LLM agent |
| 2 | `{% raw %}{{ is_state('binary_sensor.router_dual_wan', 'on') }}{% endraw %}` | your local LLM agent |

Rule 1 catches a full outage; rule 2 catches a router that has failed over
to a 4G/LTE backup connection (still "online", but worth avoiding for a
cloud LLM call). Adjust the entity IDs to whatever your router/connectivity
integration exposes.

## Speech engines (1.2.0) — one setting for the whole pipeline

The router also provides a **speech-to-text** and a **text-to-speech** engine,
both called **Conversation Router**. Put Conversation Router in all three
fields of a pipeline (conversation agent, speech-to-text, text-to-speech;
voice "Chosen by Conversation Router") and there is nothing else to set on
the pipeline: each request is heard and spoken by the engines in the speech
profile of the rule that is winning when it starts.

- Hearing: when you start speaking, the audio goes to the winning profile's
  speech-to-text engine, in that profile's language.
- Speaking: the reply goes to the winning profile's text-to-speech engine,
  language and voice. Home Assistant's TTS cache is keyed per engine/voice, so
  a cached reply in one voice is never replayed in another.
- `stt.conversation_router` and `tts.conversation_router` show the profile and
  engine currently in use.

Use either this or *managed pipelines* below on a given pipeline, not both:
a managed pipeline would have its router engines replaced by real ones.

## Speech profiles (1.1.0)

A conversation agent runs in the middle of an Assist pipeline: by the time
the router is asked, speech-to-text has already run, and text-to-speech is
fixed by the pipeline the satellite started. So engines can't be picked per
request. Instead the router keeps the pipelines it runs in **matched to the
rule that is currently winning**.

- **Managed pipelines** — tick the Assist pipelines (that use Conversation
  Router as their agent) the router may change. Unticked pipelines are never
  touched.
- **Speech profile for a rule** — for each rule, and for the default, pick a
  speech-to-text engine, a text-to-speech engine, their languages and a
  voice. The language and voice lists come from the engines themselves.
  Leave both engines empty and that rule leaves the pipelines alone.

The router watches the rule conditions. As soon as a different rule starts
winning, it rewrites the managed pipelines' STT/TTS settings, ready for the
next request; a request already in progress keeps the engines it started
with. The entity shows `speech_profile`, `managed_pipelines` and
`last_pipeline_switch`, and each switch fires a
`conversation_router_pipeline_switch` event.

Why it matters: with a cloud agent on cloud STT/TTS, an internet outage
makes the router pick your local agent — but the satellite still can't hear
or speak, because the pipeline's speech engines are in the cloud too. Give
the local rule a Whisper + Piper profile and the whole pipeline goes local.

Example:

| Profile | Agent | Speech-to-text | Text-to-speech |
|---|---|---|---|
| Rule 1 (online) | cloud LLM | Home Assistant Cloud | Home Assistant Cloud, a neural voice |
| Default (offline) | local LLM | faster-whisper | Piper |

## Fallback on failure

If the agent a rule picked fails (an error reply, an exception, or no answer
within 45 s), the same sentence is sent to the default agent instead, so you
hear an answer rather than an error. The entity's `last_fallback` attribute
and a `conversation_router_fallback` event record each one.

## Events

| Event | When |
|---|---|
| `conversation_router_pipeline_switch` | managed pipelines were switched to another speech profile |
| `conversation_router_fallback` | the chosen agent failed and the default agent answered |
| `gwen_request` / `gwen_response` | every routed request and its answer (for a learning/logging integration to consume; harmless if nothing listens) |

## Notes

- Conditions are evaluated with the same Jinja environment as the rest of
  Home Assistant — anything you can write in a template sensor works here.
- If a condition's template fails to render (bad entity ID, syntax error),
  that rule is skipped and logged as a warning rather than blocking the
  conversation.
- The agent fields only list entities in the `conversation` domain, so you
  always pick from agents Home Assistant already knows about.

## License

MIT — see [LICENSE](LICENSE).
