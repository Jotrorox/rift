"use strict";

const byId = id => document.getElementById(id);
byId("host").textContent = location.host;
function duration(seconds) {
  if (seconds < 60) return seconds + "s";
  const hours = Math.floor(seconds / 3600);
  if (hours >= 24) return Math.floor(hours / 24) + "d " + (hours % 24) + "h";
  return hours + "h " + Math.floor(seconds % 3600 / 60) + "m";
}

async function update() {
  if (document.hidden) return;
  try {
    const response = await fetch("/status", {cache: "no-store", signal: AbortSignal.timeout(8000)});
    if (!response.ok) throw Error();
    const status = await response.json();
    const available = status.backends_available;
    let health = "Online";
    let detail = "The network is accepting players.";
    if (status.draining || status.maintenance) {
      health = "Maintenance";
      detail = "New connections are paused.";
    } else if (!available) {
      health = "No servers available";
      detail = "The proxy is online but has no available destinations.";
    } else if (!status.ready) {
      health = status.players_online >= status.max_players ? "Network full" : "Logins paused";
      detail = "The network cannot accept new players right now.";
    } else if (available < status.backends_total) {
      health = "Partially available";
      detail = "Some destinations are unavailable.";
    }
    byId("health").textContent = health;
    byId("detail").textContent = detail;
    byId("players").textContent = status.players_online.toLocaleString();
    byId("available").textContent = available + " / " + status.backends_total;
    byId("uptime").textContent = duration(status.uptime_seconds);
    byId("checked").textContent = "Updated " + new Date().toLocaleTimeString();
  } catch {
    byId("health").textContent = "Status unavailable";
    byId("detail").textContent = "Waiting to reconnect to Rift.";
    for (const id of ["players", "available", "uptime"]) byId(id).textContent = "—";
    byId("checked").textContent = "Checking again shortly";
  }
}
update();
setInterval(update, 15000);
document.addEventListener("visibilitychange", update);
