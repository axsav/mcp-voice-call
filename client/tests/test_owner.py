import os
import sys

import pytest
from mcp_voice_call.owner import claude_pid, platform_lookups


def walk(parents, names, cmdlines=None, start=100):
    cmdlines = cmdlines or {}
    return claude_pid(start_pid=start, parent_of=lambda p: parents[p], name_of=lambda p: names.get(p),
                      cmdline_of=lambda p: cmdlines.get(p))


def test_claude_exe_two_hops_up():
    parents = {100: 90, 90: 80, 80: 70}
    names = {100: "python.exe", 90: "uvx.exe", 80: r"C:\x\Claude.EXE", 70: "explorer.exe"}
    assert walk(parents, names) == 80


def test_node_with_a_claude_command_line():
    parents = {100: 90, 90: 80}
    names = {100: "python", 90: "node", 80: "bash"}
    assert walk(parents, names, {90: "node /usr/lib/claude-code/cli.js"}) == 90


def test_node_without_claude_is_skipped():
    parents = {100: 90, 90: 50}
    assert walk(parents, {100: "python", 90: "node"}, {90: "node server.js"}) is None


def test_none_found_when_the_chain_ends():
    assert walk({100: 90, 90: 1}, {100: "python", 90: "bash"}) is None


def test_a_cycle_is_none():
    assert walk({100: 90, 90: 100}, {100: "a", 90: "b"}) is None


def test_more_than_20_hops_is_none():
    parents = {i: i + 1 for i in range(100, 200)}
    names = {i: "x" for i in range(100, 200)}
    names[150] = "claude"
    assert walk(parents, names) is None


def test_a_lookup_that_raises_is_none():
    def boom(pid):
        raise OSError("gone")

    assert claude_pid(start_pid=100, parent_of=boom, name_of=lambda p: "x", cmdline_of=lambda p: "") is None
    assert claude_pid(start_pid=100, parent_of=lambda p: 1, name_of=boom, cmdline_of=boom) is None


def test_the_real_process_answers_none_or_an_int():
    pid = claude_pid()
    assert pid is None or isinstance(pid, int)


@pytest.mark.parametrize("cmdline,expected", [
    ("node /home/u/claude-tools/launcher.js", None),
    ("node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js", 90),
    ("node /usr/local/bin/claude", 90),
])
def test_node_matches_by_argv_token(cmdline, expected):
    assert walk({100: 90, 90: 50}, {100: "python", 90: "node"}, {90: cmdline}) == expected


def _chain(found_at):
    parents = {i: i + 1 for i in range(100, 200)}
    names = {i: "x" for i in range(100, 200)}
    names[100 + found_at] = "claude"
    return parents, names


def test_the_20_hop_limit_is_pinned():
    assert walk(*_chain(19)) == 119
    assert walk(*_chain(20)) is None


@pytest.mark.skipif(sys.platform != "win32" and not sys.platform.startswith("linux"), reason="windows and linux only")
def test_the_real_lookups_know_this_process():
    parent_of, name_of, _ = platform_lookups()
    assert parent_of(os.getpid()) == os.getppid()
    # Linux names a process after the program it ran: a console script such as `pytest` is named for itself
    # (comm is cut to 15 characters); Windows names it after python.exe.
    name = name_of(os.getpid()).lower()
    assert "python" in name or name == os.path.basename(sys.argv[0]).lower()[:15]
