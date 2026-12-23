# Contributing

Thank you for looking into mcp-voice-call. Bug reports, measurements from machines we have not tried, and pull
requests are all welcome.

## Reporting a bug

Open an issue and say which setup you run (GPU, CPU or Intel), your operating system and browser, what you did and
what happened. The output of `docker compose ps` and `docker compose logs server stt tts` helps; the logs hold call
ids, timings and error kinds, never what was said. For a security problem, see [SECURITY.md](SECURITY.md) instead.

## Changing the code

The repository has five parts, each with its own tests:

| Part | Folder | Run its tests |
|---|---|---|
| Server | `server/` | `cd server && uv run pytest -q` |
| Client and plugin | `client/` | `cd client && uv run --with pytest pytest -q` |
| Listening service | `speech/stt/` | `cd speech/stt && uv run --with-requirements requirements-dev.txt pytest -q` |
| Speaking service | `speech/tts/` | `cd speech/tts && uv run --with-requirements requirements-dev.txt pytest -q` |
| Call page | `page-tests/` | `cd page-tests && node --test` |

Compose files and the plugin manifest are checked from the root: `uv run --with pytest --with pyyaml pytest tests -q`.
Lint with `uvx ruff check .`. CI runs all of these, and builds the CPU and Intel images, on every pull request.

Please keep a pull request to one change, add a test that fails without it, and describe how you checked it. If the
change affects how speech is detected or recognised, say what you measured and on which machine: these parts behave
differently from one microphone and one voice to the next.

## Licences

Your contribution is licensed under Apache-2.0, like the rest of the project's code. The images also contain
third-party software under other licences, some of it under the GPL (see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). When you add or update a dependency, check its licence and what
its wheel bundles, and update that file.

## Conduct

Everyone taking part is expected to follow the [code of conduct](CODE_OF_CONDUCT.md).
