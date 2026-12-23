import pytest
from mvc_server.config import MAX_PROMPT_CHARS, Settings, parse_public_url, split_bind


def test_defaults_are_the_spec_values():
    s = Settings()
    assert (s.bind, s.listen_languages, s.voice, s.stt_model) == ("127.0.0.1:8765", ("en",), "af_heart", "large-v3")
    assert (s.end_silence_ms, s.min_speech_ms, s.max_utterance_s, s.echo_guard_ms) == (900, 250, 60, 300)
    assert (s.max_live_calls, s.max_call_s, s.say_max_chars, s.say_per_minute, s.heard_keep, s.listen_wait_max_s) == (1, 1800, 1000, 20, 20, 30)
    assert (s.ring_timeout_default_s, s.ring_timeout_max_s, s.quiet_timeout_default_s, s.quiet_timeout_max_s) == (120, 300, 120, 300)
    assert (s.heartbeat_timeout_s, s.stt_url, s.tts_url) == (15.0, "http://stt:9200", "http://tts:9300")
    assert s.stt_timeout_s == 15
    assert (s.speaking_speed, s.listening) == ("normal", "accurate")

def test_settings_from_env():
    env = {"MVC_BIND": "0.0.0.0:9000", "MVC_LISTEN_LANGUAGES": "en, de", "MVC_VOICE": "bm_george",
           "MVC_STT_MODEL": "large-v3-turbo", "MVC_GLOSSARY": "merge, deploy", "MVC_END_SILENCE_MS": "1200",
           "MVC_MIN_SPEECH_MS": "300", "MVC_PRE_ROLL_MS": "100", "MVC_TAIL_MS": "100", "MVC_MAX_UTTERANCE_S": "30",
           "MVC_ECHO_GUARD_MS": "500", "MVC_VAD_THRESHOLD": "0.6",
           "MVC_MAX_LIVE_CALLS": "2", "MVC_MAX_CALL_S": "600", "MVC_RING_TIMEOUT_DEFAULT_S": "60",
           "MVC_RING_TIMEOUT_MAX_S": "200", "MVC_QUIET_TIMEOUT_DEFAULT_S": "90", "MVC_QUIET_TIMEOUT_MAX_S": "250",
           "MVC_HEARTBEAT_TIMEOUT_S": "20", "MVC_SAY_MAX_CHARS": "500", "MVC_SAY_PER_MINUTE": "10",
           "MVC_LISTEN_WAIT_MAX_S": "25", "MVC_HEARD_KEEP": "10", "MVC_PHONE_AWAY_S": "30",
           "MVC_PHONE_SILENCE_S": "3", "MVC_STT_TIMEOUT_S": "60",
           "MVC_STT_URL": "http://s:1", "MVC_TTS_URL": "http://t:2"}
    s = Settings.from_env(env)
    assert s == Settings(bind="0.0.0.0:9000", listen_languages=("en", "de"), voice="bm_george",
                         stt_model="large-v3-turbo", glossary="merge, deploy", end_silence_ms=1200,
                         min_speech_ms=300, pre_roll_ms=100, tail_ms=100, max_utterance_s=30,
                         echo_guard_ms=500, vad_threshold=0.6, max_live_calls=2, max_call_s=600,
                         ring_timeout_default_s=60, ring_timeout_max_s=200, quiet_timeout_default_s=90,
                         quiet_timeout_max_s=250, heartbeat_timeout_s=20.0, say_max_chars=500, say_per_minute=10,
                         listen_wait_max_s=25, heard_keep=10, phone_away_s=30, phone_silence_s=3.0, stt_timeout_s=60,
                         stt_url="http://s:1", tts_url="http://t:2")
    assert Settings.from_env({}) == Settings()

@pytest.mark.parametrize("env, var", [
    ({"MVC_END_SILENCE_MS": "300"}, "MVC_END_SILENCE_MS"),
    ({"MVC_END_SILENCE_MS": "2500"}, "MVC_END_SILENCE_MS"),
    ({"MVC_ECHO_GUARD_MS": "1500"}, "MVC_ECHO_GUARD_MS"),
    ({"MVC_ECHO_GUARD_MS": "-1"}, "MVC_ECHO_GUARD_MS"),
    ({"MVC_PHONE_SILENCE_S": "0"}, "MVC_PHONE_SILENCE_S"),
    ({"MVC_PHONE_SILENCE_S": "soon"}, "MVC_PHONE_SILENCE_S"),
    ({"MVC_HEARTBEAT_TIMEOUT_S": "0"}, "MVC_HEARTBEAT_TIMEOUT_S"),
    ({"MVC_STT_TIMEOUT_S": "4"}, "MVC_STT_TIMEOUT_S"),
    ({"MVC_STT_TIMEOUT_S": "301"}, "MVC_STT_TIMEOUT_S"),
    ({"MVC_STT_TIMEOUT_S": "slow"}, "MVC_STT_TIMEOUT_S"),
    ({"MVC_MAX_LIVE_CALLS": "two"}, "MVC_MAX_LIVE_CALLS"),
    ({"MVC_MAX_LIVE_CALLS": "0"}, "MVC_MAX_LIVE_CALLS"),
    ({"MVC_RING_TIMEOUT_DEFAULT_S": "301"}, "MVC_RING_TIMEOUT_DEFAULT_S"),
    ({"MVC_QUIET_TIMEOUT_DEFAULT_S": "0"}, "MVC_QUIET_TIMEOUT_DEFAULT_S"),
    ({"MVC_LISTEN_LANGUAGES": " , "}, "MVC_LISTEN_LANGUAGES"),
    ({"MVC_LISTEN_LANGUAGES": "en,xx"}, "MVC_LISTEN_LANGUAGES"),
    ({"MVC_LISTEN_LANGUAGES": "English"}, "MVC_LISTEN_LANGUAGES"),
    ({"MVC_STT_MODEL": "tiny"}, "MVC_STT_MODEL"),
    ({"MVC_SPEAKING_SPEED": "turbo"}, "MVC_SPEAKING_SPEED"),
    ({"MVC_LISTENING": "slow"}, "MVC_LISTENING"),
    ({"MVC_GLOSSARY": "merge, deploy, " * 25}, "MVC_GLOSSARY"),     # 375 characters
])
def test_a_bad_value_fails_the_start_naming_its_variable(env, var):
    with pytest.raises(ValueError, match=var) as e:
        Settings.from_env(env)
    assert "merge" not in str(e.value)                                  # the glossary itself is not in the error

def test_the_speech_choices_are_read_from_the_environment():
    s = Settings.from_env({"MVC_SPEAKING_SPEED": "fast", "MVC_LISTENING": "fast"})
    assert (s.speaking_speed, s.listening) == ("fast", "fast")

def test_a_bad_speech_choice_names_the_values():
    with pytest.raises(ValueError, match="MVC_SPEAKING_SPEED must be one of slow, normal, fast"):
        Settings(speaking_speed="turbo")
    with pytest.raises(ValueError, match="MVC_LISTENING must be one of fast, accurate"):
        Settings(listening="slow")

def test_the_glossary_may_be_as_long_as_the_listening_service_takes():
    assert len(Settings.from_env({"MVC_GLOSSARY": "x" * MAX_PROMPT_CHARS}).glossary) == MAX_PROMPT_CHARS
    with pytest.raises(ValueError):
        Settings.from_env({"MVC_GLOSSARY": "x" * (MAX_PROMPT_CHARS + 1)})


def test_data_dir_and_bind():
    assert Settings().data_dir == "/data"
    assert Settings.from_env({"MVC_DATA_DIR": "/srv/mvc"}).data_dir == "/srv/mvc"
    for bad in ("8765", "127.0.0.1", "127.0.0.1:x", ":8765", "127.0.0.1:0", "127.0.0.1:70000"):
        with pytest.raises(ValueError, match="MVC_BIND"):
            Settings(bind=bad)
    assert split_bind("[::1]:9000") == ("[::1]", 9000)


def test_whisper_language_codes_are_accepted():
    assert Settings.from_env({"MVC_LISTEN_LANGUAGES": "en, sr, de"}).listen_languages == ("en", "sr", "de")


def test_barge_in_ms_is_gone():
    assert not hasattr(Settings(), "barge_in_ms")
    assert Settings.from_env({"MVC_BARGE_IN_MS": "500"}) == Settings()


@pytest.mark.parametrize("url", ["http://192.168.1.50:8443", "https://192.168.1.50", "https://192.168.1.50:8443/",
                                 "https://192.168.1.50:8443/x", "https://u@192.168.1.50:8443", "https://:8443"])
def test_public_url_refuses_loose_forms(url):
    with pytest.raises(ValueError, match="MVC_PUBLIC_URL must be https://HOST:PORT"):
        Settings(public_url=url)


def test_public_url_needs_loopback_bind():
    with pytest.raises(ValueError, match="MVC_BIND must stay on loopback"):
        Settings(public_url="https://192.168.1.50:8443", bind="0.0.0.0:8765")


def test_public_url_port_matches_network_port():
    with pytest.raises(ValueError, match="MVC_NETWORK_PORT"):
        Settings(public_url="https://192.168.1.50:9443", network_port=8443)


def test_parse_public_url():
    assert parse_public_url("https://Voice.Example.com:8443") == (
        "https://voice.example.com:8443", "voice.example.com", 8443)


def test_network_defaults():
    s = Settings()
    assert (s.public_url, s.network_port, s.cert_port, s.caddy_url) == ("", 8443, 8080, "http://caddy:80")


@pytest.mark.parametrize("url", ["https://192.168.1.50?x:8443", "https://192.168.1.50#x:8443", "https://192.168.1.50 :8443",
                                 "https://19 2.168.1.50:8443", "https://[::1]:8443", "https://[fe80::1]:8443",
                                 "https://voice_host:8443", "https://192.168.1.50:8443 ", "https://a{b}:8443"])
def test_public_url_refuses_what_the_proxy_would_misread(url):
    with pytest.raises(ValueError, match="MVC_PUBLIC_URL must be https://HOST:PORT"):
        Settings(public_url=url, network_port=8443)


def test_public_url_with_port_443_drops_it_from_the_origin():
    assert parse_public_url("https://192.168.1.50:443") == ("https://192.168.1.50", "192.168.1.50", 443)
    Settings(public_url="https://192.168.1.50:443", network_port=443)
    with pytest.raises(ValueError, match="MVC_NETWORK_PORT"):
        Settings(public_url="https://192.168.1.50:443", network_port=8443)


def test_voice_must_be_a_kokoro_voice_id():
    assert Settings.from_env({"MVC_VOICE": "if_sara"}).voice == "if_sara"
    with pytest.raises(ValueError, match="MVC_VOICE"):
        Settings.from_env({"MVC_VOICE": "xf_bad"})


@pytest.mark.parametrize("model", ["base", "small", "medium", "large-v3-turbo", "large-v3"])
def test_every_model_the_stt_service_knows_is_accepted(model):
    assert Settings.from_env({"MVC_STT_MODEL": model}).stt_model == model


def test_the_speech_gap_is_read_and_cannot_be_negative():
    assert Settings().speech_gap_ms == 160
    assert Settings.from_env({"MVC_SPEECH_GAP_MS": "0"}).speech_gap_ms == 0
    with pytest.raises(ValueError, match="MVC_SPEECH_GAP_MS must not be negative"):
        Settings.from_env({"MVC_SPEECH_GAP_MS": "-20"})
