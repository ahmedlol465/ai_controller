/* Computer Agent Bridge - background page.
 *
 * Connects back to the local Python agent over a token-authenticated WebSocket
 * on 127.0.0.1, and executes tab-level commands (open/activate/capture) plus
 * forwards page-level commands to the content script.
 *
 * This extension never reads passwords, never stores credentials, and never
 * talks to any remote server. Only 127.0.0.1 is used.
 */

"use strict";

let AGENT = null;          // {ws_url, token}
let socket = null;
let reconnectTimer = null;
let targetTabId = null;

async function getConfig() {
  if (AGENT) return AGENT;
  const response = await fetch(browser.runtime.getURL("config.json"));
  AGENT = await response.json();
  return AGENT;
}

function scheduleReconnect() {
  if (reconnectTimer !== null) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect().catch(() => scheduleReconnect());
  }, 2000);
}

async function connect() {
  const cfg = await getConfig();
  socket = new WebSocket(cfg.ws_url);

  socket.onopen = () => {
    socket.send(JSON.stringify({
      event: "hello",
      token: cfg.token,
      version: "0.1.0",
      userAgent: navigator.userAgent
    }));
  };

  socket.onmessage = async (event) => {
    let message;
    try {
      message = JSON.parse(event.data);
    } catch (err) {
      return;
    }
    if (!message || message.event) return;
    const id = message.id;
    try {
      const result = await handle(message.cmd, message.args || {});
      socket.send(JSON.stringify({ id, ok: true, result }));
    } catch (err) {
      const text = (err && err.message) ? err.message : String(err);
      try {
        socket.send(JSON.stringify({ id, ok: false, error: text }));
      } catch (ignored) {
        /* socket already gone */
      }
    }
  };

  socket.onclose = () => {
    socket = null;
    scheduleReconnect();
  };

  socket.onerror = () => {
    try { socket.close(); } catch (ignored) { /* ignore */ }
  };
}

/* ------------------------------------------------------------------ tabs */

async function activateTab(tab) {
  try {
    await browser.tabs.update(tab.id, { active: true });
  } catch (ignored) { /* tab may be gone */ }
  try {
    await browser.windows.update(tab.windowId, { focused: true });
  } catch (ignored) { /* window may be gone */ }
}

function waitForLoad(tabId, timeoutMs) {
  timeoutMs = timeoutMs || 30000;
  return new Promise((resolve) => {
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      try { browser.tabs.onUpdated.removeListener(listener); } catch (ignored) { /* ignore */ }
      resolve();
    };
    const listener = (id, info) => {
      if (id === tabId && info && info.status === "complete") finish();
    };
    browser.tabs.onUpdated.addListener(listener);
    const timer = setTimeout(finish, timeoutMs);
    browser.tabs.get(tabId).then((tab) => {
      if (tab && tab.status === "complete") finish();
    }).catch(finish);
  });
}

async function ensureTab(startUrl) {
  if (targetTabId !== null) {
    try {
      const tab = await browser.tabs.get(targetTabId);
      if (tab) {
        await activateTab(tab);
        return tab;
      }
    } catch (ignored) {
      targetTabId = null;
    }
  }
  const url = (startUrl && startUrl !== "about:blank") ? startUrl : "about:blank";
  const created = await browser.tabs.create({ url, active: true });
  targetTabId = created.id;
  await waitForLoad(created.id);
  return await browser.tabs.get(created.id);
}

async function sendToContent(tabId, cmd, args, timeoutMs) {
  timeoutMs = timeoutMs || 15000;
  const call = browser.tabs.sendMessage(tabId, { cmd, args: args || {} });
  const timeout = new Promise((resolve, reject) => {
    setTimeout(() => reject(new Error("content script command '" + cmd + "' timed out")), timeoutMs);
  });
  return Promise.race([call, timeout]);
}

async function tabInfo(tab) {
  return {
    tabId: tab.id,
    url: tab.url || "",
    title: tab.title || ""
  };
}

/* ------------------------------------------------------------------ commands */

async function handle(cmd, args) {
  if (cmd === "ping") {
    return { pong: true, version: "0.1.0" };
  }

  if (cmd === "ensure") {
    const tab = await ensureTab(args.start_url);
    return await tabInfo(tab);
  }

  if (cmd === "state") {
    const tab = await ensureTab(args.start_url);
    let viewport;
    try {
      viewport = await sendToContent(tab.id, "viewport", {});
    } catch (ignored) {
      viewport = { width: 1280, height: 720, dpr: 1 };
    }
    const tabs = await browser.tabs.query({ windowId: tab.windowId });
    return {
      url: tab.url || "",
      title: tab.title || "",
      tabs: tabs.length,
      viewport
    };
  }

  if (cmd === "screenshot") {
    const tab = await ensureTab(args.start_url);
    await activateTab(tab);
    await new Promise((resolve) => setTimeout(resolve, 120));
    const dataUrl = await browser.tabs.captureVisibleTab(tab.windowId, { format: "png" });
    return { data_url: dataUrl };
  }

  if (cmd === "navigate") {
    const tab = await ensureTab(args.start_url);
    await browser.tabs.update(tab.id, { url: args.url });
    await waitForLoad(tab.id);
    const current = await browser.tabs.get(tab.id);
    return await tabInfo(current);
  }

  if (cmd === "back") {
    const tab = await ensureTab(args.start_url);
    await browser.tabs.goBack(tab.id);
    await waitForLoad(tab.id);
    const current = await browser.tabs.get(tab.id);
    return await tabInfo(current);
  }

  if (cmd === "new_tab") {
    const tab = await ensureTab(args.start_url);
    const created = await browser.tabs.create({ url: "about:blank", active: true });
    targetTabId = created.id;
    const tabs = await browser.tabs.query({ windowId: tab.windowId });
    return { tabId: created.id, url: created.url || "", tabs: tabs.length };
  }

  const tab = await ensureTab(args.start_url);
  await activateTab(tab);
  const result = await sendToContent(tab.id, cmd, args);
  return result;
}

connect().catch(() => scheduleReconnect());
