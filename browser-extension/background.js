"use strict";
// Finds the Video Speaker Labeler app on this PC and hands it the videos the Download button
// (content.js), the right-click menu and the popup send. The app downloads them with its
// Downloader's settings (downloader.py, /api/download/grab).

const PORTS = Array.from({ length: 10 }, (_, i) => 5000 + i);  // where the app listens (main.py, PORT_TRIES)
const NOT_RUNNING = { ok: false, short: "Open Video Labeler", error: "The Video Speaker Labeler app isn't open. Open it, then click again." };

async function call(port, path, options = {}, ms = 1500) {
  const stop = new AbortController();
  const timer = setTimeout(() => stop.abort(), ms);
  try {
    return await fetch(`http://127.0.0.1:${port}${path}`, { ...options, signal: stop.signal });
  } finally {
    clearTimeout(timer);
  }
}

// The app's port, tried first where it was last time.
async function findApp() {
  const { port } = await chrome.storage.session.get("port");
  for (const p of port ? [port, ...PORTS.filter((q) => q !== port)] : PORTS) {
    try {
      const info = await (await call(p, "/api/version", {}, 700)).json();
      if (info.app === "VideoLabeler") {
        if (p !== port) await chrome.storage.session.set({ port: p });
        return { port: p, version: info.version };
      }
    } catch (_) {
      // nothing there, or something else: try the next port
    }
  }
  return null;
}

// media: "video", "audio" (only the sound), or "ask": the app comes to the front and asks.
async function grab(url, title = "", media = "ask") {
  const app = await findApp();
  if (!app) return NOT_RUNNING;
  let response;
  try {
    response = await call(app.port, "/api/download/grab", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, title, media }),
    }, 5000);
  } catch (_) {
    return NOT_RUNNING;
  }
  const body = await response.json().catch(() => ({}));
  if (response.ok && body.status === "ask" && !body.window) await showAppTab(app.port);
  if (response.ok) return body;
  if (response.status === 409) return { ok: false, short: "Set up the Downloader", error: body.error };
  return { ok: false, short: "Can't send it", error: body.error || `The app answered ${response.status}.` };
}

// The app runs in a browser tab (no window of its own to bring forward): show that tab, where it asks.
async function showAppTab(port) {
  const tabs = await chrome.tabs.query({ url: `http://127.0.0.1:${port}/*` });
  if (!tabs.length) return chrome.tabs.create({ url: `http://127.0.0.1:${port}/` });
  await chrome.tabs.update(tabs[0].id, { active: true });
  await chrome.windows.update(tabs[0].windowId, { focused: true });
}

// For the popup: is the app open, and where do videos go?
async function status() {
  const app = await findApp();
  if (!app) return { ok: false };
  try {
    return { ...(await (await call(app.port, "/api/download/grab")).json()), version: app.version };
  } catch (_) {
    return { ok: false };
  }
}

// A tick or a cross on the toolbar button, for the right-click menu (it has no button to change).
function flash(tabId, reply) {
  if (tabId === undefined) return;
  chrome.action.setBadgeBackgroundColor({ tabId, color: reply.ok ? "#16a34a" : "#dc2626" });
  chrome.action.setBadgeText({ tabId, text: reply.ok ? "✓" : "!" });
  chrome.action.setTitle({ tabId, title: reply.ok ? "Video Labeler: sent to the app" : `Video Labeler: ${reply.error}` });
  setTimeout(() => {
    chrome.action.setBadgeText({ tabId, text: "" });
    chrome.action.setTitle({ tabId, title: "Video Labeler" });
  }, 5000);
}

// Two items, so the browser groups them under the extension's name: Download video / audio only.
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    const contexts = ["video", "link", "page"];
    chrome.contextMenus.create({ id: "video", title: "Download video", contexts });
    chrome.contextMenus.create({ id: "audio", title: "Download audio only", contexts });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  // A link (e.g. a thumbnail) is that video.
  if (info.linkUrl) return flash(tab && tab.id, await grab(info.linkUrl, "", info.menuItemId));
  // A video: the page knows which post it belongs to (in a feed the page's address is no use).
  let found = null;
  if (tab && tab.id !== undefined) {
    try {
      found = await chrome.tabs.sendMessage(tab.id, { type: "context" }, { frameId: info.frameId || 0 });
    } catch (_) {
      // no content script here (a browser page, or opened before the extension was installed)
    }
  }
  if (found && found.error) return flash(tab && tab.id, found);  // a video, but which post it's in is unknown
  const url = (found && found.url) || (info.mediaType === "video" && info.frameUrl) || info.pageUrl;
  const title = found && found.url ? found.title : (tab && tab.title) || "";
  flash(tab && tab.id, await grab(url, title, info.menuItemId));
});

chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message.type === "grab") grab(message.url, message.title, message.media).then(reply);
  else if (message.type === "status") status().then(reply);
  else return false;
  return true;  // the reply comes later
});
