const { chromium } = require("patchright");
const path = require("path");
const os = require("os");
const fs = require("fs");
const yaml = require("js-yaml");

const PROFILE_DIR = path.join(os.homedir(), ".helper-program", "profiles", "default");
const SELECTORS_PATH = path.join(__dirname, "..", "selectors.yaml");
const HARD_TIMEOUT_MS = 3 * 60 * 1000; // 3 minutes

// ---------------------------------------------------------------------------
// Load selectors from YAML
// ---------------------------------------------------------------------------
function loadSelectors() {
  const raw = fs.readFileSync(SELECTORS_PATH, "utf-8");
  const sel = yaml.load(raw);
  console.log("Loaded selectors:", JSON.stringify(sel, null, 2));
  return sel;
}

// ---------------------------------------------------------------------------
// Type text with realistic per-character jitter
// ---------------------------------------------------------------------------
async function typeRealistic(page, selector, text) {
  await page.click(selector);
  await page.waitForTimeout(200);
  const delay = 50 + Math.random() * 100;
  await page.keyboard.type(text, { delay });
}

// ---------------------------------------------------------------------------
// Click the send button (discovered dynamically after typing)
// ---------------------------------------------------------------------------
async function submitMessage(page) {
  const sendCandidates = [
    "button[aria-label='Send message']",
    "button[aria-label='Send Message']",
    "button[data-testid='send-message']",
    "button[type='submit']",
    "button[aria-label='Send']",
  ];

  for (const sel of sendCandidates) {
    const count = await page.locator(sel).count();
    if (count > 0) {
      console.log(`  Clicking send button: ${sel}`);
      await page.locator(sel).click();
      return;
    }
  }

  console.log("  No send button found, falling back to Enter key");
  await page.keyboard.press("Enter");
}

// ---------------------------------------------------------------------------
// Get latest assistant message text (tries multiple selectors)
// ---------------------------------------------------------------------------
async function getLatestAssistantText(page) {
  const candidates = [
    "[data-testid='chat-message-content']",
    "div.font-claude-message",
    "[data-is-streaming]",
  ];

  for (const sel of candidates) {
    try {
      const messages = page.locator(sel);
      const count = await messages.count();
      if (count === 0) continue;
      const last = messages.nth(count - 1);
      const text = (await last.innerText()).trim();
      if (text) return text;
    } catch {}
  }
  return "";
}

// ---------------------------------------------------------------------------
// Wait for Claude's reply to finish — poll every 2s, log every poll
// ---------------------------------------------------------------------------
async function waitForReply(page, sel) {
  const start = Date.now();

  // Wait 3 seconds for response to start
  console.log("  Waiting 3s for response to start...");
  await page.waitForTimeout(3000);

  let pollNum = 0;
  let stableText = "";
  let stableSince = 0;
  const STABLE_MS = 1500;

  while (Date.now() - start < HARD_TIMEOUT_MS) {
    pollNum++;

    const stopVisible = await page
      .locator(sel.stop_button)
      .isVisible()
      .catch(() => false);
    const currentText = await getLatestAssistantText(page);

    console.log(
      `  Poll ${pollNum}: stop_button=${stopVisible}, message_length=${currentText.length}`
    );

    // Once stop button is gone and we have text, start stabilization
    if (!stopVisible && currentText.length > 0) {
      if (currentText === stableText) {
        const elapsed = Date.now() - stableSince;
        if (elapsed >= STABLE_MS) {
          console.log(`  Reply complete (text stable for ${elapsed}ms)`);
          return currentText;
        }
      } else {
        // Text changed — reset stabilization timer
        stableText = currentText;
        stableSince = Date.now();
      }
      // Poll faster during stabilization
      await page.waitForTimeout(500);
    } else {
      // Still streaming or no text yet — poll slower
      stableText = "";
      stableSince = 0;
      await page.waitForTimeout(2000);
    }
  }

  // Hard timeout — return whatever we have
  const finalText = await getLatestAssistantText(page);
  console.log(`  Reply complete (hard timeout after 3min), text length: ${finalText.length}`);
  return finalText;
}

// ---------------------------------------------------------------------------
// Open a chat tab, handle Cloudflare, verify login
// ---------------------------------------------------------------------------
async function openChatTab(context, label) {
  const tab = await context.newPage();
  console.log(`${label}: navigating to claude.ai/new...`);

  let pageClosed = false;
  tab.on("close", () => { pageClosed = true; });

  try {
    await tab.goto("https://claude.ai/new", { waitUntil: "commit", timeout: 30000 });
  } catch (e) {
    if (pageClosed) {
      throw new Error("Not logged in — page closed. Run: node browser/login.js");
    }
    throw e;
  }

  // Wait for Cloudflare
  console.log(`${label}: waiting for Cloudflare challenge...`);
  const cfStart = Date.now();
  while (Date.now() - cfStart < 60000) {
    if (pageClosed) break;
    try {
      const title = await tab.title();
      if (title !== "Just a moment...") break;
    } catch { break; }
    await tab.waitForTimeout(1000);
  }

  if (pageClosed) {
    throw new Error("Page closed during navigation. Run: node browser/login.js");
  }

  await tab.waitForTimeout(3000);
  const url = tab.url();
  console.log(`${label} URL: ${url}`);

  if (url.includes("/login") || url.includes("/logout")) {
    throw new Error("Not logged in. Run: node browser/login.js");
  }

  console.log(`${label}: waiting for chat input...`);
  await tab.waitForSelector("[contenteditable]", { timeout: 30000 });
  console.log(`${label}: chat UI ready.`);
  return tab;
}

// ---------------------------------------------------------------------------
// Main — single run, no loops
// ---------------------------------------------------------------------------
async function main() {
  const sel = loadSelectors();

  // Clean stale singleton locks
  for (const f of ["SingletonLock", "SingletonSocket", "SingletonCookie"]) {
    try { fs.unlinkSync(path.join(PROFILE_DIR, f)); } catch {}
  }

  console.log("Launching browser with persistent profile...");

  const launchOpts = {
    headless: false,
    viewport: null,
    args: [
      "--start-maximized",
      "--no-first-run",
      "--disable-blink-features=AutomationControlled",
    ],
    handleSIGINT: false,
  };

  // Always use Playwright's own Chromium — never channel:'chrome' which kills user's Chrome
  const context = await chromium.launchPersistentContext(PROFILE_DIR, launchOpts);
  console.log("Launched with Playwright Chromium (isolated from user's Chrome)");

  // Prevent claude.ai from closing tabs via window.close()
  await context.addInitScript(() => {
    Object.defineProperty(window, "close", {
      value: () => {},
      writable: false,
      configurable: false,
    });
  });

  // --- Tab 1: send message, get reply ---
  const tab1 = await openChatTab(context, "Tab 1");

  console.log("\n=== Tab 1: sending message ===");
  await tab1.bringToFront();
  await tab1.waitForTimeout(500);

  const prompt = "Hello, please reply with just the number 42 and nothing else";
  console.log(`  Typing: "${prompt}"`);
  await typeRealistic(tab1, sel.input_box, prompt);
  await tab1.waitForTimeout(500);
  await submitMessage(tab1);

  console.log("  Waiting for reply...");
  const tab1Reply = await waitForReply(tab1, sel);
  console.log(`  Tab 1 reply: "${tab1Reply}"`);

  // --- Tab 2: forward reply, get response ---
  const tab2 = await openChatTab(context, "Tab 2");

  console.log("\n=== Tab 2: forwarding reply ===");
  await tab2.bringToFront();
  await tab2.waitForTimeout(500);

  console.log(`  Typing: "${tab1Reply}"`);
  await typeRealistic(tab2, sel.input_box, tab1Reply);
  await tab2.waitForTimeout(500);
  await submitMessage(tab2);

  console.log("  Waiting for reply...");
  const tab2Reply = await waitForReply(tab2, sel);
  console.log(`  Tab 2 reply: "${tab2Reply}"`);

  // --- Print result and clean up only our tabs ---
  const result = { tab1_reply: tab1Reply, tab2_reply: tab2Reply };
  console.log("\n=== RESULT ===");
  console.log(JSON.stringify(result, null, 2));

  // Close our isolated Playwright Chromium instance (never touches user's Chrome)
  console.log("Closing isolated Playwright browser...");
  await context.close().catch(() => {});
  process.exit(0);
}

main().catch((err) => {
  console.error("FATAL:", err.message);
  process.exit(1);
});
