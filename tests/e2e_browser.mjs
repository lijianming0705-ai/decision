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
  throw new Error("Neither Chrome nor Edge executable was found on this machine");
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
    } catch (_) {
      // retry
    }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error(`Timed out waiting for Decision server at ${baseUrl}`);
}

async function startUvicornServer() {
  const port = await getFreePort();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "decision_e2e_"));
  const dbPath = path.join(tmpDir, "decision.db");
  const pythonExe = path.join(ROOT, ".venv", "Scripts", "python.exe");

  const env = {
    ...process.env,
    DECISION_DB_PATH: dbPath,
    AUTH_MODE: "sandbox",
    STRIPE_MODE: "sandbox",
    ALLOW_CUSTOM_AGY_BINARY: "false",
    PYTHONUTF8: "1",
  };
  delete env.GOOGLE_CLIENT_ID;
  delete env.GOOGLE_CLIENT_SECRET;
  delete env.STRIPE_SECRET_KEY;

  const logs = [];
  const proc = spawn(pythonExe, ["-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", String(port)], {
    cwd: ROOT,
    env,
    stdio: ["ignore", "pipe", "pipe"],
  });
  proc.stdout.on("data", (d) => logs.push(d.toString()));
  proc.stderr.on("data", (d) => logs.push(d.toString()));

  const baseUrl = `http://127.0.0.1:${port}`;
  try {
    await waitForServer(baseUrl);
  } catch (err) {
    proc.kill();
    throw new Error(`${err.message}\nServer logs:\n${logs.join("")}`);
  }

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

async function assertNoHorizontalOverflow(page, contextLabel) {
  const dims = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  assert.ok(
    dims.scrollWidth <= dims.innerWidth,
    `Horizontal overflow in ${contextLabel}: scrollWidth=${dims.scrollWidth} > innerWidth=${dims.innerWidth}`
  );
}

async function assertChainGeometry(page, { expectStacked, label }) {
  // Wait for RAF edge redraw to settle
  await page.waitForTimeout(250);

  const report = await page.evaluate((stackedExpected) => {
    const canvas = document.querySelector(".chain-canvas");
    if (!canvas) return { error: "Missing .chain-canvas" };
    const canvasRect = canvas.getBoundingClientRect();
    const isStackedClass = canvas.classList.contains("stacked-mode");

    const nodes = Array.from(canvas.querySelectorAll(".chain-node")).map((el) => {
      const r = el.getBoundingClientRect();
      const titleEl = el.querySelector(".chain-node-title");
      return {
        id: el.getAttribute("data-node-id"),
        kind: el.classList.contains("kind-branch") ? "branch" : el.className,
        isWinner: el.classList.contains("is-winner"),
        left: r.left,
        right: r.right,
        top: r.top,
        bottom: r.bottom,
        width: r.width,
        height: r.height,
        titleClipped: titleEl ? titleEl.scrollWidth > titleEl.clientWidth + 2 : false,
      };
    });

    const labels = Array.from(canvas.querySelectorAll(".chain-edge-label")).map((el) => {
      const r = el.getBoundingClientRect();
      return {
        text: el.textContent,
        left: r.left,
        right: r.right,
        top: r.top,
        bottom: r.bottom,
        width: r.width,
        height: r.height,
        clipped: el.scrollWidth > el.clientWidth + 2,
      };
    });

    const paths = Array.from(canvas.querySelectorAll("svg.chain-edges path.chain-edge-path")).map((p) => ({
      d: p.getAttribute("d") || "",
      selected: p.classList.contains("selected"),
    }));

    const tiers = [1, 2, 3, 4].map((t) => Boolean(canvas.querySelector(`.chain-tier[data-tier="${t}"]`)));

    return {
      canvasRect: {
        left: canvasRect.left,
        right: canvasRect.right,
        top: canvasRect.top,
        bottom: canvasRect.bottom,
      },
      isStackedClass,
      stackedExpected,
      tiers,
      nodes,
      labels,
      paths,
    };
  }, expectStacked);

  assert.equal(report.error, undefined, report.error);
  assert.deepEqual(report.tiers, [true, true, true, true], `${label}: all 4 chain tiers must be rendered`);
  assert.equal(report.isStackedClass, expectStacked, `${label}: stacked-mode class mismatch`);

  const branches = report.nodes.filter((n) => n.kind === "branch");
  assert.ok(branches.length >= 2, `${label}: expected >=2 branch nodes`);
  assert.equal(
    branches.filter((b) => b.isWinner).length,
    1,
    `${label}: expected exactly 1 winning branch`
  );
  assert.ok(report.paths.length >= 4, `${label}: expected >=4 SVG edge paths`);

  const boxesOverlap = (a, b, tol = 0) =>
    a.left < b.right - tol &&
    a.right - tol > b.left &&
    a.top < b.bottom - tol &&
    a.bottom - tol > b.top;

  // 1. Node-to-node zero overlap & containment + zero text clipping
  for (let i = 0; i < report.nodes.length; i++) {
    const n = report.nodes[i];
    assert.ok(!n.titleClipped, `${label}: node ${n.id} title text clipped`);
    assert.ok(
      n.left >= report.canvasRect.left - 1 &&
        n.right <= report.canvasRect.right + 1 &&
        n.top >= report.canvasRect.top - 1 &&
        n.bottom <= report.canvasRect.bottom + 1,
      `${label}: node ${n.id} extends outside .chain-canvas`
    );
    for (let j = i + 1; j < report.nodes.length; j++) {
      assert.ok(
        !boxesOverlap(n, report.nodes[j], 1),
        `${label}: nodes ${n.id} and ${report.nodes[j].id} overlap`
      );
    }
  }

  // 2. Edge labels: zero overlap with any node, zero overlap with other labels, zero clipping, within canvas
  for (let i = 0; i < report.labels.length; i++) {
    const lbl = report.labels[i];
    assert.ok(!lbl.clipped, `${label}: edge label "${lbl.text}" clipped`);
    assert.ok(
      lbl.left >= report.canvasRect.left - 1 &&
        lbl.right <= report.canvasRect.right + 1 &&
        lbl.top >= report.canvasRect.top - 1 &&
        lbl.bottom <= report.canvasRect.bottom + 1,
      `${label}: edge label "${lbl.text}" outside .chain-canvas`
    );
    for (const node of report.nodes) {
      assert.ok(
        !boxesOverlap(lbl, node, 1),
        `${label}: edge label "${lbl.text}" overlaps node ${node.id}`
      );
    }
    for (let j = i + 1; j < report.labels.length; j++) {
      assert.ok(
        !boxesOverlap(lbl, report.labels[j], 1),
        `${label}: edge label "${lbl.text}" overlaps "${report.labels[j].text}"`
      );
    }
  }

  // 3. On mobile stacked mode, verify side-gutter Bezier control points clear branch card interiors
  if (expectStacked) {
    const branchLeftMin = Math.min(...branches.map((b) => b.left - report.canvasRect.left));
    const branchRightMax = Math.max(...branches.map((b) => b.right - report.canvasRect.left));
    const leftGutterCurves = report.paths.filter((p) => {
      const m = p.d.match(/^M\s+([\d.]+)\s+[\d.]+\s+C\s+([\d.]+)\s+/);
      return m && Number(m[2]) < branchLeftMin;
    });
    const rightGutterCurves = report.paths.filter((p) => {
      const m = p.d.match(/^M\s+([\d.]+)\s+[\d.]+\s+C\s+([\d.]+)\s+/);
      return m && Number(m[2]) > branchRightMax;
    });
    assert.ok(
      leftGutterCurves.length >= branches.length,
      `${label}: expected left-gutter Bezier paths for stacked Tier 2 branches`
    );
    assert.ok(
      rightGutterCurves.length >= 1,
      `${label}: expected right-gutter Bezier path from selected branch to risk_roi`
    );
  }
}

async function run() {
  const executablePath = findBrowserExecutable();
  const server = await startUvicornServer();
  const browser = await chromium.launch({
    executablePath,
    headless: true,
    args: ["--no-sandbox", "--disable-gpu"],
  });

  const consoleErrors = [];
  const pageErrors = [];
  const badResponses = [];
  let allowIntentional402 = false;

  const attachDiagnostics = (page) => {
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        // Ignore the browser's automatic console log for intentional 402 declined-card test
        if (allowIntentional402 && msg.text().includes("402")) return;
        consoleErrors.push(msg.text());
      }
    });
    page.on("pageerror", (err) => pageErrors.push(err.message || String(err)));
    page.on("response", (res) => {
      if (res.status() >= 400) {
        if (allowIntentional402 && res.url().includes("/api/billing/checkout/complete-sandbox") && res.status() === 402) {
          return;
        }
        badResponses.push(`${res.status()} ${res.url()}`);
      }
    });
  };

  try {
    // 1. Browser locale auto-detection & ?lang= override
    {
      const jaCtx = await browser.newContext({ locale: "ja-JP", viewport: { width: 1280, height: 800 } });
      const jaPage = await jaCtx.newPage();
      attachDiagnostics(jaPage);
      await jaPage.goto(server.baseUrl, { waitUntil: "networkidle" });
      assert.equal(await jaPage.evaluate(() => document.documentElement.lang), "ja");
      assert.equal(await jaPage.locator("#localeSelect").inputValue(), "ja");
      await jaCtx.close();

      const twCtx = await browser.newContext({ locale: "zh-TW", viewport: { width: 1280, height: 800 } });
      const twPage = await twCtx.newPage();
      attachDiagnostics(twPage);
      await twPage.goto(server.baseUrl, { waitUntil: "networkidle" });
      assert.equal(await twPage.evaluate(() => document.documentElement.lang), "zh-TW");
      await twPage.goto(`${server.baseUrl}/?lang=ko`, { waitUntil: "networkidle" });
      assert.equal(await twPage.evaluate(() => document.documentElement.lang), "ko");
      await twCtx.close();
    }

    // 2. Full Desktop (1280x800) + Mobile (390x844) end-to-end flow
    const context = await browser.newContext({
      locale: "en-US",
      viewport: { width: 1280, height: 800 },
    });
    await context.route("**/api/decide/stream", async (route) => {
      const req = route.request();
      if (req.method() === "POST") {
        try {
          const payload = JSON.parse(req.postData() || "{}");
          payload.force_demo = true;
          await route.continue({ postData: JSON.stringify(payload) });
          return;
        } catch (_) {
          // fall through to unmodified continue
        }
      }
      await route.continue();
    });
    const page = await context.newPage();
    attachDiagnostics(page);

    await page.goto(server.baseUrl, { waitUntil: "networkidle" });
    await assertNoHorizontalOverflow(page, "Desktop Landing");

    // Verify Decision logo & favicon metadata
    const brandCheck = await page.evaluate(() => {
      const imgs = Array.from(document.querySelectorAll("img.brand-logo, img.hero-logo"));
      const icon = document.querySelector('link[rel="icon"]');
      const apple = document.querySelector('link[rel="apple-touch-icon"]');
      return {
        title: document.title,
        imgCount: imgs.length,
        allLoaded: imgs.every((img) => img.complete && img.naturalWidth > 0),
        iconHref: icon?.getAttribute("href"),
        appleHref: apple?.getAttribute("href"),
      };
    });
    assert.ok(brandCheck.title.includes("Decision"), "Title must reflect Decision brand");
    assert.ok(brandCheck.imgCount >= 2 && brandCheck.allLoaded, "Decision logo images must render cleanly");
    assert.ok(brandCheck.iconHref, "Favicon link metadata must be present");
    assert.ok(brandCheck.appleHref, "Apple touch icon metadata must be present");

    // Runtime 5-language switching without reload
    const titleByLocale = {};
    for (const loc of ["ja", "ko", "zh-CN", "zh-TW", "en"]) {
      await page.selectOption("#localeSelect", loc);
      const state = await page.evaluate(() => ({
        lang: document.documentElement.lang,
        heading: document.querySelector(".landing-title")?.textContent?.trim() || "",
      }));
      assert.equal(state.lang, loc);
      assert.ok(state.heading.length > 4 && !state.heading.includes("landing.title"));
      titleByLocale[loc] = state.heading;
      await assertNoHorizontalOverflow(page, `Desktop Landing (${loc})`);
    }
    assert.equal(new Set(Object.values(titleByLocale)).size, 5, "All 5 locales must render distinct headings");

    // Sandbox Google login via sample prompt click -> Auth modal -> 1-Click Sandbox Sign-In
    await page.locator('.suggestion-btn[data-sample-key="landing.sample2"]').click();
    await page.waitForSelector("#authModal.open");

    // Verify Google OAuth link points to /api/auth/google/login
    const oauthHref = await page.locator("#googleOAuthLink").getAttribute("href");
    assert.ok(oauthHref && oauthHref.startsWith("/api/auth/google/login"));

    await page.locator("#sandboxLoginBtn").click();

    // Wait for stream completion + Decision-Chain DAG + Answer
    await page.waitForSelector("#decisionAnswer.visible", { timeout: 25000 });
    await page.waitForSelector("#accountTriggerBtn", { state: "visible" });
    await page.waitForSelector("#quotaBadge", { state: "visible" });

    // Verify quota badge updated after decision run
    const quotaTextAfterRun = await page.locator("#quotaBadge .quota-val-tag").textContent();
    assert.ok(quotaTextAfterRun && !quotaTextAfterRun.includes("25,000"), "Quota should decrement after run");

    // Desktop Decision-Chain geometry & interactive node inspection
    await assertChainGeometry(page, { expectStacked: false, label: "Desktop Live DAG" });

    for (const nodeId of ["understand", "branch_0", "branch_1", "risk_roi", "outcome"]) {
      const nodeBtn = page.locator(`.chain-node[data-node-id="${nodeId}"]`);
      await nodeBtn.click();
      assert.equal(await nodeBtn.getAttribute("aria-selected"), "true");
      const inspTitle = await page.locator(".chain-inspector .inspector-title").textContent();
      assert.ok(inspTitle && inspTitle.trim().length > 0, `Inspector must update for ${nodeId}`);
    }

    // Runtime locale switch while decision is displayed (state preserved, no reload)
    await page.selectOption("#localeSelect", "zh-CN");
    assert.equal(await page.evaluate(() => document.documentElement.lang), "zh-CN");
    assert.ok(await page.locator("#decisionAnswer.visible").isVisible());
    await assertChainGeometry(page, { expectStacked: false, label: "Desktop Live DAG (zh-CN)" });
    await page.selectOption("#localeSelect", "en");

    // History Drawer replay (GET /api/history/{id})
    await page.locator("#historyTrigger").click();
    await page.waitForSelector("#historyDrawer.open");
    await page.waitForSelector(".history-card");
    await page.locator(".history-card").first().click();
    await page.waitForSelector("#historyBanner.visible");
    await assertChainGeometry(page, { expectStacked: false, label: "Desktop History Replay DAG" });

    // Stripe Sandbox Card Checkout (declined -> 402 error, then approved -> Pro 500,000)
    await page.locator("#quotaBadge").click();
    await page.waitForSelector("#billingModal.open");
    await page.locator('[data-upgrade-plan="pro"]').click();
    await page.waitForSelector("#sandboxCardView", { state: "visible" });

    allowIntentional402 = true;
    await page.fill("#cardNumberInput", "4000 0000 0000 0002");
    await page.locator("#sandboxCardPayBtn").click();
    await page.waitForSelector("#cardFormError", { state: "visible" });
    allowIntentional402 = false;

    await page.fill("#cardNumberInput", "4242 4242 4242 4242");
    await page.locator("#sandboxCardPayBtn").click();
    await page.waitForSelector("#billingFeedbackBanner", { state: "visible" });
    const upgradedPlanTag = await page.locator("#quotaBadge .quota-plan-tag").textContent();
    assert.equal(upgradedPlanTag?.trim(), "Pro");
    const upgradedValTag = await page.locator("#quotaBadge .quota-val-tag").textContent();
    assert.ok(upgradedValTag && /49\d,\d{3}/.test(upgradedValTag), `Expected ~500,000 quota, got ${upgradedValTag}`);
    await page.locator("#billingCloseBtn").click();

    // Mobile (390x844) viewport responsive & stacked side-gutter Bezier checks
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(300);
    await assertNoHorizontalOverflow(page, "Mobile Active Session & DAG");
    await assertChainGeometry(page, { expectStacked: true, label: "Mobile Stacked DAG" });

    // Mobile landing view overflow check
    await page.locator("#sessionNewBtn").click();
    await page.waitForSelector("#landingState", { state: "visible" });
    await assertNoHorizontalOverflow(page, "Mobile Landing");

    await context.close();
  } finally {
    await browser.close();
    await server.stop();
  }

  assert.deepEqual(consoleErrors, [], `Browser console errors: ${consoleErrors.join(" | ")}`);
  assert.deepEqual(pageErrors, [], `Uncaught page errors: ${pageErrors.join(" | ")}`);
  assert.deepEqual(badResponses, [], `Unexpected HTTP >=400 responses: ${badResponses.join(" | ")}`);

  console.log("PASS e2e_browser.mjs (Desktop 1280x800 + Mobile 390x844 + 5-locale + Auth + Stripe Sandbox + DAG Geometry)");
}

run().catch((err) => {
  console.error("FAIL e2e_browser.mjs:", err);
  process.exit(1);
});
