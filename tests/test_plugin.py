"""Static checks of the Claude Code plugin files. The repository root is the plugin root."""
import json
import re
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
HOOKS = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
SUBCOMMANDS = {"watch", "rearm", "escape", "prompt", "adopt"}


def _handlers():
    for event, groups in HOOKS.items():
        for group in groups:
            for handler in group["hooks"]:
                yield event, group, handler


def test_plugin_version_matches_the_client():
    client = tomllib.loads((ROOT / "client" / "pyproject.toml").read_text(encoding="utf-8"))
    assert PLUGIN["version"] == client["project"]["version"]


def test_matchers_cover_the_plugin_and_the_manual_tool_names():
    matchers = [g["matcher"] for e, g, _ in _handlers() if e in ("PreToolUse", "PostToolUse")]
    assert matchers
    for matcher in matchers:
        assert re.fullmatch(matcher, "mcp__plugin_mcp-voice-call_voice__say"), matcher
        assert re.fullmatch(matcher, "mcp__voice__say"), matcher
        assert not re.fullmatch(matcher, "mcp__voice__hang_up"), matcher


def test_every_hook_runs_a_known_subcommand():
    seen = set()
    for _, _, h in _handlers():
        assert h["command"] == "uvx"
        assert h["args"][-1] in SUBCOMMANDS
        seen.add(h["args"][-1])
    assert seen == SUBCOMMANDS


def test_rewake_hooks_outlast_a_call():
    rewake = [h for _, _, h in _handlers() if h.get("asyncRewake")]
    assert rewake
    assert all(h["timeout"] >= 1900 for h in rewake)


def test_the_mcp_server_is_inline_and_the_key_file_is_required():
    voice = PLUGIN["mcpServers"]["voice"]
    assert voice["command"] == "uvx"
    assert "${user_config.key_file}" in voice["args"]
    assert PLUGIN["userConfig"]["key_file"]["required"] is True


def test_the_repo_has_no_root_mcp_json():
    assert not (ROOT / ".mcp.json").exists()


def _group(event, subcommand):
    for e, g, h in _handlers():
        if e == event and h["args"][-1] == subcommand:
            return g, h
    raise AssertionError((event, subcommand))


NAMES = ("mcp__plugin_mcp-voice-call_voice__{}", "mcp__voice__{}")


def test_every_uvx_command_is_quiet():
    for _, _, h in _handlers():
        assert h["args"][0] == "--quiet", h
    assert PLUGIN["mcpServers"]["voice"]["args"][0] == "--quiet"


def test_watch_matches_call_user_say_and_listen_not_hang_up():
    matcher = _group("PostToolUse", "watch")[0]["matcher"]
    for name in NAMES:
        for tool in ("call_user", "say", "listen"):
            assert re.fullmatch(matcher, name.format(tool)), (matcher, tool)
        assert not re.fullmatch(matcher, name.format("hang_up"))


def test_rearm_matches_say_and_listen_not_call_user_or_hang_up():
    matcher = _group("PreToolUse", "rearm")[0]["matcher"]
    for name in NAMES:
        for tool in ("say", "listen"):
            assert re.fullmatch(matcher, name.format(tool)), (matcher, tool)
        for tool in ("call_user", "hang_up"):
            assert not re.fullmatch(matcher, name.format(tool)), (matcher, tool)


def test_watch_rearm_and_prompt_are_the_rewake_hooks():
    for event, sub in (("PostToolUse", "watch"), ("PreToolUse", "rearm"), ("UserPromptSubmit", "prompt")):
        h = _group(event, sub)[1]
        assert h["asyncRewake"] is True and h["timeout"] >= 1900
    assert {h["args"][-1] for _, _, h in _handlers() if h.get("asyncRewake")} == {"watch", "rearm", "prompt", "adopt"}


def test_escape_is_short_and_prompt_is_not_a_plain_async_hook():
    escape = _group("Interrupt", "escape")[1]
    prompt = _group("UserPromptSubmit", "prompt")[1]
    assert escape["timeout"] <= 10 and not escape.get("asyncRewake")
    assert prompt["asyncRewake"] is True and prompt["timeout"] >= 1900
    assert "async" not in prompt


def test_adopt_runs_on_resume_clear_and_compact_not_startup():
    group, h = _group("SessionStart", "adopt")
    for source in ("resume", "clear", "compact"):
        assert re.fullmatch(group["matcher"], source), source
    assert not re.fullmatch(group["matcher"], "startup")
    assert h["asyncRewake"] is True and h["timeout"] >= 1900 and "async" not in h


def test_the_interrupt_hook_matches_the_user():
    assert _group("Interrupt", "escape")[0]["matcher"] == "user"


def test_plugin_license_and_server_url_default():
    assert PLUGIN["license"] == "Apache-2.0"
    assert PLUGIN["userConfig"]["server_url"]["default"] == "http://127.0.0.1:8765"


def test_ca_file_is_an_optional_file_setting_passed_to_the_client():
    ca = PLUGIN["userConfig"]["ca_file"]
    assert ca["type"] == "file" and ca["title"] == "Root certificate" and not ca.get("required")
    args = PLUGIN["mcpServers"]["voice"]["args"]
    assert "--ca-file=${user_config.ca_file}" in args  # one argument: an empty value cannot swallow the next flag


def test_ca_file_defaults_to_empty_so_it_is_never_left_unresolved():
    assert PLUGIN["userConfig"]["ca_file"]["default"] == ""
