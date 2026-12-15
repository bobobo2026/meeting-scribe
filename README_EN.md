<div align="center">
  <img src="./assets/icon.svg" width="84" height="84" alt="Meeting Scribe Logo" />
  <h1>Meeting Scribe · Local-First AI Meeting Recorder, Whisper Transcriber &amp; CAM++ Voiceprint Notes</h1>
  <p>
    <strong>macOS CoreAudio &amp; Windows WASAPI Screen-Free Native Apps + Chrome MV3 Extension · Free MLX / Faster-Whisper · 192-Dim CAM++ Speaker Diarization</strong>
  </p>
  <p>
    <a href="./README.md">简体中文</a> | <strong>English</strong>
  </p>
  <p>
    <a href="https://github.com/bobobo2026/meeting-scribe/releases/latest"><img src="https://img.shields.io/badge/Release-v0.5.3-059669?style=flat-square&logo=github" alt="Release v0.5.3" /></a>
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-0f766e?style=flat-square" alt="License MIT" /></a>
    <img src="https://img.shields.io/badge/macOS%20Native-14.2%2B%20CoreAudio-111827?style=flat-square&logo=apple&logoColor=white" alt="macOS 14.2+ CoreAudio" />
    <img src="https://img.shields.io/badge/Windows%2010%2F11-x64%20WASAPI%20Native-0284c7?style=flat-square&logo=windows&logoColor=white" alt="Windows WASAPI Native" />
    <img src="https://img.shields.io/badge/Chrome%20Extension-Manifest%20V3-2563eb?style=flat-square&logo=googlechrome&logoColor=white" alt="Chrome Extension MV3" />
    <img src="https://img.shields.io/badge/Whisper-MLX%20%2B%20Faster--Whisper-7c3aed?style=flat-square" alt="MLX and Faster-Whisper" />
    <img src="https://img.shields.io/badge/Voiceprint-192d%20CAM%2B%2B%20ONNX-ea580c?style=flat-square" alt="192d CAM++ Voiceprint" />
    <img src="https://img.shields.io/badge/Privacy-100%25%20Local--First%20%C2%B7%20Bot--Free-16a34a?style=flat-square" alt="100% Local-First Bot-Free" />
  </p>
  <p>
    <a href="https://spacebit.cn/meeting-scribe/"><strong>🌐 Official Mac &amp; Windows Download Portal (v0.5.3)</strong></a>
    ·
    <a href="https://github.com/bobobo2026/meeting-scribe/releases/latest"><strong>⬇️ GitHub Releases &amp; Checksums</strong></a>
    ·
    <a href="#3-minute-quick-start">🚀 3-Minute Quick Start</a>
    ·
    <a href="#full-platform-compatibility-matrix">🖥️ Supported Meeting Apps</a>
    ·
    <a href="https://github.com/bobobo2026/meeting-scribe/discussions"><strong>💬 Discussions</strong></a>
  </p>
</div>

> **📥 v0.5.3 1-Click Direct Download (Zero Setup · Out of the Box)**
>
> | Platform | Direct Download (v0.5.3) | Notes |
> | :--- | :--- | :--- |
> | **🍎 macOS (Apple Silicon M1–M4)** | **[⬇️ MeetingScribe-v0.5.3-macos-arm64.dmg (20.0 MB)](https://github.com/bobobo2026/meeting-scribe/releases/download/v0.5.3/MeetingScribe-v0.5.3-macos-arm64.dmg)** | Drag to Applications · CoreAudio Screen-Free · Local MLX Whisper |
> | **🪟 Windows 10 / 11 (x64)** | **[⬇️ MeetingScribe-v0.5.3-win-x64.zip (80.5 MB)](https://github.com/bobobo2026/meeting-scribe/releases/download/v0.5.3/MeetingScribe-v0.5.3-win-x64.zip)** | Portable All-in-One ZIP (Unzip & run `MeetingScribe.exe`) · Runtime bundled |
> | **🧩 Chrome / Edge Extension** | **[⬇️ meeting-scribe-chrome-extension-v0.5.3.zip (104 KB)](https://github.com/bobobo2026/meeting-scribe/releases/download/v0.5.3/meeting-scribe-chrome-extension-v0.5.3.zip)** | Prebuilt Manifest V3 ZIP · Load unpacked in `chrome://extensions` |
> | **🌐 Official Download Portal** | **[🚀 spacebit.cn/meeting-scribe/](https://spacebit.cn/meeting-scribe/)** | Auto OS detection · 1-line terminal / PowerShell installer |

## Studio Preview (`v0.5.3`)

<p align="center">
  <img src="./docs/assets/studio-workspace.png" alt="Meeting Scribe Studio: Dual-track speaker-attributed transcript on the left, structured AI summary, decisions, and action items on the right" width="100%" />
</p>

> **Physical Left/Right Track Attribution + 192-Dim CAM++ Voiceprint Memory**: Click any unnamed remote speaker to **audition audio clips inline** and match against your local **CAM++ speaker voiceprint library** for automatic recognition in future meetings:

<p align="center">
  <img src="./docs/assets/studio-voiceprint.png" alt="Meeting Scribe 192-dim CAM++ Speaker Voiceprint Matching Modal with inline audio clip audition" width="82%" />
</p>

> **Role-Specific Custom Summary Tab (`v0.5.3+` — Teacher Post-Class Parent Feedback Showcase)**: Pick a profession preset (**Teacher / Product / Sales / General / Custom**) and edit prompts freely. In **Teacher** mode, each recorded lesson unlocks a dedicated **「家长课后反馈」** tab (Course Content, Class Time, Student Status, Homework, Notes) with 1-click **「复制发家长」** WeChat copy:

<p align="center">
  <img src="./docs/assets/studio-teacher-feedback.png" alt="Meeting Scribe Teacher role mode showing the dedicated post-class parent feedback summary tab with 5 structured sections and 1-click copy" width="96%" />
</p>

---

## Why Meeting Scribe?

Whether your team meets on **Zoom, Google Meet, Microsoft Teams, Webex**, or **Tencent Meeting (VooV), Feishu (Lark), DingTalk, WeCom**, existing AI note-takers force frustrating compromises:

- **Expensive per-seat paywalls & host permissions**: Native cloud transcripts cap monthly minutes or block regular attendees from recording.
- **Awkward meeting bots**: SaaS tools inject an "AI Notetaker Bot" into the participant roster, disrupting client calls.
- **Cloud privacy concerns**: Product roadmaps, legal discussions, and customer calls should never leave your computer unless you choose to.

**Meeting Scribe (`v0.5.3`)** uses **physical dual-track audio isolation** at the OS or browser level—requiring **zero meeting app plugins and zero bots**. Choose between the **macOS Native App**, **Windows 10/11 WASAPI Native App**, or **Chrome MV3 Extension**, powered locally by **MLX Whisper** / **Faster-Whisper**, **192-dimensional 3D-Speaker CAM++ voiceprints**, and **role-editable custom summary prompts**.

### ✨ What's New in `v0.5.3`
- **🔇 Smart Dual-Track Acoustic Echo Cancellation (NLMS + Double-Talk Detection)**: Adaptive NLMS filtering and waveform cross-correlation prevent loudspeaker bleed on speakerphone calls from ever triggering mic AGC over-amplification or misattribution to `"Me"`, paired with noise-floor-calibrated dB meters and immediate silent update checks on toggle.
- **🎓 Role-Specific Editable Prompts & Teacher Parent-Feedback Summary**: Built-in presets for **Teacher / Tutoring** (post-class parent feedback + stage summary), **Product / Engineering** (requirements & decisions), **Sales** (client follow-up), **General**, and **Custom Role**—adding a dedicated **Custom Summary** tab next to standard minutes with 1-click WeChat copy and full prompt customization.
- **🎙️ Low-Level Mic Anti-Drop Engine, Export Reveal & Privacy-First Telemetry**: CoreAudio HAL + cross-platform adaptive AGC (+23 dB soft limiter), Finder/Explorer reveal toast after exporting, and opt-out anonymous telemetry (zero audio, transcript, names, or paths) with post-call 👍/👎 feedback.

---

## Three Delivery Forms (`v0.5.3`)

| Form | Target OS | Key Capture & Experience Advantages | Install |
| :--- | :--- | :--- | :--- |
| **🍎 macOS Native App** | Apple Silicon (M1–M4) · macOS 14.2+ | **CoreAudio Pure-Audio Tap**: zero screen-picker dialog, zero video capture, AirPods/headphone hot-swap resilient, menu bar controls, in-app hot updates | `curl -fsSL https://spacebit.cn/meeting-scribe/install.sh \| bash` or `.dmg` |
| **🪟 Windows Native App** | Windows 10 / 11 (x64) · .NET 8 + WebView2 | **WASAPI Loopback + Mic Dual-Track**: zero screen-share popup, no manual Python install, system tray resident, NVIDIA CUDA acceleration with `faster-whisper` | `irm https://spacebit.cn/meeting-scribe/install.ps1 \| iex` or `.zip` |
| **🧩 Chrome / Edge Extension** | macOS / Windows / Linux | **Manifest V3 Studio**: mic left-track + system/tab right-track, crash-safe IndexedDB checkpoints, audio/video file import | Load unpacked `meeting-scribe-chrome-extension-v0.5.3.zip` |

---

## Core Capabilities

1. **Physical Dual-Track Audio Isolation ("Me" vs. Remote Speakers)**
   - **Left Channel (Microphone)**: Dedicated mic capture attributes **100% of your speech to `"Me"` (`我`)**—never confused with remote attendees.
   - **Right Channel (System / Browser Tab Audio)**: Captures remote meeting audio directly, with dual-track acoustic energy and text-similarity **echo suppression** to remove loudspeaker bleed.
   - **Headphone & Crash Resilience**: Native desktop apps automatically rebind devices when headphones/Bluetooth headsets switch mid-meeting; the browser extension saves checkpoints to IndexedDB every 3 seconds.
2. **Free Local Whisper on Both Mac & Windows (`$0` API Cost)**
   - **Apple Silicon Mac**: Uses `mlx-whisper` (`mlx-community/whisper-large-v3-turbo`) natively on unified memory.
   - **Windows / Linux / x64**: Uses `faster-whisper` (auto-selecting `whisper-large-v3-turbo-ct2` when an NVIDIA CUDA GPU is available, or `Systran/faster-whisper-small` on CPU).
   - **VAD + Hallucination Guard**: Energy floors and Whisper confidence checks (`no_speech_prob`, `avg_logprob`, `compression_ratio`) eliminate silent phantom captions.
3. **192-Dim CAM++ Neural Diarization & Persistent Voiceprint Memory**
   - Extracts **192-dimensional 3D-Speaker CAM++ ONNX embeddings** (`3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`) with anchor-first hierarchical clustering and MFCC fallback.
   - Rename `Participant A` once and toggle **"Remember Voice"**—Meeting Scribe recognizes that colleague automatically in future meetings across any platform.
4. **Structured AI Minutes & Multi-Format Exports**
   - Generates speaker talk-time & share stats, executive summaries, key decisions, action items (owner, task, deadline), and topic timelines via a built-in local analyzer or any **OpenAI-compatible LLM** (DeepSeek, OpenAI, Qwen, local Ollama).

---

## Full-Platform Compatibility Matrix

| Meeting Platform / Scenario | Desktop Client | Web Browser | Recommended Mode | Capture Guide |
| :--- | :---: | :---: | :--- | :--- |
| **Zoom** | ✅ | ✅ | `Dual-Track` | Native Mac/Win apps capture directly with zero dialogs; Chrome extension captures Entire Screen + System Audio or Zoom Web tab |
| **Google Meet** | — | ✅ | `Dual-Track` | Native Mac/Win apps capture seamlessly; Chrome extension selects the Meet tab + **Share tab audio** |
| **Microsoft Teams** | ✅ | ✅ | `Dual-Track` | Native Mac/Win apps capture directly; Chrome extension captures Entire Screen or Teams Web tab |
| **Tencent Meeting / VooV** | ✅ | ✅ | `Dual-Track` | Native Mac/Win apps include live call status detection and optional auto-start recording |
| **Feishu / Lark Meetings** | ✅ | ✅ | `Dual-Track` | Native Mac/Win apps capture directly; Chrome extension captures desktop audio or Feishu tab |
| **DingTalk / WeCom** | ✅ | ✅ | `Dual-Track` | Works seamlessly with native Mac/Win apps or Chrome system audio |
| **Webex / Slack / Discord** | ✅ | ✅ | `Dual-Track` | Works with any desktop or browser voice/video call, webinars, and podcasts |
| **Offline In-Person Meetings** | — | — | `Mic Only` | Records room mic directly and separates speakers locally using CAM++ clustering |
| **Pre-Recorded Media Files** | — | — | `Import File` | Drag & drop `.webm`, `.mp3`, `.m4a`, `.wav`, `.ogg`, `.mp4`, or `.mov` for transcription & minutes |

---

## Architecture Overview

```mermaid
flowchart LR
    M["Local Microphone (My Voice)"] -->|"Left Channel · 100% Attributed to Me"| C["macOS CoreAudio / Windows WASAPI / Chrome MV3"]
    R["System or Tab Audio (Zoom / Meet / Teams / Tencent / Feishu)"] -->|"Right Channel · Remote Speakers"| C
    C -->|"Dual Audio Streams · Local Checkpoints"| L["Local FastAPI Engine (127.0.0.1:8765)"]
    L --> W["MLX Whisper (Apple Silicon) / Faster-Whisper (Win & Linux)"]
    W --> V["192d CAM++ ONNX Embeddings · Clustering · Voiceprint Store"]
    V --> E["Dual-Track Echo Suppression & Timeline Merge"]
    E --> A["Meeting Analyzer (Built-in / DeepSeek / OpenAI / Ollama)"]
    A --> O["Studio Playback & Export (.md / .txt / .srt / .json / .wav)"]
```

---

## 3-Minute Quick Start

### Option A: Native Desktop Apps (Mac & Windows Zero-Setup)

Visit **[https://spacebit.cn/meeting-scribe/](https://spacebit.cn/meeting-scribe/)** or **[GitHub Releases v0.5.3](https://github.com/bobobo2026/meeting-scribe/releases/latest)**:

- **macOS (Apple Silicon M1–M4, macOS 14.2+)**:
  ```bash
  curl -fsSL https://spacebit.cn/meeting-scribe/install.sh | bash
  ```
  Or download `MeetingScribe-v0.5.3-macos-arm64.dmg` and drag to `Applications`.

- **Windows 10 / 11 (x64)**:
  ```powershell
  irm https://spacebit.cn/meeting-scribe/install.ps1 | iex
  ```
  Or download `MeetingScribe-v0.5.3-win-x64.zip`, extract, and launch `MeetingScribe.exe`.

### Option B: Zero-Build Chrome / Edge Extension

1. Download **`meeting-scribe-chrome-extension-v0.5.3.zip`** from [GitHub Releases](https://github.com/bobobo2026/meeting-scribe/releases/latest) and extract it (`manifest.json` is at the root).
2. Open `chrome://extensions/`, enable **Developer mode**, and click **Load unpacked**.
3. Pair with the local server (`./scripts/start-server.sh`) or enter any OpenAI-compatible ASR & LLM API in `⚙️ Settings`.

### Option C: Build From Source

```bash
git clone https://github.com/bobobo2026/meeting-scribe.git
cd meeting-scribe

# 1. Start local Whisper + CAM++ backend on 127.0.0.1:8765
./scripts/start-server.sh

# 2. Build Chrome MV3 extension into extension/dist/
pnpm install
pnpm run build

# 3. (Optional) Build & launch macOS native companion app
pnpm run app
```

- Self-hosting the optional lightweight cloud analysis hub: see [`cloud_server/`](./cloud_server/) and [`cloud_server/.env.example`](./cloud_server/.env.example).

---

## Multi-Format Exports

| Format | Description |
| :--- | :--- |
| **`.md` (Meeting Minutes)** | Summary, speaker talk-time & share table, key decisions, action items (owner, task, deadline), topic timeline, and full speaker-attributed transcript |
| **`.txt` (Plain Transcript)** | Clean `[mm:ss] Speaker: text` log ready to paste into chats or docs |
| **`.srt` (Subtitles)** | Millisecond-accurate SubRip captions with `[Speaker]` prefixes |
| **`.json` (Structured Data)** | Full `segments`, `speakerStats`, `speakerEmbeddings`, and `analysis` payload |
| **`.wav` / `.webm` (Audio)** | Original dual-track / mixed meeting recording with instant sentence-click playback |

---

## FAQ

<details>
<summary><strong>1. Can I record and transcribe if I am not the meeting host?</strong></summary>

Yes. Meeting Scribe records audio locally at the OS or browser output level, so it requires zero host permissions and never adds an AI bot to the participant list.

</details>

<details>
<summary><strong>2. Does dual-track recording work with headphones or AirPods?</strong></summary>

Yes. Headphones eliminate physical speaker bleed while your mic records your voice and CoreAudio / WASAPI captures remote audio cleanly. Both desktop apps support hot-swapping headphones mid-call without interrupting recording.

</details>

<details>
<summary><strong>3. Is audio really processed locally and for free?</strong></summary>

Yes. Local Whisper (`mlx-whisper` on Apple Silicon, `faster-whisper` on Windows/Linux) and 192-dim CAM++ ONNX voiceprint matching run entirely on your own hardware at `127.0.0.1:8765` with zero subscription fees. External network calls only occur if you explicitly enable cloud ASR or cloud LLM summarization.

</details>

---

## Verification & Tests

```bash
# Frontend TypeScript check & Vitest unit tests
pnpm run typecheck && pnpm test

# Chrome MV3 extension build & anti-leak check
pnpm run build

# Python backend tests (echo suppression, CAM++ diarization, VAD filters, native endpoints)
./scripts/test-server.sh

# Windows .NET Core pipeline tests
dotnet test windows/MeetingScribe.Core.Tests/MeetingScribe.Core.Tests.csproj

# Real multi-speaker dual-track audio E2E test (macOS TTS + ffmpeg + FastAPI)
./scripts/test-e2e-audio.sh
```

---

## License & Acknowledgments

- Licensed under the [MIT License](./LICENSE).
- Powered by [MLX Whisper](https://github.com/ml-explore/mlx-examples), [Faster-Whisper](https://github.com/SYSTRAN/faster-whisper), and [3D-Speaker CAM++](https://github.com/modelscope/3D-Speaker).
