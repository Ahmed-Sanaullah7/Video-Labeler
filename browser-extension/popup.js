"use strict";
// The toolbar popup: is the app open, where do videos go, and buttons for the tab's video.

const $ = (id) => document.getElementById(id);

function describe(s) {
  const video = s.quality === "best" ? "best quality" : `up to ${s.quality}p`;
  return `Video ${video} · audio as ${s.audio_format.toUpperCase()}`;
}

async function refresh() {
  const s = await chrome.runtime.sendMessage({ type: "status" });
  $("dot").className = `dot ${s.ok ? "on" : "off"}`;
  $("status").textContent = s.ok ? `Connected to Video Labeler ${s.version}` : "The Video Labeler app isn't open";
  $("details").hidden = !s.ok;
  for (const b of document.querySelectorAll(".send button")) b.disabled = !s.ok;
  if (!s.ok) return;
  $("folder").textContent = s.folder || "No folder yet: pick one in the app's Downloader";
  $("as").textContent = describe(s) + (s.reuse_only ? " · only reuse-allowed videos" : "");
  $("now").textContent = s.running ? `Downloading${s.waiting ? `, ${s.waiting} waiting` : ""}` : "Ready";
}

async function send(media) {
  for (const b of document.querySelectorAll(".send button")) b.disabled = true;
  $("result").className = "";
  $("result").textContent = "Sending…";
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  // The page knows which video is playing (and its post, in a feed); without it, the tab's address.
  let found = null;
  try {
    found = await chrome.tabs.sendMessage(tab.id, { type: "link" }, { frameId: 0 });
  } catch (_) {
    // no content script here (a browser page, or opened before the extension was installed)
  }
  const reply = found && found.error ? found : await chrome.runtime.sendMessage({
    type: "grab", url: (found && found.url) || tab.url, title: found && found.url ? found.title : tab.title, media,
  });
  $("result").className = reply.ok ? "" : "err";
  $("result").textContent = reply.ok
    ? { queued: "Queued: it starts when the current download ends.", already: "Already added." }[reply.status]
      || `Downloading the ${media === "audio" ? "audio" : "video"} in the app.`
    : reply.error;
  refresh();
}

for (const b of document.querySelectorAll(".send button")) b.addEventListener("click", () => send(b.dataset.media));

chrome.storage.sync.get({ button: true }, (s) => { $("button").checked = s.button; });
$("button").addEventListener("change", (e) => chrome.storage.sync.set({ button: e.target.checked }));

refresh();
