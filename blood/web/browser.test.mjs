#!/usr/bin/env node
// End-to-end smoke test for bsh.web: serves the built Wasm and host.js to a
// real headless Chromium, renders a DOM UI, clicks a Blood-listened button,
// and checks the incremental text update that crosses Wasm.
import { createServer } from "node:http";
import { readFile, mkdtemp, rm } from "node:fs/promises";
import { spawn } from "node:child_process";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const wasmPath = resolve(process.argv[2] ?? process.env.BSH_WEB_WASM ?? join(here, "bsh-web.wasm"));
const hostSource = await readFile(join(here, "host.js"), "utf8");
const wasmBytes = await readFile(wasmPath);

const page = `<!doctype html><meta charset="utf-8">
<body style="margin:0">
<div id="app" style="position:relative;width:320px;height:240px"></div>
<pre id="result" data-status="running"></pre>
<script type="module">
import { loadWeb, mountDom } from "/host.js";
const result = document.getElementById("result");
const log = [];
const assert = (cond, message) => {
  if (!cond) throw new Error(message);
  log.push("ok: " + message);
};
try {
  const web = await loadWeb("/web.wasm");
  const surface = web.open(320, 240);
  const container = document.getElementById("app");
  let count = 0;
  let eventError = null;
  let pressed = 0;
  const applied = [];
  let mounter;
  mounter = mountDom(container, surface, {
    onEvent(event) {
      try {
        pressed += 1;
        assert(event && event.type === "press" && event.id === 4, "press event crossed Wasm");
        count += 1;
        assert(surface.text(3, "Count: " + count) === 0, "incremental text staged");
        assert(surface.commit() === 0, "incremental commit succeeded: " + surface.takeError());
        const batch = surface.takeBatch();
        applied.push(batch);
        mounter.apply(batch);
      } catch (error) {
        eventError = error;
      }
    },
    onError(status, message) { eventError = new Error(status + ": " + message); },
  });
  const must = (status, what) => {
    if (status !== 0) throw new Error(what + ": " + surface.takeError());
  };

  must(surface.create(2, "view"), "create root view");
  must(surface.style(2, {
    width: "100%", height: "100%", backgroundColor: "#f0f0f0",
    padding: 12, gap: 10, flexDirection: "column",
  }), "style root view");
  must(surface.create(3, "text"), "create count text");
  must(surface.text(3, "Count: 0"), "initial text");
  must(surface.style(3, { fontSize: 24, color: "#111111" }), "style count text");
  must(surface.testId(3, "count"), "count test id");
  must(surface.label(3, "Count label 😀"), "count label");
  must(surface.create(4, "view"), "create button");
  must(surface.style(4, {
    width: 120, height: 40, backgroundColor: "#00aa00", borderRadius: 8,
    justifyContent: "center", alignItems: "center",
  }), "style button");
  must(surface.press(4, true), "button listens for press");
  must(surface.testId(4, "inc"), "button test id");
  must(surface.create(5, "text"), "create button label");
  must(surface.text(5, "Increment"), "button label text");
  must(surface.style(5, { fontSize: 16, color: "#ffffff" }), "style button label");
  must(surface.insert(2, 3, 0), "insert count text");
  must(surface.insert(4, 5, 0), "insert button label");
  must(surface.insert(2, 4, 0), "insert button");
  must(surface.insert(1, 2, 0), "insert root view");
  must(surface.commit(), "initial commit");
  const initial = surface.takeBatch();
  assert(initial.some(i => i[0] === "c" && i[1] === 2 && i[2] === "view"), "initial batch creates view");
  assert(initial.some(i => i[0] === "css"), "initial batch defines CSS classes");
  assert(initial.some(i => i[0] === "e" && i[1] === 4 && i[2].includes("onPress")), "initial batch attaches press listener");
  mounter.apply(initial);

  const countEl = container.querySelector('[data-testid="count"]');
  const buttonEl = container.querySelector('[data-testid="inc"]');
  assert(countEl && countEl.textContent === "Count: 0", "initial text rendered in DOM");
  assert(buttonEl && buttonEl.textContent === "Increment", "button label rendered in DOM");
  assert(countEl.getAttribute("aria-label") === "Count label 😀", "UTF-8 label reaches aria-label");
  const csButton = getComputedStyle(buttonEl);
  assert(csButton.backgroundColor === "rgb(0, 170, 0)", "background style applied: " + csButton.backgroundColor);
  assert(csButton.borderRadius === "8px", "radius style applied: " + csButton.borderRadius);
  const countRun = countEl.querySelector(".nsh-run");
  assert(countRun && getComputedStyle(countRun).fontSize === "24px", "text font size applied: " + (countRun ? getComputedStyle(countRun).fontSize : "missing run span"));
  const viewEl = container.querySelector('[data-node-id="2"]');
  assert(viewEl && getComputedStyle(viewEl).position === "absolute", "views are absolute frames");
  const buttonRect = buttonEl.getBoundingClientRect();
  const rootRect = container.getBoundingClientRect();
  assert(Math.round(buttonRect.width) === 120 && Math.round(buttonRect.height) === 40, "frame sizes reach DOM: " + buttonRect.width + "x" + buttonRect.height);
  assert(Math.round(buttonRect.left - rootRect.left) === 12, "nested frame offset reaches DOM: " + (buttonRect.left - rootRect.left));
  assert(buttonRect.top - rootRect.top > 12, "button follows text in column layout");
  const beforeCount = countEl;
  const beforeButton = buttonEl;

  buttonEl.click();
  assert(!eventError, "event handler succeeded: " + (eventError && eventError.stack || eventError));
  assert(pressed === 1, "one press event reached the controller");
  assert(countEl === container.querySelector('[data-testid="count"]'), "count element is stable");
  assert(buttonEl === container.querySelector('[data-testid="inc"]'), "button element is stable");
  assert(countEl.textContent === "Count: 1", "text updated in DOM in place: " + countEl.textContent);
  assert(applied.length === 1, "one incremental batch applied");
  assert(applied[0].some(i => i[0] === "t" && i[1] === 3), "incremental batch carries text update");
  assert(!applied[0].some(i => i[0] === "c" || i[0] === "i" || i[0] === "r" || i[0] === "d"), "incremental batch does not remount views");

  // Structured StyleValue packets (list/object/null) cross the host encoder.
  assert(surface.style(3, {
    transform: [{ translateX: 4 }, { rotateY: "45deg" }],
    boxShadow: [{ x: 0, y: 2, blur: 4, color: "currentColor" }],
    color: null,
  }) === 0, "structured style values accepted: " + surface.takeError());
  surface.discard();
  assert(surface.pendingLength() === 0, "discarded structured style operation");

  // Validation: malformed style leaves pending queue untouched.
  const pendingBefore = surface.pendingLength();
  assert(surface.style(3, { notAStyleProp: 1 }) !== 0, "invalid style rejected");
  assert(surface.takeError().includes("notAStyleProp"), "style error names property");
  assert(surface.pendingLength() === pendingBefore, "invalid style did not stage an operation");

  // Transactional renderer validation: duplicate create rejects whole batch.
  assert(surface.create(3, "view") === 0, "invalid op staged for transactional check");
  assert(surface.commit() !== 0, "duplicate id commit rejected");
  assert(surface.takeError().length > 0, "render error reported");
  assert(surface.pendingLength() === 0, "failed commit clears pending batch");
  assert(countEl.textContent === "Count: 1", "failed commit left tree untouched");

  // Non-pressable node is rejected by Blood's press event boundary.
  assert(surface.pressEvent(3) !== 0, "non-pressable event rejected");
  assert(surface.takeError().includes("does not accept presses"), "press error is specific");

  // Resize relayouts frames and emits changed frames only.
  assert(surface.resize(400, 150) === 0, "resize committed: " + surface.takeError());
  const resized = surface.takeBatch();
  mounter.apply(resized);
  assert(resized.some(i => i[0] === "f" && i[1] === 2 && i[4] === 400), "resize emitted new frame");
  assert(getComputedStyle(container.querySelector('[data-node-id="2"]')).width === "400px", "resized frame applied to DOM");

  assert(surface.testId(4, "inc") === 0, "test id can repeat for manual staging");
  surface.discard();
  assert(surface.close() === 0, "surface closes");
  result.dataset.status = "pass";
  result.textContent = log.join("\\n");
} catch (error) {
  result.dataset.status = "fail";
  result.textContent = (error && error.stack) || String(error);
}
</script></body>`;

const server = createServer((req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (url.pathname === "/") {
    res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
    res.end(page);
  } else if (url.pathname === "/host.js") {
    res.writeHead(200, { "content-type": "text/javascript; charset=utf-8" });
    res.end(hostSource);
  } else if (url.pathname === "/web.wasm") {
    res.writeHead(200, { "content-type": "application/wasm" });
    res.end(wasmBytes);
  } else {
    res.writeHead(404);
    res.end("not found");
  }
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const port = server.address().port;
const profile = await mkdtemp(join(tmpdir(), "bsh-web-chromium-"));
const chromium = process.env.CHROMIUM || "chromium";
const args = [
  "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
  `--user-data-dir=${profile}`, "--virtual-time-budget=10000", "--dump-dom",
  `http://127.0.0.1:${port}/`,
];
try {
  const child = spawn(chromium, args, { stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "", stderr = "";
  child.stdout.on("data", d => { stdout += d; });
  child.stderr.on("data", d => { stderr += d; });
  const code = await new Promise((resolve, reject) => {
    child.on("error", reject);
    child.on("close", resolve);
  });
  const match = stdout.match(/<pre id="result" data-status="(pass|fail)">([\s\S]*?)<\/pre>/);
  if (!match || match[1] !== "pass") {
    if (stderr) console.error(stderr);
    if (match) console.error(match[2].replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&"));
    else console.error(stdout.slice(0, 4000));
    console.error(`browser test failed (chromium exit ${code})`);
    process.exitCode = 1;
  } else {
    console.log(match[2].replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&"));
    console.log("ok: browser end-to-end test");
  }
} finally {
  server.close();
  await rm(profile, { recursive: true, force: true });
}
