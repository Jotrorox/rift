"use strict";
const { JSDOM, VirtualConsole } = require("jsdom");
const assert = require("node:assert/strict");
const config = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const wait = require("node:timers/promises").setTimeout;

async function until(test, name) {
  const end = Date.now() + 5000;
  while (!test()) {
    if (Date.now() > end) throw new Error("Timed out checking " + name);
    await wait(10);
  }
}

async function visit(port, script, run) {
  const origin = "http://127.0.0.1:" + port;
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", e => errors.push(e.message));
  const html = await fetch(origin + "/");
  assert.equal(html.status, 200);
  const dom = new JSDOM(await html.text(), {
    url: origin + "/", runScripts: "outside-only", pretendToBeVisual: true, virtualConsole,
  });
  const w = dom.window;
  const $ = sel => w.document.querySelector(sel);
  try {
    w.scrollTo = () => {};
    w.HTMLElement.prototype.scrollIntoView = () => {};
    // jsdom has no layout or native modal dialog implementation.
    w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
    w.HTMLDialogElement.prototype.close = function (answer = "") {
      this.returnValue = answer;
      this.open = false;
      this.dispatchEvent(new w.Event("close"));
    };
    w.AbortSignal = globalThis.AbortSignal;
    w.fetch = (url, opts = {}) => {
      const target = new URL(url, origin);
      assert.equal(target.origin, origin);
      assert.ok(!target.href.includes(config.operator) && !target.href.includes(config.viewer));
      return fetch(target, opts);
    };
    assert.equal($("script[src]").src, origin + script);
    const js = await fetch(origin + script);
    assert.equal(js.status, 200);
    w.eval(await js.text());
    await run(w, $);
    assert.deepEqual(errors, []);
  } finally { w.close(); }
}

async function consoleTest(w, $) {
  const operator = "overview players metrics servers console backups plugins perms bus cluster config directory audit actions".split(" ");
  const viewer = "overview players metrics servers plugins".split(" ");
  const clean = () => {
    assert.equal(w.localStorage.length, 0);
    assert.equal(w.sessionStorage.length, 0);
    assert.equal(w.document.cookie, "");
    for (const token of [config.operator, config.viewer]) {
      assert.ok(!w.document.documentElement.outerHTML.includes(token));
      assert.ok(!w.location.href.includes(token));
    }
    assert.equal($("#token").value, "");
  };
  const rendered = async name => {
    await until(() => $("#failure").textContent || (w.location.hash === "#" + name &&
      $("#updated").textContent.startsWith("Updated ") && !$("#refresh").disabled), name);
    assert.equal($("#failure").textContent, "", name + " failed to render");
    assert.ok($("#view").childElementCount > 0);
    assert.ok($("#view").textContent.trim().length > 0);
    assert.equal($("nav a[aria-current=page]").hash, "#" + name);
    clean();
  };
  for (const [role, pages] of [["operator", operator], ["viewer", viewer]]) {
    assert.equal($("#gate").hidden, false);
    $("#token").value = config[role];
    await $("#login").onsubmit({preventDefault() {}});
    assert.equal($("#login-error").textContent, "");
    assert.equal($("#gate").hidden, true);
    assert.equal($("#workspace").hidden, false);
    assert.deepEqual([...w.document.querySelectorAll("nav a")].map(a => a.hash.slice(1)), pages);
    $("#menu").click();
    assert.equal($("#menu").getAttribute("aria-expanded"), "true");
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", {key: "Escape"}));
    assert.equal($("#menu").getAttribute("aria-expanded"), "false");
    for (const name of pages) {
      $('nav a[href="#' + name + '"]').click();
      await rendered(name);
      await $("#refresh").onclick();
      await rendered(name);
      if (name === "directory") {
        const search = $("#view input[type=search]");
        search.value = "Ali";
        const old = $("#view table");
        $("#view form").onsubmit({preventDefault() {}});
        await until(() => !old.isConnected && $("#view").textContent.includes("Alicia"), "search directory");
        const language = $("#view tbody button");
        assert.equal(language.textContent, "Set language");
        language.click();
        await until(() => $("dialog").open, "change language");
        $("dialog input").value = "fr_CA";
        $("#confirm").click();
        await until(() => $("#view").textContent.includes("fr_CA"), "updated preferred language");
        console.log("PASS offline player search and preferred language");
      }
      if (name === "config") {
        const editor = $("#view textarea");
        const original = editor.value;
        assert.ok(original.includes("return {"));
        editor.value += "\n-- local preview only\n";
        editor.dispatchEvent(new w.Event("input"));
        const buttons = [...w.document.querySelectorAll("#view button")];
        const validate = buttons.find(button => button.textContent === "Validate");
        assert.ok(validate);
        validate.click();
        await until(() => $("#view").textContent.includes("Validation passed.") ||
          $("#failure").textContent, "validating the configuration");
        assert.equal($("#failure").textContent, "");
        const cancel = $("#refresh").onclick();
        assert.equal($("dialog").open, true);
        $("#cancel").click();
        await cancel;
        assert.ok(editor.value.includes("-- local preview only"));
        const discard = $("#refresh").onclick();
        assert.equal($("dialog").open, true);
        $("#confirm").click();
        await discard;
        assert.equal($("#view textarea").value, original);
        console.log("PASS configuration validation, draft cancellation and discard");
        const findButton = label => [...w.document.querySelectorAll("#view button")]
          .find(button => button.textContent === label);
        const confirmAction = async (label, wanted) => {
          const button = findButton(label);
          assert.ok(button && !button.disabled);
          button.click();
          await until(() => $("dialog").open, label + " confirmation");
          $("#confirm").click();
          await until(() => $("#failure").textContent || ($("#view textarea")?.value === wanted &&
            !button.isConnected && !$("#refresh").disabled), label);
          assert.equal($("#failure").textContent, "");
          await rendered("config");
        };
        const source = $("#view textarea");
        const changed = original + "\n-- local history test\n";
        source.value = changed;
        source.dispatchEvent(new w.Event("input"));
        await confirmAction("Save and reload", changed);
        findButton("View").click();
        await until(() => $("#view pre")?.textContent === original, "review old configuration");
        await confirmAction("Restore", original);
        console.log("PASS live save and reload, history preview and rollback");
      }
    }
    console.log("PASS", role, pages.length, "sections opened and refreshed", pages.join(" "));
    await $("#leave").onclick();
    assert.equal($("#workspace").hidden, true);
    assert.equal($("#gate").hidden, false);
    for (const sel of ["#view", "nav", "#operator", "#title", "#updated", "#failure"]) {
      assert.equal($(sel).textContent, "");
    }
    clean();
  }
  console.log("PASS sign-out clears the workspace and role changes rebuild navigation");
}

async function connectedTest(w, $) {
  const buttons = label => [...w.document.querySelectorAll("#view button")].filter(b => b.textContent === label);
  const view = () => $("#view").textContent;
  const ready = async name => {
    await until(() => $("#failure").textContent || (!$("#refresh").disabled &&
      $("#updated").textContent.startsWith("Updated ")), name);
    assert.equal($("#failure").textContent, "", name + ": " + $("#failure").textContent);
  };
  const action = async (label, index = 0, dialog) => {
    const b = buttons(label)[index];
    assert.ok(b && !b.disabled, "Missing " + label + " in " + view());
    b.click();
    if (dialog) {
      await until(() => $("dialog").open, label);
      assert.match($("#dialog-fields").textContent, dialog);
      $("#confirm").click();
    }
    await until(() => !b.disabled || !b.isConnected, label);
    await ready(label);
  };
  const refreshUntil = async (test, label) => {
    const end = Date.now() + 10000;
    do {
      await $("#refresh").onclick();
      await ready(label);
      if (test()) return;
      await wait(100);
    } while (Date.now() < end);
    throw Error(label + ": " + view());
  };
  const navigate = async id => {
    $('nav a[href="#' + id + '"]').click();
    await ready(id);
    assert.equal(w.location.hash, "#" + id);
  };
  $("#token").value = config.operator;
  await $("#login").onsubmit({preventDefault() {}});
  assert.equal($("#login-error").textContent, "");
  if (config.suite === "cluster") {
    await navigate("cluster");
    for (const name of ["alpha", "bravo", "charlie", "Membership", "Shared configuration"]) {
      assert.ok(view().includes(name), view());
    }
    assert.equal(buttons("Add learner").length, 1);
    await navigate("config");
    assert.match(view(), /Local changes/);
    await action("Adopt revision", 0, /archive the previous file/);
    await refreshUntil(() => view().includes("Up to date") && !buttons("Adopt revision").length, "adoption");
    const editor = $("#view textarea");
    assert.ok(!editor.value.includes("uncommitted local edit"));
    editor.value += "-- published in dashboard\n";
    editor.dispatchEvent(new w.Event("input"));
    await action("Publish to cluster", 0, /connected serving peers/);
    assert.match($("#view textarea").value, /published in dashboard/);
    console.log("PASS cluster membership, local conflict, adoption and live deployment");
  } else if (config.suite === "services") {
    await navigate("servers");
    assert.match(view(), /Group hosts/);
    assert.match(view(), /MiB/);
    assert.equal(buttons("Create here").length, 2);
    assert.equal(buttons("Console").length, 0);
    await action("Sync");
    await action("Download");
    await refreshUntil(() => buttons("Refresh").length && $("#view code")?.textContent.length === 12, "assets");
    await action("Create here");
    await navigate("console");
    assert.match(view(), /No managed processes have a console/);
    console.log("PASS host budgets, remote creation, console isolation, Git sync and download");
  } else if (config.suite === "backups") {
    await navigate("backups");
    assert.match(view(), /Local snapshots/);
    assert.match(view(), /S3 snapshots/);
    assert.equal(buttons("Restore").length, 2);
    await action("Upload", 0, /remote snapshots/);
    await refreshUntil(() => buttons("Refresh list").length, "upload");
    await action("Refresh list");
    await refreshUntil(() => buttons("Restore").length === 2, "S3 listing");
    await action("Restore", 1, /S3 snapshot/);
    console.log("PASS local and remote catalogs, upload, refresh and S3 restore request");
  } else {
    throw Error("Unknown scenario");
  }
  await $("#leave").onclick();
}

async function statusTest(w, $) {
  await until(() => $("#checked").textContent.length > 0, "public status");
  assert.equal($("#health").textContent, "Online");
  assert.equal($("#players").textContent, "0");
  assert.equal($("#available").textContent, "2 / 2");
  const live = w.fetch;
  w.fetch = async () => { throw Error("offline"); };
  w.document.dispatchEvent(new w.Event("visibilitychange"));
  await until(() => $("#health").textContent === "Status unavailable", "network loss");
  assert.equal($("#players").textContent, "—");
  w.fetch = live;
  w.document.dispatchEvent(new w.Event("visibilitychange"));
  await until(() => $("#health").textContent === "Online", "status recovery");
  assert.equal($("#available").textContent, "2 / 2");
  console.log("PASS public status, simulated network loss and live refresh");
}

(async () => {
  if (config.suite === "basic") {
    await visit(config.web, "/app.js", consoleTest);
    await visit(config.status, "/status.js", statusTest);
  } else {
    await visit(config.web, "/app.js", connectedTest);
  }
  console.log("PASS dashboard assets from a running proxy in jsdom");
})().catch(err => { console.error(err); process.exitCode = 1; });
