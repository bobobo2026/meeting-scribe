(() => {
  const ROOT_ID = "meeting-scribe-floating-pill";
  if (document.getElementById(ROOT_ID)) return;

  const PARTICIPANTS_KEY = "meeting_scribe_participants";

  function extractVisibleParticipants(): string[] {
    const selectors = [
      "[class*='member-name']",
      "[class*='participant-name']",
      "[class*='user-name']",
      "[class*='nickname']",
      "[data-testid*='participant']",
    ];
    const seen = new Set<string>();
    for (const sel of selectors) {
      document.querySelectorAll(sel).forEach((el) => {
        const txt = (el.textContent || "").trim();
        if (txt && txt.length >= 2 && txt.length <= 24 && !/\d{2}:\d{2}/.test(txt)) {
          seen.add(txt);
        }
      });
    }
    return Array.from(seen).slice(0, 20);
  }

  function syncParticipants() {
    const names = extractVisibleParticipants();
    const title = document.title.replace(/\s*-\s*腾讯会议.*$/i, "").trim() || "腾讯会议";
    try {
      chrome.storage?.local?.set({
        [PARTICIPANTS_KEY]: {
          names,
          pageTitle: title,
          url: window.location.href,
          updatedAt: new Date().toISOString(),
        },
      });
    } catch {
      // Ignore extension context invalidated
    }
  }

  const host = document.createElement("div");
  host.id = ROOT_ID;
  host.style.position = "fixed";
  host.style.right = "20px";
  host.style.bottom = "84px";
  host.style.zIndex = "2147483647";
  const shadow = host.attachShadow({ mode: "open" });

  shadow.innerHTML = `
    <style>
      .pill {
        display: flex;
        align-items: center;
        gap: 8px;
        background: rgba(15, 23, 42, 0.92);
        color: #f8fafc;
        border: 1px solid rgba(52, 211, 153, 0.45);
        border-radius: 999px;
        padding: 8px 14px;
        font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
        font-size: 12px;
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.35);
        backdrop-filter: blur(10px);
      }
      .dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        background: #10b981;
        box-shadow: 0 0 8px #10b981;
      }
      button {
        border: none;
        border-radius: 999px;
        padding: 5px 10px;
        font-size: 12px;
        font-weight: 600;
        cursor: pointer;
        background: #10b981;
        color: #022c22;
      }
      button:hover {
        background: #34d399;
      }
      .close-btn {
        background: transparent;
        color: #94a3b8;
        padding: 2px 5px;
      }
      .close-btn:hover {
        background: rgba(255,255,255,0.08);
        color: #ffffff;
      }
    </style>
    <div class="pill">
      <span class="dot"></span>
      <span>纪要助手</span>
      <button id="openBtn" type="button">打开双轨录音台</button>
      <button id="closeBtn" class="close-btn" type="button" title="收起">✕</button>
    </div>
  `;

  shadow.getElementById("openBtn")?.addEventListener("click", () => {
    syncParticipants();
    const title = document.title.replace(/\s*-\s*腾讯会议.*$/i, "").trim() || "腾讯会议";
    chrome.runtime.sendMessage({
      type: "OPEN_STUDIO",
      mode: "dual",
      title,
      asWindow: true,
    });
  });

  shadow.getElementById("closeBtn")?.addEventListener("click", () => {
    host.remove();
  });

  document.body.appendChild(host);
  syncParticipants();
  setInterval(syncParticipants, 6000);
})();
