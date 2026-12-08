<div align="center">
  <img src="./assets/icon.svg" width="84" height="84" alt="Meeting Scribe Logo" />
  <h1>Meeting Scribe · 全平台本地免费 AI 会议逐字稿 & 声纹纪要助手</h1>
  <p>
    <strong>双轨物理隔离录音 · Apple Silicon MLX Whisper 免费高精度转写 · 远端说话人聚类与团队声纹认人 · 结构化纪要与多格式导出</strong>
  </p>
  <p>
    <strong>简体中文</strong> | <a href="./README_EN.md">English</a>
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
    <a href="https://github.com/bobobo2026/meeting-scribe/releases/latest"><strong>⬇️ 下载 Chrome 插件即装即用包 (v0.1.0)</strong></a>
    ·
    <a href="#3-%E5%88%86%E9%92%9F%E5%BF%AB%E9%80%9F%E4%B8%8A%E6%89%8B">🚀 3 分钟快速上手</a>
    ·
    <a href="#%E5%85%A8%E5%B9%B3%E5%8F%B0%E5%85%BC%E5%AE%B9%E7%9F%A9%E9%98%B5">🖥️ 支持的会议软件</a>
    ·
    <a href="#%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98%E4%B8%8E%E4%BD%BF%E7%94%A8%E5%9C%BA%E6%99%AF-faq">❓ 常见问题</a>
  </p>
</div>

---

## 为什么做 Meeting Scribe？

日常开会时，无论是用 **腾讯会议、飞书会议、钉钉、企业微信**，还是海外团队常用的 **Zoom、Google Meet、Microsoft Teams、Webex**，都会遇到几个绕不开的痛点：

- **官方转写收费贵、时长与权限受限**：很多平台把实时转写、纪要总结和声纹区分锁在付费会员里，或者**普通参会人无法开启录制与妙记**。
- **会议机器人（Bot）进房尴尬**：不少 AI 会议助手会拉一个「AI 机器人账号」进入通话列表，既打扰参会人也影响沟通体验。
- **敏感会议上传云端的隐私顾虑**：产品路线、客户报价、内部复盘、技术架构讨论等核心信息，不希望音频离开自己的电脑。

**Meeting Scribe** 采用**声学物理双轨隔离**方案，不依赖任何会议软件的私有接口，也不向会议室发送任何 Bot：打开浏览器插件或 macOS 原生菜单栏纯音频采集端即可静默录制，搭配本机 **Apple Silicon MLX Whisper** 引擎，实现**零费用、不限时长、可离线、能认人**的会议逐字稿与结构化纪要。

---

## 核心能力

1. **双轨物理隔离录音（100% 锁定“我”与远端）**
   - **左声道（我的麦克风）**：物理隔离采集本机麦克风，逐字稿中 **100% 精准标注为「我」**，彻底告别单混音转写把“我”和同事混为一谈的问题。
   - **右声道（远端会议系统音频 / 网页标签页音频）**：直接捕获系统或标签页声音，兼容桌面客户端与网页端全部主流会议软件。
   - **双轨回声抑制 + 防丢缓存**：内置能量与文本相似度双轨回声消除，过滤外放串音；录制过程每 **3 秒** 自动持久化写入浏览器 **IndexedDB**，意外关闭或断电也可一键恢复分析；本地引擎在线时支持每 **12 秒** 滚动实时字幕预览。
2. **本地 Apple Silicon MLX Whisper 零费用高精度转写**
   - 本地后端默认调用 `mlx-whisper`（`mlx-community/whisper-large-v3-turbo`），在 M1 / M2 / M3 / M4 系列 Mac 上全速运行，**0 API 费用、不限会议时长、断网可用、原始音频永不出本机**。
   - 内置静音检测（VAD）与 Whisper 幻觉过滤，自动拦截无声片段的误识别文本。
3. **远端多说话人聚类与团队声纹库（跨会议自动认人）**
   - 对远端音频自动提取声学特征（MFCC + Log-Mel + 基频 F0）并执行无监督聚类，自动拆分为 `参会人 A`、`参会人 B`、`参会人 C`...
   - 在工作台点击任意远端标签改名（例如「王总」「张三」）并勾选**「记住声纹」**后，声纹特征会保存在本机，下次即使对方在另一款会议软件或多人混音中发言，也能自动实名识别。
4. **跨平台 Chrome 插件 + 可选 macOS 原生纯音频 App + 云端兼容兜底**
   - **Chrome / Edge MV3 插件（macOS / Windows / Linux 通用）**：支持 `双轨全量`、`仅录系统/会议音频`、`仅录麦克风（线下开会）` 与 `导入已有录音`（`.webm/.mp3/.m4a/.wav/.ogg`）。
   - **可选 macOS 14.2+ 原生纯音频菜单栏应用（`macos/`）**：基于 CoreAudio 纯系统音频采集，**零屏幕选择弹窗、不录任何画面**，戴耳机 / AirPods 中途插拔不断录。
   - **OpenAI 兼容接口（Windows / Linux / Intel Mac 同样可用）**：在插件右上角 `⚙️ 设置` 中可自由填写任意 OpenAI 兼容的云端 ASR（如硅基流动 SiliconFlow、OpenAI Whisper、Groq、自建 Faster-Whisper）与大模型总结接口（如 DeepSeek、通义千问、OpenAI、本地 Ollama）；不填 LLM Key 时也会自动使用内置中文规则分析器生成纪要。

---

## 全平台兼容矩阵

> **原理说明**：Meeting Scribe 通过采集「本机麦克风 + 操作系统/浏览器音频输出」工作，**无需任何会议软件授权、不注入会议客户端、不加入 Bot**，因此天然支持所有桌面与网页端音视频通话工具。

| 会议平台 / 使用场景 | 桌面客户端支持 | 网页版支持 | 推荐采集模式 (`captureMode`) | 采集操作指引 |
| :--- | :---: | :---: | :--- | :--- |
| **腾讯会议 / VooV Meeting** | ✅ | ✅ | `双轨全量 (dual)` | Chrome 选「整个屏幕」+ 勾选**共享系统音频**（网页版选对应标签页并勾选共享音频）；macOS 原生 App 支持自动检测通话状态与一键/自动开录 |
| **飞书会议 (Feishu / Lark)** | ✅ | ✅ | `双轨全量 (dual)` | 桌面端选「整个屏幕」+ 共享系统音频；网页版选飞书会议标签页 + 共享标签页音频 |
| **钉钉会议 (DingTalk)** | ✅ | ✅ | `双轨全量 (dual)` | 桌面端选「整个屏幕」+ 共享系统音频（或使用 macOS 原生菜单栏直录） |
| **企业微信 (WeCom)** | ✅ | — | `双轨全量 (dual)` | 桌面端选「整个屏幕」+ 共享系统音频（或使用 macOS 原生菜单栏直录） |
| **Zoom** | ✅ | ✅ | `双轨全量 (dual)` | 桌面端选「整个屏幕」+ 共享系统音频；Web 客户端选对应标签页 + 共享音频 |
| **Google Meet** | — | ✅ | `双轨全量 (dual)` | Chrome 弹窗直接切到「Chrome 标签页」选中 Meet 页面并勾选**同时共享标签页音频** |
| **Microsoft Teams** | ✅ | ✅ | `双轨全量 (dual)` | 桌面端选「整个屏幕」+ 共享系统音频；网页端选对应标签页 + 共享音频 |
| **Webex / Slack / Discord 等** | ✅ | ✅ | `双轨全量 (dual)` | 同上，支持任意浏览器标签页或系统音频通话（语音播客/在线培训亦适用） |
| **线下会议室面对面开会** | — | — | `仅录麦克风 (mic_only)` | 无需共享屏幕，只录麦克风并可搭配本地声纹区分现场参会人 |
| **历史录音 / 语音备忘录导入** | — | — | `导入已有录音` | 工作台直接导入 `.webm` / `.mp3` / `.m4a` / `.wav` / `.ogg` 自动转写、分人与出纪要 |

---

## 双轨物理隔离与转写架构

```mermaid
flowchart LR
    M["本机麦克风 (我的声音)"] -->|"左声道 · 100% 锁定「我」"| E["Chrome MV3 插件 / macOS 原生采集端"]
    R["系统音频 / 会议网页标签页 (腾讯/飞书/钉钉/Zoom/Meet/Teams)"] -->|"右声道 · 远端参会人"| E
    E -->|"WebM 双轨流 · 每 3 秒写 IndexedDB 防丢"| S["本地 FastAPI + MLX Whisper 引擎 (127.0.0.1:8765)"]
    E -.->|"Windows / Linux / 无本地服务可选"| C["OpenAI 兼容云端 ASR & LLM API"]
    S --> T["whisper-large-v3-turbo 语音转写 + 静音幻觉过滤"]
    T --> D["声学特征提取 (MFCC/F0) + 聚类分人 + 本地声纹匹配"]
    D --> F["双轨外放回声抑制 & 时间轴合并"]
    F --> A["智能纪要分析 (内置分析器 / DeepSeek / 通义 / Ollama)"]
    A --> O["工作台回听校验 · 一键导出 (.md / .txt / .srt / .json / .webm)"]
```

---

## 3 分钟快速上手

### 方式一：免编译极速试用 Chrome 插件（适合所有系统）

1. 前往 [GitHub Releases](https://github.com/bobobo2026/meeting-scribe/releases/latest) 下载压缩包 **`meeting-scribe-chrome-extension-v0.1.0.zip`** 并解压到本地文件夹。
2. 打开 Chrome（或 Edge）地址栏输入 `chrome://extensions/`，打开右上角 **「开发者模式」**。
3. 点击左上角 **「加载已解压的扩展程序」**，选择刚刚解压出的目录（内含 `manifest.json`）。
4. 点击浏览器右上角 **Meeting Scribe** 图标打开独立工作台：
   - **Windows / Linux / Intel Mac 用户**：可直接点击工作台右上角 `⚙️ 设置`，在「云端 ASR」与「云端大模型」中填入任意 OpenAI 兼容 API（如 SiliconFlow、OpenAI、Groq、DeepSeek、通义千问等）即可开录。
   - **Apple Silicon (M 系列) Mac 用户**：建议按下方「方式二」启动本地 MLX Whisper 引擎，享受**完全免费、无限时长、零隐私上传**的本机转写体验。

---

### 方式二：本地零费用 MLX Whisper 引擎 + 源码构建（推荐 Apple Silicon Mac）

#### 1. 环境准备
- macOS（Apple Silicon M1/M2/M3/M4 推荐，macOS 14.2+ 可额外使用原生纯音频 App）
- Python `3.11` 或 `3.12` + [`uv`](https://docs.astral.sh/uv/)、Node.js `18+` + `pnpm`、`ffmpeg`（用于本地音频格式解码）

#### 2. 启动本地转写与声纹引擎
```bash
git clone https://github.com/bobobo2026/meeting-scribe.git
cd meeting-scribe

# 首次运行将自动创建 server/.venv 并安装 FastAPI 与 mlx-whisper 依赖
./scripts/start-server.sh
```
> 引擎默认监听 `http://127.0.0.1:8765`。首次转写时将使用或自动拉取本地 HuggingFace 缓存中的 `mlx-community/whisper-large-v3-turbo` 模型。

#### 3. 构建并加载 Chrome 插件
```bash
pnpm install
pnpm run build
```
构建产物位于仓库下的 `extension/dist/` 目录，在 `chrome://extensions/` 中开启「开发者模式」并点击「加载已解压的扩展程序」选择该目录即可。

#### 4. （可选）启动 macOS 原生菜单栏纯音频直录 App
如果你不希望每次在 Chrome 弹窗里手动勾选「共享整个屏幕 + 系统音频」，可以直接编译并运行 `macos/` 原生纯音频伴侣应用（要求 macOS 14.2+，首次请在「系统设置 → 隐私与安全性」授予麦克风与「仅系统音频录制」权限）：
```bash
pnpm run app
```

---

## 会议纪要与多格式导出

转写分析完成后，右侧面板会呈现可直接在线编辑与回听的完整成果，并支持 5 种格式一键下载：

| 导出格式 | 内容与适用场景 |
| :--- | :--- |
| **`.md` 完整分析纪要** | 包含会议核心摘要、各发言人时长与字数占比统计表、关键拍板决议、待办行动项（Action Items 责任人/任务/时间节点）、议题时间轴脉络 + 完整分角色逐字稿（可直接导入飞书文档、Notion、Obsidian） |
| **`.txt` 纯文本逐字稿** | 带 `[mm:ss] 发言人：内容` 的纯净逐字稿，适合快速微信/邮件转发或喂给其他 AI 整理 |
| **`.srt` 时间轴字幕** | 标准 SubRip 字幕格式（精确到毫秒与说话人前缀），可直接配合会议录屏剪辑使用 |
| **`.json` 结构化数据** | 完整包含 `segments`、`speakerStats`、`speakerEmbeddings` 与 `analysis` JSON，方便二次开发与工作流接入 |
| **`.webm` 原始录音** | 保留完整原始会议双轨混音音频，支持工作台点击任意一句逐字稿秒级跳转回听 |

---

## 常见使用场景与问题（FAQ）

<details>
<summary><strong>1. 我不是腾讯会议 / 飞书 / Zoom 的主持人，没有云录制权限，可以用吗？</strong></summary>

完全可以。Meeting Scribe 在你自己的电脑本地采集麦克风与系统播放音频，不依赖会议主持人权限，也不会向会议室发送“某某开启了录制/AI 机器人已加入”的系统提示。

</details>

<details>
<summary><strong>2. 戴着耳机或 AirPods 开会，也能同时录到「我」和「远端同事」的声音吗？</strong></summary>

可以。左声道采集耳机或电脑麦克风（我），右声道采集系统音频/标签页音频（远端），戴耳机反而还能从物理上避免外放回声，双轨分离效果最佳。若使用 Chrome 网页版插件，请务必在共享弹窗底部勾选**「同时共享系统音频 / Share system audio」**；若使用 macOS 原生纯音频 App，还支持开会中途插拔耳机不断录。

</details>

<details>
<summary><strong>3. 这个项目真的完全免费、音频不会上传到第三方服务器吗？</strong></summary>

是的。当你使用本机 `./scripts/start-server.sh` 启动的 Apple Silicon MLX Whisper 引擎时，语音转写、说话人声纹聚类与基础中文纪要分析全部在你的本机 `127.0.0.1:8765` 完成，不产生任何按分钟计费的 SaaS 订阅费或 API 账单。只有当你在「⚙️ 设置」中主动填写了外部云端 ASR 或大模型 Key 时，才会向你指定配置的接口发起请求。

</details>

<details>
<summary><strong>4. Windows 或 Linux 电脑能不能使用？</strong></summary>

可以。Chrome / Edge MV3 插件本身跨平台支持 Windows 与 Linux（同样支持左声道麦克风 + 右声道共享系统/标签页音频双轨录制）。因为 `mlx-whisper` 专为 Apple Silicon 优化，非 Apple Silicon 设备只需在插件「⚙️ 设置」中把「语音识别模式」切为**「云端 OpenAI 兼容 ASR API」**（或填入自建的局域网 Faster-Whisper 服务地址）即可正常转写与生成纪要。

</details>

<details>
<summary><strong>5. 远端同事的声音经常分错人怎么办？如何提高声纹认人准确度？</strong></summary>

在开始录音前，如果知道远端大概有几位同事发言，可以在工作台上方**「远端人数」**下拉框提前指定人数（例如 2 人、3 人），聚类准确度会显著提升。会议结束后，点击逐字稿里任意一句的「参会人 A」标签修改为真实姓名并保持勾选**「同时保存声纹到本地团队库」**，下次开会即可自动实名匹配。

</details>

---

## 本地测试与质量校验

仓库内置完整的前端单测、后端单测与真实中文双轨合成语音端到端验证脚本：

```bash
# 1. 前端 TypeScript 类型检查 & Vitest 单元测试
pnpm run typecheck && pnpm test

# 2. Chrome 扩展打包与合规校验
pnpm run build

# 3. 后端 Python pytest 单元测试（回声抑制 / 声纹聚类 / 幻觉过滤 / 原生接口）
./scripts/test-server.sh

# 4. 真实中文多说话人双轨音频端到端测试（macOS 语音合成 + ffmpeg 双轨混编 + FastAPI 转写校验）
./scripts/test-e2e-audio.sh
```

---

## 开源协议与致谢

- 本项目基于 [MIT License](./LICENSE) 开源，欢迎 Star、Fork、提交 Issue 或 Pull Request 一起完善更多会议软件自动化适配与本地模型支持。
- 核心本地推理驱动于 [MLX Whisper](https://github.com/ml-explore/mlx-examples) 与 FastAPI。
