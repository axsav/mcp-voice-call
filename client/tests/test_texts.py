import json
import re

import pytest
from mcp_voice_call import texts
from mcp_voice_call.texts import INSTRUCTIONS, PROMPTS, TOOLS, call_me_text


def test_instructions_fit_the_client_cut():
    assert len(INSTRUCTIONS) <= 2000  # Claude Code cuts at about 2,048


def test_descriptions_fit():
    assert all(len(t["description"]) <= 1000 for t in TOOLS)


@pytest.mark.parametrize("phrase", [
    "not an approval", "merge", "deploy", "production write", "I need your go in the session for that",
    "One question at a time", "read it back", "hang up and call back", "No markdown", "One to three short sentences",
    "in the language of reply_language", 'returns "ringing"', "join_url",
    "browser"])
def test_instructions_carry_every_rule(phrase):
    assert phrase in INSTRUCTIONS


def test_tools_are_the_five_in_order():
    assert [t["name"] for t in TOOLS] == ["call_user", "say", "listen", "hang_up", "set_speech"]


def test_each_tool_has_exactly_the_three_keys():
    assert all(set(t) == {"name", "description", "inputSchema"} for t in TOOLS)


def test_schemas_refuse_unknown_arguments():
    assert all(t["inputSchema"]["additionalProperties"] is False for t in TOOLS)
    assert all(t["inputSchema"]["type"] == "object" for t in TOOLS)


def test_call_and_say_repeat_the_authority_rule():
    by_name = {t["name"]: t["description"] for t in TOOLS}
    for name in ("call_user", "say"):
        assert "never an approval" in by_name[name]
        assert "a merge, a deploy or a production write" in by_name[name]


def test_call_user_describes_the_browser_and_the_link_fallback():
    description = next(t["description"] for t in TOOLS if t["name"] == "call_user")
    assert "browser" in description and "not_opened" in description and "join_url" in description


def test_no_ring_receiver_or_operator_wording():
    everything = " ".join([INSTRUCTIONS, json.dumps(TOOLS), json.dumps(PROMPTS)]).lower()
    for banned in ("operator", "receiver", "delivered", "telegram", "serbian", "quiet hours", "reach tool"):
        assert banned not in everything, banned


def _schema(name):
    return next(t["inputSchema"] for t in TOOLS if t["name"] == name)


def test_call_user_schema():
    s = _schema("call_user")
    assert s["required"] == ["caller", "opening"]
    p = s["properties"]
    assert p["caller"] == {"type": "string", "minLength": 1, "maxLength": 80}
    assert p["opening"] == {"type": "string", "minLength": 1, "maxLength": 300}
    assert p["reason"] == {"type": "string", "maxLength": 200}
    assert p["ring_timeout_s"] == {"type": "integer", "minimum": 10, "maximum": 300, "default": 120}


def test_say_listen_and_hang_up_schemas():
    say = _schema("say")
    assert say["required"] == ["text"]
    assert say["properties"] == {"text": {"type": "string", "minLength": 1, "maxLength": 1000},
                                 "listen_s": {"type": "integer", "minimum": 0, "maximum": 90, "default": 30},
                                 "language": {"type": "string", "pattern": "^[A-Za-z]{2}([-_][A-Za-z0-9]{2,8})?$"}}
    listen = _schema("listen")
    assert "required" not in listen
    assert listen["properties"] == {"wait_s": {"type": "integer", "minimum": 0, "maximum": 90, "default": 30}}
    hang_up = _schema("hang_up")
    assert "required" not in hang_up
    assert hang_up["properties"] == {"farewell": {"type": "string", "maxLength": 1000}}


def test_call_me_text():
    assert call_me_text() == "Call me now using the voice tools. Follow the call instructions."
    assert call_me_text("  ") == call_me_text()
    assert call_me_text("the release") == (
        "Call me now using the voice tools. The call is about: the release. "
        "If more words followed the command, they belong to the topic too. Follow the call instructions.")


def test_call_me_text_strips_the_topic_and_warns_that_it_may_be_cut():
    text = call_me_text("  lets  ")
    assert "The call is about: lets. " in text
    assert "If more words followed the command, they belong to the topic too." in text


@pytest.mark.parametrize("name", ["say", "listen"])
def test_say_and_listen_describe_played(name):
    tool = next(t for t in TOOLS if t["name"] == name)
    assert "played" in tool["description"] and "stt_ms" in tool["description"]


def test_instructions_tell_the_agent_to_answer_a_wake_with_say():
    assert "If you are woken with words from the call after an Escape, answer on the call with say." in INSTRUCTIONS


def _item(text, before=False, seq=1):
    return {"seq": seq, "text": text, "language": "en", "before_escape": before}


def test_wake_text_quotes_the_words_and_keeps_the_rules():
    text = texts.wake_text([_item("stop and use sqlite")])
    assert '"stop and use sqlite"' in text
    assert "pressed Escape" in text and "say" in text and "not approval" in text and "transcript" in text


def test_wake_text_puts_words_from_before_escape_first():
    text = texts.wake_text([_item("after one", seq=2), _item("early words", before=True, seq=1)])
    assert 'Before Escape they had said: "early words".' in text
    assert text.index("early words") < text.index("after one")


def test_wake_text_normalises_and_caps_the_words():
    assert '"a b c"' in texts.wake_text([_item("a\n\n b\t c")])
    text = texts.wake_text([_item("x" * 5000)])
    quoted = text.split('said on the call: "', 1)[1].split('". ', 1)[0]
    assert len(quoted) <= 2000


def test_wake_text_caps_the_quoted_words_in_total_and_keeps_the_after_escape_words():
    text = texts.wake_text([_item("b" * 5000, before=True), _item("a" * 5000, seq=2)])
    assert text.count("a") >= 1000 and "Voice call: the user pressed Escape and then said" in text
    quoted = sum(len(q) for q in re.findall(r'"([ab]+)"', text))
    assert quoted <= 2000
    assert '"' + "a" * 2000 + '"' in text


def test_wake_text_gives_earlier_talk_what_the_after_escape_words_leave():
    text = texts.wake_text([_item("b" * 5000, before=True), _item("a" * 500, seq=2)])
    assert '"' + "b" * 1500 + '"' in text and '"' + "a" * 500 + '"' in text


def test_say_explains_interrupted_and_words_over_speech():
    say = next(t for t in TOOLS if t["name"] == "say")["description"]
    assert "heard_over_speech" in say and "the user cut in" not in say
    assert "Interrupt button" in say and "Escape" in say
    assert "your own voice coming back" in say


def test_instructions_explain_words_over_speech():
    assert "heard_over_speech" in INSTRUCTIONS and "carry on" in INSTRUCTIONS
    assert "your own voice coming back" in INSTRUCTIONS


def test_wake_text_notes_words_over_the_cue():
    note = "Some of it was said while the cue was playing, so it may be someone else nearby."
    over = dict(_item("hold on"), over_speech=True)
    assert note in texts.wake_text([over])
    assert note not in texts.wake_text([_item("hold on")])


def test_instructions_no_longer_say_plain_english():
    from mcp_voice_call.texts import INSTRUCTIONS
    assert "plain English" not in INSTRUCTIONS and "reply_language" in INSTRUCTIONS


def test_say_and_call_user_take_a_language():
    from mcp_voice_call.texts import TOOLS
    for tool in TOOLS:
        if tool["name"] in ("say", "call_user"):
            assert tool["inputSchema"]["properties"]["language"]["pattern"] == "^[A-Za-z]{2}([-_][A-Za-z0-9]{2,8})?$"
            assert "language" in tool["description"]


def test_background_instructions_fit_and_carry_the_speaking_rules():
    text = texts.INSTRUCTIONS_BACKGROUND
    assert len(text) <= 2000
    for phrase in ("reply_language", "start listen again", "details are in the chat", "longer than a minute",
                   "one sentence", "not an approval", "I need your go in the session for that", "not_opened", "Escape"):
        assert phrase in text, phrase
    assert "every reply" not in text


def test_background_tools_keep_the_five_and_say_does_not_wait():
    assert [t["name"] for t in texts.TOOLS_BACKGROUND] == ["call_user", "say", "listen", "hang_up", "set_speech"]
    assert all(len(t["description"]) <= 1000 for t in texts.TOOLS_BACKGROUND)
    assert [t["inputSchema"] for t in texts.TOOLS_BACKGROUND] == [t["inputSchema"] for t in TOOLS]
    by_name = {t["name"]: t["description"] for t in texts.TOOLS_BACKGROUND}
    assert "without waiting for a reply" in by_name["say"] and "listen_s is ignored" in by_name["say"]
    assert "background" in by_name["listen"] and "/tasks" in by_name["listen"]
    assert texts.ALREADY_LISTENING in by_name["listen"] or "already listening" in by_name["listen"]
    for name in ("call_user", "say"):
        assert "never an approval" in by_name[name]


def test_background_texts_say_an_ended_result_ends_the_listening_and_promise_no_ringing():
    listen = {t["name"]: t["description"] for t in texts.TOOLS_BACKGROUND}["listen"]
    assert 'unless it is "ended": the call is over' in texts.INSTRUCTIONS_BACKGROUND
    assert 'except after "ended"' in listen and "do not listen again" in listen
    assert '"ringing"' not in listen and '"ringing"' not in texts.INSTRUCTIONS_BACKGROUND  # it waits through the ring


def test_old_era_texts_are_unchanged():
    assert "wait up to listen_s seconds" in {t["name"]: t["description"] for t in TOOLS}["say"]
    assert "every reply" not in INSTRUCTIONS and "start listen again" not in INSTRUCTIONS
    assert "hang up and call back" in INSTRUCTIONS


def test_set_speech_describes_each_setting_with_its_values():
    for tools in (TOOLS, texts.TOOLS_BACKGROUND):
        text = next(t["description"] for t in tools if t["name"] == "set_speech")
        for phrase in ("speed", "slow, normal, fast", "pace", "short, normal, long", "listening", "fast, accurate",
                       "only when the user asks", "speech"):
            assert phrase in text, phrase


def test_set_speech_carries_the_whole_rule_for_changing_a_setting():
    for tools in (TOOLS, texts.TOOLS_BACKGROUND):
        text = next(t["description"] for t in tools if t["name"] == "set_speech")
        assert "only when the user asks for it on the call" in text
        assert "say in one short sentence what changed" in text
        assert len(text) <= 1000
