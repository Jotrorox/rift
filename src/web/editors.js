"use strict";

// The console owns the authenticated transport. Editors retain only their
// current location across renders, and release all drafts on sign-out.
window.createRiftEditors = function ({el, glyph, button, field, ask, group, block, table, bytes, notify, problem,
    fingerprint, request, navigate, render, refreshAccess, has, mark, edited, ticket}) {
  const maxUpload = 64 * 1024 * 1024, maxText = 1024 * 1024;
  let workspace, folder, selection;
  function reset() {
    workspace = "";
    folder = [];
    selection = {kind: "service_groups", name: ""};
  }
  reset();

  function select(label, entries, value) {
    const input = el("select");
    input.setAttribute("aria-label", label);
    entries.forEach(([key, title]) => input.add(new Option(title, key)));
    input.value = value;
    return input;
  }
  async function discard() {
    if (edited() && !await ask("Discard unsaved changes?", "This will close the current draft.", "Discard", null, true)) return false;
    mark(false);
    return true;
  }
  function showFiles(name) {
    return navigate("files", () => {
      workspace = name ? "servers/" + encodeURIComponent(name) : "templates";
      folder = [];
    });
  }
  function showDefinition(kind, name = "") {
    return navigate("definitions", () => { selection = {kind, name}; });
  }
  function validPart(name) {
    return name && name !== "." && name !== ".." && !/[/\\\x00-\x1f\x7f]/.test(name);
  }
  async function download(path, name, stamp) {
    const file = await request(path);
    if (stamp !== ticket()) return;
    if (typeof file?.arrayBuffer !== "function") throw Error("This path is no longer a file. Refresh the folder.");
    const link = el("a");
    const url = URL.createObjectURL(file);
    link.download = name;
    link.href = url;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  async function files() {
    const stamp = ticket();
    const roots = await request("files");
    const entries = roots.servers.map(name => ["servers/" + encodeURIComponent(name), name]);
    if (roots.templates) entries.unshift(["templates", "Templates"]);
    if (!entries.length) return [el("p", "empty", "There are no managed servers in your file scope.")];
    if (ticket() !== stamp) return [];
    if (!entries.some(([key]) => workspace === key)) {
      workspace = entries[0][0];
      folder = [];
    }
    const root = workspace, parts = folder.slice();
    const path = "files/" + root + "/" + parts.map(encodeURIComponent).join("/");
    const child = name => path + (parts.length ? "/" : "") + encodeURIComponent(name);
    const selector = select("File location", entries, root);
    const change = async (target, parts) => {
      if (!await discard() || stamp !== ticket()) { selector.value = root; return; }
      workspace = target;
      folder = parts;
      await render();
    };
    selector.onchange = () => change(selector.value, []).catch(problem);
    const trail = el("div", "breadcrumbs");
    trail.setAttribute("aria-label", "Current folder");
    const title = entries.find(([key]) => key === root)[1];
    [title, ...parts].forEach((part, i) => {
      if (i) trail.append(el("span", "muted", "/"));
      trail.append(i === parts.length ? el("strong", "", part) :
        button(part, () => change(root, parts.slice(0, i)), "plain"));
    });
    let listing;
    try {
      listing = await request(path);
    } catch (e) {
      // The template root is created on its first write.
      if (e.status === 404 && root === "templates" && !parts.length) listing = {files: []};
      else return [el("div", "tools", selector), trail, el("p", "warning", e.message)];
    }
    if (stamp !== ticket()) return [];
    if (!listing.files) return [el("div", "tools", selector), trail, el("p", "warning", "This path is no longer a folder.")];
    const rows = listing.files.sort((a, b) => Number(b.directory) - Number(a.directory) ||
      a.name.localeCompare(b.name, undefined, {numeric: true}));
    const find = name => rows.find(entry => entry.name === name);
    const panel = el("div", "file-panel stack");
    let editing = 0;
    async function closeEditor() {
      if (!await discard() || stamp !== ticket()) return false;
      editing++;
      panel.replaceChildren();
      return true;
    }
    const directory = el("div", "file-list stack");
    const columns = el("div", "workspace-folders", directory, panel);
    const upload = field("Choose file", {type: "file", required: false, hidden: true});
    async function write(name, data, mkdir = false) {
      if (stamp !== ticket()) return;
      await request(child(name) + (mkdir ? "?directory=1" : ""), "PUT", data);
      if (stamp !== ticket()) return;
      mark(false);
      notify((mkdir ? "Created " : "Saved ") + name + ".");
      await render();
    }
    async function chooseName(type) {
      const name = await ask("New " + type, "Choose a name in the current folder.", "Create",
        field("Name", {maxLength: 255, placeholder: type === "file" ? "server.properties" : "config"}));
      if (!name) return;
      if (!validPart(name)) throw Error("Enter one name without slashes or control characters.");
      if (find(name)) throw Error("A file or folder already uses that name.");
      if (listing.truncated) throw Error("The folder listing is incomplete. Use a smaller folder to create an entry.");
      if (type === "folder") {
        if (await closeEditor()) await write(name, undefined, true);
        return;
      }
      await edit(name, true);
    }
    async function edit(name, creating = false) {
      if (!await closeEditor()) return;
      const current = editing;
      const readText = async () => {
        const file = await request(child(name));
        if (file.size > maxText || typeof file?.arrayBuffer !== "function") throw Error("Only files up to 1 MiB can be edited here.");
        let text;
        try { text = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(await file.arrayBuffer()); }
        catch { throw Error("Download this file to edit it. It is not UTF-8 text."); }
        if (text.includes("\0")) throw Error("Download this binary file to edit it.");
        return text;
      };
      const loaded = creating ? "" : await readText();
      if (stamp !== ticket() || current !== editing) return;
      const editor = el("textarea", "source file-editor");
      Object.assign(editor, {spellcheck: false, wrap: "off", autocapitalize: "off", value: loaded});
      editor.setAttribute("aria-label", "Contents of " + name);
      const original = editor.value;
      const close = button("Close", closeEditor);
      const save = button("Save file", async () => {
        if (stamp !== ticket() || !editor.isConnected) return;
        editor.readOnly = true;
        try {
          if (creating) {
            const updated = await request(path).catch(e => {
              if (e.status === 404 && root === "templates" && !parts.length) return {files: []};
              throw e;
            });
            if (updated.truncated || updated.files.some(row => row.name === name)) throw Error("The folder changed. Refresh before creating this file.");
          } else if (await readText() !== loaded) {
            throw Error("This file changed after it was opened. Copy your edits and refresh the folder.");
          }
          if (stamp !== ticket() || !editor.isConnected) return;
          let text = editor.value;
          if (loaded.includes("\r\n") && !/(^|[^\r])\n/.test(loaded)) text = text.replaceAll("\n", "\r\n");
          if (new TextEncoder().encode(text).length > maxText) throw Error("The edited text exceeds 1 MiB. Use Upload instead.");
          await write(name, text);
        } finally { editor.readOnly = false; }
      }, "primary");
      const status = el("span", "muted");
      editor.oninput = () => {
        const changed = creating || original !== editor.value;
        mark(changed);
        save.disabled = !changed;
        status.textContent = changed ? "Unsaved changes" : "UTF-8";
      };
      editor.oninput();
      panel.replaceChildren(el("div", "revision", el("h3", "", name), close), editor,
        el("div", "revision", status, save));
      editor.focus();
    }
    async function remove(row) {
      if (!await ask("Delete " + row.name + "?",
        row.directory ? "This removes the folder and everything inside it." : "This removes the file from its current location.",
        "Delete", null, true) || !await closeEditor()) return;
      await request(child(row.name), "DELETE");
      if (stamp === ticket()) { notify("Deleted " + row.name + "."); await render(); }
    }
    upload.onchange = async () => {
      const file = upload.files[0];
      upload.value = "";
      if (!file || stamp !== ticket()) return;
      try {
        if (!validPart(file.name) || file.size > maxUpload) throw Error("Choose a valid file up to 64 MiB.");
        if (find(file.name)?.directory) throw Error("A folder already uses that name.");
        if ((find(file.name) || listing.truncated) && !await ask("Replace " + file.name + "?",
          "Uploading will replace any file with that name.", "Replace", null, true)) return;
        if (await closeEditor()) await write(file.name, file);
      } catch (e) { problem(e); }
    };
    const icon = folder => glyph(folder ? "M3 5h7l2 3h9v12H3z M3 11h18" : "M5 3h9l5 5v13H5z M14 3v6h5 M9 13h6 M9 17h4");
    const search = field("Filter files", {type: "search", placeholder: "Filter files", required: false});
    const sheet = el("div");
    function list() {
      const matches = rows.filter(row => row.name.toLowerCase().includes(search.value.trim().toLowerCase()));
      sheet.replaceChildren(table(["Name", "Size", "Modified", ""], matches,
        rows.length ? "No files match your search." : "This folder is empty.", row => {
          const fetch = () => download(child(row.name), row.name, stamp);
          const open = row.directory ? () => change(root, [...parts, row.name]) : row.bytes <= maxText ? () => edit(row.name) : fetch;
          const item = button(row.name, open, "file-name plain");
          item.prepend(icon(row.directory));
          return [item, row.directory ? "—" : bytes(row.bytes),
            row.modified ? new Date(row.modified).toLocaleString() : "—",
            group(!row.directory && button("Download", fetch), button("Delete", () => remove(row), "danger"))];
        }));
    }
    search.oninput = list;
    list();
    const actions = group(button("New folder", () => chooseName("folder")), button("New file", () => chooseName("file")),
      button("Upload", () => upload.click(), "primary"), upload);
    if (root === "templates" && parts.length) actions.append(button("Manifest", async () => {
      const current = editing;
      const data = await request(path + "?manifest");
      if (current !== editing || stamp !== ticket() || !await closeEditor()) return;
      panel.replaceChildren(el("div", "revision", el("h3", "", "Template manifest"), button("Close", closeEditor)),
        table(["File", "Size", "SHA-256"], data.files, "No files in this template.",
          item => [item.path, bytes(item.size), el("code", "checksum", item.sha256)]),
        table(["Subfolders"], data.directories, "No subfolders.", name => [name]));
    }));
    directory.append(el("div", "revision", trail, search), sheet);
    if (listing.truncated) directory.append(el("p", "warning", "Only the first part of this directory is shown."));
    return [el("div", "tools file-tools", selector, actions), columns];
  }

  // Field descriptors mirror the Lua tables. Keep values the form hasn't
  // changed, including rich text, explicit false and inherited defaults.
  const sections = {
    service_groups: {title: "Service groups", single: "group", fields: [
      ["template", "Template", "template"], ["directory", "Working directory", "text", "servers/{name}"],
      ["version", "Minecraft version"],
      ["port_range", "Port range", "ports", "25570–25579"], ["instances", "Fixed instances", "number"],
      ["storage", "Storage", ["persistent", "disposable", "ephemeral"]], ["memory_mb", "Memory (MiB)", "number"],
      ["autostart", "Start automatically", "bool"], ["start_on_connect", "Start when needed", "bool"],
      ["keep_running", "Keep running during proxy restarts", "bool"], ["idle_timeout_ms", "Idle timeout (ms)", "number"],
      ["keep_timeout_ms", "Keeper timeout (ms)", "number"], ["start_timeout_ms", "Start timeout (ms)", "number"],
      ["permissions", "Install RiftPerms", "bool"],
      ["messaging", "Instance messaging", "json", '{"preset":"backend"}'],
      ["command", "Launch command · one argument per line", "lines"], ["stop_command", "Stop command", "text", "stop"],
      ["stop_timeout_ms", "Stop timeout (ms)", "number"], ["restart_delay_ms", "Restart delay (ms)", "number"],
      ["restart_retries", "Restart limit", "number"], ["balance", "Player distribution", ["least_players", "fill"]],
      ["placement", "Host placement", ["spread", "pack"]], ["hosts", "Host ranges", "json"], ["env", "Environment", "json"],
    ]},
    templates: {title: "Templates", single: "template", fields: [
      ["directory", "Base folder", "text", "templates/lobby"], ["source", "Git source"],
      ["server_jar", "Server JAR"], ["accept_eula", "Accept the Minecraft EULA", "bool"],
      ["map", "World folder"],
      ["configs", "Configuration layers · one path per line", "lines"], ["plugins", "Plugins · one path per line", "lines"],
    ]},
    server_list: {title: "Server list", fields: [
      ["motd", "Message of the day", "message"], ["maintenance_motd", "Maintenance message", "message"],
      ["version", "Version label", "message"], ["max_players", "Displayed capacity", "number"],
      ["protocol", "Protocol", "number"], ["sample", "Player sample · one line per entry", "lines"],
      ["favicon", "Server icon", "icon", "64 × 64 PNG path or data URL"], ["hosts", "Host overrides", "json"],
    ]},
    tab_list: {title: "Tab list", fields: [
      ["header", "Header", "message"], ["footer", "Footer", "message"],
      ["players", "Visible players", ["server", "group", "network"]], ["names", "Player names", ["network", "all"]],
      ["format", "Name format", "message", "{prefix}{name}"], ["groups", "Visible groups · one name per line", "lines"],
    ]},
  };
  const scaling = [
    ["min_instances", "Minimum instances"], ["max_instances", "Maximum instances"],
    ["spare_instances", "Spare instances"], ["capacity_per_instance", "Players per instance"],
    ["target_occupancy_percent", "Target occupancy (%)"], ["cooldown_ms", "Cooldown (ms)"], ["queue_threshold", "Queue threshold"],
  ];
  function parsed(text, label) {
    try { return JSON.parse(text); }
    catch { throw Error("Enter valid JSON for " + label + "."); }
  }

  function definitionField([key, label, type = "text", hint = ""], value, templateNames) {
    let input, mode, extra, decode = raw => raw;
    const container = el("label", "editor-label", label);
    if (type === "lines" && value != null && (!Array.isArray(value) || value.some(x => typeof x !== "string" || x.includes("\n")))) type = "json";
    if (type === "bool" && value != null && typeof value !== "boolean") type = "json";
    if (type === "ports" && value != null && !Array.isArray(value)) type = "json";
    if (type === "template") type = templateNames;
    if (Array.isArray(type) || type === "bool") {
      const entries = type === "bool" ? [["true", "Yes"], ["false", "No"]] : type.map(x => [x, x]);
      input = select(label, [["", "Use default"], ...entries], String(value ?? ""));
      if (type === "bool") decode = raw => raw === "true";
    } else if (["message", "lines", "json"].includes(type)) {
      container.classList.add("wide");
      input = el("textarea");
      input.spellcheck = false;
      input.rows = type === "json" ? 4 : 3;
      input.placeholder = hint;
      if (type === "json") {
        container.append(el("small", "", "JSON"));
        input.className = "mono";
        input.value = value == null ? "" : JSON.stringify(value, null, 2);
        decode = raw => parsed(raw, label);
      } else if (type === "lines") {
        input.value = value?.join("\n") ?? "";
        decode = raw => raw.split("\n");
      } else {
        const styles = new Map([["text", "Text"], ["mini", "MiniMessage"], ["legacy", "Legacy"], ["json", "JSON"]]);
        const simple = value && typeof value === "object" && Object.keys(value).length === 1 &&
          ["mini", "legacy"].find(k => typeof value[k] === "string");
        mode = select(label + " format", [...styles], simple || (typeof value === "object" && value !== null ? "json" : "text"));
        extra = mode;
        input.value = simple ? value[simple] : mode.value === "json" ? JSON.stringify(value, null, 2) : value ?? "";
        decode = raw => mode.value === "json" ? parsed(raw, label) : mode.value === "text" ? raw : {[mode.value]: raw};
      }
    } else {
      input = field(label, {value: value ?? "", required: false, placeholder: hint});
      if (type === "number") {
        input.type = "number";
        input.step = "1";
        decode = raw => {
          if (!Number.isSafeInteger(Number(raw))) throw Error("Enter a whole number for " + label + ".");
          return Number(raw);
        };
      } else if (type === "ports") {
        input.value = value?.join("–") ?? "";
        decode = raw => {
          const match = raw.match(/^\s*(\d+)\s*[-–,]\s*(\d+)\s*$/);
          if (!match) throw Error("Enter the first and last ports, for example 25570–25579.");
          return [Number(match[1]), Number(match[2])];
        };
      } else if (type === "icon") {
        container.classList.add("wide");
        const upload = field("Choose server icon", {type: "file", accept: "image/png", hidden: true, required: false});
        upload.onchange = () => {
          const png = upload.files[0];
          upload.value = "";
          if (!png) return;
          if (png.size > 16384) { problem(Error("Choose a 64 × 64 PNG up to 16 KiB.")); return; }
          const reader = new FileReader();
          reader.onerror = () => problem(Error("Could not read the PNG file."));
          reader.onload = () => {
            if (!input.isConnected) return;
            input.value = reader.result;
            input.dispatchEvent(new Event("input", {bubbles: true}));
          };
          reader.readAsDataURL(png);
        };
        extra = group(upload, button("Choose PNG", () => upload.click()));
      }
    }
    input.setAttribute("aria-label", label);
    input.name = key;
    container.append(input);
    const original = input.value, initialMode = mode?.value;
    const changed = () => input.value !== original || mode?.value !== initialMode;
    const read = () => !changed() ? value : input.value === "" ? undefined : decode(input.value);
    return {key, input, row: extra ? el("div", "editor-extra wide", container, extra) : container, changed, read};
  }

  function suggestions(input, id, entries) {
    const list = el("datalist");
    list.id = id;
    input.setAttribute("list", id);
    list.replaceChildren(...entries.map(([value, label]) => new Option(label, value)));
    return list;
  }

  function softwareField(name, value, jar, stamp) {
    const type = select("Server software", [["", "Local files"], ["paper", "Paper"], ["folia", "Folia"],
      ["purpur", "Purpur"], ["vanilla", "Vanilla"], ["fabric", "Fabric"], ["url", "Pinned URL"]], value?.type || "");
    type.name = "software.type";
    function setting(key, label, attrs = {}) {
      const input = field(label, {name: "software." + key, required: false, value: value?.[key] || "", ...attrs});
      return {input, row: el("label", "editor-label", label, input)};
    }
    const version = setting("version", "Software version", {placeholder: "latest", maxLength: 64});
    const origin = setting("origin", "Catalog origin", {placeholder: "Use provider default", maxLength: 1024});
    const url = setting("url", "Download URL", {placeholder: "https://…", maxLength: 1024});
    const pin = setting("sha256", "SHA-256", {pattern: "[a-fA-F0-9]{64}", maxLength: 64});
    const versions = suggestions(version.input, "software-versions", []);
    const note = el("p", "muted wide");
    note.setAttribute("role", "status");
    const row = el("div", "wide definition-grid software-settings",
      el("label", "editor-label", "Server software", type), version.row, versions, url.row, origin.row, pin.row, note);
    let lookup = 0;
    async function catalog() {
      const kind = type.value, id = ++lookup;
      versions.replaceChildren(new Option("Latest stable release", "latest"));
      if (!kind || kind === "url") {
        note.textContent = kind ? "Enter the exact download URL and the jar’s SHA-256 digest." : "Use a server JAR or a prepared folder.";
        return;
      }
      const mirror = origin.input.value.trim();
      if (mirror && (kind !== value?.type || mirror !== value?.origin)) {
        note.textContent = "Enter a release or use latest. Save the mirror before listing its versions.";
        return;
      }
      note.textContent = "Loading releases…";
      try {
        const data = await request("software/" + kind + "/versions" + (mirror ? "?template=" + encodeURIComponent(name) : ""));
        if (stamp !== ticket() || id !== lookup) return;
        for (const release of data.versions) versions.append(new Option(release, release));
        note.textContent = data.versions.length ? "Newest stable release is " + data.versions[0] +
          ". Choose a suggestion or type a release." : "Enter a release or use latest.";
      } catch {
        if (stamp !== ticket() || id !== lookup) return;
        note.textContent = "Could not load releases. Enter a version manually or use latest.";
      }
    }
    function check() {
      type.setCustomValidity(type.value && jar.value ? "Clear Server JAR to download software." : "");
      pin.input.setCustomValidity(pin.input.value && !pin.input.disabled && type.value !== "url" &&
        ["", "latest"].includes(version.input.value.trim()) ? "Choose an exact release before pinning a digest." : "");
    }
    function update() {
      const fixed = type.value === "url";
      for (const f of [version, origin]) f.row.hidden = f.input.disabled = !type.value || fixed;
      url.row.hidden = url.input.disabled = !fixed;
      pin.row.hidden = pin.input.disabled = !type.value;
      url.input.required = pin.input.required = fixed;
      pin.input.placeholder = fixed ? "Required · 64 hex digits" : "Optional · pins an exact release";
      check();
      catalog();
    }
    jar.oninput = check;
    pin.input.oninput = version.input.oninput = check;
    type.onchange = update;
    origin.input.onchange = catalog;
    update();
    function current() {
      if (!type.value) return undefined;
      const data = {type: type.value};
      for (const f of [version, origin, url, pin]) {
        if (!f.input.disabled && f.input.value.trim()) data[f.input.name.slice(9)] = f.input.value.trim();
      }
      return data;
    }
    const start = JSON.stringify(current());
    const changed = () => start !== JSON.stringify(current());
    return {key: "software", row, changed, read: () => changed() ? current() : value};
  }

  // Resolve aliases by protocol, just as the proxy does. The actual
  // release list and translation boundaries come from this running build.
  function clientPreview(settings, version, selected) {
    const {enabled, detect, releases, range: [min, max]} = settings;
    const named = text => {
      const entry = releases.find(([name, protocol]) => name === text || /^\d+$/.test(text) && Number(text) === protocol);
      if (!entry) throw Error("Unknown Minecraft version or protocol “" + text + "”.");
      return entry[1];
    };
    const span = text => {
      if (!text.endsWith(".*") && !text.endsWith(".x")) return [named(text), named(text)];
      const prefix = text.slice(0, -2);
      const hits = releases.filter(([name]) => name === prefix || name.startsWith(prefix + "."));
      if (!hits.length) throw Error("Unknown release family “" + text + "”.");
      return [hits[0][1], hits.at(-1)[1]];
    };
    const backend = version ? named(version) : null;
    const selectors = selected ?? settings.clients ?? "all";
    const patterns = typeof selectors === "boolean" ? [selectors ? "all" : "none"] :
      typeof selectors === "string" ? [selectors] : Array.isArray(selectors) ? selectors : [];
    if (patterns.length > 64) throw Error("Choose at most 64 client selectors.");
    let newer = false, older = false;
    const ranges = [];
    for (const text of patterns) {
      if (text === "none") continue;
      if (text === "all" || text === "newer") newer = true;
      if (text === "all" || text === "older") older = true;
      if (["newer", "older", "all"].includes(text)) continue;
      const dash = text.indexOf("-");
      const [lo, hi] = text.startsWith(">=") ? [span(text.slice(2))[0], max] :
        text.startsWith("<=") ? [0, span(text.slice(2))[1]] :
        text.endsWith("+") ? [span(text.slice(0, -1))[0], max] :
        dash >= 0 ? [span(text.slice(0, dash))[0], span(text.slice(dash + 1))[1]] : span(text);
      if (lo > hi) throw Error("Put the older version first in “" + text + "”.");
      ranges.push([lo, hi]);
    }
    const inherited = selected == null ? "Following the proxy setting. " : "";
    if (!backend && !detect) return "No server version is declared and discovery is off. Rift uses each client’s protocol.";
    if (!enabled) return "Translation is disabled on the proxy. Only clients using the server’s own protocol can join.";
    const runs = [];
    let last = -2, count = 0;
    releases.forEach(([name, protocol], index) => {
      const native = protocol === backend;
      const inRange = protocol >= min && protocol <= max && (!backend || backend >= min && backend <= max);
      const match = ranges.some(([lo, hi]) => protocol >= lo && protocol <= hi) ||
        (backend ? (newer && protocol > backend || older && protocol < backend) : newer && older);
      if (!native && !(inRange && match)) return;
      if (last === index - 1) runs.at(-1)[1] = name;
      else runs.push([name, name]);
      last = index;
      count++;
    });
    const names = runs.map(([a, b]) => a === b ? a : a + "–" + b).join(", ");
    if (backend) return inherited + count + (count === 1 ? " release passes" : " releases pass") +
      " the version check for protocol " + backend + ". " + names + ".";
    const directions = newer === older ? "" : newer ? " and newer supported clients" : " and older supported clients";
    return inherited + "Rift detects the server version. Its own protocol" + directions +
      (names ? " and clients on " + names : "") + " can join within the supported translation range.";
  }

  function clientField(value, settings, server) {
    const {releases, range: [min, max]} = settings;
    const families = [...new Set(releases.filter(([, p]) => p >= min && p <= max)
      .map(([name]) => name.split(".").slice(0, 2).join(".")))];
    const preset = value == null ? "inherit" : value === false ? "none" : value === true ? "all" :
      ["all", "none", "older", "newer"].includes(value) ? value : "custom";
    const mode = select("Accepted clients", [["inherit", "Follow proxy setting"], ["all", "All supported versions"],
      ["newer", "Same version or newer"], ["older", "Same version or older"], ["none", "Same protocol only"],
      ["custom", "Choose versions"]], preset);
    mode.name = "translation";
    const chosen = new Set(), extra = [];
    if (preset === "custom") {
      const patterns = Array.isArray(value) ? value : typeof value === "string" ? [value] : [];
      for (const pattern of patterns) {
        const prefix = pattern.slice(0, -2);
        if (/\.[*x]$/.test(pattern) && families.includes(prefix)) chosen.add(prefix);
        else extra.push(pattern);
      }
    }
    const options = families.map(name => field("All " + name + " releases",
      {type: "checkbox", checked: chosen.has(name), value: name, required: false}));
    const other = field("Versions and ranges", {value: extra.join(", "), placeholder: "1.20.4, 1.16-1.18.2, >=1.21.4", required: false});
    const custom = el("fieldset", "wide version-families",
      el("legend", "", "Release families"), group(...options.map(input => el("label", "toggle", input, input.value))),
      el("label", "editor-label", "Versions and ranges", other), el("small", "", "Separate more releases, protocol numbers or ranges with commas."));
    const preview = el("p", "muted wide");
    preview.setAttribute("role", "status");
    const row = el("div", "wide definition-grid client-versions", server.row, el("label", "editor-label", "Accepted clients", mode), custom, preview);
    server.input.placeholder = settings.detect ? "Detect automatically" : "Use client protocol";
    server.row.append(suggestions(server.input, "minecraft-releases",
      releases.map(([name, protocol]) => [name, "Protocol " + protocol])));
    function current() {
      if (mode.value === "inherit") return undefined;
      if (mode.value !== "custom") return mode.value;
      return [...options.filter(input => input.checked).map(input => input.value + ".*"),
        ...other.value.split(",").map(x => x.trim()).filter(Boolean)];
    }
    const initial = JSON.stringify(current());
    const changed = () => initial !== JSON.stringify(current());
    function update() {
      custom.hidden = mode.value !== "custom";
      try {
        const selected = current();
        if (Array.isArray(selected) && !selected.length && changed()) throw Error("Choose a release family or enter a version or range.");
        preview.textContent = clientPreview(settings, server.input.value, selected);
        preview.className = "muted wide";
        mode.setCustomValidity("");
      } catch (e) {
        preview.textContent = e.message;
        preview.className = "warning wide";
        mode.setCustomValidity(e.message);
      }
    }
    row.oninput = row.onchange = update;
    update();
    return {key: "translation", row, changed, read: () => changed() ? current() : value};
  }

  async function definitions() {
    const stamp = ticket();
    const data = await request("definitions");
    // The proxy lists each protocol's preferred display label first.
    // Put its aliases in release order when showing a range of versions.
    data.translation.releases.sort(([a, x], [b, y]) => x - y || a.localeCompare(b, "en", {numeric: true}));
    if (stamp !== ticket()) return [];
    const {kind} = selection, section = sections[kind];
    const named = Boolean(section.single);
    const records = data[kind] ?? {};
    const names = named ? Object.keys(records).sort() : [];
    const name = names.includes(selection.name) ? selection.name : names[0] || "";
    const creating = named && (selection.create || !name);
    const record = named ? (creating ? {} : records[name]) : records;
    const present = named ? !creating : data[kind] != null;
    const load = async (kind, name = "", create = false) => {
      if (!await discard() || stamp !== ticket()) return false;
      selection = {kind, name, create};
      await render();
      return true;
    };
    const tabs = group(...Object.entries(sections).map(([id, info]) => {
      const tab = button(info.title, () => { if (id !== kind) return load(id); });
      if (kind === id) tab.setAttribute("aria-current", "true");
      return tab;
    }));
    tabs.classList.add("sections");
    const toolbar = el("div", "revision", tabs, group(fingerprint(data.revision), button("Lua source", () => navigate("config"), "plain")));
    const header = el("div", "tools");
    const nameField = field("New " + section.single + " name", {maxLength: 32, pattern: "[A-Za-z0-9][A-Za-z0-9_.\\-]{0,31}",
      placeholder: "New " + section.single + " name"});
    if (named) {
      if (names.length) {
        const choose = select("Selected " + section.single, [
          ...(creating ? [["", "New " + section.single]] : []), ...names.map(k => [k, k]),
        ], creating ? "" : name);
        choose.onchange = async () => {
          try { if (!await load(kind, choose.value)) choose.value = creating ? "" : name; } catch (e) { problem(e); }
        };
        header.append(choose);
      }
      if (!creating) header.append(button("New " + section.single, () => load(kind, "", true)));
      if (kind === "templates" && has("files")) header.append(button("Template files", () => showFiles(""), "plain"));
    }
    const grid = el("div", "definition-grid");
    if (creating) grid.append(el("label", "editor-label wide", "Name", nameField));
    const templates = Object.keys(data.templates || {}).sort();
    const fields = section.fields.map(spec => definitionField(spec, record[spec[0]], templates));
    if (kind === "service_groups") {
      const version = fields.find(f => f.key === "version");
      fields.push(clientField(record.translation, data.translation, version));
    }
    if (kind === "templates") {
      const jar = fields.find(f => f.key === "server_jar").input;
      fields.push(softwareField(name, record.software, jar, stamp));
    }
    grid.append(...fields.filter(f => kind !== "service_groups" || f.key !== "version").map(item => item.row));
    const form = el("form", "stack definition-form", grid);
    form.onsubmit = e => e.preventDefault();
    let scale = [], enableScale;
    if (kind === "service_groups") {
      const fixed = fields.find(f => f.key === "instances").input;
      enableScale = field("Automatic scaling", {type: "checkbox", checked: !!record.scaling, required: false});
      scale = scaling.map(([k, title]) => definitionField([k, title, "number"], record.scaling?.[k]));
      const scaleGrid = el("div", "definition-grid", ...scale.map(item => item.row));
      const update = () => { scaleGrid.hidden = !enableScale.checked; fixed.disabled = enableScale.checked; };
      update();
      enableScale.onchange = update;
      form.append(el("div", "scaling", el("label", "toggle", enableScale, "Automatic scaling"), scaleGrid));
    }
    const known = new Set([...fields.map(f => f.key), ...(enableScale ? ["scaling"] : [])]);
    const remaining = Object.fromEntries(Object.entries(record).filter(([key]) => !known.has(key)));
    const extras = definitionField(["advanced", "Additional properties", "json"], Object.keys(remaining).length ? remaining : undefined);
    const more = el("details", "advanced", el("summary", "", "Additional settings"), extras.row);
    form.append(more);
    const message = el("p", "muted", present ? "Current definition" : "No definition saved yet.");
    message.setAttribute("aria-live", "polite");
    let working = false;
    function values() {
      const extra = extras.read() ?? {};
      if (!extra || typeof extra !== "object" || Array.isArray(extra) || Object.keys(extra).some(key => known.has(key))) {
        throw Error("Additional properties must be a JSON object with fields outside this form.");
      }
      const result = {...extra};
      for (const f of fields) result[f.key] = f.read();
      if (enableScale?.checked) {
        delete result.instances;
        result.scaling = {...record.scaling};
        for (const s of scale) result.scaling[s.key] = s.read();
      }
      return result;
    }
    async function apply(preview, remove = false) {
      if (working || stamp !== ticket()) return;
      if (!remove && !form.reportValidity()) return;
      const key = creating ? nameField.value : name;
      if (creating && names.includes(key)) throw Error("This name already exists. Select it from the list to edit it.");
      const path = "definitions/" + kind + (named ? "/" + encodeURIComponent(key) : "");
      const payload = JSON.stringify({definition: remove ? null : values()});
      if (!preview && !await ask(remove ? "Remove " + (key || section.title) + "?" : "Apply this definition?",
        "Rift will validate and reload the configuration. In a shared cluster the revision will be published to every peer.",
        remove ? "Remove" : "Apply", null, remove)) return;
      if (stamp !== ticket()) return;
      working = true;
      form.inert = true;
      try {
        const saved = await request(path, preview ? "POST" : "PUT", payload, data.revision);
        if (stamp !== ticket()) return;
        if (preview) { message.textContent = "Validation passed. The running proxy is unchanged."; return; }
        selection = {kind, name: remove ? "" : key};
        mark(false);
        notify(saved.pending_restart ? saved.message : remove ? "Definition removed." : "Definition saved.");
        await refreshAccess();
      } finally { working = false; form.inert = false; }
    }
    const save = button("Save definition", () => apply(false), "primary");
    function changed() {
      const modified = (creating && !!nameField.value) || [...fields, ...scale, extras].some(f => f.changed()) ||
        (enableScale && enableScale.checked !== !!record.scaling);
      mark(!!modified);
      save.disabled = !modified;
      message.textContent = modified ? "Unsaved changes" : present ? "Current definition" : "No definition saved yet.";
    }
    form.oninput = form.onchange = changed;
    save.disabled = true;
    form.append(el("div", "revision save-row", message, group(
      present && button("Remove", () => apply(false, true), "danger"),
      button("Validate", () => apply(true)), save)));
    const label = creating ? "New " + section.single : named ? name : section.title;
    return [toolbar, block(label, form, header)];
  }
  return {definitions, files, showDefinition, showFiles, reset};
};
