"use strict";

// Keep the operator's token in app.js. The permissions inspector only has
// access to the same authenticated request function as the surrounding UI.
window.createRiftAccess = function ({el, block, table, field, button, group, code, tag, facts,
    request, render, has, notify, ask, date, number, problem}) {
  const state = {};
  const reset = () => { for (const key of Object.keys(state)) delete state[key]; };
  const label = (name, control) => el("label", "editor-label", name, control);
  const title = (name, action) => el("div", "revision", el("h3", "", name), action);
  const advanced = (name, ...contents) => el("details", "advanced", el("summary", "", name), ...contents);
  const option = (caption, choices, initial) => {
    const input = el("select");
    input.setAttribute("aria-label", caption);
    for (const [value, text] of choices) input.add(new Option(text, value));
    if (initial !== undefined) input.value = initial;
    return input;
  };
  const text = (name, value = "", placeholder = "") => field(name, {value, placeholder, required: false});
  const asPairs = object => Object.entries(object || {}).flatMap(([k, v]) =>
    (Array.isArray(v) ? v : [v]).map(value => [k, String(value)]));
  const contextList = ctx => asPairs(ctx).map(row => row.join("=")).join(", ");
  function parseContexts(input) {
    const result = Object.create(null);
    const raw = input.value.trim();
    if (!raw) return result;
    for (const item of raw.split(",")) {
      const split = item.indexOf("=");
      const key = item.slice(0, split).trim(), value = item.slice(split + 1).trim();
      if (split < 1 || !key || !value) throw Error("Enter contexts as server=lobby, region=spawn.");
      if (Object.hasOwn(result, key)) result[key] = [...new Set([result[key]].flat().concat(value))];
      else result[key] = value;
    }
    return result;
  }
  function expires(input) {
    const raw = input.value.trim();
    if (!raw) return undefined;
    const match = raw.match(/^(\d+)([smhdw])$/i);
    const units = {s: 1, m: 60, h: 3600, d: 86400, w: 604800};
    const time = Math.floor((match ? Date.now() + Number(match[1]) * units[match[2].toLowerCase()] * 1000 : Date.parse(raw)) / 1000);
    if (!Number.isSafeInteger(time) || time * 1000 <= Date.now()) throw Error("Use a future date or a duration such as 30m or 7d.");
    return time;
  }
  const keyOf = node => String(node.group ?? node.key ?? node.priority);
  const valueOf = node => node.text ?? (node.value === true ? "Allow" : node.value === false ? "Deny" : node.value);
  const sourceOf = subject => subject?.group ? "Group " + subject.group : subject?.user || subject?.uuid || "";
  const matches = (value, query) => String(value || "").toLowerCase().includes(query.trim().toLowerCase());

  // A change always applies to the exact snapshot the operator saw.
  function editor(data) {
    if (!has("config") || !data.ready) return null;
    return async (changes, message, reason) => {
      const change = Array.isArray(changes) ? {op: "batch", changes} : changes;
      const result = await request("perms/apply", "POST", JSON.stringify({
        change, if_revision: data.revision, reason: reason || undefined,
      }));
      notify(result.queued ? "Waiting for a cluster majority." : message);
      await render();
    };
  }

  function nodeForm(subject, save, original) {
    const kind = option("Node type", [["permission", "Permission"], ["inherit", "Parent group"],
      ["prefix", "Prefix"], ["suffix", "Suffix"], ["meta", "Metadata"]], original?.kind);
    const key = text("Node key", original ? keyOf(original) : "");
    const decision = option("Node decision", [["true", "Allow"], ["false", "Deny"]], String(original?.value !== false));
    const value = text("Node value", original?.text ?? (original?.kind === "meta" ? original.value : ""));
    const contexts = text("Node contexts", contextList(original?.contexts), "server=lobby, region=spawn");
    const expiry = text("Node expiry", original?.expires_at ? new Date(original.expires_at * 1000).toISOString() : "", "7d or 2030-01-15");
    const note = text("Node reason", "", "Optional audit note");
    const grid = el("div", "definition-grid");
    const affix = () => ["prefix", "suffix"].includes(kind.value);
    const boolean = () => ["inherit", "permission"].includes(kind.value);
    kind.onchange = () => {
      const caption = affix() ? "Priority" : kind.value === "inherit" ? "Parent group" : "Key";
      key.placeholder = affix() ? "100" : kind.value === "inherit" ? "builders" : "lobby.build";
      grid.replaceChildren(label("Type", kind), label(caption, key),
        label(boolean() ? "Decision" : "Text", boolean() ? decision : value),
        label("Contexts", contexts), label("Expiry", expiry), label("Reason", note));
    };
    kind.onchange();
    const unset = () => ({op: "unset_node", subject, kind: original.kind, key: keyOf(original), contexts: original.contexts});
    const apply = button(original ? "Save node" : "Add node", async () => {
      const name = key.value.trim();
      if (!name) throw Error("Enter a key, parent group or priority.");
      const node = {kind: kind.value, contexts: parseContexts(contexts), expires_at: expires(expiry)};
      if (affix()) {
        if (!/^-?\d+$/.test(name)) throw Error("Priority must be a whole number.");
        Object.assign(node, {priority: Number(name), text: value.value});
      } else {
        node[kind.value === "inherit" ? "group" : "key"] = name;
        node.value = boolean() ? decision.value === "true" : value.value;
      }
      const set = {op: "set_node", subject, node};
      const sameSlot = original && original.kind === node.kind && keyOf(original) === name &&
        contextList(original.contexts) === contextList(node.contexts);
      await save(original && !sameSlot ? [unset(), set] : set, "Node saved.", note.value.trim());
    }, "primary");
    return el("div", "stack access-edit", grid, group(apply, original && button("Delete node", async () => {
      if (await ask("Delete this node?", "Remove " + keyOf(original) + " from " + sourceOf(subject) + ".", "Delete", null, true)) {
        await save(unset(), "Node removed.", note.value.trim());
      }
    }, "danger")));
  }

  function nodesFor(subject, record, save) {
    const edit = el("div", "stack");
    const show = node => {
      edit.replaceChildren(title(node ? "Edit node" : "New node", button("Cancel", () => edit.replaceChildren())),
        nodeForm(subject, save, node));
      edit.scrollIntoView({block: "nearest"});
    };
    const headers = ["Type", "Key", "Value", "Conditions", "Source"];
    if (save) headers.push("");
    return el("div", "stack", title("Direct nodes", save && button("New node", () => show())),
      table(headers, record.nodes, "No direct nodes.", node => {
        const row = [node.kind, el("code", "", keyOf(node)), valueOf(node),
          el("div", "", contextList(node.contexts) || "All contexts", node.expires_at && el("small", "", "Until " + date(node.expires_at))),
          node.source];
        if (save) row.push(node.source === "config" ? "Edit in Lua" : button("Edit node", () => show(node)));
        return row;
      }), edit);
  }

  function groupForm(name, record, save) {
    const id = text("Group name", name);
    const weight = field("Group weight", {type: "number", value: record?.weight || 0, min: -2147483648, max: 2147483647});
    const display = text("Group display name", record?.display_name || "");
    const apply = button(record ? "Save group" : "Create group", async () => {
      const key = id.value.trim();
      if (!key || !weight.reportValidity()) throw Error("Enter a group name and a whole-number weight.");
      const display_name = display.value.trim() || null;
      const changes = record ? [
        {op: "set_weight", group: key, weight: Number(weight.value)},
        {op: "set_display_name", group: key, display_name},
      ] : {op: "create_group", name: key, weight: Number(weight.value), display_name};
      state.group = key;
      await save(changes, "Group saved.");
    }, "primary");
    return el("div", "stack access-edit",
      el("div", "definition-grid", !record && label("Name", id), label("Weight", weight), label("Display name", display)),
      group(apply, record && name !== "default" && button("Delete group", async () => {
        if (await ask("Delete " + name + "?", "Remove this group and its assignments from the store.", "Delete group", null, true)) {
          await save({op: "delete_group", name}, "Group deleted.");
        }
      }, "danger")));
  }

  function groupsPanel(data, save) {
    const groups = data.groups;
    const order = (a, b) => groups[b].weight - groups[a].weight || a.localeCompare(b);
    const names = Object.keys(groups).sort(order);
    const children = new Map(names.map(name => [name, []]));
    const allParents = new Map();
    const parent = new Map();
    for (const name of names) {
      const direct = groups[name].nodes.filter(n => n.kind === "inherit" && n.value && children.has(n.group) &&
        (!n.expires_at || n.expires_at * 1000 > Date.now())).map(n => n.group);
      const parents = [...new Set(direct)].sort(order);
      allParents.set(name, parents);
      if (parents.length) parent.set(name, parents[0]);
    }
    // Multiple parents share a child. Display it once under the heaviest
    // parent and retain all direct edges in its inspector. Break cycles
    // even if an old or partially synchronized store includes one.
    const done = new Set();
    for (const name of names) {
      const path = new Set();
      let next = name;
      while (next && !done.has(next)) {
        if (path.has(next)) { parent.delete(next); break; }
        path.add(next);
        next = parent.get(next);
      }
      for (const item of path) done.add(item);
    }
    for (const [child, key] of parent) children.get(key).push(child);
    const roots = names.filter(name => !parent.has(name));
    const favorite = children.has(state.group) ? state.group : roots[0];
    const lookup = field("Find a group", {type: "search", placeholder: "Group or display name", required: false});
    const tree = el("ul", "inheritance");
    tree.setAttribute("aria-label", "Group inheritance");
    const inspector = el("div", "stack group-inspector");
    const open = new Set(roots);
    for (let key = favorite; key; key = parent.get(key)) open.add(key);
    const select = name => {
      state.group = name;
      const record = groups[name];
      const parents = allParents.get(name);
      const links = parents.map(key => button(key, () => { lookup.value = ""; select(key); }, "plain"));
      inspector.replaceChildren(title(record.display_name || name, el("small", "", "Weight " + record.weight)),
        el("div", "actions", el("small", "", parents.length ? "Inherits from" : "No parent groups"), ...links),
        save && record.source !== "config" ? advanced("Edit group", groupForm(name, record, save)) :
          record.source === "config" && el("p", "muted", "Defined in Lua."),
        nodesFor({group: name}, record, save));
      for (let key = parent.get(name); key; key = parent.get(key)) open.add(key);
      redraw();
    };
    function redraw() {
      const search = lookup.value.trim().toLowerCase();
      const items = [];
      const start = search ? names.filter(key => matches(key, search) || matches(groups[key].display_name, search)) : roots;
      const stack = start.map(name => [name, 0]).reverse();
      while (stack.length) {
        const [name, depth] = stack.pop();
        const branch = children.get(name);
        const fold = !search && branch.length ? button(open.has(name) ? "−" : "+", () => {
          if (open.has(name)) open.delete(name); else open.add(name);
          redraw();
          tree.querySelectorAll(".branch")[items.indexOf(row)]?.querySelector("button")?.focus();
        }, "fold") : el("span", "fold");
        if (fold.tagName === "BUTTON") {
          fold.setAttribute("aria-label", (open.has(name) ? "Collapse " : "Expand ") + name);
          fold.setAttribute("aria-expanded", String(open.has(name)));
        }
        const choose = button(name, () => { select(name); tree.querySelector('[aria-current="true"]')?.focus(); }, "group-name");
        if (state.group === name) choose.setAttribute("aria-current", "true");
        const row = el("li", "branch", fold, choose, el("small", "", groups[name].weight));
        row.style.setProperty("--level", Math.min(7, depth));
        items.push(row);
        if (!search && open.has(name)) {
          for (let j = branch.length - 1; j >= 0; j--) stack.push([branch[j], depth + 1]);
        }
      }
      tree.replaceChildren(...(items.length ? items : [el("li", "empty", "No matching groups.")]));
    }
    lookup.oninput = redraw;
    if (favorite) select(favorite); else redraw();
    return block("Group inheritance", el("div", "stack",
      el("div", "group-directory", el("div", "stack", lookup, tree), inspector),
      save && advanced("New group", groupForm("", null, save))),
      el("small", "", "Heaviest parent first"));
  }

  function tracksPanel(data, save) {
    const tracks = Object.entries(data.tracks).sort(([a], [b]) => a.localeCompare(b));
    const names = Object.keys(data.groups).sort();
    const rows = tracks.map(([name, track]) => {
      const writable = save && track.source !== "config";
      function update(groups) { return save({op: "set_track", name, groups}, "Track updated."); }
      const list = el("ol", "rank-order");
      for (const [i, key] of track.groups.entries()) {
        const shift = (offset, caption) => {
          const index = i + offset;
          const control = button(caption, () => {
            const order = track.groups.slice();
            [order[index], order[i]] = [order[i], order[index]];
            return update(order);
          });
          control.disabled = index < 0 || index >= track.groups.length;
          control.setAttribute("aria-label", caption + " · " + key + " in " + name);
          return control;
        };
        list.append(el("li", "", el("span", "", key), writable && group(shift(-1, "Up"), shift(1, "Down"),
          button("Remove", async () => {
            if (await ask("Remove " + key + "?", "This changes the order of promotions on " + name + ".", "Remove", null, true)) {
              await update(track.groups.filter(g => g !== key));
            }
          }, "plain"))));
      }
      const choices = names.filter(key => !track.groups.includes(key));
      const add = option("Append group to " + name, choices.map(key => [key, key]));
      const controls = writable && group(choices.length > 0 && add, choices.length > 0 &&
        button("Append", () => update([...track.groups, add.value])), button("Delete track", async () => {
          if (await ask("Delete " + name + "?", "This removes the promotion order. Assigned groups will stay in place.", "Delete", null, true)) {
            await save({op: "delete_track", name}, "Track deleted.");
          }
        }, "danger"));
      return el("div", "rank-track stack", title(name, el("small", "", track.source === "config" ? "Defined in Lua" : "Lowest rank first")),
        list.children.length ? list : el("p", "muted", "No groups assigned."), controls);
    });
    if (!rows.length) rows.push(el("p", "empty", "No promotion tracks."));
    if (save) {
      const name = text("New track name", "", "Track name");
      rows.push(advanced("New track", el("div", "actions access-edit", name, button("Create track", async () => {
        const key = name.value.trim();
        if (!key || Object.keys(data.tracks).some(existing => existing.toLowerCase() === key.toLowerCase())) {
          throw Error("Enter a new track name.");
        }
        await save({op: "set_track", name: key, groups: []}, "Track created.");
      }))));
    }
    return block("Promotion tracks", el("div", "stack", ...rows));
  }

  function accountSettings(user, record, data, save) {
    const names = Object.keys(data.groups).sort();
    const primary = option("Primary group", [["", "Automatic"], ...names.map(name => [name, name])], record.primary_group);
    const tracks = Object.keys(data.tracks).sort();
    const track = option("Player track", tracks.map(name => [name, name]));
    const context = text("Track contexts", "", "server=lobby");
    const step = op => save({op, user, track: track.value, contexts: parseContexts(context)}, "Track position updated.");
    return advanced("Membership", el("div", "stack access-edit",
      record.source === "config" ? el("p", "muted", "Primary group defined in Lua.") : group(label("Primary group", primary),
        button("Set primary group", () => save({op: "set_primary_group", user, group: primary.value || null}, "Primary group updated."))),
      tracks.length > 0 && group(label("Track", track), label("Contexts", context),
        button("Promote", () => step("promote")), button("Demote", () => step("demote")))));
  }

  function inspector(data, save) {
    const lookup = text("Find a permission user", state.filter || "", "Name, UUID or group");
    lookup.type = "search";
    const records = Object.entries(data.users);
    const matchesList = el("div");
    const profile = el("div", "stack");
    const who = text("Compiled user", state.user || "", "Name or UUID");
    const context = text("Inspector contexts", state.context || "", "server=lobby, region=spawn");
    const permission = text("Permission to check", state.node || "", "Optional permission");
    const output = el("div", "stack compiled-results");
    let ticket = 0;
    function list() {
      state.filter = lookup.value;
      const key = lookup.value.trim().toLowerCase();
      const prefix = key.replaceAll("-", "");
      const filtered = records.filter(([id, user]) => !key || (prefix && id.startsWith(prefix)) ||
          matches(user.name, key) || matches(user.primary_group, key) ||
          user.nodes.some(n => n.kind === "inherit" && n.value && matches(n.group, key)));
      matchesList.replaceChildren(table(["User", "Primary group", "Nodes", ""], filtered, "No matching users.", ([id, user]) => [
        el("div", "", user.name || "Unnamed user", el("small", "mono", id)), user.primary_group || "Automatic", number(user.nodes.length),
        data.ready && button("Inspect", async () => {
          who.value = id;
          await inspect();
          form.scrollIntoView({block: "start"});
        }),
      ]));
    }
    function invalidated() { ticket++; output.replaceChildren(); }
    const inspect = async () => {
      const id = who.value.trim();
      if (!/^[\w-]{1,36}$/.test(id)) throw Error("Enter a player name or UUID.");
      const version = ++ticket;
      const ctx = parseContexts(context);
      const query = new URLSearchParams(asPairs(ctx)).toString();
      const node = permission.value.trim();
      const path = "perms/users/" + encodeURIComponent(id) + "/compiled" + (query ? "?" + query : "");
      const payload = {user: id, node, contexts: query ? ctx : undefined};
      const [compiled, trace] = await Promise.all([request(path),
        node && request("perms/trace", "POST", JSON.stringify(payload))]);
      if (ticket !== version || !form.isConnected) return;
      if (trace && trace.revision !== compiled.subject.revision) {
        throw Error("Permission data changed during inspection. Run the check again.");
      }
      Object.assign(state, {user: id, context: context.value, node});
      const subject = compiled.subject;
      const user = subject.uuid;
      const record = data.users[user] || {nodes: [], primary_group: ""};
      profile.replaceChildren(title(record.name || user, el("small", "", "Revision " + number(subject.revision))),
        ...[save && accountSettings(user, record, data, save), nodesFor({user}, record, save)].filter(Boolean));
      const raw = [...subject.entries, ...subject.meta.map(entry => ({...entry, k: "meta"})),
        ...subject.prefix.map(entry => ({...entry, k: "prefix"})), ...subject.suffix.map(entry => ({...entry, k: "suffix"}))];
      const groups = compiled.groups.join(", ") || "None";
      const entries = table(["Kind", "Key", "Value", "Source", "Rank", "Contexts"], raw, "No compiled entries.", entry => [
        entry.k, el("code", "", entry.key ?? String(entry.p)), entry.t ?? String(entry.v),
        compiled.ranks?.[entry.rank] || trace?.ranks?.[entry.rank] || (entry.rank === 0 ? "user" : "—"), entry.rank,
        el("div", "", contextList(entry.ctx) || "All", entry.exp && el("small", "", "Until " + date(entry.exp))),
      ]);
      const details = compiled.meta;
      const metadata = table(["Key", "Resolved value"], Object.entries(details.meta || {}), "No resolved metadata.");
      const results = [title("What backends see", el("small", "", compiled.contexts_from === "query" ? "Custom contexts" : "Proxy contexts")),
        el("p", "muted", contextList(compiled.contexts) || "All contexts"),
        facts([["Primary group", details.primary_group || "—"], ["Prefix", details.prefix || "—"], ["Suffix", details.suffix || "—"]]),
        el("p", "", "Effective groups · " + groups), metadata, entries];
      if (trace) {
        const verdict = trace.result === null ? "Unset" : trace.result ? "Allowed" : "Denied";
        results.splice(2, 0, title(trace.node, tag(verdict, trace.result ? "" : "attention")),
          table(["Match", "Source", "Rank", "Decision", "Contexts", "Reason"],
            [trace.winner, ...trace.losers].filter(Boolean), "No matching nodes.", candidate => [
              el("code", "", candidate.pattern), sourceOf(candidate.subject), candidate.rank, candidate.value ? "Allow" : "Deny",
              contextList(candidate.contexts) || "All", candidate.reason,
            ]));
      }
      output.replaceChildren(...results);
    };
    const form = el("form", "stack access-inspector",
      el("div", "inspector-fields", label("Name or UUID", who), label("Contexts", context),
        label("Check a permission", permission)), group(button("Inspect permissions", inspect, "primary"),
        el("small", "", "Leave contexts blank to use the proxy’s current values.")));
    form.onsubmit = e => { e.preventDefault(); inspect().catch(problem); };
    who.oninput = () => { invalidated(); profile.replaceChildren(); };
    context.oninput = permission.oninput = invalidated;
    lookup.oninput = list;
    list();
    return [block("Players", el("div", "stack", lookup, matchesList)),
      data.ready && block("Compiled subject", el("div", "stack", form, output, profile))];
  }

  function catalogue(data, registry) {
    const filter = text("Filter registered permissions", "", "Permission, plugin or backend");
    filter.type = "search";
    const results = el("div");
    const details = el("div", "stack");
    const show = key => {
      const direct = [];
      for (const [kind, records] of [["Group", data.groups], ["Player", data.users]]) {
        for (const [id, record] of Object.entries(records)) {
          for (const node of record.nodes) {
            if (node.kind === "permission" && node.key === key) {
              direct.push([kind, record.name || id, valueOf(node), contextList(node.contexts) || "All", node.source]);
            }
          }
        }
      }
      details.replaceChildren(title("Direct assignments · " + key, button("Close", () => details.replaceChildren())),
        table(["Type", "Name", "Value", "Contexts", "Source"], direct, "No direct assignments."),
        el("p", "muted", "Check a player’s compiled permissions to include inheritance and wildcards."));
    };
    function update() {
      const rows = registry.registered.filter(row => [row.node, row.plugin, row.owner].some(val => matches(val, filter.value)));
      results.replaceChildren(table(["Permission", "Plugin", "Backend", "Default"], rows, "No matching permissions registered by backends.",
        row => [el("div", "", button(row.node, () => show(row.node), "plain"), el("small", "", row.description)),
          row.plugin || "—", row.owner, row.default]));
    }
    filter.oninput = update;
    update();
    return block("Registered permissions", el("div", "stack", filter, results, details));
  }

  function activity(data) {
    const actor = text("Filter by actor", "", "Operator or player");
    const subject = text("Filter by subject", "", "Group, player or track");
    const revision = text("Filter by revision", "", "Exact revision");
    const changes = data.changes.slice().reverse();
    const results = el("div");
    const details = el("div", "stack change-comparison");
    const labelOf = op => sourceOf(op.subject) || op.name || op.user || op.uuid || op.group || op.op;
    function compare(change) {
      const event = change.event || {};
      const values = table(["Subject", "Change", "Before", "After"], event.ops || [], "This record has no operation details.",
        op => [labelOf(op), op.op, code(op.before ?? "—"), code(op.after ?? "—")]);
      details.replaceChildren(title("Revision " + change.revision + " · " + change.actor, button("Close", () => details.replaceChildren())),
        el("p", "muted", event.reason || change.command), values);
      details.scrollIntoView({block: "nearest"});
    }
    function update() {
      const rows = changes.filter(change => {
        const event = change.event || {};
        const subjects = [...(event.groups || []), ...(event.changed || []), ...(event.ops || []).map(labelOf)];
        return matches(change.actor, actor.value) && (!revision.value.trim() || String(change.revision) === revision.value.trim()) &&
          (!subject.value.trim() || subjects.some(value => matches(value, subject.value) || matches(data.users[value]?.name, subject.value)));
      });
      details.replaceChildren();
      results.replaceChildren(table(["Revision", "Time", "Actor", "Command", ""], rows, "No matching changes.", change =>
        [number(change.revision), date(change.time), change.actor, el("code", "", change.command), button("Compare", () => compare(change))]));
    }
    for (const input of [actor, subject, revision]) input.oninput = update;
    update();
    return block("Recent changes", el("div", "stack",
      el("div", "inspector-fields", label("Actor", actor), label("Subject", subject), label("Revision", revision)), results, details));
  }

  function panels(data, registry) {
    const save = editor(data);
    return [groupsPanel(data, save), tracksPanel(data, save), ...inspector(data, save),
      catalogue(data, registry), activity(data)].filter(Boolean);
  }
  return {panels, reset};
};
