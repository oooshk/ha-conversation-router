"""Constants for Conversation Router."""

DOMAIN = "conversation_router"

CONF_DEFAULT_AGENT = "default_agent"
CONF_RULES = "rules"
CONF_CONDITION = "condition"
CONF_AGENT = "agent"

MAX_RULES = 3

# Speech profiles (1.1.0).
#
# A conversation agent runs in the middle of an Assist pipeline: speech-to-text
# has already happened when the router is asked, and text-to-speech is fixed by
# the pipeline the satellite started. So the router cannot pick engines per
# request. What it can do is keep the pipelines it runs in matched to the rule
# that is currently winning: each rule (and the default) can carry a speech
# profile, and whenever the winning rule changes the router rewrites the STT /
# TTS settings of the pipelines ticked under "managed pipelines".
#
# The classic case: a cloud agent with cloud STT/TTS while online, and a local
# agent with local Whisper/Piper when the internet drops - without that switch
# the local agent is chosen but the satellite can neither hear nor speak.
CONF_PIPELINES = "pipelines"  # list of assist pipeline ids the router manages
CONF_SPEECH = "speech"  # profile dict, stored on each rule
CONF_DEFAULT_SPEECH = "default_speech"  # profile dict for the default agent

CONF_STT_ENGINE = "stt_engine"
CONF_STT_LANGUAGE = "stt_language"
CONF_TTS_ENGINE = "tts_engine"
CONF_TTS_LANGUAGE = "tts_language"
CONF_TTS_VOICE = "tts_voice"

PROFILE_DEFAULT = "default"

EVENT_PIPELINE_SWITCH = "conversation_router_pipeline_switch"
