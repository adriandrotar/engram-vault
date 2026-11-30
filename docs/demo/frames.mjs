// Films scene.html frame by frame in headless Chrome, through the DevTools protocol (no packages needed: Node 22+).
// node frames.mjs <chrome> <scene url> <out dir> <fps>  →  out/00000.png … at 1920x1080
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const [chrome, url, out, fpsArg] = process.argv.slice(2);
if (!chrome || !url || !out || !fpsArg) {
  console.error("usage: node frames.mjs <chrome> <scene url> <out dir> <fps>");
  process.exit(2);
}
const fps = Number(fpsArg);
const profile = mkdtempSync(join(tmpdir(), "engram-demo-"));
const browser = spawn(chrome, ["--headless=new", "--hide-scrollbars", "--remote-debugging-port=0", `--user-data-dir=${profile}`,
  "--window-size=960,540", "--allow-file-access-from-files", "about:blank"], { stdio: ["ignore", "ignore", "pipe"] });

// Chrome writes to its profile until it has exited, so the profile goes only after that.
const shutdown = async () => {
  if (browser.exitCode === null) { browser.kill(); await once(browser, "exit"); }
  rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
};
try {

const port = await new Promise((resolve, reject) => {
  let log = "";
  browser.stderr.on("data", chunk => {
    log += chunk;
    const found = log.match(/DevTools listening on ws:\/\/[^:]+:(\d+)\//);
    if (found) resolve(found[1]);
  });
  browser.on("exit", code => reject(new Error(`Chrome exited (${code}) before it was ready:\n${log}`)));
});
const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const page = pages.find(p => p.type === "page");
if (!page) throw new Error("Chrome opened no page");

const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
let next = 0;
const waiting = new Map();
ws.onmessage = event => {
  const msg = JSON.parse(event.data);
  const done = waiting.get(msg.id);
  if (!done) return;
  waiting.delete(msg.id);
  msg.error ? done.reject(new Error(`${done.method}: ${msg.error.message}`)) : done.resolve(msg.result);
};
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++next;
  waiting.set(id, { resolve, reject, method });
  ws.send(JSON.stringify({ id, method, params }));
});
const evaluate = async expression => {
  const { result, exceptionDetails } = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  if (exceptionDetails) throw new Error(`in the scene: ${exceptionDetails.exception?.description ?? exceptionDetails.text}`);
  return result.value;
};

await send("Page.enable");
await send("Emulation.setDeviceMetricsOverride", { width: 960, height: 540, deviceScaleFactor: 2, mobile: false });
const loaded = new Promise(resolve => { const id = setInterval(async () => {
  if (await evaluate("document.readyState === 'complete' && !!window.ready").catch(() => false)) { clearInterval(id); resolve(); }
}, 100); });
await send("Page.navigate", { url });
await loaded;
await evaluate("window.ready");
const loadedFonts = await evaluate("[...document.fonts].filter(f => f.status === 'loaded').map(f => f.family)");
if (loadedFonts.length !== 3) throw new Error(`fonts loaded: ${loadedFonts.join(", ") || "none"}; the three woff2 files must be in the fonts folder`);

const duration = await evaluate("window.DURATION");
const count = Math.round(duration / 1000 * fps);
for (let i = 0; i < count; i++) {
  await evaluate(`render(${(i * 1000) / fps}); new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))`);
  const { data } = await send("Page.captureScreenshot", { format: "png" });
  writeFileSync(join(out, String(i).padStart(5, "0") + ".png"), Buffer.from(data, "base64"));
  if (i % 50 === 0) process.stdout.write(`frame ${i}/${count}\n`);
}
ws.close();
} finally {
  await shutdown();
}
