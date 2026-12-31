"use strict";

const byId = id => document.getElementById(id);
byId("host").textContent = location.host;
let timer, pending = false, interval = 5000;
function duration(seconds) {
  if (seconds < 60) return seconds + "s";
  const hours = Math.floor(seconds / 3600);
  if (hours >= 24) return Math.floor(hours / 24) + "d " + (hours % 24) + "h";
  return hours + "h " + Math.floor(seconds % 3600 / 60) + "m";
}

function element(tag, text, style) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (style) node.className = style;
  return node;
}

function renderPage(status) {
  const page = status.page || {};
  const panels = page.panels || {};
  interval = page.refresh_ms || 5000;
  const title = page.title || "Rift";
  byId("brand").textContent = title;
  document.title = "Network status · " + title;
  byId("incident").textContent = page.notice || "";
  const style = byId("status").style;
  if (page.accent) style.setProperty("--brand-accent", page.accent);
  else style.removeProperty("--brand-accent");
  byId("overview").hidden = panels.summary === false;
  byId("servers").hidden = !panels.backends || !status.backends?.length;
  byId("listeners").hidden = !panels.listeners || !status.listeners?.length;
  byId("metrics").hidden = !panels.metrics || !status.metrics;
  byId("prometheus").hidden = !status.services?.status?.metrics;
  byId("server-list").replaceChildren(...(status.backends || []).map(server => {
    const row = element("li");
    const name = element("strong", server.display || server.name);
    if (server.version) name.append(element("small", "Minecraft " + server.version));
    if (server.address) name.append(element("small", server.address));
    const unknown = status.health_checks_enabled === false || server.healthy == null;
    const health = unknown ? (status.exposure === "operator" && status.health_checks_enabled === false ? "Checks disabled" : "Unknown")
      : !server.healthy ? "Unhealthy" : !server.available ? "Paused" : "Available";
    const count = server.players.toLocaleString() + (server.players === 1 ? " player" : " players");
    row.append(name, element("span", count, "muted"),
      element("span", health, unknown ? "pill idle" : server.available && server.healthy ? "pill" : "pill attention"));
    return row;
  }));
  byId("listener-list").replaceChildren(...(status.listeners || []).map(listener => {
    const row = element("li");
    row.append(element("strong", listener.name), element("code", listener.address));
    return row;
  }));
  const metrics = status.metrics || {};
  byId("counters").replaceChildren(...[
    ["Active connections", metrics.active], ["Accepted", metrics.accepted], ["Transfers", metrics.switches]
  ].map(([label, count]) => {
    const row = element("div");
    row.append(element("dt", label), element("dd", count?.toLocaleString()));
    return row;
  }));
  const links = byId("links");
  const next = JSON.stringify(page.links || []);
  // Keep the focused link in the document across ordinary refreshes.
  if (links.dataset.value !== next) {
    links.replaceChildren(...(page.links || []).map(entry => {
      const link = element("a", entry.label);
      link.href = entry.href;
      link.rel = "noopener noreferrer";
      return link;
    }));
    links.dataset.value = next;
  }
}

async function update() {
  clearTimeout(timer);
  if (document.hidden || pending) return;
  pending = true;
  try {
    const response = await fetch("/status", {cache: "no-store", signal: AbortSignal.timeout(8000)});
    if (!response.ok) throw Error();
    const status = await response.json();
    const available = status.backends_available;
    const unmonitored = status.health_checks_enabled === false;
    let health = "Online";
    let detail = "The network is accepting players.";
    if (status.draining || status.maintenance) {
      health = "Maintenance";
      detail = "New connections are paused.";
    } else if (status.backends_total && !available && !status.ready) {
      health = "No servers available";
      detail = "The proxy is online but has no available destinations.";
    } else if (!status.ready) {
      health = status.players_online >= status.max_players ? "Network full" : "Logins paused";
      detail = "The network cannot accept new players right now.";
    } else if (unmonitored) {
      health = "Proxy running";
      detail = "Server health is unknown because checks are disabled.";
    } else if (status.backends?.some(b => b.healthy == null)) {
      health = "Proxy running";
      detail = "Some servers have no health result yet.";
    } else if (available < status.backends_total) {
      health = "Partially available";
      detail = "Some destinations are unavailable.";
    }
    byId("health").textContent = health;
    byId("detail").textContent = detail;
    byId("players").textContent = status.players_online.toLocaleString();
    byId("availability-label").textContent = unmonitored ? "Server health" : "Available servers";
    byId("available").textContent = unmonitored ? "Unmonitored" : available + " / " + status.backends_total;
    byId("uptime").textContent = duration(status.uptime_seconds);
    renderPage(status);
    byId("checked").textContent = "Updated " + new Date().toLocaleTimeString();
  } catch {
    byId("health").textContent = "Status unavailable";
    byId("detail").textContent = "Waiting to reconnect to the network.";
    for (const id of ["players", "available", "uptime"]) byId(id).textContent = "—";
    for (const id of ["servers", "listeners", "metrics"]) byId(id).hidden = true;
    byId("checked").textContent = "Checking again shortly";
  } finally {
    pending = false;
    if (!document.hidden) timer = setTimeout(update, interval);
  }
}
update();
document.addEventListener("visibilitychange", update);
