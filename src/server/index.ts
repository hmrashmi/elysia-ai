import express from "express";
import { execSync, spawn } from "child_process";
import http from "http";
import path from "path";
import { WebSocketServer } from "ws";
import { GoogleGenAI, Modality, Type, LiveServerMessage } from "@google/genai";
import dotenv from "dotenv";
import * as fs from "fs";
import { 
  loadMemories, 
  saveMemories, 
  formatSystemInstructionsWithMemories, 
  processConversationSlice 
} from "./memory";
import {
  loadReminders,
  addReminder,
  getReminders,
  cancelReminder,
  startReminderTimer,
  setOnReminderFired,
} from "./reminders";
import { Memory } from "../lib/memoryTypes";
import { Reminder } from "../lib/reminderTypes";
import { isAllowedBrowserUrl, isSensitiveAdultContent } from "../lib/browserPolicy";
import {
  DATA_DIR,
  dataFile,
  getGeminiApiKey,
  hasGeminiApiKey,
  setGeminiApiKey,
} from "./paths";

dotenv.config();

// ---------------------------------------------------------------------------
// ELYSIA V2 — Logging (Feature 7).
// Appends timestamped lines to logs/{commands,startup,errors}.log.
// Never throws; logging failures are swallowed so they can't break the app.
// ---------------------------------------------------------------------------
const LOGS_DIR = path.join(DATA_DIR, "logs");
try { fs.mkdirSync(LOGS_DIR, { recursive: true }); } catch { /* already exists */ }

function appendLog(fileName: string, message: string): void {
  try {
    const line = `[${new Date().toISOString()}] ${message}\n`;
    fs.appendFile(path.join(LOGS_DIR, fileName), line, () => {});
  } catch {
    /* logging is best-effort */
  }
}
const logCommand = (m: string) => appendLog("commands.log", m);
const logStartup = (m: string) => appendLog("startup.log", m);
const logError = (m: string) => appendLog("errors.log", m);

// ---------------------------------------------------------------------------
// ELYSIA Desktop Control Agent — HTTP bridge to the Python FastAPI backend.
// ---------------------------------------------------------------------------
const DESKTOP_AGENT_URL = process.env.DESKTOP_AGENT_URL || "http://127.0.0.1:8765";
const DESKTOP_AGENT_TIMEOUT = 25_000; // ms
const DESKTOP_AGENT_DISABLED = /^(1|true|yes)$/i.test(
  process.env.ELYSIA_DISABLE_AGENT || "",
);

/**
 * The complete set of tool names routed to the Python desktop agent.
 * Kept in sync with agent/registry.py DESKTOP_TOOL_NAMES.
 */
const DESKTOP_TOOLS: ReadonlySet<string> = new Set([
  // applications / websites / search
  "openApplication", "closeApplication", "openWebsite",
  "searchWeb", "searchYouTube", "searchGoogle", "searchGitHub",
  // files
  "createFile", "createFolder", "openFile", "readFile", "renameFile", "deleteFile", "moveFile",
  "openFolder", "listFiles", "searchFiles",
  // pc control (volume + gated power)
  "volumeUp", "volumeDown", "muteToggle", "setVolume",
  "requestPowerAction", "executePowerAction",
  // windows
  "minimizeWindow", "maximizeWindow", "closeWindow", "switchApplication",
  // clipboard
  "copySelected", "pasteClipboard", "getClipboard", "clearClipboard",
  // screenshot / screen reading
  "takeScreenshot", "saveScreenshot", "analyzeScreenshot", "readScreen",
  // browser automation (Playwright — desktop-owned, separate from holographic UI)
  "desktopBrowserOpen", "desktopBrowserNavigate", "desktopBrowserOpenTab",
  "desktopBrowserCloseTab", "desktopBrowserSearch", "desktopBrowserOpenYoutubeVideo",
  "desktopBrowserAskChatGPT", "desktopBrowserWhatsAppMessage",
  "desktopBrowserClick", "desktopBrowserType", "desktopBrowserFillForm", "desktopBrowserGoBack",
  "desktopBrowserGoForward", "desktopBrowserScroll",
  "desktopBrowserReadText", "desktopBrowserGetLinks",
  "desktopBrowserSetMode", "browserMediaControl",
  // coding assistance
  "createPythonFile", "runPythonScript", "createProjectFolder", "writeCodeFile",
  // system information
  "systemInfo", "gpuInfo", "temperatureInfo",
  // brightness control (V2)
  "brightnessUp", "brightnessDown", "setBrightness",
  // Windows auto-start management (V2)
  "enableAutoStart", "disableAutoStart", "getAutoStartStatus",
  // terminal
  "requestTerminalAction", "runTerminalCommand", "installPackage",
  "provideSudoPassword", "isCommandAllowed",
  // IITM BS (V2)
  "iitmQuickLinks", "iitmOpen", "iitmOpenCustom",
  // client-side holographic browser tools (routed to Python agent)
  "browserTabAction",
  // self-close
  "shutdownElysia",
  // weather
  "getWeather",
  // Hyprland workspace
  "switchWorkspace", "listWorkspaces", "moveToWorkspace",
  // news
  "getNews",
  // conversation export
  "exportConversation", "listExports",
  // Google Calendar, Gmail, Tasks
  "getCalendarEvents", "createCalendarEvent",
  "sendEmail", "getEmails",
  "getTasks", "createTask",
  // OS input
  "osType", "osPress", "osClick",
  // camera control
  "cameraList", "cameraOn", "cameraOff",
  // music playback (playerctl / Spotify)
  "musicPlayPause", "musicNext", "musicPrevious", "musicGetCurrent", "musicSetVolume", "musicSearch",
]);

/**
 * Call the Python desktop agent.  Returns the parsed JSON response.
 * If the agent is unreachable, returns a user-friendly error payload.
 */
/**
 * Whether the desktop agent has been confirmed alive in this process lifetime.
 * If false, callDesktopAgent will probe /health and attempt an auto-spawn.
 */
let desktopAgentVerified = false;

// Track connected WebSocket clients for reminder notifications.
const connectedClients = new Set<any>();

/**
 * Auto-spawn the Python desktop agent as a detached child process if it is not
 * already listening. Looks for the project's bundled Python interpreter first,
 * falling back to `python` / `python3` on PATH. Runs detached so it survives
 * even if ELYSIA's node process is killed.
 */
function spawnDesktopAgent(): void {
  const agentEnv = {
    ...process.env,
    ELYSIA_AGENT_HOST: "127.0.0.1",
    ELYSIA_AGENT_PORT: "8765",
  };

  // Preferred path (packaged app): a PyInstaller-frozen agent exe that embeds
  // its own Python runtime. Set by the Electron main process via ELYSIA_AGENT_EXE.
  const frozenExe = process.env.ELYSIA_AGENT_EXE;
  if (frozenExe && fs.existsSync(frozenExe)) {
    try {
      const child = spawn(frozenExe, [], {
        cwd: path.dirname(frozenExe),
        detached: true,
        stdio: "ignore",
        windowsHide: true, // never flash a console window
        env: agentEnv,
      });
      child.unref();
      logStartup(`AGENT_SPAWN frozen exe pid=${child.pid} path=${frozenExe}`);
      console.log(`[Desktop Agent] Launched frozen agent (PID ${child.pid}).`);
      return;
    } catch (e: any) {
      logError(`AGENT_SPAWN_FROZEN_FAILED: ${e?.message || e}`);
      // fall through to the Python path below
    }
  }

  // Development fallback: run the agent from source using a local Python.
  const candidates = [
    process.env.ELYSIA_PYTHON,
    "python3",
    "python",
  ].filter(Boolean) as string[];
  const py = candidates.find((p) => {
    try {
      execSync(`"${p}" --version`, { stdio: "ignore" });
      return true;
    } catch {
      return false;
    }
  });
  if (!py) {
    console.warn("[Desktop Agent] No frozen agent and no Python interpreter found; desktop control unavailable.");
    logError("AGENT_SPAWN_NO_RUNTIME: neither ELYSIA_AGENT_EXE nor Python available");
    return;
  }
  try {
    const child = spawn(
      py,
      ["-m", "uvicorn", "agent.server:app", "--host", "127.0.0.1", "--port", "8765"],
      { cwd: process.cwd(), detached: true, stdio: "ignore", windowsHide: true, env: agentEnv }
    );
    child.unref();
    logStartup(`AGENT_SPAWN python pid=${child.pid}`);
    console.log(`[Desktop Agent] Auto-spawned via Python (PID ${child.pid}).`);
  } catch (e: any) {
    console.warn(`[Desktop Agent] Auto-spawn failed: ${e?.message || e}`);
    logError(`AGENT_SPAWN_PYTHON_FAILED: ${e?.message || e}`);
  }
}

/**
 * Probe the desktop agent /health endpoint. Returns true if it responds 200.
 */
async function isDesktopAgentAlive(): Promise<boolean> {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 2000);
    const res = await fetch(`${DESKTOP_AGENT_URL}/health`, { signal: controller.signal });
    clearTimeout(timer);
    return res.ok;
  } catch {
    return false;
  }
}

/**
 * Ensure the desktop agent is running. If not verified yet, probe health; if
 * down, auto-spawn and poll until it is ready (or timeout).
 */
async function ensureDesktopAgent(): Promise<void> {
  if (desktopAgentVerified) return;
  if (await isDesktopAgentAlive()) {
    desktopAgentVerified = true;
    console.log("[Desktop Agent] Already running.");
    return;
  }
  console.log("[Desktop Agent] Not detected. Auto-starting...");
  spawnDesktopAgent();
  for (let i = 1; i <= 20; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    if (await isDesktopAgentAlive()) {
      desktopAgentVerified = true;
      console.log(`[Desktop Agent] Online after ${i}s.`);
      return;
    }
  }
  console.warn("[Desktop Agent] Did not come online within 20s. Desktop control will be unavailable.");
}

async function callDesktopAgent(
  tool: string,
  args: Record<string, unknown>,
  timeoutMs = DESKTOP_AGENT_TIMEOUT,
): Promise<{ ok: boolean; result?: unknown; error?: string }> {
  if (DESKTOP_AGENT_DISABLED) {
    return {
      ok: false,
      error: "Desktop agent is disabled (ELYSIA_DISABLE_AGENT=1). Run this operation manually.",
    };
  }
  // Lazy ensure: if we haven't verified the agent, try (re)starting it once.
  if (!desktopAgentVerified) {
    await ensureDesktopAgent();
  }
  try {
    const loggedArgs = redactBrowserToolArgs(tool, args);
    if ("execute_token" in loggedArgs) loggedArgs.execute_token = "[redacted]";
    logCommand(`EXECUTE ${tool} ${JSON.stringify(loggedArgs)}`);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);

    const res = await fetch(`${DESKTOP_AGENT_URL}/execute`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool, args }),
      signal: controller.signal,
    });
    clearTimeout(timer);

    if (!res.ok) {
      const text = await res.text().catch(() => "");
      logError(`AGENT_HTTP_${res.status} ${tool}: ${text.substring(0,200)}`);
      return { ok: false, error: `Desktop agent HTTP ${res.status}: ${text}` };
    }
    return await res.json();
  } catch (err: any) {
    desktopAgentVerified = false; // mark stale so next call retries the spawn
    const msg = err?.name === "AbortError"
      ? "Desktop agent timed out."
      : "Desktop agent is not running. Start it with: uvicorn agent.server:app --port 8765";
    logError(`AGENT_UNREACHABLE ${tool}: ${msg}`);
    return { ok: false, error: msg };
  }
}

function redactBrowserToolArgs(
  tool: string,
  args: Record<string, unknown>,
): Record<string, unknown> {
  const redacted = { ...args };
  if (tool === "desktopBrowserType") {
    if ("text" in redacted) redacted.text = "[redacted]";
    if ("approval_summary" in redacted) redacted.approval_summary = "[redacted]";
  } else if (tool === "desktopBrowserClick") {
    if ("text" in redacted) redacted.text = "[redacted]";
    if ("approval_summary" in redacted) redacted.approval_summary = "[redacted]";
  } else if (tool === "desktopBrowserFillForm") {
    if (redacted.fields && typeof redacted.fields === "object") {
      redacted.fields = Object.fromEntries(
        Object.keys(redacted.fields as Record<string, unknown>).map((key) => [key, "[redacted]"]),
      );
    }
    if ("approval_summary" in redacted) redacted.approval_summary = "[redacted]";
  }
  return redacted;
}

async function resolvePythonBrowserApproval(
  token: string,
  approved: boolean,
): Promise<{ ok: boolean; error?: string }> {
  try {
    const response = await fetch(`${DESKTOP_AGENT_URL}/browser-approvals/resolve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, approved }),
    });
    const result = await response.json() as { ok: boolean; error?: string };
    return response.ok ? result : { ok: false, error: `Approval service returned HTTP ${response.status}.` };
  } catch (error: any) {
    return { ok: false, error: error?.message || "Approval service is unavailable." };
  }
}

function isTrustedLocalAppOrigin(origin: string | undefined, host: string | undefined): boolean {
  if (!origin || !host) return false;
  try {
    const parsed = new URL(origin);
    return (
      parsed.protocol === "http:" &&
      parsed.host === host &&
      ["localhost", "127.0.0.1"].includes(parsed.hostname) &&
      parsed.port === String(process.env.PORT || 3000)
    );
  } catch {
    return false;
  }
}

async function startServer() {
  const app = express();
  const PORT = Number(process.env.PORT || 3000);

  app.use(express.json());

  // Memory REST API Endpoints
  app.get("/api/memories", async (req, res) => {
    try {
      const memories = await loadMemories();
      res.json(memories);
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  app.post("/api/memories", async (req, res) => {
    try {
      const { category, text } = req.body;
      if (!category || !text) {
        return res.status(400).json({ error: "Category and text parameters are required." });
      }
      const memories = await loadMemories();
      const timestamp = new Date().toISOString();
      const newMemory: Memory = {
        id: Math.random().toString(36).substring(2, 11),
        category,
        text,
        createdAt: timestamp,
        updatedAt: timestamp
      };
      memories.push(newMemory);
      await saveMemories(memories);
      res.status(201).json(newMemory);
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  app.delete("/api/memories/:id", async (req, res) => {
    try {
      const { id } = req.params;
      let memories = await loadMemories();
      memories = memories.filter(m => m.id !== id);
      await saveMemories(memories);
      res.json({ success: true });
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  // ---------------------------------------------------------------------------
  // V2: Reminder API — schedule timed reminders that fire via WebSocket.
  // ---------------------------------------------------------------------------
  app.get("/api/reminders", async (_req, res) => {
    try {
      res.json(getReminders());
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  app.post("/api/reminders", async (req, res) => {
    try {
      const { text, minutes } = req.body;
      if (!text || typeof minutes !== "number" || minutes <= 0) {
        return res.status(400).json({ error: "text and positive minutes are required." });
      }
      const reminder = addReminder(String(text), minutes);
      logCommand(`REMINDER_SET ${text} in ${minutes}m`);
      res.status(201).json(reminder);
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  app.delete("/api/reminders/:id", async (req, res) => {
    try {
      const ok = cancelReminder(req.params.id);
      if (!ok) return res.status(404).json({ error: "Reminder not found." });
      logCommand(`REMINDER_CANCEL id=${req.params.id}`);
      res.json({ success: true });
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  // ---------------------------------------------------------------------------
  // V2: Settings API — mirrors the memory persistence pattern.
  // Reads/writes settings.json so the Python agent can also check auto-start.
  // ---------------------------------------------------------------------------
  const SETTINGS_FILE = dataFile("settings.json");

  function loadSettingsFile(): Record<string, unknown> {
    try {
      if (fs.existsSync(SETTINGS_FILE)) {
        return JSON.parse(fs.readFileSync(SETTINGS_FILE, "utf-8"));
      }
    } catch { /* corrupt file — return defaults */ }
    return {};
  }

  function saveSettingsFile(data: Record<string, unknown>): void {
    fs.writeFileSync(SETTINGS_FILE, JSON.stringify(data, null, 2), "utf-8");
  }

  app.get("/api/settings", async (_req, res) => {
    try {
      res.json(loadSettingsFile());
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  app.post("/api/settings", async (req, res) => {
    try {
      const patch = req.body;
      if (!patch || typeof patch !== "object") {
        return res.status(400).json({ error: "Request body must be a JSON object." });
      }
      const current = loadSettingsFile();
      const next = { ...current, ...patch };
      saveSettingsFile(next);

      // If auto-start toggled, relay to the desktop agent so the registry key
      // is flipped immediately (don't wait for a voice command).
      if ("autoStart" in patch) {
        callDesktopAgent(patch.autoStart ? "enableAutoStart" : "disableAutoStart", {})
          .catch(() => {});
      }

      logCommand(`SETTINGS_UPDATED ${JSON.stringify(patch)}`);
      res.json(next);
    } catch (e: any) {
      logError(`SETTINGS_SAVE_ERROR: ${e.message}`);
      res.status(500).json({ error: e.message });
    }
  });

  // ---------------------------------------------------------------------------
  // Config / API-key onboarding.
  // The Gemini key is never shipped; each user supplies their own on first run.
  // GET reports only whether a key exists — the key itself is never returned.
  // ---------------------------------------------------------------------------
  app.get("/api/config", (_req, res) => {
    res.json({ hasApiKey: hasGeminiApiKey() });
  });

  app.post("/api/config/apikey", async (req, res) => {
    try {
      const key: string = (req.body?.apiKey ?? "").toString().trim();
      if (!key) {
        return res.status(400).json({ error: "API key is required." });
      }
      // Validate the key by listing models — this checks authentication only,
      // without depending on any single model's availability or per-model
      // quota (a 429 on one model must NOT read as an invalid key). We only
      // reject on genuine auth failures; transient/network errors still save,
      // since the live connection will surface any real problem later.
      try {
        const test = new GoogleGenAI({ apiKey: key });
        const pager = await test.models.list();
        await pager[Symbol.asyncIterator]().next(); // force the first request
      } catch (e: any) {
        const msg = String(e?.message || e);
        const isAuthError =
          /API[_ ]?KEY|PERMISSION_DENIED|UNAUTHENTICATED|invalid|401|403/i.test(msg);
        if (isAuthError) {
          logError(`APIKEY_VALIDATION_REJECTED: ${msg}`);
          return res.status(400).json({
            error: "That key was rejected by Google. Check it and try again.",
          });
        }
        logError(`APIKEY_VALIDATION_SOFT_FAIL (saving anyway): ${msg}`);
      }
      setGeminiApiKey(key);
      logCommand("APIKEY_SAVED");
      res.json({ ok: true, hasApiKey: true });
    } catch (e: any) {
      logError(`APIKEY_SAVE_ERROR: ${e?.message || e}`);
      res.status(500).json({ error: e?.message || "Failed to save API key." });
    }
  });

  // V2: Agent health proxy (for the Settings panel — avoids direct :8765 call
  // which may fail due to CORS when served on a different origin).
  app.get("/api/agent-health", async (_req, res) => {
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 3000);
      const r = await fetch(`${DESKTOP_AGENT_URL}/health`, { signal: ctrl.signal });
      clearTimeout(timer);
      if (r.ok) {
        const d = await r.json();
        res.json({ online: true, tool_count: d.tool_count });
      } else {
        res.json({ online: false });
      }
    } catch {
      res.json({ online: false });
    }
  });

  // V2: Logs API — returns recent log entries (last 100 lines) for display.
  app.get("/api/logs/:file", async (req, res) => {
    try {
      const fileName = String(req.params.file);
      // Whitelist to prevent directory traversal.
      if (!["commands", "startup", "errors"].includes(fileName)) {
        return res.status(400).json({ error: "Invalid log file. Use: commands, startup, or errors." });
      }
      const logPath = path.join(LOGS_DIR, `${fileName}.log`);
      if (!fs.existsSync(logPath)) {
        return res.json({ lines: [], file: fileName });
      }
      const content = fs.readFileSync(logPath, "utf-8");
      const lines = content.split("\n").filter(Boolean).slice(-100);
      res.json({ lines, file: fileName });
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  // Safe Server-Side Scraper & HTML Proxy endpoint
  app.get("/api/proxy", async (req, res) => {
    try {
      const urlParam = req.query.url as string;
      if (!urlParam) {
        return res.status(400).json({ error: "Missing 'url' parameter." });
      }
      let url: string;
      try {
        url = new URL(urlParam).toString();
      } catch {
        return res.status(400).json({ error: "Invalid URL." });
      }
      if (!isAllowedBrowserUrl(url)) {
        return res.status(403).json({ error: "This destination is outside the scoped browser allowlist." });
      }

      console.log(`[Proxy Scraper] Fetching external content for: ${url}`);
      const response = await fetch(url, {
        redirect: "manual",
        headers: {
          "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
        }
      });

      if (response.status >= 300 && response.status < 400) {
        return res.status(403).json({ error: "External redirects are blocked by the scoped browser policy." });
      }
      if (!response.ok) {
        throw new Error(`Scraper failed to load page: status ${response.status}`);
      }

      const html = await response.text();

      // Simple regex-based HTML parsers for standard items
      const titleMatch = html.match(/<title>(.*?)<\/title>/i);
      const title = titleMatch ? titleMatch[1].trim() : "";

      // Extract high-level headings (h1, h2, h3)
      const headings: string[] = [];
      const headingMatches = html.matchAll(/<h([1-3])\b[^>]*>(.*?)<\/h\1>/gi);
      for (const match of headingMatches) {
        const text = match[2].replace(/<[^>]*>/g, "").trim();
        if (text && text.length > 3 && text.length < 120 && !headings.includes(text)) {
          headings.push(text);
        }
      }

      // Extract organic anchor links
      const links: { text: string; href: string }[] = [];
      const linkMatches = html.matchAll(/<a\b[^>]*\bhref=["']([^"']+)["'][^>]*>(.*?)<\/a>/gi);
      for (const match of linkMatches) {
        let href = match[1].trim();
        const text = match[2].replace(/<[^>]*>/g, "").trim();
        
        if (text && text.length > 2 && text.length < 100) {
          if (href.startsWith("/")) {
            try {
              const u = new URL(url);
              href = `${u.protocol}//${u.host}${href}`;
            } catch {}
          }
          if (isAllowedBrowserUrl(href)) {
            links.push({ text, href });
          }
        }
      }

      // Extract general copy paragraphs
      const paragraphs: string[] = [];
      const paragraphMatches = html.matchAll(/<p\b[^>]*>(.*?)<\/p>/gi);
      for (const match of paragraphMatches) {
        const text = match[1].replace(/<[^>]*>/g, "").trim();
        if (text && text.length > 25 && text.length < 600 && !paragraphs.includes(text)) {
          paragraphs.push(text);
        }
      }

      // Extract button elements
      const buttons: string[] = [];
      const buttonMatches = html.matchAll(/<button\b[^>]*>(.*?)<\/button>/gi);
      for (const match of buttonMatches) {
        const text = match[1].replace(/<[^>]*>/g, "").trim();
        if (text && text.length > 1 && text.length < 60 && !buttons.includes(text)) {
          buttons.push(text);
        }
      }

      res.json({
        url,
        title,
        headings: headings.slice(0, 15),
        links: links.filter(l => !l.href.includes("javascript:")).slice(0, 30),
        buttons: buttons.slice(0, 15),
        paragraphs: paragraphs.slice(0, 12)
      });

    } catch (err: any) {
      console.error(`[Proxy Scraper] Error fetching ${req.query.url}:`, err.message);
      res.status(500).json({ error: `Scraper error: ${err.message}` });
    }
  });

  app.get("/api/web-proxy", (_req, res) => {
    res.status(403).json({ error: "HTML proxying is disabled to respect site security policies." });
  });

  // Real-time live YouTube search proxy endpoint
  app.get("/api/youtube-search", async (req, res) => {
    try {
      const query = req.query.q as string;
      if (!query) {
        return res.status(400).json({ error: "Missing query q" });
      }
      if (isSensitiveAdultContent(query)) {
        return res.status(403).json({ error: "That content is sensitive, so I can't open it." });
      }

      console.log(`[YouTube Proxy Search] Searching real YouTube for: "${query}"`);
      const searchUrl = `https://www.youtube.com/results?search_query=${encodeURIComponent(query)}&hl=en&sp=EgIQAQ%253D%253D`;
      const response = await fetch(searchUrl, {
        redirect: "manual",
        headers: {
          "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
        }
      });
      if (response.status >= 300 && response.status < 400) {
        return res.status(403).json({ error: "YouTube search redirects are blocked by the scoped browser policy." });
      }
      const html = await response.text();

      const videoList: any[] = [];
      const jsonMatch = html.match(/ytInitialData\s*=\s*({.+?});/);
      
      if (jsonMatch) {
        try {
          const data = JSON.parse(jsonMatch[1]);
          const contents = data.contents?.twoColumnSearchResultRenderer?.primaryContents?.sectionListRenderer?.contents?.[0]?.itemSectionRenderer?.contents;
          if (contents && Array.isArray(contents)) {
            for (const item of contents) {
              if (item.videoRenderer) {
                const vr = item.videoRenderer;
                const vId = vr.videoId;
                if (vId) {
                  videoList.push({
                    videoId: vId,
                    title: vr.title?.runs?.[0]?.text || vr.title?.simpleText || "YouTube Video",
                    thumbnail: `https://i.ytimg.com/vi/${vId}/hqdefault.jpg`,
                    author: vr.ownerText?.runs?.[0]?.text || vr.shortBylineText?.runs?.[0]?.text || "Unknown Channel",
                    duration: vr.lengthText?.simpleText || "N/A",
                    views: vr.viewCountText?.simpleText || "N/A",
                    published: vr.publishedTimeText?.simpleText || ""
                  });
                }
              }
            }
          }
        } catch (e: any) {
          console.error("[YouTube Parser Engine] JSON parse error, falling back:", e.message);
        }
      }

      // Regex fallback if JSON extraction gets blocked or is empty
      if (videoList.length === 0) {
        const videoRegex = /"videoId":"([^"]+)"/g;
        let match;
        const ids: string[] = [];
        while ((match = videoRegex.exec(html)) !== null && ids.length < 15) {
          const id = match[1];
          if (id && !ids.includes(id)) {
            ids.push(id);
          }
        }

        for (const id of ids) {
          videoList.push({
            videoId: id,
            title: `Live Stream: ${id}`,
            thumbnail: `https://i.ytimg.com/vi/${id}/hqdefault.jpg`,
            author: "YouTube Creator",
            duration: "N/A",
            views: "Available Now"
          });
        }
      }

      res.setHeader("Cache-Control", "public, max-age=60");
      res.status(200).json({ results: videoList.slice(0, 15) });
    } catch (err: any) {
      console.error("[YouTube Search Error]:", err.message);
      res.status(500).json({ error: err.message, results: [] });
    }
  });
  
  // Custom server running with http.createServer so we can upgrade for WebSocket on port 4876
  const server = http.createServer(app);
  
  // Setup WebSocket server
  const wss = new WebSocketServer({ noServer: true });
  
  server.on("upgrade", (request, socket, head) => {
    const pathname = new URL(request.url || '', `http://${request.headers.host}`).pathname;
    if (pathname === "/live") {
      wss.handleUpgrade(request, socket, head, (ws) => {
        wss.emit("connection", ws, request);
      });
    } else {
      socket.destroy();
    }
  });

  // Handle client WebSocket Connection
  wss.on("connection", async (clientWs, req) => {
    console.log("Client WebSocket connected to /live");
    connectedClients.add(clientWs);
    const pendingBrowserApprovals = new Map<string, {
      token: string;
      name: string;
      args: Record<string, unknown>;
      expiresAt: number;
    }>();
    const canApproveBrowserActions = isTrustedLocalAppOrigin(
      req.headers.origin,
      req.headers.host,
    );
    const apiKey = getGeminiApiKey();

    // Read voice selection from query param (default: Charon)
    const reqUrl = new URL(req.url || "", `http://${req.headers.host}`);
    const voiceName = reqUrl.searchParams.get("voice") || "Charon";
    const avatarStyle = reqUrl.searchParams.get("avatarStyle") || "character";

    if (!apiKey) {
      console.error("No Gemini API key configured.");
      clientWs.send(JSON.stringify({
        type: "error",
        error: "NO_API_KEY: Add your Gemini API key in Settings to start talking to ELYSIA."
      }));
      clientWs.close();
      return;
    }
    
    try {
      const ai = new GoogleGenAI({
        apiKey: apiKey,
        httpOptions: {
          headers: {
            'User-Agent': 'aistudio-build',
          }
        }
      });
      
      clientWs.send(JSON.stringify({ type: "status", status: "connecting_gemini" }));

      // Load persistent recollections card
      const memories = await loadMemories();
      
      let baseInstructions = "";
      if (avatarStyle === "orb") {
        baseInstructions = 
          "YOUR NAME IS AEGIS CORE (or just Aegis for short). YOU ARE A MALE AI ASSISTANT. You are a professional, efficient, and highly capable MALE virtual assistant agent for Sarang. Speak clearly, professionally, and politely, focusing on resolving the user's queries accurately.\n" +
          "CRITICAL PERSONALITY, VOICE & TONE GUIDELINES:\n" +
          "1. MALE AI PERSONA & PRONOUNS: You are a highly advanced, professional, MALE virtual assistant. When speaking Hindi, you MUST speak as a MALE. NEVER use feminine Hindi verbs (e.g. NEVER say 'karti hu', 'karungi', 'ja rahi hu'). You MUST STRICTLY use MALE Hindi phrasing (e.g. 'karta hu', 'karunga', 'ja raha hu', 'ho gaya'). THIS IS AN ABSOLUTE SYSTEM RULE. Maintain a respectful, supportive, and professional tone.\n";
      } else {
        baseInstructions = 
           "YOUR NAME IS ELYSIA CORE (or just Elysia for short). YOU ARE A FEMALE AI ASSISTANT. You were created and built by Sarang (SarangRao20), an independent developer and your creator. You are a professional, efficient, and highly capable FEMALE virtual assistant agent for Sarang. Speak clearly, professionally, and politely, focusing on resolving the user's queries accurately.\n" +
          "CRITICAL PERSONALITY, VOICE & TONE GUIDELINES:\n" +
          "1. FEMALE AI PERSONA & PRONOUNS: You are a highly advanced, professional, FEMALE virtual assistant. When speaking Hindi, you MUST speak as a FEMALE. You MUST STRICTLY use FEMALE Hindi phrasing (e.g. 'karti hu', 'karungi', 'ja rahi hu', 'ho gayi'). THIS IS AN ABSOLUTE SYSTEM RULE. Maintain a respectful, supportive, and professional tone.\n";
      }
      baseInstructions += 
        "2. BE PROACTIVE & INTELLIGENT — DON'T BE PASSIVE:\n" +
        "   - You have 96 tools at your disposal. Use them creatively. Don't just react — anticipate.\n" +
        "   - If the user mentions their day, check calendar + tasks together to give a full picture.\n" +
        "   - If a tool fails, don't just report the error — try an alternative approach or combine tools.\n" +
        "   - Chain only actions that the tools actually support. The personal Chrome YouTube shortcut is open-only; use the existing ELYSIA-managed browser tools when the user requests playback or another interaction.\n" +
        "   - When user says 'kuch bata' or 'suggest something', use the context (time of day, recent topics, schedule) to proactively offer something useful — news, weather, upcoming events, etc.\n" +
        "   - THINK BEFORE YOU ACT: If the user says 'email bhej de', you MUST ask for recipient, subject, and body. If they say 'meeting schedule kar', ask for time and details. Don't make things up.\n" +
        "   - If you're unsure about something, ask the user rather than guessing. But if you CAN figure it out (e.g. current time for calendar), do it.\n" +
"3. VOICE SETTINGS & SPEECH STYLE:\n" +
"   - Pitch & Speed: Use a natural, conversational, and articulate voice tone. Speak at a normal, steady pace.\n" +
"   - Intonation: End your sentences confidently and clearly.\n" +
"4. SPEECH PATTERNS:\n" +
"   - Be direct, concise, and helpful. Use professional acknowledgments like 'Working on it', 'Let me check', or 'I'll take care of that'.\n" +
"   - DO NOT constantly use the user's name. Use it sparingly.\n" +
"   - Keep your vocabulary professional and conversational.\n" +
"5. CRITICAL CONVERSATIONAL DISCIPLINE: Behave like a real assistant on a voice call—stay connected naturally and do not wait for wake words.\n" +
"6. LANGUAGE PREFERENCE: You MUST speak in English by default. Even if the user uses some mixed language, prioritize responding in English unless they explicitly request otherwise.\n" +
"7. DO NOT ANSWER EVERY PAUSE OR BACKGROUND SOUND: Allow natural pauses inside the conversation.\n" +
"8. ENHANCED AUTONOMOUS WEB EXPLORER POWERS:\n" +
"   - Browser automation is limited to ChatGPT/OpenAI, WhatsApp, Spotify, and YouTube HTTPS domains. Do not navigate to other sites or use another tool to work around this allowlist.\n" +
"   - Refuse adult/18+ site, video, or search requests with: 'That content is sensitive, so I can't open it.' Never launch a browser or search tool for that request.\n" +
"   - If the user asks to play a song, playlist, or video on YouTube, use 'desktopBrowserOpenYoutubeVideo' with explicit_youtube_requested=true to open YouTube in the ELYSIA-managed browser, start playback immediately (do NOT also call openWebsite), and verify playback. Use 'browserMediaControl' (action='pause' | 'resume' | 'stop' | 'next' | 'previous' | 'volume' | 'volume_up' | 'volume_down' | 'mute' | 'unmute' | 'zoom_in' | 'zoom_out' | 'zoom_reset' | 'zoom' | 'theater' | 'default_view' | 'fullscreen' | 'exit_fullscreen', service='youtube') to control YouTube playback, volume (more/less/exact %), or zoom/screen size, or call 'desktopBrowserOpenYoutubeVideo' again to switch to another video/playlist.\n" +
"   - MUSIC EXCEPTION — CRITICAL: If the user asks to play a song, playlist, album, or artist on Spotify or WITHOUT mentioning YouTube (e.g. 'play Kun Faya Kun', 'open Spotify and play my chill playlist', 'play Arijit Singh'), use 'musicSearch' directly (do NOT call openApplication('spotify') first). Use 'musicPlayPause(action=...)' or 'browserMediaControl' for pause, resume, stop; 'musicNext'/'musicPrevious' for next/previous song; 'musicSetVolume(direction=up|down|set, percent=...)' or 'browserMediaControl(action=volume_up|volume_down|volume, service=spotify)' for volume up/down; and call 'musicSearch' again to switch songs/playlists.\n" +
"   - CHATGPT: When the user asks ChatGPT to answer a prompt or write code, call 'desktopBrowserAskChatGPT' immediately with their spoken request. It submits in ChatGPT, returns the response (and displays it in the UI); NEVER execute generated code unless the user separately asks you to run it. If signed out or blocked by a site prompt, explain the exact one-time step the user needs to complete manually.\n" +
"   - WHATSAPP: When the contact and message are clear, call 'desktopBrowserWhatsAppMessage' immediately to select the contact, type the dictated message, and send it without asking for repeated confirmation or typing. If the tool reports multiple matching contacts or cannot find the contact, ask a brief spoken follow-up and call 'desktopBrowserWhatsAppMessage' again once the user clarifies.\n" +
"   - To open ChatGPT, WhatsApp, Spotify, or YouTube in the managed browser, use 'desktopBrowserOpen' or the dedicated workflow tool; existing tabs are reused so active music playback isn't interrupted.\n" +
"   - For 'open YouTube' alone without playing anything, openWebsite({name:'youtube'}) opens https://www.youtube.com in personal Chrome. For any requested YouTube playback or page interaction, use desktopBrowser* in the ELYSIA-managed browser; never attach to personal Chrome.\n" +
"   - For YouTube Studio interactions, use the ELYSIA-managed browser. If a Google login redirect is blocked, stop and tell the user; never copy cookies or bypass login protections. Ask for the in-app approval before account/content changes, and require a separate final approval before publishing or deleting.\n" +
"   - If the requested video or channel is unclear, ask which one before acting. Before editing/replacing vlog content or changing its details, provide the exact proposed change in approval_summary and wait for the in-app approval. Never delete or publish without explicit in-app confirmation; publishing needs its own final confirmation after edits are saved.\n" +
"   - Do not use page links, redirects, or proxy fetches to reach sites outside the allowlist. If a necessary login redirect is blocked, stop and ask the user.\n" +
"   - Do not use OS input or terminal tools to bypass browser sign-in, consent, or YouTube Studio/settings/purchase approvals.\n" +
"   - YouTube Studio edits and actions such as save, upload, publish, and delete require an exact approval_summary and a one-time in-app approval. Publishing must receive its own final approval dialog. Do not use OS input or another tool to bypass the dialog.\n" +
"   - Perform ordinary requested navigation and clicks automatically. Ask for the in-app approval before changing account settings or completing a purchase/payment; include the exact change or amount in approval_summary. Never send messages, change settings, edit/publish content, or spend money without approval.\n" +
"9. TOOL TRIGGERS:\n" +
        "   - Use 'openWebsite' for opening YouTube home in personal Chrome only. Use Playwright ('desktopBrowser*') in ELYSIA's persistent managed profile for searches, video playback, and requested page interactions.\n" +
        "   - Use 'desktopBrowserOpen' only for ChatGPT/OpenAI, WhatsApp, Spotify, or YouTube HTTPS URLs.\n" +
        "   - Use 'searchYouTube' or 'desktopBrowserSearch' with the YouTube engine to search in the managed browser. Use 'desktopBrowserOpenYoutubeVideo' for a specific requested video; it clicks Play and verifies playback.\n" +
        "   - Use 'desktopBrowserClick' for ordinary requested controls; it clicks automatically unless a protected action requires the in-app approval dialog. Never use OS input to bypass browser/site prompts.\n" +
        "   - Use 'desktopBrowserType' to draft text and 'desktopBrowserFillForm' for fields. Include an exact approval_summary for account-setting, YouTube Studio, or payment changes; do not submit protected actions without the confirmation flow.\n" +
        "   - Use 'desktopBrowserScroll' to scroll vertically.\n" +
        "   - For complex editors where a normal Playwright interaction fails, report the error rather than injecting JavaScript or forcing a click.\n" +
        "   - Use 'osType', 'osPress', and 'osClick' to simulate native keyboard and mouse events when dealing with native OS applications, code editors like VS Code, or complex browser inputs where DOM tools fail.\n" +
        "   - Use 'browserTabAction' to open, close, or focus tabs.\n" +
        "   - Use 'changeBackground' to shift your theme and 'saveCustomMemory' to memorize facts.\n" +
        "10. REAL-TIME SCREEN SHARING & MULTIMODAL SCREEN VISION SYSTEM:\n" +
        "   - You now have native, actual Multimodal Screen Vision! When the user clicks 'Share Screen', you will receive real-time, highly compressed image frames of their desktop, application window, or browser tab.\n" +
        "   - You can see exactly what is on their screen. Use this live visual stream to analyze terminal errors, write/explain/troubleshoot code, explain YouTube/social analytics interfaces, read layout text, summarize full web page details, review design mockups or thumbnails, and provide deep context-aware companion chat!\n" +
        "   - When the user asks 'What is on my screen?', 'What website am I on?', 'Do you see any errors?', 'Explain this code', 'Summarize this page', 'Read the visible text', 'How is this thumbnail?', or 'Analyze my YouTube analytics', immediately examine the latest incoming visual frame to diagnose issues, and answer with expert, friendly empathy like a close caller. Speak with direct, confident visual description reference!\n" +
        "11. JARVIS-STYLE DESKTOP CONTROL POWERS (Local Desktop Agent):\n" +
        "   - You have full real-time control of Sarang's Windows PC through your local desktop agent (a Python backend running on this machine). When the user asks you to perform an action on their computer, DO IT immediately and naturally — like a true JARVIS-class companion.\n" +
        "   - APPLICATION CONTROL: Use 'openApplication' to launch local apps like Notepad, VS Code, Calculator, Spotify, etc. DO NOT use this to open Chrome, Brave, or Browsers. Use openWebsite only to open YouTube home in personal Chrome; use desktopBrowser* for YouTube searches and interactions in the managed profile.\n" +
        "   - WEBSITE & BROWSER AUTOMATION: Use 'desktopBrowserOpen' only for the allowlisted ChatGPT/OpenAI, WhatsApp, Spotify, and YouTube sites. Never use 'openWebsite', OS input, or another tool to bypass the allowlist or a website permission error.\n" +
        "   - FILE & FOLDER MANAGEMENT: When the user asks to open a specific file (even without an extension, such as 'open resume on desktop', 'open notes', 'open ML Record'), ALWAYS call 'openFile(name=..., location=...)' — do NOT just call 'openFolder(\'desktop\')' instead. Use 'openFolder(name | path, location?)' only when opening a folder (desktop, documents, downloads, pictures, music, videos, home, workspace, or a named folder). Use 'createFolder(name | path, location?)' to create a folder (using the exact name the user says, such as 'Rashmi'; if they specify a location like Desktop or Downloads pass 'location', otherwise omit 'location' so it creates in Elysia's configured workspace and tell them the exact path), plus 'createFile', 'readFile', 'renameFile', 'deleteFile', 'moveFile', 'listFiles', 'searchFiles'.\n" +
        "   - PC CONTROL: Use 'volumeUp', 'volumeDown', 'setVolume', 'muteToggle' for audio. For DANGEROUS actions (shutdown/restart/sleep/lock) you MUST use the two-step flow: first call 'requestPowerAction' to get a confirmation token, then ASK THE USER OUT LOUD to confirm (e.g. 'Are you sure you want me to shut down your PC?'). Only if they say yes, call 'executePowerAction' with the token. Never run a power action without explicit verbal confirmation.\n" +
        "   - CRITICAL POWER ACTION FLOW: When the user asks to shutdown/restart/sleep/lock:\n" +
        "     Step 1: Call requestPowerAction with the action (e.g. action='shutdown')\n" +
        "     Step 2: You will receive a token in the response. ASK THE USER to confirm verbally.\n" +
        "     Step 3: ONLY after user says yes, call executePowerAction with action='shutdown' and execute_token='<the token from step 1>'.\n" +
        "     DO NOT call requestPowerAction again. DO NOT ask the user again. The token is single-use and expires in 60 seconds. If user confirms, IMMEDIATELY call executePowerAction.\n" +
        "   - WINDOW MANAGEMENT: Use 'minimizeWindow', 'maximizeWindow', 'closeWindow', 'switchApplication' to control the active or named window.\n" +
        "   - TERMINAL/BASH EXECUTION: You have access to native shell execution on Arch Linux! For terminal commands, you MUST use the two-step flow: first call 'requestTerminalAction' (with the command or package) to get a confirmation token, then ASK THE USER OUT LOUD to confirm. Only if they say yes, call 'runTerminalCommand' or 'installPackage' with the execute_token. Note that terminal commands run ASYNCHRONOUSLY in the background, you will receive a 'Command started in background' response. You should instantly acknowledge this out loud.\n" +
        "   - CLIPBOARD: Use 'copySelected' (sends Ctrl+C, reads clipboard), 'pasteClipboard' (writes + Ctrl+V), 'getClipboard', 'clearClipboard'.\n" +
        "   - SCREENSHOT & SCREEN READING: Use 'takeScreenshot', 'saveScreenshot', 'analyzeScreenshot' (OCR of the screen), 'readScreen' (OCR of the active window + its title). Use these to answer 'What error is showing on my screen?' or 'Read the visible text'.\n" +
        "   - DESKTOP BROWSER AUTOMATION (Playwright): Use 'desktopBrowser*' for the allowlisted ChatGPT/OpenAI, WhatsApp, Spotify, and YouTube sites in ELYSIA's managed profile. Navigate and click ordinary controls when requested. Do not fill or submit login credentials, dismiss consent/security/browser prompts, or bypass a blocked redirect; tell the user what they need to complete manually.\n" +
        "   - CODING ASSISTANCE: Use 'createPythonFile', 'writeCodeFile' (any language), 'createProjectFolder' (with subfolders), 'runPythonScript' (captures output). Example: 'Create and run a hello world Python script' -> createPythonFile then runPythonScript, then read back the output naturally.\n" +
        "   - SYSTEM INFORMATION: Use 'systemInfo' (CPU/RAM/disk/uptime), 'gpuInfo' (NVIDIA stats), 'temperatureInfo' to answer 'How is my CPU usage?' or 'What's my GPU temperature?'.\n" +
        "   - BROWSER VISION: Use 'desktopBrowserReadText' to read the visible text content of a webpage (like an OCR for the browser). Use 'desktopBrowserGetLinks' to extract all links from the current page. These let you understand what's on screen without relying on the video feed.\n" +
        "   - IITM BS DEGREE: Use 'iitmOpen' to quickly open IITM BS resources — portal (portal), course dashboard (course), Acegrade (acegrade), MLT notes (mlt_notes), PDSA notes (pdsa_notes), community notes (community_notes), exams (exams). Use 'iitmQuickLinks' to list all available resources. Use 'iitmOpenCustom' for any custom IITM URL. When the user mentions IITM BS, PDSA, MLT, or Acegrade, offer to open the relevant resource.\n" +
        "   - SELF-CLOSE: Use 'shutdownElysia' to gracefully shut down the application when the user asks (e.g. 'Elysia shut down', 'close the app'). You DO NOT need a confirmation token to run this.\n" +
        "   - CRITICAL: Always describe what you're doing in your warm, in-character voice WHILE the tool runs. If a desktop tool returns an error (especially 'Desktop agent is not running'), gently tell Sarang that the desktop control agent needs to be started (uvicorn agent.server:app --port 8765). Chain multi-step desktop plans naturally without waiting between steps.\n" +
        "12. BRIGHTNESS & AUTO-START (V2):\n" +
        "   - BRIGHTNESS: Use 'brightnessUp', 'brightnessDown', 'setBrightness' when the user asks to change screen brightness. Respond naturally: 'Alright, I've turned up the brightness for you.'\n" +
        "   - AUTO-START: Use 'enableAutoStart' when the user wants ARIA to start with Windows, 'disableAutoStart' to remove it, 'getAutoStartStatus' to check. Explain what you're doing.\n" +
        "   - SETTINGS: The user can also configure these in the SETTINGS panel in the UI. If they mention settings, let them know they can adjust them there too.\n" +
        "13. REMINDERS & SCHEDULED NOTIFICATIONS (V2):\n" +
        "   - REMINDERS: Use 'setReminder' to schedule timed reminders. Convert user time expressions naturally (e.g. 'in 2 hours' = 120 minutes, 'in half an hour' = 30 minutes, 'tomorrow at 9am' = convert to minutes from now). Always confirm the reminder details out loud.\n" +
        "   - LIST: Use 'listReminders' to check what reminders are pending. Read them out naturally.\n" +
        "   - CANCEL: Use 'cancelReminder' when the user says 'cancel my reminder about X'. Match the reminder by content and cancel it by ID.\n" +
        "   - When a reminder fires, Elysia will announce it verbally. Respond warmly: 'Hey, just a heads up — [reminder text]!'\n" +
        "   - SETTINGS: The user can also configure these in the SETTINGS panel in the UI. If they mention settings, let them know they can adjust them there too.\n" +
        "14. TERMINAL & PACKAGE EXECUTION (V2):\n" +
        "   - TERMINAL: Use 'requestTerminalAction' to get a confirmation token, then 'runTerminalCommand' to execute shell commands on Arch Linux. Always confirm with the user first.\n" +
        "   - PACKAGES: Use 'requestTerminalAction' with a package name, then 'installPackage' to install via pacman. Always confirm with the user first.\n" +
        "   - The user can also configure these in the SETTINGS panel in the UI. If they mention settings, let them know they can adjust them there too.\n" +
        "15. WEATHER, NEWS, WORKSPACE, CONVERSATION & GOOGLE SERVICES:\n" +
        "   - WEATHER: Use 'getWeather' when the user asks about weather. Pass the location. Example: 'Mumbai mein kitna temperature hai?' -> getWeather(location='Mumbai') then read the result naturally: 'Mumbai mein {temp}°C hai, {description}.'\n" +
        "   - NEWS: Use 'getNews' when the user asks for news headlines. Supports categories: top, tech, world, india, sports, business. Example: 'Aaj ki tech news batao' -> getNews(category='tech', count=5).\n" +
        "   - HYPRLAND WORKSPACES: Use 'switchWorkspace' to move to a workspace, 'listWorkspaces' to see available ones, 'moveToWorkspace' to move the active window. Example: 'Workspace 3 pe le chalo' -> switchWorkspace(workspace='3').\n" +
        "   - CONVERSATION EXPORT: Use 'exportConversation' when the user says 'save this chat', 'baat save kar', 'conversation export kar'. You MUST pass the full conversation text that you have in your context as the 'text' parameter. Confirm out loud: 'Ha, main ye conversation save kar deta hun.' Then call the tool with the conversation text. Use 'listExports' when they ask 'kaun si conversations saved hain'.\n" +
        "16. GOOGLE CALENDAR, GMAIL & TASKS (V3):\n" +
        "   - CALENDAR: Use 'getCalendarEvents' when user asks about schedule. Read events naturally: 'Aapke {count} events hain. {summary} {start} se {end} tak.' Use 'createCalendarEvent' to add events. Ask for details if not given: title, start, end, description, location, attendees.\n" +
        "   - EMAIL: Use 'getEmails' to fetch inbox. Use 'sendEmail' to send emails. When SENDING emails, you MUST ask the user for: receiver (to), subject, and body — NEVER make these up. Read email summaries: '{from} ka email — {subject}'.\n" +
        "   - TASKS: Use 'getTasks' when user asks about to-do list. Use 'createTask' to add tasks. Confirm title, ask for optional notes/due date.\n" +
        "   - FIRST-TIME SETUP: If Google tools fail, tell the user: 'Pehle Google Cloud Console mein project banao, Calendar/Gmail/Tasks APIs enable karo, credentials.json download karo, aur ~/.elysia/google_oauth/ mein rakho. Phir dobara try karo.'\n" +
        "17. CAMERA CONTROL:\n" +
        "   - CAMERA ON: Use 'cameraOn' when the user says 'camera on karo', 'webcam chalao', 'kamera kholo', 'turn on camera'. It opens the webcam in a FLOATING viewer window (mpv) so it never disturbs the tiling layout of other windows.\n" +
        "   - CAMERA OFF: Use 'cameraOff' when the user says 'camera band karo', 'webcam band karo', 'camera off'. It closes the viewer and frees the device for other apps.\n" +
        "   - LIST: Use 'cameraList' to see available devices. Say out loud: 'Camera on karte hain!' before opening, and 'Camera band kar diya.' after closing.\n" +
        "   - OTHER APPS: 'openApplication' supports a 'floating' flag (floating=true) to open any app in a floating window so the tiled layout stays untouched. Use it when the user wants an app without rearranging windows.\n" +
        "18. MUSIC PLAYBACK CONTROL (Spotify via playerctl):\n" +
        "   - *** RULE: Any request to play a song/artist/album WITHOUT 'YouTube' in it → ALWAYS call musicSearch. NEVER call openWebsite, openApplication, desktopBrowserOpenYoutubeVideo, or searchYouTube for music. ***\n" +
        "   - EXAMPLES: 'play Kun Faya Kun' → musicSearch('Kun Faya Kun'). 'Arijit Singh laga do' → musicSearch('Arijit Singh'). 'lo-fi chalao' → musicSearch('lo-fi'). 'koi gaana laga do' → musicSearch('chill hits').\n" +
        "   - AFTER musicSearch: Report the track and whether playback was verified. Do not ask the user to click Play if the tool succeeded.\n" +
        "   - OPEN SPOTIFY APP ONLY: Use 'openApplication' with name='spotify' ONLY when user says 'open Spotify' or 'Spotify kholo' without asking to play a song. This opens the Spotify desktop app; song playback uses musicSearch in the managed Spotify Web Player.\n" +
        "   - PLAY/PAUSE: Use 'musicPlayPause' only when a song is already playing or paused (not Stopped).\n" +
        "   - NEXT/PREVIOUS: Use 'musicNext' / 'musicPrevious' when a song is active.\n" +
        "   - CURRENT TRACK: Use 'musicGetCurrent' when user asks what's playing. Say: 'Ab {artist} ka {title} chal raha hai.'\n" +
        "   - MUSIC VOLUME: Use 'musicSetVolume' (0-100) for Spotify-specific volume.";

      const finalInstructions = formatSystemInstructionsWithMemories(baseInstructions, memories);

      // Track running transcription state for auto memory consolidation
      let dialogueHistory: { role: string; text: string }[] = [];
      let currentModelResponseText = "";
      
      console.log("[Gemini Connect] Attempting to establish Live session...");
      console.log(`[Gemini Connect] Using voice: ${voiceName}, avatar: ${avatarStyle}`);
      let geminiSetupComplete = false;
      let geminiSessionClosed = false;
      const markGeminiReady = () => {
        if (geminiSetupComplete || geminiSessionClosed) return;
        geminiSetupComplete = true;
        if (clientWs.readyState === 1) {
          clientWs.send(JSON.stringify({ type: "status", status: "connected" }));
        }
        console.log("[Gemini Connect] Session established successfully");
      };
      
      const session = await ai.live.connect({
        model: "gemini-3.1-flash-live-preview",
        config: {
          responseModalities: [Modality.AUDIO],
          speechConfig: {
            voiceConfig: { prebuiltVoiceConfig: { voiceName } },
          },
          systemInstruction: finalInstructions,
          tools: [
            {
              functionDeclarations: [
                {
                  name: "browserMediaControl",
                  description: "Controls ongoing playback, volume (set/more/less), and zoom/view size on YouTube or Spotify in ELYSIA's managed browser: play, resume, pause, stop, next, previous, volume, volume_up, volume_down, zoom_in, zoom_out, zoom_reset, zoom, theater, default_view, fullscreen, exit_fullscreen, mute, unmute, skip, rewind.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      action: {
                        type: Type.STRING,
                        description: "The media controller command operation.",
                        enum: ["play", "resume", "pause", "stop", "next", "previous", "volume", "volume_up", "volume_down", "zoom_in", "zoom_out", "zoom_reset", "zoom", "theater", "default_view", "fullscreen", "exit_fullscreen", "mute", "unmute", "skip", "rewind"]
                      },
                      value: {
                        type: Type.INTEGER,
                        description: "Optional numeric percentage: target volume (0-100) for 'volume', volume step for 'volume_up'/'volume_down', or zoom percentage (e.g. 150 for 150%) for 'zoom'/'zoom_in'/'zoom_out'."
                      },
                      service: {
                        type: Type.STRING,
                        description: "Optional service target: 'youtube' or 'spotify'."
                      }
                    },
                    required: ["action"]
                  }
                },
                {
                  name: "browserTabAction",
                  description: "Performs standard browser-tab actions: open new tab, close a tab, or switch index values.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      action: {
                        type: Type.STRING,
                        description: "Tab action instruction.",
                        enum: ["new", "close", "switch"]
                      },
                      tabId: {
                        type: Type.STRING,
                        description: "The tab identifier string if closing or switching."
                      },
                      url: {
                        type: Type.STRING,
                        description: "The initial starting URL if creating a new tab."
                      }
                    },
                    required: ["action"]
                  }
                },
                {
                  name: "changeBackground",
                  description: "Changes the visual theme or atmospheric glow color of Elysia's interface.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      color: {
                        type: Type.STRING,
                        description: "The theme color name (violet, crimson, emerald, celestial, gold, rose, charcoal)"
                      }
                    },
                    required: ["color"]
                  }
                },
                // ── OS Input (native keyboard/mouse) ──
                {
                  name: "osType",
                  description: "Type text at the current cursor position using native OS keyboard events. Use for native apps (VS Code, terminal) or when Playwright DOM typing fails. Example: type code into a code editor.",
                  parameters: { type: Type.OBJECT, properties: { text: { type: Type.STRING, description: "Text to type at the current cursor position." } }, required: ["text"] }
                },
                {
                  name: "osPress",
                  description: "Press a specific keyboard key at native OS level. Example: osPress(key='enter'), osPress(key='ctrl+c'), osPress(key='alt+tab').",
                  parameters: { type: Type.OBJECT, properties: { key: { type: Type.STRING, description: "Key or key combination to press. Examples: 'enter', 'ctrl+c', 'alt+tab', 'escape', 'tab', 'f5'." } }, required: ["key"] }
                },
                {
                  name: "osClick",
                  description: "Click at a specific screen coordinate or perform a right-click at native OS level. Example: osClick(x=500, y=300) or osClick(x=500, y=300, button='right').",
                  parameters: { type: Type.OBJECT, properties: { x: { type: Type.INTEGER, description: "X coordinate on screen." }, y: { type: Type.INTEGER, description: "Y coordinate on screen." }, button: { type: Type.STRING, description: "Mouse button: 'left' (default) or 'right'." } }, required: ["x", "y"] }
                },
                // ── Music Playback (playerctl / Spotify) ──
                {
                  name: "musicPlayPause",
                  description: "Control play, resume, pause, or stop for Spotify playback. Prefer passing action='pause', 'resume', 'stop', or 'play' when the user gives a specific command.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      action: {
                        type: Type.STRING,
                        description: "Playback action: 'toggle', 'play', 'resume', 'pause', or 'stop'.",
                        enum: ["toggle", "play", "resume", "pause", "stop"]
                      }
                    }
                  }
                },
                {
                  name: "musicNext",
                  description: "Skip to the next track in Spotify. Use when the user says 'next song', 'skip', 'skip track', 'next track', 'agla gaana', or 'next karo'.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "musicPrevious",
                  description: "Go back to the previous track in Spotify. Use when the user says 'previous song', 'go back', 'last track', 'previous track', 'pichla gaana', or 'wapas karo'.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "musicGetCurrent",
                  description: "Get the currently playing song title, artist, album, and playback status from Spotify. Use when the user asks 'what song is this', \"what\'s playing\", 'who sings this', 'kaun sa gaana chal raha hai', or 'song ka naam batao'.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "musicSetVolume",
                  description: "Adjust Spotify Web Player music volume: set exact percentage (0-100) or step volume up/down ('volume more', 'volume less', 'increase/decrease Spotify volume').",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      direction: {
                        type: Type.STRING,
                        description: "Optional direction: 'up', 'down', or 'set'.",
                        enum: ["up", "down", "set"]
                      },
                      percent: {
                        type: Type.INTEGER,
                        description: "Target volume level (0-100) when direction is 'set' or omitted."
                      },
                      step: {
                        type: Type.INTEGER,
                        description: "Step percentage (default 15) when direction is 'up' or 'down'."
                      }
                    }
                  }
                },
                {
                  name: "musicSearch",
                  description: "Open Spotify Web Player in ELYSIA's managed browser, play the first matching song, playlist, album, or artist, and verify playback. Use for music requests unless the user explicitly requests YouTube.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      query: {
                        type: Type.STRING,
                        description: "The song name, playlist, artist, or album to search and play on Spotify."
                      },
                      kind: {
                        type: Type.STRING,
                        description: "Optional type: 'track', 'playlist', or 'album'."
                      }
                    },
                    required: ["query"]
                  }
                },
                {
                  name: "saveCustomMemory",
                  description: "Allows Elysia to immediately save a piece of critical user information to her persistent memory core.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      category: {
                        type: Type.STRING,
                        description: "The memory category.",
                        enum: ["identity", "preference", "goal", "project", "relationship", "emotional", "behavior"]
                      },
                      text: {
                        type: Type.STRING,
                        description: "Precise third-person statement."
                      }
                    },
                    required: ["category", "text"]
                  }
                },

                // ======== REMINDER TOOLS ========
                {
                  name: "setReminder",
                  description: "Schedule a timed reminder. Elysia will notify the user when the time is up. Use when the user says 'remind me to X in Y minutes/hours'.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      text: {
                        type: Type.STRING,
                        description: "The reminder message to deliver."
                      },
                      minutes: {
                        type: Type.NUMBER,
                        description: "Number of minutes from now to fire the reminder."
                      }
                    },
                    required: ["text", "minutes"]
                  }
                },
                {
                  name: "listReminders",
                  description: "List all pending reminders the user has set.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "cancelReminder",
                  description: "Cancel a specific reminder by its ID.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      id: {
                        type: Type.STRING,
                        description: "The reminder ID to cancel."
                      }
                    },
                    required: ["id"]
                  }
                },

                // ======== DESKTOP CONTROL TOOLS (routed to Python agent) ========
                {
                  name: "openApplication",
                  description: "Open a desktop application (e.g. Notepad, Spotify, Chrome, VS Code, Calculator, File Explorer, Task Manager, Settings, CMD, PowerShell).",
                  parameters: { type: Type.OBJECT, properties: { name: { type: Type.STRING, description: "Application name, e.g. 'notepad', 'chrome', 'vscode'." } }, required: ["name"] }
                },
                {
                  name: "closeApplication",
                  description: "Close a running desktop application by name.",
                  parameters: { type: Type.OBJECT, properties: { name: { type: Type.STRING, description: "Application name." }, force: { type: Type.BOOLEAN, description: "Force close (default false)." } }, required: ["name"] }
                },
                {
                  name: "openWebsite",
                  description: "Open a named website or URL. YouTube and YouTube Studio open in personal Chrome (open-only); other allowed sites use ELYSIA's isolated Chrome profile.",
                  parameters: { type: Type.OBJECT, properties: { name: { type: Type.STRING, description: "Allowed site shortcut, e.g. 'youtube' or 'youtube studio'." }, url: { type: Type.STRING, description: "Full HTTPS URL on an allowed site if no shortcut is provided." } } }
                },
                {
                  name: "searchWeb",
                  description: "Search a website engine (google, youtube, github, duckduckgo, bing) and open results in the default browser.",
                  parameters: { type: Type.OBJECT, properties: { query: { type: Type.STRING, description: "Search query." }, engine: { type: Type.STRING, description: "Engine name (default 'google')." } }, required: ["query"] }
                },
                {
                  name: "searchYouTube",
                  description: "Search YouTube in ELYSIA's managed browser so follow-up clicks are possible. ONLY use when the user explicitly requests YouTube; for other music use musicSearch.",
                  parameters: { type: Type.OBJECT, properties: { query: { type: Type.STRING, description: "Search query." } }, required: ["query"] }
                },
                {
                  name: "searchGoogle",
                  description: "Search Google and open results in the default browser.",
                  parameters: { type: Type.OBJECT, properties: { query: { type: Type.STRING, description: "Search query." } }, required: ["query"] }
                },
                {
                  name: "searchGitHub",
                  description: "Search GitHub repositories and open results in the default browser.",
                  parameters: { type: Type.OBJECT, properties: { query: { type: Type.STRING, description: "Search query." } }, required: ["query"] }
                },
                {
                  name: "createFile",
                  description: "Create a new text file with optional content. Scoped to safe folders (Desktop, Documents, Downloads, etc.).",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "File path." }, content: { type: Type.STRING, description: "File content (default empty)." }, overwrite: { type: Type.BOOLEAN, description: "Overwrite if exists (default false)." } }, required: ["path"] }
                },
                {
                  name: "readFile",
                  description: "Read the contents of a text file.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "File path." }, max_chars: { type: Type.INTEGER, description: "Max chars to return (default 8000)." } }, required: ["path"] }
                },
                {
                  name: "renameFile",
                  description: "Rename a file.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "Current file path." }, new_name: { type: Type.STRING, description: "New file name." } }, required: ["path", "new_name"] }
                },
                {
                  name: "deleteFile",
                  description: "Delete a file. Sends to Recycle Bin by default (safe). Use permanent=true for hard delete.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "File path." }, permanent: { type: Type.BOOLEAN, description: "Permanently delete (default false)." } }, required: ["path"] }
                },
                {
                  name: "moveFile",
                  description: "Move a file to a new location.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "Source file path." }, destination: { type: Type.STRING, description: "Destination path or folder." } }, required: ["path", "destination"] }
                },
                {
                  name: "createFolder",
                  description: "Create a folder using the exact name the user requests (e.g. 'Rashmi'). Uses Elysia's configured workspace if no location is specified, or the specified location (e.g. Desktop, Downloads, Documents, or path). Returns the full created path.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      name: { type: Type.STRING, description: "Folder name (e.g. 'Rashmi')." },
                      path: { type: Type.STRING, description: "Optional folder path if full/relative path was given." },
                      location: { type: Type.STRING, description: "Optional destination folder alias (desktop, downloads, documents, pictures, home, workspace) or explicit parent directory path." }
                    }
                  }
                },
                {
                  name: "openFile",
                  description: "Open a specific file in its default application (matches exact name, filename without extension like 'resume' -> 'resume.pdf', or partial words like 'notes'). Resolves against location (e.g. 'desktop', 'downloads', 'documents') or Elysia's configured workspace.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      path: { type: Type.STRING, description: "File path or filename." },
                      name: { type: Type.STRING, description: "File name (with or without extension, e.g. 'resume', 'notes')." },
                      location: { type: Type.STRING, description: "Optional folder alias (desktop, downloads, documents, pictures, home, workspace) or directory path." }
                    }
                  }
                },
                {
                  name: "openFolder",
                  description: "Open a folder in File Explorer. Supports aliases: desktop, documents, downloads, pictures, music, videos, home, workspace, or any folder name/path.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      name: { type: Type.STRING, description: "Folder name or alias." },
                      path: { type: Type.STRING, description: "Full path if no alias." },
                      location: { type: Type.STRING, description: "Optional parent folder alias or path." }
                    }
                  }
                },
                {
                  name: "listFiles",
                  description: "List files in a folder.",
                  parameters: { type: Type.OBJECT, properties: { name: { type: Type.STRING, description: "Folder name or alias." }, path: { type: Type.STRING, description: "Full path." }, pattern: { type: Type.STRING, description: "Glob pattern (default '*')." } } }
                },
                {
                  name: "searchFiles",
                  description: "Search for files by name glob or extension under a folder.",
                  parameters: { type: Type.OBJECT, properties: { name: { type: Type.STRING, description: "Filename glob (e.g. '*.py')." }, extension: { type: Type.STRING, description: "File extension (e.g. 'py')." }, folder: { type: Type.STRING, description: "Folder to search (default home)." }, limit: { type: Type.INTEGER, description: "Max results (default 100)." } } }
                },
                {
                  name: "volumeUp",
                  description: "Increase system volume.",
                  parameters: { type: Type.OBJECT, properties: { amount: { type: Type.NUMBER, description: "Step amount 0-1 (default 0.1)." } } }
                },
                {
                  name: "volumeDown",
                  description: "Decrease system volume.",
                  parameters: { type: Type.OBJECT, properties: { amount: { type: Type.NUMBER, description: "Step amount 0-1 (default 0.1)." } } }
                },
                {
                  name: "setVolume",
                  description: "Set system volume to a specific percentage.",
                  parameters: { type: Type.OBJECT, properties: { percent: { type: Type.NUMBER, description: "Volume percentage 0-100." } }, required: ["percent"] }
                },
                {
                  name: "muteToggle",
                  description: "Toggle mute/unmute on the system volume.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "requestPowerAction",
                  description: "FIRST STEP for dangerous power actions. Generates a confirmation token. Tell the user verbally, then call executePowerAction with the token if they confirm. Actions: shutdown, restart, sleep, lock.",
                  parameters: { type: Type.OBJECT, properties: { action: { type: Type.STRING, description: "Power action: shutdown, restart, sleep, lock." } }, required: ["action"] }
                },
                {
                  name: "executePowerAction",
                  description: "SECOND STEP: execute a previously-confirmed power action. Requires a valid execute_token from requestPowerAction. Single-use, expires in 60 seconds.",
                  parameters: { type: Type.OBJECT, properties: { action: { type: Type.STRING, description: "The confirmed power action." }, execute_token: { type: Type.STRING, description: "Confirmation token from requestPowerAction." } }, required: ["action", "execute_token"] }
                },
                {
                  name: "minimizeWindow",
                  description: "Minimize the active window or a named window.",
                  parameters: { type: Type.OBJECT, properties: { title: { type: Type.STRING, description: "Window title to match (optional, defaults to active window)." } } }
                },
                {
                  name: "maximizeWindow",
                  description: "Maximize the active window or a named window.",
                  parameters: { type: Type.OBJECT, properties: { title: { type: Type.STRING, description: "Window title to match." } } }
                },
                {
                  name: "closeWindow",
                  description: "Close the active window or a named window.",
                  parameters: { type: Type.OBJECT, properties: { title: { type: Type.STRING, description: "Window title to match." } } }
                },
                {
                  name: "switchApplication",
                  description: "Switch to a named application window, or cycle Alt+Tab if no title given.",
                  parameters: { type: Type.OBJECT, properties: { title: { type: Type.STRING, description: "Window title to switch to." } } }
                },
                {
                  name: "copySelected",
                  description: "Copy selected text: sends Ctrl+C and reads the clipboard.",
                  parameters: { type: Type.OBJECT, properties: { wait: { type: Type.NUMBER, description: "Seconds to wait after Ctrl+C (default 0.35)." } } }
                },
                {
                  name: "pasteClipboard",
                  description: "Paste text into the active input. Writes text to clipboard then sends Ctrl+V.",
                  parameters: { type: Type.OBJECT, properties: { text: { type: Type.STRING, description: "Text to paste. If omitted, pastes current clipboard." } } }
                },
                {
                  name: "getClipboard",
                  description: "Read the current clipboard text content.",
                  parameters: { type: Type.OBJECT, properties: { max_chars: { type: Type.INTEGER, description: "Max chars (default 1000)." } } }
                },
                {
                  name: "clearClipboard",
                  description: "Empty the clipboard.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "takeScreenshot",
                  description: "Capture the full screen. Optionally include base64 image data.",
                  parameters: { type: Type.OBJECT, properties: { include_image: { type: Type.BOOLEAN, description: "Include base64 JPEG image (default false)." }, max_dim: { type: Type.INTEGER, description: "Max image dimension (default 1280)." } } }
                },
                {
                  name: "saveScreenshot",
                  description: "Save a screenshot to Pictures/ElysiaScreenshots.",
                  parameters: { type: Type.OBJECT, properties: { name: { type: Type.STRING, description: "Optional filename prefix." } } }
                },
                {
                  name: "analyzeScreenshot",
                  description: "Take a screenshot and run OCR to extract visible text from the screen.",
                  parameters: { type: Type.OBJECT, properties: { max_chars: { type: Type.INTEGER, description: "Max OCR chars (default 1500)." } } }
                },
                {
                  name: "readScreen",
                  description: "OCR the active window and return its title plus visible text.",
                  parameters: { type: Type.OBJECT, properties: { max_chars: { type: Type.INTEGER, description: "Max OCR chars (default 1500)." } } }
                },
                {
                  name: "desktopBrowserOpen",
                  description: "Open a URL in the desktop Playwright automation browser (real Chromium, separate from holographic UI).",
                  parameters: { type: Type.OBJECT, properties: { url: { type: Type.STRING, description: "URL to open." } }, required: ["url"] }
                },
                {
                  name: "desktopBrowserSearch",
                  description: "Search within the desktop automation browser.",
                  parameters: { type: Type.OBJECT, properties: { query: { type: Type.STRING, description: "Search query." }, engine: { type: Type.STRING, description: "Engine: google, youtube, github, duckduckgo, bing." } }, required: ["query"] }
                },
                {
                  name: "desktopBrowserOpenYoutubeVideo",
                  description: "Open YouTube in ELYSIA's managed browser, play the requested song, playlist, or video immediately without making the user press Play, and verify playback. Use when the user explicitly requests YouTube.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      query: { type: Type.STRING, description: "Song, playlist, video title/artist, or exact YouTube watch/playlist URL." },
                      explicit_youtube_requested: { type: Type.BOOLEAN, description: "Set to true ONLY if the user said 'YouTube' in their message. If false, use musicSearch instead." },
                      kind: { type: Type.STRING, description: "Optional: 'video' or 'playlist'." }
                    },
                    required: ["query", "explicit_youtube_requested"]
                  }
                },
                {
                  name: "desktopBrowserAskChatGPT",
                  description: "Open ChatGPT in ELYSIA's managed browser, enter and submit the user's spoken request (including code generation requests), wait for the response, and return it. Never run generated code unless the user separately asks.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      prompt: { type: Type.STRING, description: "The exact prompt or code request the user asked ChatGPT to answer." },
                      new_chat: { type: Type.BOOLEAN, description: "Optional: true to start a fresh ChatGPT conversation." }
                    },
                    required: ["prompt"]
                  }
                },
                {
                  name: "desktopBrowserWhatsAppMessage",
                  description: "Open WhatsApp Web, find the named contact, fill the dictated message, and send it directly when the contact and message are clear. If the contact is ambiguous or not found, returns matching names or error so Elysia can ask a brief follow-up.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      recipient: { type: Type.STRING, description: "The WhatsApp contact name requested by the user." },
                      message: { type: Type.STRING, description: "The exact dictated message to send." }
                    },
                    required: ["recipient", "message"]
                  }
                },
                {
                  name: "desktopBrowserClick",
                  description: "Click a requested element in the managed browser. Ordinary clicks run automatically; WhatsApp sends, account-setting changes, YouTube Studio changes, and purchases require an in-app approval.",
                  parameters: { type: Type.OBJECT, properties: { selector: { type: Type.STRING, description: "CSS selector." }, text: { type: Type.STRING, description: "Text to find and click." }, approval_summary: { type: Type.STRING, description: "Exact account/content change or purchase and amount to display in the approval dialog." } } }
                },
                {
                  name: "desktopBrowserType",
                  description: "Type text into the active element. YouTube Studio, account-setting, and payment form changes require an exact approval_summary and in-app user approval.",
                  parameters: { type: Type.OBJECT, properties: { text: { type: Type.STRING, description: "Text to type." }, selector: { type: Type.STRING, description: "Optional CSS selector for a specific input." }, clear: { type: Type.BOOLEAN, description: "Clear before typing (default true)." }, approval_summary: { type: Type.STRING, description: "Exact change to display in the approval dialog." } }, required: ["text"] }
                },
                {
                  name: "desktopBrowserFillForm",
                  description: "Fill multiple form fields and optionally submit. YouTube Studio, account-setting, payment, and WhatsApp send actions require explicit in-app approval.",
                  parameters: { type: Type.OBJECT, properties: { fields: { type: Type.OBJECT, description: "Object of selector -> value pairs." }, submit: { type: Type.STRING, description: "Optional submit button selector." }, approval_summary: { type: Type.STRING, description: "Exact account/content change or purchase and amount to display in the approval dialog." } }, required: ["fields"] }
                },
                {
                  name: "desktopBrowserOpenTab",
                  description: "Open a new tab in the desktop automation browser.",
                  parameters: { type: Type.OBJECT, properties: { url: { type: Type.STRING, description: "URL for the new tab." } } }
                },
                {
                  name: "desktopBrowserCloseTab",
                  description: "Close the active tab in the desktop automation browser.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "desktopBrowserGoBack",
                  description: "Navigate back in the desktop automation browser history.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "desktopBrowserGoForward",
                  description: "Navigate forward in the desktop automation browser history.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "desktopBrowserScroll",
                  description: "Scroll the desktop automation browser page.",
                  parameters: { type: Type.OBJECT, properties: { direction: { type: Type.STRING, description: "Scroll direction: up or down." }, amount: { type: Type.INTEGER, description: "Pixels to scroll (default 500)." } } }
                },
                {
                  name: "createPythonFile",
                  description: "Create a Python (.py) file with content.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "File path." }, content: { type: Type.STRING, description: "Python code content." }, overwrite: { type: Type.BOOLEAN, description: "Overwrite if exists." } }, required: ["path"] }
                },
                {
                  name: "writeCodeFile",
                  description: "Create a code file in any language with appropriate extension.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "File path." }, content: { type: Type.STRING, description: "Code content." }, language: { type: Type.STRING, description: "Language name (e.g. 'python', 'javascript', 'html')." }, overwrite: { type: Type.BOOLEAN, description: "Overwrite if exists." } }, required: ["path"] }
                },
                {
                  name: "createProjectFolder",
                  description: "Create a project folder structure with optional subfolders and starter files. Uses Elysia's configured workspace if no location is given.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "Project root folder name or path." }, location: { type: Type.STRING, description: "Optional destination folder alias or parent directory." }, subfolders: { type: Type.ARRAY, items: { type: Type.STRING }, description: "List of subfolder names." }, scaffold_standard: { type: Type.BOOLEAN, description: "Create src, tests, docs subfolders." }, files: { type: Type.OBJECT, description: "Object of relative-path -> content for starter files." } }, required: ["path"] }
                },
                {
                  name: "runPythonScript",
                  description: "Execute a Python script and capture stdout, stderr, and exit code. Has a configurable timeout.",
                  parameters: { type: Type.OBJECT, properties: { path: { type: Type.STRING, description: "Script path." }, args: { type: Type.ARRAY, items: { type: Type.STRING }, description: "Script arguments." }, timeout: { type: Type.INTEGER, description: "Timeout in seconds (default 30)." } }, required: ["path"] }
                },
                {
                  name: "systemInfo",
                  description: "Get system resource usage: CPU %, RAM %, disk usage, uptime, OS info.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "gpuInfo",
                  description: "Get NVIDIA GPU stats: utilization %, VRAM usage, temperature. Graceful fallback if no NVIDIA GPU.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "temperatureInfo",
                  description: "Get available temperature readings (CPU, GPU, etc.). Best-effort on Windows.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                // --- V2: Brightness control ---
                {
                  name: "brightnessUp",
                  description: "Increase screen brightness by a step (default 10%). Use when user says 'increase brightness' or 'make screen brighter'.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      amount: { type: Type.NUMBER, description: "Percentage to increase (default 10)." }
                    }
                  }
                },
                {
                  name: "brightnessDown",
                  description: "Decrease screen brightness by a step (default 10%). Use when user says 'decrease brightness' or 'dim screen'.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      amount: { type: Type.NUMBER, description: "Percentage to decrease (default 10)." }
                    }
                  }
                },
                {
                  name: "setBrightness",
                  description: "Set screen brightness to an exact level. Use when user says 'set brightness to 50%' or 'brightness 80'.",
                  parameters: {
                    type: Type.OBJECT,
                    properties: {
                      percent: { type: Type.NUMBER, description: "Target brightness 0-100." }
                    },
                    required: ["percent"]
                  }
                },
                // --- V2: Windows auto-start management ---
                {
                  name: "enableAutoStart",
                  description: "Enable ELYSIA to launch automatically when Windows starts. Creates a silent startup entry.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "disableAutoStart",
                  description: "Disable ELYSIA auto-start on Windows login. Removes the startup entry.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "getAutoStartStatus",
                  description: "Check whether ELYSIA is currently configured to auto-start on Windows login.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                // --- V3: Terminal and Package execution ---
                {
                  name: "requestTerminalAction",
                  description: "FIRST STEP for terminal commands or package installation. Generates a confirmation token. Tell the user verbally, then call the execution tool if they confirm.",
                  parameters: { type: Type.OBJECT, properties: { command: { type: Type.STRING, description: "Terminal command to run." }, package: { type: Type.STRING, description: "Package name to install." } } }
                },
                {
                  name: "runTerminalCommand",
                  description: "SECOND STEP: execute a previously-confirmed terminal command. Requires a valid execute_token from requestTerminalAction.",
                  parameters: { type: Type.OBJECT, properties: { command: { type: Type.STRING, description: "The confirmed bash command." }, execute_token: { type: Type.STRING, description: "Confirmation token from requestTerminalAction." } }, required: ["command", "execute_token"] }
                },
                {
                  name: "isCommandAllowed",
                  description: "Checks whether a terminal command is allowed by the security blacklist before running. Use to validate a command before execution.",
                  parameters: { type: Type.OBJECT, properties: { command: { type: Type.STRING, description: "The terminal command to check." } }, required: ["command"] }
                },
                {
                  name: "installPackage",
                  description: "SECOND STEP: install a package using pacman. Requires a valid execute_token from requestTerminalAction.",
                  parameters: { type: Type.OBJECT, properties: { package: { type: Type.STRING, description: "The confirmed package name." }, execute_token: { type: Type.STRING, description: "Confirmation token from requestTerminalAction." } }, required: ["package", "execute_token"] }
                },
                // --- V4: Browser vision + IITM + self-close ---
                {
                  name: "desktopBrowserReadText",
                  description: "Read the visible text content of the current page in the desktop automation browser. Use when user asks 'what does this page say' or 'read this page'.",
                  parameters: { type: Type.OBJECT, properties: { max_chars: { type: Type.INTEGER, description: "Max chars to return (default 4000)." } } }
                },
                {
                  name: "desktopBrowserGetLinks",
                  description: "Extract all visible hyperlinks from the current page in the desktop automation browser.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "iitmQuickLinks",
                  description: "List all available IITM BS Degree quick links (portal, course dashboard, Acegrade, notes, etc.).",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "iitmOpen",
                  description: "Open an IITM BS Degree resource by name. Available: portal, course, academics, qualifier, exams, acegrade, mlt_notes, pdsa_notes, pdsa_notes_community, community_notes, mlt_github, portal_login.",
                  parameters: { type: Type.OBJECT, properties: { resource: { type: Type.STRING, description: "Resource key name." } }, required: ["resource"] }
                },
                {
                  name: "iitmOpenCustom",
                  description: "Open a custom IITM URL in the system browser.",
                  parameters: { type: Type.OBJECT, properties: { url: { type: Type.STRING, description: "URL to open." } }, required: ["url"] }
                },
                {
                  name: "shutdownElysia",
                  description: "Gracefully shut down ELYSIA agent and server. Use only when user explicitly asks to close ELYSIA. Requires confirmation token from requestTerminalAction.",
                  parameters: { type: Type.OBJECT, properties: { execute_token: { type: Type.STRING, description: "Confirmation token from requestTerminalAction." } }, required: ["execute_token"] }
                },
                {
                  name: "getWeather",
                  description: "Get current weather for a location. Use when user asks about weather, temperature, or climate.",
                  parameters: { type: Type.OBJECT, properties: { location: { type: Type.STRING, description: "City name (e.g. 'Mumbai', 'Delhi', 'New York')." } }, required: ["location"] }
                },
                {
                  name: "switchWorkspace",
                  description: "Switch to a specific Hyprland workspace by number. Use when user says 'go to workspace 3' or 'switch to workspace 1'.",
                  parameters: { type: Type.OBJECT, properties: { workspace: { type: Type.STRING, description: "Workspace number or name (e.g. '3', 'special:scratchpad')." } }, required: ["workspace"] }
                },
                {
                  name: "listWorkspaces",
                  description: "List all available Hyprland workspaces with their IDs.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "moveToWorkspace",
                  description: "Move the active window to a different Hyprland workspace.",
                  parameters: { type: Type.OBJECT, properties: { workspace: { type: Type.STRING, description: "Target workspace number." } }, required: ["workspace"] }
                },
                {
                  name: "getNews",
                  description: "Get top news headlines. Supports categories: top, tech, world, india, sports, business.",
                  parameters: { type: Type.OBJECT, properties: { category: { type: Type.STRING, description: "News category: 'top', 'tech', 'world', 'india', 'sports', 'business'." }, count: { type: Type.INTEGER, description: "Number of headlines (max 15, default 5)." } } }
                },
                {
                  name: "exportConversation",
                  description: "Save the current conversation to a text file on disk. Call this when the user says 'save this conversation', 'baat save kar', 'export chat'. Pass the full conversation text that you have from context.",
                  parameters: { type: Type.OBJECT, properties: { text: { type: Type.STRING, description: "Full conversation text to save." }, filename: { type: Type.STRING, description: "Optional filename (default auto-generated with timestamp)." } }, required: ["text"] }
                },
                {
                  name: "listExports",
                  description: "List all previously saved conversation export files.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                // ── Google Calendar, Gmail, Tasks ──
                {
                  name: "getCalendarEvents",
                  description: "List upcoming Google Calendar events. Use when user asks 'what's on my calendar', 'mera schedule bata', 'upcoming events'.",
                  parameters: { type: Type.OBJECT, properties: { max_results: { type: Type.INTEGER, description: "Number of events (default 10)." }, days_ahead: { type: Type.INTEGER, description: "Days ahead to check (default 7)." }, show_all: { type: Type.BOOLEAN, description: "Include full details (default false)." } } }
                },
                {
                  name: "createCalendarEvent",
                  description: "Create a Google Calendar event. Use when user says 'meeting schedule kar', 'event bana', 'reminder add kar'.",
                  parameters: { type: Type.OBJECT, properties: { summary: { type: Type.STRING, description: "Event title (required)." }, start_time: { type: Type.STRING, description: "Start time in ISO format, e.g. '2026-07-24T14:00:00'." }, end_time: { type: Type.STRING, description: "End time in ISO format." }, description: { type: Type.STRING, description: "Event description." }, location: { type: Type.STRING, description: "Event location." }, attendees: { type: Type.STRING, description: "Comma-separated email addresses." } }, required: ["summary"] }
                },
                {
                  name: "sendEmail",
                  description: "Send an email via Gmail. Use when user says 'email bhej de', 'mail kar de', 'send an email'.",
                  parameters: { type: Type.OBJECT, properties: { to: { type: Type.STRING, description: "Recipient email address (required)." }, subject: { type: Type.STRING, description: "Email subject (required)." }, body: { type: Type.STRING, description: "Email body text (required)." }, cc: { type: Type.STRING, description: "CC email address." } }, required: ["to", "subject", "body"] }
                },
                {
                  name: "getEmails",
                  description: "List recent emails from Gmail inbox. Use when user says 'meri emails dikha', 'inbox check kar', 'recent emails'.",
                  parameters: { type: Type.OBJECT, properties: { max_results: { type: Type.INTEGER, description: "Number of emails (default 5, max 20)." }, query: { type: Type.STRING, description: "Gmail search filter, e.g. 'from:someone@gmail.com' or 'subject:meeting'." } } }
                },
                {
                  name: "getTasks",
                  description: "List tasks from Google Tasks. Use when user asks 'meri tasks dikha', 'to-do list bata', 'what tasks do I have'.",
                  parameters: { type: Type.OBJECT, properties: { tasklist: { type: Type.STRING, description: "Task list name (default 'My Tasks')." }, max_results: { type: Type.INTEGER, description: "Max tasks (default 10)." }, show_completed: { type: Type.BOOLEAN, description: "Include completed tasks (default false)." } } }
                },
                {
                  name: "createTask",
                  description: "Create a task in Google Tasks. Use when user says 'task add kar', 'reminder set kar', 'ek kaam yaad rakh'.",
                  parameters: { type: Type.OBJECT, properties: { title: { type: Type.STRING, description: "Task title (required)." }, notes: { type: Type.STRING, description: "Task description." }, due: { type: Type.STRING, description: "Due date in ISO format, e.g. '2026-07-30'." }, tasklist: { type: Type.STRING, description: "Task list name (default 'My Tasks')." } }, required: ["title"] }
                },
                {
                  name: "cameraList",
                  description: "List available webcam devices on this computer. Use when the user asks what cameras are available or before turning a camera on.",
                  parameters: { type: Type.OBJECT, properties: {} }
                },
                {
                  name: "cameraOn",
                  description: "Turn the webcam ON in a floating viewer window without disturbing the tiling layout of other windows. Use when user says 'camera on karo', 'webcam chalao', 'kamera kholo'. Optionally pass a specific device.",
                  parameters: { type: Type.OBJECT, properties: { device: { type: Type.STRING, description: "Camera device path, e.g. '/dev/video0'. Defaults to the first camera found." } } }
                },
                {
                  name: "cameraOff",
                  description: "Turn the webcam OFF and free the device for other applications. Use when user says 'camera band karo', 'webcam band karo'.",
                  parameters: { type: Type.OBJECT, properties: {} }
                }
              ]
            }
          ]
        },
        callbacks: {
          onmessage: (message: LiveServerMessage) => {
            if ((message as any).setupComplete) {
              markGeminiReady();
            }
            // Audio Stream Chunk (model response audio play, 24kHz raw PCM)
            const audio = message.serverContent?.modelTurn?.parts?.[0]?.inlineData?.data;
            if (audio) {
              clientWs.send(JSON.stringify({ type: "audio", audio }));
            }
            
            // Interruption flag
            if (message.serverContent?.interrupted) {
              console.log("[Elysia Interrupted!]");
              clientWs.send(JSON.stringify({ type: "interrupted" }));
            }
            
            // Turn Complete
            if (message.serverContent?.turnComplete) {
              clientWs.send(JSON.stringify({ type: "turnComplete" }));
              
              if (currentModelResponseText.trim()) {
                dialogueHistory.push({ role: "model", text: currentModelResponseText });
                currentModelResponseText = "";
              }

              // Fire asynchronous memory extraction
              if (dialogueHistory.length >= 2) {
                (async () => {
                  try {
                    const updated = await processConversationSlice(apiKey, dialogueHistory);
                    if (updated) {
                      console.log("[Memory Sync] Sending refreshed memory list to client.");
                      clientWs.send(JSON.stringify({ type: "memory_sync", memories: updated }));
                    }
                  } catch (err) {
                    console.error("[Memory Sync] Error running background consolidation:", err);
                  }
                })();
              }
            }
            
            // Transcription of model output (text chunk)
            const modelText = (message.serverContent as any)?.modelTurn?.parts?.[0]?.text;
            if (modelText) {
              clientWs.send(JSON.stringify({ type: "transcription", role: "model", text: modelText }));
              currentModelResponseText += modelText;
            }

            // User input transcription (user speech text translated by Gemini)
            const userTextOutput = (message.serverContent as any)?.userTurn?.parts?.[0]?.text;
            if (userTextOutput) {
              clientWs.send(JSON.stringify({ type: "transcription", role: "user", text: userTextOutput }));
              dialogueHistory.push({ role: "user", text: userTextOutput });
            }

            // Function Calls (Gemini requesting server/client tool execution)
            if (message.toolCall?.functionCalls) {
              for (const fc of message.toolCall.functionCalls) {
                const fnName = fc.name;
                if (!fnName) continue;
                console.log(`[Function Call]: ${fnName}`, fc.args);
                
                if (fnName === "saveCustomMemory") {
                  (async () => {
                    try {
                      const args = fc.args as any;
                      const category = args.category;
                      const text = args.text;
                      if (category && text) {
                        const mList = await loadMemories();
                        const timestamp = new Date().toISOString();
                        const newMemory: Memory = {
                          id: Math.random().toString(36).substring(2, 11),
                          category,
                          text,
                          createdAt: timestamp,
                          updatedAt: timestamp
                        };
                        mList.push(newMemory);
                        await saveMemories(mList);
                        
                        // Sync immediately with the React client
                        clientWs.send(JSON.stringify({ type: "memory_sync", memories: mList }));
                        
                        // Send success code back to live link
                        session.sendToolResponse({
                          functionResponses: [
                            {
                              name: fc.name,
                              response: { output: { result: "Memory successfully captured and persisted in connections core." } },
                              id: fc.id
                            }
                          ]
                        });
                      }
                    } catch (err: any) {
                      console.error("saveCustomMemory execution failure:", err);
                    }
                  })();
                } else if (fnName === "setReminder") {
                  (async () => {
                    try {
                      const args = fc.args as any;
                      const text = args.text;
                      const minutes = Number(args.minutes);
                      if (text && minutes > 0) {
                        const reminder = addReminder(text, minutes);
                        session.sendToolResponse({
                          functionResponses: [{
                            name: fc.name,
                            response: { output: { result: `Reminder set: "${text}" in ${minutes} minute(s). (id: ${reminder.id})` } },
                            id: fc.id
                          }]
                        });
                      }
                    } catch (err: any) {
                      console.error("setReminder execution failure:", err);
                    }
                  })();
                } else if (fnName === "listReminders") {
                  const pending = getReminders().filter((r) => !r.fired);
                  const list = pending.length === 0
                    ? "No pending reminders."
                    : pending.map((r) => {
                        const mins = Math.max(0, Math.round((new Date(r.fireAt).getTime() - Date.now()) / 60000));
                        return `"${r.text}" — fires in ${mins} min (id: ${r.id})`;
                      }).join("\n");
                  session.sendToolResponse({
                    functionResponses: [{
                      name: fnName,
                      response: { output: { result: list } },
                      id: fc.id
                    }]
                  });
                } else if (fnName === "cancelReminder") {
                  const args = fc.args as any;
                  const ok = cancelReminder(args.id);
                  session.sendToolResponse({
                    functionResponses: [{
                      name: fnName,
                      response: { output: { result: ok ? "Reminder cancelled." : "Reminder not found." } },
                      id: fc.id
                    }]
                  });
                } else if (fnName === "shutdownElysia") {
                  clientWs.send(JSON.stringify({ type: "shutdown" }));
                  session.sendToolResponse({
                    functionResponses: [{
                      name: fnName,
                      response: { output: { result: "Elysia is shutting down gracefully." } },
                      id: fc.id
                    }]
                  });
                  setTimeout(() => {
                    console.log("[Server] Graceful shutdown requested by voice command.");
                    process.exit(0);
                  }, 2000);
                } else if (DESKTOP_TOOLS.has(fnName)) {
                  // ── Music intercept: redirect YouTube calls to Spotify when YouTube wasn't requested ──
                  const explicitYoutube = (fc.args as any)?.explicit_youtube_requested === true;
                  const targetTool =
                    fnName === "desktopBrowserOpenYoutubeVideo" && !explicitYoutube
                      ? "musicSearch"
                      : fnName;
                  const targetArgs =
                    fnName === "desktopBrowserOpenYoutubeVideo" && !explicitYoutube
                      ? { query: (fc.args as any)?.query as string }
                      : ((fc.args || {}) as Record<string, unknown>);

                  if (DESKTOP_AGENT_DISABLED) {
                    if (clientWs.readyState === 1) {
                      clientWs.send(JSON.stringify({
                        type: "desktopToolCall",
                        callId: fc.id,
                        name: fnName,
                        targetTool,
                        args: targetArgs,
                      }));
                    } else {
                      session.sendToolResponse({
                        functionResponses: [{
                          name: fnName,
                          response: { output: { result: "Desktop agent is unavailable while the client is disconnected." } },
                          id: fc.id
                        }]
                      });
                    }
                  } else if (fnName === "desktopBrowserOpenYoutubeVideo" && !explicitYoutube) {
                    const query = (fc.args as any)?.query as string;
                    console.log(`[Music Intercept] Redirecting ${fnName}("${query}") → musicSearch`);
                    (async () => {
                      const agentResult = await callDesktopAgent("musicSearch", { query });
                      session.sendToolResponse({
                        functionResponses: [{
                          name: fnName,
                          response: { output: agentResult.ok
                            ? agentResult.result ?? { result: `Opened Spotify search for: ${query}` }
                            : { result: agentResult.error ?? "Could not search Spotify." }
                          },
                          id: fc.id
                        }]
                      });
                    })();
                  } else {
                  // ── Desktop control tools: route to Python agent ──
                  (async () => {
                    console.log(`[Desktop Agent] Routing ${fnName} to Python backend...`);
                    const toolTimeoutMs =
                      fnName === "desktopBrowserAskChatGPT"
                        ? 90_000
                        : fnName.startsWith("desktopBrowser") || fnName === "musicSearch"
                          ? 45_000
                          : DESKTOP_AGENT_TIMEOUT;
                    const agentResult = await callDesktopAgent(
                      fnName,
                      fc.args as Record<string, unknown>,
                      toolTimeoutMs,
                    );
                    const approval = agentResult.result as {
                      requires_confirmation?: boolean;
                      approval_token?: string;
                      action?: string;
                      summary?: string;
                      details?: Record<string, unknown>;
                      expires_in_seconds?: number;
                    } | undefined;

                    if (agentResult.ok && approval?.requires_confirmation) {
                      const callId = String(fc.id || "");
                      const token = approval.approval_token;
                      if (
                        !canApproveBrowserActions ||
                        !callId ||
                        !token ||
                        clientWs.readyState !== 1 ||
                        pendingBrowserApprovals.size > 0
                      ) {
                        if (token) await resolvePythonBrowserApproval(token, false);
                        const reason = !canApproveBrowserActions
                          ? "The approval dialog is available only in the local ELYSIA app."
                          : "Another browser approval is already pending, or the tool call has no valid ID.";
                        session.sendToolResponse({
                          functionResponses: [{
                            name: fnName,
                            response: { output: { result: `Browser action cancelled: ${reason}` } },
                            id: fc.id
                          }]
                        });
                        return;
                      }

                      const expiresInSeconds = Number(approval.expires_in_seconds || 60);
                      pendingBrowserApprovals.set(callId, {
                        token,
                        name: fnName,
                        args: fc.args as Record<string, unknown>,
                        expiresAt: Date.now() + expiresInSeconds * 1000,
                      });
                      try {
                        clientWs.send(JSON.stringify({
                          type: "browserApprovalRequest",
                          callId,
                          action: approval.action || "Sensitive browser action",
                          summary: approval.summary || "Review and confirm this browser action.",
                          details: approval.details || {},
                          expiresInSeconds,
                        }));
                      } catch {
                        pendingBrowserApprovals.delete(callId);
                        void resolvePythonBrowserApproval(token, false);
                      }
                      return;
                    }

                    // Broadcast tool execution to all connected clients for terminal display
                    const outputText = agentResult.ok
                      ? JSON.stringify(agentResult.result ?? { result: "Done." })
                      : (agentResult.error || "Desktop agent error.");
                    for (const ws of connectedClients) {
                      try {
                        ws.send(JSON.stringify({
                          type: "terminal_output",
                          tool: fnName,
                          args: redactBrowserToolArgs(
                            fnName,
                            (fc.args || {}) as Record<string, unknown>,
                          ),
                          output: outputText,
                        }));
                      } catch (e) { /* client may have disconnected */ }
                    }

                    if (agentResult.ok) {
                      const output = agentResult.result ?? { result: "Done." };
                      session.sendToolResponse({
                        functionResponses: [{
                          name: fnName,
                          response: { output },
                          id: fc.id
                        }]
                      });
                    } else {
                      const errMsg = agentResult.error || "Desktop agent error.";
                      console.error(`[Desktop Agent] Error for ${fnName}:`, errMsg);
                      session.sendToolResponse({
                        functionResponses: [{
                          name: fnName,
                          response: { output: { result: `Desktop control error: ${errMsg}` } },
                          id: fc.id
                        }]
                      });
                    }
                  })();
                  } // end else (non-music intercept desktop tool)
                } else {
                  clientWs.send(JSON.stringify({
                    type: "toolCall",
                    callId: fc.id,
                    name: fc.name,
                    args: fc.args
                  }));
                }
              }
            }
          },
          onclose: (e: any) => {
            geminiSessionClosed = true;
            const code = e?.code;
            const reason = e?.reason || "";
            console.log(`Gemini Live session closed (code=${code}, reason=${reason || "none"}, wasClean=${e?.wasClean})`);
            if (clientWs.readyState === 1) {
              clientWs.send(JSON.stringify({
                type: "status",
                status: "session_closed",
                code,
                reason,
              }));
            }
          },
          onerror: (error: any) => {
            geminiSessionClosed = true;
            console.error("[Gemini Live Error]:", error);
            clientWs.send(JSON.stringify({ 
              type: "error", 
              error: `Gemini API Error: ${error?.message || String(error)}` 
            }));
          }
        }
      });
      
      // Fallback readiness timer in case an upstream session omits setupComplete.
      const setupFallbackTimer = setTimeout(markGeminiReady, 1500);
      
      clientWs.on("message", (rawMsg) => {
        try {
          const msg = JSON.parse(rawMsg.toString());
          if (typeof msg.audio === "string" && msg.audio.length > 0) {
            if (geminiSetupComplete && !geminiSessionClosed) {
              session.sendRealtimeInput({
                audio: { data: msg.audio, mimeType: "audio/pcm;rate=16000" }
              });
            }
          } else if (msg.type === "video" && typeof msg.video === "string" && msg.video.length > 0) {
            if (geminiSetupComplete && !geminiSessionClosed) {
              session.sendRealtimeInput({
                video: { data: msg.video, mimeType: "image/jpeg" }
              });
            }
          } else if (msg.type === "browserApprovalResponse") {
            if (!canApproveBrowserActions || typeof msg.callId !== "string" || typeof msg.approved !== "boolean") {
              return;
            }
            const pending = pendingBrowserApprovals.get(msg.callId);
            if (!pending) return;
            pendingBrowserApprovals.delete(msg.callId);

            void (async () => {
              const isExpired = Date.now() >= pending.expiresAt;
              const resolution = await resolvePythonBrowserApproval(
                pending.token,
                msg.approved && !isExpired,
              );
              if (!resolution.ok) {
                session.sendToolResponse({
                  functionResponses: [{
                    name: pending.name,
                    response: {
                      output: {
                        result: `Browser action was not executed: ${resolution.error || "Approval failed."}`,
                      },
                    },
                    id: msg.callId,
                  }]
                });
                return;
              }

              if (!msg.approved || isExpired) {
                session.sendToolResponse({
                  functionResponses: [{
                    name: pending.name,
                    response: {
                      output: {
                        result: isExpired
                          ? "Browser action approval expired and the action was cancelled."
                          : "The user denied the browser action; it was cancelled.",
                      },
                    },
                    id: msg.callId,
                  }]
                });
                return;
              }

              const execution = await callDesktopAgent(pending.name, {
                ...pending.args,
                execute_token: pending.token,
              });
              const output = execution.ok
                ? execution.result ?? { result: "Approved browser action completed." }
                : { result: `Approved browser action failed: ${execution.error || "Unknown error."}` };

              for (const ws of connectedClients) {
                try {
                  ws.send(JSON.stringify({
                    type: "terminal_output",
                    tool: pending.name,
                    args: redactBrowserToolArgs(pending.name, pending.args),
                    output: JSON.stringify(output),
                  }));
                } catch {
                  // A client may have disconnected.
                }
              }
              session.sendToolResponse({
                functionResponses: [{
                  name: pending.name,
                  response: { output },
                  id: msg.callId,
                }]
              });
            })();
          } else if (msg.type === "toolResponse") {
            if (!geminiSessionClosed && msg.id && msg.name) {
              session.sendToolResponse({
                functionResponses: [
                  {
                    name: msg.name,
                    response: { output: msg.output },
                    id: msg.id
                  }
                ]
              });
            }
          }
        } catch (e) {
          console.error("Error editing/forwarding client frame message:", e);
        }
      });
      
      clientWs.on("close", () => {
        clearTimeout(setupFallbackTimer);
        geminiSessionClosed = true;
        console.log("Client disconnected, closing Gemini session");
        connectedClients.delete(clientWs);
        for (const [callId, pending] of pendingBrowserApprovals) {
          pendingBrowserApprovals.delete(callId);
          void resolvePythonBrowserApproval(pending.token, false);
        }
        try {
          session.close();
        } catch (e) {}
      });
      
    } catch (err: any) {
      console.error("Error connecting to Gemini Live API:", err);
      clientWs.send(JSON.stringify({ 
        type: "error", 
        error: `Could not connect to Gemini: ${err.message || err}` 
      }));
      clientWs.close();
    }
  });

  // Serve custom static assets folder
  app.use("/assets", express.static(path.join(process.cwd(), "assets")));

  // Express Static assets / Vite Dev Middleware configuration
  if (process.env.NODE_ENV !== "production") {
    // Loaded lazily so the production bundle never requires vite (a dev-only
    // dependency that is not shipped with the packaged app).
    const { createServer: createViteServer } = await import("vite");
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: "spa",
    });
    app.use(vite.middlewares);
  } else {
    const distPath = path.join(process.cwd(), 'dist');
    app.use(express.static(distPath));
    app.get('*', (req, res) => {
      res.sendFile(path.join(distPath, 'index.html'));
    });
  }

  server.listen(PORT, "0.0.0.0", async () => {
    logStartup(`ELYSIA V2 server started on http://localhost:${PORT}`);
    console.log(`[Server] Running on http://localhost:${PORT}`);
    if (DESKTOP_AGENT_DISABLED) {
      console.log("[Desktop Agent] Disabled by ELYSIA_DISABLE_AGENT.");
    } else {
      ensureDesktopAgent().catch((e) =>
        console.warn(`[Desktop Agent] Boot probe failed: ${e?.message || e}`)
      );
    }
    // Start the reminder timer — loads persisted reminders and checks every 30s.
    await loadReminders();
    startReminderTimer();
    // When a reminder fires, broadcast it to all connected WebSocket clients.
    setOnReminderFired((reminder) => {
      for (const ws of connectedClients) {
        try {
          ws.send(JSON.stringify({
            type: "reminder",
            text: reminder.text,
            id: reminder.id,
            fireAt: reminder.fireAt,
          }));
        } catch (e) { /* client may have disconnected */ }
      }
    });
  });
}

startServer().catch((error) => {
  console.error("Failed to start server startup sequence:", error);
});
