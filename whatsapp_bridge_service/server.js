/**
 * UltraCoachMatrix Multi-Tenant WhatsApp Bridge Sidecar (Baileys v7+)
 * One isolated auth directory & socket per institute sessionKey.
 * Bind to 127.0.0.1 only and protect with WHATSAPP_BRIDGE_API_KEY.
 */
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import express from "express";
import pino from "pino";
import QRCode from "qrcode";
import makeWASocket, {
  Browsers,
  DisconnectReason,
  fetchLatestBaileysVersion,
  jidNormalizedUser,
  useMultiFileAuthState,
} from "@whiskeysockets/baileys";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Zero-dependency .env loader so Django and the Node bridge share the exact same key automatically.
// Priority: existing process.env > whatsapp_bridge_service/.env > ../.env (Django root)
function loadEnvFile(filePath) {
  if (!fs.existsSync(filePath)) return;
  const content = fs.readFileSync(filePath, "utf8");
  for (const rawLine of content.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eqIdx = line.indexOf("=");
    if (eqIdx === -1) continue;
    const key = line.slice(0, eqIdx).trim();
    let val = line.slice(eqIdx + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"')) ||
      (val.startsWith("'") && val.endsWith("'"))
    ) {
      val = val.slice(1, -1);
    }
    if (key && !(key in process.env)) {
      process.env[key] = val;
    }
  }
}

loadEnvFile(path.join(__dirname, ".env"));
loadEnvFile(path.resolve(__dirname, "..", ".env"));

function resolvePort() {
  if (process.env.WHATSAPP_BRIDGE_PORT) {
    return Number(process.env.WHATSAPP_BRIDGE_PORT);
  }
  if (process.env.WHATSAPP_BRIDGE_URL) {
    try {
      const parsed = new URL(process.env.WHATSAPP_BRIDGE_URL);
      if (parsed.port) return Number(parsed.port);
    } catch (_) {}
  }
  return 3100;
}

const PORT = resolvePort();
const HOST = process.env.WHATSAPP_BRIDGE_HOST || "127.0.0.1";
const API_KEY = String(process.env.WHATSAPP_BRIDGE_API_KEY || "").trim();
const SESSIONS_DIR = path.resolve(process.env.WHATSAPP_SESSIONS_DIR || path.join(__dirname, "sessions"));

const SESSION_KEY_RE = /^[a-zA-Z0-9_-]{3,80}$/;

if (!fs.existsSync(SESSIONS_DIR)) {
  fs.mkdirSync(SESSIONS_DIR, { recursive: true });
}

const logger = pino({ level: process.env.LOG_LEVEL || "warn" });
const app = express();
app.use(express.json({ limit: "1mb" }));

// In-memory registry of active per-institute sessions
const sessions = new Map();

function authMiddleware(req, res, next) {
  if (!API_KEY) return next();
  const provided = String(req.headers["x-bridge-key"] || "").trim();
  if (provided !== API_KEY) {
    return res.status(401).json({ ok: false, error: "Invalid bridge API key." });
  }
  return next();
}

function validateSessionKey(req, res) {
  const sessionKey = String(req.params.sessionKey || "").trim();
  if (!SESSION_KEY_RE.test(sessionKey)) {
    res.status(400).json({ ok: false, error: "Invalid session key format." });
    return null;
  }
  return sessionKey;
}

function sessionDir(sessionKey) {
  const resolved = path.resolve(SESSIONS_DIR, sessionKey);
  if (!resolved.startsWith(SESSIONS_DIR + path.sep)) {
    throw new Error("Path traversal blocked.");
  }
  return resolved;
}

function serializeState(entry) {
  if (!entry) {
    return {
      ok: true,
      status: "DISCONNECTED",
      phone: "",
      name: "",
      qr: "",
      lastError: "",
    };
  }
  return {
    ok: true,
    status: entry.status,
    phone: entry.phone || "",
    name: entry.name || "",
    qr: entry.status === "QR_PENDING" ? (entry.qr || "") : "",
    lastError: entry.lastError || "",
  };
}

async function startSession(sessionKey) {
  const existing = sessions.get(sessionKey);
  if (existing && (existing.status === "CONNECTED" || existing.status === "CONNECTING" || existing.status === "QR_PENDING")) {
    return existing;
  }

  const dir = sessionDir(sessionKey);
  fs.mkdirSync(dir, { recursive: true });
  const { state, saveCreds } = await useMultiFileAuthState(dir);
  const { version } = await fetchLatestBaileysVersion();

  const entry = {
    sessionKey,
    sock: null,
    status: "CONNECTING",
    phone: "",
    name: "",
    qr: "",
    lastError: "",
    manuallyLoggedOut: false,
  };
  sessions.set(sessionKey, entry);

  const sock = makeWASocket({
    version,
    logger,
    auth: state,
    browser: Browsers.ubuntu("Chrome"),
    markOnlineOnConnect: false,
    syncFullHistory: false,
    generateHighQualityLinkPreview: false,
  });
  entry.sock = sock;

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      try {
        entry.qr = await QRCode.toDataURL(qr);
        entry.status = "QR_PENDING";
        entry.lastError = "";
      } catch (err) {
        entry.lastError = `QR render error: ${err.message}`;
        entry.status = "ERROR";
      }
    }

    if (connection === "open") {
      entry.status = "CONNECTED";
      entry.qr = "";
      entry.lastError = "";
      const rawId = (sock.user && sock.user.id) || "";
      entry.phone = rawId.split(":")[0].split("@")[0] || "";
      entry.name = (sock.user && sock.user.name) || "";
      console.log(`[${sessionKey}] Connected as ${entry.phone} (${entry.name || "unknown"})`);
    }

    if (connection === "close") {
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const loggedOut = statusCode === DisconnectReason.loggedOut || entry.manuallyLoggedOut;

      if (loggedOut) {
        entry.status = "DISCONNECTED";
        entry.qr = "";
        entry.phone = "";
        entry.name = "";
        entry.sock = null;
        try {
          fs.rmSync(dir, { recursive: true, force: true });
        } catch (_) {}
        sessions.delete(sessionKey);
      } else {
        entry.status = "CONNECTING";
        entry.lastError = lastDisconnect?.error?.message || "Connection dropped; reconnecting...";
        entry.sock = null;
        setTimeout(() => {
          const cur = sessions.get(sessionKey);
          if (cur && !cur.manuallyLoggedOut) {
            sessions.delete(sessionKey);
            startSession(sessionKey).catch((err) => {
              logger.error({ err, sessionKey }, "Reconnect failed");
            });
          }
        }, 3000);
      }
    }
  });

  return entry;
}

async function resolveRecipientJid(sock, entry, digits) {
  // Handle sending to own connected account cleanly via normalized user JID
  if (entry.phone && digits === entry.phone && sock.user?.id) {
    return jidNormalizedUser(sock.user.id);
  }
  try {
    const results = await sock.onWhatsApp(digits);
    const match = Array.isArray(results) ? results.find((r) => r && r.exists && r.jid) : null;
    if (match && match.jid) {
      return jidNormalizedUser(match.jid);
    }
    if (Array.isArray(results) && results.length > 0 && results[0]?.exists === false) {
      return { notOnWhatsApp: true };
    }
  } catch (err) {
    console.warn(`[${entry.sessionKey}] onWhatsApp lookup warning for ${digits}:`, err?.message || err);
  }
  return `${digits}@s.whatsapp.net`;
}

app.get("/health", authMiddleware, (_req, res) => {
  res.json({
    ok: true,
    service: "ucm-whatsapp-bridge",
    activeSessions: sessions.size,
  });
});

app.post("/sessions/:sessionKey/start", authMiddleware, async (req, res) => {
  const sessionKey = validateSessionKey(req, res);
  if (!sessionKey) return;
  try {
    const entry = await startSession(sessionKey);
    res.json(serializeState(entry));
  } catch (err) {
    res.status(500).json({ ok: false, error: err.message || "Failed to start session." });
  }
});

app.get("/sessions/:sessionKey/status", authMiddleware, (req, res) => {
  const sessionKey = validateSessionKey(req, res);
  if (!sessionKey) return;
  res.json(serializeState(sessions.get(sessionKey)));
});

app.post("/sessions/:sessionKey/logout", authMiddleware, async (req, res) => {
  const sessionKey = validateSessionKey(req, res);
  if (!sessionKey) return;
  const entry = sessions.get(sessionKey);
  const dir = sessionDir(sessionKey);
  if (entry) {
    entry.manuallyLoggedOut = true;
    try {
      if (entry.sock) await entry.sock.logout();
    } catch (_) {}
    sessions.delete(sessionKey);
  }
  try {
    fs.rmSync(dir, { recursive: true, force: true });
  } catch (_) {}
  res.json({ ok: true, status: "DISCONNECTED" });
});

app.post("/sessions/:sessionKey/send", authMiddleware, async (req, res) => {
  const sessionKey = validateSessionKey(req, res);
  if (!sessionKey) return;
  const entry = sessions.get(sessionKey);
  if (!entry || entry.status !== "CONNECTED" || !entry.sock) {
    return res.status(409).json({
      ok: false,
      error: "This institute's WhatsApp session is not connected. Scan the QR code first.",
    });
  }
  const digits = String(req.body?.to || "").replace(/\D/g, "");
  const message = String(req.body?.message || "").trim();
  if (digits.length < 10 || digits.length > 15) {
    return res.status(400).json({ ok: false, error: "Invalid recipient phone number." });
  }
  if (!message) {
    return res.status(400).json({ ok: false, error: "Message text cannot be empty." });
  }

  try {
    const resolved = await resolveRecipientJid(entry.sock, entry, digits);
    if (resolved && typeof resolved === "object" && resolved.notOnWhatsApp) {
      return res.status(400).json({
        ok: false,
        error: `Number +${digits} is not registered on WhatsApp.`,
      });
    }
    const targetJid = String(resolved);
    const sent = await entry.sock.sendMessage(targetJid, { text: message });
    return res.json({
      ok: true,
      messageId: sent?.key?.id || "",
      jid: targetJid,
    });
  } catch (err) {
    const detail = err?.output?.payload?.message || err?.message || "WhatsApp send failed.";
    const code = err?.output?.statusCode || "";
    console.error(`[${sessionKey}] Send failed to ${digits}:`, code, detail, err?.stack || err);
    return res.status(502).json({
      ok: false,
      error: code ? `${detail} (code ${code})` : detail,
    });
  }
});

// Auto-restore saved institute sessions on restart
function restoreExistingSessions() {
  try {
    const dirs = fs.readdirSync(SESSIONS_DIR, { withFileTypes: true });
    for (const d of dirs) {
      if (d.isDirectory() && SESSION_KEY_RE.test(d.name)) {
        const credsPath = path.join(SESSIONS_DIR, d.name, "creds.json");
        if (fs.existsSync(credsPath)) {
          startSession(d.name).catch((err) => {
            logger.error({ err, sessionKey: d.name }, "Failed restoring session");
          });
        }
      }
    }
  } catch (err) {
    logger.error({ err }, "Could not scan sessions directory");
  }
}

app.listen(PORT, HOST, () => {
  const authMode = API_KEY ? "enabled (shared .env key loaded)" : "disabled (no WHATSAPP_BRIDGE_API_KEY set)";
  console.log(`UCM WhatsApp Bridge listening on http://${HOST}:${PORT} | API key auth: ${authMode}`);
  restoreExistingSessions();
});
