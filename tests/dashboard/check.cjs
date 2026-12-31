"use strict";
const { JSDOM, VirtualConsole } = require("jsdom");
const assert = require("node:assert/strict");
const config = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const wait = require("node:timers/promises").setTimeout;

async function until(test, name) {
  const end = Date.now() + 10000;
  while (!test()) {
    if (Date.now() > end) throw new Error("Timed out checking " + name);
    await wait(10);
  }
}

async function visit(port, script, run, prepare = () => {}) {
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
    w.TextEncoder = globalThis.TextEncoder;
    w.TextDecoder = globalThis.TextDecoder;
    w.fetch = (url, opts = {}) => {
      const target = new URL(url, origin);
      assert.equal(target.origin, origin);
      for (const token of [config.operator, config.viewer, config.logs, config.shell, config.fleet]) {
        if (token) assert.ok(!target.href.includes(token));
      }
      return fetch(target, opts);
    };
    prepare(w);
    const scripts = [...w.document.querySelectorAll("script[src]")].map(node => node.src);
    const expected = script === "/app.js" ? ["/editors.js", "/access.js", script] : [script];
    assert.deepEqual(scripts, expected.map(path => origin + path));
    for (const url of scripts) {
      const js = await fetch(url);
      assert.equal(js.status, 200);
      w.eval(await js.text());
    }
    await run(w, $);
    assert.deepEqual(errors, []);
  } finally { w.close(); }
}

function workbench(w, $) {
  function find(text) {
    return [...w.document.querySelectorAll("#view button")].find(b => b.textContent === text);
  }
  async function click(text, answer) {
    const target = find(text);
    assert.ok(target && !target.disabled, "Missing " + text + " in " + $("#view").textContent);
    target.click();
    if (answer !== undefined) {
      await until(() => $("dialog").open || $("#failure").textContent, text + " dialog");
      assert.equal($("#failure").textContent, "");
      if (typeof answer === "string") $("dialog input").value = answer;
      $(answer === false ? "#cancel" : "#confirm").click();
    }
    await until(() => !target.disabled && !$("#refresh").disabled, text);
    assert.equal($("#failure").textContent, "");
  }
  function change(input, text) {
    input.value = text;
    input.dispatchEvent(new w.Event("input", {bubbles: true}));
  }
  return {find, click, change};
}

async function fileTest(w, $) {
  const {click, change, find} = workbench(w, $);
  assert.equal($('[aria-label="File location"]').value, "templates");
  await click("New folder", "World");
  await click("World");
  await click("New file", "欢迎 + file.txt");
  const content = "Actual UTF-8   <strong>雪</strong>\n";
  change($(".file-editor"), content);
  await click("Save file");
  assert.ok(find("欢迎 + file.txt"));
  await click("欢迎 + file.txt");
  assert.equal($(".file-editor").value, content);
  change($(".file-editor"), "new text");
  await click("Close", false);
  assert.equal($(".file-editor").value, "new text");
  await click("Close", true);
  assert.equal($(".file-editor"), null);
  const bytes = Uint8Array.from([0, 1, 200, 201, 202, 255]);
  const input = $("#view input[type=file]");
  const file = new File([bytes], "sample.bin");
  Object.defineProperty(input, "files", {value: [file]});
  await input.onchange();
  assert.equal($("#failure").textContent, "");
  assert.ok(find("sample.bin"));
  let download, name;
  w.URL.createObjectURL = blob => { download = blob; return "blob:local"; };
  w.URL.revokeObjectURL = () => {};
  w.HTMLAnchorElement.prototype.click = function () { name = this.download; };
  try { await click("Download"); } finally { delete w.HTMLAnchorElement.prototype.click; }
  assert.equal(name, "sample.bin");
  assert.deepEqual(new Uint8Array(await download.arrayBuffer()), bytes);
  await click("Manifest");
  assert.equal($(".file-panel .checksum").textContent.length, 64);
  assert.ok($(".file-panel").textContent.includes("欢迎 + file.txt"));
  await click("Close");
  await click("Templates");
  await click("Delete", false);
  assert.ok(find("World"));
  await click("Delete", true);
  assert.ok(!find("World"));
  console.log("PASS file browsing, UTF-8 drafts, binary upload and download, recursive deletion");
}

async function permissionTest(w, $) {
  const {click, change, find} = workbench(w, $);
  const input = label => $('[aria-label="' + label + '"]');
  const choose = (label, value) => {
    const select = input(label);
    select.value = value;
    select.dispatchEvent(new w.Event("change", {bubbles: true}));
  };
  choose("Edit type", "create");
  change(input("Subject"), "builders");
  await click("Preview changes");
  assert.ok(find("Apply changes"));
  change(input("Reason"), "Construction team");
  assert.ok(!find("Apply changes"), "input should invalidate a preview");
  await click("Preview changes");
  await click("Apply changes", false);
  await click("Apply changes", true);
  assert.ok($("#view").textContent.includes("builders"));
  choose("Subject type", "group");
  change(input("Subject"), "builders");
  change(input("Permission or group"), "example.build");
  change(input("Contexts"), '{"server":"lobby"}');
  await click("Preview changes");
  assert.ok($(".definition-form").textContent.includes("example.build"));
  await click("Apply changes", true);
  choose("Edit type", "bulk");
  change(input("Edit JSON"), JSON.stringify({
    filter: {subjects: "groups", kind: "permission", key_like: "example.%"}, patch: {value: false},
  }));
  await click("Preview changes");
  assert.ok($(".definition-form").textContent.includes("example.build"));
  await click("Apply changes", true);
  await click("Force sync", true);
  console.log("PASS permission previews, invalidation, cancellation, typed and bulk edits and resync");
}

async function definitionTest(w, $) {
  const {click, find, change} = workbench(w, $);
  const starting = $("#view code").title;
  await click("Server list");
  const motd = $("#view [name=motd]");
  change(motd, 'Welcome\n"Rift"');
  await click("Validate");
  assert.match($("#view").textContent, /Validation passed/);
  await click("Tab list", false);
  assert.equal($("#view [name=motd]").value, 'Welcome\n"Rift"');
  await click("Save definition", true);
  assert.notEqual($("#view [name=motd]"), motd);
  assert.equal($("#view [name=motd]").value, 'Welcome\n"Rift"');
  assert.equal(find("Save definition").disabled, true);
  await click("Tab list");
  change($("#view [name=header]"), "Test");
  await click("Save definition", true);
  await click("Server list");
  assert.equal($("#view [name=motd]").value, 'Welcome\n"Rift"');
  await click("Remove", true);
  assert.equal($("#view [name=motd]").value, "");
  await click("Templates");
  const input = $("#view input[aria-label='New template name']");
  change(input, "lobby");
  change($("#view [name=directory]"), "local/templates/lobby");
  await click("Save definition", true);
  assert.equal($("#view select[aria-label='Selected template']").value, "lobby");
  await click("Service groups");
  assert.equal($("#view [name=template] option:last-child").value, "lobby");
  await click("Templates");
  await click("Remove", true);
  assert.ok($("#view input[aria-label='New template name']"));
  await click("Lua source");
  const initialRow = [...w.document.querySelectorAll("#view tbody tr")]
    .find(row => row.querySelector("code").textContent === starting.slice(0, 12));
  const restore = [...initialRow.querySelectorAll("button")].find(b => b.textContent === "Restore");
  restore.click();
  await until(() => $("dialog").open, "restore original source");
  $("#confirm").click();
  await until(() => !restore.isConnected && !$("#refresh").disabled, "replace structured edits");
  assert.equal($("#view .revision .mono").title, starting);
  console.log("PASS structured template and display definitions, preview, discard, save, deletion and rollback");
}

const roles = {
  operator: "overview players metrics servers console files backups plugins perms bus cluster definitions config directory audit actions".split(" "),
  viewer: "overview players metrics servers plugins cluster".split(" "),
};

// jsdom cannot measure overflow. Exercise the embedded stylesheet in a
// clean browser profile, including visually hidden table headers on phones.
async function parityLayout(page, origin, status) {
  const widths = [320, 390, 820, 1440];
  const fits = async section => {
    for (const width of widths) {
      await page.setViewportSize({width, height: 900});
      const actual = await page.evaluate(() => document.documentElement.scrollWidth);
      assert.equal(actual, width, section + " overflows at " + width + "px");
    }
  };
  await page.goto(origin + "/#perms");
  await page.locator("#token").fill(config.reader);
  await page.locator("#login button").click();
  await page.locator(".inheritance").waitFor();
  await page.locator(".group-name", {hasText: "staff"}).click();
  await page.getByLabel("Inspector contexts", {exact: true}).fill("server=lobby");
  await page.getByLabel("Permission to check", {exact: true}).fill("example.use");
  await page.getByRole("button", {name: "Inspect", exact: true}).click();
  await page.locator(".compiled-results", {hasText: "Allowed"}).waitFor();
  await page.getByRole("button", {name: "Compare", exact: true}).first().click();
  await page.locator(".change-comparison").waitFor();
  await fits("Permissions inspector and activity");
  await page.goto(status);
  await page.locator("#server-list strong small").waitFor();
  assert.equal(await page.locator("#status").evaluate(el => getComputedStyle(el).getPropertyValue("--brand-accent")), "#ff6a00");
  await fits("Public status");
  console.log("PASS inspector, activity and branded status at " + widths.join(", ") + "px in Chromium");
}

async function layoutTest(executablePath) {
  const { chromium } = require("playwright-core");
  const browser = await chromium.launch({executablePath});
  const origin = "http://127.0.0.1:" + config.web;
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    const status = "http://127.0.0.1:" + config.status;
    await page.route("**/*", route => [origin, status].includes(new URL(route.request().url()).origin)
      ? route.continue() : route.abort());
    if (config.suite === "parity") {
      await parityLayout(page, origin, status);
      assert.deepEqual(errors, []);
      return;
    }
    await page.goto(origin);
    for (const width of [320, 390, 820, 1440]) {
      await page.setViewportSize({width, height: 900});
      for (const [role, sections] of Object.entries(roles)) {
        await page.locator("#token").fill(config[role]);
        await page.locator("#login button").click();
        await page.locator("#workspace").waitFor();
        for (const section of sections) {
          const menu = page.locator("#menu");
          if (await menu.isVisible()) await menu.click();
          await page.locator('nav a[href="#' + section + '"]').click();
          await page.waitForFunction(id => location.hash === "#" + id &&
            document.querySelector("#updated").textContent.startsWith("Updated ") &&
            !document.querySelector("#refresh").disabled, section);
          assert.equal(await page.locator("#failure").textContent(), "");
          const actual = await page.evaluate(() => document.documentElement.scrollWidth);
          assert.equal(actual, width, role + " " + section + " overflows at " + width + "px");
        }
        await page.locator("#leave").click();
        await page.locator("#gate").waitFor();
      }
      console.log("PASS operator and viewer sections at " + width + "px in Chromium");
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
}

async function consoleTest(w, $) {
  let active = "";
  const clean = () => {
    // Without "Stay signed in", the token lives only as long as the tab.
    assert.equal(w.localStorage.length, 0);
    assert.deepEqual({...w.sessionStorage}, active ? {"rift.token": active} : {});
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
  for (const [role, pages] of Object.entries(roles)) {
    assert.equal($("#gate").hidden, false);
    $("#token").value = active = config[role];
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
      if (name === "overview") assert.match($("#view").textContent, /Checks disabled/);
      if (name === "files") await fileTest(w, $);
      if (name === "perms") await permissionTest(w, $);
      if (name === "definitions") await definitionTest(w, $);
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
    active = "";
    assert.equal($("#workspace").hidden, true);
    assert.equal($("#gate").hidden, false);
    for (const sel of ["#view", "nav", "#operator", "#title", "#updated", "#failure"]) {
      assert.equal($(sel).textContent, "");
    }
    clean();
  }
  console.log("PASS sign-out clears the workspace and role changes rebuild navigation");
}

async function savedSignIn() {
  const key = "rift.token";
  const open = (run, prepare) => visit(config.web, "/app.js", run, prepare);
  await open(async (w, $) => {
    assert.equal($("#keep").checked, false);
    $("#keep").checked = true;
    $("#token").value = config.viewer;
    await $("#login").onsubmit({preventDefault() {}});
    assert.equal($("#login-error").textContent, "");
    assert.equal(w.localStorage.getItem(key), config.viewer);
    assert.equal(w.sessionStorage.length, 0);
    // Leaving the page or stopping the proxy keeps it. Another tab ends both.
    w.dispatchEvent(new w.Event("pagehide"));
    assert.equal($("#workspace").hidden, true);
    assert.equal(w.localStorage.getItem(key), config.viewer);
    w.dispatchEvent(Object.assign(new w.Event("pageshow"), {persisted: true}));
    await until(() => !$("#workspace").hidden, "sign-in after going back");
    w.localStorage.removeItem(key);
    w.dispatchEvent(new w.StorageEvent("storage", {key, oldValue: config.viewer, newValue: null, storageArea: w.localStorage}));
    assert.equal($("#workspace").hidden, true);
    assert.match($("#login-error").textContent, /another tab/);
  });
  for (const store of ["sessionStorage", "localStorage"]) {
    await open(async (w, $) => {
      assert.equal($("#gate").hidden, true);
      await until(() => !$("#workspace").hidden, "saved sign-in from " + store);
      assert.equal(w.location.hash, "#players");
      assert.equal(w[store].getItem(key), config.viewer);
      await $("#leave").onclick();
      assert.equal(w.localStorage.length + w.sessionStorage.length, 0);
      assert.equal($("#gate").hidden, false);
    }, w => { w[store].setItem(key, config.viewer); w.location.hash = "#players"; });
  }
  await open(async (w, $) => {
    await until(() => $("#login-error").textContent, "rejected saved token");
    assert.equal($("#gate").hidden, false);
    assert.equal(w.localStorage.length, 0);
  }, w => w.localStorage.setItem(key, "retired-token-".repeat(4)));
  await open(async (w, $) => {
    await until(() => $("#login-error").textContent, "unreachable proxy");
    assert.match($("#login-error").textContent, /saved token/);
    assert.equal($("#gate").hidden, false);
    assert.equal(w.localStorage.getItem(key), config.viewer);
  }, w => { w.localStorage.setItem(key, config.viewer); w.fetch = async () => { throw Error("offline"); }; });
  await open(async (w, $) => {
    $("#token").value = config.viewer;
    await $("#login").onsubmit({preventDefault() {}});
    assert.equal($("#workspace").hidden, false);
  }, w => {
    for (const name of ["sessionStorage", "localStorage"]) {
      Object.defineProperty(w, name, {get() { throw new w.DOMException("Blocked", "SecurityError"); }});
    }
  });
  console.log("PASS saved sign-in, rejected token, unreachable proxy, sign-out in another tab and blocked storage");
}

async function fileReloadTest(w, $) {
  const {click, find} = workbench(w, $);
  $("#token").value = config.operator;
  await $("#login").onsubmit({preventDefault() {}});
  $('nav a[href="#config"]').click();
  await until(() => $("#view textarea") && !$("#refresh").disabled, "configuration after file reload");
  assert.equal($("#view textarea").value, config.active);
  assert.match($("#view .warning").textContent, /file on disk differs/);
  assert.ok(!find("Save and reload").disabled);
  await click("View");
  assert.equal($("#view pre").textContent, config.previous);
  await click("Restore", true);
  assert.equal($("#view textarea").value, config.previous);
  assert.equal($("#view .warning"), null);
  assert.ok(find("Save and reload").disabled);
  console.log("PASS file reload history, rejected host edit warning and restoration");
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
  const signIn = async token => {
    if ($("#gate").hidden) await $("#leave").onclick();
    $("#token").value = token;
    await $("#login").onsubmit({preventDefault() {}});
    assert.equal($("#login-error").textContent, "");
    await ready("new operator");
  };
  await signIn(config.operator);
  if (config.suite === "selectors") {
    const {change, click, find} = workbench(w, $);
    assert.match(view(), /Fallback routes/);
    assert.match(view(), /Initial login/);
    assert.match(view(), /Recovery hubsgames → lobby/);
    assert.match(view(), /arena → games/);
    assert.match(view(), /arena-1/);
    await navigate("players");
    const transfer = async () => {
      find("Transfer").click();
      await until(() => $("dialog").open, "transfer destination");
      assert.match($("#dialog-fields").textContent, /35 seconds/);
      $("dialog select").value = "games";
      assert.equal($("dialog select").value, "games");
      $("#confirm").click();
      await until(() => $("#failure").textContent, "transfer did not complete");
      assert.equal($("#notice").textContent, "");
    };
    // Games is configured but its port is closed. An accepted command
    // must not show a successful transfer before the world is entered.
    await transfer();
    assert.match($("#failure").textContent, /Transfer failed/);
    const live = w.fetch;
    let pending = "", offline = false;
    w.fetch = (url, opts) => {
      if (opts?.body?.startsWith("transfer ")) {
        pending = $("#notice").textContent;
        if (offline) throw Error("offline");
        return Response.json({error: "The owning peer could not confirm the transfer."}, {status: 503});
      }
      return live(url, opts);
    };
    await transfer();
    assert.match(pending, /enter the destination world/);
    assert.match($("#failure").textContent, /could not confirm the transfer/);
    offline = true;
    await transfer();
    assert.match($("#failure").textContent, /outcome is unknown/);
    w.fetch = live;
    await navigate("definitions");
    await click("Service groups");
    const preview = () => $(".client-versions [role=status]").textContent;
    const mode = $('[name="translation"]');
    assert.equal(mode.value, "inherit");
    assert.match(preview(), /Following the proxy setting.*protocol 769.*1\.21\.4–/);
    change(mode, "none");
    assert.match(preview(), /1 release passes.*1\.21\.4\.$/);
    change(mode, "custom");
    $('[aria-label="All 1.20 releases"]').click();
    const ranges = $('[aria-label="Versions and ranges"]');
    change(ranges, "1.21-1.20");
    assert.match(preview(), /older version first/);
    assert.ok(!mode.checkValidity());
    change(ranges, "1.21.10");
    assert.match(preview(), /1\.21\.9–1\.21\.10/);
    change(ranges, "1.19.1, 770");
    assert.match(preview(), /1\.19\.1–1\.19\.2, 1\.20–1\.20\.6, 1\.21\.4–1\.21\.5/);
    assert.ok(mode.checkValidity());
    await click("Validate");
    await click("Save definition", true);
    assert.ok($('[aria-label="All 1.20 releases"]').checked);
    assert.equal($('[aria-label="Versions and ranges"]').value, "1.19.1, 770");
    await click("Templates");
    const template = $('[aria-label="Selected template"]');
    assert.equal(template.value, "another");
    template.value = "atlas";
    await template.onchange();
    const provider = $('[name="software.type"]');
    assert.deepEqual([...provider.options].map(o => o.value), ["", "paper", "folia", "purpur", "vanilla", "fabric", "url"]);
    assert.equal(provider.value, "paper");
    await until(() => $("#software-versions").options.length === 4, "provider catalog");
    assert.deepEqual([...$("#software-versions").options].map(o => o.value), ["latest", "1.21.10", "1.21.9", "1.20.21"]);
    provider.value = "url";
    provider.dispatchEvent(new w.Event("change", {bubbles: true}));
    assert.ok($('[name="software.url"]').required && $('[name="software.sha256"]').required);
    assert.ok(!$(".definition-form").checkValidity());
    provider.value = "paper";
    provider.dispatchEvent(new w.Event("change", {bubbles: true}));
    change($('[name="software.version"]'), "latest");
    await click("Validate");
    await click("Save definition", true);
    assert.equal($('[name="software.version"]').value, "latest");
    await signIn(config.reader);
    assert.doesNotMatch(view(), /Fallback routes/);
    await navigate("servers");
    assert.match(view(), /atlas/);
    assert.doesNotMatch(view(), /private_copy|hidden|private_repo|local_only/);
    assert.ok(!find("Sync") && !find("Download"));
    await signIn(config.viewer);
    await navigate("servers");
    assert.equal(buttons("Download").length, 1);
    assert.ok(!find("Sync"));
    find("Remove").click();
    await until(() => $("dialog").open, "remove disposable game");
    assert.match($("#dialog-fields").textContent, /permanently deletes its world.*cannot be undone/);
    $("#cancel").click();
    await click("Download");
    await refreshUntil(() => !!find("Refresh"), "scoped template cache");
    console.log("PASS fallback chains, transfer outcomes, version previews, scoped downloads and deletion warnings");
  } else if (config.suite === "membership") {
    await navigate("cluster");
    await action("Verify replicas");
    await refreshUntil(() => view().includes("Verified"), "replica verification");
    const peerAction = label => buttons(label).find(b => b.closest("tr").textContent.startsWith(config.old));
    peerAction("Demote").click();
    await until(() => $("dialog").open, "force demotion");
    assert.match($("#dialog-title").textContent, /--force/);
    assert.match($("#dialog-fields").textContent, /fewer than three voters/);
    $("dialog input").value = config.old;
    $("#confirm").click();
    await refreshUntil(() => peerAction("Replace"), "disconnected learner");
    peerAction("Replace").click();
    await until(() => $("dialog").open, "replacement identity");
    assert.equal($("dialog input").value, config.old);
    assert.match($("#dialog-fields").textContent, /Fence the old machine first/);
    $("#confirm").click();
    await until(() => $("dialog").open && $("#dialog-title").textContent === "Confirm fencing", "fencing");
    assert.match($("#dialog-fields").textContent, /Permanently retire ID/);
    $("#confirm").click();
    await refreshUntil(() => view().includes("Retired") && view().includes("ID 4"), "replacement learner");
    console.log("PASS explicit quorum override, replica verification and fenced replacement");
  } else if (config.suite === "access") {
    const pages = () => [...w.document.querySelectorAll("nav a")].map(a => a.hash.slice(1));
    await navigate("plugins");
    await action("Details");
    assert.match(view(), /guard · Worker details/);
    await action("Logs");
    assert.match(view(), /guard · Log tail/);
    await action("Restart", 0, /reject requests/);
    await signIn(config.fleet);
    assert.ok(!pages().includes("console"));
    await navigate("servers");
    assert.equal(buttons("Console").length, 0);
    await signIn(config.shell);
    assert.deepEqual(pages(), ["players", "console"]);
    await navigate("console");
    assert.equal(buttons("Read logs").length, 0);
    assert.equal($('[aria-label="Follow logs"]'), null);
    assert.equal($("pre.logs"), null);
    const target = () => $('[aria-label="Managed server"]');
    assert.equal(target().tagName, "INPUT");
    target().value = "red";
    target().oninput();
    const line = $('[aria-label="Console command"]');
    line.value = "say scoped command";
    await line.closest("form").onsubmit({preventDefault() {}});
    assert.equal($("#failure").textContent, "");
    await signIn(config.logs);
    assert.deepEqual(pages(), ["console", "plugins"]);
    await navigate("console");
    assert.equal(target().tagName, "INPUT");
    assert.equal(target().value, "");
    assert.equal($('[aria-label="Console command"]'), null);
    assert.ok($('[aria-label="Follow logs"]'));
    target().value = "red";
    target().oninput();
    await action("Read logs");
    if (!view().includes("received say scoped command")) {
      $('[aria-label="Follow logs"]').click();
      await until(() => view().includes("received say scoped command"), "log-only read");
    }
    await navigate("plugins");
    assert.ok(!view().includes("guard"));
    const plugin = $('[aria-label="Plugin name"]');
    plugin.value = "guard";
    await plugin.closest("form").onsubmit({preventDefault() {}});
    assert.ok($("#view pre").textContent);
    assert.equal($("#failure").textContent, "");
    await signIn(config.viewer);
    assert.deepEqual(pages(), ["overview","players","metrics","servers","console","files","backups","audit","actions"]);
    assert.match($("#operator").textContent, /red/);
    for (const name of pages()) {
      await navigate(name);
      assert.doesNotMatch(view(), /\bblue\b|\blobby\b|Message everyone|Plugin command|Controller copies/);
      if (name === "files") {
        assert.deepEqual([...$('[aria-label="File location"]').options].map(o => o.text), ["red", "red-2"]);
      }
      if (name === "servers") assert.match(view(), /red-2/);
      if (name === "console") {
        assert.deepEqual([...target().options].map(option => option.value), ["red", "red-2"]);
        assert.ok($('[aria-label="Console command"]') && $('[aria-label="Follow logs"]'));
      }
      if (name === "players") {
        assert.match(view(), /GuestOne/);
        assert.doesNotMatch(view(), /GuestTwo/);
        const search = $('[aria-label="Find player"]');
        const {change} = workbench(w, $);
        change(search, "GuestTwo");
        assert.match(view(), /No players match/);
        change(search, "RED");
        assert.match(view(), /GuestOne/);
      }
    }
    console.log("PASS worker status, restart, console-only, log-only, server-only and scoped operator access");
  } else if (config.suite === "cluster") {
    await navigate("cluster");
    for (const name of ["alpha", "bravo", "charlie", "Membership", "Shared configuration"]) {
      assert.ok(view().includes(name), view());
    }
    assert.equal(buttons("Add learner").length, 1);
    assert.match(view(), /1–80 of 81/);
    assert.match(view(), /Visitor00/);
    assert.doesNotMatch(view(), /Visitor80/);
    await action("Next");
    assert.match(view(), /81–81 of 81/);
    assert.match(view(), /Visitor80/);
    assert.doesNotMatch(view(), /Visitor00/);
    await action("Previous");
    assert.match(view(), /1–80 of 81/);
    await navigate("players");
    const {change} = workbench(w, $);
    async function filterPlayers(text) {
      change($('[aria-label="Find player"]'), text);
      await until(() => !view().includes("Searching…"), "searching the network roster");
      assert.equal($("#failure").textContent, "");
    }
    assert.match(view(), /Visitor00/);
    assert.doesNotMatch(view(), /Visitor80/);
    await action("Next");
    assert.match(view(), /Visitor80/);
    assert.doesNotMatch(view(), /Visitor00/);
    await action("Previous");
    await filterPlayers("vIsItOr80");
    assert.match(view(), /Visitor80/);
    assert.doesNotMatch(view(), /Visitor00/);
    const uuid = $("#view tbody small").textContent;
    await filterPlayers(uuid.toUpperCase());
    assert.match(view(), /Visitor80/);
    await filterPlayers("lObBy");
    await action("Next");
    assert.match(view(), /Visitor80/);
    assert.equal($('[aria-label="Find player"]').value, "lObBy");
    await filterPlayers("unknown & unavailable");
    assert.match(view(), /No players match/);
    console.log("PASS network player navigation and search across scoped and remote rosters");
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
    assert.match(view(), /CPUs/);
    assert.match(view(), /MiB disk free/);
    await action("Plan moves");
    assert.match(view(), /Memory spread/);
    await action("Create here");
    await refreshUntil(() => buttons("Start").length, "remote registration");
    await action("Start");
    await refreshUntil(() => buttons("Restart").length, "remote game running");
    await action("Console");
    assert.match($('[aria-label="Managed server"]').selectedOptions[0].text, /arena · bravo/);
    const input = $('[aria-label="Console command"]');
    input.value = "say hello from the controller";
    await input.closest("form").onsubmit({preventDefault() {}});
    assert.equal($("#failure").textContent, "");
    await refreshUntil(() => view().includes("received say hello from the controller"), "remote console");
    const {appendFileSync, writeFileSync} = require("node:fs");
    const output = $("pre.logs");
    const follow = $('[aria-label="Follow logs"]');
    const first = "a".repeat(65536), second = "é".repeat(32768), last = "z".repeat(65536);
    appendFileSync(config.gameLog, first + second);
    await action("Read logs");
    await until(() => output.textContent === first + second, "two 64 KiB console pages");
    appendFileSync(config.gameLog, last);
    follow.click();
    await until(() => output.textContent === second + last, "128 KiB follow window");
    writeFileSync(config.gameLog, "new generation\n");
    await until(() => output.textContent === "new generation\n", "truncated log reset");
    follow.click();
    const command = $('[aria-label="Console command"]');
    command.value = "é".repeat(2049);
    await command.closest("form").onsubmit({preventDefault() {}});
    assert.match($("#failure").textContent, /4096 UTF-8 bytes/);
    console.log("PASS remote cursor pagination, 128 KiB log follow and truncation");
    console.log("PASS host telemetry, move preview, remote creation and console, Git sync and download");
  } else if (config.suite === "backups") {
    await navigate("backups");
    assert.match(view(), /S3 snapshots/);
    const copies = config.s3Only ? 1 : 2;
    assert.equal(buttons("Restore").length, copies);
    if (config.s3Only) {
      assert.doesNotMatch(view(), /Local snapshots/);
      assert.equal(buttons("Upload").length, 0);
    } else {
      assert.match(view(), /Local snapshots/);
      await action("Upload", 0, /remote snapshots/);
      await refreshUntil(() => buttons("Refresh list").length, "upload");
    }
    await action("Refresh list");
    await refreshUntil(() => buttons("Restore").length === copies, "S3 listing");
    await action("Restore", copies - 1, /S3 snapshot/);
    console.log(config.s3Only ? "PASS S3-only catalog, refresh and restore" :
      "PASS local and remote catalogs, upload, refresh and S3 restore request");
  } else {
    throw Error("Unknown scenario");
  }
  await $("#leave").onclick();
}

async function parityTest(w, $) {
  const {click, find, change} = workbench(w, $);
  const input = label => $('[aria-label="' + label + '"]');
  async function login(token, page) {
    if ($("#gate").hidden) await $("#leave").onclick();
    $("#token").value = token;
    await $("#login").onsubmit({preventDefault() {}});
    assert.equal($("#login-error").textContent, "");
    if (w.location.hash !== "#" + page) $('nav a[href="#' + page + '"]').click();
    await until(() => !$("#refresh").disabled && $("#updated").textContent, "permissions page " + page);
    assert.equal($("#failure").textContent, "");
  }

  await login(config.reader, "perms");
  for (const label of ["Preview changes", "Force sync", "Add node", "New node", "Up", "Delete track"]) {
    assert.ok(!find(label), "Read-only operator can see " + label);
  }
  assert.ok(!$("#view .definition-form"));
  assert.equal($(".inheritance").getAttribute("aria-label"), "Group inheritance");
  await click("staff");
  assert.ok($(".group-inspector").textContent.includes("example.use"));
  assert.equal(input("Expand staff").getAttribute("aria-expanded"), "false");
  await click("+");
  assert.ok(find("senior"));
  await click("senior");
  assert.ok($(".group-inspector").textContent.includes("staff"));
  change(input("Find a group"), "senior");
  assert.equal(w.document.querySelectorAll(".group-name").length, 1);
  change(input("Find a permission user"), "senior");
  change(input("Inspector contexts"), "server=lobby");
  change(input("Permission to check"), "example.use");
  await click("Inspect");
  const results = () => $(".compiled-results").textContent;
  assert.ok(results().includes("Allowed") && results().includes("group:staff"), results());
  assert.ok(results().includes("blue") && results().includes("won"), results());
  change(input("Inspector contexts"), "server=games");
  await click("Inspect permissions");
  assert.ok(results().includes("Denied"), results());
  change(input("Filter by actor"), "missing-actor");
  assert.match($("#view").textContent, /No matching changes/);
  change(input("Filter by actor"), "operator:web");
  change(input("Filter by subject"), "staff");
  await click("Compare");
  assert.match($(".change-comparison").textContent, /BeforeAfter/);
  assert.match($(".change-comparison").textContent, /example\.use/);
  assert.match($(".change-comparison").textContent, /"weight": 4/);
  change(input("Filter by revision"), "9999999");
  assert.match($("#view").textContent, /No matching changes/);

  await login(config.editor, "perms");
  assert.ok(find("Force sync") && find("Preview changes"));
  assert.equal($(".rank-order li span").textContent, "default");
  await click("Down");
  assert.equal($(".rank-order li span").textContent, "staff");
  await click("Down");
  assert.equal($(".rank-order li span").textContent, "default");
  await click("staff");
  await click("New node");
  change(input("Node key"), "example.more");
  change(input("Node contexts"), "server=lobby");
  change(input("Node expiry"), "7d");
  await click("Add node");
  assert.match($(".group-inspector").textContent, /example.more/);
  const edit = [...w.document.querySelectorAll(".group-inspector tr")].find(row => row.textContent.includes("example.more"));
  edit.querySelector("button").click();
  change(input("Node contexts"), "server=games");
  await click("Save node");
  const moved = [...w.document.querySelectorAll(".group-inspector tr")].filter(row => row.textContent.includes("example.more"));
  assert.equal(moved.length, 1);
  assert.match(moved[0].textContent, /server=games/);
  await click("Inspect");
  await click("Demote");
  await click("Inspect permissions");
  assert.match(results(), /Primary groupstaff/);
  await click("Promote");
  await click("Inspect permissions");
  assert.match(results(), /Primary groupsenior/);
  change(input("New track name"), "trial");
  await click("Create track");
  change(input("Append group to trial"), "staff");
  await click("Append");
  assert.equal(w.document.querySelectorAll(".rank-order")[1].firstChild.firstChild.textContent, "staff");
  await login(config.deployer, "config");
  assert.match($("#view").textContent, /Revision history/);
  assert.ok(!find("View") && !find("Restore") && !$("textarea"));

  await login(config.extension, "extensions");
  change(input("Extension path"), "/ext/html");
  await click("Send request");
  assert.equal($(".extension-reply pre").textContent, "<p>Hi</p>");
  assert.equal($(".extension-reply p"), null);
  change(input("Extension path"), "/ext/../api/access");
  find("Send request").click();
  await until(() => $("#failure").textContent, "reject normalized API path");
  assert.match($("#failure").textContent, /Enter an \/ext path/);
  change(input("Extension path"), "/ext/method");
  change(input("HTTP method"), "PATCH");
  await click("Send request");
  assert.equal($(".extension-reply pre").textContent, "PATCH");
  console.log("PASS permission tree, inspection, tracks, node changes, activity, deploy and safe Lua responses");
}

async function brandedStatus(w, $) {
  await until(() => $("#checked").textContent.length > 0, "branded public status");
  assert.equal(w.document.title, "Network status · Example & Co");
  assert.equal($("#brand").textContent, "Example & Co");
  assert.equal($("#incident").textContent, "Maintenance <Sunday>");
  assert.equal($("#links a").href, "https://discord.gg/example");
  assert.equal($("#status").style.getPropertyValue("--brand-accent"), "#ff6a00");
  assert.equal($("#servers").hidden, false);
  assert.equal($("#server-list strong").firstChild.textContent, "Survival <1>");
  assert.equal($("#server-list strong small").textContent, "Minecraft 1.21.11");
  assert.equal($("#server-list .pill").textContent, "Unknown");
  assert.equal($("#server-list").children.length, 1);
  assert.ok($("#metrics").hidden && $("#listeners").hidden && $("#prometheus").hidden);
  assert.equal($("#incident").children.length, 0);
  console.log("PASS branded and filtered status page");
}

async function extensionOnly(w, $) {
  const {click, change} = workbench(w, $);
  $("#token").value = config.extension;
  await $("#login").onsubmit({preventDefault() {}});
  assert.equal($("#login-error").textContent, "");
  assert.equal(w.location.hash, "#extensions");
  assert.equal(w.document.querySelectorAll("nav a").length, 1);
  change($('[aria-label="Extension path"]'), "/ext/who");
  await click("Send request");
  assert.equal($(".extension-reply pre").textContent, "extension|extensions,read");
  console.log("PASS extension console with the operator API disabled");
}

async function statusTest(w, $) {
  await until(() => $("#checked").textContent.length > 0, "public status");
  assert.equal($("#health").textContent, "Proxy running");
  assert.equal($("#players").textContent, "0");
  assert.equal($("#available").textContent, "Unmonitored");
  const live = w.fetch;
  w.fetch = async () => { throw Error("offline"); };
  w.document.dispatchEvent(new w.Event("visibilitychange"));
  await until(() => $("#health").textContent === "Status unavailable", "network loss");
  assert.equal($("#players").textContent, "—");
  w.fetch = live;
  w.document.dispatchEvent(new w.Event("visibilitychange"));
  await until(() => $("#health").textContent === "Proxy running", "status recovery");
  assert.equal($("#available").textContent, "Unmonitored");
  console.log("PASS public status, simulated network loss and live refresh");
}

(async () => {
  if (config.suite === "basic") {
    if (process.env.RIFT_TEST_CHROMIUM) await layoutTest(process.env.RIFT_TEST_CHROMIUM);
    await visit(config.web, "/app.js", consoleTest);
    await savedSignIn();
    await visit(config.status, "/status.js", statusTest);
  } else if (config.suite === "fileReload") {
    await visit(config.web, "/app.js", fileReloadTest);
  } else if (config.suite === "parity") {
    await visit(config.web, "/app.js", parityTest);
    await visit(config.status, "/status.js", brandedStatus);
    if (process.env.RIFT_TEST_CHROMIUM) await layoutTest(process.env.RIFT_TEST_CHROMIUM);
  } else if (config.suite === "extensionOnly") {
    await visit(config.web, "/app.js", extensionOnly);
  } else {
    await visit(config.web, "/app.js", connectedTest);
  }
  console.log("PASS dashboard assets from a running proxy in jsdom");
})().catch(err => { console.error(err); process.exitCode = 1; });
