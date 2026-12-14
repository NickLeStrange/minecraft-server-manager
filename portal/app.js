/* SPDX-License-Identifier: AGPL-3.0-or-later
 * Copyright (C) 2026 NickLeStrange */
/* Overworldly: the web portal.
 *
 * One page. It signs in (password, then the authenticator app's code), opens the live event
 * stream (/api/events: a snapshot first, then every change as it happens) and runs actions with
 * /api/call, exactly the actions the desktop app uses. The service checks every permission
 * itself; this page only hides what the user can't do.
 *
 * Everything shown is made with DOM calls and textContent (never innerHTML), so nothing a
 * server or a user writes (console lines, names, MOTDs…) can run as code here.
 */
"use strict";

// This page's version (the ?v= the portal put on the script's address). After the app is
// updated the portal's version changes, and an open page loads itself again (see onEvent).
const PAGE_VERSION = (() => {
  try { return new URL(document.currentScript.src).searchParams.get("v") || ""; } catch (e) { return ""; }
})();

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

/** Make an element: h("div", {class: "x", onclick: fn}, child, "text", …). */
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else if (k === "checked" || k === "disabled" || k === "selected" || k === "hidden") el[k] = !!v;
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (sel, root) => (root || document).querySelector(sel);

/** Bytes as text (1.2 GB). */
function fmtBytes(n) {
  if (n === null || n === undefined) return "?";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i ? n.toFixed(1) : n) + " " + u[i];
}

/** A time (seconds since 1970, or ISO text) as local text. */
function fmtTime(t) {
  if (!t) return "never";
  const d = typeof t === "number" ? new Date(t * 1000) : new Date(t);
  const today = new Date();
  const same = d.toDateString() === today.toDateString();
  return same ? "today " + d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})
    : d.toLocaleString([], {day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit"});
}

/** Seconds as "1 h 05 min" / "4 min 10 s". */
function fmtSpan(s) {
  s = Math.max(0, Math.round(s));
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  if (hh) return `${hh} h ${String(mm).padStart(2, "0")} min`;
  if (mm) return `${mm} min ${String(ss).padStart(2, "0")} s`;
  return `${ss} s`;
}

/** Show a short message at the bottom. */
function toast(text, bad) {
  const t = h("div", {class: "toast" + (bad ? " bad" : "")}, text);
  $("#toasts").append(t);
  setTimeout(() => t.remove(), bad ? 8000 : 4000);
}

/** Ask a yes/no question in a dialog; resolves true for yes. */
function confirmBox(title, text, yes, danger) {
  return new Promise(resolve => {
    const d = h("dialog", {},
      h("div", {class: "panel"}, h("h2", {}, title), ...[].concat(text).map(t => h("p", {}, t)),
        h("div", {class: "row end"},
          h("button", {class: "btn", onclick: () => { d.close(); resolve(false); }}, "Cancel"),
          h("button", {class: "btn " + (danger ? "danger" : "go"), onclick: () => { d.close(); resolve(true); }}, yes))));
    d.addEventListener("close", () => { d.remove(); resolve(false); });
    document.body.append(d);
    d.showModal();
  });
}

/** A dialog with any content; returns {dialog, close}. */
function dialogBox(...content) {
  const d = h("dialog", {}, h("div", {class: "panel"}, ...content));
  d.addEventListener("close", () => d.remove());
  document.body.append(d);
  d.showModal();
  return d;
}

// ---------------------------------------------------------------------------
// Talking to the service
// ---------------------------------------------------------------------------

let callSeq = 0;
const progressFns = {};       // call id -> fn(done, total, text)

/** POST JSON to the portal (with the header that shows it came from this page). */
async function post(path, body) {
  const r = await fetch(path, {
    method: "POST", credentials: "same-origin", cache: "no-store",
    headers: {"Content-Type": "application/json", "X-MCSM": "1"}, body: JSON.stringify(body || {}),
  });
  let data = {};
  try { data = await r.json(); } catch (e) { /* not JSON */ }
  if (r.status === 401 && path === "/api/call") { signedOut(); }
  if (!r.ok) throw new Error(data.error || `The portal answered ${r.status}.`);
  return data;
}

/** Run an action; resolves with its value, rejects with its message. onProgress(done, total, text). */
async function call(name, params, onProgress) {
  const id = ++callSeq;
  if (onProgress) progressFns[id] = onProgress;
  try {
    const r = await post("/api/call", {id, call: name, params: params || {}});
    if (!r.ok) throw new Error(r.error);
    return r.value;
  } finally {
    delete progressFns[id];
  }
}

/** call(), showing an error as a toast; resolves undefined if it failed. */
async function act(name, params, okText, onProgress) {
  try {
    const v = await call(name, params, onProgress);
    if (okText) toast(okText);
    return v === undefined ? true : v;
  } catch (e) {
    toast(e.message, true);
    return undefined;
  }
}

// ---------------------------------------------------------------------------
// State: what the service told us
// ---------------------------------------------------------------------------

const S = {
  account: null,     // {name, perms, servers, commands, idle}
  consts: null,
  servers: {},       // id -> {cfg, status, props, log, stats, sched, busy}
  order: [],
  templates: [],
  mem: null,         // [total, used] of the computer
  net: [],           // the computer's network use: [time, received/s, sent/s, received, sent]
  publicIp: null,    // this network's internet address, once looked up
  es: null,          // the EventSource
};

/** True if the user has a permission (for a server, if given). */
function can(perm, sid) {
  if (!S.account || !S.account.perms.includes(perm)) return false;
  return !sid || !S.account.servers || S.account.servers.includes(sid);
}

function openEvents() {
  if (S.es) S.es.close();
  const es = new EventSource("/api/events");
  S.es = es;
  es.onmessage = m => {
    let ev;
    try { ev = JSON.parse(m.data); } catch (e) { return; }
    onEvent(ev);
  };
  es.onerror = () => {
    // the browser reconnects by itself; if we were signed out, the next snapshot fails
    if (es.readyState === EventSource.CLOSED) setTimeout(checkSignedIn, 3000);
  };
}

async function checkSignedIn() {
  try {
    await call("hello", {});
  } catch (e) {
    if (S.account !== null || !$("#name")) signedOut();
    return;
  }
  openEvents();
}

const MAX_LOG = 2000;
let serverWatch = null;     // fn(event) for an open dialog following a server (the update dialog)

function onEvent(ev) {
  switch (ev.ev) {
    case "snapshot": {
      // an older page (opened before an update): load the new one, once per version
      if (ev.portal_version && PAGE_VERSION && ev.portal_version !== PAGE_VERSION
          && sessionStorage.getItem("mcsm_reloaded") !== ev.portal_version) {
        sessionStorage.setItem("mcsm_reloaded", ev.portal_version);
        location.reload();
        return;
      }
      S.account = ev.account;
      S.version = ev.version || "";
      S.consts = ev.consts;
      S.templates = ev.templates;
      S.net = ev.net || [];
      S.servers = {};
      S.order = [];
      for (const s of ev.servers) addServer(s);
      renderTop();
      route();
      break;
    }
    case "signed_out":
      signedOut("You've been signed out.");
      break;
    case "progress": {
      const fn = progressFns[ev.call];
      if (fn) fn(...ev.data);
      break;
    }
    case "server": {
      const s = S.servers[ev.id];
      if (!s) return;
      if (serverWatch) serverWatch(ev);
      if (ev.status) s.status = ev.status;
      if (ev.props) s.props = ev.props;
      if (ev.what === "log") {
        s.log.push(ev.data);
        if (s.log.length > MAX_LOG) s.log.splice(0, s.log.length - MAX_LOG);
        if (view.sid === ev.id && view.tab === "console") appendLine(ev.data, true);
        return;
      }
      if (ev.what === "progress") { s.busy = {data: ev.data, label: ev.label}; updateBusy(ev.id); return; }
      if (ev.what === "state" && s.status.state !== "Working") s.busy = null;
      if (ev.what === "completion") { s.completion = null; }
      renderSide();
      if (view.sid === ev.id) refreshServer(ev.what);
      break;
    }
    case "cfg": {
      const s = S.servers[ev.id];
      if (!s) return;
      s.cfg = ev.cfg;
      renderSide();
      if (view.sid === ev.id) refreshServer("cfg");
      break;
    }
    case "templates":
      S.templates = ev.templates;
      if (view.sid || view.name === "templates") refreshServer("templates");
      break;
    case "servers":
      if (ev.added) { addServer(ev.added); }
      if (ev.removed) { delete S.servers[ev.removed]; S.order = S.order.filter(x => x !== ev.removed); if (view.sid === ev.removed) location.hash = "#/"; }
      renderSide();
      if (view.name === "home") route();
      break;
    case "stats": {
      const s = S.servers[ev.id];
      if (!s) return;
      s.stats.push(ev.sample);
      if (s.stats.length > 180) s.stats.shift();
      if (view.sid === ev.id && view.tab === "status") refreshServer("stats");
      break;
    }
    case "tick":
      S.mem = ev.mem;
      if (ev.net && (!S.net.length || ev.net[0] > S.net[S.net.length - 1][0])) {
        S.net.push(ev.net);
        if (S.net.length > 155) S.net.shift();
      }
      for (const [sid, sc] of Object.entries(ev.sched || {})) if (S.servers[sid]) S.servers[sid].sched = sc;
      if (view.sid) updateCountdown();
      if (view.sid && view.tab === "status") refreshServer("tick");
      break;
    case "notice":
      if (S.servers[ev.id] && ev.text) toast(ev.text, true);
      break;
  }
}

function addServer(snap) {
  const id = snap.cfg.id;
  S.servers[id] = {cfg: snap.cfg, status: snap.status, props: snap.props, log: snap.log.slice(-MAX_LOG),
                   stats: snap.stats, sched: snap.sched, busy: null};
  if (!S.order.includes(id)) S.order.push(id);
}

// ---------------------------------------------------------------------------
// Signing in
// ---------------------------------------------------------------------------

function signedOut(message) {
  if (S.es) { S.es.close(); S.es = null; }
  S.account = null;
  renderTop();
  showSignIn(message);
}

function showSignIn(message) {
  const err = h("p", {class: "error", role: "alert"}, message && message !== "You've been signed out." ? message : "");
  const name = h("input", {type: "text", id: "name", autocomplete: "username", required: true, autocapitalize: "none", spellcheck: "false"});
  const pw = h("input", {type: "password", id: "pw", autocomplete: "current-password", required: true});
  const btn = h("button", {class: "btn go", type: "submit"}, "Next");
  const form = h("form", {onsubmit: async e => {
    e.preventDefault();
    btn.disabled = true;
    err.textContent = "";
    try {
      const r = await post("/api/login", {name: name.value, password: pw.value});
      pw.value = "";
      if (r.next === "enroll") showEnroll(r); else showCode();
    } catch (ex) {
      err.textContent = ex.message;
      btn.disabled = false;
    }
  }},
    h("h2", {}, "Sign in"),
    message === "You've been signed out." ? h("p", {}, message) : null,
    h("label", {for: "name"}, "User name"), name,
    h("label", {for: "pw"}, "Password"), pw,
    err, h("div", {class: "row end"}, btn),
    h("p", {class: "hint"}, h("a", {href: "/help/#web-portal", target: "_blank", rel: "noopener"}, "Help")));
  setMain(h("div", {class: "panel narrow"}, form));
  name.focus();
}

function codeForm(title, intro, path, extra) {
  const err = h("p", {class: "error", role: "alert"});
  const code = h("input", {type: "text", id: "code", inputmode: "numeric", autocomplete: "one-time-code",
                           pattern: "[0-9 ]{6,7}", maxlength: "7", required: true});
  const btn = h("button", {class: "btn go", type: "submit"}, "Sign In");
  const form = h("form", {onsubmit: async e => {
    e.preventDefault();
    btn.disabled = true;
    err.textContent = "";
    try {
      await post(path, {code: code.value});
      start();
    } catch (ex) {
      err.textContent = ex.message;
      btn.disabled = false;
      code.value = "";
      if (/Start again/.test(ex.message)) setTimeout(() => showSignIn(ex.message), 1500);
    }
  }}, h("h2", {}, title), h("p", {}, intro), extra,
    h("label", {for: "code"}, "6-digit code"), code, err,
    h("div", {class: "row end"}, h("button", {class: "btn", type: "button", onclick: () => showSignIn()}, "Back"), btn));
  setMain(h("div", {class: "panel narrow"}, form));
  code.focus();
}

function showCode() {
  codeForm("Authenticator code", "Open the authenticator app on your phone and type the code it shows for this portal (it may be listed under an earlier name of the app).",
           "/api/login/code");
}

function showEnroll(r) {
  const img = h("img", {alt: "QR code to scan with your authenticator app",
                        src: "data:image/svg+xml;base64," + btoa(r.qr)});
  const key = r.secret.replace(/(.{4})/g, "$1 ").trim();
  codeForm("Set up your authenticator app",
    "Signing in needs a code from an app on your phone as well as your password. Install an authenticator app " +
    "(such as Google Authenticator, Microsoft Authenticator, Aegis or 2FAS), scan this code with it, then type the code it shows.",
    "/api/login/enroll",
    h("div", {}, h("div", {class: "qr"}, img), h("p", {class: "hint"}, "Can't scan it? Type this key into the app instead:"),
      h("p", {class: "key"}, key)));
}

async function signOut() {
  try { await post("/api/logout", {}); } catch (e) { /* signed out anyway */ }
  signedOut("You've been signed out.");
}

// ---------------------------------------------------------------------------
// The frame: header links and the side list
// ---------------------------------------------------------------------------

function toggleTheme() {
  const night = document.documentElement.dataset.theme !== "night";
  document.documentElement.dataset.theme = night ? "night" : "day";
  try { localStorage.setItem("mcsm-theme", night ? "night" : "day"); } catch (e) { /* private mode */ }
}

function renderTop() {
  const top = $("#top");
  top.replaceChildren();
  const theme = h("button", {class: "btn small", onclick: toggleTheme, title: "Day or night colours"}, "☀/☾");
  const help = h("a", {class: "btn small", href: "/help/", target: "_blank", rel: "noopener"}, "Help");
  if (!S.account) { top.append(help, theme); return; }
  top.append(h("span", {class: "who"}, S.account.name), h("a", {class: "btn small", href: "#/account"}, "Account"),
             help, theme, h("button", {class: "btn small", onclick: signOut}, "Sign Out"));
}

let view = {};

function setMain(...content) {
  const main = $("#main");
  main.replaceChildren(...content);
}

function frame(content) {
  const side = h("nav", {class: "side panel", id: "side", "aria-label": "Servers"});
  setMain(h("div", {class: "layout"}, side, h("div", {id: "content"}, content)));
  renderSide();
}

function renderSide() {
  const side = $("#side");
  if (!side) return;
  const items = S.order.map(id => {
    const s = S.servers[id];
    const st = s.status.state;
    return h("li", {}, h("a", {href: `#/s/${id}/console`, class: view.sid === id ? "active" : ""},
      h("span", {class: "dot " + st, title: st}), h("span", {class: "grow"}, s.cfg.name),
      st === "Running" ? h("span", {class: "count"}, `${s.status.players.length}/${s.status.max_players || "?"}`) : null));
  });
  const admin = [];
  if (can("create")) admin.push(h("li", {}, h("a", {href: "#/new", class: view.name === "new" ? "active" : ""}, "＋ New server")));
  if (can("templates")) admin.push(h("li", {}, h("a", {href: "#/templates", class: view.name === "templates" ? "active" : ""}, "Message templates")));
  if (can("users")) admin.push(h("li", {}, h("a", {href: "#/users", class: view.name === "users" ? "active" : ""}, "Users")));
  if (can("audit")) admin.push(h("li", {}, h("a", {href: "#/activity", class: view.name === "activity" ? "active" : ""}, "Activity")));
  side.replaceChildren(h("div", {class: "label"}, "Servers"),
    items.length ? h("ul", {}, items) : h("p", {class: "hint"}, "No servers you can see yet."),
    ...(admin.length ? [h("div", {class: "label"}, "Manage"), h("ul", {}, admin)] : []),
    ...(S.version ? [h("p", {class: "version", title: "The app's version"}, "Version " + S.version)] : []));
}

// ---------------------------------------------------------------------------
// Routing: #/  #/s/<id>/<tab>  #/new  #/templates  #/users  #/users/<name>  #/activity  #/account
// ---------------------------------------------------------------------------

function route() {
  if (!S.account) return;
  const parts = location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  view = {};
  if (parts[0] === "s" && S.servers[parts[1]]) {
    view = {sid: parts[1], tab: parts[2] || "console"};
    return showServer();
  }
  view = {name: parts[0] || "home", arg: parts[1]};
  const pages = {home: showHome, new: showNew, templates: showTemplates, users: showUsers, activity: showActivity, account: showAccount};
  (pages[view.name] || showHome)();
}

function showHome() {
  if (S.order.length === 1) { location.replace(`#/s/${S.order[0]}/console`); return; }
  const cards = S.order.map(id => {
    const s = S.servers[id];
    return h("a", {class: "card", href: `#/s/${id}/console`},
      h("div", {class: "row"}, h("span", {class: "dot " + s.status.state}), h("b", {class: "grow"}, s.cfg.name),
        h("span", {class: "chip " + s.cfg.type}, s.cfg.type)),
      h("div", {class: "small"}, s.status.state + (s.status.state === "Running" ? ` · ${s.status.players.length} playing` : "")));
  });
  frame(h("section", {class: "panel"}, h("h2", {}, `Hello, ${S.account.name}`),
    cards.length ? h("div", {class: "cards"}, cards) : h("p", {}, "There are no servers you can see yet.")));
}

// ---------------------------------------------------------------------------
// A server
// ---------------------------------------------------------------------------

const TABS = [["console", "Console"], ["status", "Status"], ["settings", "Settings"], ["packs", "Packs"],
              ["backups", "Backups"], ["schedule", "Schedule"], ["playtime", "Play Time"], ["kits", "Kits"]];

function srv() { return S.servers[view.sid]; }

function showServer() {
  const s = srv();
  const id = view.sid;
  const st = s.status.state;
  const active = S.consts.states.active.includes(st);
  const btns = [];
  if (can("power", id)) {
    btns.push(h("button", {class: "btn go", disabled: st !== "Stopped", onclick: () => act("server.start", {server: id})}, "Start"));
    btns.push(h("button", {class: "btn", disabled: st !== "Running", onclick: () => act("server.stop", {server: id})}, "Stop"));
    btns.push(h("button", {class: "btn", disabled: st !== "Running", onclick: () => act("server.restart", {server: id})}, "Restart"));
  }
  if (can("kill", id) && active) {
    btns.push(h("button", {class: "btn danger", onclick: async () => {
      if (await confirmBox("Force kill the server?", "Use this only if it doesn't respond. Anything not saved is lost.", "Kill", true))
        act("server.kill", {server: id});
    }}, "Kill"));
  }
  const head = h("div", {class: "server-head"}, h("h2", {}, s.cfg.name), h("span", {class: "chip " + s.cfg.type}, s.cfg.type),
    h("span", {class: "pill " + st}, st), h("span", {class: "spacer"}), btns);
  const tabs = h("nav", {class: "tabs", "aria-label": "Server pages"},
    TABS.map(([k, label]) => h("a", {href: `#/s/${id}/${k}`, class: view.tab === k ? "active" : "", "aria-current": view.tab === k ? "page" : null}, label)));
  const body = h("div", {id: "tab"});
  frame(h("section", {class: "panel"}, head, h("div", {id: "busy"}), h("div", {id: "countdown"}), tabs, body));
  updateBusy(id);
  updateCountdown();
  ({console: tabConsole, status: tabStatus, settings: tabSettings, packs: tabPacks, backups: tabBackups,
    schedule: tabSchedule, playtime: tabPlayTime, kits: tabKits}[view.tab] || tabConsole)(body);
}

/** Something changed: redraw what shows it (keeping what's being typed). */
function refreshServer(what) {
  if (!view.sid) return;
  if (["state", "players", "info"].includes(what)) {
    const typing = document.activeElement && document.activeElement.id === "cmd";
    const text = typing ? document.activeElement.value : null;
    if (view.tab === "console" || !isEditing()) showServer();
    if (typing) { const c = $("#cmd"); if (c) { c.value = text; c.focus(); } }
    return;
  }
  if (what === "stats" || what === "tick") { if (view.tab === "status") tabStatus($("#tab")); return; }
  if ((what === "cfg" || what === "props" || what === "templates") && !isEditing()) showServer();
}

/** True while the user has unsaved changes on the page (then it isn't redrawn under them). */
function isEditing() { return !!document.querySelector("#tab [data-dirty='1']"); }
function markDirty(el) { const f = el.closest("[data-form]"); if (f) f.dataset.dirty = "1"; }

function updateBusy(id) {
  const box = $("#busy");
  if (!box || view.sid !== id) return;
  const s = srv();
  box.replaceChildren();
  if (s.status.state === "Working" && s.busy) {
    const [done, total] = s.busy.data;
    box.append(h("div", {class: "banner"}, h("div", {}, s.busy.label || s.status.busy_label || "Working…"),
      h("progress", total ? {value: done, max: total} : {})));
  }
}

function updateCountdown() {
  const box = $("#countdown");
  if (!box) return;
  const s = srv();
  const sc = s.sched || {};
  box.replaceChildren();
  if (sc.left !== null && sc.left !== undefined) {
    box.append(h("div", {class: "banner warn row"}, h("span", {class: "grow"}, `Restarting in ${fmtSpan(sc.left)}`),
      can("power", view.sid) ? h("button", {class: "btn small", onclick: () => act("schedule.cancel", {server: view.sid, tell: true}, "Restart called off.")}, "Call Off") : null));
  }
  const play = sc.play || {};
  const ptStatus = $("#pt-status");
  if (ptStatus && play.text && ptStatus.textContent !== play.text) {
    ptStatus.textContent = play.text;
    ptStatus.className = play.on ? "banner" : "hint";
  }
  if (play.left !== null && play.left !== undefined) {
    box.append(h("div", {class: "banner warn"}, `Play time ends in ${fmtSpan(play.left)}, then ${play.mode === "stop" ? "the server stops" : "players are kicked"}. Players are being warned.`));
  }
}

// ---- console ----------------------------------------------------------------

function appendLine(line, scroll) {
  const box = $("#console");
  if (!box) return;
  const near = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  box.append(h("span", {class: line[1] || ""}, line[0] + "\n"));
  while (box.childNodes.length > MAX_LOG) box.firstChild.remove();
  if (scroll && near) box.scrollTop = box.scrollHeight;
}

const cmdHistory = [];

function tabConsole(body) {
  const s = srv();
  const id = view.sid;
  const box = h("div", {class: "console", id: "console", role: "log", "aria-label": "Console", tabindex: "0"});
  body.append(h("div", {class: "console-grid"}, h("div", {}, box, commandBox(id)), playersBox(id)));
  for (const line of s.log) appendLine(line, false);
  box.scrollTop = box.scrollHeight;
}

function commandBox(id) {
  if (!can("command", id)) return h("p", {class: "hint"}, "You can watch the console, but not send commands.");
  const s = srv();
  const list = h("datalist", {id: "cmds"});
  const input = h("input", {type: "text", id: "cmd", list: "cmds", autocomplete: "off", spellcheck: "false",
    placeholder: S.account.commands ? "Commands you may send: " + S.account.commands.join(", ") : "Type a command (without /)",
    "aria-label": "Command",
    onkeydown: e => {
      if (e.key === "ArrowUp" && cmdHistory.length) { input.dataset.h = Math.max(0, (+input.dataset.h || cmdHistory.length) - 1); input.value = cmdHistory[input.dataset.h]; e.preventDefault(); }
      if (e.key === "ArrowDown" && cmdHistory.length) { input.dataset.h = Math.min(cmdHistory.length, (+input.dataset.h || 0) + 1); input.value = cmdHistory[input.dataset.h] || ""; e.preventDefault(); }
    }});
  const send = async () => {
    const cmd = input.value.trim();
    if (!cmd) return;
    cmdHistory.push(cmd);
    input.dataset.h = cmdHistory.length;
    input.value = "";
    await act("server.send", {server: id, command: cmd});
  };
  fillCompletion(id, list);
  return h("form", {class: "row", onsubmit: e => { e.preventDefault(); send(); }},
    h("div", {class: "grow"}, input), list, h("button", {class: "btn go", type: "submit", disabled: s.status.state !== "Running"}, "Send"));
}

async function fillCompletion(id, list) {
  const s = S.servers[id];
  if (!s.completion) {
    try { s.completion = await call("server.completion", {server: id}); } catch (e) { s.completion = {fallback: true}; }
  }
  let names = [];
  const c = s.completion;
  if (c.tree && typeof c.tree === "object") names = Object.keys(c.tree.children || c.tree);
  else if (Array.isArray(c.commands)) names = c.commands;
  else names = ["say", "list", "tell", "time set day", "weather clear", "whitelist add", "kick", "op", "deop", "save-all", "gamemode"];
  if (S.account.commands) names = names.filter(n => S.account.commands.includes(n.split(" ")[0]));
  list.replaceChildren(...names.slice(0, 400).map(n => h("option", {value: n})));
}

function playersBox(id) {
  const s = srv();
  const players = s.status.players || [];
  const cmd = (c, label, ask) => async name => {
    if (ask && !(await confirmBox(`${label} ${name}?`, ask, label, true))) return;
    act("server.send", {server: id, command: `${c} ${name}`}, `Sent: ${c} ${name}`);
  };
  const allowed = c => can("command", id) && (!S.account.commands || S.account.commands.includes(c));
  const acts = [["kick", "Kick", "They can join again straight away."], ["ban", "Ban", "They won't be able to join until unbanned."],
                ["op", "Make Operator", null], ["deop", "Remove Operator", null]].filter(([c]) => allowed(c));
  return h("div", {}, h("h3", {}, `Players (${players.length}/${s.status.max_players || "?"})`),
    players.length ? h("ul", {class: "players"}, players.map(p => h("li", {}, h("div", {}, p),
      acts.length ? h("div", {class: "row"}, acts.map(([c, label, ask]) => h("button", {class: "btn small", onclick: () => cmd(c, label, ask)(p)}, label))) : null)))
      : h("p", {class: "hint"}, s.status.state === "Running" ? "Nobody is playing." : "The server isn't running."));
}

// ---- status -----------------------------------------------------------------

function spark(values, max, cls) {
  return sparks([[values, ""]], max, cls);
}

/** Several lines in one small graph: lines = [[values, class], …] (values may be null: skipped). */
function sparks(lines, max, cls) {
  const n = Math.max(...lines.map(l => l[0].length));
  if (n < 2) return h("p", {class: "hint"}, "Collecting…");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 100 50");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("class", "spark " + (cls || ""));
  svg.setAttribute("role", "img");
  for (const [values, lc] of lines) {
    const pts = values.map((v, i) => v === null || v === undefined ? null
      : `${(i / (n - 1) * 100).toFixed(2)},${(50 - (v / (max || 1)) * 48).toFixed(2)}`).filter(Boolean).join(" ");
    const pl = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    pl.setAttribute("points", pts);
    if (lc) pl.setAttribute("class", lc);
    svg.append(pl);
  }
  return svg;
}

/** Bytes per second as text (12.5 KB/s), in the units fmtBytes uses. */
function fmtRate(b) {
  if (b === null || b === undefined) return "—";
  for (const u of ["B/s", "KB/s", "MB/s", "GB/s"]) {
    if (b < 1024 || u === "GB/s") return u === "B/s" || b >= 100 ? `${Math.round(b)} ${u}` : `${b.toFixed(1)} ${u}`;
    b /= 1024;
  }
}

/** A round top for a traffic graph. */
function rateTop(values) {
  const peak = Math.max(0, ...values.filter(v => v !== null && v !== undefined)) * 1.2;
  for (const s of [1, 10, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000]) if (peak <= s * 1024) return s * 1024;
  return peak;
}

/** Copy text to the clipboard (the page must be on HTTPS, or on this computer). */
async function copyText(text, what) {
  try {
    await navigator.clipboard.writeText(text);
    toast(`Copied ${what}: ${text}`);
  } catch (e) {
    toast("Your browser didn't allow copying here: select the text and copy it.", true);
  }
}

/** What a player types: Java "address:port" ([..] around IPv6); Bedrock the address alone. */
function joinAddr(host, port, java) {
  if (!java) return host;
  return `${host.includes(":") ? `[${host}]` : host}:${port}`;
}

/** The "How players connect" card: each address with a copy button. */
function connectCard(s, id) {
  const java = s.cfg.type === "java";
  const a = s.addr && s.addr.id === id ? s.addr.a : null;
  if (!s.addr || s.addr.id !== id || Date.now() - s.addr.t > 60000) {
    s.addr = {id, t: Date.now(), a};
    call("server.addresses", {server: id}).then(r => {
      s.addr = {id, t: Date.now(), a: r};
      if (view.sid === id && view.tab === "status") tabStatus($("#tab"));
    }).catch(() => {});
  }
  const body = [];
  const row = (label, shown, copy, what, note) => body.push(h("div", {class: "addr"},
    h("span", {class: "small"}, label), h("code", {}, shown),
    copy ? h("button", {class: "btn small", "aria-label": `Copy ${what}`, onclick: () => copyText(copy, what)}, "Copy") : h("span"),
    note ? h("span", {class: "small note"}, note) : null));
  if (!a) {
    body.push(h("p", {class: "hint"}, "Finding the addresses…"));
  } else {
    const [proto, port] = a.ports[0];
    const v6port = java ? port : a.ports[1][1];
    if (a.lan) row(a.bound ? "On this network (server-ip)" : "On this network", joinAddr(a.lan, port, java), joinAddr(a.lan, port, java), "local address");
    else body.push(h("p", {class: "hint"}, "This computer isn't connected to a network."));
    if (!java) row("Port", String(port), String(port), "port", `${proto}; ${v6port} for IPv6`);
    if (a.host && !a.bound) row("Computer name", joinAddr(a.host, port, java), joinAddr(a.host, port, java), "computer name");
    if (a.ipv6 && !a.bound) row("IPv6", joinAddr(a.ipv6, v6port, java), joinAddr(a.ipv6, v6port, java), "IPv6 address", java ? null : `port ${v6port}`);
    if (S.publicIp) row("On the internet", joinAddr(S.publicIp, port, java), joinAddr(S.publicIp, port, java), "internet address");
    else body.push(h("div", {class: "addr"}, h("span", {class: "small"}, "On the internet"),
      h("span", {class: "small"}, "Your network's public address (asks api.ipify.org)"),
      h("button", {class: "btn small", onclick: async ev => {
        ev.target.disabled = true;
        try { S.publicIp = (await call("net.public_ip", {})).ip; } catch (e) { toast(e.message || String(e), true); }
        if (view.sid === id && view.tab === "status") tabStatus($("#tab"));
      }}, "Look up")));
    const fw = `sudo ufw allow ${port}/${proto.toLowerCase()}`;
    body.push(h("p", {class: "small"}, `From outside your network: forward ${proto} port ${port}${java ? "" : ` (and ${v6port} for IPv6)`} on your router to ${a.lan || "this computer"}. If the ufw firewall is on, allow it: `, h("code", {}, fw)));
  }
  return h("div", {class: "card wide"}, h("div", {class: "small"}, "How players connect: ",
    java ? "Multiplayer → Add Server, and paste the address." : "Servers → Add Server: the address, and the port in Port."), body);
}

/** The server's and the computer's network use. */
function netCards(s, last) {
  const java = s.cfg.type === "java";
  const pts = s.stats.filter(x => x.length > 4);
  const srvCard = java
    ? h("div", {class: "card"}, h("div", {class: "small"}, "Server network ", legend()),
        h("div", {class: "big rates"}, last && last[3] !== null && last[3] !== undefined ? rates(last[3], last[4]) : "—"),
        h("div", {class: "small"}, last && last[5] !== null && last[5] !== undefined ? `Since it started: ${fmtBytes(last[5])} received, ${fmtBytes(last[6])} sent` : "Players' connections to the server"),
        sparks([[pts.map(x => x[3]), "rx"], [pts.map(x => x[4]), "tx"]], rateTop(pts.flatMap(x => [x[3], x[4]]))))
    : h("div", {class: "card"}, h("div", {class: "small"}, "Server network"), h("div", {class: "big"}, "—"),
        h("div", {class: "small"}, "Not available for Bedrock servers: their connections (UDP) aren't counted one by one. The computer's traffic is shown."));
  const n = S.net, now = n.length ? n[n.length - 1] : null;
  const pcCard = h("div", {class: "card"}, h("div", {class: "small"}, "Computer network ", legend()),
    h("div", {class: "big rates"}, now ? rates(now[1], now[2]) : "—"),
    h("div", {class: "small"}, now ? `Since the computer started: ${fmtBytes(now[3])} received, ${fmtBytes(now[4])} sent` : "All of this computer's traffic"),
    sparks([[n.map(x => x[1]), "rx"], [n.map(x => x[2]), "tx"]], rateTop(n.flatMap(x => [x[1], x[2]]))));
  return [srvCard, pcCard];
}

function rates(received, sent) {
  return [h("span", {title: "received"}, `↓${fmtRate(received)}`), " ", h("span", {title: "sent"}, `↑${fmtRate(sent)}`)];
}

function legend() {
  return h("span", {class: "legend"}, h("span", {class: "rx"}, "● received"), " ", h("span", {class: "tx"}, "● sent"));
}

function tabStatus(body) {
  const s = srv();
  const id = view.sid;
  const last = s.stats[s.stats.length - 1];
  const up = s.status.started_at && s.status.state === "Running" ? fmtSpan(Date.now() / 1000 - s.status.started_at) : "—";
  const memMax = (s.cfg.mem_max || 0) * 1048576;
  body.replaceChildren(h("div", {class: "cards"},
    h("div", {class: "card"}, h("div", {class: "small"}, "State"), h("div", {class: "big"}, s.status.state),
      h("div", {class: "small"}, s.status.last_exit && s.status.state === "Stopped" ? `Last stopped: ${s.status.last_exit}` : `Up for ${up}`)),
    h("div", {class: "card"}, h("div", {class: "small"}, "Players"), h("div", {class: "big"}, `${s.status.players.length}/${s.status.max_players || "?"}`)),
    h("div", {class: "card"}, h("div", {class: "small"}, "CPU (share of the computer)"), h("div", {class: "big"}, last ? last[1].toFixed(1) + " %" : "—"),
      spark(s.stats.map(x => x[1]), 100)),
    h("div", {class: "card"}, h("div", {class: "small"}, "Memory"), h("div", {class: "big"}, last ? fmtBytes(last[2]) : "—"),
      h("div", {class: "small"}, s.cfg.type === "java" ? `Java maximum: ${fmtBytes(memMax)}` : ""), spark(s.stats.map(x => x[2]), Math.max(memMax, ...s.stats.map(x => x[2])), "mem")),
    S.mem ? h("div", {class: "card"}, h("div", {class: "small"}, "Computer's memory in use"), h("div", {class: "big"}, `${fmtBytes(S.mem[1])}`),
      h("div", {class: "small"}, `of ${fmtBytes(S.mem[0])}`)) : null,
    netCards(s, last),
    h("div", {class: "card", id: "world"}, h("div", {class: "small"}, "World size"), h("div", {class: "big"}, "…")),
    connectCard(s, id)));
  if (!s.worldSize || Date.now() - s.worldSize.t > 60000) {
    call("server.world_size", {server: id}).then(w => { s.worldSize = {t: Date.now(), w}; showWorld(); }).catch(() => {});
  } else showWorld();
  function showWorld() {
    const box = $("#world");
    if (box && s.worldSize) box.lastChild.textContent = s.worldSize.w.exists ? fmtBytes(s.worldSize.w.size) : "No world yet";
  }
}

// ---- updating a server ------------------------------------------------------------

/** Update a server step by step, like the app: what's new and what may stop working, a backup
 *  (suggested), the update, and a start to check that it works. Nothing changes until the user
 *  goes on. */
function updateWizard(id) {
  const s = S.servers[id];
  const java = s.cfg.type === "java";
  const body = h("div", {});
  const buttons = h("div", {class: "row end"});
  const d = dialogBox(h("h2", {}, `Update ${s.cfg.name}`), body, buttons);
  let info = null, bar = null, live = null, onStopped = null;
  serverWatch = ev => {
    if (ev.id !== id) return;
    if (ev.what === "progress" && bar) {
      const [done, total, text] = ev.data;
      if (total) bar.value = done / total; else bar.removeAttribute("value");
      bar.title = text; bar.textContent = text;
    } else if (ev.what === "log" && live) {
      live.textContent = ev.data[0].slice(0, 300);
    } else if (ev.what === "state" && onStopped && ev.status && ev.status.state === "Stopped" && !ev.status.running) {
      const f = onStopped; onStopped = null; f();
    }
  };
  d.addEventListener("close", () => { serverWatch = null; });
  const close = () => d.close();
  const btn = (label, fn, cls) => h("button", {class: "btn " + (cls || ""), onclick: fn}, label);
  const page = (title, text, ...rest) => {
    bar = live = null;
    body.replaceChildren(h("h3", {}, title), ...[].concat(text || []).map(t => h("p", {}, t)), ...rest.flat().filter(Boolean));
    buttons.replaceChildren();
  };
  const busy = (title, text, progress) => {
    page(title, text);
    if (progress) { bar = h("progress", {class: "wide"}); body.append(bar); }
    else body.append(h("p", {class: "hint"}, "Working…"));
    buttons.append(btn("Close", close));
  };
  const failed = (title, e, retry) => { page(title, e.message || String(e)); buttons.append(btn("Close", close), btn("Try Again", retry, "go")); };
  const item = (kind, title, text) => h("li", {class: "upd " + kind}, h("b", {}, title), text ? h("div", {class: "small"}, text) : null);
  const stopThen = f => {
    if (S.servers[id].status.state === "Stopped") return f();
    onStopped = f;
    busy("Stopping the server…", "It saves the world and stops. This takes a moment.");
    call("server.stop", {server: id}).catch(e => failed("The server didn't stop", e, () => stopThen(f)));
  };

  async function check() {
    busy("Checking for a newer version…", "Asking Mojang for the newest official server.");
    try { info = await call("server.update_check", {server: id}); } catch (e) { return failed("Couldn't check for a newer version", e, check); }
    if (!info.newer) {
      page("This server is up to date", `It runs version ${info.current}, the newest${info.channel === "preview" ? " preview" : ""} version.`);
      return buttons.append(btn("Close", close, "go"));
    }
    const cur = info.current || "an unknown version";
    const list = [item("warn", "A world can't go back to an older version", `Once ${info.latest} has opened the world, ${cur} can't open it any more. A backup (next step) lets you go back.`),
      item("warn", `${java ? "Data packs and resource packs" : "Add-ons (behavior and resource packs)"} may stop working`,
        (info.packs.length ? `In use: ${info.packs.join(", ")}. ` : "None are in use now. ") + "Packs made for an older version can stop working or keep the server from starting. After updating, those made for another version are turned off (you can turn them on again in Packs), and a newer version of them may be out.")];
    if (info.kits) list.push(item("ok", `Kits are updated for you (${info.kits})`, "They're written again for the new version, in the background."));
    if (java && info.java_required && (!info.java_found || info.java_found < info.java_required))
      list.push(item("warn", `Version ${info.latest} needs Java ${info.java_required}`, (info.java_found ? `The server's computer has Java ${info.java_found}. ` : "") + "It has to be installed in the desktop app before the server can start."));
    if (S.servers[id].status.state !== "Stopped")
      list.push(item("info", "The server will be stopped", `It has to stop to update${info.players ? ` (${info.players} online)` : ""}; you start it again at the end.`));
    if (info.channel === "preview") list.push(item("info", "A preview version", "This server runs Bedrock previews, so it's updated to the newest preview."));
    page(`Version ${info.latest} is out`, `This server runs ${cur}. Updating replaces the server software with the official ${java ? "Java Edition" : "Bedrock"} ${info.latest}. The world and the settings stay where they are. Nothing changes until you go on.`,
      h("h4", {}, "Before you update"), h("ul", {class: "upd"}, list));
    buttons.append(btn("Cancel", close), btn("Continue", offerBackup, "go"));
  }

  function offerBackup() {
    const mayBackUp = can("backup.create", id);
    page("Back up first?", mayBackUp
      ? [`Recommended. A backup of the world and settings lets you go back to ${info.current || "this version"} if the update doesn't go well.`,
         S.servers[id].status.state !== "Stopped" ? "The server is stopped first, so the world is fully saved." : null].filter(Boolean)
      : "You can't make backups (ask the server's owner for that permission). Without one, the update can't be undone.");
    buttons.append(btn("Cancel", close), btn("Skip the Backup", () => stopThen(ready), mayBackUp ? "" : "go"));
    if (mayBackUp) buttons.append(btn("Back Up", () => stopThen(backup), "go"));
  }

  async function backup() {
    busy("Backing up…", "Saving and checking a copy of the world and settings.", true);
    let res;
    try { res = await call("backups.create", {server: id, world: true, config: true}); } catch (e) {
      page("The backup failed", [e.message || String(e), "You can try again, or update without a backup."]);
      return buttons.append(btn("Cancel", close), btn("Update Without a Backup", ready), btn("Try Again", backup, "go"));
    }
    page("Backup saved and checked", String(res || ""));
    buttons.append(btn("Cancel", close), btn(`Update to ${info.latest}`, update, "go"));
  }

  function ready() {
    page(`Update to ${info.latest}?`, "The new server software is downloaded and installed. The world and settings stay.");
    buttons.append(btn("Cancel", close), btn(`Update to ${info.latest}`, update, "go"));
  }

  async function update() {
    if (S.servers[id].status.state !== "Stopped") return stopThen(update);
    busy(`Updating to ${info.latest}…`, "Downloading the official server.", true);
    let res;
    try { res = await call("server.update", {server: id, version: info.latest}); } catch (e) { return failed("The update failed", (e.message || String(e)) + " The server wasn't changed.", update); }
    const list = [item("ok", "The world and settings are kept")];
    if (res.kits) list.push(item("ok", `Kits updated for the new version (${res.kits})`));
    for (const [name, why] of res.packs_off || []) list.push(item("warn", `${name} was made for another version`, `${why} It's turned off when the server starts. Turn it on again in Packs to try it anyway, or look for a newer version of it.`));
    if (java && res.java_required && info.java_required === res.java_required && (!info.java_found || info.java_found < res.java_required))
      list.push(item("warn", `Java ${res.java_required} is needed`, "Install it in the desktop app before starting the server."));
    page(`Updated to ${res.version || info.latest}`, "Next, start the server and check that it works. The first start after an update can take a few minutes: the server brings the world up to date.", h("ul", {class: "upd"}, list));
    buttons.append(btn(can("power", id) ? "Not Now" : "Close", close));
    if (can("power", id)) buttons.append(btn("Start and Check", startCheck, "go"));
  }

  async function startCheck() {
    busy("Starting the server…", "The newest line of its console:");
    body.querySelector(".hint").remove();
    live = h("pre", {class: "live"}, "…");
    body.append(live);
    let res;
    try { res = await call("server.check_start", {server: id}); } catch (e) { return failed("The server couldn't start", e, startCheck); }
    const lines = res.lines || [];
    const errors = lines.filter(l => l[1] === "error").length, warns = lines.length - errors;
    const text = res.ok
      ? (lines.length ? `It printed ${errors} error${errors !== 1 ? "s" : ""} and ${warns} warning${warns !== 1 ? "s" : ""} while starting. Many are harmless, but have a look: they say if something (often a pack) didn't load.` : "It printed no warnings or errors.")
      : (res.reason || "See its console.");
    const kits = res.kits && "kits_ready" in res ? h("ul", {class: "upd"}, item(res.kits_ready ? "ok" : "warn", res.kits_ready ? "Kits are ready" : "Kits aren't working yet", res.kits_ready ? null : "The console says why.")) : null;
    page(res.ok ? `The server started in ${res.seconds} s` : "The server didn't start", text, kits,
      lines.length ? [h("h4", {}, "Errors and warnings while starting"), h("ul", {class: "upd lines"}, lines.slice(-100).map(([t, tag]) => h("li", {class: "upd " + (tag === "error" ? "bad" : "warn")}, h("code", {}, t))))] : null);
    buttons.append(btn("Open the Console", () => { close(); location.hash = `#/s/${id}/console`; }));
    if (res.ok) buttons.append(btn("Stop the Server", () => { act("server.stop", {server: id}, "Stopping."); close(); }), btn("Done", close, "go"));
    else buttons.append(btn("Close", close, "go"));
  }

  check();
}

// ---- settings ------------------------------------------------------------------

function tabSettings(body) {
  const s = srv();
  const id = view.sid;
  const edit = can("settings", id);
  const p = s.props;
  const changes = {};
  const grid = h("div", {class: "props"});
  const keys = (p.order && p.order.length ? p.order : Object.keys(p.values)).filter(k => k in p.values);
  for (const k of keys) {
    const v = p.values[k];
    const desc = (p.desc || {})[k];
    // RCON, query and the management server: another way in to the console, so desktop only
    const local = S.consts.local_props.includes(k) || S.consts.local_prop_prefixes.some(x => k.startsWith(x));
    const ok = edit && !local;
    let input;
    if (v === "true" || v === "false") {
      input = h("select", {disabled: !ok}, h("option", {value: "true", selected: v === "true"}, "true"), h("option", {value: "false", selected: v === "false"}, "false"));
    } else {
      input = h("input", {type: "text", value: v, disabled: !ok, spellcheck: "false"});
    }
    if (local && edit) input.title = "Change this in the desktop app.";
    input.id = "p-" + k;
    input.addEventListener("input", () => {
      if (input.value === v) delete changes[k]; else changes[k] = input.value;
      input.classList.toggle("changed", input.value !== v);
      markDirty(input);
      save.disabled = saveRestart.disabled = !Object.keys(changes).length;
    });
    grid.append(h("label", {class: "k", for: input.id}, k, desc ? h("small", {}, desc) : null,
      local && edit ? h("small", {}, "Only in the desktop app") : null), input);
  }
  const doSave = async restart => {
    const r = await act("server.props.save", {server: id, changes, restart}, restart ? "Saved; restarting." : "Saved.");
    if (r !== undefined) { form.dataset.dirty = "0"; showServer(); }
  };
  const save = h("button", {class: "btn go", disabled: true, onclick: () => doSave(false)}, "Save");
  const saveRestart = h("button", {class: "btn", disabled: true, hidden: !can("power", id) || s.status.state !== "Running", onclick: () => doSave(true)}, "Save and Restart");
  const form = h("div", {"data-form": "props"},
    h("h3", {}, "server.properties"),
    !p.exists ? h("p", {class: "hint"}, "This file is made the first time the server starts.") : null,
    edit ? h("p", {class: "hint"}, "Most changes take effect when the server next starts.") : h("p", {class: "hint"}, "You can see these settings, but not change them."),
    grid, edit ? h("div", {class: "row end"}, saveRestart, save) : null);
  body.replaceChildren(appOptions(id), form, softwareBox(id));
}

function cfgInput(id, key, attrs, perm) {
  const s = srv();
  const ok = can(perm || "settings", id);
  const v = s.cfg[key];
  const el = attrs.type === "checkbox" ? h("input", Object.assign({checked: !!v, disabled: !ok}, attrs))
    : h("input", Object.assign({value: v ?? "", disabled: !ok}, attrs));
  el.addEventListener("change", async () => {
    let value = attrs.type === "checkbox" ? el.checked : attrs.type === "number" ? Number(el.value) : el.value;
    const r = await act("server.cfg.set", {server: id, key, value}, "Saved.");
    if (r === undefined) { if (attrs.type === "checkbox") el.checked = !!v; else el.value = v ?? ""; }
  });
  return el;
}

function appOptions(id) {
  const s = srv();
  const java = s.cfg.type === "java";
  return h("div", {},
    h("h3", {}, "The app's options"),
    java ? h("div", {class: "row"},
      h("label", {class: "inline"}, "Memory: at least", cfgInput(id, "mem_min", {type: "number", min: 256, max: 131072, step: 256}), "MB"),
      h("label", {class: "inline"}, "at most", cfgInput(id, "mem_max", {type: "number", min: 256, max: 131072, step: 256}), "MB")) : null,
    h("label", {class: "inline"}, cfgInput(id, "auto_restart", {type: "checkbox"}), "Start it again if it crashes"),
    java ? h("p", {class: "hint", id: "javainfo"}, "Checking Java…") : null);
}

function softwareBox(id) {
  const s = srv();
  const box = h("div", {}, h("h3", {}, "Server software"),
    h("p", {}, `${s.cfg.type === "java" ? "Java" : "Bedrock"} Edition, version ${s.cfg.version || "?"}.`));
  if (s.cfg.type === "java") {
    call("server.java", {server: id}).then(j => {
      const el = $("#javainfo");
      if (el) el.textContent = j.exe ? `Java ${j.major} is used (this version needs Java ${j.required} or newer).`
        : `Java ${j.required} or newer is needed, and isn't installed on the server's computer.`;
    }).catch(() => {});
  }
  if (can("update", id)) {
    box.append(h("p", {class: "hint"}, "See if a newer official version is out, and update to it step by step: a backup first, and a start to check it works. The world stays."),
      h("button", {class: "btn", onclick: () => updateWizard(id)}, "Check for Updates…"));
  }
  if (can("remove", id)) {
    box.append(h("h3", {}, "Remove"), h("p", {class: "hint"}, "Takes the server off the list. Its files are kept on the computer."),
      h("button", {class: "btn danger", disabled: s.status.state !== "Stopped", onclick: async () => {
        if (await confirmBox(`Remove ${s.cfg.name}?`, "It goes from the list for everyone. Its files stay on the computer.", "Remove", true))
          act("server.remove", {server: id}, "Removed.");
      }}, "Remove from the List"));
  }
  return box;
}

// ---- packs ---------------------------------------------------------------------

async function tabPacks(body) {
  const id = view.sid;
  const s = srv();
  body.replaceChildren(h("p", {}, "Loading…"));
  let p;
  try { p = await call("packs.list", {server: id}); } catch (e) { body.replaceChildren(h("p", {class: "error"}, e.message)); return; }
  const edit = can("packs", id);
  const out = [uploadBox(id, s.cfg.type)];
  if (s.cfg.type === "java") {
    const dpSel = bulk(id, "datapack", p.datapacks, d => d.name, body);
    out.push(h("h3", {}, "Data packs"), edit && p.datapacks.length ? dpSel.bar : null,
      p.datapacks.length ? h("table", {}, h("tr", {}, edit ? h("th", {}, "") : null, h("th", {}, "Pack"), h("th", {}, "On"), h("th", {}, "")),
      p.datapacks.map(d => h("tr", {}, edit ? h("td", {}, dpSel.box(d)) : null, h("td", {}, h("b", {}, d.name), d.desc ? h("div", {class: "hint"}, d.desc) : null, packWarning(d.warning, d.enabled, d.forced)),
        h("td", {}, h("input", {type: "checkbox", checked: d.enabled, disabled: !edit, "aria-label": `${d.name} on`,
          onchange: e => act("packs.datapack.set", {server: id, name: d.name, on: e.target.checked}).then(r => r !== undefined && (toast(applyText(r)), tabPacks(body)))})),
        h("td", {}, edit ? h("button", {class: "btn small danger", onclick: async () => {
          if (await confirmBox(`Remove ${d.name}?`, "It's moved to the trash on the server's computer.", "Remove", true))
            act("packs.datapack.remove", {server: id, name: d.name}, "Removed.").then(() => tabPacks(body));
        }}, "Remove") : null))))
      : h("p", {class: "hint"}, "No data packs yet."));
    const rpSel = bulk(id, "rp", p.rps, r => r.name, body);
    out.push(h("h3", {}, "Resource pack for players"), edit && p.rps.length ? rpSel.bar : null,
      p.rps.length ? h("table", {}, h("tr", {}, edit ? h("th", {}, "") : null, h("th", {}, "Pack"), h("th", {}, "Sent to players"), h("th", {}, "")),
        h("tr", {}, edit ? h("td", {}) : null, h("td", {}, h("i", {}, "None")), h("td", {}, h("input", {type: "radio", name: "rp", checked: !s.cfg.rp_active, disabled: !edit,
          onchange: () => act("packs.rp.active", {server: id, name: ""}, "No resource pack is sent.")})), h("td", {})),
        p.rps.map(r => h("tr", {}, edit ? h("td", {}, rpSel.box(r)) : null, h("td", {}, h("b", {}, r.name), r.desc ? h("div", {class: "hint"}, r.desc) : null, h("div", {class: "hint"}, fmtBytes(r.size)),
            r.warning ? h("div", {class: "pack-warning", role: "note"}, "⚠ " + r.warning + " Players are told it may not work; you can still send it.") : null),
          h("td", {}, h("input", {type: "radio", name: "rp", checked: r.active, disabled: !edit, "aria-label": `Send ${r.name}`,
            onchange: () => act("packs.rp.active", {server: id, name: r.name}, `${r.name} will be sent to players.`)})),
          h("td", {}, edit ? h("button", {class: "btn small danger", onclick: async () => {
            if (await confirmBox(`Remove ${r.name}?`, "It's moved to the trash on the server's computer.", "Remove", true))
              act("packs.rp.remove", {server: id, name: r.name}, "Removed.").then(() => tabPacks(body));
          }}, "Remove") : null))))
        : h("p", {class: "hint"}, "No resource packs yet."),
      rpSharing(id, p));
  } else {
    for (const [kind, label] of [["behavior", "Behavior packs"], ["resource", "Resource packs"]]) {
      const list = p[kind];
      const sel = bulk(id, "bedrock", list, b => b.uuid, body);
      out.push(h("h3", {}, label), edit && list.length ? sel.bar : null,
        list.length ? h("table", {}, h("tr", {}, edit ? h("th", {}, "") : null, h("th", {}, "Pack"), h("th", {}, "On"), h("th", {}, "")),
        list.map(b => h("tr", {}, edit ? h("td", {}, sel.box(b)) : null, h("td", {}, h("b", {}, b.name), b.missing ? h("div", {class: "error"}, "Its files are missing") : null, packWarning(b.warning, b.enabled, b.forced)),
          h("td", {}, h("input", {type: "checkbox", checked: b.enabled, disabled: !edit, "aria-label": `${b.name} on`,
            onchange: e => act("packs.bedrock.set", {server: id, uuid: b.uuid, on: e.target.checked}, "Saved. It applies when the server next starts.")})),
          h("td", {}, edit ? h("button", {class: "btn small danger", onclick: async () => {
            if (await confirmBox(`Remove ${b.name}?`, "It's taken out of the world and its files moved to the trash.", "Remove", true))
              act("packs.bedrock.remove", {server: id, uuid: b.uuid}, "Removed.").then(() => tabPacks(body));
          }}, "Remove") : null))))
        : h("p", {class: "hint"}, "None yet."));
    }
  }
  body.replaceChildren(...out);
}

/** Choosing several packs of one list to remove together: bar (the buttons above the list)
 * and box(item) (the tick box for a pack's row). kind: "datapack", "rp" or "bedrock". */
function bulk(id, kind, items, key, body) {
  const chosen = new Set();
  const boxes = new Map();
  const update = () => {
    remove.disabled = !chosen.size;
    remove.textContent = chosen.size ? `Remove ${chosen.size} Selected` : "Remove Selected";
  };
  const remove = h("button", {class: "btn small danger", disabled: true, onclick: async () => {
    const n = chosen.size;
    if (!await confirmBox(`Remove ${n} pack${n === 1 ? "" : "s"}?`, "They're moved to the trash on the server's computer.", "Remove", true)) return;
    const keys = [...chosen];
    const r = await act("packs.remove_many", Object.assign({server: id, kind}, kind === "bedrock" ? {uuids: keys} : {names: keys}));
    if (r === undefined) return;
    toast(`Removed ${r.removed.length} pack${r.removed.length === 1 ? "" : "s"}.` + (r.applies ? " " + applyText(r.applies) : ""));
    for (const msg of r.problems || []) toast(msg, true);
    tabPacks(body);
  }}, "Remove Selected");
  const select = want => {
    for (const it of items) {
      const k = key(it), on = want(it);
      boxes.get(k).checked = on;
      if (on) chosen.add(k); else chosen.delete(k);
    }
    update();
  };
  const bar = h("div", {class: "row"},
    items.some(it => it.warning) ? h("button", {class: "btn small", onclick: () => select(it => !!it.warning)}, "Select Made for Another Version") : null,
    h("button", {class: "btn small", onclick: () => select(() => true)}, "Select All"),
    h("button", {class: "btn small", onclick: () => select(() => false)}, "Select None"), remove);
  const box = it => {
    const k = key(it);
    const cb = h("input", {type: "checkbox", "aria-label": `Select ${it.name}`, onchange: e => {
      if (e.target.checked) chosen.add(k); else chosen.delete(k);
      update();
    }});
    boxes.set(k, cb);
    return cb;
  };
  return {bar, box};
}

/** The warning under a pack made for another Minecraft version (as packs.warning_note words it). */
function packWarning(warning, enabled, forced) {
  if (!warning) return null;
  const note = !enabled ? " It's off: turn it on to use it anyway."
    : forced ? " You turned it on anyway: if the server won't start, turn it off."
    : " It will be turned off when the server next starts; to keep it on, turn it off and on again.";
  return h("div", {class: "pack-warning", role: "note"}, "⚠ " + warning + note);
}

function applyText(r) {
  return {reloaded: "Saved, and the server reloaded its data packs.", later: "Saved. It applies once the server has started.",
          start: "Saved. It applies when the server next starts.", none: "Done."}[r] || "Saved.";
}

function rpSharing(id, p) {
  const s = srv();
  const edit = can("packs", id);
  const mode = s.cfg.rp_mode || "host";
  const req = (s.props.values || {})["require-resource-pack"] === "true";
  return h("div", {}, h("h3", {}, "How players get it"),
    h("label", {class: "inline"}, h("input", {type: "radio", name: "rpmode", checked: mode === "host", disabled: !edit,
      onchange: () => act("server.cfg.set", {server: id, key: "rp_mode", value: "host"}, "Saved.")}), "This computer shares it"),
    h("div", {class: "row"}, h("label", {class: "inline"}, "Port", cfgInput(id, "rp_port", {type: "number", min: 1024, max: 65535}, "packs")),
      h("label", {class: "inline"}, "Address players use (empty: this computer's)", cfgInput(id, "rp_address", {type: "text", placeholder: p.lan_ip || ""}, "packs"))),
    h("label", {class: "inline"}, h("input", {type: "radio", name: "rpmode", checked: mode === "url", disabled: !edit,
      onchange: () => act("server.cfg.set", {server: id, key: "rp_mode", value: "url"}, "Saved.")}), "A download link"),
    cfgInput(id, "rp_url", {type: "text", placeholder: "https://…"}, "packs"),
    h("label", {class: "inline"}, h("input", {type: "checkbox", checked: req, disabled: !edit,
      onchange: e => act("server.props.save", {server: id, changes: {"require-resource-pack": e.target.checked ? "true" : "false"}}, "Saved.")}),
      "Players must accept it to join"));
}

function uploadBox(id, type) {
  if (!can("packs", id)) return null;
  const file = h("input", {type: "file", multiple: true, accept: type === "java" ? ".zip,.jar" : ".mcpack,.mcaddon,.zip", "aria-label": "Pack files"});
  const bar = h("progress", {hidden: true, max: 1, value: 0});
  const btn = h("button", {class: "btn go", onclick: async () => {
    if (!file.files.length) return toast("Choose pack files first.", true);
    btn.disabled = true;
    bar.hidden = false;
    try {
      const paths = [];
      let batch = "";       // every file goes in the same incoming folder, to be added together
      for (const f of file.files) {
        const up = await uploadFile(id, f, batch, frac => { bar.value = frac; });
        paths.push(up.path);
        batch = up.batch;
      }
      const r = await call("packs.import", {server: id, paths});
      const added = (r.added || []).map(a => a[1]);
      toast(added.length ? `Added: ${added.join(", ")}` + (r.reloaded ? " (data packs reloaded)" : "") : "Nothing was added.");
      for (const p of r.problems || []) toast(p, true);
      tabPacks($("#tab"));
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false;
      bar.hidden = true;
    }
  }}, "Add");
  return h("div", {}, h("h3", {}, "Add packs"),
    h("p", {class: "hint"}, type === "java" ? "Data packs and resource packs, as .zip files." : "Add-ons as .mcpack or .mcaddon files."),
    h("div", {class: "row"}, file, btn), bar);
}

/** Send one file (into the batch's folder, if given); resolves with {path, batch} for packs.import. */
function uploadFile(id, f, batch, onFrac) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", `/api/upload?server=${encodeURIComponent(id)}&name=${encodeURIComponent(f.name)}` +
      (batch ? `&batch=${encodeURIComponent(batch)}` : ""));
    x.setRequestHeader("X-MCSM", "1");
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.upload.onprogress = e => e.lengthComputable && onFrac(e.loaded / e.total);
    x.onload = () => {
      let d = {};
      try { d = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
      if (x.status === 200 && d.path) resolve({path: d.path, batch: d.batch}); else reject(new Error(d.error || `Upload failed (${x.status}).`));
    };
    x.onerror = () => reject(new Error("The upload failed."));
    x.send(f);
  });
}

// ---- backups --------------------------------------------------------------------

async function tabBackups(body) {
  const id = view.sid;
  const s = srv();
  body.replaceChildren(h("p", {}, "Loading…"));
  let b;
  try { b = await call("backups.list", {server: id}); } catch (e) { body.replaceChildren(h("p", {class: "error"}, e.message)); return; }
  const out = [];
  if (can("backup.create", id)) {
    const w = h("input", {type: "checkbox", checked: true}), c = h("input", {type: "checkbox", checked: true});
    out.push(h("h3", {}, "Back up now"), h("div", {class: "row"}, h("label", {class: "inline"}, w, "World"), h("label", {class: "inline"}, c, "Settings"),
      h("button", {class: "btn go", disabled: s.status.state !== "Stopped", onclick: async () => {
        const r = await act("backups.create", {server: id, world: w.checked, config: c.checked}, "Backup made.");
        if (r !== undefined) tabBackups(body);
      }}, "Make a Backup")), s.status.state !== "Stopped" ? h("p", {class: "hint"}, "Stop the server first, so the world is fully saved.") : null);
  }
  out.push(h("h3", {}, "Backups"), h("p", {class: "hint"}, `${fmtBytes(b.free)} free on the backup drive.`),
    b.backups.length ? h("table", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Kind"), h("th", {}, "Has"), h("th", {}, "Size"), h("th", {}, "")),
      b.backups.map(x => h("tr", {}, h("td", {}, fmtTime(x.when)), h("td", {}, kindText(x.kind)),
        h("td", {}, [x.world ? "world" : null, x.config ? "settings" : null].filter(Boolean).join(" + ") || x.what || ""),
        h("td", {class: "num"}, fmtBytes(x.size)),
        h("td", {}, h("div", {class: "row"},
          can("backup.restore", id) ? h("button", {class: "btn small", onclick: () => restoreDialog(id, x)}, "Restore…") : null,
          can("backup.delete", id) ? h("button", {class: "btn small danger", onclick: async () => {
            if (await confirmBox("Delete this backup?", `${fmtTime(x.when)}, ${fmtBytes(x.size)}. It can't be undone.`, "Delete", true))
              act("backups.delete", {server: id, file: x.file}, "Deleted.").then(() => tabBackups(body));
          }}, "Delete") : null)))))
      : h("p", {class: "hint"}, "No backups yet."));
  if (can("backup.settings", id)) {
    const plan = (s.cfg.schedule || {}).backup || {};
    const setB = (k, v) => act("schedule.set", {server: id, part: "backup", value: {[k]: v}}, "Saved.");
    out.push(h("h3", {}, "Backup settings"),
      h("label", {class: "inline"}, "Keep the newest", cfgInput(id, "backup_keep", {type: "number", min: 0, max: 1000}, "backup.settings"), "automatic backups (0 keeps all)"),
      h("p", {class: "hint"}, "Scheduled restarts back up:"),
      h("label", {class: "inline"}, h("input", {type: "checkbox", checked: !!plan.world, onchange: e => setB("world", e.target.checked)}), "The world"),
      h("label", {class: "inline"}, h("input", {type: "checkbox", checked: !!plan.config, onchange: e => setB("config", e.target.checked)}), "The settings"));
  }
  body.replaceChildren(...out);
}

function kindText(k) {
  return {manual: "Made by hand", auto: "Scheduled", prerestore: "Safety copy before a restore"}[k] || k || "";
}

async function restoreDialog(id, b) {
  const status = h("p", {}, "Checking the backup (reading it all the way through)…");
  const bar = h("progress", {});
  const content = h("div", {}, status, bar);
  const d = dialogBox(h("h2", {}, "Restore a backup"), h("p", {class: "hint"}, `${fmtTime(b.when)}, ${fmtBytes(b.size)}`), content,
    h("div", {class: "row end"}, h("button", {class: "btn", onclick: () => d.close()}, "Close")));
  let scan;
  try {
    scan = await call("backups.inspect", {server: id, file: b.file}, (done, total) => { bar.max = total || 1; bar.value = done; });
  } catch (e) {
    status.textContent = e.message;
    status.className = "error";
    bar.remove();
    return;
  }
  bar.remove();
  const world = h("input", {type: "checkbox", checked: !!scan.world, disabled: !scan.world});
  const settings = h("input", {type: "checkbox", checked: !!(scan.settings && scan.settings.length), disabled: !(scan.settings && scan.settings.length)});
  const safety = h("input", {type: "checkbox", checked: true});
  const running = srv().status.state === "Running";
  const go = h("button", {class: "btn danger", onclick: async () => {
    if (!world.checked && !settings.checked) return toast("Choose what to restore.", true);
    go.disabled = true;
    const pb = h("progress", {});
    content.append(pb);
    const r = await act("backups.restore", {server: id, file: b.file, world: world.checked, settings: settings.checked, safety: safety.checked},
      "Restored.", (done, total) => { pb.max = total || 1; pb.value = done; });
    pb.remove();
    if (r !== undefined) d.close(); else go.disabled = false;
  }}, "Restore");
  status.textContent = "The backup is complete and can be restored.";
  content.append(
    h("label", {class: "inline"}, world, `The world${scan.world ? ` (${fmtBytes(scan.world_bytes || 0)})` : " (not in this backup)"}`),
    h("label", {class: "inline"}, settings, `The settings${scan.settings && scan.settings.length ? ` (${scan.settings.length} files)` : " (not in this backup)"}`),
    h("label", {class: "inline"}, safety, "First make a safety copy of what's there now"),
    running ? h("p", {class: "banner warn"}, "The server is running: players are told, it stops, the backup is restored and it starts again.") : null,
    h("div", {class: "row end"}, go));
}

// ---- schedule -------------------------------------------------------------------

function templateSelect(value, onChange, disabled, allowNone) {
  return h("select", {disabled, onchange: e => onChange(e.target.value || null)},
    allowNone ? h("option", {value: "", selected: !value}, "(none)") : null,
    S.templates.map(t => h("option", {value: t.id, selected: t.id === value}, t.name)));
}

function unitSelect(value, onChange, disabled) {
  return h("select", {disabled, onchange: e => onChange(e.target.value)}, S.consts.units.map(u => h("option", {value: u, selected: u === value}, u)));
}

function tabSchedule(body) {
  const id = view.sid;
  const s = srv();
  const edit = can("schedule", id);
  const plan = s.cfg.schedule || {};
  const msgs = JSON.parse(JSON.stringify(plan.messages || []));
  const joins = JSON.parse(JSON.stringify(plan.join || []));
  const restart = Object.assign({}, plan.restart || {});
  const saveMsgs = () => act("schedule.set", {server: id, part: "messages", value: msgs}, "Saved.");
  const saveJoins = () => act("schedule.set", {server: id, part: "join", value: joins}, "Saved.");
  const saveRestart = v => act("schedule.set", {server: id, part: "restart", value: v}, "Saved.");

  const msgList = h("div", {class: "list-edit", "data-form": "msgs"});
  const drawMsgs = () => msgList.replaceChildren(...msgs.map((m, i) => h("div", {class: "row"},
    h("input", {type: "checkbox", checked: m.enabled !== false, disabled: !edit, "aria-label": "On", onchange: e => { m.enabled = e.target.checked; saveMsgs(); }}),
    templateSelect(m.template, v => { m.template = v; saveMsgs(); }, !edit),
    "every", h("input", {type: "number", min: 1, value: m.every || 30, disabled: !edit, onchange: e => { m.every = +e.target.value; saveMsgs(); }}),
    unitSelect(m.unit || "minutes", v => { m.unit = v; saveMsgs(); }, !edit),
    h("label", {class: "inline"}, h("input", {type: "checkbox", checked: m.only_players !== false, disabled: !edit, onchange: e => { m.only_players = e.target.checked; saveMsgs(); }}), "only with players on"),
    h("span", {class: "spacer"}),
    edit ? h("button", {class: "btn small", disabled: s.status.state !== "Running", onclick: () => act("schedule.send_message", {server: id, id: m.id}).then(r => r !== undefined && toast(r ? "Sent." : "Nobody is online to see it."))}, "Send Now") : null,
    edit ? h("button", {class: "btn small danger", onclick: () => { msgs.splice(i, 1); drawMsgs(); saveMsgs(); }}, "Remove") : null)));
  drawMsgs();

  const joinList = h("div", {class: "list-edit"});
  const drawJoins = () => joinList.replaceChildren(...joins.map((m, i) => h("div", {class: "row"},
    h("input", {type: "checkbox", checked: m.enabled !== false, disabled: !edit, "aria-label": "On", onchange: e => { m.enabled = e.target.checked; saveJoins(); }}),
    templateSelect(m.template, v => { m.template = v; saveJoins(); }, !edit),
    "to", h("select", {disabled: !edit, onchange: e => { m.to = e.target.value; saveJoins(); }},
      h("option", {value: "player", selected: m.to !== "everyone"}, "the player"), h("option", {value: "everyone", selected: m.to === "everyone"}, "everyone")),
    "after", h("input", {type: "number", min: 0, max: 120, value: m.delay ?? 3, disabled: !edit, onchange: e => { m.delay = +e.target.value; saveJoins(); }}), "s",
    h("label", {class: "inline"}, h("input", {type: "checkbox", checked: !!m.first_only, disabled: !edit, onchange: e => { m.first_only = e.target.checked; saveJoins(); }}), "first join only"),
    h("span", {class: "spacer"}),
    edit ? h("button", {class: "btn small danger", onclick: () => { joins.splice(i, 1); drawJoins(); saveJoins(); }}, "Remove") : null)));
  drawJoins();

  const r = restart;
  const times = h("input", {type: "text", value: (r.times || []).join(", "), disabled: !edit, placeholder: "04:00, 16:00",
    onchange: e => saveRestart({times: e.target.value.split(",").map(x => x.trim()).filter(Boolean)})});
  const warn = h("input", {type: "text", value: (r.warn || []).join(", "), disabled: !edit,
    onchange: e => saveRestart({warn: e.target.value.split(",").map(x => parseInt(x, 10)).filter(x => x > 0)})});
  const sc = s.sched || {};
  const powerOk = can("power", id);
  const mins = h("input", {type: "number", min: 1, max: 1440, value: 5, "aria-label": "Minutes"});

  body.replaceChildren(
    h("h3", {}, "Repeating messages"), msgList,
    edit ? h("button", {class: "btn small", onclick: () => { msgs.push({template: (S.templates[0] || {}).id || null, every: 30, unit: "minutes", enabled: true, only_players: true}); drawMsgs(); saveMsgs(); }}, "＋ Add a Message") : null,
    h("h3", {}, "Join messages"), joinList,
    edit ? h("button", {class: "btn small", onclick: () => { joins.push({template: (S.templates[0] || {}).id || null, to: "player", delay: 3, enabled: true, first_only: false}); drawJoins(); saveJoins(); }}, "＋ Add a Join Message") : null,
    h("h3", {}, "Restarts"),
    h("label", {class: "inline"}, h("input", {type: "checkbox", checked: !!r.enabled, disabled: !edit, onchange: e => saveRestart({enabled: e.target.checked})}), "Restart on a schedule"),
    h("div", {class: "row"}, h("label", {class: "inline"}, h("input", {type: "radio", name: "mode", checked: r.mode === "daily", disabled: !edit, onchange: () => saveRestart({mode: "daily"})}), "Every day at"), times),
    h("div", {class: "row"}, h("label", {class: "inline"}, h("input", {type: "radio", name: "mode", checked: r.mode === "interval", disabled: !edit, onchange: () => saveRestart({mode: "interval"})}), "Every"),
      h("input", {type: "number", min: 1, value: r.every || 12, disabled: !edit, onchange: e => saveRestart({every: +e.target.value})}),
      unitSelect(r.unit || "hours", v => saveRestart({unit: v}), !edit)),
    h("div", {class: "row"}, h("label", {class: "inline"}, "Warn players this many minutes before:"), h("div", {class: "grow"}, warn)),
    h("div", {class: "row"}, "Warning message:", templateSelect(r.warn_template, v => saveRestart({warn_template: v}), !edit, true)),
    h("label", {class: "inline"}, h("input", {type: "checkbox", checked: r.countdown !== false, disabled: !edit, onchange: e => saveRestart({countdown: e.target.checked})}), "Count down the last 10 seconds"),
    h("div", {class: "row"}, "Countdown message:", templateSelect(r.countdown_template, v => saveRestart({countdown_template: v}), !edit, true)),
    h("label", {class: "inline"}, h("input", {type: "checkbox", checked: r.do_restart !== false, disabled: !edit, onchange: e => saveRestart({do_restart: e.target.checked})}), "Restart when the countdown ends (off: only the messages)"),
    sc.next ? h("p", {class: "hint"}, `Next restart: ${fmtTime(sc.next)}`) : null,
    powerOk ? h("div", {class: "row"}, "Restart in", mins, "minutes",
      h("button", {class: "btn", disabled: s.status.state !== "Running", onclick: () => act("schedule.countdown", {server: id, minutes: +mins.value}, "Countdown started.")}, "Start Countdown")) : null,
    can("templates") ? h("p", {}, h("a", {href: "#/templates"}, "Edit the message templates →")) : null);
}

// ---- play time ----------------------------------------------------------------

const PT_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function tabPlayTime(body) {
  const id = view.sid;
  const s = srv();
  const edit = can("playtime", id);
  const p = JSON.parse(JSON.stringify((s.cfg.schedule || {}).playtime || {enabled: false, mode: "stop", slots: [], allowed: [], warn: [15, 5, 1], countdown: true, backup: true}));
  const play = (s.sched || {}).play || {};
  const form = h("div", {"data-form": "playtime", oninput: e => markDirty(e.target), onchange: e => markDirty(e.target)});
  const save = async () => {
    const r = await act("schedule.set", {server: id, part: "playtime", value: p}, "Saved.");
    if (r !== undefined) { form.dataset.dirty = ""; refreshServer("cfg"); }
  };
  const slotRow = (sl, i) => h("div", {class: "row"},
    PT_DAYS.map((d, n) => h("label", {class: "inline"}, h("input", {type: "checkbox", checked: sl.days.includes(n), disabled: !edit,
      onchange: e => { sl.days = PT_DAYS.map((_x, k) => k).filter(k => k === n ? e.target.checked : sl.days.includes(k)); }}), d)),
    "from", h("input", {type: "time", value: sl.from, disabled: !edit, "aria-label": "From", onchange: e => { sl.from = e.target.value; }}),
    "to", h("input", {type: "time", value: sl.to, disabled: !edit, "aria-label": "To", onchange: e => { sl.to = e.target.value; }}),
    h("span", {class: "spacer"}),
    edit ? h("button", {class: "btn small danger", onclick: () => { p.slots.splice(i, 1); markDirty(form); draw(); }}, "Remove") : null);
  const draw = () => {
    const stop = p.mode === "stop";
    form.replaceChildren(...[
      h("label", {class: "inline"}, h("input", {type: "checkbox", checked: !!p.enabled, disabled: !edit, onchange: e => { p.enabled = e.target.checked; }}), "Only allow play at set times"),
      h("div", {class: "row"}, "Outside play time:",
        h("label", {class: "inline"}, h("input", {type: "radio", name: "pt-mode", checked: stop, disabled: !edit, onchange: () => { p.mode = "stop"; draw(); }}), "stop the server"),
        h("label", {class: "inline"}, h("input", {type: "radio", name: "pt-mode", checked: !stop, disabled: !edit, onchange: () => { p.mode = "kick"; draw(); }}), "keep it running, but kick players")),
      h("p", {class: "hint"}, stop
        ? "The server starts when play time begins. Before it ends, players are warned and see a countdown, then the server stops. Outside play time it can only be started from the desktop app."
        : "The server keeps running. Before play time ends, players are warned and see a countdown, then they're kicked. Anyone joining outside play time is kicked straight away, except the players always allowed."),
      h("h3", {}, "Play times"),
      p.slots.length ? h("div", {class: "list-edit"}, p.slots.map(slotRow)) : h("p", {class: "hint"}, "No play times yet: for example school days 16:00–19:00, and the weekend 09:00–20:00."),
      edit ? h("button", {class: "btn small", onclick: () => { p.slots.push({days: [0, 1, 2, 3, 4], from: "16:00", to: "19:00"}); markDirty(form); draw(); }}, "＋ Add a Play Time") : null,
      h("p", {class: "hint"}, "A play time that ends earlier than it starts goes on past midnight; one ending at 00:00 ends at midnight. The computer's own clock is used."),
      stop ? null : [h("h3", {}, "Always allowed"),
        h("div", {class: "row"}, h("input", {type: "text", class: "grow", value: (p.allowed || []).join(", "), placeholder: "names, separated by commas", "aria-label": "Always allowed players", disabled: !edit,
          onchange: e => { p.allowed = e.target.value.split(",").map(x => x.trim()).filter(Boolean); }})),
        h("p", {class: "hint"}, "These players can stay on and join outside play time, for example a parent who plays too.")],
      h("h3", {}, "Before play time ends"),
      h("div", {class: "row"}, "Warn players this many minutes before:", h("input", {type: "text", class: "grow", value: (p.warn || []).join(", "), disabled: !edit,
        onchange: e => { p.warn = e.target.value.split(",").map(x => parseInt(x, 10)).filter(x => x > 0); }})),
      h("div", {class: "row"}, "Warning message:", templateSelect(p.warn_template, v => { p.warn_template = v; markDirty(form); }, !edit, true)),
      h("label", {class: "inline"}, h("input", {type: "checkbox", checked: p.countdown !== false, disabled: !edit, onchange: e => { p.countdown = e.target.checked; }}), "Count down the last 10 seconds"),
      h("div", {class: "row"}, "Countdown message:", templateSelect(p.countdown_template, v => { p.countdown_template = v; markDirty(form); }, !edit, true)),
      stop ? h("label", {class: "inline"}, h("input", {type: "checkbox", checked: p.backup !== false, disabled: !edit, onchange: e => { p.backup = e.target.checked; }}), "Back up when play time ends (what's backed up is set under Backups)") : null,
      edit ? h("div", {class: "row"}, h("span", {class: "spacer"}), h("button", {class: "btn go", onclick: save}, "Save Play Time")) : null].flat().filter(Boolean));
  };
  draw();
  body.replaceChildren(h("div", {}, ...[
    h("p", {class: "hint"}, "Choose when this server may be played on, for example to limit children's playing time."),
    h("div", {id: "pt-status", class: play.on ? "banner" : "hint"}, play.text || "Play time is off."),
    edit ? null : h("p", {class: "hint"}, "You can see the play times, but not change them."),
    form].filter(Boolean)));
}

// ---- kits -------------------------------------------------------------------

const ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"];
const KIT_HOW = {reloaded: "Saved. The server reloaded its data packs, so the kits work now.",
                 later: "Saved. The kits work once the server has started.",
                 start: "Saved. The kits work from the server's next start.",
                 restart: "Saved. Restart the server so the change takes effect.", none: "Saved."};

/** Why a Bedrock server's kits need the content log setting (asked before it's turned on). */
function kitLogText(key) {
  return ["On Bedrock, kits work through a small add-on that the app puts on this server. It adds the /kit command for players, and tells the app through the server's console when someone uses it. For that, the app turns on the server setting " + key + ".",
          "After that, warnings and errors from add-ons also show in the Console tab, sometimes in yellow or red. That's normal and doesn't mean anything is broken. The setting is turned off again if you remove all the kits.",
          "The server needs a restart before players can use /kit."];
}

/** True if version a ("1.21.90.3") is older than b ("1.21.90"); unknown versions aren't. */
function olderThan(a, b) {
  const x = String(a || "").match(/\d+/g), y = b.split(".").map(Number);
  if (!x || x.length < 3) return false;
  for (let i = 0; i < 3; i++) if (+x[i] !== y[i]) return +x[i] < y[i];
  return false;
}

/** An id as words: "minecraft:diamond_sword" -> "Diamond Sword". */
function idLabel(n) {
  return String(n || "").replace(/^minecraft:/, "").replace(/[_/]/g, " ").replace(/\b\w/g, c => c.toUpperCase());
}

/** How often a kit can be claimed, as words. */
function kitLimitText(k) {
  if (k.limit === "once") return "once per player";
  if (k.limit === "every") return k.every === 1 ? (k.unit === "hours" ? "once an hour" : `once a ${k.unit.slice(0, -1)}`) : `once every ${k.every} ${k.unit}`;
  return "no limit";
}

async function tabKits(body) {
  const id = view.sid;
  const s = srv();
  const bedrock = s.cfg.type === "bedrock";
  const KB = S.consts.kits.bedrock;
  if (bedrock && olderThan(s.cfg.version, KB.min)) {
    body.replaceChildren(h("p", {class: "hint"}, `Kits need Bedrock server ${KB.min} or newer: older ones can't add the /kit command. Update the server to use kits.`));
    return;
  }
  const edit = can("kits", id);
  const K = bedrock ? Object.assign({}, S.consts.kits, {max_levels: KB.max_levels, potion_items: KB.potion_items}) : S.consts.kits;
  const cmd = bedrock ? "/kit" : "!kit";
  const logOn = ((s.props.values || {})[KB.content_log] || "").trim().toLowerCase() === "true";
  const kits = JSON.parse(JSON.stringify(s.cfg.kits || []));
  const claims = s.cfg.kit_claims || {};
  const online = s.status.state === "Running" ? (s.status.players || []) : [];
  body.replaceChildren(h("p", {class: "hint"}, "Loading…"));
  if (!s.completion || s.completion.fallback) {
    try { s.completion = await call("server.completion", {server: id}); } catch (e) { s.completion = {fallback: true}; }
  }
  if (view.sid !== id || view.tab !== "kits") return;
  const lists = bedrock ? {item: (s.completion && s.completion.lists && s.completion.lists.item) || [],
                            enchantment: Object.keys(KB.max_levels).sort(), potion: KB.potions}
    : (s.completion && s.completion.exact && s.completion.lists) || {};
  const datalist = (lid, names) => h("datalist", {id: lid}, (names || []).map(n => h("option", {value: n}, idLabel(n))));
  const box = h("div", {"data-form": "kits", oninput: e => markDirty(e.target), onchange: e => markDirty(e.target)});
  const save = async () => {
    let r = await act("kits.set", {server: id, kits});
    if (r === "confirm") {   // Bedrock: the console setting the kit add-on needs is off
      if (!await confirmBox("Show add-on messages in the console?", kitLogText(KB.content_log), "Turn On and Save")) return;
      r = await act("kits.set", {server: id, kits, console_log: true});
    }
    if (r !== undefined) { box.dataset.dirty = ""; toast(KIT_HOW[r] || "Saved."); refreshServer("cfg"); }
  };

  const itemEditor = (k, it, i, redraw) => {
    it.enchants = it.enchants || [];
    const potion = K.potion_items.includes(String(it.item).replace(/^minecraft:/, ""));
    const ench = h("input", {type: "text", class: "short", list: "kit-ench", placeholder: "add an enchantment", "aria-label": "Enchantment", disabled: !edit});
    const lvl = h("input", {type: "number", min: 1, max: K.max_level, value: 1, "aria-label": "Level", disabled: !edit});
    if (bedrock) ench.addEventListener("change", () => { lvl.max = K.max_levels[ench.value.replace(/^minecraft:/, "")] || 1; });
    ench.addEventListener("change", () => { lvl.value = K.max_levels[ench.value.replace(/^minecraft:/, "")] || 1; });
    return h("div", {class: "card kit-item"},
      h("div", {class: "row"},
        h("input", {type: "text", list: "kit-items", value: it.item || "", "aria-label": "Item", disabled: !edit, onchange: e => { it.item = e.target.value.trim().toLowerCase(); redraw(); }}),
        "×", h("input", {type: "number", min: 1, max: K.max_count, value: it.count || 1, "aria-label": "How many", disabled: !edit, onchange: e => { it.count = +e.target.value; }}),
        h("span", {class: "label"}, idLabel(it.item)),
        edit ? h("button", {class: "btn small", "aria-label": "Move up", disabled: i === 0, onclick: () => { k.items.splice(i - 1, 0, k.items.splice(i, 1)[0]); markDirty(box); redraw(); }}, "↑") : null,
        edit ? h("button", {class: "btn small danger", "aria-label": "Remove this item", onclick: () => { k.items.splice(i, 1); markDirty(box); redraw(); }}, "✕") : null),
      h("div", {class: "row"},
        h("input", {type: "text", maxlength: 50, value: it.name || "", placeholder: "name shown on the item (optional)", "aria-label": "Item name", disabled: !edit, onchange: e => { it.name = e.target.value; }}),
        bedrock ? null : h("label", {class: "inline"}, h("input", {type: "checkbox", checked: !!it.unbreakable, disabled: !edit, onchange: e => { it.unbreakable = e.target.checked; }}), "unbreakable"),
        potion ? "potion:" : null, potion ? h("input", {type: "text", class: "short", list: "kit-potions", value: it.potion || "", placeholder: "potion type", "aria-label": "Potion type", disabled: !edit, onchange: e => { it.potion = e.target.value.trim().toLowerCase(); }}) : null),
      h("div", {class: "row"},
        it.enchants.map((e, j) => h("span", {class: "pill"}, `${idLabel(e[0])} ${ROMAN[e[1]] || e[1]} `,
          edit ? h("button", {class: "btn small", "aria-label": "Remove this enchantment", onclick: () => { it.enchants.splice(j, 1); markDirty(box); redraw(); }}, "✕") : null)),
        edit ? [ench, lvl, h("button", {class: "btn small", onclick: () => {
          const n = ench.value.trim().toLowerCase();
          if (!n) return;
          it.enchants = it.enchants.filter(e => e[0] !== n).concat([[n, +lvl.value || 1]]);
          markDirty(box); redraw();
        }}, "＋ Enchant")] : null));
  };

  const kitCard = (k, i) => {
    let card = null;
    const redraw = () => card.replaceWith(kitCard(k, i));
    const n = Object.keys(claims[k.id] || {}).length;
    const give = h("select", {"aria-label": "Player"}, online.map(p => h("option", {value: p}, p)));
    card = h("div", {class: "card kit"},
      h("div", {class: "row"},
        h("label", {class: "inline"}, h("input", {type: "checkbox", checked: k.enabled !== false, disabled: !edit, onchange: e => { k.enabled = e.target.checked; }}), "can be claimed"),
        h("code", {}, cmd), h("input", {type: "text", class: "short", maxlength: 32, value: k.name || "", placeholder: "name", "aria-label": "Kit name (what players type)", disabled: !edit, onchange: e => { k.name = e.target.value.trim().toLowerCase(); }}),
        h("input", {type: "text", maxlength: 100, value: k.desc || "", placeholder: "description (for you)", "aria-label": "Description", disabled: !edit, onchange: e => { k.desc = e.target.value; }})),
      h("div", {class: "row"}, "For",
        h("select", {disabled: !edit, onchange: e => { k.allow = e.target.value; redraw(); }},
          h("option", {value: "everyone", selected: k.allow !== "players"}, "everyone"), h("option", {value: "players", selected: k.allow === "players"}, "only these players:")),
        k.allow === "players" ? h("input", {type: "text", value: (k.players || []).join(", "), placeholder: "Alex, Sam", "aria-label": "Players", disabled: !edit,
          onchange: e => { k.players = e.target.value.split(/[,\s]+/).map(x => x.trim()).filter(Boolean); }}) : null),
      h("div", {class: "row"}, "Claimed",
        h("select", {disabled: !edit, onchange: e => { k.limit = e.target.value; redraw(); }},
          [["none", "as often as they like"], ["once", "once per player"], ["every", "once every"]].map(([v, l]) => h("option", {value: v, selected: (k.limit || "none") === v}, l))),
        k.limit === "every" ? [h("input", {type: "number", min: 1, value: k.every || 24, "aria-label": "Wait", disabled: !edit, onchange: e => { k.every = +e.target.value; }}),
          unitSelect(k.unit || "hours", v => { k.unit = v; markDirty(box); }, !edit)] : null),
      h("h4", {}, "Items"),
      (k.items || []).map((it, j) => itemEditor(k, it, j, redraw)),
      edit && (k.items || []).length < K.max_items ? h("button", {class: "btn small", onclick: () => { (k.items = k.items || []).push({item: "bread", count: 1, enchants: []}); markDirty(box); redraw(); }}, "＋ Add an Item") : null,
      h("div", {class: "row"},
        h("span", {class: "small"}, `${kitLimitText(k)} · claimed by ${n}`),
        edit && n ? h("button", {class: "btn small", onclick: async () => {
          if (await confirmBox(`Let everyone claim ${k.name} again?`, "Who has claimed it is forgotten.", "Reset")) act("kits.reset", {server: id, id: k.id}, "Done.");
        }}, "Reset Claims") : null,
        h("span", {class: "spacer"}),
        edit && online.length && (s.cfg.kits || []).some(x => x.id === k.id) ? [give, h("button", {class: "btn small", onclick: () =>
          act("kits.give", {server: id, id: k.id, player: give.value}).then(r => r !== undefined && toast(r ? `Gave ${k.name} to ${give.value}.` : "Not given."))}, "Give Now")] : null,
        edit ? h("button", {class: "btn small danger", onclick: async () => {
          if (await confirmBox(`Remove kit ${k.name || ""}?`, "Players won't be able to claim it any more. Click Save Kits afterwards.", "Remove", true)) { kits.splice(i, 1); markDirty(box); draw(); }
        }}, "Remove Kit") : null));
    return card;
  };

  const draw = () => box.replaceChildren(...(kits.length ? kits.map(kitCard) : [h("p", {class: "hint"}, "No kits yet.")]));
  draw();
  const offline = (s.props.values || {})["online-mode"] === "false";
  body.replaceChildren(h("div", {},
    bedrock ? h("p", {class: "hint"}, "Players type ", h("code", {}, "/kit name"), " to get a kit's items, and ", h("code", {}, "/kit"),
      " on its own to see their kits. Only they see the answer; the details are written to the console. On Bedrock, potions and tipped arrows (an arrow with a potion type) can't have a name or enchantments, and there are no unbreakable items.")
    : h("p", {class: "hint"}, "Players type ", h("code", {}, "!kit name"), " in the chat to get a kit's items, and ", h("code", {}, "!kit"),
      " on its own to see their kits. Only they see the answer; the details are written to the console. Kits need Minecraft 1.13 or newer."),
    bedrock ? h("p", {class: "hint"}, logOn
      ? `Kits use a small add-on and the console. ${KB.content_log} is on, so warnings and errors from add-ons also show in the Console tab, sometimes in yellow or red. That's normal.`
      : `Kits use a small add-on and the console. When you save a kit, you're asked to turn on the server setting ${KB.content_log}: it lets the app see players typing /kit.`) : null,
    offline ? h("div", {class: "banner warn"}, "Online mode is off, so players aren't checked with Minecraft accounts and anyone can use any name: lists of players can't be trusted.") : null,
    lists.item || bedrock ? null : h("p", {class: "hint"}, "This version's list of items is being made. Until then, type item ids such as diamond_sword."),
    datalist("kit-items", lists.item), datalist("kit-ench", lists.enchantment), datalist("kit-potions", lists.potion),
    box,
    edit ? h("div", {class: "row"},
      h("button", {class: "btn", onclick: () => { kits.push({id: Math.random().toString(36).slice(2, 12).replace(/[^a-z0-9]/g, "x"), name: "", desc: "", enabled: true, allow: "everyone", players: [], limit: "once", every: 24, unit: "hours", items: []}); markDirty(box); draw(); }}, "＋ Add a Kit"),
      h("span", {class: "spacer"}), h("button", {class: "btn go", onclick: save}, "Save Kits")) : null));
}

// ---------------------------------------------------------------------------
// Templates (shared by all servers)
// ---------------------------------------------------------------------------

function showTemplates() {
  const list = JSON.parse(JSON.stringify(S.templates));
  const box = h("div", {"data-form": "templates"});
  const testSid = S.order.find(id => S.servers[id].status.state === "Running" && can("schedule", id));
  const draw = () => box.replaceChildren(...list.map((t, i) => h("div", {class: "card"},
    h("div", {class: "row"}, h("input", {type: "text", value: t.name, "aria-label": "Name", onchange: e => { t.name = e.target.value; }}),
      h("select", {"aria-label": "Shows as", onchange: e => { t.show = e.target.value; }}, S.consts.show.map(([k, l]) => h("option", {value: k, selected: t.show === k}, l)))),
    h("div", {}, t.runs.map((r, j) => h("div", {class: "run-edit"},
      h("input", {type: "text", value: r.text, "aria-label": "Text", onchange: e => { r.text = e.target.value; }}),
      h("select", {"aria-label": "Colour", onchange: e => { if (e.target.value) r.color = e.target.value; else delete r.color; }},
        h("option", {value: ""}, "colour"), S.consts.colors.map(c => h("option", {value: c.id, selected: r.color === c.id}, c.label))),
      h("select", {"aria-label": "Style", onchange: e => { for (const st of S.consts.styles) delete r[st]; if (e.target.value) r[e.target.value] = true; }},
        h("option", {value: ""}, "plain"), S.consts.styles.map(st => h("option", {value: st, selected: !!r[st]}, st))),
      h("button", {class: "btn small", "aria-label": "Remove this part", onclick: () => { t.runs.splice(j, 1); draw(); }}, "✕")))),
    h("div", {class: "row"}, h("button", {class: "btn small", onclick: () => { t.runs.push({text: ""}); draw(); }}, "＋ Text"),
      testSid ? h("button", {class: "btn small", onclick: () => act("schedule.test", {server: testSid, template: t}, `Shown on ${S.servers[testSid].cfg.name}.`)}, "Test") : null,
      h("span", {class: "spacer"}), h("button", {class: "btn small danger", onclick: () => { list.splice(i, 1); draw(); }}, "Remove")))));
  draw();
  frame(h("section", {class: "panel"}, h("h2", {}, "Message templates"),
    h("p", {class: "hint"}, "The messages the schedules send, shared by every server. You can use: ",
      S.consts.placeholders.map(([k, l]) => h("span", {}, h("code", {}, k), ` ${l.toLowerCase()}; `))),
    box,
    h("div", {class: "row"}, h("button", {class: "btn", onclick: () => { list.push({id: "t" + Math.random().toString(36).slice(2, 10), name: "New message", show: "chat", runs: [{text: ""}]}); draw(); }}, "＋ Add a Template"),
      h("span", {class: "spacer"}), h("button", {class: "btn go", onclick: () => act("templates.set", {templates: list}, "Templates saved.")}, "Save Templates"))));
}

// ---------------------------------------------------------------------------
// Setting up a new server
// ---------------------------------------------------------------------------

function showNew() {
  const name = h("input", {type: "text", id: "n-name", maxlength: 80, required: true});
  const type = h("select", {id: "n-type", onchange: () => loadVersions()}, h("option", {value: "java"}, "Java Edition"), h("option", {value: "bedrock"}, "Bedrock Edition"));
  const ver = h("select", {id: "n-ver"}, h("option", {}, "Loading…"));
  const mem = h("input", {type: "number", id: "n-mem", min: 512, max: 131072, step: 256, value: 2048});
  const eula = h("input", {type: "checkbox", id: "n-eula"});
  const bar = h("progress", {hidden: true});
  const status = h("p", {});
  const go = h("button", {class: "btn go", type: "submit"}, "Set Up");
  async function loadVersions() {
    ver.replaceChildren(h("option", {}, "Loading…"));
    try {
      if (type.value === "java") {
        const v = await call("versions.java", {});
        ver.replaceChildren(...v.versions.slice(0, 60).map(x => h("option", {value: x, selected: x === v.latest}, x === v.latest ? `${x} (newest)` : x)));
      } else {
        const v = await call("versions.bedrock", {});
        ver.replaceChildren(...Object.entries(v).map(([ch, x]) => h("option", {value: ch}, `${ch === "release" ? "Release" : "Preview"} ${x}`)));
      }
    } catch (e) { ver.replaceChildren(h("option", {}, "Couldn't load the versions")); toast(e.message, true); }
  }
  loadVersions();
  frame(h("section", {class: "panel"}, h("h2", {}, "Set up a new server"), h("form", {onsubmit: async e => {
    e.preventDefault();
    if (!eula.checked) return toast("You need to agree to the Minecraft EULA.", true);
    go.disabled = true;
    bar.hidden = false;
    status.textContent = "Downloading…";
    const params = {name: name.value.trim(), type: type.value, mem_max: +mem.value, eula: true};
    if (type.value === "java") params.version = ver.value; else params.channel = ver.value;
    const r = await act("server.create", params, "The server is set up.", (done, total) => { bar.max = total || 1; bar.value = done; });
    bar.hidden = true;
    go.disabled = false;
    status.textContent = "";
    if (r && r.id) location.hash = `#/s/${r.id}/console`;
  }},
    h("label", {for: "n-name"}, "Name"), name,
    h("label", {for: "n-type"}, "Edition"), type,
    h("label", {for: "n-ver"}, "Version"), ver,
    h("label", {for: "n-mem"}, "Memory (MB, Java only)"), mem,
    h("label", {class: "inline"}, eula, "I agree to the ", h("a", {href: "https://www.minecraft.net/eula", target: "_blank", rel: "noopener noreferrer"}, "Minecraft EULA")),
    status, bar, h("div", {class: "row end"}, go))));
  name.focus();
}

// ---------------------------------------------------------------------------
// Users (for those who may manage them)
// ---------------------------------------------------------------------------

const PERM_ORDER = ["power", "kill", "command", "update", "settings", "packs", "schedule", "templates", "playtime", "kits",
                    "backup.create", "backup.restore", "backup.delete", "backup.settings", "create", "remove", "audit", "users"];

async function showUsers() {
  frame(h("section", {class: "panel"}, h("h2", {}, "Users"), h("p", {}, "Loading…")));
  let r;
  try { r = await call("users.list", {}); } catch (e) { $("#content .panel").append(h("p", {class: "error"}, e.message)); return; }
  if (view.arg !== undefined) return userEditor(r, view.arg === "new" ? null : r.users.find(u => u.name === view.arg));
  const names = Object.fromEntries(S.order.map(id => [id, S.servers[id].cfg.name]));
  $("#content").replaceChildren(h("section", {class: "panel"}, h("div", {class: "row"}, h("h2", {class: "grow"}, "Users"),
      h("a", {class: "btn go", href: "#/users/new"}, "＋ Add a User")),
    h("p", {class: "hint"}, "You can only give the permissions, servers and commands you have yourself."),
    h("table", {}, h("tr", {}, h("th", {}, "Name"), h("th", {}, "Can"), h("th", {}, "Servers"), h("th", {}, "Last signed in"), h("th", {}, "")),
      r.users.map(u => h("tr", {}, h("td", {}, h("b", {}, u.name),
          u.disabled ? h("div", {class: "hint"}, "Off") : null, u.locked ? h("div", {class: "error"}, "Locked out") : null,
          !u.totp_set ? h("div", {class: "hint"}, "Authenticator not set up yet") : null),
        h("td", {}, u.perms.filter(p => p !== "view").join(", ") || "look only"),
        h("td", {}, u.servers === null ? "all" : u.servers.map(s => names[s] || "(not visible to you)").join(", ")),
        h("td", {}, fmtTime(u.last_login)),
        h("td", {}, u.name === S.account.name ? h("span", {class: "hint"}, "you") : h("a", {class: "btn small", href: `#/users/${encodeURIComponent(u.name)}`}, "Edit")))))));
}

function userEditor(r, u) {
  const isNew = !u;
  u = u || {name: "", perms: ["view", "power"], servers: null, commands: null, disabled: false};
  const perms = Object.fromEntries(PERM_ORDER.filter(p => r.perms[p]).map(p => [p, h("input", {type: "checkbox", checked: u.perms.includes(p), disabled: !can(p)})]));
  const allSrv = h("input", {type: "checkbox", checked: u.servers === null, disabled: !!S.account.servers});
  const srvBoxes = Object.fromEntries(S.order.map(id => [id, h("input", {type: "checkbox", checked: u.servers === null || u.servers.includes(id)})]));
  const anyCmd = h("input", {type: "checkbox", checked: u.commands === null, disabled: !!S.account.commands});
  const cmds = h("input", {type: "text", value: (u.commands || S.account.commands || ["say", "list", "tell"]).join(" ")});
  const name = isNew ? h("input", {type: "text", id: "u-name", maxlength: 32, autocomplete: "off"}) : null;
  const pw = isNew ? h("input", {type: "password", id: "u-pw", autocomplete: "new-password"}) : null;
  const on = h("input", {type: "checkbox", checked: !u.disabled});
  const grants = () => {
    const out = {perms: ["view", ...Object.entries(perms).filter(([, b]) => b.checked).map(([k]) => k)],
                 servers: allSrv.checked ? null : Object.entries(srvBoxes).filter(([, b]) => b.checked).map(([k]) => k),
                 commands: anyCmd.checked ? null : cmds.value.replace(/,/g, " ").split(/\s+/).filter(Boolean)};
    if (!out.perms.includes("command")) out.commands = null;
    return out;
  };
  const save = async () => {
    const g = grants();
    if (isNew) {
      const res = await act("users.create", Object.assign(g, {name: name.value.trim(), password: pw.value}), `${name.value.trim()} was added. They set up their authenticator app when they first sign in.`);
      if (res !== undefined) location.hash = "#/users";
    } else {
      const res = await act("users.update", Object.assign(g, {name: u.name, disabled: !on.checked}), "Saved.");
      if (res !== undefined) location.hash = "#/users";
    }
  };
  const extra = isNew ? null : h("div", {}, h("h3", {}, "Account"),
    h("label", {class: "inline"}, on, "Can sign in"),
    h("div", {class: "row"},
      u.locked ? h("button", {class: "btn", onclick: () => act("users.unlock", {name: u.name}, "Unlocked.").then(() => showUsers())}, "Unlock") : null,
      h("button", {class: "btn", onclick: () => {
        const p1 = h("input", {type: "password", autocomplete: "new-password", "aria-label": "New password"});
        const d = dialogBox(h("h2", {}, `New password for ${u.name}`), h("p", {class: "hint"}, "At least 12 characters. They're signed out everywhere."), p1,
          h("div", {class: "row end"}, h("button", {class: "btn", onclick: () => d.close()}, "Cancel"),
            h("button", {class: "btn go", onclick: async () => { if (await act("users.set_password", {name: u.name, password: p1.value}, "Password changed.") !== undefined) d.close(); }}, "Change")));
      }}, "New Password…"),
      h("button", {class: "btn", onclick: async () => {
        if (await confirmBox(`Reset ${u.name}'s authenticator app?`, "They set it up again at their next sign-in, and are signed out everywhere. Only do this if nobody else knows their password.", "Reset", true))
          act("users.reset_totp", {name: u.name}, "Reset.");
      }}, "Reset Authenticator…"),
      h("button", {class: "btn danger", onclick: async () => {
        if (await confirmBox(`Remove ${u.name}?`, "They can't sign in any more and are signed out at once.", "Remove", true))
          act("users.delete", {name: u.name}, "Removed.").then(r2 => r2 !== undefined && (location.hash = "#/users"));
      }}, "Remove…")));
  $("#content").replaceChildren(h("section", {class: "panel"}, h("h2", {}, isNew ? "Add a user" : u.name),
    isNew ? [h("label", {for: "u-name"}, "User name"), name, h("label", {for: "u-pw"}, "Password"), pw,
             h("p", {class: "hint"}, "At least 12 characters. Give it to them yourself; they set up their authenticator app when they first sign in.")] : null,
    extra,
    h("h3", {}, "What they may do"), h("p", {class: "hint"}, "Everyone can see the servers they have access to."),
    Object.entries(perms).map(([k, box]) => h("label", {class: "inline"}, box, r.perms[k])),
    h("h3", {}, "Console commands"), h("label", {class: "inline"}, anyCmd, "Any command"), cmds,
    h("p", {class: "hint"}, "Listed commands only, separated by spaces. Leave out execute, function and schedule: they can run any other command."),
    h("h3", {}, "Servers"), h("label", {class: "inline"}, allSrv, "All servers (including new ones)"),
    S.order.map(id => h("label", {class: "inline"}, srvBoxes[id], S.servers[id].cfg.name)),
    h("div", {class: "row end"}, h("a", {class: "btn", href: "#/users"}, "Cancel"), h("button", {class: "btn go", onclick: save}, isNew ? "Add" : "Save"))));
}

// ---------------------------------------------------------------------------
// Activity, account
// ---------------------------------------------------------------------------

const ACTION_TEXT = {
  "server.create": "Set up a server", "server.remove": "Removed a server", "templates.set": "Changed the message templates",
  "server.start": "Started", "server.stop": "Stopped", "server.restart": "Restarted", "server.kill": "Force killed",
  "server.send": "Sent a command", "server.cfg.set": "Changed a setting", "server.props.save": "Changed server.properties",
  "server.update": "Updated the server software", "server.update_check": "Checked for a server update", "service.stop": "Stopped the background service", "kits.set": "Changed the kits", "kits.reset": "Let players claim a kit again", "kits.give": "Gave a kit", "server.check_start": "Started the server to check it after an update", "packs.import": "Added packs", "packs.datapack.set": "Turned a data pack on or off",
  "packs.datapack.remove": "Removed a data pack", "packs.rp.active": "Chose the resource pack", "packs.rp.remove": "Removed a resource pack", "packs.remove_many": "Removed several packs",
  "packs.bedrock.set": "Turned an add-on on or off", "packs.bedrock.remove": "Removed an add-on",
  "backups.create": "Made a backup", "backups.delete": "Deleted a backup", "backups.restore": "Restored a backup",
  "schedule.set": "Changed a schedule", "schedule.send_message": "Sent a message", "schedule.countdown": "Started a restart countdown",
  "schedule.cancel": "Called off a restart", "schedule.test": "Tested a message",
  "users.create": "Added a user", "users.update": "Changed a user", "users.set_password": "Changed a user's password",
  "users.reset_totp": "Reset a user's authenticator app", "users.unlock": "Unlocked a user", "users.delete": "Removed a user",
  "account.password": "Changed their own password", "login": "Signed in", "login.failed": "Failed to sign in", "logout": "Signed out",
};

async function showActivity() {
  const table = h("table", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Who"), h("th", {}, "What"), h("th", {}, "")));
  const more = h("button", {class: "btn", hidden: true}, "Show Older");
  let oldest = null;
  const names = Object.fromEntries(S.order.map(id => [id, S.servers[id].cfg.name]));
  async function load() {
    let rows;
    try { rows = await call("audit.list", oldest === null ? {limit: 100} : {limit: 100, before: oldest}); } catch (e) { return toast(e.message, true); }
    for (const e of rows) {
      const p = e.params || {};
      const detail = p.command || p.name || p.file || (p.key ? `${p.key} = ${p.value}` : "") || (p.changes ? Object.keys(p.changes).join(", ") : "");
      table.append(h("tr", {}, h("td", {}, fmtTime(e.t)), h("td", {}, e.who, e.ip ? h("div", {class: "hint"}, e.ip) : null),
        h("td", {}, ACTION_TEXT[e.what] || e.what, e.server ? ` — ${names[e.server] || "another server"}` : "", detail ? h("div", {class: "hint"}, String(detail)) : null),
        h("td", {}, e.ok ? h("span", {class: "ok"}, "✓") : h("span", {class: "error", title: e.error || ""}, "✗ " + (e.error || "")))));
      oldest = e.t;
    }
    more.hidden = rows.length < 100;
  }
  more.addEventListener("click", load);
  frame(h("section", {class: "panel"}, h("h2", {}, "Activity"), h("p", {class: "hint"}, "Changes made from the app and the portal, sign-ins, and anything refused."), table, more));
  load();
}

function showAccount() {
  const a = S.account;
  const cur = h("input", {type: "password", id: "a-cur", autocomplete: "current-password"});
  const p1 = h("input", {type: "password", id: "a-new", autocomplete: "new-password"});
  const p2 = h("input", {type: "password", id: "a-new2", autocomplete: "new-password"});
  const names = Object.fromEntries(S.order.map(id => [id, S.servers[id].cfg.name]));
  frame(h("section", {class: "panel"}, h("h2", {}, a.name),
    h("h3", {}, "What you may do"),
    h("ul", {}, a.perms.filter(p => S.consts.perms[p]).map(p => h("li", {}, S.consts.perms[p]))),
    h("p", {}, "Servers: ", a.servers === null ? "all" : a.servers.map(s => names[s] || "?").join(", ")),
    a.commands ? h("p", {}, "Console commands: ", a.commands.join(", ")) : null,
    h("p", {class: "hint"}, `You're signed out after ${Math.round(a.idle / 60)} minutes without using the portal.`),
    h("h3", {}, "Change your password"),
    h("form", {onsubmit: async e => {
      e.preventDefault();
      if (p1.value !== p2.value) return toast("The two new passwords aren't the same.", true);
      const r = await act("account.password", {current_password: cur.value, password: p1.value});
      if (r !== undefined) signedOut("Your password was changed. Sign in with the new one.");
    }}, h("label", {for: "a-cur"}, "Current password"), cur, h("label", {for: "a-new"}, "New password (at least 12 characters)"), p1,
      h("label", {for: "a-new2"}, "New password again"), p2, h("div", {class: "row end"}, h("button", {class: "btn go", type: "submit"}, "Change Password")))));
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

function start() {
  setMain(h("p", {class: "loading"}, "Loading…"));
  checkSignedIn();       // signed in: the live events start; if not: the sign-in form
}

(function init() {
  try {
    const t = localStorage.getItem("mcsm-theme");
    if (t) document.documentElement.dataset.theme = t;
    else if (matchMedia("(prefers-color-scheme: dark)").matches) document.documentElement.dataset.theme = "night";
  } catch (e) { /* no storage */ }
  renderTop();
  addEventListener("hashchange", route);
  start();
})();
