# How it works

```
 Claude Code (or any MCP client)                      default browser on the same computer
      | stdio                                               ^ opened by the client   |
      v                                                     |                        | HTTP + WebSocket
 mcp-voice-call (client, uvx) -- REST + API key --+         |                        v
                                                  v     +---+----------------------------------------+
                                        127.0.0.1:8765  | server (Python, no GPU)                    |
                                                        | REST /v1/calls...  WS /v1/calls/{id}/ws    |
                                                        | page /call/        /health                 |
                                                        | per call: VAD, turns, interruption, queues |
                                                        +------+--------------------------+----------+
                                                               v compose network only     v
                                                  stt (faster-whisper, GPU/CPU)  tts (Kokoro-82M, GPU/CPU)
```

## The parts

- **Client** (`client/`, on PyPI as `mcp-voice-call`). A small MCP server the agent starts over stdio. It has five
  tools (`call_user`, `say`, `listen`, `set_speech`, `hang_up`) and the `call-me` prompt. It opens the browser and
  hangs up when the session ends. Python 3.10 or newer, standard library only.
- **Server** (`server/`). One process. It serves the REST API for the client, the call page and its WebSocket. For each
  call it runs voice activity detection (Silero, on the CPU), decides when a turn ends, handles interruption, and keeps
  the queues of what to say and what was heard.
- **stt** (`speech/stt`). Turns 16 kHz audio into text with faster-whisper (Whisper large-v3).
- **tts** (`speech/tts`). Turns text into speech with Kokoro-82M, sentence by sentence, so the first sentence starts
  before the last is ready.

Only the server publishes a port, on `127.0.0.1`. `stt` and `tts` are reachable on the compose network only. The model
files are downloaded on first start into the `models` volume; the images hold none.

## A call

1. The agent calls `call_user`. The server makes the call and a one-time open ticket. The client opens
   `http://127.0.0.1:8765/call/#open.<call id>.<ticket>` in the browser. The ticket is in the URL fragment, so no request
   line or server log holds it, and it works once, within 60 seconds.
2. The page sends the ticket as its first WebSocket message, then removes the fragment from the address bar.
3. You click Answer. A browser needs a click before it plays sound, and the click is also what makes the join final.
4. The agent calls `listen`, then `say` and `listen` in turn. `say` speaks and then waits for your reply in the same
   tool call, because each tool call costs the agent a model step. Every tool returns within 100 seconds.
5. Your microphone audio goes to the server as 16 kHz PCM. The server finds where you start and stop talking, sends the
   utterance to `stt`, and hands the text to the agent. Speech from the agent comes back from `tts` and plays in the
   page.
6. The agent calls `hang_up`, or one of the end conditions in the README applies, and the page stops the microphone.

## Why a client and a server

The client runs on the agent's machine, so it can open your browser, and it dies with the agent's session, which ends
the call. The server holds the speech work and the call state. A later stage can point the same client at a server on
another machine.

## Limits

One live call per server. Ring time 120 s (up to 300). Call length 30 minutes. `say` up to 1000 characters and 20 a
minute. The heard queue keeps 20 utterances; older ones are dropped and counted. The settings are in the README's
configuration table.
