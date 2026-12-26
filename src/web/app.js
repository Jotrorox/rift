"use strict";

// No token in a URL, cookie, storage, or HTML. Release source and logs on
// sign-out too. Every value received from the proxy is rendered as text.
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
    ["backups", "Backups", "backups", "M3 4h18v5H3z M5 9v11h14V9 M10 13h4"],
    ["plugins", "Plugins", "read plugins execute", "M4 13V5h7v3a2 2 0 0 0 4 0V5h5v6h-2a2 2 0 0 0 0 4h2v5H4z"],
    ["perms", "Permissions", "perms", "M12 2l8 3v6c0 5-5 9-8 11-3-2-8-6-8-11V5z M8 12l3 3 5-6"],
    ["bus", "Messages", "bus", "M3 4h18v13H9l-5 4v-4H3z M7 9h10 M7 13h6"],
    ["cluster", "Cluster", "cluster", "M9 3h6v5H9z M3 16h6v5H3z M15 16h6v5h-6z M6 16v-4h12v4 M12 8v4"],
    ["config", "Configuration", "config", "M8 6l-6 6 6 6 M16 6l6 6-6 6 M14 3l-4 18"],
    ["audit", "Audit log", "audit", "M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h4"],
    ["actions", "Operations", "maintenance drain transfer shutdown reload", "M3 7h7 M14 7h7 M3 17h3 M10 17h11 M14 7a2 2 0 1 1-4 0 2 2 0 0 1 4 0 M10 17a2 2 0 1 1-4 0 2 2 0 0 1 4 0"],
  ];
  let token = "", grants = new Set(), current = "", serial = 0, generation = 0;
  let dirty = false, inFlight = false, activeServer = "", timer;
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
  function table(titles, rows, empty, present = row => row) {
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
    const size = 80;
    if (rows.length <= size) {
      body.append(...rows.map(row));
      return sheet;
    }
    let start = 0;
    const previous = el("button", "", "Previous"), next = el("button", "", "Next");
    const range = el("span", "muted");
    range.setAttribute("aria-live", "polite");
    function show(offset) {
      start = offset;
      const end = Math.min(start + size, rows.length);
      body.replaceChildren(...rows.slice(start, end).map(row));
      previous.disabled = !start;
      next.disabled = end === rows.length;
      range.textContent = number(start + 1) + "–" + number(end) + " of " + number(rows.length);
    }
    previous.onclick = () => show(start - size);
    next.onclick = () => show(start + size);
    show(0);
    return el("div", "stack", group(previous, range, next), sheet);
  }
  function code(value, cls = "") {
    return el("pre", cls, typeof value === "string" ? value : JSON.stringify(value, null, 2));
  }
  function clearSession(reason = "") {
    generation++;
    serial++;
    token = ""; grants.clear(); current = ""; dirty = false; activeServer = ""; inFlight = false;
    playerQuery = ""; metricQuery = ""; backupServer = ""; readLogs = null;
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
    if (data !== undefined) headers["Content-Type"] = "text/plain; charset=utf-8";
    if (revision) headers["If-Match"] = '"' + revision + '"';
    const response = await fetch("/api/" + route, {
      method, headers, body: data, mode: "same-origin", credentials: "omit",
      cache: "no-store", redirect: "error", signal: AbortSignal.timeout(20000),
    });
    const text = await response.text();
    if (stamp !== generation) throw new DOMException("Signed out", "AbortError");
    if (response.status === 401) {
      clearSession("Check the web token and sign in again.");
      throw new DOMException("Unauthorized", "AbortError");
    }
    const result = response.headers.get("Content-Type")?.includes("application/json") ? JSON.parse(text) : text;
    if (!response.ok) throw Error(result.error || "Request failed (" + response.status + ").");
    return result;
  }
  const command = line => request("command", "POST", line);
  async function refreshAccess() {
    const access = await request("access");
    grants = new Set(access.permissions);
    $("#operator").textContent = access.name;
    await navigate(current || location.hash.slice(1));
  }
  async function act(line, confirm) {
    if (confirm && !await ask(confirm[0], confirm[1], confirm[2], null, true)) return;
    const reply = await command(line);
    if (line === "shutdown") { clearSession("Rift is shutting down."); return; }
    // The supervisor can accept a command before its process changes state.
    // Keep checking through that gap, then return to the idle interval.
    if (current === "servers" || current === "backups") followUntil = Date.now() + 10000;
    notify(reply.message || "Request accepted.");
    if (line === "reload") await refreshAccess();
    else await render();
  }
  function readNav() {
    const allowed = pages.filter(([, , roles]) => enabled(roles));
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
  async function navigate(id) {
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
    return table(["Backend", "Address", "State", "Players", ""], status.backends.map(b => [
      b.name, el("code", "", b.address),
      b.draining ? tag("Draining", "attention") : b.group_draining ? tag("Group draining", "attention") :
        !b.healthy ? tag("Unhealthy", "attention") : b.available ? tag("Available") : tag("Unavailable", "attention"),
      el("span", "", number(b.players) + (b.capacity ? " / " + number(b.capacity) : ""),
        b.queued > 0 && el("small", "", number(b.queued) + " queued")), has("drain") && group(button(b.draining ? "Resume" : "Drain", () => act(
        "drain " + b.name + (b.draining ? " off" : " on"),
        b.draining ? null : ["Drain " + b.name + "?", "New players will go elsewhere. Connected players can stay.", "Drain"]))),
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
    })[status.admission] || "Logins paused";
    const detail = number(status.backends_available) + " of " + number(status.backends_total) + " backends available";
    const summary = el("div", "summary", el("div", "", el("h2", "", state), el("p", "", detail)), image);
    const listeners = table(["Listener", "Address", "Default route"], status.listeners.map(l => [
      l.name, el("code", "", l.address), l.default_backend || "By hostname",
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
    sections.push(block("Traffic", facts([["Active connections", number(status.active) + " / " + number(status.connection_limit)], ["Server switches", number(status.switches)],
      ["To backends", bytes(status.bytes_up)], ["To players", bytes(status.bytes_down)]])));
    return sections;
  }
  async function players() {
    if (!has("read")) return [
      tool("Message a player", "message", "player message"),
      tool("Message everyone", "broadcast", "message"),
      tool("Kick a player", "kick", "player reason"),
    ];
    const data = await request("status");
    const search = field("Find player", {type: "search", placeholder: "Search by name, UUID or server", required: false, value: playerQuery});
    const results = el("div");
    async function move(player) {
      const select = el("select");
      select.setAttribute("aria-label", "Destination");
      for (const b of data.backends) {
        if (b.name !== player.server && b.available) select.add(new Option(b.name, b.name));
      }
      if (!select.length) throw Error("No other servers are available.");
      const destination = await ask("Transfer " + player.name, "Choose a destination.", "Transfer", select);
      if (destination) await act("transfer #" + player.connection_id + " " + destination);
    }
    async function send(op, player) {
      const kick = op === "kick", target = player ? player.name : "all players";
      const text = await ask((kick ? "Kick " : "Message ") + target, kick ? "Disconnect reason" : "Message",
        kick ? "Kick" : "Send", field(kick ? "Reason" : "Message", {maxLength: 2048}), kick);
      if (text) await act(op + (player ? " #" + player.connection_id : "") + " " + text);
    }
    function list() {
      playerQuery = search.value;
      const q = playerQuery.trim().toLowerCase();
      const matches = data.players.filter(p => [p.name,p.uuid,p.server].join(" ").toLowerCase().includes(q));
      results.replaceChildren(table(["Name", "Server", "Protocol", "Joined", ""], matches,
        q ? "No players match this search." : "No players are online.", p => [
        el("div", "", p.name, el("small", "", p.uuid)), p.server, String(p.protocol), date(p.since),
        group(has("transfer") && button("Transfer", () => move(p)), has("console") && button("Message", () => send("message", p)),
          has("console") && button("Kick", () => send("kick", p), "danger")),
      ]));
    }
    search.oninput = list;
    list();
    return [el("div", "tools", search, has("console") && button("Message everyone", () => send("broadcast"))), results];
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

  async function servers() {
    const data = await request("servers");
    const manage = has("servers");
    transitioning = data.servers.some(s => ["starting", "stopping"].includes(s.state) ||
      (s.backup_job && s.backup_job !== "idle")) || data.groups.some(g => g.retiring > 0);
    const groups = data.groups.map(g => [
      el("div", "", g.name, g.scaling && el("small", "", "Autoscaling")),
      g.enabled ? tag("Active") : tag("Paused", "idle"),
      el("div", "", g.instances + " / " + g.max_instances,
        g.retiring > 0 && el("small", "", number(g.retiring) + " retiring")),
      number(g.waiting),
      manage && group(g.instances < g.max_instances && g.enabled && button("Create", () => act("create " + g.name)),
        button(g.enabled ? "Stop group" : "Start group", () => act("group " + (g.enabled ? "stop " : "start ") + g.name,
          g.enabled && ["Stop " + g.name + "?", "Occupied instances will drain first.", "Stop group"]))),
    ]);
    const rows = data.servers.map(server => {
      const name = server.name, running = server.state === "running", stopped = ["stopped", "failed"].includes(server.state);
      const job = server.backup_job && server.backup_job !== "idle";
      const canStop = manage && running && !server.reservations && !job;
      const controls = group(
        enabled("logs console") && button("Console", () => { activeServer = name; return navigate("console"); }),
        has("backups") && server.storage === "persistent" && button("Backups", () => { backupServer = name; return navigate("backups"); }),
        manage && stopped && !job && button("Start", () => act("start " + name)),
        canStop && button("Restart", () => act("restart " + name, ["Restart " + name + "?", "Rift will restart this managed process.", "Restart"])),
        canStop && button("Stop", () => stopServer(name), "danger"),
        manage && server.group && stopped && !job && !server.reservations && button("Remove", () => act("remove " + name, ["Remove " + name + "?", "This retires the instance from its service group.", "Remove"]), "danger"),
      );
      return [el("div", "", name, server.group && el("small", "", server.group), server.address && el("small", "", server.address)),
        el("div", "", tag(server.state, running ? "" : stopped ? "idle" : "attention"),
          job && el("small", "", server.backup_job + " in progress"),
          server.pid > 0 && el("small", "", "PID " + server.pid),
          !server.automatic_enabled && el("small", "", "Automatic start paused"),
          server.restart_exhausted && el("small", "warning", "Restart limit reached"),
          server.last_error && el("small", "warning", server.last_error)),
        number(server.players) + (server.capacity ? " / " + number(server.capacity) : ""), number(server.reservations), controls];
    });
    return [block("Processes", table(["Server", "State", "Players", "Reservations", ""], rows,
      "No managed servers. Configure managed processes to start and stop them here.")),
      block("Service groups", table(["Group", "State", "Instances", "Waiting", ""], groups, "No service groups configured."))];
  }
  function stopServer(name) {
    return act("stop " + name, ["Stop " + name + "?", "Automatic starts will pause until explicitly restarted.", "Stop"]);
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
      if (process.state === "running" && !process.reservations) controls.append(button("Stop server", () => stopServer(name), "danger"));
      if (process.state === "stopped") controls.append(button("Start server", () => act("start " + name)));
    }
    if (server.eligible) controls.append(button("Create backup", () => act("backup " + name,
      ["Back up " + name + "?", "Rift keeps up to " + data.keep + " snapshots of this server.", "Create backup"]), "primary"));
    const sections = [controls];
    if (job) sections.push(el("p", "muted", "Running " + job.job + " for " + job.name + ". Checking progress…"));
    else if (!server.eligible) {
      const hint = process?.reservations > 0 ? "Drain the server and wait for players and pending connections to leave." :
        "Start the server at least once, then stop it before taking a backup or restoring one.";
      sections.push(el("p", "muted", hint));
    }
    if (server.last_error) sections.push(el("p", "warning", server.last_error));
    const rows = server.snapshots.map(snapshot => [
      date(snapshot.created), el("code", "", snapshot.id), number(snapshot.files), bytes(snapshot.bytes),
      server.eligible && button("Restore", () => act("restore " + name + " " + snapshot.id,
        ["Restore " + name + "?", "Replace the server's current files with the snapshot from " + date(snapshot.created) +
          ". Changes since that snapshot may be lost.", "Restore"]), "danger"),
    ]);
    const state = process && tag(process.state, process.state === "running" ? "" : "idle");
    sections.push(block("Snapshots", table(["Created", "ID", "Files", "Size", ""], rows, "No completed backups for this server."), state));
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
    let reading = false;
    const log = async () => {
      if (reading) return;
      const name = activeServer;
      if (!name || /\s/.test(name)) throw Error("Choose a managed server.");
      reading = true;
      try {
        const response = await command("logs " + name);
        if (name !== activeServer) return;
        const atEnd = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
        output.textContent = response.message || "No output yet.";
        if (atEnd) output.scrollTop = output.scrollHeight;
      } finally { reading = false; }
    };
    const tools = el("div", "tools");
    if (enabled("read servers")) {
      const data = await request("servers");
      if (!data.servers.length) return [el("p", "empty", "No managed processes have a console.")];
      const select = el("select");
      select.setAttribute("aria-label", "Managed server");
      for (const server of data.servers) select.add(new Option(server.name, server.name));
      if (data.servers.some(s => s.name === activeServer)) select.value = activeServer;
      activeServer = select.value;
      select.onchange = () => { activeServer = select.value; render(); };
      tools.append(select);
    } else {
      const input = field("Managed server", {placeholder: "Managed server name", value: activeServer});
      input.oninput = () => { activeServer = input.value.trim(); };
      tools.append(input);
    }
    if (has("logs")) {
      const follow = field("Follow logs", {type: "checkbox", checked: followLogs, required: false});
      follow.onchange = () => { followLogs = follow.checked; };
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
      const reply = await command("console " + activeServer + " " + line);
      notify(reply.message);
      if (readLogs) setTimeout(readLogs, 400);
    }));
    return sections;
  }
  async function plugins() {
    const execute = has("execute") && tool("Plugin command", "plugins run", "Command and arguments");
    if (!enabled("read plugins")) return [execute];
    const data = await request("plugins");
    const consoleNames = new Set(data.console_commands);
    const scripts = data.plugins.filter(name => !data.components.some(c => c.name === name));
    const workers = data.components.map(c => [
      c.name, c.running ? tag("Running") : tag("Stopped", "attention"), number(c.callbacks), number(c.failures),
      has("plugins") && button("Restart", () => act("plugins restart " + c.name, [
        "Restart " + c.name + "?", "The worker may reject requests while it restarts. Other plugins will keep running.", "Restart",
      ])),
    ]);
    return [
      facts([["Configured plugins", data.plugins.length], ["Timers", number(data.timers)], ["Callbacks", number(data.callbacks)], ["Failures", number(data.failures)]]),
      execute,
      block("Wasm components", table(["Component", "State", "Callbacks", "Failures", ""], workers, "No Wasm components configured.")),
      block("Lua plugins", table(["Name"], scripts.map(name => [name]), "No Lua plugins loaded.")),
      block("Commands", table(["Command", "Operator access"], data.commands.map(cmd =>
        [el("code", "", cmd), consoleNames.has(cmd) ? "Console enabled" : "Player only"]), "No commands registered.")),
      block("HTTP extensions", table(["Route"], data.http.map(id =>
        [el("code", "", "/api/plugins/" + id + "/")]), "No HTTP extensions registered.")),
    ].filter(Boolean);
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
  async function permissions() {
    const data = await request("perms");
    const details = el("div", "stack");
    const inspect = (name, nodes) => {
      if (!nodes.length) return "0";
      return button("View " + number(nodes.length), () => {
        const content = table(["Type", "Key", "Value", "Context", "Expires", "Source"], nodes, "", node => [
          node.kind, node.group || node.key || ("Priority " + node.priority), node.text ?? String(node.value),
          node.contexts ? JSON.stringify(node.contexts) : "All", node.expires_at ? date(node.expires_at) : "Never", node.source,
        ]);
        details.replaceChildren(block("Nodes for " + name, content, button("Close", () => details.replaceChildren())));
        details.scrollIntoView({block: "center"});
      });
    };
    const groupTable = table(["Group", "Display name", "Weight", "Nodes"], Object.entries(data.groups),
      "No groups configured.", ([name, g]) => [name, g.display_name || "—", g.weight, inspect(name, g.nodes)]);
    const userTable = table(["User", "Primary group", "Nodes"], Object.entries(data.users), "No user overrides.",
      ([id, u]) => [u.name || id, u.primary_group || "—", inspect(u.name || id, u.nodes)]);
    const tracks = Object.entries(data.tracks).map(([name,t]) => [name, t.groups.join(", ")]);
    const destinations = table(["Server", "Restricted", "Permission", "Groups", "Allow", "Deny"],
      Object.entries(data.access), "No destination rules configured.", ([name, rule]) => [
        name, rule.restricted ? "Yes" : "No", rule.permission || "—", rule.groups.join(", ") || "—",
        rule.allow.join(", ") || "—", rule.deny.join(", ") || "—",
      ]);
    const summary = facts([["Store", data.replicated ? "Replicated" : "Local"], ["Revision", number(data.revision)],
      ["Groups", number(Object.keys(data.groups).length)], ["Users", number(Object.keys(data.users).length)]]);
    return [summary, !data.ready && el("p", "warning", "Permission synchronization is pending. These records may be stale."),
      tool("Permission command", "perms", "listgroups"),
      block("Groups", groupTable), block("Users", userTable), details,
      block("Tracks", table(["Track", "Groups"], tracks, "No promotion tracks.")),
      block("Destination rules", destinations),
      block("Recent changes", table(["Revision", "Time", "Actor", "Command"], data.changes.reverse(),
        "No changes recorded.", e => [e.revision, date(e.time), e.actor, el("code", "", e.command)]))].filter(Boolean);
  }
  async function bus() {
    const [data, subscriptions, streams] = await Promise.all([request("bus"), command("bus subscriptions"), command("bus streams")]);
    return [facts([["Connections", number(data.connections)], ["Subscriptions", number(data.subscriptions)],
      ["Published", number(data.published)], ["Delivered", number(data.delivered)]]),
      tool("Message bus command", "bus", "publish subject payload"),
      block("Subscriptions", table(["Subject", "Scope", "Source", "Queue", "Pending"], subscriptions, "No active subscriptions.",
        s => [s.subject, s.scope, s.source, s.queue || "—", number(s.queued)])),
      block("Streams", table(["Name", "Messages", "Size", "Consumers", "Pending"], streams, "No retained streams.",
        s => [el("div", "", s.name, s.unavailable && el("small", "warning", "Unavailable")),
          number(s.messages), bytes(s.bytes), number(s.consumers), number(s.pending)])),
      block("Delivery", facts([["Queued", number(data.queued)], ["In flight", bytes(data.inflight_bytes)],
        ["Slow consumers", number(data.slow_consumers)], ["Dropped", number(data.dropped)]]))];
  }
  async function cluster() {
    const data = await request("cluster");
    if (!data.enabled) return [el("p", "empty", "Clustering is disabled on this proxy.")];
    const remote = await command("cluster players");
    return [facts([["This peer", data.peer], ["Players", number(data.players)], ["Leader", data.state.leader || "—"],
      ["Applied", number(data.state.applied)]]), tool("Cluster command", "cluster", "state"),
      block("Peers", table(["Peer", "Status", "Players", "Received", "Sent", "Lost"], data.peers, "No peers configured.",
        p => [p.name, p.connected ? tag("Connected") : tag("Disconnected", "attention"), number(p.players),
          number(p.received), number(p.sent), number(p.lost)])),
      block("Remote players", table(["Name", "Peer", "Server", "UUID"], remote, "No remote players.",
        p => [p.name, p.peer, p.server, el("code", "", p.uuid)]))];
  }
  async function audit() {
    const {events} = await request("audit");
    return [table(["Time", "Operator", "Action", "Target", "Result"], events.reverse().map(e => [
      date(e.time), e.actor, e.action.replaceAll("_", " "), e.target || "—",
      e.status < 300 ? tag("Accepted") : tag("Rejected · " + e.status, "attention"),
    ]), "No recent operator actions.")];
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
      ["Shut down Rift?", "New connections will stop and existing sessions will drain. Start Rift on the host to bring it back.", "Shut down"]), "danger"))));
    return panels;
  }
  async function configuration() {
    const [active, history] = await Promise.all([request("config"), request("history")]);
    const editor = el("textarea");
    Object.assign(editor, {spellcheck: false, value: active.source, wrap: "off", autocapitalize: "off"});
    editor.setAttribute("aria-label", "Lua source");
    const version = el("span", "mono", active.revision.slice(0, 12));
    version.title = active.revision;
    const result = el("p", "muted", "Editing the source on disk.");
    const preview = el("div", "stack");
    const validate = button("Validate", async () => {
      const source = editor.value;
      await request("config/validate", "POST", source);
      if (editor.value === source) result.textContent = "Validation passed. The running proxy is unchanged.";
    });
    const save = button("Save and reload", async () => {
      if (!await ask("Apply this configuration?", "Rift will validate the source, retain the previous version and reload.", "Save and reload")) return;
      editor.readOnly = true;
      try {
        await request("config", "PUT", editor.value, active.revision);
        dirty = false;
        notify("Configuration saved and reloaded.");
        await refreshAccess();
      } finally { editor.readOnly = false; }
    }, "primary");
    save.disabled = true;
    const original = editor.value;
    editor.oninput = () => {
      dirty = editor.value !== original;
      save.disabled = !dirty;
      result.textContent = dirty ? "Unsaved changes" : "Editing the source on disk.";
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
        if (!await ask("Restore " + short + "?", "Replace the current configuration and any unsaved edits with this version.", "Restore", null, true)) return;
        await request("config/rollback", "POST", id, active.revision);
        dirty = false;
        notify("Revision restored.");
        await refreshAccess();
      }, "danger");
      return [el("code", "", short), date(item.time), bytes(item.bytes), id === active.revision ? "Current" : group(review, restore)];
    });
    return [
      el("section", "stack", el("div", "revision", el("h2", "", "Lua source"), version), editor,
        el("div", "revision", result, group(validate, save))),
      block("Revision history", table(["Revision", "Archived", "Size", ""], rows, "Saving a change will retain the previous version here.")),
      preview,
    ];
  }

  const views = {overview, players, metrics, servers, backups, console: consoleView, plugins, perms: permissions,
    bus, cluster, config: configuration, audit, actions: operations};
  $("#host").textContent = location.host;
  $("#login").onsubmit = async e => {
    e.preventDefault();
    const submit = $("#login button");
    if (submit.disabled) return;
    submit.disabled = true;
    token = $("#token").value;
    $("#token").value = "";
    $("#login-error").textContent = "";
    try {
      await refreshAccess();
      if (!token) return;
      gate.hidden = true;
      workspace.hidden = false;
      $("#content").focus({preventScroll: true});
    } catch (e) {
      if (e.name !== "AbortError") clearSession("Could not reach the operator API. Check the proxy and try again.");
    } finally { submit.disabled = false; }
  };
  $("#leave").onclick = async () => {
    if (dirty && !await ask("Sign out?", "Unsaved changes will be discarded.", "Sign out", null, true)) return;
    clearSession();
  };
  $("#refresh").onclick = async () => {
    if (dirty && !await ask("Reload source?", "Unsaved changes will be discarded.", "Reload", null, true)) return;
    dirty = false;
    await render();
  };
  window.addEventListener("beforeunload", e => {
    if (dirty) { e.preventDefault(); e.returnValue = true; }
  });
  window.addEventListener("pagehide", () => clearSession());
  let ticks = 0;
  setInterval(() => {
    ticks++;
    if (token && !document.hidden && current === "console" && followLogs && readLogs) readLogs();
    if (!token || inFlight || document.hidden || modal.open || view.contains(document.activeElement)) return;
    if (ticks % 5 && !transitioning && Date.now() >= followUntil) return;
    if (["overview", "servers", "players", "metrics", "backups", "plugins"].includes(current)) render(true);
  }, 2000);
})();
