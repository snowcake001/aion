# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Aion Chat — a LAN + Tailscale multi-device AI roleplay/companion chat app plus a camera surveillance system. Python FastAPI backend, SQLite storage, native-JS multi-page frontend, and an Android WebView shell. The codebase and all comments/UI are in Chinese; match that when editing.

The repo root is `/root/AionsHome/aion-chat` (contains `AionApp/`, `Connor-Codex/`, `public/`, `AionPet/`). The Python backend lives in `aion-chat/` — this is `BASE_DIR` and the working directory for running the server.

## Commands

```bash
# Run the server (from the aion-chat/ dir) — serves on http://0.0.0.0:6008
python -u main.py
python -u main.py --reload      # dev auto-reload

# Tests are stdlib unittest (no pytest config, though pytest also works)
python -m unittest                      # discover & run all test_*.py
python -m unittest test_web_search      # single module
python -m unittest test_date_theater.DateTheaterDatabaseTests   # single class/test
```

There is no lint/build step for the Python side. The Android app (`../AionApp/`) is a Gradle project (compileSdk 34, minSdk 24).

## Architecture

### Backend layering
Two-tier module layout, both flat directories:
- **Top-level `*.py` = domain logic + long-lived singletons.** Examples: `camera.py` (`cam`), `voice.py` (`voice`), `schedule.py` (`schedule_mgr`), `ws.py` (`manager`), `memory.py`, `chatroom.py`, `autonomy.py`, `persona_evolution.py`. These hold state and background threads/loops.
- **`routes/*.py` = FastAPI routers** that expose HTTP/SSE endpoints and call into the domain modules. `main.py` imports and `include_router`s ~40 of them.

`main.py` is the entry point: it builds the FastAPI app, mounts static dirs, registers routers, serves each HTML page as a `FileResponse`, and holds the `/ws` WebSocket endpoint. Its `lifespan` starts all background loops (auto memory digest, Connor digest, persona evolution, idle autonomy, fund scheduler, Home Assistant listener, WeChat runtime, PC activity trackers) and tears them down on shutdown.

### Config & data — everything is local files, not env vars
`config.py` owns all paths and is the single source of truth for runtime config. Settings live as JSON under `data/` (`settings.json`, `worldbook.json`, `cam_config.json`, `chat_status.json`, …), read/written through helpers in `config.py`. API keys are in `settings.json` (managed via the settings page), NOT in `.env` — `.env` only holds NetEase Music (pyncm) credentials. SQLite DB is `data/chat.db` (accessed via `aiosqlite`, schema in `database.py`).

### AI provider abstraction
`ai_providers.py` is the unified call layer across backends: SiliconFlow (硅基流动, OpenAI-compatible), Google Gemini (native REST), AiPro relay (OpenAI-compatible), custom OpenAI-compatible routes, and `codex_cli` (local subprocess). `config.py`'s `MODELS` dict maps a display key → `{provider, model, vision}`; custom relay routes are merged in at runtime via `refresh_custom_models()`. The **sentinel model** (前置哨兵, `get_sentinel_config()`) is a cheap vision model used to (a) caption images for non-vision models before injection and (b) do RAG routing for memory recall.

### The inline command-tag protocol (central concept)
The AI's text output embeds bracketed command tags that the server parses, strips from the visible text, executes, and re-injects results for. This is the primary mechanism connecting the LLM to app capabilities, and it's implemented in **both** `routes/chat.py` (1:1 chat) and `routes/chatroom.py` (group chat) — changes to a tag usually need to touch both. Tags include `[WEB_SEARCH:...]` / `[WEB_EXTRACT:...]` (Tavily, via `web_search.py`), `[MUSIC:...]`, `[SONG]...[/SONG]` (`song_gen.py`), `[CAM_CHECK]`, `[ALARM:...]` / `[REMINDER:...]` / `[Monitor:...]` (`schedule.py`), `[TOY:x]` (BLE), `[[image:...]]`, `[查看动态:n]`, `[视频电话]`. `context_builder.py`'s `strip_tool_commands` handles cleanup.

### Memory system
`memory.py` does vector memory: embeddings via Gemini or an OpenAI-compatible model (`get_embedding_config()`), cosine-similarity recall with composite scoring, manual + automatic digest of idle conversations, and original-text traceback. Auto-digest runs as a background loop that summarizes when the user has been idle ~30 min (merging both 1:1 and group messages).

### Unified timeline / group chat
`context_builder.py` merges private (Aion) and group-chat messages into one time-ordered timeline with scene-switch markers, so the AI sees a coherent history. `chatroom.py` implements the 3-way group chat (user + Aion + **Connor-Codex**). Connor is a separate agent reached over HTTP polling (taskId) to a Node service in `../Connor-Codex/` (wraps `@openai/codex`); it is not called through `ai_providers.py`.

### Realtime
`ws.py` is a singleton `ConnectionManager` for WebSocket fan-out, with per-client TTS state tracking, `client_id` registration for targeted push, and an HTTP fallback (`_tts_fallback`). TTS (`tts.py`) splits replies into sentences, synthesizes in parallel (SiliconFlow CosyVoice2), and streams segments over WS/SSE.

### Frontend
Multi-page, framework-free vanilla JS in `static/`. Each backend page route returns one HTML file. `chat.html` / `chat.css` / `chat.js` is the main chat page; other feature pages share `common.css` / `common.js`. Served as a PWA (`sw.js`, `manifest.json` at root scope). Static responses are set no-cache by `NoCacheStaticMiddleware`; `/public/wallpaper/` is LAN-IP-gated.

### Android app
`../AionApp/` is a WebView shell (loads `chat.html`) plus native JS bridges the web code calls into: `AudioBridge` (`AionAudio`, 16kHz PCM recording), `CameraBridge` (`AionCamera`, bypasses WebView HTTPS camera limits), `VideoBridge` (MediaCodec+MediaMuxer MP4), `AionImageSaver`, `AionExternal`, and `AionPushService` (foreground service with its own WebSocket + notifications + ESP32-CAM bridge + MediaProjection screen supervision).

## Notes
- Port in `一键启动.bat`'s banner says 8080 but the actual server port is **6008** (see `main.py`).
- `.bak` files and archives (`*.tar.gz`, `*.zip`) are working backups, not source — ignore them.
- The `GEMINI.md` at repo root is a persona/roleplay instruction for a different agent; it does not govern Claude Code's engineering work here.
- `README.md` (both root and `aion-chat/`) is an extensive, up-to-date Chinese architecture archive — consult it for feature-level detail beyond this file.
