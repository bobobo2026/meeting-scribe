<div align="center">
  <img src="./assets/icon.svg" width="84" height="84" alt="Meeting Scribe Logo" />
  <h1>Meeting Scribe · Universal Local-First AI Meeting Transcription &amp; Voiceprint Notes</h1>
  <p>
    <strong>Dual-Track Physical Audio Isolation · Free Apple Silicon MLX Whisper · Multi-Speaker Diarization &amp; Voiceprint Memory · Structured Meeting Minutes</strong>
  </p>
  <p>
    <a href="./README.md">简体中文</a> | <strong>English</strong>
  </p>
  <p>
    <a href="https://github.com/bobobo2026/meeting-scribe/releases/latest"><img src="https://img.shields.io/badge/Release-v0.1.0-059669?style=flat-square&logo=github" alt="Release v0.1.0" /></a>
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-0f766e?style=flat-square" alt="License MIT" /></a>
    <img src="https://img.shields.io/badge/Chrome%20Extension-Manifest%20V3-2563eb?style=flat-square&logo=googlechrome&logoColor=white" alt="Chrome Extension MV3" />
    <img src="https://img.shields.io/badge/macOS%20Native-14.2%2B%20Pure%20Audio-111827?style=flat-square&logo=apple&logoColor=white" alt="macOS 14.2+ Native Pure Audio" />
    <img src="https://img.shields.io/badge/Apple%20Silicon-MLX%20Whisper%20Turbo-7c3aed?style=flat-square" alt="Apple Silicon MLX Whisper" />
    <img src="https://img.shields.io/badge/Privacy-100%25%20Local--First%20%C2%B7%20Bot--Free-16a34a?style=flat-square" alt="100% Local-First Bot-Free" />
  </p>
  <p>
    <a href="https://github.com/bobobo2026/meeting-scribe/releases/latest"><strong>⬇️ Download Chrome Extension ZIP (v0.1.0)</strong></a>
    ·
    <a href="#3-minute-quick-start">🚀 3-Minute Quick Start</a>
    ·
    <a href="#full-platform-compatibility-matrix">🖥️ Supported Meeting Apps</a>
    ·
    <a href="#use-cases--faq">❓ FAQ</a>
  </p>
</div>

---

## Why Meeting Scribe?

Most meeting transcription tools force an uncomfortable trade-off—whether you are in **Zoom, Google Meet, Microsoft Teams, Webex**, or **Tencent Meeting (VooV), Feishu (Lark), DingTalk, WeCom**:

- **Expensive paywalls & host restrictions**: Built-in cloud transcription and AI summaries often require paid plans, enforce strict monthly minute caps, or prevent regular attendees from recording.
- **Intrusive meeting bots**: Many SaaS note-takers send an awkward "AI Notetaker Bot" into the call participant list.
- **Privacy & compliance risks**: Uploading confidential product roadmaps, legal reviews, or customer calls to third-party clouds is unacceptable for many teams.

**Meeting Scribe** solves this with **physical dual-track audio isolation**—requiring **zero meeting app integrations and zero bots**. Record locally from Chrome/Edge (any OS) or the optional macOS pure-audio menu bar app, and transcribe unlimited hours for free on your own machine with **Apple Silicon MLX Whisper**.

---

## Key Capabilities

1. **Dual-Track Physical Audio Isolation ("Me" vs. Remote Participants)**
   - **Left channel (Local Microphone)**: Isolated microphone capture guarantees **100% accurate attribution for `"Me"` (`我`)**—never confused with remote voices.
   - **Right channel (System / Browser Tab Audio)**: Captures audio directly from any desktop meeting client or browser tab.
   - **Echo suppression & crash-safe buffering**: Filters loudspeaker acoustic bleed between tracks and saves audio chunks to **IndexedDB every 3 seconds** for crash recovery, with **12-second** live rolling subtitle previews when the local engine is active.
2. **Free Local Apple Silicon MLX Whisper Transcription**
   - Powered by `mlx-whisper` (`mlx-community/whisper-large-v3-turbo`) on Apple Silicon (M1 / M2 / M3 / M4)—**$0 API cost, unlimited hours, offline-capable, and 100% local privacy**.
   - Built-in voice activity detection (VAD) and Whisper hallucination filtering eliminate phantom captions during silence.
3. **Remote Speaker Diarization & Persistent Team Voiceprints**
   - Extracts acoustic embeddings (MFCC + Log-Mel + fundamental frequency F0) and performs unsupervised clustering (`Participant A`, `Participant B`, etc.) on the remote audio track.
   - Rename any speaker once and check **"Save Voiceprint"**—Meeting Scribe remembers colleagues locally and recognizes them automatically across future meetings on any platform.
4. **Cross-Platform Extension + Optional macOS Pure-Audio App + OpenAI-Compatible APIs**
   - **Chrome / Edge MV3 Extension (macOS, Windows, Linux)**: Supports `Dual-Track`, `System Audio Only`, `Mic Only (Offline Meetings)`, and `Audio File Import` (`.webm/.mp3/.m4a/.wav/.ogg`).
   - **Optional macOS 14.2+ Native Menu Bar App (`macos/`)**: Uses CoreAudio system audio tap for **zero screen-picker dialogs, zero video capture**, and resilient AirPods/headphone hot-swapping.
   - **OpenAI-Compatible Cloud / Self-Hosted Fallback (Windows / Linux / Intel Mac)**: Plug in any OpenAI-compatible ASR endpoint (OpenAI Whisper, Groq, SiliconFlow, self-hosted Faster-Whisper) and any LLM endpoint (DeepSeek, OpenAI, Qwen, Ollama) in `⚙️ Settings`. If no LLM key is configured, a built-in heuristic analyzer generates structured minutes locally.

---

## Full-Platform Compatibility Matrix

Because Meeting Scribe captures **your microphone + OS/browser audio output**, it works universally across desktop and web apps with **no plugins or bot invitations inside the meeting software**:

| Meeting Platform / Scenario | Desktop Client | Web Browser | Recommended Mode | Capture Setup Guide |
| :--- | :---: | :---: | :--- | :--- |
| **Zoom** | ✅ | ✅ | `Dual-Track` | Select **Entire Screen** + check **Share system audio** (or select the Zoom Web tab + check **Share tab audio**) |
| **Google Meet** | — | ✅ | `Dual-Track` | Select the **Google Meet Chrome tab** and check **Share tab audio** |
| **Microsoft Teams** | ✅ | ✅ | `Dual-Track` | Select **Entire Screen** + check **Share system audio** (or select Teams Web tab + tab audio) |
| **Tencent Meeting / VooV** | ✅ | ✅ | `Dual-Track` | Entire Screen + system audio (or tab audio for web). macOS native app also detects active Tencent Meeting calls automatically |
| **Feishu / Lark Meetings** | ✅ | ✅ | `Dual-Track` | Entire Screen + system audio (desktop) or Feishu tab + tab audio (web) |
| **DingTalk / WeCom** | ✅ | ✅ | `Dual-Track` | Entire Screen + system audio, or macOS Native Pure-Audio App |
| **Webex / Slack / Discord** | ✅ | ✅ | `Dual-Track` | Works seamlessly for any desktop or browser voice/video call, webinars, and podcasts |
| **Offline In-Person Meetings** | — | — | `Mic Only` | Captures room microphone directly without screen sharing; supports local speaker diarization |
| **Pre-Recorded Audio Files** | — | — | `Import File` | Import `.webm`, `.mp3`, `.m4a`, `.wav`, or `.ogg` directly in the Studio UI for transcription & minutes |

---

## Dual-Track & AI Pipeline Architecture

```mermaid
flowchart LR
    M["Local Microphone (My Voice)"] -->|"Left Channel · 100% Attributed to Me"| E["Chrome MV3 Extension / macOS Native App"]
    R["System or Browser Tab Audio (Zoom / Meet / Teams / Tencent / Feishu)"] -->|"Right Channel · Remote Speakers"| E
    E -->|"Dual WebM Stream · 3s IndexedDB Checkpoints"| S["Local FastAPI + MLX Whisper Server (127.0.0.1:8765)"]
    E -.->|"Optional Fallback for Windows / Linux"| C["OpenAI-Compatible ASR & LLM APIs"]
    S --> T["whisper-large-v3-turbo ASR + VAD & Hallucination Filter"]
    T --> D["Acoustic Embeddings (MFCC/F0) + Clustering + Voiceprint Match"]
    D --> F["Dual-Track Echo Suppression & Timeline Merge"]
    F --> A["Meeting Analyzer (Built-in Heuristic / DeepSeek / OpenAI / Ollama)"]
    A --> O["Studio Audio Playback & Export (.md / .txt / .srt / .json / .webm)"]
```

---

## 3-Minute Quick Start

### Option A: Zero-Build Chrome Extension Install (macOS / Windows / Linux)

1. Download **`meeting-scribe-chrome-extension-v0.1.0.zip`** from [GitHub Releases](https://github.com/bobobo2026/meeting-scribe/releases/latest) and unzip it.
2. Open `chrome://extensions/` in Chrome (or Edge) and enable **Developer mode**.
3. Click **Load unpacked** and select the extracted folder (containing `manifest.json`).
4. Click the **Meeting Scribe** toolbar icon to open the Studio:
   - **Windows / Linux / Intel Mac**: Open `⚙️ Settings` in the Studio and enter any OpenAI-compatible ASR & LLM API URL/key (OpenAI, Groq, SiliconFlow, Faster-Whisper, DeepSeek, Ollama, etc.).
   - **Apple Silicon Mac (M1–M4)**: Follow **Option B** below to run the free local MLX Whisper engine.

### Option B: Local Free MLX Whisper Engine + Source Build (Recommended for Apple Silicon)

1. **Prerequisites**: Python `3.11` or `3.12` + [`uv`](https://docs.astral.sh/uv/), Node.js `18+` + `pnpm`, and `ffmpeg`.
2. **Start the local transcription & diarization server**:
   ```bash
   git clone https://github.com/bobobo2026/meeting-scribe.git
   cd meeting-scribe
   ./scripts/start-server.sh
   ```
   > Listens on `http://127.0.0.1:8765` and runs `mlx-community/whisper-large-v3-turbo` locally.
3. **Build the Chrome extension**:
   ```bash
   pnpm install
   pnpm run build
   ```
   Load `extension/dist` via `chrome://extensions/` → **Load unpacked**.
4. **(Optional) Launch the macOS 14.2+ Native Pure-Audio Companion App**:
   ```bash
   pnpm run app
   ```

---

## Multi-Format Exports

| Format | Description |
| :--- | :--- |
| **`.md` (Meeting Minutes)** | Executive summary, speaker talk-time & share statistics, key decisions, action items (owner, task, deadline), topic timeline, and full speaker-attributed transcript |
| **`.txt` (Plain Transcript)** | Clean `[mm:ss] Speaker: text` transcript ready to paste into chats, docs, or prompts |
| **`.srt` (Subtitles)** | Standard timestamped captions with `[Speaker]` prefixes for video recordings |
| **`.json` (Structured Data)** | Full `segments`, `speakerStats`, `speakerEmbeddings`, and `analysis` payload |
| **`.webm` (Audio Recording)** | Original recorded meeting audio with instant sentence-click playback in the Studio |

---

## Use Cases & FAQ

<details>
<summary><strong>1. Can I record and transcribe if I am not the meeting host?</strong></summary>

Yes. Meeting Scribe records audio locally at the OS/browser output level, so it does not need host permissions and never adds an intrusive AI bot to the call.

</details>

<details>
<summary><strong>2. Does dual-track recording work while wearing headphones or AirPods?</strong></summary>

Yes. Headphones actually improve audio separation because your microphone only picks up your voice while system/tab audio captures remote speakers cleanly. In Chrome, always check **"Share system audio"** (or **"Share tab audio"** for browser calls). The optional macOS native app also handles headphone connect/disconnect mid-call without stopping the recording.

</details>

<details>
<summary><strong>3. Is audio really kept 100% local and free?</strong></summary>

Yes. When running `./scripts/start-server.sh` on Apple Silicon, transcription (`mlx-whisper`), speaker clustering, voiceprint storage, and built-in meeting analysis run entirely on `127.0.0.1:8765` with zero subscription fees or external uploads. External calls only happen if you explicitly configure cloud ASR or LLM endpoints in Settings.

</details>

<details>
<summary><strong>4. Can I use Meeting Scribe on Windows or Linux?</strong></summary>

Yes. The Chrome MV3 extension works across Windows, Linux, and macOS. On non-Apple-Silicon machines, switch the ASR mode in `⚙️ Settings` to **Cloud OpenAI-Compatible ASR API** and point it to Groq, OpenAI, SiliconFlow, or a local Faster-Whisper server.

</details>

---

## Verification & Testing

```bash
# TypeScript check & frontend unit tests (Vitest)
pnpm run typecheck && pnpm test

# Build Chrome MV3 extension into extension/dist
pnpm run build

# Python backend unit tests (VAD, echo suppression, diarization, native endpoints)
./scripts/test-server.sh

# Real multi-speaker dual-track end-to-end audio test (macOS TTS + ffmpeg + FastAPI)
./scripts/test-e2e-audio.sh
```

---

## License

Released under the [MIT License](./LICENSE). Contributions, issues, and pull requests are welcome!
