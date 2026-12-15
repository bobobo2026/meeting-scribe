<div align="center">
  <img src="./assets/icon.svg" width="84" height="84" alt="Meeting Scribe Logo" />
  <h1>Meeting Scribe · 全平台本地免费 AI 会议逐字稿 &amp; CAM++ 声纹纪要助手</h1>
  <p>
    <strong>macOS 原生 + Windows WASAPI 免录屏双轨桌面端 + Chrome 插件 · MLX / Faster-Whisper 免费离线转写 · 192 维 CAM++ 声纹认人</strong>
  </p>
  <p>
    <strong>简体中文</strong> | <a href="./README_EN.md">English</a>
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
    <a href="https://spacebit.cn/meeting-scribe/"><strong>🌐 官方双端极速下载站 (Mac &amp; Windows v0.5.3)</strong></a>
    ·
    <a href="https://github.com/bobobo2026/meeting-scribe/releases/latest"><strong>⬇️ GitHub Releases 下载与校验</strong></a>
    ·
    <a href="#3-%E5%88%86%E9%92%9F%E5%BF%AB%E9%80%9F%E4%B8%8A%E6%89%8B">🚀 3 分钟快速上手</a>
    ·
    <a href="#%E5%85%A8%E5%B9%B3%E5%8F%B0%E4%BC%9A%E8%AE%AE%E8%BD%AF%E4%BB%B6%E5%85%BC%E5%AE%B9%E7%9F%A9%E9%98%B5">🖥️ 支持的会议平台</a>
    ·
    <a href="https://github.com/bobobo2026/meeting-scribe/discussions"><strong>💬 Discussions 社区交流</strong></a>
  </p>
</div>

> **📥 v0.5.3 一键直链下载（免配置 · 开箱即用）**
>
> | 平台形态 | 一键直链下载（点击即下） | 核心说明 |
> | :--- | :--- | :--- |
> | **🍎 macOS (Apple Silicon M1–M4)** | **[⬇️ MeetingScribe-v0.5.3-macos-arm64.dmg (20.0 MB)](https://github.com/bobobo2026/meeting-scribe/releases/download/v0.5.3/MeetingScribe-v0.5.3-macos-arm64.dmg)** | 拖入「应用程序」即用 · CoreAudio 免录屏 · 本机 MLX Whisper |
> | **🪟 Windows 10 / 11 (x64)** | **[⬇️ MeetingScribe-v0.5.3-win-x64.zip (80.5 MB)](https://github.com/bobobo2026/meeting-scribe/releases/download/v0.5.3/MeetingScribe-v0.5.3-win-x64.zip)** | 免安装绿色完整包（解压双击 `MeetingScribe.exe`）· 含全部运行环境 |
> | **🧩 Chrome / Edge 扩展** | **[⬇️ meeting-scribe-chrome-extension-v0.5.3.zip (104 KB)](https://github.com/bobobo2026/meeting-scribe/releases/download/v0.5.3/meeting-scribe-chrome-extension-v0.5.3.zip)** | Manifest V3 免编译包 · 解压后「加载已解压的扩展程序」 |
> | **🌐 国内极速官网下载站** | **[🚀 spacebit.cn/meeting-scribe/](https://spacebit.cn/meeting-scribe/)** | 自动识别系统 · 一行终端 / PowerShell 脚本免拦截直装 |

## 真实工作台预览（v0.5.3）

<p align="center">
  <img src="./docs/assets/studio-workspace.png" alt="Meeting Scribe 工作台主界面：左侧双轨发言人逐字稿与原声回听，右侧结构化 AI 会议摘要、待办与关键决议" width="100%" />
</p>

> **左轨「我」+ 右轨远端发言人精准区分**：点击逐字稿中任意未命名参会人，可直接**试听 TA 的原声片段**并结合 **192 维 CAM++ 团队声纹相似度**一键实名归档，下次开会跨软件自动认出同事：

<p align="center">
  <img src="./docs/assets/studio-voiceprint.png" alt="Meeting Scribe 192 维 CAM++ 听声认人弹窗：支持原声片段试听与跨会议团队声纹匹配" width="82%" />
</p>

> **职业身份与「教师课后家长反馈」专属总结（`v0.5.3+` 新增）**：右上角可选 **教师 / 产品研发 / 销售 / 通用 / 自定义职业** 并自由改写 Prompt 模板；开启「教师 / 教培」后，网课或 1 对 1 辅导散会自动多出一栏 **「家长课后反馈」**（按【课程内容】【上课时间】【学生状态】【课后作业】【其他补充】规范生成，一键**「复制发家长」**发微信）：

<p align="center">
  <img src="./docs/assets/studio-teacher-feedback.png" alt="Meeting Scribe 教师职业模式与家长课后反馈专属总结标签页：含课程内容、上课时间、学生状态、课后作业、其他补充与一键复制发家长按钮" width="96%" />
</p>

---

## 为什么选择 Meeting Scribe？

日常开会时，无论是国内常用的 **腾讯会议、飞书会议、钉钉、企业微信**，还是海外团队常用的 **Zoom、Google Meet、Microsoft Teams、Webex**，传统转写方案往往卡在三个痛点：

- **官方转写收费贵、时长受限或卡权限**：不少会议平台把实时逐字稿、AI 总结与声纹区分锁在付费会员里，且普通参会人无法自行开启云录制。
- **会议机器人（Bot）进房尴尬**：很多 SaaS 纪要工具会派一个「AI 机器人」加入通话列表，既打扰沟通也暴露录制意图。
- **敏感会议上传云端合规风险**：产品架构、商务报价、内部复盘不希望原始会议音频离开自己的电脑。

**Meeting Scribe（`v0.5.3`）** 采用**纯音频物理双轨隔离**架构，不侵入任何会议软件、不向会议室拉入任何 Bot，提供 **macOS 原生桌面端 + Windows 10/11 WASAPI 原生桌面端 + Chrome MV3 扩展**三种形态，本机运行免费 Whisper 与 **192 维 CAM++ 声纹识别**，实现**0 费用、不限时长、可离线、能实名认人、能按职业生成专属总结**的会议与教学纪要体验。

### ✨ `v0.5.3` 关键体验升级
- **🔇 双轨智能回声消除（NLMS + 波形互相关双讲检测）**：外放开会或扬声器串音不再触发误放大或错标为「我」，配合底噪校准对数 dB 音量计与开启即触发的静默热更新检测，音质与更新体验更稳。
- **🎓 职业身份与「教师课后家长反馈」自定义模板**：内置 **教师 / 教培（家长课后反馈、阶段学习小结）**、**产品 / 研发（需求与决策纪要）**、**销售（客户跟进复盘）**、**通用** 与 **自定义职业**；总结区新增独立 **「专属总结」** 标签页与 **「复制发家长」** 快捷按钮，Prompt 模板完全可编辑、可新建、可还原默认。
- **🎙️ P0 低电平防丢声、导出定位与隐私反馈**：macOS CoreAudio HAL + 双端自适应人声 AGC（+23 dB 软限幅）+ 实时麦克风热切换；导出 `.md/.txt/.srt/.json`/录音后自动在 Finder / 资源管理器高亮定位；内置可随时关闭的 Privacy-First 匿名体验反馈与会后 👍/👎 评分条。

---

## 三大形态一键开录（v0.5.3）

| 形态 | 适用平台 | 核心采集与体验亮点 | 安装方式 |
| :--- | :--- | :--- | :--- |
| **🍎 macOS 原生桌面端** | Apple Silicon (M1–M4) · macOS 14.2+ | **CoreAudio 纯系统音频 Tap 直录**：零录屏弹窗、不录画面、戴 AirPods/耳机热插拔不断录、菜单栏常驻、一键热更新 | `curl -fsSL https://spacebit.cn/meeting-scribe/install.sh \| bash` 或下载 `.dmg` |
| **🪟 Windows 原生桌面端** | Windows 10 / 11 (x64) · .NET 8 + WebView2 | **WASAPI Loopback + Mic 原生双轨直录**：免装 Python/手动环境、零共享屏幕弹窗、系统托盘常驻、NVIDIA GPU 自动启用 `faster-whisper` 加速 | `irm https://spacebit.cn/meeting-scribe/install.ps1 \| iex` 或下载 `.zip` |
| **🧩 Chrome / Edge 扩展** | macOS / Windows / Linux 通用 | **Manifest V3 浏览器工作台**：左声道麦克风 + 右声道系统/网页标签页音频双轨隔离，支持离线导入音视频转写与声纹管理 | 下载 `meeting-scribe-chrome-extension-v0.5.3.zip` 解压即用 |

---

## 核心技术能力

1. **物理双轨隔离录音（100% 精准锁定「我」与远端）**
   - **左声道（我的麦克风）**：独立采集本机麦克风，逐字稿 **100% 锁定标注为「我」**，绝不与远端参会人混为一谈。
   - **右声道（系统音频 / 网页标签页音频）**：直接捕获会议播放音轨，结合**双轨声学能量 + 文本相似度回声抑制**，自动滤除外放扬声器导致的重录串音。
   - **不断录与防丢保护**：原生端内置麦克风/蓝牙耳机切换自动重绑；浏览器端每 3 秒写入 IndexedDB 断电缓存；本地引擎在线时支持实时滚动字幕预览。
2. **Mac / Windows 双引擎本地免费 Whisper（零 API 费用）**
   - **Apple Silicon Mac**：默认调用 `mlx-whisper`（`mlx-community/whisper-large-v3-turbo`）在统一内存上全速本地推理。
   - **Windows / Linux / x64**：自动切换 `faster-whisper`（检测到 NVIDIA CUDA GPU 自动使用 `whisper-large-v3-turbo-ct2`，CPU 环境使用轻量 `faster-whisper-small`）。
   - **静音检测（VAD）+ 幻觉拦截**：基于 `no_speech_prob`、`avg_logprob`、`compression_ratio` 与 RMS 能量门限自动拦截静音段的 Whisper 幻觉字幕。
3. **192 维 CAM++ 神经声纹分离与跨会议认人**
   - 远端音轨支持 **3D-Speaker CAM++ (`192-dim` ONNX)** 神经声纹向量提取 + Anchor-first 层次聚类（支持自动识别与指定远端人数，MFCC 兜底）。
   - 在逐字稿中点击「参会人 A」改名为同事姓名并勾选**「记住 TA 的声音」**后，声纹持久化保存在本机，下次即使跨不同会议软件或多人混音也能自动实名标出说话人。
4. **结构化智能纪要、微信一键复制与多格式导出**
   - 自动统计发言人时长与占比、提炼核心摘要、关键决议、待办行动项（Action Items）与按时间轴拆解的议题脉络。
   - 支持本地中文启发式分析器或任意 **OpenAI 兼容大模型接口**（DeepSeek、通义千问、OpenAI、本地 Ollama），散会可一键复制微信排版摘要或导出 5 种格式文件。

---

## 全平台会议软件兼容矩阵

> Meeting Scribe 仅在操作系统音频驱动层或浏览器输出层捕获声音，**不读取会议软件内存、不注入客户端、无需主持人授权、无 Bot 进房**。

| 会议平台 / 使用场景 | 桌面客户端 | 网页版 | 推荐模式 (`captureMode`) | 采集与操作说明 |
| :--- | :---: | :---: | :--- | :--- |
| **腾讯会议 / VooV Meeting** | ✅ | ✅ | `dual`（双轨全量） | Mac/Win 原生桌面版**直接一键开录**（内置通话状态检测与可选自动开录）；Chrome 插件选「整个屏幕 + 共享系统音频」或网页标签页 |
| **飞书会议 (Feishu / Lark)** | ✅ | ✅ | `dual`（双轨全量） | Mac/Win 原生桌面版无弹窗直接录；Chrome 插件桌面端选「整个屏幕 + 共享系统音频」，网页端选对应标签页 |
| **钉钉会议 (DingTalk)** | ✅ | ✅ | `dual`（双轨全量） | Mac/Win 原生桌面版无弹窗直录；Chrome 插件选「整个屏幕 + 共享系统音频」 |
| **企业微信 (WeCom)** | ✅ | — | `dual`（双轨全量） | Mac/Win 原生桌面版无弹窗直录；Chrome 插件选「整个屏幕 + 共享系统音频」 |
| **Zoom** | ✅ | ✅ | `dual`（双轨全量） | Mac/Win 原生桌面版无弹窗直录；Chrome 插件选「整个屏幕」或 Zoom Web 标签页并勾选共享音频 |
| **Google Meet** | — | ✅ | `dual`（双轨全量） | Chrome 插件选「Google Meet 标签页」+ 勾选**共享标签页音频**；或直接使用 Mac/Win 原生桌面端无感开录 |
| **Microsoft Teams** | ✅ | ✅ | `dual`（双轨全量） | Mac/Win 原生桌面版无弹窗直录；Chrome 插件选「整个屏幕」或 Teams Web 标签页并勾选共享音频 |
| **Webex / Slack / Discord 等** | ✅ | ✅ | `dual`（双轨全量） | 适用于所有音视频通话、线上分享会、网课与播客双轨转录 |
| **线下会议室面对面开会** | — | — | `mic_only`（仅录麦克风） | 无需采集系统声音，直接录制桌面麦克风并结合 CAM++ 聚类区分多位现场发言人 |
| **历史音视频文件导入** | — | — | `导入音频` | 支持直接拖入 `.webm` / `.mp3` / `.m4a` / `.wav` / `.ogg` / `.mp4` / `.mov` 自动转写、认人与生成纪要 |

---

## 系统架构图

```mermaid
flowchart LR
    M["本机麦克风 (我的声音)"] -->|"左声道 · 100% 锁定「我」"| C["macOS CoreAudio / Windows WASAPI / Chrome MV3"]
    R["系统音频 / 会议标签页 (腾讯/飞书/钉钉/Zoom/Meet/Teams)"] -->|"右声道 · 远端参会人"| C
    C -->|"双轨音频流 · 断电防丢缓存"| L["本地转写分析引擎 (127.0.0.1:8765)"]
    L --> W["MLX Whisper (Mac) / Faster-Whisper (Win/Linux)"]
    W --> V["192 维 CAM++ ONNX 声纹提取 · 聚类分人 · 本地团队库匹配"]
    V --> E["双轨回声抑制 & 时间轴对齐合并"]
    E --> A["纪要分析 (本地启发式 / DeepSeek / 通义 / Ollama)"]
    A --> O["工作台回听校验 · 复制发微信 · 导出 (.md/.txt/.srt/.json/.wav)"]
```

---

## 3 分钟快速上手

### 方式一：直接下载 Mac / Windows 原生桌面版（零配置推荐）

访问官方下载页 **[https://spacebit.cn/meeting-scribe/](https://spacebit.cn/meeting-scribe/)** 或前往 **[GitHub Releases v0.5.3](https://github.com/bobobo2026/meeting-scribe/releases/latest)**：

- **macOS（Apple Silicon M1/M2/M3/M4，macOS 14.2+）**：
  ```bash
  curl -fsSL https://spacebit.cn/meeting-scribe/install.sh | bash
  ```
  或下载 `MeetingScribe-v0.5.3-macos-arm64.dmg` 拖入「应用程序」即可（应用内首次可一键安装本机免费 Whisper 与 CAM++ 模型）。

- **Windows 10 / 11（64 位）**：
  ```powershell
  irm https://spacebit.cn/meeting-scribe/install.ps1 | iex
  ```
  或下载 `MeetingScribe-v0.5.3-win-x64.zip` 解压后运行 `MeetingScribe.exe`（基于 WASAPI 原生直录，免装 Python，应用内可一键部署离线 Whisper 与声纹环境）。

---

### 方式二：零编译试用 Chrome / Edge 扩展

1. 从 [GitHub Releases](https://github.com/bobobo2026/meeting-scribe/releases/latest) 下载 **`meeting-scribe-chrome-extension-v0.5.3.zip`** 并解压（文件夹根目录直接包含 `manifest.json`）。
2. 在 Chrome / Edge 打开 `chrome://extensions/`，开启右上角 **「开发者模式」**。
3. 点击 **「加载已解压的扩展程序」** 选择解压目录。
4. 配合本地引擎（Mac/Win/Linux 均可在源码目录运行 `./scripts/start-server.sh` 启动 `127.0.0.1:8765`）或在扩展右上角 `⚙️ 设置` 填入任意 OpenAI 兼容云端 ASR 与大模型 Key 即可使用。

---

### 方式三：从源码构建与开发

```bash
git clone https://github.com/bobobo2026/meeting-scribe.git
cd meeting-scribe

# 1. 启动本地转写与 CAM++ 声纹引擎（监听 127.0.0.1:8765）
./scripts/start-server.sh

# 2. 构建 Chrome MV3 扩展（产物位于 extension/dist/）
pnpm install
pnpm run build

# 3. （可选）macOS 本地编译并运行原生桌面端
pnpm run app
```

- 如需自行托管轻量云端纪要转发服务，可参考 [`cloud_server/`](./cloud_server/) 与 [`cloud_server/.env.example`](./cloud_server/.env.example)。

---

## 多格式导出能力

| 导出格式 | 说明与典型用途 |
| :--- | :--- |
| **`.md` 完整分析纪要** | 含会议核心摘要、发言人时长/字数统计表、关键决议、待办行动项（责任人/任务/时间节点）、议题时间轴与完整分角色逐字稿 |
| **`.txt` 纯文本逐字稿** | 带 `[mm:ss] 发言人：内容` 精简格式，方便粘贴至飞书/微信/AI 对话框二次加工 |
| **`.srt` 时间轴字幕** | 标准 SubRip 毫秒级时间轴字幕（附 `[说话人]` 标签），直接用于会议录屏剪辑 |
| **`.json` 结构化数据** | 含 `segments`、`speakerStats`、`speakerEmbeddings` 与 `analysis`，方便接入自动化工作流 |
| **`.wav` / `.webm` 原始音频** | 保留会议双轨/混音原始录音，工作台支持点击任意一句逐字稿秒级跳转回听 |

---

## 常见使用场景与问题（FAQ）

<details>
<summary><strong>1. 我不是会议主持人，没有腾讯会议 / 飞书 / Zoom 云录制权限，可以用吗？</strong></summary>

可以。Meeting Scribe 在本机采集你的麦克风与系统输出音频，不需要主持人授权，也不会向会议室发送“开启录制”通知或加入 AI 机器人。

</details>

<details>
<summary><strong>2. 戴着耳机或 AirPods 开会，能同时录下「我」和「对方」的声音吗？</strong></summary>

可以。左声道采集耳机或电脑麦克风，右声道通过 macOS CoreAudio / Windows WASAPI Loopback（或 Chrome 系统音频共享）直接抓取播放输出，戴耳机还能物理消除外放回声。Mac 和 Windows 原生端还支持通话途中切换或插拔蓝牙耳机不断录。

</details>

<details>
<summary><strong>3. 本地 Whisper 和 192 维 CAM++ 声纹识别收费吗？音频会上传吗？</strong></summary>

完全免费且默认全本地运行：Apple Silicon Mac 使用本机 `mlx-whisper`，Windows/Linux 使用本机 `faster-whisper`（支持 NVIDIA GPU 加速），声纹提取由本机 `onnxruntime` 运行 3D-Speaker CAM++ 模型，团队声纹库与原始音频仅存储在你自己的设备上。只有主动填写外部云端 ASR 或大模型 Key 时才会按你的配置发起请求。

</details>

<details>
<summary><strong>4. 如何让跨会议声纹认人更准？</strong></summary>

录音前可在工作台选择预估的「远端人数」（如 2 人、3 人）提升聚类准确度；会后点击任意一句的「参会人 A」改名为同事真实姓名并保持勾选**「记住声纹」**，引擎会保存其 192 维 CAM++ 声纹向量，下次开会无论用哪款会议软件都会自动实名匹配。

</details>

---

## 测试与质量验证

```bash
# 前端 TypeScript 类型检查 & Vitest 单元测试
pnpm run typecheck && pnpm test

# Chrome MV3 扩展打包与防泄露合规检查
pnpm run build

# Python 后端单元测试（回声抑制 / CAM++ 声纹 / Whisper 幻觉过滤 / 原生接口）
./scripts/test-server.sh

# Windows .NET 核心单元测试
dotnet test windows/MeetingScribe.Core.Tests/MeetingScribe.Core.Tests.csproj

# 真实中文多说话人双轨合成音频端到端测试
./scripts/test-e2e-audio.sh
```

---

## 开源协议与致谢

- 本项目基于 [MIT License](./LICENSE) 开源，欢迎 Star、Fork、提交 Issue 或 Pull Request。
- 本地推理与声纹核心得益于 [MLX Whisper](https://github.com/ml-explore/mlx-examples)、[Faster-Whisper](https://github.com/SYSTRAN/faster-whisper) 与 [3D-Speaker CAM++](https://github.com/modelscope/3D-Speaker)。
