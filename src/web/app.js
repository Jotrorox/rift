"use strict";

// No token in a URL, cookie or HTML. It stays in this tab's storage, or in
// the browser's when the operator asks for that, until sign-out or a 401.
// Release source and logs on sign-out too. Every value received from the
// proxy is rendered as text.
(() => {
  const $ = sel => document.querySelector(sel);
  const gate = $("#gate"), workspace = $("#workspace"), view = $("#view");
  const modal = $("dialog"), notice = $("#notice"), failure = $("#failure");
  const pages = [
    ["overview", "Overview", "read", "M3 4h18v12H3z M9 20h6 M12 16v4 M6 11h3l2-4 3 6 2-3h2"],
    ["players", "Players", "read console", "M14 20v-2a5 5 0 0 0-5-5H7a5 5 0 0 0-5 5v2 M12 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0 M16 4a3 3 0 0 1 0 6 M17 13a5 5 0 0 1 5 5v2"],
    ["metrics", "Metrics", "read", "M3 4v16h18 M7 15l4-6 4 3 5-7 M15 5h5v5"],
    ["servers", "Managed servers", "read servers", "M3 3h18v7H3z M3 14h18v7H3z M7 6.5h2 M7 17.5h2"],
    ["console", "Console", "logs console", "M3 4h18v16H3z M7 9l3 3-3 3 M13 15h4"],
    ["files", "Files", "files", "M3 5h7l2 3h9v12H3z M3 11h18"],
    ["backups", "Backups", "backups", "M3 4h18v5H3z M5 9v11h14V9 M10 13h4"],
    ["plugins", "Plugins", "read plugins execute logs", "M4 13V5h7v3a2 2 0 0 0 4 0V5h5v6h-2a2 2 0 0 0 0 4h2v5H4z"],
    ["extensions", "Extensions", "extensions", "M4 5h16v14H4z M4 9h16 M8 13l2 2-2 2 M13 17h3"],
    ["perms", "Permissions", "perms config", "M12 2l8 3v6c0 5-5 9-8 11-3-2-8-6-8-11V5z M8 12l3 3 5-6"],
    ["bus", "Messages", "bus", "M3 4h18v13H9l-5 4v-4H3z M7 9h10 M7 13h6"],
    ["cluster", "Cluster", "cluster read", "M9 3h6v5H9z M3 16h6v5H3z M15 16h6v5h-6z M6 16v-4h12v4 M12 8v4"],
    ["definitions", "Definitions", "config", "M4 3h16v18H4z M4 9h16 M10 9v12 M14 13h3 M14 17h3"],
    ["config", "Configuration", "config deploy", "M8 6l-6 6 6 6 M16 6l6 6-6 6 M14 3l-4 18"],
    ["directory", "Player history", "audit", "M3 4h13v6M3 4v16h8M7 8h5M7 12h3M20 16a5 5 0 1 1-10 0 5 5 0 1 1 10 0M15 13v3l2 1"],
    ["audit", "Audit log", "audit", "M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h4"],
    ["actions", "Operations", "maintenance drain transfer shutdown reload", "M3 7h7 M14 7h7 M3 17h3 M10 17h11 M14 7a2 2 0 1 1-4 0 2 2 0 0 1 4 0 M10 17a2 2 0 1 1-4 0 2 2 0 0 1 4 0"],
  ];
  let token = "", grants = new Set(), current = "", serial = 0, generation = 0;
  let scoped = false, apiDisabled = false, webHook = false;
  let dirty = false, inFlight = false, activeServer = "", timer;
  const tableSize = 80;
  let remoteOffset = 0, playerOffset = 0;
  let playerQuery = "", metricQuery = "", backupServer = "", followLogs = false, readLogs = null;
  let transitioning = false, lastResult = "", followUntil = 0;
  const menu = $("#menu");
  function setMenu(open) { menu.setAttribute("aria-expanded", String(open)); }
  menu.onclick = () => setMenu(menu.getAttribute("aria-expanded") !== "true");
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menu.getAttribute("aria-expanded") === "true") {
      setMenu(false);
      menu.focus();
    }
  });
  const has = grant => grants.has(grant);
  const enabled = choices => choices.split(" ").some(has);
  const date = seconds => new Date(seconds * 1000).toLocaleString();
  const number = n => Number(n ?? 0).toLocaleString();
  function bytes(n) {
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return n.toLocaleString(undefined, {maximumFractionDigits: 1}) + " " + units[i];
  }
  function age(seconds) {
    const minutes = Math.floor(seconds / 60), hours = Math.floor(seconds / 3600);
    if (hours >= 24) return Math.floor(hours / 24) + "d " + (hours % 24) + "h";
    if (minutes > 0) return hours + "h " + (minutes % 60) + "m";
    return seconds + "s";
  }
  function el(tag, cls, ...children) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    for (const child of children) if (child != null && child !== false) node.append(child);
    return node;
  }
  function glyph(shape) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const path = document.createElementNS(svg.namespaceURI, "path");
    for (const [k,v] of Object.entries({width: 19, height: 19, viewBox: "0 0 24 24",
      fill: "none", stroke: "currentColor", "stroke-width": 1.7, "stroke-linecap": "round",
      "stroke-linejoin": "round", "aria-hidden": true})) svg.setAttribute(k, v);
    path.setAttribute("d", shape);
    svg.append(path);
    return svg;
  }
  function notify(message) {
    clearTimeout(timer);
    notice.textContent = message;
    timer = setTimeout(() => { notice.textContent = ""; }, 4500);
  }
  function problem(e) {
    if (!token || e.name === "AbortError") return;
    failure.textContent = e.message || "The proxy did not respond.";
    failure.scrollIntoView({block: "nearest"});
  }
  function button(label, fn, cls = "") {
    const node = el("button", cls, label);
    node.type = "button";
    node.addEventListener("click", async () => {
      node.disabled = true;
      failure.textContent = "";
      try { await fn(); } catch (e) { problem(e); }
      finally { node.disabled = false; }
    });
    return node;
  }
  function field(label, attrs = {}) {
    const input = el("input");
    Object.assign(input, {required: true, autocomplete: "off", spellcheck: false, ...attrs});
    input.setAttribute("aria-label", label);
    return input;
  }
  function ask(title, text, action, input, destructive = false) {
    return new Promise(resolve => {
      $("#dialog-title").textContent = title;
      $("#dialog-fields").replaceChildren(el("p", "", text));
      if (input) $("#dialog-fields").append(input);
      $("#confirm").textContent = action;
      $("#confirm").className = destructive ? "primary danger" : "primary";
      modal.returnValue = "";
      modal.addEventListener("close", () => {
        const answer = modal.returnValue === "yes" ? (input ? input.value.trim() : true) : null;
        $("#dialog-fields").replaceChildren();
        resolve(answer);
      }, {once: true});
      modal.showModal();
      (input || $("#cancel")).focus();
    });
  }
  $("#dialog-form").onsubmit = e => { e.preventDefault(); modal.close("yes"); };
  $("#cancel").onclick = () => modal.close();
  function tag(label, cls = "") { return el("span", "pill " + cls, label); }
  function group(...items) { return el("div", "actions", ...items); }
  function block(name, content, action) {
    return el("section", "", el("div", "section-title", el("h2", "", name), action), content);
  }
  function facts(pairs) {
    return el("dl", "", ...pairs.map(([label, value]) => el("div", "", el("dt", "", label), el("dd", "", value))));
  }
  function table(titles, rows, empty, present = row => row, page = null) {
    if (!rows.length) return el("p", "empty", empty);
    const head = el("tr", "", ...titles.map(label => el("th", "", label)));
    const body = el("tbody");
    const sheet = el("div", "sheet", el("table", "", el("thead", "", head), body));
    const row = item => el("tr", "", ...present(item).map((value, i) => {
      const cell = el("td", "", value);
      cell.dataset.label = titles[i];
      return cell;
    }));
    // Keep a large roster or permission store out of the DOM until viewed.
    const total = page?.total ?? rows.length;
    if (total <= tableSize) {
      body.append(...rows.map(row));
      return sheet;
    }
    let start = 0;
    const previous = el("button", "", "Previous"), next = el("button", "", "Next");
    const range = el("span", "muted");
    range.setAttribute("aria-live", "polite");
    function show(offset) {
      start = offset;
      const visible = page ? rows : rows.slice(start, start + tableSize);
      const end = start + visible.length;
      body.replaceChildren(...visible.map(row));
      previous.disabled = !start;
      next.disabled = end >= total;
      range.textContent = number(start + 1) + "–" + number(end) + " of " + number(total);
    }
    const move = page ? page.open : show;
    previous.onclick = () => move(start - tableSize);
    next.onclick = () => move(start + tableSize);
    show(page?.offset || 0);
    return el("div", "stack", group(previous, range, next), sheet);
  }
  function code(value, cls = "") {
    return el("pre", cls, typeof value === "string" ? value : JSON.stringify(value, null, 2));
  }
  // Browsers can block storage. Signing in then lasts until a reload.
  const TOKEN_KEY = "rift.token";
  const stores = ["sessionStorage", "localStorage"];
  function savedToken() {
    for (const name of stores) {
      try {
        const value = window[name].getItem(TOKEN_KEY);
        if (value) return value;
      } catch { /* Try the other one. */ }
    }
    return "";
  }
  function forgetToken() {
    for (const name of stores) try { window[name].removeItem(TOKEN_KEY); } catch { /* Nothing was saved. */ }
  }
  function saveToken(value, keep) {
    forgetToken();
    try { window[stores[keep ? 1 : 0]].setItem(TOKEN_KEY, value); } catch { /* Keep it in memory. */ }
  }
  function clearSession(reason = "") {
    generation++;
    serial++;
    token = ""; grants.clear(); current = ""; dirty = false; activeServer = ""; inFlight = false;
    scoped = apiDisabled = webHook = false;
    editors.reset();
    accessViews.reset();
    playerQuery = ""; metricQuery = ""; backupServer = ""; readLogs = null; remoteOffset = playerOffset = 0;
    followLogs = false; transitioning = false; lastResult = ""; followUntil = 0;
    if (modal.open) modal.close();
    for (const item of [view, $("nav"), failure, notice, $("#operator"), $("#title"), $("#updated")]) item.replaceChildren();
    workspace.hidden = true;
    gate.hidden = false;
    $("#token").value = "";
    $("#login-error").textContent = reason;
    $("#token").focus();
    document.title = "Rift · Operator console";
  }
  async function request(route, method = "GET", data, revision) {
    const stamp = generation;
    const headers = {Authorization: "Bearer " + token};
    if (data !== undefined) headers["Content-Type"] = typeof data === "string" ? "text/plain; charset=utf-8" : "application/octet-stream";
    if (revision) headers["If-Match"] = '"' + revision + '"';
    const response = await fetch("/api/" + route, {
      method, headers, body: data, mode: "same-origin", credentials: "omit",
      cache: "no-store", redirect: "error", signal: AbortSignal.timeout(route.startsWith("files/") ? 125000 :
        route === "command" && data?.startsWith("transfer ") ? 40000 : 20000),
    });
    const type = response.headers.get("Content-Type") || "";
    const binary = response.ok && type.startsWith("application/octet-stream");
    const text = binary ? await response.blob() : await response.text();
    if (stamp !== generation) throw new DOMException("Signed out", "AbortError");
    if (response.status === 401) {
      forgetToken();
      clearSession("Check the web token and sign in again.");
      throw new DOMException("Unauthorized", "AbortError");
    }
    const result = type.includes("application/json") ? JSON.parse(text) : text;
    if (route === "access" && response.status === 404 && result.api === false) {
      return {name: "Extension console", permissions: ["extensions"], api: false, on_http: true};
    }
    if (!response.ok) throw Object.assign(Error(result.error || "Request failed (" + response.status + ")."), {status: response.status});
    return result;
  }
  async function command(line) {
    if (!line.startsWith("transfer ")) return request("command", "POST", line);
    const stamp = generation;
    notice.textContent = "Waiting for the player to enter the destination world…";
    clearTimeout(timer);
    try { return await request("command", "POST", line); }
    catch (e) {
      if (e.status || e.name === "AbortError" || stamp !== generation) throw e;
      throw Error("The transfer outcome is unknown. Check the player’s current server before retrying.");
    } finally { if (stamp === generation) notice.textContent = ""; }
  }
  async function refreshAccess() {
    const access = await request("access");
    grants = new Set(access.permissions);
    webHook = access.on_http === true;
    apiDisabled = access.api === false;
    scoped = Array.isArray(access.groups);
    $("#operator").replaceChildren(access.name, scoped && el("small", "scope",
      access.groups.length ? access.groups.join(", ") : "No groups") || "");
    await navigate(current || location.hash.slice(1));
  }
  async function act(line, confirm) {
    if (confirm && !await ask(confirm[0], confirm[1], confirm[2], null, true)) return;
    const reply = await command(line);
    if (line === "shutdown" || line === "shutdown all") { clearSession("Rift is shutting down."); return; }
    // The supervisor can accept a command before its process changes state.
    // Keep checking through that gap, then return to the idle interval.
    if (["servers", "backups", "cluster"].includes(current)) followUntil = Date.now() + 10000;
    notify(reply.message || (reply.queued ? "Request queued. Check the updated state for completion." : "Request accepted."));
    if (line === "reload") await refreshAccess();
    else await render();
  }
  function readNav() {
    const allowed = pages.filter(([id, , roles]) => enabled(roles) && (id !== "extensions" || webHook) &&
      !(scoped && ["plugins", "directory", "cluster"].includes(id)));
    const links = allowed.map(([id, name,, shape]) => {
      const a = el("a", "", glyph(shape), name);
      a.href = "#" + id;
      a.onclick = e => {
        e.preventDefault();
        setMenu(false);
        if (id !== current) navigate(id);
      };
      return a;
    });
    $("nav").replaceChildren(...links);
    return allowed;
  }
  async function navigate(id, select) {
    if (dirty && !await ask("Discard unsaved changes?", "Leave this page without saving your edits.", "Discard", null, true)) return;
    const allowed = readNav();
    const page = allowed.find(row => row[0] === id) || allowed[0];
    readLogs = null;
    transitioning = false;
    lastResult = "";
    if (!page) {
      current = "";
      $("#title").textContent = "Operator access";
      view.replaceChildren(el("p", "empty", has("http") ?
        "This account can call registered HTTP extensions through the operator API." :
        "This token has no permissions. Ask an administrator to grant access."));
      $("#refresh").hidden = true;
      return;
    }
    if (page[0] === id && select) select();
    dirty = false;
    setMenu(false);
    current = page[0];
    history.replaceState(null, "", "#" + current);
    for (const link of $("nav").children) {
      if (link.hash === location.hash) {
        link.setAttribute("aria-current", "page");
        link.scrollIntoView({block: "nearest", inline: "nearest"});
      } else link.removeAttribute("aria-current");
    }
    $("#title").textContent = page[1];
    document.title = page[1] + " · Rift";
    $("#updated").textContent = "";
    $("#refresh").hidden = false;
    view.replaceChildren(el("p", "muted", "Loading…"));
    $("#content").focus({preventScroll: true});
    window.scrollTo(0, 0);
    await render();
  }
  async function render(quiet = false) {
    if (!token || !current) return;
    const ticket = ++serial;
    inFlight = true;
    $("#refresh").disabled = true;
    if (!quiet) failure.textContent = "";
    try {
      const result = await views[current]();
      if (ticket !== serial || dirty || (quiet && (modal.open || view.contains(document.activeElement)))) return;
      view.replaceChildren(...result);
      failure.textContent = "";
      $("#updated").textContent = "Updated " + new Date().toLocaleTimeString();
    } catch (e) {
      if (ticket === serial) {
        if (!quiet) view.replaceChildren();
        problem(e);
      }
    } finally {
      if (ticket === serial) {
        inFlight = false;
        $("#refresh").disabled = false;
      }
    }
  }

  function backendList(status) {
    const groups = new Set();
    const drain = (name, paused, suffix = "") => button((paused ? "Resume" : "Drain") + suffix, () => act(
      "drain " + name + (paused ? " off" : " on"),
      paused ? null : ["Drain " + name + "?", "New players will go elsewhere. Connected players can stay.", "Drain"]));
    function controls(b) {
      if (!has("drain")) return null;
      if (!b.group) return group(drain(b.name, b.operator_draining));
      const first = !groups.has(b.group);
      groups.add(b.group);
      return group(!b.pool_draining && b.destination !== b.group && drain(b.destination, b.operator_draining),
        first && drain(b.group, b.pool_draining, " group"));
    }
    return table(["Backend", "Address", "State", "Players", ""], status.backends.map(b => [
      el("div", "", b.destination || b.name, b.group && el("small", "", "Group · " + b.group),
        b.service_state && el("small", "", b.service_state),
        ...Object.entries(b.properties || {}).map(([k, v]) => el("small", "", k + " · " + v))),
      el("code", "", b.address),
      el("div", "", b.pool_draining || b.group_draining ? tag("Group draining", "attention") : b.draining ? tag("Draining", "attention") :
        b.healthy === false ? tag("Unhealthy", "attention") : !(b.member_available ?? b.available) ? tag("Unavailable", "attention") :
        !status.health_checks_enabled ? tag("Checks disabled", "idle") : b.healthy == null ? tag("Unknown", "idle") : tag("Available"),
        b.self_draining && el("small", "", "Requested by game")),
      el("span", "", number(b.players) + (b.capacity ? " / " + number(b.capacity) : ""),
        b.queued > 0 && el("small", "", number(b.queued) + " queued")), controls(b),
    ]), "No backends configured.");
  }
  async function overview() {
    const status = await request("status");
    const image = el("img");
    Object.assign(image, {src: "/portal.svg", alt: "", width: 165, height: 201});
    const state = ({
      open: "Proxy online", startup: "Starting up", maintenance: "Maintenance", shutdown: "Shutting down",
      no_backend: "No servers available", player_limit: "Player limit reached", connection_limit: "Connection limit reached",
      permission_sync: "Waiting for permission sync",
      database: "Reconnecting to database",
      cluster_sync: "Waiting for cluster sync",
      cluster_player_limit: "Network player limit reached",
    })[status.admission] || "Logins paused";
    const detail = number(status.backends_available) + " of " + number(status.backends_total) +
      (status.health_checks_enabled ? " backends available" : " backends eligible for routing. Health checks are disabled.");
    const summary = el("div", "summary", el("div", "", el("h2", "", state), el("p", "", detail)), image);
    const listeners = table(["Listener", "Address", "Default route"], status.listeners.map(l => [
      l.name, el("code", "", l.address), scoped ? "Restricted" : l.default_backend || "By hostname",
    ]), "No listener bindings.");
    const metrics = [
      ["Players online", number(status.players_online) + " / " + number(status.max_players)],
      ["Connections", number(status.connections)], ["Traffic relayed", bytes(status.bytes_up + status.bytes_down)],
      ["Uptime", age(status.uptime_seconds)],
    ];
    const sections = [
      summary, facts(metrics), block("Backends", backendList(status)),
      block("Listeners", listeners, tag(status.online_mode ? "Authenticated logins" : "Offline identities", status.online_mode ? "" : "attention")),
    ];
    if (status.routes.length) sections.push(block("Hostname routes", table(["Listener", "Host", "Destination"],
      status.routes.map(r => [r.listener, el("code", "", r.host), r.backend]))));
    const chains = Object.entries(status.fallbacks || {}).map(([source, targets]) => [source, targets.join(" → ")]);
    if (status.initial?.length) chains.unshift(["Initial login", status.initial.join(" → ")]);
    if (status.hubs?.length) chains.push(["Recovery hubs", status.hubs.join(" → ")]);
    if (status.fallback) chains.push(["After configured fallbacks", "Try remaining backends"]);
    if (chains.length) sections.push(block("Fallback routes", table(["From", "Destinations in order"], chains)));
    sections.push(block("Traffic", facts([["Active connections", number(status.active) + " / " + number(status.connection_limit)], ["Server switches", number(status.switches)],
      ["To backends", bytes(status.bytes_up)], ["To players", bytes(status.bytes_down)]])));
    return sections;
  }
  async function players() {
    if (!has("read")) return [
      tool("Message a player", "message", "player message"),
      ...(!scoped ? [tool("Message everyone", "broadcast", "message")] : []),
      tool("Kick a player", "kick", "player reason"),
    ];
    const search = field("Find player", {type: "search", placeholder: "Search by name, UUID or server",
      required: false, maxLength: 36, value: playerQuery});
    const results = el("div");
    const page = (offset, query) => request("players?offset=" + offset + "&limit=" + tableSize +
      (query.trim() ? "&q=" + encodeURIComponent(query.trim()) : ""));
    const data = await page(playerOffset, search.value);
    const local = !playerOffset && !search.value.trim() && !data.next_offset;
    async function move(player) {
      const {backends} = await request("status");
      if (!results.isConnected) return;
      const select = el("select");
      select.setAttribute("aria-label", "Destination");
      const groups = new Set();
      for (const b of backends) {
        if (b.group && b.available && !groups.has(b.group)) {
          select.add(new Option(b.group + " (balance across group)", b.group));
          groups.add(b.group);
        }
        const member = b.destination || b.name;
        if (member !== b.group && b.name !== player.server && (b.member_available ?? b.available)) {
          select.add(new Option(member, member));
        }
      }
      if (!select.length) throw Error("No other servers are available.");
      const destination = await ask("Transfer " + player.name, "Choose a destination. Confirmation can take up to 35 seconds.", "Transfer", select);
      if (destination) await act("transfer #" + player.connection_id + " " + destination);
    }
    async function send(op, player) {
      const kick = op === "kick", target = player ? player.name : "all players";
      const text = await ask((kick ? "Kick " : "Message ") + target, kick ? "Disconnect reason" : "Message",
        kick ? "Kick" : "Send", field(kick ? "Reason" : "Message", {maxLength: 2048}), kick);
      if (text) await act(op + (player ? " #" + player.connection_id : "") + " " + text);
    }
    function list(rows, next) {
      const sheet = table(["Name", "Server", "Protocol", "Joined", ""], rows,
        playerQuery.trim() ? "No players match this search." : "No players are online.", p => [
        el("div", "", p.name, el("small", "", p.uuid)), p.server, String(p.protocol), date(p.since),
        group(has("transfer") && button("Transfer", () => move(p)), has("console") && button("Message", () => send("message", p)),
          has("console") && button("Kick", () => send("kick", p), "danger")),
      ]);
      if (!playerOffset && !next) return results.replaceChildren(sheet);
      function open(offset) { playerOffset = offset; return render(); }
      const back = button("Previous", () => open(Math.max(0, playerOffset - tableSize)));
      const forward = button("Next", () => open(next));
      back.disabled = !playerOffset;
      forward.disabled = !next;
      const range = rows.length ? number(playerOffset + 1) + "–" + number(playerOffset + rows.length) : "End of list";
      results.replaceChildren(el("div", "stack", group(back, el("span", "muted", range), forward), sheet));
    }
    // Keep an entire small roster searchable immediately. On large networks
    // run only one server search at a time and discard obsolete responses.
    let delay, searching = false, change = 0;
    async function lookup() {
      delay = null;
      if (searching || !results.isConnected) return;
      const revision = change;
      searching = true;
      try {
        const found = await page(0, search.value);
        if (revision === change && results.isConnected) list(found.players, found.next_offset);
      } catch (e) {
        if (revision === change && results.isConnected) { results.replaceChildren(); problem(e); }
      } finally {
        searching = false;
        if (revision !== change && !delay) lookup();
      }
    }
    search.oninput = () => {
      playerOffset = 0;
      playerQuery = search.value;
      if (local) {
        const q = search.value.trim().toLowerCase();
        return list(data.players.filter(p => [p.name, p.uuid, p.server].some(s => s.toLowerCase().includes(q))));
      }
      change++;
      clearTimeout(delay);
      failure.textContent = "";
      results.replaceChildren(el("p", "muted", "Searching…"));
      delay = setTimeout(lookup, 200);
    };
    list(data.players, data.next_offset);
    return [el("div", "tools", search, !scoped && has("console") && button("Message everyone", () => send("broadcast"))), results];
  }

  async function metrics() {
    const data = await request("metrics.json");
    const format = new Intl.NumberFormat(undefined, {maximumFractionDigits: 6});
    const gauges = new Map(data.samples.filter(s => !Object.keys(s.labels).length).map(s => [s.metric, s.value]));
    const summaries = facts([
      ["Connections rejected", number(gauges.get("rift_connections_rejected_total"))],
      ["Rate limited", number(gauges.get("rift_rate_limited_total"))],
      ["Authentication failures", number(gauges.get("rift_authentication_failures_total"))],
      ["Backend failures", number(gauges.get("rift_backend_failures_total"))],
    ]);
    const filter = field("Filter metrics", {type: "search", placeholder: "Filter metrics or labels", required: false, value: metricQuery});
    const results = el("div");
    const rows = data.samples.map(s => [s.metric, Object.entries(s.labels).map(([k,v]) => k + "=" + v).join(", "), s.value]);
    function show() {
      metricQuery = filter.value;
      const q = metricQuery.trim().toLowerCase();
      const matches = rows.filter(([key, labels]) => (key + " " + labels).toLowerCase().includes(q));
      results.replaceChildren(table(["Metric", "Labels", "Value"], matches, "No matching metrics.",
        ([key, labels, value]) => [el("code", "", key), el("code", "", labels || "—"), format.format(value)]));
    }
    filter.oninput = show;
    show();
    return [summaries, el("div", "tools", filter, el("span", "muted", "Sampled " + date(data.time))), results];
  }

  function operation(entry) {
    if (!entry.operation || entry.result === "idle") return null;
    const warn = ["refused", "unknown", "cancelled"].includes(entry.result);
    return el("small", warn ? "warning" : "", entry.operation + " · " + entry.result);
  }
  function hostRows(groups, manage) {
    return groups.flatMap(g => (g.hosts || []).map(h => {
      const target = g.name + " " + h.peer;
      const available = manage && h.reachable && h.can_control && !["queued", "sent"].includes(h.result);
      const limits = [];
      if (h.instance_limit) limits.push(number(h.allocated_instances) + " / " + number(h.instance_limit) + " instances");
      if (h.memory_limit_mb) limits.push(number(h.allocated_mb) + " / " + number(h.memory_limit_mb) + " MiB");
      return [
        el("div", "", h.peer, el("small", "", g.name)),
        el("div", "", !h.reachable ? tag("Unreachable", "attention") : h.paused ? tag("Paused", "idle") : tag("Active"),
          operation(h)),
        number(h.active) + " / " + number(h.slots),
        limits.length ? el("div", "", ...limits.map(limit => el("small", "", limit))) : "—",
        available && group(!h.paused && h.can_create && button("Create here", () => act("create " + target)),
          button(h.paused ? "Start here" : "Stop here", () => act("group " + (h.paused ? "start " : "stop ") + target,
            !h.paused && ["Stop " + g.name + " on " + h.peer + "?", "Other hosts will keep serving this group.", "Stop here"]))),
      ];
    }));
  }
  const moving = server => ["stopping", "copying", "committing"].includes(server.move?.phase);
  function moveProgress(move) {
    const bytesMoved = move.copied + move.reused_bytes;
    const message = move.error || move.cleanup_error;
    return el("div", "", el("small", "", move.from + " → " + move.to + " · " + move.phase),
      move.total_bytes > 0 && el("small", "", bytes(bytesMoved) + " / " + bytes(move.total_bytes) +
        " · " + bytes(move.reused_bytes) + " reused"),
      message && el("small", "warning", message));
  }
  async function moveGame(name, peer, owner) {
    if (!peer) {
      peer = await ask("Move " + name, "Enter the destination host" + (owner ? " for the game on " + owner : "") + ".",
        "Continue", field("Destination host", {pattern: "[A-Za-z0-9._\\-]+", maxLength: 64}));
      if (!peer) return;
    }
    const method = el("select");
    method.setAttribute("aria-label", "Source handling");
    method.add(new Option("Copy, then remove the source after success", "copy"));
    method.add(new Option("Copy and keep the original", "--keep-source"));
    method.add(new Option("Use the existing destination files", "--no-copy"));
    const mode = await ask("Move " + name + " to " + peer + "?",
      "Rift stops an empty game before moving its world. Use existing files only after fencing the former host and restoring the complete world at the destination.",
      "Move", method, true);
    if (mode) await act("move " + name + " " + peer + (mode === "copy" ? "" : " " + mode));
  }
  function hostControls(fleet) {
    const hosts = table(["Host", "Scheduling", "Instances", "Memory", "Resources", "Templates", ""], fleet.nodes, "", h => {
      const queued = h.schedule_result === "pending";
      const error = ["refused", "unknown"].includes(h.schedule_result);
      const schedule = (verb, label, detail) => button(label,
        () => act("node " + verb + " " + h.name, detail && [label + " " + h.name + "?", detail, label]));
      return [
        el("div", "", h.name, el("small", "", h.state),
          h.labels?.length > 0 && el("small", "", h.labels.join(" · "))),
        el("div", "", tag(h.drained ? "Drained" : h.schedule, h.schedule === "active" ? "" : "attention"),
          (queued || error) && el("small", error ? "warning" : "", h.schedule_result)),
        number(h.instances) + (h.max_instances ? " / " + number(h.max_instances) : ""),
        el("div", "", number(h.allocated_mb) + (h.memory_mb ? " / " + number(h.memory_mb) : "") + " MiB reserved",
          h.memory_total_mb != null && el("small", "", number(h.memory_total_mb) + " MiB total"),
          h.memory_available_mb != null && el("small", "", number(h.memory_available_mb) + " MiB available"),
          h.memory_headroom_mb != null && el("small", "", number(h.memory_headroom_mb) + " MiB for new games")),
        el("div", "", h.cpus != null && el("small", "", number(h.cpus) + " CPUs" +
          (h.load_per_cpu == null ? "" : " · " + h.load_per_cpu.toFixed(2) + " load per CPU")),
          h.disk_free_mb != null && el("small", "", number(h.disk_free_mb) + " MiB disk free"),
          ...(h.warnings || []).map(w => el("small", "warning", w))),
        el("div", "", ...h.templates.map(t => el("small", "", t.name + " · " + t.cache))),
        h.can_control && !queued && group(
          h.schedule === "active" && schedule("cordon", "Cordon", "New games will be placed on other hosts."),
          h.schedule !== "draining" && schedule("drain", "Drain host", "Pause new placements and drain games on this host."),
          h.schedule !== "active" && schedule("uncordon", "Resume scheduling")),
      ];
    });
    const spread = field("Maximum memory spread (%)", {type: "number", value: 20, min: 0, max: 100});
    const result = el("div", "stack");
    const plan = button("Plan moves", async () => {
      if (!spread.reportValidity()) return;
      const preview = await command("node plan --spread " + spread.valueAsNumber);
      result.replaceChildren(el("p", "muted", "Memory spread " + preview.spread_percent + "% now · " +
        preview.planned_spread_percent + "% after the proposed moves"),
        ...preview.notes.map(note => el("p", "muted", note)),
        table(["Server", "From", "To", "Memory", "Players", ""], preview.moves, "No moves proposed.", move => [
          move.server, move.from, move.to, number(move.memory_mb) + " MiB", move.players,
          !move.players && button("Move", () => moveGame(move.server, move.to, move.from)),
        ]));
    });
    return [block("Host scheduling", el("div", "stack", hosts, el("div", "tools",
      el("label", "", "Maximum memory spread (%)", spread), plan), result),
      fleet.nodes.some(n => n.can_control && n.templates.length) && button("Warm caches", () => act("warm")))];
  }
  function assetStatus(item) {
    return el("div", "", item.job !== "idle" ? tag(item.job) :
      item.synced || item.cached ? tag("Ready") : tag("Not cached", "idle"),
      item.last_error && el("small", "warning", item.last_error));
  }
  function fingerprint(value) {
    if (!value) return "—";
    const text = el("code", "", value.slice(0, 12));
    text.title = value;
    return text;
  }
  function removalWarning(server) {
    if (server.storage === "disposable") return ["Permanently delete " + server.name + "?",
      "Removing this disposable game permanently deletes its world and instance files. This cannot be undone. Stop the game instead to keep its files.",
      "Delete world"];
    if (server.storage === "persistent") return ["Remove " + server.name + "?",
      "This retires the instance from its service group. Its persistent world files stay on disk.", "Remove"];
    if (server.storage === "ephemeral") return ["Remove " + server.name + "?",
      "This retires the instance. Its temporary world is permanently deleted when the process exits.", "Remove"];
    return ["Remove " + server.name + "?", "Check storage on the host first. Removing a disposable game permanently deletes its world and instance files. This cannot be undone.", "Remove"];
  }
  async function installAsset(item, sync) {
    const path = (sync ? "template-sources/" : "templates/") + encodeURIComponent(item.name) + (sync ? "/sync" : "/download");
    const reply = await request(path, "POST", sync ? undefined : JSON.stringify({refresh: item.cached}));
    followUntil = Date.now() + 10000;
    notify(reply.message);
    await render();
  }
  async function servers() {
    const [data, assets, fleet] = await Promise.all([request("servers"), request("templates"),
      has("servers") && !scoped && request("nodes")]);
    const manage = has("servers");
    transitioning = data.servers.some(s => moving(s) || ["starting", "stopping"].includes(s.state) ||
      (s.backup_job && s.backup_job !== "idle")) || data.groups.some(g => g.retiring > 0 ||
        g.hosts?.some(h => ["queued", "sent"].includes(h.result))) ||
      [...assets.sources, ...assets.software].some(item => item.job !== "idle");
    const groups = data.groups.map(g => {
      const canChange = manage && (!g.hosts || g.hosts.every(h => h.can_control && h.reachable));
      const canCreate = manage && (g.hosts ? g.hosts.some(h => h.can_create && h.reachable && !h.paused) :
        g.instances < g.max_instances && g.enabled);
      const unavailable = g.hosts && !g.hosts.some(h => h.reachable);
      return [
        el("div", "", g.name, g.template && el("small", "", "Template · " + g.template),
          g.scaling && el("small", "", "Autoscaling"),
          g.placement && el("small", "", "Placement · " + g.placement)),
        unavailable ? tag("Unreachable", "attention") : g.mode === "dev" ? tag("Development", "attention") :
          g.enabled ? tag("Active") : tag("Paused", "idle"),
        el("div", "", g.instances + " / " + g.max_instances,
          g.retiring > 0 && el("small", "", number(g.retiring) + " retiring")),
        number(g.waiting),
        group(canCreate && button("Create", () => act("create " + g.name)),
          has("config") && button("Edit", () => editors.showDefinition("service_groups", g.name)),
          canChange && button(g.mode === "dev" ? "Go active" : "Development", () => act(
            "group mode " + g.name + (g.mode === "dev" ? " active" : " dev"), g.mode !== "dev" &&
            ["Limit " + g.name + " to developers?", "Automatic scaling will pause. New logins will require developer access.", "Enable"])),
          canChange && button(g.enabled ? "Stop group" : "Start group", () => act("group " + (g.enabled ? "stop " : "start ") + g.name,
            g.enabled && ["Stop " + g.name + "?", "Occupied instances will drain first.", "Stop group"]))),
      ];
    });
    const rows = data.servers.map(server => {
      const name = server.name, running = server.state === "running", stopped = ["stopped", "failed", "sleeping"].includes(server.state);
      const job = server.backup_job && server.backup_job !== "idle";
      const host = data.groups.find(g => g.name === server.group)?.hosts?.find(h => h.peer === server.owner);
      const control = manage && (!server.remote || (server.can_control && host?.reachable !== false)) && !job && !moving(server);
      const canStop = control && running && !server.reservations && !server.players;
      const canStart = control && !host?.paused && (stopped || (server.remote && server.state === "blocked"));
      const controls = group(
        (!server.remote || server.can_control) && enabled("logs console") && button("Console", () => { activeServer = name; return navigate("console"); }),
        has("files") && button("Files", () => editors.showFiles(name)),
        has("backups") && (server.remote || server.storage === "persistent") && button("Backups", () => { backupServer = name; return navigate("backups"); }),
        manage && moving(server) && server.move.phase !== "committing" &&
          button("Cancel move", () => act("move " + name + " --cancel", ["Cancel this move?", "Keep " + name + " at its current host.", "Cancel move"]), "danger"),
        manage && !moving(server) && !server.players && !server.reservations && !job && (server.owner || server.remote) &&
          button("Move", () => moveGame(name, "", server.owner)),
        canStart && button("Start", () => act("start " + name)),
        canStop && button("Restart", () => act("restart " + name, ["Restart " + name + "?", server.storage === "ephemeral"
          ? "Restarting permanently deletes this temporary world and starts a fresh copy." : "Rift will restart this managed process.", "Restart"])),
        canStop && button("Stop", () => stopServer(name, server.storage), "danger"),
        control && server.group && (stopped || server.state === "blocked") && !server.reservations && !server.players &&
          button("Remove", () => act("remove " + name, removalWarning(server)), "danger"),
      );
      return [el("div", "", name, server.group && el("small", "", server.group),
          server.destination && server.destination !== name && el("small", "", "Direct destination · " + server.destination),
          server.storage && el("small", "", ({disposable: "Disposable game", ephemeral: "Temporary world", persistent: "Persistent world"})[server.storage]),
          server.owner && el("small", "", "Host · " + server.owner), server.address && el("small", "", server.address)),
        el("div", "", tag(server.state, running ? "" : stopped ? "idle" : "attention"),
          job && el("small", "", server.backup_job + " in progress"),
          server.pid > 0 && el("small", "", "PID " + server.pid),
          server.keep_running && el("small", "", server.reattached ? "Reattached" : "Keep running"),
          server.move && moveProgress(server.move),
          server.automatic_enabled === false && el("small", "", "Automatic start paused"),
          server.restart_exhausted && el("small", "warning", "Restart limit reached"),
          server.last_error && el("small", "warning", server.last_error)),
        number(server.players) + (server.capacity ? " / " + number(server.capacity) : ""), number(server.reservations), controls];
    });
    const sections = [block("Processes", table(["Server", "State", "Players", "Reservations", ""], rows,
      "No managed servers. Configure managed processes to start and stop them here.")),
      block("Service groups", table(["Group", "State", "Instances", "Waiting", ""], groups, "No service groups configured."))];
    const hosts = hostRows(data.groups, manage);
    if (hosts.length) sections.push(block("Group hosts", table(["Host", "State", "Group slots", "Host allocation", ""], hosts)));
    if (fleet?.nodes?.length) sections.push(...hostControls(fleet));
    if (assets.sources.length) sections.push(block("Git templates",
      table(["Source", "State", "Commit", ""], assets.sources, "", s => [
        s.name, assetStatus(s), fingerprint(s.commit),
        manage && s.job === "idle" && button("Sync", () => installAsset(s, true)),
      ])));
    if (assets.templates.length) sections.push(block("Templates",
      table(["Template", "Service groups", "Software", "Cache", "SHA-256", ""], assets.templates, "", ({name, groups, software: s}) => [
        name, groups.join(", ") || "—",
        s ? el("div", "", s.type === "url" ? "Pinned URL" : s.type + " " + s.version,
          s.resolved_version && el("small", "", s.resolved_version + (s.build ? " · Build " + s.build : ""))) : "Local files",
        s ? el("div", "", assetStatus(s), s.cached && el("small", "", bytes(s.size))) : "—", fingerprint(s?.sha256),
        group(manage && s?.job === "idle" && button(s.cached ? "Refresh" : "Download", () => installAsset(s, false)),
          has("config") && button("Edit", () => editors.showDefinition("templates", name))),
      ])));
    return sections;
  }
  function stopServer(name, storage) {
    return act("stop " + name, ["Stop " + name + "?", storage === "ephemeral" ?
      "Stopping permanently deletes this temporary world. The next run starts a fresh copy." :
      "Automatic starts will pause until explicitly restarted." + (storage ? " World files stay on disk." :
        " If this host uses ephemeral storage, stopping permanently deletes the temporary world."), "Stop"]);
  }
  async function backups() {
    const data = await request("backups");
    if (!data.enabled) return [el("p", "empty", "Set a backup directory in the proxy configuration to enable snapshots.")];
    if (!data.servers.length) return [el("p", "empty", "No persistent managed servers are configured.")];
    const selector = el("select");
    selector.setAttribute("aria-label", "Backup server");
    for (const server of data.servers) selector.add(new Option(server.name, server.name));
    const server = data.servers.find(s => s.name === backupServer) || data.servers[0];
    const name = backupServer = selector.value = server.name;
    selector.onchange = () => { backupServer = selector.value; render(); };
    const process = enabled("read servers") ? (await request("servers")).servers.find(s => s.name === name) : null;
    const job = data.servers.find(s => s.job !== "idle");
    transitioning = !!job || ["starting", "stopping"].includes(process?.state);
    const controls = el("div", "tools", selector);
    if (has("servers") && process && !job) {
      if (process.state === "running" && !process.players && !process.reservations) controls.append(button("Stop server", () => stopServer(name), "danger"));
      if (process.state === "stopped") controls.append(button("Start server", () => act("start " + name)));
    }
    if (server.eligible) controls.append(button("Create backup", () => act("backup " + name,
      ["Back up " + name + "?", "Rift will copy changed files and keep up to " + data.keep + " snapshots of this server.", "Create backup"]), "primary"));
    const sections = [controls];
    if (job) sections.push(el("p", "muted", "Running " + job.job + " for " + job.name + ". Checking progress…"));
    else if (!server.eligible) {
      sections.push(el("p", "muted", "Creating a snapshot requires a stable, initialized persistent server on a connected host."));
    }
    if (process?.players || process?.reservations) sections.push(el("p", "muted", "Backups can run during play. Restoring requires an empty server."));
    if (server.skipped?.length) sections.push(el("p", "warning", "Skipped during the last backup · " + server.skipped.join(", ")));
    if (server.last_error) sections.push(el("p", "warning", server.last_error));
    const cloud = server.s3;
    const s3Only = server.repository === "s3";
    if (s3Only && !cloud?.refreshed) sections.push(el("p", "muted", "The S3 catalog is awaiting a successful refresh."));
    const placement = !scoped && data.placement;
    const canRestore = server.eligible && !process?.players && !process?.reservations;
    const toHost = (snapshot, remote, here = false) => button("Restore on host", async () => {
      const peer = await ask("Recover " + name, "Enter an eligible host. First fence the former owner so two copies of the world cannot run.",
        "Continue", field("Destination host", {pattern: "[A-Za-z0-9._\\-]+", maxLength: 64}));
      if (peer) await act("restore " + name + (remote ? " s3 " : " ") + snapshot.id + (here ? " --from-here" : "") + " --node " + peer,
        ["Restore on " + peer + "?", "Recover from " + (here ? "this controller" : remote ? "S3" : "the destination repository") +
          " and assign the game to " + peer + ".", "Restore"]);
    });
    const restore = (snapshot, remote) => button("Restore", () =>
      act("restore " + name + (remote ? " s3 " : " ") + snapshot.id,
        ["Restore " + name + "?", "Replace the server's current files with the " + (remote ? "S3" : "local") +
          " snapshot from " + date(snapshot.created) + ". Changes since that snapshot may be lost.", "Restore"]), "danger");
    const forget = id => button(id === "all" ? "Forget all" : "Forget", () => act("backups forget " + name + " " + id,
      ["Forget " + (id === "all" ? "all snapshots of " + name : "snapshot " + id) + "?",
        "This deletes stored snapshots and releases unreferenced objects. The live game is unchanged.", "Forget"]), "danger");
    const rows = server.snapshots.map(snapshot => [
      el("div", "", date(snapshot.created), el("small", "", snapshot.live ? snapshot.flushed ? "Live · flushed" : "Live" : "Stopped"),
        snapshot.owner && el("small", "", snapshot.owner)),
      el("code", "", snapshot.id), el("div", "", number(snapshot.files),
        snapshot.skipped > 0 && el("small", "warning", number(snapshot.skipped) + " skipped")),
      el("div", "", bytes(snapshot.bytes), el("small", "", bytes(snapshot.changed_bytes) + " changed · " + number(snapshot.new_objects) + " new objects")),
      group(server.eligible && cloud && !s3Only && button("Upload", () => act("backup " + name + " upload " + snapshot.id,
        ["Upload to S3?", "Rift keeps up to " + data.keep + " remote snapshots for " + name + ".", "Upload"])),
        canRestore && restore(snapshot, s3Only), placement && toHost(snapshot, s3Only), !job && forget(snapshot.id)),
    ]);
    const state = process && tag(process.state, process.state === "running" ? "" : "idle");
    const refresh = () => server.eligible && button("Refresh list", () => act("backup " + name + " refresh"));
    sections.push(block(s3Only ? "S3 snapshots" : cloud ? "Local snapshots" : "Snapshots", table(["Created", "ID", "Files", "Size", ""], rows,
      "No completed backups for this server."), group(state, s3Only && refresh(), !job && server.snapshots.length > 1 && forget("all"))));
    if (placement) {
      const here = el("div", "stack");
      sections.push(block("Controller copies", here, button("List copies", async () => {
        const catalog = await command("backups " + name + " --from-here");
        here.replaceChildren(table(["Created", "ID", "Size", ""], catalog.servers[0]?.snapshots || [], "No controller copies.",
          item => [date(item.created), item.id, bytes(item.bytes), toHost(item, false, true)]));
      })));
    }
    if (cloud && !s3Only) {
      const storage = el("div", "stack");
      if (!cloud.refreshed) storage.append(el("p", "muted", cloud.snapshots.length ?
        "The last refresh failed. These snapshots may have changed." : "Refresh the list to check remote snapshots."));
      if (cloud.refreshed || cloud.snapshots.length) storage.append(table(["Created", "ID", "Archive size", ""],
        cloud.snapshots, "No snapshots found in S3.", snapshot => [
          date(snapshot.created), el("code", "", snapshot.id), bytes(snapshot.archive_bytes),
          cloud.refreshed && group(canRestore && restore(snapshot, true), placement && toHost(snapshot, true)),
        ]));
      sections.push(block("S3 snapshots", storage, refresh()));
    }
    return sections;
  }

  function commandForm(label, hint, execute) {
    const input = field(label, {placeholder: hint});
    const submit = el("button", "primary", "Run");
    const form = el("form", "tools", input, submit);
    form.onsubmit = async e => {
      e.preventDefault();
      if (!input.value.trim() || submit.disabled) return;
      submit.disabled = true;
      failure.textContent = "";
      try { await execute(input.value.trim()); input.value = ""; }
      catch (err) { problem(err); }
      finally { submit.disabled = false; }
    };
    return form;
  }
  async function consoleView() {
    const output = code("", "logs");
    const encoder = new TextEncoder();
    const decoder = new TextDecoder("utf-8", {ignoreBOM: true});
    let reading = false, cursor = null, history = "";
    const clearLog = () => {
      cursor = null;
      history = "";
      output.textContent = "";
    };
    const log = async () => {
      if (reading) return;
      const name = activeServer;
      if (!name || /\s/.test(name)) throw Error("Choose a managed server.");
      reading = true;
      try {
        // Catch up in bounded batches so a busy server cannot hold the view open.
        for (let page = 0; page < 2; page++) {
          const suffix = cursor === null ? "" : "?cursor=" + cursor;
          const response = await request("servers/" + encodeURIComponent(name) + "/logs" + suffix);
          if (name !== activeServer) return;
          const atEnd = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
          if (response.truncated) history = "";
          if (response.text) {
            const bytes = encoder.encode(history + response.text);
            let start = Math.max(0, bytes.length - 128 * 1024);
            while ((bytes[start] & 0xc0) === 0x80) start++;
            history = decoder.decode(bytes.subarray(start));
          }
          if (response.text || response.truncated || cursor === null) {
            output.textContent = history || "No output yet.";
            if (atEnd) output.scrollTop = output.scrollHeight;
          }
          cursor = response.cursor;
          if (!response.has_more) break;
        }
      } finally { reading = false; }
    };
    const tools = el("div", "tools");
    if (enabled("read servers")) {
      const targets = (await request("servers")).servers.filter(s => !s.remote || s.can_control);
      if (!targets.length) return [el("p", "empty", "No managed processes have a console.")];
      const select = el("select");
      select.setAttribute("aria-label", "Managed server");
      for (const server of targets) select.add(new Option(server.remote ? server.name + " · " + server.owner : server.name, server.name));
      if (targets.some(s => s.name === activeServer)) select.value = activeServer;
      activeServer = select.value;
      select.onchange = () => { activeServer = select.value; render(); };
      tools.append(select);
    } else {
      const input = field("Managed server", {placeholder: "Managed server name", value: activeServer});
      input.oninput = () => { activeServer = input.value.trim(); clearLog(); };
      tools.append(input);
    }
    if (has("logs")) {
      const follow = field("Follow logs", {type: "checkbox", checked: followLogs, required: false});
      follow.onchange = () => { followLogs = follow.checked; if (followLogs && readLogs) readLogs(); };
      tools.append(button("Read logs", log), el("label", "follow", follow, "Follow logs"));
      if (activeServer) {
        try { await log(); } catch (e) { output.textContent = e.message; }
      }
      readLogs = () => {
        if (view.contains(output) && activeServer) log().catch(problem);
      };
      requestAnimationFrame(() => { output.scrollTop = output.scrollHeight; });
    }
    const sections = [tools];
    if (has("logs")) sections.push(output);
    if (has("console")) sections.push(commandForm("Console command", "Send one command to the server", async line => {
      if (!activeServer || /\s/.test(activeServer)) throw Error("Choose a managed server.");
      if (encoder.encode(line).length > 4096) throw Error("Console commands are limited to 4096 UTF-8 bytes.");
      const reply = await command("console " + activeServer + " " + line);
      notify(reply.message);
      if (readLogs) setTimeout(readLogs, 400);
    }));
    return sections;
  }
  async function plugins() {
    const execute = has("execute") && tool("Plugin command", "plugins run", "Command and arguments");
    if (!enabled("read plugins")) {
      if (!has("logs")) return [execute];
      const output = code("");
      const form = commandForm("Plugin name", "Plugin name", async name => {
        const log = await command("plugins logs " + name.trim());
        output.textContent = log.lines.join("\n") || "No output from this worker.";
      });
      return [execute, block("Plugin logs", el("div", "stack", form, output))].filter(Boolean);
    }
    const data = await request("plugins");
    const consoleNames = new Set(data.console_commands);
    const scripts = data.plugins.filter(name => !data.components.some(c => c.name === name));
    const detail = el("div", "stack plugin-inspector");
    const inspect = async (c, log) => {
      const state = await command("plugins " + (log ? "logs" : "status") + " " + c.name);
      if (!detail.isConnected) return;
      const close = button("Close", () => detail.replaceChildren());
      const panel = log ? code(state.lines.join("\n") || "No output from this worker.") :
        el("div", "stack", facts([["Engine", state.engine], ["Restarts", state.restarts],
          ["Pending jobs", state.jobs_pending], ["Hot reload", state.hot_reload ? "Yes" : "No"]]),
          code({hooks: state.hooks, commands: state.commands, capabilities: state.capabilities}));
      detail.replaceChildren(block(c.name + (log ? " · Log tail" : " · Worker details"), panel, group(
        button("Refresh", () => inspect(c, log)), close)));
      detail.scrollIntoView({block: "nearest"});
    };
    const workers = data.components.map(c => [
      el("div", "", c.name, el("small", "", (c.engine === "luajit" ? "LuaJIT" : "Wasm") + (c.version ? " · " + c.version : ""))),
      el("div", "", tag(c.status || (c.running ? "Running" : "Stopped"), c.running ? "" : "attention"),
        c.retry_ms > 0 && el("small", "", "Retry in " + number(c.retry_ms) + " ms"),
        c.cluster_warning && el("small", "warning", "This plugin has not declared cluster support."),
        c.last_error && el("small", "warning", c.last_error)), number(c.callbacks), number(c.failures),
      group(button("Details", () => inspect(c, false)), enabled("logs plugins") && button("Logs", () => inspect(c, true)),
        has("plugins") && button("Restart", () => act("plugins restart " + c.name, [
        "Restart " + c.name + "?", "The worker may reject requests while it restarts. Other plugins will keep running.", "Restart",
      ]))),
    ]);
    return [
      facts([["Configured plugins", data.plugins.length], ["Timers", number(data.timers)], ["Callbacks", number(data.callbacks)], ["Failures", number(data.failures)]]),
      execute,
      block("Persistent plugins", table(["Plugin", "State", "Callbacks", "Failures", ""], workers, "No persistent plugins configured.")), detail,
      block("Lua plugins", table(["Name"], scripts.map(name => [name]), "No Lua plugins loaded.")),
      block("Commands", table(["Command", "Operator access"], data.commands.map(cmd =>
        [el("code", "", cmd), consoleNames.has(cmd) ? "Console enabled" : "Player only"]), "No commands registered.")),
      block("HTTP extensions", table(["Route"], data.http.map(id =>
        [el("code", "", "/api/plugins/" + id + "/")]), "No HTTP extensions registered.")),
    ].filter(Boolean);
  }
  async function extensions() {
    const method = field("HTTP method", {value: "GET", maxLength: 32, placeholder: "GET"});
    const path = field("Extension path", {value: "/ext/", maxLength: 4096, placeholder: "/ext/status"});
    const body = el("textarea", "mono");
    body.rows = 7;
    body.setAttribute("aria-label", "Request body");
    body.spellcheck = false;
    const output = el("div", "stack extension-reply");
    output.setAttribute("aria-live", "polite");
    const run = button("Send request", async () => {
      const verb = method.value.trim().toUpperCase();
      const raw = path.value.trim();
      const url = new URL(raw, location.origin);
      if (!/^\/ext(?:[/?]|$)/.test(raw) || !/^\/ext(?:\/|$)/.test(url.pathname) ||
          url.origin !== location.origin || url.hash) throw Error("Enter an /ext path on this web server.");
      if (!/^[A-Z][A-Z0-9._-]*$/.test(verb)) throw Error("Enter an HTTP method.");
      const read = verb === "GET" || verb === "HEAD";
      if (read && body.value) throw Error("Clear the request body to use GET or HEAD.");
      if (new TextEncoder().encode(body.value).length > 262144) throw Error("The request body exceeds 256 KiB.");
      const stamp = generation;
      const response = await fetch(url.pathname + url.search, {
        method: verb, headers: {Authorization: "Bearer " + token}, body: read ? undefined : body.value,
        credentials: "omit", mode: "same-origin", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(20000),
      });
      const reply = await response.text();
      if (stamp !== generation || !output.isConnected) return;
      if (apiDisabled && response.status === 401) { forgetToken(); clearSession("Check the web token and try again."); return; }
      // Never execute a handler's HTML or parse its response as markup.
      output.replaceChildren(group(tag(String(response.status), response.ok ? "" : "attention"),
        el("span", "mono", response.headers.get("Content-Type") || "No content type")), code(reply || "No response body."));
    }, "primary");
    return [apiDisabled && el("p", "muted", "The operator API is off. Rift will check your token when you send a request."),
      block("Web extension", el("div", "stack extension-console",
        el("div", "request-line", el("label", "editor-label", "Method", method),
          el("label", "editor-label", "Path and query", path)),
        el("label", "editor-label", "Request body · 256 KiB maximum", body), group(run))), output].filter(Boolean);
  }
  function tool(label, prefix, hint) {
    const refresh = ["perms", "bus", "cluster", "plugins run"].includes(prefix);
    const output = code(refresh ? lastResult : "");
    output.hidden = !output.textContent;
    const run = commandForm(label, hint, async line => {
      if (prefix === "kick" && !await ask("Kick a player?", "Rift will disconnect the specified player.", "Kick", null, true)) return;
      if (prefix === "broadcast" && !await ask("Message everyone?", "All connected players will receive this message.", "Send")) return;
      const result = await command(prefix + " " + line);
      if (!view.contains(output)) return;
      output.textContent = result.message || JSON.stringify(result, null, 2);
      output.hidden = false;
      if (refresh) { lastResult = output.textContent; await render(); }
    });
    return block(label, el("div", "stack", run, output));
  }
  function bulkEditor() {
    const form = el("form", "stack definition-form");
    const choose = (label, choices) => {
      const input = el("select");
      input.setAttribute("aria-label", label);
      for (const [value, title] of choices) input.add(new Option(title, value));
      return input;
    };
    const operation = choose("Edit type", [["permission", "Grant or deny a permission"], ["inherit", "Add a parent group"],
      ["unset", "Remove a permission"], ["create", "Create a group"], ["bulk", "Bulk edit"], ["typed", "Typed change"]]);
    const scope = choose("Subject type", [["user", "User"], ["group", "Group"]]);
    const subject = field("Subject", {maxLength: 64, placeholder: "Name or UUID"});
    const key = field("Permission or group", {placeholder: "game.build"});
    const allow = choose("Decision", [["allow", "Allow"], ["deny", "Deny"]]);
    const contexts = field("Contexts", {placeholder: '{"server":"lobby"}', required: false});
    const reason = field("Reason", {maxLength: 256, required: false, placeholder: "Optional audit note"});
    const body = el("textarea", "mono");
    body.rows = 7;
    body.setAttribute("aria-label", "Edit JSON");
    body.spellcheck = false;
    const fields = el("div", "definition-grid");
    const output = el("div", "stack");
    const label = (title, input) => el("label", "editor-label", title, input);
    let version = 0;
    const invalidate = () => { version++; output.replaceChildren(); };
    const mode = () => {
      invalidate();
      const op = operation.value;
      const active = [label("Edit type", operation), label("Reason", reason)];
      if (op === "bulk" || op === "typed") {
        body.value = JSON.stringify(op === "bulk" ? {filter: {subjects: "users", kind: "permission", source: "store",
          key_like: "example.%"}, patch: {value: false}} : {op: "create_group", name: "builders"}, null, 2);
        active.push(el("label", "editor-label wide", op === "bulk" ? "Filter and patch · JSON" : "Change · JSON", body));
      } else {
        if (op !== "create") active.push(label("Subject type", scope));
        active.push(label(op === "create" ? "Group name" : "Subject", subject));
        if (op !== "create") {
          active.push(label(op === "inherit" ? "Parent group" : "Permission", key), label("Contexts · JSON", contexts));
          if (op === "permission") active.push(label("Decision", allow));
        }
      }
      fields.replaceChildren(...active);
    };
    operation.onchange = mode;
    form.oninput = invalidate;
    form.onchange = invalidate;
    form.onsubmit = e => e.preventDefault();
    mode();
    function edit() {
      const op = operation.value;
      if (op === "bulk") {
        const selection = JSON.parse(body.value);
        if (!selection?.filter || !selection.patch || Object.keys(selection).some(k => k !== "filter" && k !== "patch")) {
          throw Error("Enter an object with a filter and a patch.");
        }
        return selection;
      }
      if (op === "typed") return {change: JSON.parse(body.value)};
      const who = subject.value.trim();
      if (op === "create") return {change: {op: "create_group", name: who}};
      const target = {[scope.value]: who};
      const conditions = contexts.value.trim() ? {contexts: JSON.parse(contexts.value)} : {};
      const name = key.value.trim();
      if (op === "unset") return {change: {op: "unset_node", subject: target, kind: "permission", key: name, ...conditions}};
      const node = op === "inherit" ? {kind: "inherit", group: name, value: true} :
        {kind: "permission", key: name, value: allow.value === "allow"};
      return {change: {op: "set_node", subject: target, node: {...node, ...conditions}}};
    }
    const preview = button("Preview changes", async () => {
      if (!form.reportValidity()) return;
      invalidate();
      const seen = version;
      const route = "perms/" + (operation.value === "bulk" ? "bulk" : "apply");
      const payload = {...edit(), reason: reason.value.trim() || undefined};
      const result = await request(route, "POST", JSON.stringify({...payload, dry_run: true}));
      if (seen !== version || !form.isConnected) return;
      const apply = button("Apply changes", async () => {
        if (!await ask("Apply permission changes?", "Apply " + number(result.count) + " operations from revision " +
          result.revision + ".", "Apply", null, true) || !form.isConnected || seen !== version) return;
        const saved = await request(route, "POST", JSON.stringify({...payload, if_revision: result.revision}));
        if (!form.isConnected) return;
        notify(saved.queued ? "Waiting for a cluster majority." : "Permissions updated.");
        await render();
      }, "primary");
      apply.disabled = !result.count;
      output.replaceChildren(el("div", "revision", el("p", "muted", number(result.count) + " proposed changes · revision " +
        number(result.revision)), apply), table(["Subject", "Before", "After"], result.ops || [], "No changes match.",
        op => [JSON.stringify(op.subject || op.name || op.op), code(op.before ?? "—"), code(op.after ?? "—")]));
      if (result.ops_truncated) output.append(el("p", "warning", "Showing a partial list. The total above includes every proposed change."));
    });
    form.append(fields, group(preview), output);
    return block("Edit permissions", form);
  }
  async function permissions() {
    const data = await request("perms");
    const [nodes, registry] = data.ready ? await Promise.all([request("perms/backends"), request("perms/registered")]) :
      [{backends: []}, {registered: []}];
    const editable = has("config") && data.ready;
    const destinations = table(["Server", "Restricted", "Permission", "Groups", "Allow", "Deny"],
      Object.entries(data.access), "No destination rules configured.", ([name, rule]) => [
        name, rule.restricted ? "Yes" : "No", rule.permission || "—", rule.groups.join(", ") || "—",
        rule.allow.join(", ") || "—", rule.deny.join(", ") || "—",
      ]);
    const summary = facts([["Store", data.replicated ? "Replicated" : "Local"], ["Revision", number(data.revision)],
      ["Groups", number(Object.keys(data.groups).length)], ["Users", number(Object.keys(data.users).length)]]);
    return [summary, !data.ready && el("p", "warning", "Permission synchronization is pending. These records may be stale."),
      ...accessViews.panels(data, registry),
      editable && bulkEditor(),
      editable && tool("Permission command", "perms", "listgroups"),
      block("Destination rules", destinations),
      block("Connected backends", table(["Principal", "Client", "Revision", "Last seen", "Requests"], nodes.backends,
        "No backends have announced a permission client.", b => [el("div", "", b.principal, el("small", "", b.server)),
          b.client_version || "—", tag(number(b.revision), b.stale ? "attention" : ""),
          b.last_seen ? date(b.last_seen) : "—", number(b.requests)]),
        editable && button("Force sync", async () => {
          if (!await ask("Refresh permission clients?", "Request a fresh snapshot from every connected backend.", "Force sync")) return;
          await request("perms/sync", "POST", "{}");
          notify("Permission refresh requested.");
          await render();
        })),
    ].filter(Boolean);
  }
  async function bus() {
    const [data, subscriptions, streams] = await Promise.all([request("bus"), command("bus subscriptions"), command("bus streams")]);
    return [facts([["Connections", number(data.connections)], ["Subscriptions", number(data.subscriptions)],
      ["Published", number(data.published)], ["Delivered", number(data.delivered)]]),
      tool("Message bus command", "bus", "publish subject payload"),
      block("Subscriptions", table(["Subject", "Scope", "Source", "Queue", "Pending"], subscriptions, "No active subscriptions.",
        s => [s.subject, s.scope, s.source, s.queue || "—", number(s.queued)])),
      block("Streams", table(["Name", "Storage", "Messages", "Size", "Consumers", "Pending"], streams, "No retained streams.",
        s => [el("div", "", s.name, s.unavailable && el("small", "warning", "Unavailable")),
          s.replicated ? "Replicated" : s.persistent ? "Local file" : "Memory", number(s.messages), bytes(s.bytes), number(s.consumers), number(s.pending)])),
      block("Delivery", facts([["Queued", number(data.queued)], ["In flight", bytes(data.inflight_bytes)],
        ["Slow consumers", number(data.slow_consumers)], ["Dropped", number(data.dropped)]]))];
  }
  function deployment(c, local) {
    const changed = local && c.revision && local !== c.revision;
    const label = c.pending_restart ? "Restart required" : c.conflict || changed ? "Local changes" : c.failed ? "Installation failed" :
      c.ready ? "Up to date" : c.index ? "Installing" : "Awaiting first revision";
    const content = el("div", "stack", facts([
      ["Committed revision", fingerprint(c.revision)], ["Log index", number(c.index)],
      ["Loaded revision", fingerprint(c.local)], ["Installed index", number(c.installed)],
    ]));
    if (local) {
      content.append(el("p", "muted", "Saves and rollbacks publish one Lua source to the cluster. Each peer keeps its own revision history."));
      if (c.revision && (changed || c.conflict || c.failed)) {
        const adopt = button("Adopt revision", async () => {
          if (!await ask("Adopt the cluster revision?", "Replace this peer’s file and any unsaved edits with " +
              c.revision.slice(0, 12) + ". Rift will archive the previous file.", "Adopt", null, true)) return;
          await command("config adopt " + c.revision);
          dirty = false;
          notify("Adoption queued. Refresh to check the installed revision.");
          await render();
        }, "danger");
        content.append(group(adopt));
      }
    }
    return block("Shared configuration", content, tag(label, c.ready && !changed ? "" : "attention"));
  }
  async function cluster() {
    const data = await request("cluster");
    if (!data.enabled) return [el("p", "empty", "Clustering is disabled on this proxy.")];
    const state = data.state;
    const total = data.remote_players;
    const offset = Math.min(remoteOffset, Math.floor(Math.max(0, total - 1) / tableSize) * tableSize);
    const remote = total && has("cluster") ? await command(`cluster players ${offset} ${tableSize}`) : [];
    remoteOffset = offset;
    const sections = [facts([["This peer", data.peer], ["Role", data.role], ["Players", number(data.players)],
      ["Leader", state.leader || "—"]])];
    if (state.enabled && !has("cluster")) {
      sections.push(block("Consensus", facts([["Quorum", state.ready ? "Ready" : "Waiting"],
        ["Term", number(state.term)], ["Applied", number(state.applied)]])));
    }
    if (state.enabled && has("cluster")) {
      const writable = state.ready && !state.changing && !data.witness;
      const roster = await command("cluster members");
      const hasSlot = roster.members.length < roster.slots;
      const sameName = (state.features & 4) !== 0;
      const voters = state.voters.length;
      const change = (verb, p, title, detail) => button(title, () => act("cluster " + verb + " " + p.name,
        [title + " " + p.name + "?", detail, title]), verb === "remove" ? "danger" : "");
      const demote = p => button("Demote", async () => {
        const line = "cluster demote " + p.name;
        if (voters > 3) return act(line, ["Demote " + p.name + "?", "This leaves " + (voters - 1) +
          " voters. Check that the new majority will remain available.", "Demote"]);
        const answer = await ask("Demote " + p.name + " with --force?", "This leaves fewer than three voters. " +
          "Losing one more voter will stop quorum decisions. Promote a learner first, or type the peer name to accept the risk.",
          "Force demotion", field("Peer name", {maxLength: 64}), true);
        if (answer === null) return;
        if (answer !== p.name) throw Error("The peer name did not match. The voter is unchanged.");
        await act(line + " --force");
      }, voters <= 3 ? "danger" : "");
      const replace = p => button("Replace", async () => {
        const name = await ask("Replace " + p.name + "?", "Fence the old machine first so it can never reconnect. " +
          "The replacement keeps " + p.address + " and gets a new identity." +
          (sameName ? " Keep the name or enter a new one." : " Enter a different name until all peers support name reuse."),
          "Continue", field("Replacement name", {value: sameName ? p.name : "", maxLength: 64}));
        if (name === null) return;
        if (!/^[\w.-]{1,64}$/.test(name) || name === p.name && !sameName) throw Error("Enter a valid replacement name.");
        await act("cluster replace " + p.name + " " + name + " --fenced", ["Confirm fencing",
          "Permanently retire ID " + p.id + " and allocate a new learner named " + name +
          ". Confirm only if the previous machine is fenced.", "Fenced, replace"]);
      }, "danger");
      const add = button("Add learner", async () => {
        const input = field("Name and address", {placeholder: "bravo 10.0.0.12:7444", maxLength: 345});
        const peer = await ask("Add a learner", "Enter a new peer name and address. Append --witness to reserve a witness slot.",
          "Add learner", input);
        if (!peer) return;
        if (!/^\S+\s+\S+:\d+(?:\s+--witness)?$/.test(peer)) throw Error("Enter a name and a host with a port.");
        await act("cluster add " + peer.replace(/\s+/g, " "));
      });
      const changes = p => {
        if (!writable || p.name === state.leader || p.role === "joining") return null;
        const caughtUp = p.connected && p.lag === 0;
        return group(
          caughtUp && p.voter && !p.witness && change("transfer-leader", p, "Elect", "Ask this serving voter to take leadership."),
          caughtUp && !p.voter && change("promote", p, "Promote", "Grant this learner a vote. Check the new majority before proceeding."),
          p.voter && demote(p),
          !p.voter && !p.inbound && !p.outbound && !p.connected && hasSlot && replace(p),
          !p.voter && p.connected && !p.players && change("remove", p, "Remove", "Retire this learner. Its identity and slot cannot be reused."),
        );
      };
      const summary = facts([["Quorum", state.ready ? "Ready" : "Waiting"], ["Term", number(state.term)],
        ["Applied", number(state.applied)], ["Slots used", roster.members.length + " / " + roster.slots]]);
      const members = table(["Member", "Role", "State", "Lag", ""], roster.members, "No members.", p => {
        const self = p.id === data.id;
        const link = self ? data : data.peers.find(peer => peer.id === p.id);
        const retired = p.role === "removed";
        return [
          el("div", "", p.name, el("small", "", "ID " + p.id + " · " + p.address), p.release && el("small", "", p.release)),
          el("div", "", p.witness && !p.voter && !retired ? "witness learner" : p.role,
            !retired && p.name === state.leader && el("small", "", "Leader")),
          retired ? tag("Retired", "idle") : self ? tag("This peer") :
            link?.connected ? tag("Connected") : tag("Disconnected", "attention"),
          p.lag === undefined ? "—" : number(p.lag),
          !self && link && !retired && changes({...p, ...link}),
        ];
      });
      sections.push(block("Consensus", summary, state.changing && tag("Changing voters", "attention")),
        block("Membership", members, writable && hasSlot && add));
    }
    if (state.enabled && (state.features & 8)) {
      transitioning = state.checking;
      const stateLabel = state.diverged_at ? tag("Diverged at " + number(state.diverged_at), "attention") :
        state.checking ? tag("Checking", "idle") : state.verified_index ? tag("Verified") : tag("Awaiting first check", "idle");
      const verify = has("cluster") && state.leader === data.peer && state.ready && !state.changing && !state.checking &&
        !state.diverged_at && button("Verify replicas", () => act("cluster verify"));
      sections.push(block("Replica verification", facts([["This peer", stateLabel],
        ["Last verified index", state.verified_index ? number(state.verified_index) : "—"], ["Repairs", number(state.repairs)]]), verify));
    }
    if (data.configuration?.enabled) sections.push(deployment(data.configuration));
    sections.push(block("Peer traffic", table(["Peer", "Status", "Players", "Received", "Sent", "Lost"], data.peers, "No peers configured.",
      p => [p.name, p.connected ? tag("Connected") : tag("Disconnected", "attention"), number(p.players),
        number(p.received), number(p.sent), number(p.lost)])));
    if (data.services.length) sections.push(block("Managed services",
      table(["Server", "Host", "State", "Players", "Reservations", "Last operation"], data.services, "", s => [
        el("div", "", s.name, s.group && el("small", "", s.group)), s.owner, s.status,
        number(s.owner_players ?? s.players), number(s.owner_reservations ?? s.reservations), operation(s) || "—",
      ])));
    if (has("cluster")) sections.push(block("Remote players", table(["Name", "Peer", "Server", "UUID"], remote, "No remote players.",
      p => [p.name, p.peer, p.server, el("code", "", p.uuid)], {
        offset, total, open: start => { remoteOffset = start; return render(); },
      })), tool("Cluster command", "cluster", "state"));
    return sections;
  }
  async function directory() {
    const query = field("Find a remembered player", {type: "search", placeholder: "Name prefix or UUID", required: false, maxLength: 36});
    const results = el("div");
    let ticket = 0;
    async function search() {
      const id = ++ticket, value = query.value.trim();
      if (value && !/^[a-zA-Z0-9_-]+$/.test(value)) throw Error("Use a name prefix or UUID.");
      const exact = /^[\da-f]{8}-?(?:[\da-f]{4}-?){3}[\da-f]{12}$/i.test(value);
      const data = !value ? await request("directory") : await command("directory " + (exact ? value : "search " + value + " 100"));
      if (id !== ticket) return;
      results.replaceChildren(table(["Name", "Last server", "Last address", "Last seen", "Language", ""],
        data.players || [data.player], "No remembered players match.", p => [
          el("div", "", p.name, el("small", "", p.uuid)), p.last_server || "—", p.last_ip || "—",
          el("div", "", p.online ? tag("Online") : date(p.last_seen), el("small", "", "First seen " + date(p.first_seen))),
          p.language || "Client default",
          has("console") && button("Set language", async () => {
            const locale = await ask("Language for " + p.name, "Use a locale such as de_de, or default to use the client setting.",
              "Save", field("Language", {maxLength: 32, value: p.language || "default", pattern: "[a-zA-Z0-9_\\-]+"}));
            if (!locale) return;
            const result = await command("language " + p.uuid + " " + locale);
            notify(result.message);
            await search();
          }),
        ]));
    }
    const form = el("form", "tools", query, el("button", "primary", "Search"));
    form.onsubmit = e => { e.preventDefault(); search().catch(problem); };
    await search();
    return [form, results];
  }
  async function audit() {
    const {events, unrecorded_denials: omitted} = await request("audit");
    const rows = table(["Time", "Operator", "Action", "Target", "Result"], events.reverse().map(e => [
      date(e.time), e.actor, e.action.replaceAll("_", " "), e.target || "—",
      e.status < 300 ? tag("Accepted") : tag("Rejected · " + e.status, "attention"),
    ]), "No recent operator actions.");
    if (!omitted) return [rows];
    const count = number(omitted) + (omitted === 1 ? " additional failed sign-in" : " additional failed sign-ins");
    return [el("p", "muted", count + " omitted on this peer since startup. Rift records one per minute."), rows];
  }
  async function operations() {
    const panels = [];
    const status = has("read") && enabled("maintenance drain") ? await request("status") : null;
    if (has("maintenance")) {
      const enable = button("Enable", () => act("maintenance on", ["Enable maintenance?", "Players already online can stay. New logins will pause.", "Enable"]));
      const disable = button("Disable", () => act("maintenance off"));
      const state = status && (status.maintenance ? tag("Enabled", "attention") : tag("Disabled", "idle"));
      if (status) { enable.disabled = status.maintenance; disable.disabled = !status.maintenance; }
      panels.push(block("Maintenance", group(enable, disable), state));
    }
    if (has("drain") && status) panels.push(block("Backend access", backendList(status)));
    if (has("drain") && !has("read")) panels.push(tool("Drain a backend", "drain", "server on"));
    if (has("transfer")) panels.push(tool("Transfer a player", "transfer", "player server"));
    if (has("reload")) panels.push(block("Configuration", group(button("Reload from disk", () => act("reload")))));
    if (has("shutdown")) panels.push(block("Proxy process", group(button("Shut down Rift", () => act("shutdown",
      ["Shut down Rift?", "New connections will stop and existing sessions will drain. Start Rift on the host to bring it back.", "Shut down"]), "danger"),
      button("Shut down all", () => act("shutdown all", ["Stop Rift and its managed games?",
        "The proxy will also stop local games configured to keep running across proxy restarts.", "Shut down all"]), "danger"))));
    return panels;
  }
  function historyNotice(history) {
    return history.durable === false ? [el("p", "warning",
      "Revision history is in memory. Restarting Rift will clear it. Set records_directory to keep revisions on disk.")] : [];
  }
  async function configuration() {
    if (!has("config")) {
      const history = await request("history");
      return [...historyNotice(history), block("Revision history", table(["Revision", "Archived", "Size"], history.revisions,
        "No previous deployments.", item => [el("code", "", item.revision), date(item.time), bytes(item.bytes)]))];
    }
    const [active, history] = await Promise.all([request("config"), request("history")]);
    const shared = active.cluster?.enabled;
    const changedFile = Boolean(active.disk_revision);
    const missingFile = active.disk_revision === null;
    const expected = active.disk_revision || active.revision;
    const editor = el("textarea");
    Object.assign(editor, {spellcheck: false, value: active.source, wrap: "off", autocapitalize: "off"});
    editor.setAttribute("aria-label", "Lua source");
    const version = el("span", "mono", active.revision.slice(0, 12));
    version.title = active.revision;
    const label = shared ? "Editing the source on disk." : "Editing the running configuration.";
    const result = el("p", "muted", label);
    const preview = el("div", "stack");
    const validate = button("Validate", async () => {
      const source = editor.value;
      await request("config/validate", "POST", source);
      if (editor.value === source) result.textContent = "Validation passed. The running proxy is unchanged.";
    });
    const submit = shared ? "Publish to cluster" : "Save and reload";
    const save = button(submit, async () => {
      const detail = shared ? "Rift will validate on connected serving peers and commit the source for every member." :
        changedFile ? "Saving will replace the different file on disk. Keep a copy of any host edits you need first." :
        "Rift will validate the source, retain the previous version and reload.";
      if (!await ask("Apply this configuration?", detail, submit)) return;
      editor.readOnly = true;
      try {
        const saved = await request("config", "PUT", editor.value, expected);
        dirty = false;
        notify(saved.pending_restart ? saved.message : shared ? "Configuration committed and applied locally." : "Configuration saved and reloaded.");
        await refreshAccess();
      } finally { editor.readOnly = false; }
    }, "primary");
    save.disabled = !changedFile;
    const original = editor.value;
    editor.oninput = () => {
      dirty = editor.value !== original;
      save.disabled = missingFile || (!dirty && !changedFile);
      result.textContent = dirty ? "Unsaved changes" : label;
    };
    const rows = history.revisions.map(item => {
      const id = item.revision, short = id.slice(0, 12);
      const review = button("View", async () => {
        const archive = await request("history/" + id);
        preview.replaceChildren(block("Revision " + short, code(archive.source),
          button("Close", () => preview.replaceChildren())));
        preview.scrollIntoView({block: "nearest"});
      });
      const restore = button("Restore", async () => {
        if (!await ask("Restore " + short + "?", shared ?
          "Publish this revision to every peer and discard unsaved edits." :
          changedFile ? "Replace the different file on disk and discard unsaved editor changes. Keep a copy of any host edits you need first." :
          "Replace the current configuration and any unsaved edits with this version.", "Restore", null, true)) return;
        const saved = await request("config/rollback", "POST", id, expected);
        dirty = false;
        notify(saved.pending_restart ? saved.message : "Revision restored.");
        await refreshAccess();
      }, "danger");
      return [el("code", "", short), date(item.time), bytes(item.bytes), id === active.revision ? "Current" : group(review, has("deploy") && !missingFile && restore)];
    });
    return [
      ...(shared ? [deployment(active.cluster, active.revision)] : []),
      ...historyNotice(history),
      ...(changedFile ? [el("p", "warning", "The file on disk differs from the running configuration shown here. Saving or restoring will replace it.")] : []),
      ...(missingFile ? [el("p", "warning", "Rift cannot read the file on disk. Restore file access and refresh before saving.")] : []),
      el("section", "stack", el("div", "revision", el("h2", "", "Lua source"), version), editor,
        el("div", "revision", result, group(validate, save))),
      block("Revision history", table(["Revision", "Archived", "Size", ""], rows, "Saving a change will retain the previous version here.")),
      preview,
    ];
  }

  const accessViews = window.createRiftAccess({el, block, table, field, button, group, code, tag, facts,
    request, render, has, notify, ask, date, number, problem});
  delete window.createRiftAccess;
  const editors = window.createRiftEditors({el, glyph, button, field, ask, group, block, table, bytes, notify, problem,
    fingerprint, request, navigate, render, refreshAccess, has,
    mark: value => { dirty = value; }, edited: () => dirty, ticket: () => serial});
  delete window.createRiftEditors;
  const views = {overview, players, directory, metrics, servers, backups, files: editors.files, definitions: editors.definitions,
    console: consoleView, plugins, extensions, perms: permissions,
    bus, cluster, config: configuration, audit, actions: operations};
  $("#host").textContent = location.host;
  async function signIn(value, keep) {
    const submit = $("#login button");
    if (submit.disabled || !value) return;
    submit.disabled = true;
    token = value;
    $("#token").value = "";
    $("#login-error").textContent = "";
    try {
      await refreshAccess();
      if (!token) return;
      if (keep !== undefined) saveToken(value, keep);
      gate.hidden = true;
      workspace.hidden = false;
      $("#content").focus({preventScroll: true});
    } catch (e) {
      // A restarting proxy says nothing about the token, so keep a saved one.
      if (e.name !== "AbortError") clearSession(savedToken() ?
        "Could not reach the operator API. Reload this page to try again with your saved token." :
        "Could not reach the operator API. Check the proxy and try again.");
    } finally { submit.disabled = false; }
  }
  $("#login").onsubmit = e => {
    e.preventDefault();
    return signIn($("#token").value, $("#keep").checked);
  };
  function resume() {
    const value = savedToken();
    if (!value) return;
    gate.hidden = true; // Avoid showing the form while the token is checked.
    return signIn(value);
  }
  $("#leave").onclick = async () => {
    if (dirty && !await ask("Sign out?", "Unsaved changes will be discarded.", "Sign out", null, true)) return;
    forgetToken();
    clearSession();
  };
  $("#refresh").onclick = async () => {
    if (dirty && !await ask("Reload this view?", "Unsaved changes will be discarded.", "Reload", null, true)) return;
    dirty = false;
    await render();
  };
  window.addEventListener("beforeunload", e => {
    if (dirty) { e.preventDefault(); e.returnValue = true; }
  });
  window.addEventListener("pagehide", () => clearSession());
  window.addEventListener("pageshow", e => { if (e.persisted) resume(); });
  // Signing out in one tab ends the other tabs that share the saved token.
  window.addEventListener("storage", e => {
    if (e.storageArea === window.localStorage && e.key === TOKEN_KEY && e.oldValue === token && !e.newValue) {
      clearSession("You signed out in another tab.");
    }
  });
  let ticks = 0;
  setInterval(() => {
    ticks++;
    if (token && !document.hidden && current === "console" && followLogs && readLogs) readLogs();
    if (!token || inFlight || document.hidden || modal.open || view.contains(document.activeElement)) return;
    if (current === "plugins" && $(".plugin-inspector:not(:empty)")) return;
    if (current === "players" && playerQuery.trim()) return;
    if (ticks % 5 && !transitioning && Date.now() >= followUntil) return;
    if (["overview", "servers", "players", "metrics", "backups", "plugins", "cluster"].includes(current)) render(true);
  }, 2000);
  resume();
})();
