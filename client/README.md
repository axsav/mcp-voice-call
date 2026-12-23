# mcp-voice-call

Stdio MCP client for [mcp-voice-call](https://github.com/axsav/mcp-voice-call). It gives an agent five tools
(`call_user`, `say`, `listen`, `hang_up`, `set_speech`) and a `call-me` prompt, and opens the call page in your browser.

    claude mcp add --scope user voice -- uvx mcp-voice-call --key-file /path/to/data/client.key

Standard library only. `--server URL` changes the server (default `http://127.0.0.1:8765`).
