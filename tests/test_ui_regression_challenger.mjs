import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import { createRequire } from "node:module";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright-core");

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

function findBrowserExecutable() {
  const candidates = [
    process.env.CHROME_PATH,
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
  ].filter(Boolean);
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error("Neither Chrome nor Edge executable was found");
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      const port = addr && typeof addr === "object" ? addr.port : 0;
      srv.close(() => resolve(port));
    });
  });
}

async function waitForServer(baseUrl, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${baseUrl}/api/status`);
      if (res.ok) return;
    } catch (_) {}
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error("Server startup timed out");
}

async function startServer() {
  const port = await getFreePort();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "decision_ui_reg_"));
  const proc = spawn(
    path.join(ROOT, ".venv", "Scripts", "python.exe"),
    ["-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", String(port)],
    {
      cwd: ROOT,
      env: {
        ...process.env,
        DECISION_DB_PATH: path.join(tmpDir, "decision.db"),
        AUTH_MODE: "sandbox",
        STRIPE_MODE: "sandbox",
        PYTHONUTF8: "1",
      },
      stdio: "ignore",
    }
  );
  const baseUrl = `http://127.0.0.1:${port}`;
  await waitForServer(baseUrl);
  return {
    baseUrl,
    async stop() {
      if (!proc.killed) {
        proc.kill();
        await new Promise((r) => setTimeout(r, 400));
      }
      fs.rmSync(tmpDir, { recursive: true, force: true });
    },
  };
}

async function assertNoOverlapOrOverflow(page, label) {
  await page.waitForTimeout(300);
  const report = await page.evaluate(() => {
    const canvas = document.querySelector(".chain-canvas");
    const canvasRect = canvas ? canvas.getBoundingClientRect() : null;
    const nodes = canvas
      ? Array.from(canvas.querySelectorAll(".chain-node")).map((el) => {
          const r = el.getBoundingClientRect();
          return { id: el.getAttribute("data-node-id"), left: r.left, right: r.right, top: r.top, bottom: r.bottom };
        })
      : [];
    const labels = canvas
      ? Array.from(canvas.querySelectorAll(".chain-edge-label")).map((el) => {
          const r = el.getBoundingClientRect();
          return { text: el.textContent, left: r.left, right: r.right, top: r.top, bottom: r.bottom };
        })
      : [];
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      canvasRect,
      nodes,
      labels,
    };
  });

  assert.ok(
    report.scrollWidth <= report.innerWidth,
    `${label}: horizontal overflow scrollWidth=${report.scrollWidth} > innerWidth=${report.innerWidth}`
  );

  const overlap = (a, b, tol = 1) =>
    a.left < b.right - tol && a.right - tol > b.left && a.top < b.bottom - tol && a.bottom - tol > b.top;

  for (const lbl of report.labels) {
    for (const node of report.nodes) {
      assert.ok(
        !overlap(lbl, node, 1),
        `${label}: edge label "${lbl.text}" overlaps node ${node.id}`
      );
    }
  }
}

async function run() {
  const server = await startServer();
  const browser = await chromium.launch({
    executablePath: findBrowserExecutable(),
    headless: true,
    args: ["--no-sandbox", "--disable-gpu"],
  });

  try {
    const context = await browser.newContext({ locale: "en-US", viewport: { width: 1024, height: 768 } });
    const page = await context.newPage();
    await page.route("**/api/decide/stream", async (route) => {
      const req = route.request();
      const parsed = JSON.parse(req.postData() || "{}");
      parsed.force_demo = true;
      await route.continue({ postData: JSON.stringify(parsed) });
    });

    await page.goto(server.baseUrl, { waitUntil: "networkidle" });
    await page.locator("#authTriggerBtn").click();
    await page.locator("#sandboxLoginBtn").click();
    await page.waitForSelector("#accountTriggerBtn", { state: "visible" });

    // Regression 1: Narrow desktop (1024x768) DAG geometry must not overlap edge labels onto branch cards
    await page.fill("#promptInput", "Should we build a custom backend or use managed cloud services for our MVP?");
    await page.locator("#runBtn").click();
    await page.waitForSelector("#decisionAnswer.visible", { timeout: 20000 });
    await assertNoOverlapOrOverflow(page, "Narrow Desktop 1024x768 DAG");

    // Regression 2: Long unbroken prompt (1950 chars) must not cause horizontal overflow on 1024x768 or 390x844
    await page.locator("#sessionNewBtn").click();
    const longPrompt = ("Evaluate " + "unbrokenverylongidentifiersegment".repeat(30)).slice(0, 1950);
    await page.fill("#promptInput", longPrompt);
    await page.locator("#runBtn").click();
    await page.waitForSelector("#decisionAnswer.visible", { timeout: 20000 });
    await assertNoOverlapOrOverflow(page, "1024x768 Long Unbroken Prompt");

    await page.setViewportSize({ width: 390, height: 844 });
    await assertNoOverlapOrOverflow(page, "390x844 Long Unbroken Prompt");

    await context.close();
  } finally {
    await browser.close();
    await server.stop();
  }

  console.log("PASS test_ui_regression_challenger.mjs");
}

run().catch((err) => {
  console.error("FAIL test_ui_regression_challenger.mjs:", err);
  process.exit(1);
});
