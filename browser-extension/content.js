"use strict";
// A Download button on videos playing in the page (and on the one under the pointer). A click
// sends the video's link to the Video Speaker Labeler app through background.js; the app comes
// to the front and asks whether to save the video or only its audio.

(() => {
  if (window.videoLabelerButton) return;  // injected twice (e.g. after the extension reloads)
  window.videoLabelerButton = true;

  const MIN_W = 200, MIN_H = 110;  // smaller videos are thumbnails and decorations
  const SHOW_AFTER_PLAY = 4000;    // ms the button stays after a video starts playing
  const LABEL = "Download";
  const ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"
    stroke-linejoin="round"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/></svg>`;

  // Links to one video (or post) on the big sites. In a feed the button sends the post the
  // video belongs to, not the feed page.
  const POST_LINKS = [
    /^https?:\/\/(www\.|m\.)?youtube\.com\/(watch\?|shorts\/|embed\/|live\/)/,
    /^https?:\/\/youtu\.be\//,
    /^https?:\/\/(www\.)?tiktok\.com\/@[^/]+\/(video|photo)\/\d+/,
    /^https?:\/\/(www\.)?instagram\.com\/([^/]+\/)?(p|reels?|tv)\/[\w-]+/,
    /^https?:\/\/(www\.)?(twitter|x)\.com\/[^/]+\/status\/\d+/,
    /^https?:\/\/(www\.|m\.|web\.)?facebook\.com\/(.+\/videos\/|watch\/?\?v=|reel\/|share\/[rv]\/)/,
    /^https?:\/\/(www\.)?vimeo\.com\/\d+/,
    /^https?:\/\/(www\.)?dailymotion\.com\/video\//,
    // www., old., new., sh. ...; a subreddit's or a user's post. (Share links, /s/..., redirect
    // to these in the browser; yt-dlp doesn't take them itself, nor v.redd.it.)
    /^https?:\/\/(\w+\.)?reddit\.com\/((r|user)\/[^/]+\/)?comments\/[^/?#]+/,
  ];
  const isPostLink = (url) => POST_LINKS.some((re) => re.test(url));
  const MEDIA_FILE = /^https?:\/\/[^?#]+\.(mp4|m4v|webm|mov|mkv|ogv)([?#]|$)/i;

  let enabled = true;
  let host = null, button = null, label = null;
  let target = null;   // the video the button is on
  let pointerOn = false, busy = false, hideTimer = 0, frame = 0, lastMove = 0;

  const area = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
  const bigEnough = (v) => { const r = v.getBoundingClientRect(); return r.width >= MIN_W && r.height >= MIN_H; };

  // Some players (Reddit's <shreddit-player>) keep their <video> in a shadow root: out of reach
  // of document.querySelectorAll, and its "playing" events never get to the document.
  function shadowOf(el) {
    if (el.shadowRoot) return el.shadowRoot;
    // A closed shadow root (custom elements only): content scripts may still open it.
    if (el.localName.includes("-") && chrome.dom && chrome.dom.openOrClosedShadowRoot) {
      try { return chrome.dom.openOrClosedShadowRoot(el); } catch (_) { return null; }
    }
    return null;
  }

  const hooked = new WeakSet();
  let found = [], foundAt = -Infinity;
  // Every <video> on the page, inside shadow roots too (looked up at most every 400 ms).
  function allVideos() {
    const now = performance.now();
    if (now - foundAt < 400) return found.filter((v) => v.isConnected);
    const videos = [];
    const walk = (root) => {
      videos.push(...root.querySelectorAll("video"));
      for (const el of root.querySelectorAll("*")) {
        const shadow = shadowOf(el);
        if (!shadow) continue;
        if (!hooked.has(shadow)) {
          hooked.add(shadow);
          shadow.addEventListener("playing", onPlaying, true);
        }
        walk(shadow);
      }
    };
    walk(document);
    found = videos;
    foundAt = now;
    return videos;
  }

  // Up the tree, out of a shadow root to the element that holds it.
  const up = (el) => el.parentElement || (el.parentNode && el.parentNode.host) || null;

  const onReddit = /(^|\.)reddit\.com$/.test(location.hostname);

  // What the button says when it can't tell which post a video is in.
  const NO_POST = { ok: false, url: "", short: "Open the post",
    error: "Couldn't tell which post this video is in. Open the post itself and click again." };

  // A link to a post in one of the element's attributes: permalink="/r/...", data-permalink,
  // href (a card that is itself a link), ...
  function postLinkIn(el) {
    for (const { value } of el.attributes) {
      if (!/^(https?:\/\/|\/[^/])/.test(value)) continue;
      let url;
      try { url = new URL(value, location.href).href; } catch (_) { continue; }
      if (isPostLink(url)) return url;
    }
    return "";
  }

  // The post element around a video in a feed, e.g. Reddit's <shreddit-post permalink="/r/..."
  // post-title="..." id="t3_<post id>"> or old Reddit's <div data-permalink="/r/...">. Checked all
  // the way up: the player sits several shadow roots deep.
  function postAround(video) {
    for (let el = up(video); el; el = up(el)) {
      let url = postLinkIn(el);
      if (!url && onReddit && /^t3_[a-z0-9]+$/i.test(el.id)) url = `${location.origin}/comments/${el.id.slice(3)}/`;
      if (url) return { url, title: el.getAttribute("post-title") || "" };
    }
    return null;
  }

  // The first block around the video with links to posts in it. If they're links to several posts
  // (Reddit, where the block may be the whole feed), the one nearest the video on screen.
  function postLinkNear(video) {
    const v = video.getBoundingClientRect();
    const gap = (a) => {
      const r = a.getBoundingClientRect();
      if (!r.width && !r.height) return Infinity;  // hidden
      return Math.max(0, r.top - v.bottom, v.top - r.bottom);
    };
    const postId = (url) => (url.match(/\/comments\/([^/?#]+)/) || [, url])[1];
    for (let el = up(video), depth = 0; el && depth < 60; el = up(el), depth++) {
      const links = [...el.querySelectorAll("a[href]")].filter((a) => isPostLink(a.href));
      if (!links.length) continue;
      if (!onReddit || new Set(links.map((a) => postId(a.href))).size === 1) return links[0].href;
      return links.reduce((best, a) => (gap(a) < gap(best) ? a : best)).href;
    }
    return "";
  }

  // The link the app should download for this video, and its title when the page shows one.
  // null when there's nothing worth sending (a Reddit feed's address has no video in it).
  function videoPost(video) {
    const here = location.href;
    const main = allVideos().every((v) => v === video || area(v) <= area(video));
    if (isPostLink(here) && main) return { url: here, title: document.title };  // a video's own page
    const post = postAround(video);
    if (post) return post;
    const near = postLinkNear(video);
    if (near) return { url: near, title: "" };  // the post around the video, in a feed
    if (isPostLink(here)) return { url: here, title: document.title };
    const src = video.currentSrc || video.src || "";
    if (MEDIA_FILE.test(src)) return { url: src, title: document.title };  // a plain video file
    if (onReddit) return null;
    return { url: here, title: document.title };  // the app's downloader finds the video on the page
  }

  function makeButton() {
    host = document.createElement("div");
    host.id = "video-labeler-button";
    host.style.cssText = "all: initial; position: fixed; z-index: 2147483647; top: 0; left: 0; display: none;";
    const shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `<style>
      button { all: initial; box-sizing: border-box; display: flex; align-items: center; gap: 6px; height: 30px;
        padding: 0 12px 0 9px; border-radius: 15px; border: 1px solid rgba(255, 255, 255, .22);
        background: rgba(17, 17, 27, .82); color: #fff; font: 600 12.5px/1 "Segoe UI", system-ui, sans-serif;
        cursor: pointer; box-shadow: 0 2px 12px rgba(0, 0, 0, .35); backdrop-filter: blur(6px); white-space: nowrap; }
      button:hover { background: #6366f1; }
      button.ok { background: #16a34a; }
      button.err { background: #dc2626; }
      svg { width: 16px; height: 16px; flex: none; }
    </style><button type="button" title="Download this video with Video Speaker Labeler">${ICON}<span>${LABEL}</span></button>`;
    button = shadow.querySelector("button");
    label = button.querySelector("span");
    // Keep clicks to ourselves: the player underneath would pause or open the video.
    for (const type of ["pointerdown", "pointerup", "mousedown", "mouseup", "click", "dblclick"]) {
      button.addEventListener(type, (e) => e.stopPropagation());
    }
    button.addEventListener("click", send);
    host.addEventListener("mouseenter", () => { pointerOn = true; clearTimeout(hideTimer); });
    host.addEventListener("mouseleave", () => { pointerOn = false; hideSoon(800); });
    attach();
  }

  // In full screen only the full-screen element is drawn, so the button moves into it.
  function attach() {
    const full = document.fullscreenElement;
    const parent = full && !(full instanceof HTMLVideoElement) ? full : document.documentElement;
    if (host && host.parentNode !== parent) parent.appendChild(host);
  }

  function place() {
    cancelAnimationFrame(frame);
    if (!target || !target.isConnected || !bigEnough(target)) return hide();
    const r = target.getBoundingClientRect();
    if (r.bottom < 40 || r.top > innerHeight - 40) return hide();
    host.style.display = "block";
    host.style.top = `${Math.max(r.top, 0) + 10}px`;
    host.style.left = `${Math.min(r.right, innerWidth) - host.offsetWidth - 10}px`;
    frame = requestAnimationFrame(place);  // follow the video while the page scrolls
  }

  function show(video, ms = 0) {
    if (!enabled) return;
    if (!host) makeButton();
    target = video;
    clearTimeout(hideTimer);
    place();
    if (ms) hideSoon(ms);
  }

  function hide() {
    cancelAnimationFrame(frame);
    if (!host || busy) return;
    host.style.display = "none";
  }

  function hideSoon(ms) {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => { if (!pointerOn && !busy) hide(); }, ms);
  }

  function setState(cls, text, title = "") {
    button.classList.remove("ok", "err");
    if (cls) button.classList.add(cls);
    label.textContent = text;
    button.title = title || "Download this video with Video Speaker Labeler";
  }

  // The app asks video or audio only; the button only sends the link.
  async function send(e) {
    e.preventDefault();
    if (busy || !target) return;
    busy = true;
    const post = videoPost(target);
    let reply = NO_POST;
    if (post) {
      setState("", "Sending…");
      try {
        reply = await chrome.runtime.sendMessage({ type: "grab", ...post, media: "ask" });
      } catch (_) {
        reply = { ok: false, short: "Reload the page", error: "The extension was updated: reload this page." };
      }
    }
    if (reply && reply.ok) {
      setState("ok", "✓ Choose in the app", `Saving to ${reply.folder}`);
    } else {
      setState("err", (reply && reply.short) || "Can't send it", reply && reply.error);
    }
    setTimeout(() => {
      busy = false;
      setState("", LABEL);
      if (!pointerOn) hideSoon(1500);
    }, 3500);
  }

  // The pointer over a video, even one under the player's own controls.
  function videoAt(x, y) {
    let best = null;
    for (const v of allVideos()) {
      const r = v.getBoundingClientRect();
      if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom && bigEnough(v) && (!best || area(v) < area(best))) best = v;
    }
    return best;
  }

  document.addEventListener("mousemove", (e) => {
    if (!enabled || e.timeStamp - lastMove < 100) return;
    lastMove = e.timeStamp;
    const video = videoAt(e.clientX, e.clientY);
    if (video) show(video);
    else if (host && host.style.display !== "none" && !pointerOn) hideSoon(800);
  }, { passive: true, capture: true });  // capture: a player that stops mousemove can't hide it from us

  // "playing" doesn't bubble, so listen on the way down: on the document, and on every shadow
  // root allVideos() finds.
  function onPlaying(e) {
    if (e.target instanceof HTMLVideoElement && bigEnough(e.target)) show(e.target, SHOW_AFTER_PLAY);
  }
  document.addEventListener("playing", onPlaying, true);
  // Pick up players added to the page (a feed loading more posts) before the pointer gets there.
  setInterval(() => { if (enabled && !document.hidden) allVideos(); }, 2000);

  document.addEventListener("fullscreenchange", attach);

  // Where the page was last right-clicked: the right-click menu asks which video was under it.
  let lastContext = null;
  document.addEventListener("contextmenu", (e) => { lastContext = { x: e.clientX, y: e.clientY }; }, true);

  chrome.runtime.onMessage.addListener((message, _sender, reply) => {
    if (message.type === "link") {
      // The popup's "Download this tab's video": the main video (the biggest, playing ones first).
      const videos = allVideos().filter(bigEnough)
        .sort((a, b) => (a.paused - b.paused) || area(b) - area(a));
      reply(videos.length ? videoPost(videos[0]) || NO_POST : { url: location.href, title: document.title });
    } else if (message.type === "context") {
      // The right-click menu on a video: its post (in a feed the page's address is no use).
      const video = lastContext && videoAt(lastContext.x, lastContext.y);
      reply(video ? videoPost(video) || NO_POST : { url: "" });
    }
    return false;
  });

  chrome.storage.sync.get({ button: true }, (s) => { enabled = s.button; });
  chrome.storage.onChanged.addListener((changes) => {
    if (!changes.button) return;
    enabled = changes.button.newValue;
    if (!enabled) hide();
  });
})();
