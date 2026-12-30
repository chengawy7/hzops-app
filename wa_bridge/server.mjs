/**
 * Lightweight Read-Only WhatsApp Web Bridge (Baileys) for 1991 Laundry Hub.
 * Runs in ~40 MB RAM with ZERO Chromium — ideal for 24/7 Render Free cloud hosting.
 * Safety: Read-only by design (no auto-send, no bulk messaging).
 */
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import makeWASocket, {
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} from "@whiskeysockets/baileys";
import pino from "pino";
import QRCode from "qrcode";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const HOST = process.env.WA_BRIDGE_HOST || "127.0.0.1";
const PORT = Number(process.env.WA_BRIDGE_PORT || "8766");
const DATA_DIR = path.resolve(process.env.WA_DATA_DIR || path.join(__dirname, "..", "data"));
const AUTH_DIR = path.join(DATA_DIR, "wa_auth");
const STORE_PATH = path.join(DATA_DIR, "wa_messages.json");
const UPLOADS_DIR = path.join(DATA_DIR, "uploads");

const MAX_MESSAGES = 2500;
const MAX_MEDIA_BYTES = 600 * 1024;
const MAX_WA_IMAGES = 80;
const HISTORY_IMAGE_MAX_AGE_MS = 45 * 86400 * 1000;
const HISTORY_MAX_IMAGES = 25;
let historyImagesDownloaded = 0;
const WATCHED_GROUP_KEYWORDS = [
  "loving my bag",
  "love my bag",
  "moda mall",
  "shoes before",
  "before",
  "قبل الغسيل",
  "damage",
  "damaged",
  "lost",
  "compensation",
  "compensate",
  "تعويض",
  "تعويضات",
  "complain",
  "complains",
  "complaint",
  "شكاوي",
  "شكاوى",
  "delivery",
  "customer service",
  "inquiries",
  "inquiry",
];
const IMAGE_SAVE_KEYWORDS = [
  "loving my bag",
  "love my bag",
  "shoes before",
  "before",
  "قبل الغسيل",
  "damage",
  "damaged",
  "lost",
  "compensation",
  "compensate",
  "تعويض",
  "تعويضات",
  "complain",
  "complains",
  "complaint",
  "شكاوي",
  "شكاوى",
];
const WATCHED_DM_PHONES = ["66988803"];

function isWatchedDm(jid) {
  if (!jid || String(jid).endsWith("@g.us")) return false;
  const ph = jidToPhone(jid);
  return WATCHED_DM_PHONES.some((wp) => ph.includes(wp));
}

fs.mkdirSync(AUTH_DIR, { recursive: true });
fs.mkdirSync(UPLOADS_DIR, { recursive: true });

const logger = pino({ level: "silent" });

let sock = null;
let status = "starting"; // starting | connecting | qr_ready | connected | disconnected
let currentQr = null;
let meInfo = null;
let groupsMap = {}; // jid -> { jid, name, participants_count, last_message_at }
let messages = []; // newest at end or sorted on read
let messageIds = new Set();
let saveTimer = null;
let reconnectTimer = null;
let reconnectDelayMs = 3000;
let isShuttingDown = false;
let isStartingSocket = false;

function loadStore() {
  try {
    if (!fs.existsSync(STORE_PATH)) return;
    const raw = JSON.parse(fs.readFileSync(STORE_PATH, "utf-8"));
    if (raw && typeof raw === "object") {
      if (raw.groups && typeof raw.groups === "object") {
        groupsMap = raw.groups;
      }
      if (Array.isArray(raw.messages)) {
        messages = raw.messages.slice(-MAX_MESSAGES);
        messageIds = new Set(messages.map((m) => m.id).filter(Boolean));
      }
    }
  } catch (err) {
    console.warn("[WA-Bridge] Could not load store:", err?.message || err);
  }
}

function scheduleSave() {
  if (saveTimer) return;
  saveTimer = setTimeout(() => {
    saveTimer = null;
    try {
      const payload = JSON.stringify(
        {
          updated_at: new Date().toISOString(),
          groups: groupsMap,
          messages: messages.slice(-MAX_MESSAGES),
        },
        null,
        2
      );
      fs.writeFileSync(STORE_PATH, payload, "utf-8");
    } catch (err) {
      console.warn("[WA-Bridge] Could not save store:", err?.message || err);
    }
  }, 3000);
}

function clearAuthDir() {
  try {
    fs.rmSync(AUTH_DIR, { recursive: true, force: true });
    fs.mkdirSync(AUTH_DIR, { recursive: true });
  } catch (err) {
    console.warn("[WA-Bridge] clearAuthDir error:", err?.message || err);
  }
}

function jidToPhone(jid) {
  if (!jid) return "";
  const userPart = String(jid).split("@")[0].split(":")[0];
  return userPart.replace(/\D/g, "");
}

function isWatchedGroup(name) {
  const low = String(name || "").toLowerCase();
  return WATCHED_GROUP_KEYWORDS.some((kw) => low.includes(kw));
}

function shouldSaveGroupImage(name) {
  const low = String(name || "").toLowerCase();
  return IMAGE_SAVE_KEYWORDS.some((kw) => low.includes(kw));
}

function pruneSavedImages() {
  try {
    const files = fs
      .readdirSync(UPLOADS_DIR)
      .filter((f) => f.startsWith("wa_") && f.endsWith(".jpg"))
      .map((f) => ({
        name: f,
        full: path.join(UPLOADS_DIR, f),
        mtime: fs.statSync(path.join(UPLOADS_DIR, f)).mtimeMs,
      }))
      .sort((a, b) => a.mtime - b.mtime);
    while (files.length > MAX_WA_IMAGES) {
      const oldest = files.shift();
      if (oldest) fs.unlinkSync(oldest.full);
    }
  } catch {
    // ignore cleanup failures
  }
}

function extractMessageContent(msgObj) {
  let m = msgObj?.message;
  if (!m) return { text: "", media_type: "", imageMsg: null };
  if (m.ephemeralMessage?.message) m = m.ephemeralMessage.message;
  if (m.viewOnceMessage?.message) m = m.viewOnceMessage.message;
  if (m.viewOnceMessageV2?.message) m = m.viewOnceMessageV2.message;

  if (m.conversation) return { text: m.conversation, media_type: "", imageMsg: null };
  if (m.extendedTextMessage?.text) return { text: m.extendedTextMessage.text, media_type: "", imageMsg: null };
  if (m.imageMessage) {
    return {
      text: m.imageMessage.caption || "",
      media_type: "image",
      imageMsg: m.imageMessage,
    };
  }
  if (m.videoMessage) {
    return {
      text: m.videoMessage.caption || "",
      media_type: "video",
      imageMsg: null,
    };
  }
  if (m.documentMessage) {
    return {
      text: m.documentMessage.caption || m.documentMessage.fileName || "",
      media_type: "document",
      imageMsg: null,
    };
  }
  if (m.audioMessage) {
    return { text: "", media_type: "audio", imageMsg: null };
  }
  return { text: "", media_type: "", imageMsg: null };
}

function toIsoTimestamp(rawTs) {
  if (!rawTs) return new Date().toISOString();
  const num =
    typeof rawTs === "object" && typeof rawTs.toNumber === "function"
      ? rawTs.toNumber()
      : Number(rawTs);
  if (!Number.isFinite(num) || num <= 0) return new Date().toISOString();
  const ms = num > 1e12 ? num : num * 1000;
  return new Date(ms).toISOString();
}

async function refreshGroups() {
  if (!sock || status !== "connected") return;
  try {
    const all = await sock.groupFetchAllParticipating();
    for (const [jid, meta] of Object.entries(all || {})) {
      const prev = groupsMap[jid] || {};
      groupsMap[jid] = {
        jid,
        name: meta?.subject || prev.name || jid,
        participants_count: Array.isArray(meta?.participants) ? meta.participants.length : prev.participants_count || 0,
        last_message_at: prev.last_message_at || "",
      };
    }
    scheduleSave();
    console.log(`[WA-Bridge] Synced ${Object.keys(groupsMap).length} group(s).`);
  } catch (err) {
    console.warn("[WA-Bridge] groupFetchAllParticipating failed:", err?.message || err);
  }
}

async function recordIncomingMessage(msgObj, isNotify = false) {
  const key = msgObj?.key;
  if (!key?.id || !key?.remoteJid) return;
  const jid = String(key.remoteJid);
  if (jid === "status@broadcast") return;
  if (messageIds.has(key.id)) return;

  const { text, media_type, imageMsg } = extractMessageContent(msgObj);
  if (!text && !media_type) return;

  const isGroup = jid.endsWith("@g.us");
  const gMeta = isGroup ? groupsMap[jid] : null;
  const groupName = isGroup ? gMeta?.name || jid : "";
  const senderJid = isGroup
    ? String(key.participant || msgObj?.participant || "")
    : key.fromMe
    ? String(meInfo?.id || "")
    : jid;
  const tsIso = toIsoTimestamp(msgObj?.messageTimestamp);

  let savedImageRel = "";
  const msgMs = Date.parse(tsIso) || 0;
  const recentEnoughForHistImg =
    !isNotify &&
    historyImagesDownloaded < HISTORY_MAX_IMAGES &&
    msgMs > 0 &&
    Date.now() - msgMs <= HISTORY_IMAGE_MAX_AGE_MS;
  if (
    (isNotify || recentEnoughForHistImg) &&
    media_type === "image" &&
    imageMsg &&
    ((isGroup && shouldSaveGroupImage(groupName)) || isWatchedDm(jid)) &&
    Number(imageMsg.fileLength || 0) <= MAX_MEDIA_BYTES
  ) {
    try {
      const buf = await downloadMediaMessage(msgObj, "buffer", {}, { logger });
      if (Buffer.isBuffer(buf) && buf.length > 0 && buf.length <= MAX_MEDIA_BYTES) {
        const stamp = Date.now();
        const safeId = String(key.id).replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 12);
        const fname = `wa_${stamp}_${safeId}.jpg`;
        fs.writeFileSync(path.join(UPLOADS_DIR, fname), buf);
        savedImageRel = `uploads/${fname}`;
        if (!isNotify) historyImagesDownloaded += 1;
        pruneSavedImages();
      }
    } catch {
      // ignore failed media download; keep message metadata
    }
  }

  const entry = {
    id: String(key.id),
    jid,
    is_group: isGroup,
    group_name: groupName,
    sender_jid: senderJid,
    sender_phone: jidToPhone(senderJid),
    sender_name: String(msgObj?.pushName || (key.fromMe ? "1991 CS" : "")).trim(),
    from_me: Boolean(key.fromMe),
    timestamp: tsIso,
    text: String(text || "").slice(0, 2000),
    media_type,
    image_path: savedImageRel,
  };

  messageIds.add(entry.id);
  messages.push(entry);
  if (messages.length > MAX_MESSAGES) {
    // Prefer evicting non-watched / DM messages first so operational groups & Hazem's chat keep long history
    let dropIdx = messages.findIndex(
      (m) => (!m.is_group && !isWatchedDm(m.jid)) || (m.is_group && !isWatchedGroup(m.group_name))
    );
    if (dropIdx < 0) dropIdx = 0;
    const [dropped] = messages.splice(dropIdx, 1);
    if (dropped?.id) messageIds.delete(dropped.id);
  }

  if (isGroup) {
    if (!groupsMap[jid]) {
      groupsMap[jid] = { jid, name: groupName || jid, participants_count: 0, last_message_at: tsIso };
    } else if (!groupsMap[jid].last_message_at || tsIso > groupsMap[jid].last_message_at) {
      groupsMap[jid].last_message_at = tsIso;
    }
  }
  scheduleSave();
}

function scheduleReconnect(delayMs) {
  if (isShuttingDown) return;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    startSocket().catch((err) => console.warn("[WA-Bridge] Reconnect error:", err?.message || err));
  }, delayMs);
}

async function startSocket() {
  if (isShuttingDown || isStartingSocket) return;
  isStartingSocket = true;
  try {
    if (sock) {
      try {
        sock.ev.removeAllListeners();
        sock.end?.(undefined);
      } catch {
        // ignore close errors
      }
      sock = null;
    }

    status = "connecting";
    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    let version = undefined;
    try {
      const latest = await fetchLatestBaileysVersion();
      version = latest?.version;
    } catch {
      // use bundled default version
    }

    sock = makeWASocket({
      version,
      auth: state,
      logger,
      printQRInTerminal: false,
      markOnlineOnConnect: false,
      syncFullHistory: false,
      browser: ["1991 Laundry Hub", "Chrome", "124.0.0"],
    });

    sock.ev.on("creds.update", saveCreds);

    sock.ev.on("connection.update", async (update) => {
      const { connection, lastDisconnect, qr } = update;
      if (qr) {
        currentQr = qr;
        status = "qr_ready";
      }
      if (connection === "open") {
        status = "connected";
        currentQr = null;
        reconnectDelayMs = 3000;
        meInfo = sock?.user
          ? {
              id: sock.user.id || "",
              phone: jidToPhone(sock.user.id || ""),
              name: sock.user.name || "",
            }
          : null;
        console.log(`[WA-Bridge] Connected as ${meInfo?.phone || "unknown"}`);
        await refreshGroups();
      } else if (connection === "close") {
        const code = lastDisconnect?.error?.output?.statusCode;
        const loggedOut = code === DisconnectReason.loggedOut;
        console.log(`[WA-Bridge] Connection closed (code=${code}, loggedOut=${loggedOut})`);
        if (loggedOut) {
          status = "disconnected";
          currentQr = null;
          meInfo = null;
          clearAuthDir();
          scheduleReconnect(3000);
        } else {
          status = "disconnected";
          scheduleReconnect(reconnectDelayMs);
          reconnectDelayMs = Math.min(30000, reconnectDelayMs * 2);
        }
      }
    });

    sock.ev.on("groups.upsert", (upserts) => {
      for (const g of upserts || []) {
        if (!g?.id) continue;
        const prev = groupsMap[g.id] || {};
        groupsMap[g.id] = {
          jid: g.id,
          name: g.subject || prev.name || g.id,
          participants_count: Array.isArray(g.participants) ? g.participants.length : prev.participants_count || 0,
          last_message_at: prev.last_message_at || "",
        };
      }
      scheduleSave();
    });

    sock.ev.on("groups.update", (updates) => {
      for (const g of updates || []) {
        if (!g?.id) continue;
        const prev = groupsMap[g.id] || { jid: g.id, name: g.id, participants_count: 0, last_message_at: "" };
        if (g.subject) prev.name = g.subject;
        groupsMap[g.id] = prev;
      }
      scheduleSave();
    });

    sock.ev.on("messages.upsert", async ({ messages: batch, type }) => {
      const isNotify = type === "notify";
      for (const m of batch || []) {
        await recordIncomingMessage(m, isNotify);
      }
    });

    sock.ev.on("messaging-history.set", async ({ messages: hist }) => {
      for (const m of (hist || []).slice(-1500)) {
        await recordIncomingMessage(m, false);
      }
    });
  } catch (err) {
    console.warn("[WA-Bridge] startSocket error:", err?.message || err);
    status = "disconnected";
    scheduleReconnect(reconnectDelayMs);
    reconnectDelayMs = Math.min(30000, reconnectDelayMs * 2);
  } finally {
    isStartingSocket = false;
  }
}

function sendJson(res, obj, statusCode = 200) {
  const body = Buffer.from(JSON.stringify(obj), "utf-8");
  res.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": body.length,
    "Cache-Control": "no-store",
  });
  res.end(body);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      try {
        const raw = Buffer.concat(chunks).toString("utf-8").trim();
        resolve(raw ? JSON.parse(raw) : {});
      } catch (err) {
        reject(err);
      }
    });
    req.on("error", reject);
  });
}

function buildGroupCounts() {
  const counts = {};
  for (const m of messages) {
    if (m.is_group && m.jid) {
      counts[m.jid] = (counts[m.jid] || 0) + 1;
    }
  }
  return counts;
}

const server = http.createServer(async (req, res) => {
  const parsed = new URL(req.url || "/", `http://${HOST}:${PORT}`);
  const pathname = parsed.pathname;

  try {
    if (req.method === "GET" && pathname === "/status") {
      const lastMsg = messages.length ? messages[messages.length - 1] : null;
      sendJson(res, {
        ok: true,
        connected: status === "connected",
        status,
        me: meInfo,
        qr_available: Boolean(currentQr),
        groups_count: Object.keys(groupsMap).length,
        messages_count: messages.length,
        last_message_at: lastMsg?.timestamp || "",
      });
      return;
    }

    if (req.method === "GET" && pathname === "/qr.png") {
      if (!currentQr) {
        sendJson(res, { ok: false, error: status === "connected" ? "Already connected" : "QR not ready yet" }, 404);
        return;
      }
      const png = await QRCode.toBuffer(currentQr, { width: 360, margin: 2 });
      res.writeHead(200, {
        "Content-Type": "image/png",
        "Content-Length": png.length,
        "Cache-Control": "no-store",
      });
      res.end(png);
      return;
    }

    if (req.method === "POST" && pathname === "/pair-code") {
      const body = await readJsonBody(req);
      let digits = String(body?.phone || "").replace(/\D/g, "");
      if (digits.length === 8) digits = `973${digits}`;
      if (digits.length < 10) {
        sendJson(res, { ok: false, error: "Invalid phone number. Use format 973XXXXXXXX." }, 400);
        return;
      }
      if (status === "connected") {
        sendJson(res, { ok: false, error: "WhatsApp is already connected." }, 400);
        return;
      }
      if (!sock || typeof sock.requestPairingCode !== "function") {
        sendJson(res, { ok: false, error: "Socket is still initializing — try again in a few seconds." }, 503);
        return;
      }
      const code = await sock.requestPairingCode(digits);
      sendJson(res, { ok: true, code, phone: digits });
      return;
    }

    if (req.method === "GET" && pathname === "/groups") {
      const q = String(parsed.searchParams.get("q") || "").trim().toLowerCase();
      const counts = buildGroupCounts();
      let list = Object.values(groupsMap).map((g) => ({
        jid: g.jid,
        name: g.name || g.jid,
        participants_count: g.participants_count || 0,
        last_message_at: g.last_message_at || "",
        cached_messages: counts[g.jid] || 0,
        watched: isWatchedGroup(g.name || ""),
      }));
      if (q) {
        list = list.filter((g) => g.name.toLowerCase().includes(q) || g.jid.toLowerCase().includes(q));
      }
      list.sort((a, b) => {
        if (a.watched !== b.watched) return a.watched ? -1 : 1;
        return String(b.last_message_at || "").localeCompare(String(a.last_message_at || ""));
      });
      sendJson(res, { ok: true, connected: status === "connected", groups: list });
      return;
    }

    if (req.method === "GET" && pathname === "/messages") {
      const grp = String(parsed.searchParams.get("group") || "").trim().toLowerCase();
      const phoneParam = String(parsed.searchParams.get("phone") || "").replace(/\D/g, "");
      const q = String(parsed.searchParams.get("q") || "").trim().toLowerCase();
      const days = Number(parsed.searchParams.get("days") || "0") || 0;
      const limit = Math.min(200, Math.max(1, Number(parsed.searchParams.get("limit") || "30") || 30));

      let filtered = messages.slice();
      if (days > 0) {
        const cutoffMs = Date.now() - days * 86400 * 1000;
        filtered = filtered.filter((m) => {
          const ts = Date.parse(m.timestamp || "");
          return !Number.isFinite(ts) || ts >= cutoffMs;
        });
      }
      if (phoneParam) {
        filtered = filtered.filter(
          (m) => jidToPhone(m.jid).includes(phoneParam) || String(m.sender_phone || "").includes(phoneParam)
        );
      } else if (grp === "dm" || grp === "direct") {
        filtered = filtered.filter((m) => !m.is_group);
      } else if (grp) {
        filtered = filtered.filter(
          (m) => m.is_group && String(m.group_name || "").toLowerCase().includes(grp)
        );
      }
      if (q) {
        filtered = filtered.filter((m) => {
          const hay = `${m.group_name} ${m.sender_name} ${m.sender_phone} ${m.text}`.toLowerCase();
          return hay.includes(q);
        });
      }
      filtered.sort((a, b) => String(b.timestamp || "").localeCompare(String(a.timestamp || "")));
      sendJson(res, {
        ok: true,
        connected: status === "connected",
        count: Math.min(filtered.length, limit),
        messages: filtered.slice(0, limit),
      });
      return;
    }

    if (req.method === "POST" && pathname === "/reconnect") {
      reconnectDelayMs = 3000;
      startSocket().catch(() => {});
      sendJson(res, { ok: true, status: "reconnecting" });
      return;
    }

    if (req.method === "POST" && pathname === "/logout") {
      try {
        if (sock) await sock.logout();
      } catch {
        // ignore if socket already closed
      }
      currentQr = null;
      meInfo = null;
      status = "disconnected";
      clearAuthDir();
      scheduleReconnect(2000);
      sendJson(res, { ok: true, status: "logged_out" });
      return;
    }

    sendJson(res, { ok: false, error: "Not found" }, 404);
  } catch (err) {
    sendJson(res, { ok: false, error: String(err?.message || err) }, 500);
  }
});

function shutdown() {
  isShuttingDown = true;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  try {
    sock?.end?.(undefined);
  } catch {
    // ignore
  }
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 2000);
}

process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
process.on("unhandledRejection", (reason) => {
  console.warn("[WA-Bridge] Handled transient rejection:", reason?.message || reason);
});
process.on("uncaughtException", (err) => {
  console.warn("[WA-Bridge] Handled transient exception:", err?.message || err);
});

loadStore();
server.listen(PORT, HOST, () => {
  console.log(`[WA-Bridge] Listening on http://${HOST}:${PORT} (data=${DATA_DIR})`);
  startSocket().catch((err) => console.warn("[WA-Bridge] Initial start error:", err?.message || err));
});
