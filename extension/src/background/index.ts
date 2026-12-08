chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;

  if (message.type === "OPEN_STUDIO") {
    const mode = String(message.mode || "dual");
    const title = String(message.title || "");
    const autoStart = message.autoStart ? "1" : "0";
    const asWindow = Boolean(message.asWindow);
    const params = new URLSearchParams({
      mode,
      title,
      autoStart,
    });
    const studioUrl = chrome.runtime.getURL(`studio.html?${params.toString()}`);

    if (asWindow) {
      chrome.windows
        .create({
          url: studioUrl,
          type: "popup",
          width: 1120,
          height: 780,
        })
        .then((win) => sendResponse({ ok: true, windowId: win.id }))
        .catch((err) => sendResponse({ ok: false, error: String(err) }));
      return true;
    }

    chrome.tabs
      .query({ url: chrome.runtime.getURL("studio.html*") })
      .then((tabs) => {
        if (tabs.length > 0 && tabs[0].id !== undefined) {
          return chrome.tabs.update(tabs[0].id, { active: true, url: studioUrl });
        }
        return chrome.tabs.create({ url: studioUrl });
      })
      .then((tab) => sendResponse({ ok: true, tabId: tab?.id }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  return false;
});
