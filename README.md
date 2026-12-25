# mcp-voice-call

Let your coding agent call you.

When an agent needs a decision, or has something to report, it uses an MCP tool. A call page opens in your browser. You
click Answer, and the two of you talk through your computer's microphone and speakers. Your speech becomes text for
the agent, and the agent's text becomes speech for you. Listening and speaking run on your own computer, in Docker,
on an NVIDIA GPU, on an Intel GPU (Linux) or, more slowly, on the CPU.

![The call page](docs/images/call-page.png)

It is built and tested with [Claude Code](https://claude.com/claude-code). Any MCP client that starts stdio servers
works the same way. It runs on one computer by default; the [network version](#network-version) adds phones and
other computers on your home network.

## Requirements

Every setup needs Docker Compose 2.24 or newer, [uv](https://docs.astral.sh/uv/) (it runs the client with `uvx`) and a
browser with a microphone (Chrome, Firefox and Edge work).

**GPU setup** (the default):

- An NVIDIA GPU with at least 8 GB of VRAM and CUDA 12.8 drivers (RTX 50xx cards need them).
- About 6 GB of free RAM for the speech services.
- Windows: Docker Desktop with WSL2 and a current NVIDIA driver. Linux: Docker with the NVIDIA Container Toolkit.

**CPU setup** (no GPU needed):

- About 3 GB of free RAM for the speech services (they peaked at about 2.7 GB during calls).
- Answers are slower than on a GPU (see "Choose a setup").
- Docker Desktop (Windows, macOS) or Docker (Linux). The images also run on arm64, such as Apple silicon.

**Intel setup** (Linux with an Intel GPU):

- Linux on x86-64 with Docker Engine, and an Intel GPU that Linux shows under `/dev/dri`: Xe graphics or newer, which
  means an 11th-generation Core processor (Tiger Lake) or later, a Core Ultra, or an Arc card. Older Intel graphics
  are not supported by the driver in the image; use the CPU setup there.
- Windows and macOS cannot run it, and neither can Docker Desktop on Linux: Docker Desktop does not pass `/dev/dri`
  into containers.
- About 4 GB of free RAM for listening and 2 GB for speaking (measured during calls on one laptop).
- Listening takes about 20 s to start and about 35 s the first time (measured on one laptop): the GPU prepares
  itself for the model at every start, and the first start also compiles it.
- A processor without an integrated GPU uses the CPU setup.

## Choose a setup

The default setup runs listening and speaking on an NVIDIA GPU. Without a GPU, add `compose.cpu.yaml`. On Linux with
an Intel GPU, add `compose.intel.yaml`:

```
docker compose up -d                                              # GPU setup
docker compose -f compose.yaml -f compose.cpu.yaml up -d          # CPU setup
docker compose -f compose.yaml -f compose.intel.yaml up -d        # Intel setup
```

If you are staying on the CPU setup, put these two lines in `.env`, and plain `docker compose` commands use it (they
work on every OS):

```
COMPOSE_PATH_SEPARATOR=:
COMPOSE_FILE=compose.yaml:compose.cpu.yaml
```

Without them, every `docker compose` command in this README needs `-f compose.yaml -f compose.cpu.yaml`.

To go back to the GPU setup, remove the `COMPOSE_FILE` line and run `docker compose up -d`.

The Intel setup also needs the group id of the GPU's render node, the output of `stat -c %g /dev/dri/renderD128`.
Compose refuses every command of this setup without it and says so. If you are staying on the Intel setup, put these
three lines in `.env`, with your number in the last:

```
COMPOSE_PATH_SEPARATOR=:
COMPOSE_FILE=compose.yaml:compose.intel.yaml
MVC_RENDER_GID=990
```

To leave the Intel setup, change or remove the `COMPOSE_FILE` line as above. `MVC_RENDER_GID` can stay; the other
setups do not read it.

- **GPU setup:** the `large-v3` listening model on the GPU. The most accurate and the fastest to answer.
- **CPU setup:** the `small` listening model on the CPU, and the speaking model on the CPU. Understanding one turn
  takes about 1-2 seconds on a typical machine. `MVC_STT_MODEL=large-v3-turbo` can be more accurate, but a short
  turn then takes about 3-4 seconds, a long one about 10, and it needs about 2 GB more RAM. The first start
  downloads about 0.5 GB for `small`.
- **Intel setup:** the `large-v3-turbo` listening model on the Intel GPU, and the speaking model on four CPU threads
  (`MVC_TTS_THREADS`). On the one machine it was measured on, a laptop with a recent Intel Core Ultra chip, a short
  turn was understood in under half a second (0.3-0.45 s), and the first sound of an answer came after 0.25-0.5 s for
  a short first sentence. A sentence over 100 characters is spoken in parts, cut at a comma or semicolon when it has
  one. The first start downloads about 1 GB of models, then compiles them (about 35 s for listening on that machine).
  If the GPU cannot be used, listening runs on the CPU and the log says why (see "Troubleshooting").

## Network version

One voice server for the home: other computers run the agent against it, and a call can be answered on a phone. The
server stays on `127.0.0.1`; a proxy (Caddy) takes connections from the network and makes them HTTPS with a
certificate authority of its own, made on the first start. Add `compose.network.yaml` to your setup:

```
docker compose -f compose.yaml -f compose.network.yaml up -d                          # GPU setup
docker compose -f compose.yaml -f compose.cpu.yaml -f compose.network.yaml up -d      # CPU setup
docker compose -f compose.yaml -f compose.intel.yaml -f compose.network.yaml up -d    # Intel setup
```

To stay on it, put the files in `COMPOSE_FILE` in `.env` as under "Choose a setup", adding `compose.network.yaml`.

Set three things in `.env` (see the table under "Configuration"):

- `MVC_PUBLIC_URL`: required, such as `https://192.168.1.50:8443`. Its host is the name the certificate is made for;
  links and QR codes use it. `MVC_BIND` must stay on loopback.
- `MVC_NETWORK_PORT` (`8443`) and `MVC_CERT_PORT` (`8080`): the ports the proxy publishes on your network. The port in
  `MVC_PUBLIC_URL` must equal `MVC_NETWORK_PORT`. With port 443 the links omit it (`https://192.168.1.50`).

Give the server's computer a fixed address in your router. If the address changes, set the new `MVC_PUBLIC_URL` and
restart; the root stays the same, so devices need no new setup. Other computers that run an agent must also change
`server_url` in their plugin settings to the new address.

To go back to the plain version, remove `compose.network.yaml` from your setup and delete `MVC_PUBLIC_URL` from `.env`.
Otherwise the page offers Move to phone with a link that leads nowhere.

The root certificate lives in the `caddy-data` volume. Removing that volume (for example with `docker compose down -v`)
makes a new root, and every device must then be set up again.

**A key for each computer that runs an agent.** Keys are created on the server's computer:

```
docker compose exec server mvc-keys add laptop
```

It prints the key once. Copy it to that computer as a file, and give the plugin (or `uvx mcp-voice-call`) the
settings `server_url` (the `MVC_PUBLIC_URL`), `key_file` (that file) and `ca_file` (the root certificate, below).
`mvc-keys list` shows the keys by name; `mvc-keys revoke laptop` ends one at once.

**Trust the certificate on each device, once.** On the server's computer open `http://127.0.0.1:8765/setup`: it shows
a QR code, the certificate's SHA-256 fingerprint and these steps (it answers only on that computer).

- iPhone: scan the code, open the link in Safari and allow the download. Settings, Profile Downloaded, Install. Then
  **Settings, General, About, Certificate Trust Settings: turn the root on.** Without that last step the call page is
  still refused.
- Android: open the call link and tap Advanced, then Proceed. Or install the root so the warning does not come back:
  Settings, Security, Encryption and credentials, Install a certificate, CA certificate.
- Another computer: download `http://192.168.1.50:8080/root.crt`, put its path in `ca_file`, and install it in the
  system or browser trust store so the call page opens without a warning.

## Quick start

These commands start the GPU setup, which needs an NVIDIA GPU. Without one, first put the lines for the CPU or the
Intel setup in `.env` (see "Choose a setup" above), right after the `cp` line below.

```
git clone https://github.com/axsav/mcp-voice-call && cd mcp-voice-call
cp .env.example .env
mkdir data
docker compose up -d
```

**To build the images yourself** instead of downloading the published ones, use
`docker compose up -d --build` (CPU setup: `docker compose -f compose.yaml -f compose.cpu.yaml up -d --build`;
Intel setup: the same with `compose.intel.yaml`), which builds them from the source in this folder.

Make the `data` folder yourself, before the first `docker compose up`. Otherwise Docker creates it as root.

The first start downloads the listening and the speaking model into a Docker volume: about 3.5 GB together on the
GPU setup, and about 1 GB on the CPU setup or the Intel setup. This can take several minutes or longer on a slow
connection; the health checks allow up to an hour for it. Check with `docker compose ps`: all three services should
be `healthy`.

After an upgrade that adds languages, the first start downloads the new voices once, so the host needs network access
then; until they are downloaded the `tts` service does not start.

On its first start the server writes an API key to `data/client.key`. The key is never on the command line, only the
**absolute path** of that file.

### Setup with the plugin (Escape to talk)

In Claude Code:

```
/plugin marketplace add axsav/mcp-voice-call
/plugin install mcp-voice-call@mcp-voice-call
```

Claude Code asks for the key file (the absolute path of `data/client.key`) and the server address (the default is
fine). The plugin adds the voice tools and the hooks for [Escape on a call](#escape-on-a-call).

If you set the client up by hand before, remove that first, so the tools are not registered twice:

```
claude mcp remove voice -s user
```

(Leave out `-s user` if you added it to one project only.)

After you update the plugin or the client, restart Claude Code fully. `/reload-plugins` does not restart a voice client
that is already running, so the old one keeps serving the tools.

### Setup without Escape to talk

Register the client with your agent, giving the **absolute path** of the key file. `--scope user` makes the tools
available in every folder; without it Claude Code registers them for the current folder only.

PowerShell:

```
claude mcp add --scope user voice -- uvx mcp-voice-call --key-file "$PWD\data\client.key"
```

cmd:

```
claude mcp add --scope user voice -- uvx mcp-voice-call --key-file "%CD%\data\client.key"
```

Git Bash (the client turns `/f/...` into `F:/...`):

```
claude mcp add --scope user voice -- uvx mcp-voice-call --key-file "$PWD/data/client.key"
```

bash on Linux or macOS:

```
claude mcp add --scope user voice -- uvx mcp-voice-call --key-file "$PWD/data/client.key"
```

The key file path must be absolute: `$PWD` and `%CD%` give one when you run the line in the `mcp-voice-call` folder.

**To run the client from a checkout** instead of from PyPI, use this,
with the checkout's absolute path in both places (in PowerShell or cmd a Windows path such as
`C:\Users\you\mcp-voice-call`, quoted as above). The Git Bash and Linux form:

```
claude mcp add --scope user voice -- uvx --from /absolute/path/to/mcp-voice-call/client mcp-voice-call --key-file /absolute/path/to/mcp-voice-call/data/client.key
```

Start a new Claude Code session, then ask: "Call me and tell me you are ready." Claude Code inside WSL2 is best effort: the client opens
the page with `wslview` or `explorer.exe`.

### Linux

The server runs as the user `MVC_UID:MVC_GID` from `.env` (default 1000:1000), so that `data/` and the key file are
yours. If `id -u` or `id -g` print something else, uncomment `MVC_UID` and `MVC_GID` in `.env` and set them. If the
data folder is not writable, the server stops with a clear start-up error saying so. Docker Desktop on Windows and
macOS needs nothing.

### Test your setup

From the repo root (the paths are relative) and with the stack healthy, this makes a loopback call without a browser and prints one `PASS` or `FAIL` line:

```
uv run --with websockets --with numpy tools/smoke.py --key-file data/client.key
```

The server address is the first argument (default `http://127.0.0.1:8765`).

## Escape on a call

With the plugin installed, press Escape in Claude Code while the agent is on a call. The agent stops, the call stays
open, and you hear a short spoken cue. The page says it is waiting for you. Say what you want; the agent wakes up with
your words and carries on. Typing still works: if you type instead, the call page shows "Agent is working…".

## Background calls

With Claude Code 2.1.304 or newer, the line stays open while the agent works. `listen` runs as a background task, so
the agent keeps editing and running tests during the call, and the chat is never held by a voice tool. When you speak,
your words wake the agent if it is idle, or reach it at its next step. You can also type in the chat at any time; plain
Enter is enough, with no Escape or Ctrl+Enter.

The agent speaks only when it matters: when you speak or wait for an answer, or when its work needs your attention (a
decision, a warning, a caveat). Otherwise it stays quiet and the work goes on in the chat. It keeps what it says short
and leaves details, code and lists in the chat. Expect a short heads-up before work that takes more than a minute, and
one sentence when what you asked for is done.

- Escape stops the agent's work but not the background listen: the line stays open, you hear the stop cue, and your
  next words reach the agent once.
- To stop the background listen yourself, open `/tasks`. The call stays open; the agent's next `listen` resumes it.
- Older Claude Code, and other MCP clients, keep today's behaviour: `listen` and `say` wait for the reply.
- A working call can run long. `MVC_MAX_CALL_S` (default 1800 seconds) is the longest call; you may want to raise it.
  The agent being quiet does not end a background call.

## `/call-me`

The client offers an MCP prompt, shown in Claude Code as `/mcp__voice__call-me`. With the plugin installed, the prompt appears in the `/` menu under the
plugin's name (type `/call-me` to find it). For a shorter name, create
`~/.claude/commands/call-me.md` with this content:

```
Use the voice tools to call me now. $ARGUMENTS
```

Then `/call-me about the failing test` makes the agent call you. With the built-in prompt, quote a multi-word topic
(`/mcp__voice__call-me "the failing test"`), or use the `/call-me` alias above, which receives the whole text.

## The call page

The page opens by itself when the agent calls. When your default browser is Edge, Chrome, Brave, Vivaldi or Chromium,
it opens in its own window, which closes itself a few seconds after the call ends, but stays open to show an error;
with another browser, and under WSL, it opens as a tab. On Linux without a display, or if opening fails, the agent shows you the link instead.

- Light and dark themes, following your system, with a toggle.
- A Speech panel: a voice chooser with a Preview button, grouped by language, and the speech settings below.
- Speaking over the agent: while it speaks, the microphone stays open. Your words reach the agent when it finishes
  speaking, marked as said over its speech, and it decides whether they were meant for it. Its own voice from your
  speakers is recognised and dropped. Interrupt on the page, or Escape in Claude Code, stops it at once.
  Words you say while the agent is still preparing its answer come back the same way, with that answer.
- Push to talk: your turn is the time you hold the button, or the Space bar when no control has focus.

### Speech settings

The Speech panel on the call page also sets three things for the call. Speed and listening start with the agent's next
sentence or your next turn. The wait applies at once, also to a pause in progress. A change never cuts the sentence being
spoken and never drops what was heard.

- Speaking speed: Slower, Normal or Faster.
- Wait before answering: Short, Normal or Long, how long the agent waits after you stop talking before it answers.
  Normal is `MVC_END_SILENCE_MS`.
- Listening: Faster or More accurate, how much effort goes into recognising your words. On the Intel setup the GPU
  always recognises the faster way, which was as accurate there in our checks and cannot get stuck on a short word.

The browser remembers your choices, voice included, and sends them again when it opens a call that nobody has
answered yet. A page that joins a call already answered, such as a phone the call moves to or a reloaded page, shows
the call's choices instead and remembers those.
When a page takes a call back or reconnects after a drop, it sends only what you changed on it meanwhile and shows the
call's choices for the rest. The defaults for a call with no choice are `MVC_SPEAKING_SPEED` (`normal`) and
`MVC_LISTENING` (`accurate`) in `.env`; the wait always starts at Normal. Which listening model is used stays a
start-up setting.

The agent can change the three choices itself with its `set_speech` tool when you ask for it on the call ("speak
slower"), and the panel follows.

## Languages

By default only English is listened for and spoken. Put more codes in `MVC_LISTEN_LANGUAGES` to be heard in them.
The agent answers in your language when it can speak it: English, Spanish, French, Italian, Portuguese (Brazilian)
and Hindi, as far as they are in your list. The Intel setup speaks the same six: English, Spanish, French, Italian,
Portuguese (Brazilian) and Hindi. Other languages in the list, such as Serbian, are heard and
transcribed but not spoken: the agent then answers in the first speakable language of the list. The agent sees
`reply_language` in the results of say and listen, and may name a `language` for a `say` or for the opening of `call_user`; a
language the call cannot speak is refused with the list of those it can.

Japanese and Mandarin are not spoken yet (their pronunciation packages add about 580 MB, measured on the CPU image).

## Configuration

Copy `.env.example` to `.env`, uncomment a line, then run `docker compose up -d` again. The defaults are shown.

| Variable | Default | Meaning |
|---|---|---|
| `MVC_VERSION` | `0.1.1` | Image tag, and the version the services report. |
| `MVC_BIND` | `127.0.0.1:8765` | Where the server is reached, as `IP:port` (an IP address, not a host name: compose publishes the port on it). Keep it on loopback; for other devices use the [network version](#network-version). |
| `MVC_DATA_DIR` | `/data` | Inside the container: where the server keeps `keys.json` and `client.key`. Leave it at `/data`; compose maps `./data` there. |
| `MVC_STT_URL` | `http://stt:9200` | Address of the listening service on the compose network. |
| `MVC_TTS_URL` | `http://tts:9300` | Address of the speaking service on the compose network. |
| `MVC_PUBLIC_URL` | empty | The network address, `https://HOST:PORT` such as `https://192.168.1.50:8443`, where phones and other computers reach the server through the proxy. Empty: this computer only. `MVC_BIND` must stay on loopback when it is set. |
| `MVC_NETWORK_PORT` | `8443` | The port the proxy publishes on the network; the port in `MVC_PUBLIC_URL` must equal it. |
| `MVC_CERT_PORT` | `8080` | The port the root certificate is downloaded from (plain HTTP). The setup page itself is only on `http://127.0.0.1:8765/setup`. |
| `MVC_CADDY_URL` | `http://caddy:80` | The proxy's address on the compose network, as the setup page reaches it. |
| `MVC_UID`, `MVC_GID` | `1000`, `1000` | The user the server runs as (Linux: your `id -u`, `id -g`). Read by compose only. |
| `MVC_RENDER_GID` | none (Intel setup: required) | The group id of the Intel GPU's render node, the output of `stat -c %g /dev/dri/renderD128`. Read by compose only; the Intel setup does not start without it. |
| `MVC_LISTEN_LANGUAGES` | `en` | Languages you may speak, comma separated codes; the first is the default. The agent answers in the language you speak when it can speak it; the first of them it can speak is where it starts and its fallback (see Languages). |
| `MVC_VOICE` | `af_heart` | The agent's voice: any Kokoro voice id. It sets the default voice of its own language only; the other languages keep their default, and the call page can change each. |
| `MVC_STT_MODEL` | `large-v3` (GPU setup), `small` (CPU setup) or `large-v3-turbo` (Intel setup) | `base`, `small`, `medium`, `large-v3-turbo` or `large-v3`. |
| `MVC_STT_COMPUTE` | `int8_float16` (GPU setup) or `int8` (CPU setup) | `int8_float16`, `float16`, `int8`, `int8_float32` or `float32`; on the CPU only `int8`, `int8_float32` or `float32`. Does not apply to the Intel setup, whose models are int8. |
| `MVC_STT_DEVICE` | `gpu` | Intel setup only: where listening runs, `gpu` or `cpu` (for a machine whose GPU misbehaves). |
| `MVC_STT_TIMEOUT_S` | `15` (GPU setup) or `60` (CPU and Intel setups) | How long the server waits for one transcription, 5 to 300 seconds. A slower listening model on the CPU may need more. |
| `MVC_TTS_THREADS` | `4` | Intel setup only: the CPU threads speech is computed on, 1 to 64. |
| `MVC_SPEAKING_SPEED` | `normal` | How fast the agent speaks: `slow`, `normal` or `fast`. The call page can change it during a call. |
| `MVC_LISTENING` | `accurate` | `fast` or `accurate`. The call page can change it during a call. |
| `MVC_GLOSSARY` | empty | Words to expect (names, jargon), at most 300 characters. |
| `MVC_MODELS_DIR` | `/models` | Where the speech services keep the downloaded models. |
| `MVC_SKIP_LOAD` | `0` | Start speech services without models. For tests and builds only. |
| `MVC_END_SILENCE_MS` | `900` | Silence that ends your turn, 500 to 2000. |
| `MVC_MIN_SPEECH_MS` | `250` | How much speech opens your turn. A shorter sound is passed over. |
| `MVC_SPEECH_GAP_MS` | `160` | A dip this long inside a word, as in "cats" or "it", still counts as one word. `0` asks for unbroken speech. |
| `MVC_PRE_ROLL_MS` | `200` | Audio kept from before speech was detected. |
| `MVC_TAIL_MS` | `200` | Audio kept after speech ended. |
| `MVC_MAX_UTTERANCE_S` | `60` | Longest single utterance. |
| `MVC_ECHO_GUARD_MS` | `300` | Speech heard this long after the agent stops still counts as over its speech, and may be its echo, 0 to 1000. |
| `MVC_VAD_THRESHOLD` | `0.5` | Speech detector threshold, 0 to 1; higher is stricter. |
| `MVC_MAX_LIVE_CALLS` | `1` | Calls live at once. |
| `MVC_MAX_CALL_S` | `1800` | Longest call, seconds. |
| `MVC_RING_TIMEOUT_DEFAULT_S` | `120` | How long a call rings by default, seconds. |
| `MVC_RING_TIMEOUT_MAX_S` | `300` | Longest ring the agent may ask for. |
| `MVC_QUIET_TIMEOUT_DEFAULT_S` | `120` | How long the agent may stay quiet before the call ends. |
| `MVC_QUIET_TIMEOUT_MAX_S` | `300` | Longest quiet time the agent may ask for. |
| `MVC_HEARTBEAT_TIMEOUT_S` | `15` | The call ends when the agent's client sends no heartbeat for this long. |
| `MVC_SAY_MAX_CHARS` | `1000` | Longest text of one `say`. |
| `MVC_SAY_PER_MINUTE` | `20` | Says allowed per minute. |
| `MVC_LISTEN_WAIT_MAX_S` | `30` | Longest wait of one listen request. |
| `MVC_HEARD_KEEP` | `20` | Heard utterances kept for the agent. |
| `MVC_PHONE_AWAY_S` | `60` | A page that is away this long loses its place in the call. |
| `MVC_PHONE_SILENCE_S` | `5.0` | An active page that sends nothing for this long is treated as gone. |

## Privacy

- The server listens on loopback only. The speech services publish no ports.
- No audio or transcript is stored. Audio and text live in memory for the length of the call.
- Logs carry call ids, states and timings. They never carry what was said or heard, the caller, the reason, or any key.
  In the network version the proxy also logs each request from the network (time, address, method, path and status).
- Speech recognition and synthesis run on your GPU or CPU. No audio leaves your computer because of this software.
- **The transcript reaches your agent's model provider.** What you say is sent to the agent's session as text, like
  anything you type to it.
- What you say on a call is information, not approval. The agent is told to ask for your explicit go in the session
  before a merge, a deploy or a production write.

More in [SECURITY.md](SECURITY.md) and [docs/how-it-works.md](docs/how-it-works.md).

## When the call ends

- Escape in the agent never ends the call. The line stays open and the agent picks it up with its next `listen` or
  `say`; what you said in between is kept (the last 20 utterances). If Escape stopped the agent, the page says so
  ("The agent was stopped. Continue in the session.").
- If the agent's session closes, the call ends at once and the page says "The agent's session closed".
- If the agent's client is killed, the call ends within about 15 seconds.
- If the agent goes quiet, the call ends after 120 seconds. No call lasts more than 30 minutes.
- The page stops the microphone whenever the call ends.

## Troubleshooting

- **The agent says the server is not running.** Run `docker compose ps` and `docker compose logs server`. The server
  starts only after `stt` and `tts` are healthy.
- **The first start is slow.** The models are downloaded once, into the `models` volume. Watch with
  `docker compose logs -f stt tts`.
- **The first `docker compose up -d` reports an unhealthy dependency.** The download was still running. Watch
  `docker compose logs -f stt`, and when it has finished run `docker compose up -d` again.
- **The server stops with "data folder is not writable".** Create `./data` yourself and, on Linux, set `MVC_UID` and
  `MVC_GID` in `.env` (see above).
- **The agent reports a key problem.** Check that `--key-file` is an absolute path to `data/client.key`. If you lost the
  file, delete `data/keys.json` and run `docker compose restart server`; it writes a new key.
- **Windows paths.** Use the line for your shell. In Git Bash a path like `/f/repo/mcp-voice-call/data/client.key` is
  fine; the client converts it.
- **The browser does not ask for the microphone, or you refused it.** Allow the microphone for `127.0.0.1` in the
  browser's site settings, then press Try again on the page. Use `http://127.0.0.1:8765` or `http://localhost:8765`:
  browsers allow the microphone on plain HTTP only there.
- **The page did not open.** The agent shows a link; open it in a browser on the same computer.
- **A GPU error at start.** Run `docker run --rm --gpus all nvidia/cuda:12.8.1-base-ubuntu24.04 nvidia-smi`. If that
  fails, the NVIDIA Container Toolkit (Linux) or the driver or WSL2 setup (Windows) needs fixing first. Without an
  NVIDIA GPU, the CPU setup is the way, or on Linux with an Intel GPU the Intel setup (see "Choose a setup").
- **The Intel setup runs on the CPU.** Listening still works, only slower. `docker compose logs stt` shows a warning
  that starts "listening runs on the CPU and will be slow:" and then names the cause:
  - "no permission on" a device under `/dev/dri`: `MVC_RENDER_GID` is wrong. Set it in `.env` to the number the
    warning names and run `docker compose up -d`.
  - "no /dev/dri in the container": the image was started without `compose.intel.yaml`, which passes the GPU in.
    Start it with that file (see "Choose a setup").
  - "the Intel driver offers no GPU": the GPU is reachable, but the driver in the image does not support it. It
    supports Xe graphics (11th-generation Core) and newer. On an older chip use the CPU setup: its smaller listening
    model answers faster on a CPU than this setup's model does.
  - "the model did not load on the GPU": the GPU is there but failed to load or run the listening model. Run
    `docker compose restart stt`. If it happens again, set `MVC_STT_DEVICE=cpu` in `.env`: listening then starts on
    the CPU without trying the GPU.
- **Docker refuses to start the Intel setup because `/dev/dri` is missing.** This computer has no GPU that Docker can
  pass in, or it runs Docker Desktop (on any system, Linux included). Use the CPU setup. `MVC_STT_DEVICE=cpu` does not help here:
  the setup passes `/dev/dri` in either way.

## Roadmap

1. Call the agent from the page.
2. Ring a phone or another computer directly (today a call moves to a phone by QR code).
3. Embed the call page in other apps.

## Contributing

Bug reports, measurements from other machines and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).
Changes between versions are in [CHANGELOG.md](CHANGELOG.md).

## Licence

The project's code (the client, the server and both speech services) is Apache-2.0, see [LICENSE](LICENSE).

The images are labelled with what they contain:

| Image | Licence |
|---|---|
| `mcp-voice-call-server` | Apache-2.0 |
| `mcp-voice-call-stt` | Apache-2.0 AND GPL-2.0-or-later (the GPU image's CUDA base image is under NVIDIA's licence) |
| `mcp-voice-call-tts` | Apache-2.0 AND GPL-3.0-or-later |
| `mcp-voice-call-stt`, `-intel` tags | Apache-2.0 |
| `mcp-voice-call-tts`, `-intel` tags | Apache-2.0 AND GPL-3.0-or-later |

Every `tts` image, the Intel one too, includes GPL-3.0 components that Kokoro's phonemizer loads in the same
process (`phonemizer-fork` and the espeak-ng library from `espeakng-loader`); espeak-ng speaks English, Spanish,
French, Italian, Portuguese and Hindi. They also contain `num2words` (LGPL-2.1-or-later), which reads numbers in
English. The GPU and CPU `stt` images include an FFmpeg build under GPL-2.0-or-later, which comes inside a package
that faster-whisper depends on; the Intel `stt` image does not. Licences of every model and package in the images, and where the GPL sources are:
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
