import { checkLocalEngineHealth } from "../shared/api";
import { loadDetectedParticipants, loadSettings } from "../shared/storage";

async function initPopup() {
  const statusEl = document.getElementById("engineStatus")!;
  const titleInput = document.getElementById("quickTitle") as HTMLInputElement;
  const btnWindow = document.getElementById("btnWindow")!;
  const btnTab = document.getElementById("btnTab")!;

  const now = new Date();
  const defaultTitle = `腾讯会议纪要_${now.getMonth() + 1}月${now.getDate()}日_${String(
    now.getHours()
  ).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}`;
  titleInput.value = defaultTitle;

  const detected = await loadDetectedParticipants();
  if (detected?.pageTitle && detected.pageTitle !== "腾讯会议") {
    titleInput.value = detected.pageTitle;
  }

  const settings = await loadSettings();
  const health = await checkLocalEngineHealth(settings.localServerUrl);
  if (health?.status === "ok") {
    statusEl.textContent = health.localModelCached
      ? `本地引擎就绪（Whisper Turbo · 已存声纹 ${health.voiceprintsCount} 人）`
      : `本地引擎在线（端口 8765）`;
    statusEl.className = "status-line ok";
  } else {
    statusEl.textContent = "本地引擎未启动（可运行 ./scripts/start-server.sh 或使用云端 Key）";
    statusEl.className = "status-line warn";
  }

  const openStudio = (asWindow: boolean) => {
    chrome.runtime.sendMessage(
      {
        type: "OPEN_STUDIO",
        mode: "dual",
        title: titleInput.value.trim() || defaultTitle,
        asWindow,
      },
      () => {
        window.close();
      }
    );
  };

  btnWindow.addEventListener("click", () => openStudio(true));
  btnTab.addEventListener("click", () => openStudio(false));
}

initPopup();
