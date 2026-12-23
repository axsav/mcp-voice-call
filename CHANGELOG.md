# Changelog

## 0.1.1 (2026-12-24)

- Intel setup: the listening service no longer logs "a transcription was stopped after 10 s of writing" at every
  start. The limit now counts from the first piece of text the model writes, so a slow first run is not cut short.
- The speaking images use transformers 5.25.0.
- The PyPI page links to the repository.

## 0.1.0 (2026-12-23)

The first version.

- Voice calls between you and a coding agent: the agent calls you, or you call it with `/call-me`. Tools: `call_user`,
  `say`, `listen`, `hang_up`, `set_speech`.
- Listening (Whisper) and speaking (Kokoro) run on your own computer, in three setups: NVIDIA GPU, Intel GPU on
  Linux, and CPU.
- A call page in the browser, with voices, speaking speed, wait before answering and listening effort.
- Background calls: the agent keeps working while the line is open.
- A network version, so a phone or another computer on your home network can take the call.
- Six speaking languages (English, Spanish, French, Italian, Portuguese, Hindi) and listening in the languages you
  list.
