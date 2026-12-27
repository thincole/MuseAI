'use strict';

/**
 * MuseAI Account Hub Master Server — Runs 24/7 on Samsung SM-G990E Master Phone (:18610)
 * - PostgreSQL database `museai_hub` (persistent storage for 2,100+ Muse accounts)
 * - Read-only queries to `shopee_db` on same PostgreSQL instance for /api/hub/machine-speeds (iOS Widget)
 * - 100% API-compatible with MuseAI Studio workers (v1.3.x):
 *     /api/hub/{status,accounts,lease,heartbeat,heartbeat-batch,release,report,sync,import,export,machine-speeds}
 *     /admin/accounts (+ bulk-enable, bulk-delete, clear-quality, reset-all, settings)
 * - Serves lightweight responsive Web Admin UI at / and /admin
 */

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const dns = require('dns');
const http = require('http');
const https = require('https');
const express = require('express');
const cors = require('cors');
const { Pool } = require('pg');

const PORT = parseInt(process.env.MUSE_HUB_PORT || '18610', 10) || 18610;
const HUB_API_KEY = String(process.env.MUSE2API_KEY || process.env.MUSE_HUB_KEY || 'm2a_museai_video_studio_2026').trim();
const ADMIN_KEY = String(process.env.MUSE2API_ADMIN_KEY || process.env.PHONESIGN_SECRET || 'ThinAPTM').trim();
const READONLY_KEY = String(process.env.MUSE2API_READONLY_KEY || '').trim();
const SHOPEE_API_KEY = String(process.env.SHOPEE_API_KEY || 'shopee_secret_2026').trim();
const PUBLIC_BASE = String(process.env.MUSE2API_PUBLIC_BASE || 'https://hub.aptm.io.vn').replace(/\/$/, '');
const HUB_TITLE = String(process.env.MUSE_HUB_TITLE || 'MuseAI Account Hub').trim();
const HUB_BADGE = String(process.env.MUSE_HUB_BADGE || 'Samsung Master · 24/7').trim();

const TERMUX_PG_SOCK_DIR = '/data/data/com.termux/files/usr/tmp';
const PG_HOST = process.env.PGHOST || (fs.existsSync(path.join(TERMUX_PG_SOCK_DIR, '.s.PGSQL.5432')) ? TERMUX_PG_SOCK_DIR : '127.0.0.1');
const PG_PORT = parseInt(process.env.PGPORT || '5432', 10) || 5432;
const PG_USER = process.env.PGUSER || 'postgres';
const PG_PASSWORD = process.env.PGPASSWORD || 'postgres123';
const HUB_DB_NAME = process.env.MUSE_HUB_DB || 'museai_hub';
const SHOPEE_DB_NAME = process.env.SHOPEE_DB_NAME || 'shopee_db';

const SESSION_COOKIE_NAME = 'muse_hub_session';
const DEVICE_COOKIE_NAME = 'muse_hub_device';
const DEVICE_COOKIE_TTL_SEC = 10 * 365 * 86400; // 10 years (sliding refresh on each visit)
const SESSION_TTL_SEC = 30 * 86400;
const SESSION_SECRET = crypto
  .createHash('sha256')
  .update(`museai-hub-session-v1:${ADMIN_KEY}:${HUB_API_KEY}:${HUB_DB_NAME}`)
  .digest();
const BARK_ALLOWED_HOST = 'api.day.app';
const BARK_ALLOWED_SOUNDS = new Set([
  'alarm', 'anticipate', 'bell', 'birdsong', 'bloom', 'calypso', 'chime',
  'choo', 'descent', 'electronic', 'fanfare', 'glass', 'gotosleep',
  'healthnotification', 'horn', 'ladder', 'mailsent', 'minuet',
  'multiwayinvitation', 'newmail', 'newsflash', 'noir', 'paymentsuccess',
  'shake', 'sherwoodforest', 'silence', 'spell', 'suspense', 'telegraph',
  'tiptoes', 'typewriters', 'update',
]);

const ESSENTIAL_COOKIES = ['hatch_sess', 'hatch_gw', 'hatch_vml', 'hatch_native_auth_device'];
const VML_TTL = 2 * 86400;
const STUCK_COOLDOWN_AFTER = 2;
const STUCK_COOLDOWN_SECONDS = Math.max(60, parseInt(process.env.MUSE2API_STUCK_COOLDOWN_MIN || '60', 10) * 60);
const QUOTA_COOLDOWN_TIERS = String(process.env.MUSE2API_QUOTA_COOLDOWN_HOURS || '6,12,24')
  .split(',')
  .map((s) => Math.max(300, Math.round(parseFloat(s.trim()) * 3600)))
  .filter((n) => Number.isFinite(n) && n > 0);
if (QUOTA_COOLDOWN_TIERS.length === 0) QUOTA_COOLDOWN_TIERS.push(21600, 43200, 86400);

const UNREACHABLE_OTP_DOMAINS = String(
  process.env.MUSE2API_SKIP_REFRESH_DOMAINS !== undefined
    ? process.env.MUSE2API_SKIP_REFRESH_DOMAINS
    : '@monteam.net'
)
  .split(',')
  .map((s) => s.trim().toLowerCase())
  .filter(Boolean)
  .map((s) => (s.startsWith('@') ? s : `@${s}`));

const QUALITY_WINDOW = 12;
const QUALITY_MIN_SAMPLES = 6;
const QUALITY_PROBE_AFTER = 1200;

process.on('uncaughtException', (err) => {
  console.error('[Hub Error] UncaughtException:', err && err.stack ? err.stack : err);
});
process.on('unhandledRejection', (reason) => {
  console.error('[Hub Error] UnhandledRejection:', reason && reason.stack ? reason.stack : reason);
});

// ==================== PG POOLS ====================
const hubPool = new Pool({
  host: PG_HOST,
  port: PG_PORT,
  user: PG_USER,
  password: PG_PASSWORD,
  database: HUB_DB_NAME,
  max: 10,
  idleTimeoutMillis: 30000,
});

const shopeePool = new Pool({
  host: PG_HOST,
  port: PG_PORT,
  user: PG_USER,
  password: PG_PASSWORD,
  database: SHOPEE_DB_NAME,
  max: 4,
  idleTimeoutMillis: 30000,
});

// ==================== HELPERS ====================
function nowSec() {
  return Date.now() / 1000;
}

function nowInt() {
  return Math.floor(Date.now() / 1000);
}

function isPos(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0;
}

function parseTokenCount(text) {
  const m = String(text || '').match(/([\d.,]+)\s*([KMBT]?)/i);
  if (!m) return null;
  const mult = { '': 1, K: 1e3, M: 1e6, B: 1e9, T: 1e12 }[m[2].toUpperCase()];
  if (!mult) return null;
  const num = parseFloat(m[1].replace(/,/g, ''));
  return Number.isFinite(num) ? num * mult : null;
}

const MONTH_MAP = {
  jan: 0, feb: 1, mar: 2, apr: 3, may: 4, jun: 5,
  jul: 6, aug: 7, sep: 8, oct: 9, nov: 10, dec: 11,
};

function parseResetDate(text, today) {
  const s = String(text || '').trim();
  if (!s) return null;
  let d = null;
  const mVi = s.match(/(\d{1,2})\s*(?:tháng|thg)\s*(\d{1,2})/i);
  if (mVi) {
    d = new Date(today.getFullYear(), parseInt(mVi[2], 10) - 1, parseInt(mVi[1], 10));
  } else {
    const mEn = s.match(/^([A-Za-z]{3})\s+(\d{1,2})$/);
    if (mEn && MONTH_MAP[mEn[1].toLowerCase()] !== undefined) {
      d = new Date(today.getFullYear(), MONTH_MAP[mEn[1].toLowerCase()], parseInt(mEn[2], 10));
    }
  }
  if (!d || Number.isNaN(d.getTime())) return null;
  const cutoff = new Date(today.getTime() - 180 * 86400 * 1000);
  if (d < cutoff) d = new Date(d.getFullYear() + 1, d.getMonth(), d.getDate());
  return d;
}

function accountExhausted(acc) {
  const q = acc && acc.quota;
  if (!q || !q.found) return false;
  const tokens = parseTokenCount(q.extra_left);
  if (tokens === null || tokens > 0) return false;
  const weekly = q.weekly_used_pct;
  if (weekly !== null && weekly !== undefined && Number(weekly) < 100) return false;
  const today = new Date();
  const todayDay = new Date(today.getFullYear(), today.getMonth(), today.getDate());
  const reset = parseResetDate(q.weekly_reset, todayDay);
  return !(reset && todayDay >= reset);
}

function isQuotaExhaustedBadge(acc) {
  const q = (acc && acc.quota) || {};
  if (!q.found) return false;
  const tokens = parseTokenCount(q.extra_left);
  if (tokens !== 0) return false;
  const weekly = q.weekly_used_pct;
  return weekly === null || weekly === undefined || Number(weekly) >= 100;
}

function minExpiry(cookiesExp) {
  if (!cookiesExp || typeof cookiesExp !== 'object') return null;
  const vals = [];
  for (const name of ESSENTIAL_COOKIES) {
    if (isPos(cookiesExp[name])) vals.push(Math.floor(Number(cookiesExp[name])));
  }
  if (vals.length === 0) {
    for (const v of Object.values(cookiesExp)) {
      if (isPos(v)) vals.push(Math.floor(Number(v)));
    }
  }
  return vals.length ? Math.min(...vals) : null;
}

function accountExpiry(cookiesExp, baseTs) {
  const ce = cookiesExp || {};
  if (isPos(ce.hatch_vml)) return Math.floor(Number(ce.hatch_vml));
  if (isPos(baseTs)) return Math.floor(Number(baseTs)) + VML_TTL;
  return minExpiry(ce);
}

function normalizeCookieHeader(rawStr) {
  const out = {};
  for (const part of String(rawStr || '').split(';')) {
    const seg = part.trim();
    const idx = seg.indexOf('=');
    if (idx <= 0) continue;
    const k = seg.slice(0, idx).trim();
    const v = seg.slice(idx + 1).trim();
    if (k && v) out[k] = v;
  }
  return out;
}

function parseBatchText(batchText) {
  const out = [];
  for (const rawLine of String(batchText || '').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    let label = '';
    let ckStr = '';
    if (line.includes('|')) {
      const parts = line.split('|');
      label = parts[0].trim();
      // Support both `email|cookie` and `email|pass|code|cookie`
      const ckPart = parts.slice(1).find((p) => p.includes('hatch_sess=') || p.includes('hatch_vml=') || p.includes('='));
      ckStr = ckPart ? ckPart.trim() : parts.slice(1).join('|').trim();
    } else if (line.includes('=')) {
      ckStr = line;
    }
    const cookies = normalizeCookieHeader(ckStr);
    if (Object.keys(cookies).length > 0) {
      out.push({ label, cookies });
    }
  }
  return out;
}

function isTailscaleIp(ip) {
  const parts = String(ip || '').split('.');
  if (parts.length !== 4 || parts[0] !== '100') return false;
  const second = parseInt(parts[1], 10);
  return second >= 64 && second <= 127;
}

function isLocalProxySocket(req) {
  const directIp = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
  return directIp === '127.0.0.1' || directIp === '::1';
}

function isProxiedRequest(req) {
  return Boolean(req.headers['cf-connecting-ip'] || req.headers['cf-ray'] || req.headers['x-forwarded-for']);
}

function getRealClientIp(req) {
  const directIp = String(req.socket?.remoteAddress || 'unknown').replace(/^::ffff:/, '');
  // Only trust reverse-proxy IP headers when the TCP socket actually comes from local cloudflared/proxy
  if (directIp === '127.0.0.1' || directIp === '::1') {
    const cfIp = String(req.headers['cf-connecting-ip'] || '').trim();
    if (cfIp) return cfIp.slice(0, 64);
    const xff = String(req.headers['x-forwarded-for'] || '').trim();
    if (xff) return xff.split(',')[0].trim().slice(0, 64);
  }
  return directIp.slice(0, 64);
}

function sanitizeClientId(raw) {
  const cleaned = String(raw || '').trim().replace(/[^A-Za-z0-9._-]/g, '').slice(0, 64);
  return cleaned;
}

function isPrivateIpv4(ip) {
  const parts = String(ip || '').trim().split('.').map((n) => parseInt(n, 10));
  if (parts.length !== 4 || parts.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return true;
  const [a, b] = parts;
  if (a === 0 || a === 10 || a === 127) return true;
  if (a === 169 && b === 254) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  if (a === 100 && b >= 64 && b <= 127) return true; // CGNAT / Tailscale
  if (a >= 224) return true; // multicast / reserved
  return false;
}

function timingSafeEquals(a, b) {
  if (!a || !b) return false;
  const ba = Buffer.from(String(a), 'utf8');
  const bb = Buffer.from(String(b), 'utf8');
  if (ba.length !== bb.length) return false;
  return crypto.timingSafeEqual(ba, bb);
}

function parseCookies(req) {
  const hdr = String(req.headers.cookie || '');
  const out = {};
  if (!hdr) return out;
  for (const part of hdr.split(';')) {
    const idx = part.indexOf('=');
    if (idx <= 0) continue;
    const k = part.slice(0, idx).trim();
    const v = part.slice(idx + 1).trim();
    if (k) {
      try {
        out[k] = decodeURIComponent(v);
      } catch (_) {
        out[k] = v;
      }
    }
  }
  return out;
}

function signSessionToken(role = 'admin', ttlSec = SESSION_TTL_SEC) {
  const exp = Math.floor(Date.now() / 1000) + ttlSec;
  const nonce = crypto.randomBytes(12).toString('hex');
  const payload = Buffer.from(JSON.stringify({ r: role, e: exp, n: nonce }), 'utf8').toString('base64url');
  const sig = crypto.createHmac('sha256', SESSION_SECRET).update(payload).digest('base64url');
  return `${payload}.${sig}`;
}

function verifySessionToken(token) {
  const s = String(token || '').trim();
  const dot = s.indexOf('.');
  if (dot <= 0 || dot >= s.length - 1) return null;
  const payload = s.slice(0, dot);
  const sig = s.slice(dot + 1);
  const expected = crypto.createHmac('sha256', SESSION_SECRET).update(payload).digest('base64url');
  if (!timingSafeEquals(sig, expected)) return null;
  try {
    const obj = JSON.parse(Buffer.from(payload, 'base64url').toString('utf8'));
    if (!obj || typeof obj !== 'object') return null;
    if (!obj.e || obj.e < Math.floor(Date.now() / 1000)) return null;
    if (obj.r !== 'admin' && obj.r !== 'readonly') return null;
    return obj;
  } catch (_) {
    return null;
  }
}

function getSessionFromReq(req) {
  const cks = parseCookies(req);
  return verifySessionToken(cks[SESSION_COOKIE_NAME]);
}

function isHttpsReq(req) {
  if (req.secure) return true;
  const proto = String(req.headers['x-forwarded-proto'] || '').toLowerCase();
  if (proto.includes('https')) return true;
  if (req.headers['cf-visitor'] && String(req.headers['cf-visitor']).includes('https')) return true;
  if (req.headers['cf-connecting-ip'] || req.headers['cf-ray']) return true;
  return false;
}

function setSessionCookie(req, res, token, maxAgeSec = SESSION_TTL_SEC) {
  const parts = [
    `${SESSION_COOKIE_NAME}=${encodeURIComponent(token)}`,
    'Path=/',
    'HttpOnly',
    'SameSite=Strict',
    `Max-Age=${maxAgeSec}`,
  ];
  if (isHttpsReq(req)) parts.push('Secure');
  res.setHeader('Set-Cookie', parts.join('; '));
}

function clearSessionCookie(req, res) {
  const parts = [
    `${SESSION_COOKIE_NAME}=`,
    'Path=/',
    'HttpOnly',
    'SameSite=Strict',
    'Max-Age=0',
  ];
  if (isHttpsReq(req)) parts.push('Secure');
  res.setHeader('Set-Cookie', parts.join('; '));
}

// Per-IP sliding-window brute-force protection for auth failures
const AUTH_RATE_WINDOW_SEC = 15 * 60;
const AUTH_MAX_FAILURES = 10;
const authFailuresByIp = new Map(); // ip -> number[]

function checkAuthRateLimit(ip) {
  const now = nowSec();
  const arr = (authFailuresByIp.get(ip) || []).filter((ts) => now - ts < AUTH_RATE_WINDOW_SEC);
  if (arr.length === 0) authFailuresByIp.delete(ip);
  else authFailuresByIp.set(ip, arr);
  return arr.length < AUTH_MAX_FAILURES;
}

function recordAuthFailure(ip) {
  const now = nowSec();
  const arr = (authFailuresByIp.get(ip) || []).filter((ts) => now - ts < AUTH_RATE_WINDOW_SEC);
  arr.push(now);
  authFailuresByIp.set(ip, arr);
  if (authFailuresByIp.size > 5000) {
    for (const [k, v] of authFailuresByIp.entries()) {
      if (!v.length || now - v[v.length - 1] >= AUTH_RATE_WINDOW_SEC) authFailuresByIp.delete(k);
    }
  }
}

function clearAuthFailures(ip) {
  authFailuresByIp.delete(ip);
}

// ==================== IN-MEMORY STATE + PG SYNC ====================
const state = {
  startTime: nowSec(),
  maxJobsPerAccount: 1,
  dispatchMode: 'even', // 'even' | 'smart' | 'concentrate'
  skipExhausted: true,
  staggerSeconds: 15.0,
  dailyPacing: {
    enabled: false,
    max_videos_per_day: 2,
    gap_min_hours: 5.0,
    gap_max_hours: 6.0,
    tz_offset_hours: 7,
  },

  accounts: new Map(),      // id -> acc object
  labelIndex: new Map(),    // lower(label) -> id
  dirtyIds: new Set(),      // ids pending async PG upsert
  flushing: false,

  // Runtime lease & quality maps (RAM)
  activeLeases: new Map(),  // aid -> Array<Lease>
  leaseLookup: new Map(),   // lease_id -> aid
  clients: new Map(),       // client_id -> ClientInfo
  releaseCountedOk: new Map(), // `${client_id}::${aid}` -> number[]

  lastAcquireTs: new Map(),
  lastFailTs: new Map(),
  latencyEwma: new Map(),
  cooldownUntil: new Map(),
  quotaStreak: new Map(),
  stuckStreak: new Map(),
  attachStreak: new Map(),
  timeoutStreak: new Map(),
  outcomes: new Map(),      // aid -> boolean[] (max QUALITY_WINDOW)
  outcomeTs: new Map(),

  // Centralized Proxy Pool distributed to all worker PCs
  proxyPoolEnabled: false,
  proxyPool: [],            // string[] normalized proxies
  proxyPoolUpdatedAt: 0,
  proxySeq: 0,

  // Remote Fleet Control Relay (worker PCs check-in over HTTPS -> zero LAN IP dependency)
  remoteNodes: new Map(),      // client_id -> telemetry snapshot
  remoteCmdQueues: new Map(),  // client_id -> Array<RemoteCmd>
  remoteHistory: [],           // recent command acks (max 100)

  // Centralized VPN (.conf) Lease Coordinator (prevents 2 PCs picking same PrivateKey or exceeding 9/10 ProtonVPN slots)
  vpnLeases: new Map(),        // vpn_name (lower) -> { vpn_name, client_id, client_ip, leased_at, expires_at, last_heartbeat }
  vpnCooldowns: new Map(),     // vpn_name (lower) -> { until, prev_client, reason }

  // Watchdog Auto-Heal 24/7 + Telegram Bot + Bark iOS Critical Alarm (persisted in hub_settings:auto_heal_config)
  autoHeal: {
    enabled: true,
    telegram_bot_token: '',
    telegram_chat_id: '',
    bark_key: '',
    bark_server: 'https://api.day.app',
    bark_sound: 'alarm',
    min_alive_accounts: 120,
    zero_vpm_minutes: 6,
    max_restarts_per_hour: 2,
    min_disk_gb: 3.0,
    out_disk_guard_gb: 16.0,
    auto_refresh_401_enabled: true,
    auto_refresh_401_threshold: 20,
    auto_refresh_401_cooldown_s: 900,
    save_queue_stuck_threshold: 80,
    offline_alert_minutes: 3,
    node_enabled: {},          // client_id -> boolean (auto-true once seen running unless explicitly false)
    paused_nodes: {},          // client_id -> timestamp (set when manually stopped via UI or Disk-Guard)
  },
  autoHealRuntime: new Map(),  // client_id -> per-node timers/counters
  autoHealLogs: [],            // last 80 auto-heal events
  lastAutoRefresh401: 0,       // timestamp of last 0-Chrome cookie 401 refresh dispatch

  // Strict Device Access Control (MAC allowlist on direct LAN + persistent trusted device cookie for Internet/4G/5G)
  deviceAccess: {
    enabled: false,
    allowed_macs: [],          // normalized lowercase aa:bb:cc:dd:ee:ff
    mac_labels: {},            // mac -> human label
    blocked_client_ids: [],    // normalized lowercase client_id / computer_name blocked from /api/hub/*
    allowed_client_ids: [],    // if non-empty, ONLY these client_ids may use worker endpoints on /api/hub/*
    allow_local_loopback: false,
    strict_disable_password_login: true,
    trusted_devices: [],       // { id, label, token_hash, created_at, last_seen_at, last_ip, user_agent }
    enroll_tokens: [],         // { id, label, token_hash, created_at, expires_at, max_uses, uses }
  },
};

const _arpCache = { ts: 0, map: new Map() };

function normalizeMac(raw) {
  const s = String(raw || '').trim().toLowerCase().replace(/-/g, ':');
  if (!/^[0-9a-f]{2}(:[0-9a-f]{2}){5}$/.test(s)) return '';
  if (s === '00:00:00:00:00:00' || s === 'ff:ff:ff:ff:ff:ff') return '';
  return s;
}

function sha256Hex(raw) {
  return crypto.createHash('sha256').update(String(raw || ''), 'utf8').digest('hex');
}

function isLanIpv4(ip) {
  const parts = String(ip || '').trim().split('.').map((n) => parseInt(n, 10));
  if (parts.length !== 4 || parts.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return false;
  const [a, b] = parts;
  if (a === 192 && b === 168) return true;
  if (a === 10) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  return false;
}

function readArpTable(force = false) {
  const now = nowSec();
  if (!force && now - _arpCache.ts < 2 && _arpCache.map.size > 0) {
    return _arpCache.map;
  }
  const next = new Map();
  try {
    const raw = fs.readFileSync('/proc/net/arp', 'utf8');
    const lines = raw.split(/\r?\n/);
    for (let i = 1; i < lines.length; i++) {
      const cols = lines[i].trim().split(/\s+/);
      if (cols.length < 6) continue;
      const ip = cols[0];
      const flags = parseInt(cols[2], 16) || 0;
      const mac = normalizeMac(cols[3]);
      const dev = cols[5] || '';
      if (!mac || dev === 'lo' || (flags & 0x2) === 0) continue;
      next.set(ip, mac);
    }
  } catch (_) {}
  _arpCache.ts = now;
  _arpCache.map = next;
  return next;
}

function getDirectLanPeerInfo(req) {
  if (isProxiedRequest(req)) return null;
  const directIp = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '').trim();
  if (!directIp) return null;
  if (directIp === '127.0.0.1' || directIp === '::1') {
    const hostHdr = String(req.headers.host || '').split(':')[0].trim().toLowerCase();
    const isLocalHost = hostHdr === '127.0.0.1' || hostHdr === 'localhost' || hostHdr === '::1';
    if (isLocalHost && state.deviceAccess.allow_local_loopback) {
      return { ip: directIp, mac: 'loopback', label: 'LOCALHOST' };
    }
    return null;
  }
  if (!isLanIpv4(directIp)) return null;
  let mac = readArpTable(false).get(directIp) || '';
  if (!mac) mac = readArpTable(true).get(directIp) || '';
  if (!mac) return null;
  const allowed = state.deviceAccess.allowed_macs || [];
  if (!allowed.includes(mac)) return null;
  const label = (state.deviceAccess.mac_labels && state.deviceAccess.mac_labels[mac]) || mac;
  return { ip: directIp, mac, label };
}

function setDeviceCookie(req, res, token, maxAgeSec = DEVICE_COOKIE_TTL_SEC) {
  const parts = [
    `${DEVICE_COOKIE_NAME}=${encodeURIComponent(token)}`,
    'Path=/',
    'HttpOnly',
    'SameSite=Lax',
    `Max-Age=${maxAgeSec}`,
  ];
  if (isHttpsReq(req)) parts.push('Secure');
  res.append('Set-Cookie', parts.join('; '));
}

function getTrustedDeviceFromReq(req) {
  const cks = parseCookies(req);
  const raw = String(cks[DEVICE_COOKIE_NAME] || '').trim();
  if (!raw || raw.length < 24) return null;
  const hash = sha256Hex(raw);
  const list = state.deviceAccess.trusted_devices || [];
  for (const dev of list) {
    if (dev && dev.token_hash && timingSafeEquals(hash, dev.token_hash)) {
      const now = nowInt();
      if (!dev.last_seen_at || now - dev.last_seen_at >= 300) {
        dev.last_seen_at = now;
        dev.last_ip = getRealClientIp(req);
        saveDeviceAccessPolicy().catch(() => {});
      }
      return { device: dev, rawToken: raw };
    }
  }
  return null;
}

function applyDeviceAccessPolicyPatch(raw) {
  if (!raw || typeof raw !== 'object') return;
  const p = state.deviceAccess;
  if (raw.enabled !== undefined) p.enabled = Boolean(raw.enabled);
  if (raw.allow_local_loopback !== undefined) p.allow_local_loopback = Boolean(raw.allow_local_loopback);
  if (raw.strict_disable_password_login !== undefined) p.strict_disable_password_login = Boolean(raw.strict_disable_password_login);
  if (Array.isArray(raw.allowed_macs)) {
    const uniq = [];
    for (const m of raw.allowed_macs) {
      const nm = normalizeMac(m);
      if (nm && !uniq.includes(nm)) uniq.push(nm);
    }
    p.allowed_macs = uniq;
  }
  if (raw.mac_labels && typeof raw.mac_labels === 'object') {
    const nextLabels = {};
    for (const [k, v] of Object.entries(raw.mac_labels)) {
      const nk = normalizeMac(k);
      if (nk && v) nextLabels[nk] = String(v).trim().slice(0, 64);
    }
    p.mac_labels = nextLabels;
  }
  if (Array.isArray(raw.blocked_client_ids)) {
    const uniqCids = [];
    for (const c of raw.blocked_client_ids) {
      const nc = sanitizeClientId(c).toLowerCase();
      if (nc && !uniqCids.includes(nc)) uniqCids.push(nc);
    }
    p.blocked_client_ids = uniqCids;
    purgeClientsWhere((cidLow) => uniqCids.includes(cidLow));
  }
  if (Array.isArray(raw.allowed_client_ids)) {
    const uniqAllow = [];
    for (const c of raw.allowed_client_ids) {
      const nc = sanitizeClientId(c).toLowerCase();
      if (nc && !uniqAllow.includes(nc)) uniqAllow.push(nc);
    }
    p.allowed_client_ids = uniqAllow;
    if (uniqAllow.length > 0) {
      purgeClientsWhere((cidLow) => !uniqAllow.includes(cidLow));
    }
  }
  if (Array.isArray(raw.trusted_devices)) {
    p.trusted_devices = raw.trusted_devices.filter((d) => d && typeof d.token_hash === 'string' && d.token_hash.length === 64);
  }
  if (Array.isArray(raw.enroll_tokens)) {
    const now = nowInt();
    p.enroll_tokens = raw.enroll_tokens.filter(
      (t) => t && typeof t.token_hash === 'string' && t.token_hash.length === 64 && (t.expires_at || 0) > now && (t.uses || 0) < (t.max_uses || 1)
    );
  }
}

async function saveDeviceAccessPolicy() {
  try {
    const now = nowInt();
    state.deviceAccess.enroll_tokens = (state.deviceAccess.enroll_tokens || []).filter(
      (t) => t && (t.expires_at || 0) > now && (t.uses || 0) < (t.max_uses || 1)
    );
    await saveSetting('device_access_policy', JSON.stringify(state.deviceAccess));
  } catch (err) {
    console.error('[DeviceAccess] Save policy error:', err && err.message ? err.message : err);
  }
}

function purgeClientsWhere(shouldEvictLower) {
  for (const cid of Array.from(state.remoteNodes.keys())) {
    if (shouldEvictLower(cid.toLowerCase())) state.remoteNodes.delete(cid);
  }
  for (const cid of Array.from(state.remoteCmdQueues.keys())) {
    if (shouldEvictLower(cid.toLowerCase())) state.remoteCmdQueues.delete(cid);
  }
  for (const cid of Array.from(state.clients.keys())) {
    if (shouldEvictLower(cid.toLowerCase())) state.clients.delete(cid);
  }
  for (const [vpnName, lease] of Array.from(state.vpnLeases.entries())) {
    if (lease && shouldEvictLower(String(lease.client_id || '').toLowerCase())) {
      state.vpnLeases.delete(vpnName);
    }
  }
  for (const [aid, leases] of Array.from(state.activeLeases.entries())) {
    const kept = [];
    for (const l of leases) {
      if (l && shouldEvictLower(String(l.client_id || '').toLowerCase())) {
        if (l.lease_id) state.leaseLookup.delete(l.lease_id);
      } else {
        kept.push(l);
      }
    }
    if (kept.length > 0) state.activeLeases.set(aid, kept);
    else state.activeLeases.delete(aid);
  }
}

function extractRequestClientIds(req) {
  const cands = [
    req.headers['x-client-id'],
    req.headers['x-computer-name'],
    req.body && req.body.client_id,
    req.body && req.body.computer_name,
    req.query && req.query.client_id,
    req.query && req.query.computer_name,
  ];
  const out = [];
  for (const raw of cands) {
    const nc = sanitizeClientId(raw).toLowerCase();
    if (nc && !out.includes(nc)) out.push(nc);
  }
  return out;
}

function isBlockedClientRequest(req) {
  const list = state.deviceAccess.blocked_client_ids || [];
  if (list.length === 0) return '';
  const blocked = new Set(list);
  for (const nc of extractRequestClientIds(req)) {
    if (blocked.has(nc)) return nc;
  }
  return '';
}

const HUB_NON_WORKER_PATHS = new Set(['/config', '/status', '/vpn/status', '/machine-speeds', '/import', '/export']);

function checkClientAllowlist(req) {
  const allowList = state.deviceAccess.allowed_client_ids || [];
  if (allowList.length === 0) return { ok: true };
  const allowed = new Set(allowList);
  const cids = extractRequestClientIds(req);
  if (cids.length > 0) {
    for (const nc of cids) {
      if (!allowed.has(nc)) {
        return { ok: false, detail: `Truy cập bị từ chối: máy trạm '${nc}' không nằm trong allowlist.` };
      }
    }
    return { ok: true };
  }
  // No client_id supplied: permit only non-worker admin/readonly/speed endpoints (Dashboard, Widget, CLI stats).
  if (HUB_NON_WORKER_PATHS.has(req.path)) {
    const auth = resolveAuthRole(req);
    if (auth.role === 'admin' || auth.role === 'readonly' || auth.role === 'speed') {
      return { ok: true };
    }
  }
  return { ok: false, detail: 'Truy cập bị từ chối: thiếu client_id được cấp phép trong allowlist.' };
}

function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function renderDeniedHtml() {
  return `<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>403 Forbidden</title><style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b1120;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif;padding:20px}.box{max-width:420px;background:#131c31;border:1px solid #7f1d1d;border-radius:14px;padding:26px;text-align:center}h1{margin:0 0 8px;font-size:20px;color:#f87171}p{margin:0;color:#94a3b8;font-size:13.5px;line-height:1.5}</style></head><body><div class="box"><h1>403 — Truy cập bị từ chối</h1><p>Thiết bị này không nằm trong danh sách được cấp phép.</p></div></body></html>`;
}

function normalizeProxyList(raw) {
  let lines = [];
  if (Array.isArray(raw)) {
    lines = raw.map((x) => String(x || ''));
  } else if (typeof raw === 'string') {
    lines = raw.split(/\r?\n/);
  }
  const seen = new Set();
  const out = [];
  for (const line of lines) {
    const s = line.trim();
    if (!s || s.startsWith('#') || s.startsWith('//')) continue;
    // Accept ip:port, ip:port:user:pass, user:pass@ip:port, or scheme://...
    if (!s.includes(':')) continue;
    if (seen.has(s)) continue;
    seen.add(s);
    out.push(s);
  }
  return out;
}

function pickHubProxy() {
  if (!state.proxyPoolEnabled || state.proxyPool.length === 0) return null;
  const idx = state.proxySeq % state.proxyPool.length;
  state.proxySeq = (state.proxySeq + 1) % 1000000000;
  return state.proxyPool[idx];
}

function rowToAccount(r) {
  const acc = {
    id: String(r.id),
    label: String(r.label || r.id),
    cookies: r.cookies && typeof r.cookies === 'object' ? r.cookies : {},
    cookies_exp: r.cookies_exp && typeof r.cookies_exp === 'object' ? r.cookies_exp : {},
    expires_at: r.expires_at !== null && r.expires_at !== undefined ? Number(r.expires_at) : null,
    expiry_anchor: r.expiry_anchor !== null && r.expiry_anchor !== undefined ? Number(r.expiry_anchor) : null,
    enabled: r.enabled !== false,
    created_at: r.created_at !== null && r.created_at !== undefined ? Number(r.created_at) : 0,
    last_used: r.last_used !== null && r.last_used !== undefined ? Number(r.last_used) : null,
    last_keepalive: r.last_keepalive !== null && r.last_keepalive !== undefined ? Number(r.last_keepalive) : null,
    use_count: Number(r.use_count || 0),
    success_count: Number(r.success_count || 0),
    success_since_use: Number(r.success_since_use || 0),
    last_success_at: r.last_success_at !== null && r.last_success_at !== undefined ? Number(r.last_success_at) : null,
    ok: r.ok === null || r.ok === undefined ? null : Boolean(r.ok),
    note: String(r.note || ''),
    synced_at: r.synced_at !== null && r.synced_at !== undefined ? Number(r.synced_at) : null,
    proxy: r.proxy || null,
    proxy_ip: r.proxy_ip || null,
    proxy_status: r.proxy_status || null,
    proxy_error: r.proxy_error || null,
    proxy_assigned_at: r.proxy_assigned_at !== null && r.proxy_assigned_at !== undefined ? Number(r.proxy_assigned_at) : null,
    checked_at: r.checked_at !== null && r.checked_at !== undefined ? Number(r.checked_at) : null,
    muse_locked: Boolean(r.muse_locked),
    quota: r.quota && typeof r.quota === 'object' ? r.quota : null,
    daily_day: r.daily_day ? String(r.daily_day) : null,
    daily_video_count: Math.max(0, parseInt(r.daily_video_count || 0, 10) || 0),
    daily_rest_until: r.daily_rest_until !== null && r.daily_rest_until !== undefined ? Number(r.daily_rest_until) : null,
    daily_last_video_at: r.daily_last_video_at !== null && r.daily_last_video_at !== undefined ? Number(r.daily_last_video_at) : null,
  };
  if (isPos(acc.cookies_exp.hatch_vml)) {
    acc.expires_at = Math.floor(Number(acc.cookies_exp.hatch_vml));
  }
  if (Object.keys(acc.cookies).length > 0 && !acc.cookies.hatch_vml) {
    acc.ok = false;
    acc.muse_locked = true;
  }
  return acc;
}

async function initDatabase() {
  // Ensure database `museai_hub` exists via default `postgres` db
  const adminPool = new Pool({
    host: PG_HOST,
    port: PG_PORT,
    user: PG_USER,
    password: PG_PASSWORD,
    database: 'postgres',
    max: 2,
  });
  try {
    const check = await adminPool.query('SELECT 1 FROM pg_database WHERE datname = $1', [HUB_DB_NAME]);
    if (check.rows.length === 0) {
      await adminPool.query(`CREATE DATABASE "${HUB_DB_NAME.replace(/"/g, '')}"`);
      console.log(`[Hub DB] Created database ${HUB_DB_NAME}`);
    }
  } finally {
    await adminPool.end();
  }

  await hubPool.query(`
    CREATE TABLE IF NOT EXISTS muse_accounts (
      id TEXT PRIMARY KEY,
      label TEXT NOT NULL,
      cookies JSONB NOT NULL DEFAULT '{}'::jsonb,
      cookies_exp JSONB NOT NULL DEFAULT '{}'::jsonb,
      expires_at BIGINT,
      expiry_anchor BIGINT,
      enabled BOOLEAN NOT NULL DEFAULT TRUE,
      created_at BIGINT NOT NULL DEFAULT 0,
      last_used DOUBLE PRECISION,
      last_keepalive BIGINT,
      use_count INTEGER NOT NULL DEFAULT 0,
      success_count INTEGER NOT NULL DEFAULT 0,
      success_since_use INTEGER NOT NULL DEFAULT 0,
      last_success_at BIGINT,
      ok BOOLEAN,
      note TEXT NOT NULL DEFAULT '',
      synced_at BIGINT,
      proxy TEXT,
      proxy_ip TEXT,
      proxy_status TEXT,
      proxy_error TEXT,
      proxy_assigned_at BIGINT,
      checked_at BIGINT,
      muse_locked BOOLEAN NOT NULL DEFAULT FALSE,
      quota JSONB,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_muse_accounts_label_low ON muse_accounts (LOWER(label));
    CREATE TABLE IF NOT EXISTS hub_settings (
      key TEXT PRIMARY KEY,
      value TEXT NOT NULL
    );
    ALTER TABLE muse_accounts ADD COLUMN IF NOT EXISTS cooldown_until DOUBLE PRECISION;
    ALTER TABLE muse_accounts ADD COLUMN IF NOT EXISTS quota_streak INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE muse_accounts ADD COLUMN IF NOT EXISTS daily_day TEXT;
    ALTER TABLE muse_accounts ADD COLUMN IF NOT EXISTS daily_video_count INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE muse_accounts ADD COLUMN IF NOT EXISTS daily_rest_until DOUBLE PRECISION;
    ALTER TABLE muse_accounts ADD COLUMN IF NOT EXISTS daily_last_video_at BIGINT;
  `);

  const setRows = await hubPool.query('SELECT key, value FROM hub_settings');
  for (const r of setRows.rows) {
    if (r.key === 'max_jobs_per_account') state.maxJobsPerAccount = parseInt(r.value, 10) >= 2 ? 2 : 1;
    else if (r.key === 'dispatch_mode' && ['even', 'smart', 'concentrate'].includes(r.value)) state.dispatchMode = r.value;
    else if (r.key === 'skip_exhausted') state.skipExhausted = r.value !== 'false' && r.value !== '0';
    else if (r.key === 'daily_pacing_config') {
      try {
        const parsed = JSON.parse(r.value);
        if (parsed && typeof parsed === 'object') applyDailyPacingConfigPatch(parsed);
      } catch (_) {}
    }
    else if (r.key === 'hub_proxy_pool') {
      try {
        const parsed = JSON.parse(r.value);
        if (parsed && typeof parsed === 'object') {
          state.proxyPoolEnabled = Boolean(parsed.enabled);
          state.proxyPool = normalizeProxyList(parsed.proxies);
          state.proxyPoolUpdatedAt = Number(parsed.updated_at) || 0;
        }
      } catch (_) {}
    } else if (r.key === 'auto_heal_config') {
      try {
        const parsed = JSON.parse(r.value);
        if (parsed && typeof parsed === 'object') {
          applyAutoHealConfigPatch(parsed);
        }
      } catch (_) {}
    } else if (r.key === 'device_access_policy') {
      try {
        const parsed = JSON.parse(r.value);
        if (parsed && typeof parsed === 'object') {
          applyDeviceAccessPolicyPatch(parsed);
        }
      } catch (_) {}
    }
  }

  const accRows = await hubPool.query('SELECT * FROM muse_accounts ORDER BY created_at ASC, id ASC');
  state.accounts.clear();
  state.labelIndex.clear();
  state.cooldownUntil.clear();
  state.quotaStreak.clear();
  const bootNow = nowSec();
  let restoredCd = 0;
  for (const r of accRows.rows) {
    const acc = rowToAccount(r);
    state.accounts.set(acc.id, acc);
    if (acc.label) state.labelIndex.set(acc.label.trim().toLowerCase(), acc.id);
    const cdU = Number(r.cooldown_until || 0);
    if (Number.isFinite(cdU) && cdU > bootNow) {
      state.cooldownUntil.set(acc.id, cdU);
      restoredCd++;
    }
    const qs = parseInt(r.quota_streak || 0, 10) || 0;
    if (qs > 0) state.quotaStreak.set(acc.id, qs);
  }
  console.log(`[Hub DB] Loaded ${state.accounts.size} accounts (${restoredCd} active cooldowns) from PostgreSQL (${HUB_DB_NAME})`);
}

async function upsertAccountRow(client, a) {
  const curCd = state.cooldownUntil.get(a.id) || 0;
  const cdVal = curCd > nowSec() ? curCd : null;
  const qsVal = Math.max(0, parseInt(state.quotaStreak.get(a.id) || 0, 10) || 0);
  await client.query(
    `INSERT INTO muse_accounts (
      id, label, cookies, cookies_exp, expires_at, expiry_anchor, enabled,
      created_at, last_used, last_keepalive, use_count, success_count,
      success_since_use, last_success_at, ok, note, synced_at,
      proxy, proxy_ip, proxy_status, proxy_error, proxy_assigned_at,
      checked_at, muse_locked, quota, cooldown_until, quota_streak,
      daily_day, daily_video_count, daily_rest_until, daily_last_video_at, updated_at
    ) VALUES (
      $1,$2,$3::jsonb,$4::jsonb,$5,$6,$7,
      $8,$9,$10,$11,$12,
      $13,$14,$15,$16,$17,
      $18,$19,$20,$21,$22,
      $23,$24,$25::jsonb,$26,$27,
      $28,$29,$30,$31,NOW()
    )
    ON CONFLICT (id) DO UPDATE SET
      label = EXCLUDED.label,
      cookies = EXCLUDED.cookies,
      cookies_exp = EXCLUDED.cookies_exp,
      expires_at = EXCLUDED.expires_at,
      expiry_anchor = EXCLUDED.expiry_anchor,
      enabled = EXCLUDED.enabled,
      last_used = EXCLUDED.last_used,
      last_keepalive = EXCLUDED.last_keepalive,
      use_count = EXCLUDED.use_count,
      success_count = EXCLUDED.success_count,
      success_since_use = EXCLUDED.success_since_use,
      last_success_at = EXCLUDED.last_success_at,
      ok = EXCLUDED.ok,
      note = EXCLUDED.note,
      synced_at = EXCLUDED.synced_at,
      proxy = EXCLUDED.proxy,
      proxy_ip = EXCLUDED.proxy_ip,
      proxy_status = EXCLUDED.proxy_status,
      proxy_error = EXCLUDED.proxy_error,
      proxy_assigned_at = EXCLUDED.proxy_assigned_at,
      checked_at = EXCLUDED.checked_at,
      muse_locked = EXCLUDED.muse_locked,
      quota = EXCLUDED.quota,
      cooldown_until = EXCLUDED.cooldown_until,
      quota_streak = EXCLUDED.quota_streak,
      daily_day = EXCLUDED.daily_day,
      daily_video_count = EXCLUDED.daily_video_count,
      daily_rest_until = EXCLUDED.daily_rest_until,
      daily_last_video_at = EXCLUDED.daily_last_video_at,
      updated_at = NOW()`,
    [
      a.id,
      a.label || a.id,
      JSON.stringify(a.cookies || {}),
      JSON.stringify(a.cookies_exp || {}),
      a.expires_at ?? null,
      a.expiry_anchor ?? null,
      a.enabled !== false,
      Math.floor(Number(a.created_at || 0)),
      a.last_used ?? null,
      a.last_keepalive ? Math.floor(Number(a.last_keepalive)) : null,
      Math.floor(Number(a.use_count || 0)),
      Math.floor(Number(a.success_count || 0)),
      Math.floor(Number(a.success_since_use || 0)),
      a.last_success_at ? Math.floor(Number(a.last_success_at)) : null,
      a.ok === null || a.ok === undefined ? null : Boolean(a.ok),
      String(a.note || '').slice(0, 300),
      a.synced_at ? Math.floor(Number(a.synced_at)) : null,
      a.proxy || null,
      a.proxy_ip || null,
      a.proxy_status || null,
      a.proxy_error || null,
      a.proxy_assigned_at ? Math.floor(Number(a.proxy_assigned_at)) : null,
      a.checked_at ? Math.floor(Number(a.checked_at)) : null,
      Boolean(a.muse_locked),
      a.quota ? JSON.stringify(a.quota) : null,
      cdVal,
      qsVal,
      a.daily_day || null,
      Math.max(0, Math.floor(Number(a.daily_video_count || 0))),
      Number(a.daily_rest_until || 0) > nowSec() ? Number(a.daily_rest_until) : null,
      a.daily_last_video_at ? Math.floor(Number(a.daily_last_video_at)) : null,
    ]
  );
}

function markDirty(aid) {
  if (aid) state.dirtyIds.add(aid);
}

async function flushDirtyAccounts() {
  if (state.flushing || state.dirtyIds.size === 0) return;
  state.flushing = true;
  const batch = Array.from(state.dirtyIds);
  state.dirtyIds.clear();
  const client = await hubPool.connect();
  try {
    await client.query('BEGIN');
    for (const aid of batch) {
      const acc = state.accounts.get(aid);
      if (acc) await upsertAccountRow(client, acc);
    }
    await client.query('COMMIT');
  } catch (err) {
    try { await client.query('ROLLBACK'); } catch (_) {}
    for (const aid of batch) state.dirtyIds.add(aid);
    console.error('[Hub DB] Flush error:', err.message);
  } finally {
    client.release();
    state.flushing = false;
  }
}

setInterval(() => {
  flushDirtyAccounts().catch(() => {});
}, 3000);

async function saveSetting(key, value) {
  await hubPool.query(
    'INSERT INTO hub_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value',
    [key, String(value)]
  );
}

// ==================== CORE HUB LEASE & QUALITY LOGIC ====================
function cleanupExpiredLeases(now = nowSec()) {
  for (const [aid, leases] of state.activeLeases.entries()) {
    const alive = [];
    for (const l of leases) {
      if (now > l.expires_at) {
        state.leaseLookup.delete(l.lease_id);
      } else {
        alive.push(l);
      }
    }
    if (alive.length > 0) state.activeLeases.set(aid, alive);
    else state.activeLeases.delete(aid);
  }
}

function inCooldown(aid, now = nowSec()) {
  return (state.cooldownUntil.get(aid) || 0) > now;
}

function applyDailyPacingConfigPatch(raw) {
  if (!raw || typeof raw !== 'object') return;
  const p = state.dailyPacing;
  if (raw.enabled !== undefined) p.enabled = Boolean(raw.enabled);
  if (raw.max_videos_per_day !== undefined) {
    const n = parseInt(raw.max_videos_per_day, 10);
    if (Number.isFinite(n) && n >= 1 && n <= 100) p.max_videos_per_day = n;
  }
  if (raw.gap_min_hours !== undefined) {
    const n = parseFloat(raw.gap_min_hours);
    if (Number.isFinite(n) && n >= 0 && n <= 72) p.gap_min_hours = n;
  }
  if (raw.gap_max_hours !== undefined) {
    const n = parseFloat(raw.gap_max_hours);
    if (Number.isFinite(n) && n >= 0 && n <= 72) p.gap_max_hours = n;
  }
  if (p.gap_max_hours < p.gap_min_hours) p.gap_max_hours = p.gap_min_hours;
  if (raw.tz_offset_hours !== undefined) {
    const n = parseFloat(raw.tz_offset_hours);
    if (Number.isFinite(n) && n >= -12 && n <= 14) p.tz_offset_hours = n;
  }
}

const DAILY_PACING_PRESETS = Object.freeze({
  2: Object.freeze({ enabled: true, max_videos_per_day: 2, gap_min_hours: 5.0, gap_max_hours: 6.0, tz_offset_hours: 7 }),
  15: Object.freeze({ enabled: true, max_videos_per_day: 15, gap_min_hours: 0.0, gap_max_hours: 0.0, tz_offset_hours: 7 }),
});

function recomputeDailyRestAfterConfigChange(now = nowSec()) {
  let unlocked = 0;
  let locked = 0;
  let changed = 0;
  const enabled = Boolean(state.dailyPacing.enabled);
  const maxDay = Math.max(1, parseInt(state.dailyPacing.max_videos_per_day, 10) || 2);
  const gapMaxSec = Math.max(0, Number(state.dailyPacing.gap_max_hours) || 0) * 3600;
  const nextDayStart = startOfNextPacingDaySec(now);
  for (const acc of state.accounts.values()) {
    const oldRest = Number(acc.daily_rest_until) || 0;
    let newRest = oldRest;
    if (!enabled) {
      newRest = 0;
    } else {
      const cnt = getDailyVideoCount(acc, now);
      const lastAt = Number(acc.daily_last_video_at) || 0;
      if (cnt >= maxDay) {
        const capTarget = gapMaxSec > 0 && lastAt > 0
          ? Math.max(nextDayStart, Math.floor(lastAt + gapMaxSec))
          : nextDayStart;
        if (oldRest < capTarget) newRest = capTarget;
      } else if (gapMaxSec <= 0) {
        newRest = 0;
      } else if (oldRest > now) {
        newRest = lastAt > 0 ? Math.min(oldRest, Math.floor(lastAt + gapMaxSec)) : 0;
        if (newRest <= now) newRest = 0;
      }
    }
    if (newRest !== oldRest) {
      acc.daily_rest_until = newRest;
      markDirty(acc.id);
      changed++;
      if (oldRest > now && newRest <= now) unlocked++;
      else if (oldRest <= now && newRest > now) locked++;
    }
  }
  return { unlocked, locked, changed };
}

function pacingDayKey(tsSec = nowSec()) {
  const offMs = (Number(state.dailyPacing.tz_offset_hours) || 7) * 3600 * 1000;
  return new Date(tsSec * 1000 + offMs).toISOString().slice(0, 10);
}

function startOfNextPacingDaySec(tsSec = nowSec()) {
  const offSec = (Number(state.dailyPacing.tz_offset_hours) || 7) * 3600;
  const dayStartShifted = Math.floor((tsSec + offSec) / 86400) * 86400;
  return dayStartShifted + 86400 - offSec;
}

function randomPacingGapSec() {
  const loH = Math.max(0, Number(state.dailyPacing.gap_min_hours) || 0);
  const hiH = Math.max(loH, Number(state.dailyPacing.gap_max_hours) || 0);
  const lo = loH * 3600;
  const hi = hiH * 3600;
  return Math.round(lo + Math.random() * (hi - lo));
}

function getDailyVideoCount(acc, now = nowSec()) {
  if (!acc) return 0;
  const today = pacingDayKey(now);
  return acc.daily_day === today ? Math.max(0, parseInt(acc.daily_video_count || 0, 10) || 0) : 0;
}

function inDailyRest(acc, now = nowSec()) {
  if (!state.dailyPacing.enabled || !acc) return false;
  if ((Number(acc.daily_rest_until) || 0) > now) return true;
  const maxDay = Math.max(1, parseInt(state.dailyPacing.max_videos_per_day, 10) || 2);
  return getDailyVideoCount(acc, now) >= maxDay;
}

function dailyRestRemainingSec(acc, now = nowSec()) {
  if (!state.dailyPacing.enabled || !acc) return 0;
  const rem = Math.max(0, Math.floor((Number(acc.daily_rest_until) || 0) - now));
  if (rem > 0) return rem;
  const maxDay = Math.max(1, parseInt(state.dailyPacing.max_videos_per_day, 10) || 2);
  if (getDailyVideoCount(acc, now) >= maxDay) {
    return Math.max(0, Math.floor(startOfNextPacingDaySec(now) - now));
  }
  return 0;
}

function recordDailyVideoSuccess(acc, now = nowSec()) {
  if (!acc) return;
  if (acc.daily_last_video_at && now - Number(acc.daily_last_video_at) < 60) return;
  const today = pacingDayKey(now);
  const prevCnt = acc.daily_day === today ? Math.max(0, parseInt(acc.daily_video_count || 0, 10) || 0) : 0;
  const nextCnt = prevCnt + 1;
  acc.daily_day = today;
  acc.daily_video_count = nextCnt;
  acc.daily_last_video_at = Math.floor(now);
  if (state.dailyPacing.enabled) {
    const gapSec = randomPacingGapSec();
    const maxDay = Math.max(1, parseInt(state.dailyPacing.max_videos_per_day, 10) || 2);
    const nextRest = nextCnt >= maxDay
      ? Math.max(startOfNextPacingDaySec(now), now + gapSec)
      : now + gapSec;
    acc.daily_rest_until = Math.max(Number(acc.daily_rest_until) || 0, Math.floor(nextRest));
  }
}

function qualityRate(aid) {
  const arr = state.outcomes.get(aid);
  const n = arr ? arr.length : 0;
  if (n < QUALITY_MIN_SAMPLES) return { rate: null, n };
  let okCnt = 0;
  for (const x of arr) if (x) okCnt++;
  return { rate: okCnt / n, n };
}

function effectiveLimit(aid, baseLimit, now = nowSec()) {
  const { rate } = qualityRate(aid);
  if (rate === null || rate >= 0.5) return baseLimit;
  // Never freeze healthy accounts to 0 slots during Muse peak congestion; cap to 1 slot and let smart scoring deprioritize.
  return Math.min(baseLimit, 1);
}

function isAccountHealthy(acc, now = nowSec(), skipExhausted = null) {
  if (!acc || acc.enabled === false) return false;
  if (acc.muse_locked) return false;
  if (inCooldown(acc.id, now)) return false;
  if (inDailyRest(acc, now)) return false;
  if (!acc.cookies || !acc.cookies.hatch_vml) return false;
  const useSkip = skipExhausted === null ? state.skipExhausted : Boolean(skipExhausted);
  if (useSkip && accountExhausted(acc)) return false;
  return true;
}

function recordOutcome(aid, ok, now = nowSec()) {
  let arr = state.outcomes.get(aid);
  if (!arr) {
    arr = [];
    state.outcomes.set(aid, arr);
  }
  arr.push(Boolean(ok));
  if (arr.length > QUALITY_WINDOW) arr.shift();
  state.outcomeTs.set(aid, now);
  if (ok) state.lastFailTs.delete(aid);
  else state.lastFailTs.set(aid, now);
}

function recordVmOk(aid, durationS) {
  if (durationS !== undefined && durationS !== null) {
    const d = Number(durationS);
    if (Number.isFinite(d) && d > 0) {
      const clamped = Math.max(5.0, Math.min(d, 360.0));
      const prev = state.latencyEwma.get(aid);
      state.latencyEwma.set(aid, prev === undefined ? clamped : 0.35 * clamped + 0.65 * prev);
    }
  }
  recordOutcome(aid, true);
  state.timeoutStreak.delete(aid);
  state.attachStreak.delete(aid);
  state.stuckStreak.delete(aid);
  const hadCd = state.cooldownUntil.delete(aid);
  const hadQs = state.quotaStreak.delete(aid);
  if (hadCd || hadQs) markDirty(aid);
  state.lastFailTs.delete(aid);
}

function recordQuotaExhausted(aid, isWeekly = false) {
  const n = (state.quotaStreak.get(aid) || 0) + 1;
  state.quotaStreak.set(aid, n);
  const effectiveIdx = isWeekly
    ? QUOTA_COOLDOWN_TIERS.length - 1
    : Math.min(n - 1, QUOTA_COOLDOWN_TIERS.length - 1);
  const sec = isWeekly
    ? Math.max(QUOTA_COOLDOWN_TIERS[effectiveIdx], 24 * 3600)
    : QUOTA_COOLDOWN_TIERS[effectiveIdx];
  const until = nowSec() + sec;
  state.cooldownUntil.set(aid, Math.max(state.cooldownUntil.get(aid) || 0, until));
  markDirty(aid);
  return sec;
}

function recordVmStuck(aid) {
  const n = (state.stuckStreak.get(aid) || 0) + 1;
  state.stuckStreak.set(aid, n);
  if (n >= STUCK_COOLDOWN_AFTER) {
    state.cooldownUntil.set(aid, Math.max(state.cooldownUntil.get(aid) || 0, nowSec() + STUCK_COOLDOWN_SECONDS));
    markDirty(aid);
  }
}

function recordTimeout(aid) {
  const n = (state.timeoutStreak.get(aid) || 0) + 1;
  state.timeoutStreak.set(aid, n);
  if (n >= 3) {
    const acc = state.accounts.get(aid);
    const neverOk = !acc || !acc.success_count;
    const dryOver24h = !acc || !acc.last_success_at || (nowSec() - acc.last_success_at >= 24 * 3600);
    const sec = (neverOk || dryOver24h) ? 4 * 3600 : 3600;
    state.cooldownUntil.set(aid, Math.max(state.cooldownUntil.get(aid) || 0, nowSec() + sec));
    markDirty(aid);
  }
}

function purgeRuntime(aid) {
  state.cooldownUntil.delete(aid);
  state.quotaStreak.delete(aid);
  state.stuckStreak.delete(aid);
  state.timeoutStreak.delete(aid);
  state.attachStreak.delete(aid);
  state.outcomes.delete(aid);
  state.outcomeTs.delete(aid);
  state.lastFailTs.delete(aid);
  state.lastAcquireTs.delete(aid);
  state.latencyEwma.delete(aid);
}

function registerClientActivity(clientId, ip, taskType = '') {
  const safeCid = sanitizeClientId(clientId);
  if (!safeCid) return;
  const safeIp = String(ip || '').trim().replace(/[^0-9a-fA-F:.,-]/g, '').slice(0, 64);
  const now = nowSec();
  const isTs = isTailscaleIp(safeIp);
  let c = state.clients.get(safeCid);
  if (!c) {
    c = {
      client_id: safeCid,
      ip: safeIp,
      first_seen: now,
      last_seen: now,
      total_leases: 0,
      success_count: 0,
      error_count: 0,
      last_task_type: taskType,
      is_tailscale: isTs,
    };
    state.clients.set(safeCid, c);
  } else {
    c.last_seen = now;
    if (safeIp) c.ip = safeIp;
    c.is_tailscale = isTs;
    if (taskType) c.last_task_type = taskType;
  }
}

function compareCandidates(itemA, itemB, now) {
  const a = itemA.acc;
  const b = itemB.acc;
  const sa = itemA.slots;
  const sb = itemB.slots;
  const okA = a.ok === false ? 1 : 0;
  const okB = b.ok === false ? 1 : 0;

  if (state.dispatchMode === 'smart') {
    if (okA !== okB) return okA - okB;
    const rfA = now - (state.lastFailTs.get(a.id) || 0) < 120 ? 1 : 0;
    const rfB = now - (state.lastFailTs.get(b.id) || 0) < 120 ? 1 : 0;
    if (rfA !== rfB) return rfA - rfB;
    const scoreOf = (acc, slots) => {
      const arr = state.outcomes.get(acc.id);
      let okCnt = 0;
      if (arr) for (const x of arr) if (x) okCnt++;
      const effRate = arr && arr.length ? (okCnt + 2.25) / (arr.length + 3.0) : 0.75;
      const lat = state.latencyEwma.get(acc.id) ?? 75.0;
      const speedBonus = 60.0 / Math.max(20.0, Math.min(lat, 240.0));
      const lu = acc.last_used || 0;
      const idleMin = lu ? Math.max(0, (now - lu) / 60.0) : 120.0;
      const fairnessBonus = Math.min(1.5, idleMin / 40.0);
      const tok = parseTokenCount(acc.quota && acc.quota.extra_left);
      const tokenBonus = tok !== null && tok >= 200e6 ? 0.4 : (tok !== null && tok < 50e6 ? -0.25 : 0.0);
      return 4.0 * effRate + 1.8 * speedBonus + fairnessBonus + tokenBonus - 0.9 * slots;
    };
    const scA = Math.round(scoreOf(a, sa) * 10000);
    const scB = Math.round(scoreOf(b, sb) * 10000);
    if (scA !== scB) return scB - scA;
    return (a.last_used || 0) - (b.last_used || 0);
  }

  if (state.dispatchMode === 'concentrate') {
    if (okA !== okB) return okA - okB;
    const rfA = now - (state.lastFailTs.get(a.id) || 0) < 180 ? 1 : 0;
    const rfB = now - (state.lastFailTs.get(b.id) || 0) < 180 ? 1 : 0;
    if (rfA !== rfB) return rfA - rfB;
    if (sa !== sb) return sb - sa;
    if ((a.last_used || 0) !== (b.last_used || 0)) return (b.last_used || 0) - (a.last_used || 0);
    return (b.use_count || 0) - (a.use_count || 0);
  }

  // Default: 'even'
  if (sa !== sb) return sa - sb;
  if (okA !== okB) return okA - okB;
  if ((a.last_used || 0) !== (b.last_used || 0)) return (a.last_used || 0) - (b.last_used || 0);
  return (a.use_count || 0) - (b.use_count || 0);
}

function applyAccountFeedback(aid, clientId, fb) {
  if (!aid || !fb) return;
  const acc = state.accounts.get(aid);
  if (!acc) return;

  const prefix = clientId ? `[${clientId}] ` : '';
  const status = String(fb.status || '').trim().toLowerCase();
  const errMsg = String(fb.error_message || fb.note || '').trim();
  const errLow = errMsg.toLowerCase();

  const isIp429 = errMsg.includes('HTTP 429') || errMsg.includes('-> 429') || errMsg.includes('Giới hạn tần suất IP');

  if (fb.quota && typeof fb.quota === 'object') {
    acc.quota = fb.quota;
    markDirty(aid);
  } else if (errMsg.includes('hết sạch 100% Token') || errMsg.includes('0 tokens left')) {
    const qCur = Object.assign({}, acc.quota || {});
    if ((parseTokenCount(qCur.extra_left) || 0) <= 0) {
      const nextWeek = new Date(Date.now() + 7 * 86400 * 1000);
      const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      Object.assign(qCur, {
        plan: qCur.plan || 'Free plan',
        weekly_used_pct: 100,
        extra_used_pct: 100,
        extra_left: '0 tokens left',
        extra_expires: qCur.extra_expires || 'never',
        weekly_reset: `${months[nextWeek.getMonth()]} ${String(nextWeek.getDate()).padStart(2, '0')}`,
        found: true,
        checked_at: nowInt(),
      });
      acc.quota = qCur;
      markDirty(aid);
    }
  }

  if (fb.proxy) {
    acc.proxy = fb.proxy;
    if (fb.proxy_ip !== undefined) acc.proxy_ip = fb.proxy_ip;
    if (fb.proxy_status !== undefined) acc.proxy_status = fb.proxy_status;
    markDirty(aid);
  }

  const netNeedles = [
    'sslerror', 'ssl_error_syscall', 'connection closed abruptly', 'proxyerror',
    'curl: (35)', 'curl: (56)', 'curl: (28)', 'curl: (7)', 'curl: (52)',
    'readtimeout', 'connecttimeout', 'đứt kết nối ws',
  ];
  const isNetworkFb = Boolean(fb.network_error) || netNeedles.some((k) => errLow.includes(k));

  const errNorm = errMsg.replace(/[*_`]+/g, '');
  const errNormLow = errNorm.toLowerCase();
  const isTextOnlyFb = errNormLow.includes('chỉ phản hồi văn bản') || errNormLow.includes('chỉ trả văn bản');
  const isTimeoutFb = Boolean(fb.timeout_fail) || errNormLow.includes('hết thời gian chờ');
  const isWeeklyQuotaText =
    /(?:7\s*(?:ngày|days?|day|araw|天)|7-day|hàng\s*tuần|theo\s*tuần|weekly|每周|本周)/i.test(errNorm) &&
    /(?:giới\s*hạn|hạn\s*mức|hạn\s*ngạch|limit|quota|usage|chặn|hết|đạt|chạm|cạn|queued|hàng\s*(?:chờ|đợi)|100%)/i.test(errNorm);
  const isQueuedLimitText =
    /(?:dung\s*lượng\s*tạo\s*video[^\n]{0,30}cạn|(?:vào|trong|cuối)\s*hàng\s*(?:chờ|đợi)[^\n]{0,60}(?:vị\s*trí|mục|chưa\s*tạo|giới\s*hạn|hạn\s*mức|7\s*ngày|tuần)|(?:pending|missing|retry)\s+queue|saved\s+and\s+queued|queued\s+(?:as\s+)?#\d+)/i.test(errNorm);
  const isQuotaFb =
    Boolean(fb.quota_exhausted) ||
    status === 'quota_exhausted' ||
    isWeeklyQuotaText ||
    isQueuedLimitText ||
    (!isIp429 && ['hết hạn ngạch', 'hết hạn mức', 'video_daily_budget', 'daily_budget', 'giới hạn tạo video', 'giới hạn video'].some((k) => errNormLow.includes(k)));

  if (fb.vm_ok) {
    acc.ok = true;
    acc.last_keepalive = nowInt();
    acc.checked_at = nowInt();
    acc.expires_at = accountExpiry(acc.cookies_exp, acc.expiry_anchor || acc.created_at);
    acc.note = errMsg.includes('Noise OK') ? `${prefix}${errMsg}`.slice(0, 300) : 'Phiên hợp lệ · Sẵn sàng';
    recordVmOk(aid, fb.duration_s);
    markDirty(aid);
  } else if (!isIp429 && !isNetworkFb && !isQuotaFb && fb.outcome_ok !== undefined && fb.outcome_ok !== null) {
    // Feed smart dispatch scoring (effectiveLimit never freezes to 0 slots)
    recordOutcome(aid, Boolean(fb.outcome_ok));
  }

  if (fb.vm_stuck) recordVmStuck(aid);
  if (fb.attach_fail) state.attachStreak.set(aid, (state.attachStreak.get(aid) || 0) + 1);
  if (fb.timeout_fail) recordTimeout(aid);

  const isWeeklyFb = Boolean(fb.weekly_quota_exhausted) || isWeeklyQuotaText;
  if (isQuotaFb) {
    recordQuotaExhausted(aid, isWeeklyFb);
  } else if (fb.cooldown_seconds) {
    let cd = Number(fb.cooldown_seconds);
    if (Number.isFinite(cd) && cd > 0) {
      const dryOver24h = !acc.last_success_at || (nowSec() - acc.last_success_at >= 24 * 3600);
      if (isTextOnlyFb && dryOver24h && cd < 4 * 3600) cd = 4 * 3600;
      state.cooldownUntil.set(aid, Math.max(state.cooldownUntil.get(aid) || 0, nowSec() + cd));
      markDirty(aid);
    }
  }

  if (fb.muse_locked !== undefined && fb.muse_locked !== null) {
    acc.muse_locked = Boolean(fb.muse_locked);
    if (errMsg) acc.note = `${prefix}${errMsg}`.slice(0, 300);
    if (!acc.muse_locked) acc.ok = null;
    markDirty(aid);
  }

  if (!isIp429 && fb.ok !== undefined && fb.ok !== null) {
    acc.ok = Boolean(fb.ok);
    if (errMsg) acc.note = `${prefix}${errMsg}`.slice(0, 300);
    acc.checked_at = nowInt();
    markDirty(aid);
  } else if (status === 'quota_exhausted') {
    acc.ok = true;
    acc.note = `${prefix}Hết hạn ngạch: ${errMsg.slice(0, 120)}`.slice(0, 300);
    acc.checked_at = nowInt();
    markDirty(aid);
  } else if (status === 'cookie_expired') {
    acc.ok = false;
    acc.muse_locked = true;
    acc.note = `${prefix}Hết hạn cookie: ${errMsg.slice(0, 120)}`.slice(0, 300);
    acc.checked_at = nowInt();
    markDirty(aid);
  } else if (!isIp429 && status === 'error' && errMsg) {
    acc.ok = true;
    acc.note = `${prefix}${errMsg.slice(0, 150)}`.slice(0, 300);
    acc.checked_at = nowInt();
    markDirty(aid);
  }

  if (fb.video_success) {
    let shouldCount = true;
    if (!fb._counted_from_release && clientId) {
      const now = nowSec();
      const key = `${clientId}::${aid}`;
      const list = (state.releaseCountedOk.get(key) || []).filter((t) => now - t <= 180);
      if (list.length > 0) {
        list.shift();
        shouldCount = false;
      }
      if (list.length > 0) state.releaseCountedOk.set(key, list);
      else state.releaseCountedOk.delete(key);
    }
    if (shouldCount) {
      const okNow = nowSec();
      acc.success_count = (acc.success_count || 0) + 1;
      acc.last_success_at = Math.floor(okNow);
      recordDailyVideoSuccess(acc, okNow);
      state.quotaStreak.delete(aid);
      markDirty(aid);
    }
  }
}

function addOrUpdateAccount({ label = '', cookies = {}, cookies_exp = {}, enabled = true }) {
  const cleanLabel = String(label || '').trim();
  const exp = {};
  for (const [k, v] of Object.entries(cookies_exp || {})) {
    if (isPos(v)) exp[k] = Math.floor(Number(v));
  }
  const now = nowInt();
  const initEnabled = Boolean(enabled);

  const existingId = cleanLabel ? state.labelIndex.get(cleanLabel.toLowerCase()) : null;
  if (existingId && state.accounts.has(existingId)) {
    const target = state.accounts.get(existingId);
    target.cookies = cookies;
    target.cookies_exp = exp;
    target.expires_at = accountExpiry(exp, now);
    target.expiry_anchor = null;
    target.enabled = initEnabled;
    target.muse_locked = !cookies.hatch_vml;
    target.ok = cookies.hatch_vml ? null : false;
    target.note = !cookies.hatch_vml
      ? 'Thiếu cookie máy ảo (hatch_vml)'
      : initEnabled
        ? 'Đã cập nhật cookie (ghi đè)'
        : 'Mới nhập (ghi đè) — đang TẮT, bấm Bật để giao việc';
    target.synced_at = now;
    purgeRuntime(target.id);
    markDirty(target.id);
    return target;
  }

  const aid = crypto.randomBytes(6).toString('hex');
  const acc = {
    id: aid,
    label: cleanLabel || aid,
    cookies,
    cookies_exp: exp,
    expires_at: accountExpiry(exp, now),
    expiry_anchor: null,
    enabled: initEnabled,
    created_at: now,
    last_used: null,
    last_keepalive: null,
    use_count: 0,
    success_count: 0,
    success_since_use: 0,
    last_success_at: null,
    ok: cookies.hatch_vml ? null : false,
    note: !cookies.hatch_vml
      ? 'Thiếu cookie máy ảo (hatch_vml)'
      : initEnabled
        ? ''
        : 'Mới nhập — đang TẮT, bấm Bật để giao việc',
    synced_at: now,
    proxy: null,
    proxy_ip: null,
    proxy_status: null,
    proxy_error: null,
    proxy_assigned_at: null,
    checked_at: null,
    muse_locked: !cookies.hatch_vml,
    quota: null,
    daily_day: null,
    daily_video_count: 0,
    daily_rest_until: null,
    daily_last_video_at: null,
  };
  state.accounts.set(aid, acc);
  state.labelIndex.set(acc.label.toLowerCase(), aid);
  markDirty(aid);
  return acc;
}

const TEMPMAIL_PLUS_DOMAINS = [
  '@merepost.com', '@mailto.plus', '@fexpost.com', '@fexbox.org',
  '@mailbox.in.ua', '@rover.info', '@fextemp.com', '@any.pink',
];

function isCookieExpiredLock(acc) {
  if (!acc || !acc.muse_locked) return false;
  const note = String(acc.note || '').toLowerCase();
  if (/(muse is disconnected|muse ngắt kết nối|tk chết|disabled|suspended|banned|gửi ticket)/.test(note)) {
    return false;
  }
  if (/(cookie hết hạn|hết hạn cookie|http 401|thiếu cookie máy ảo|hatch_vml|lấy lại cookie|lấy cookie mới|phiên tk hết hạn|relogin|đăng nhập lại)/.test(note)) {
    return true;
  }
  const ck = acc.cookies || {};
  return !ck.hatch_vml;
}

function isUnreachableOtpDomain(label) {
  const low = String(label || '').trim().toLowerCase();
  if (!low || UNREACHABLE_OTP_DOMAINS.length === 0) return false;
  return UNREACHABLE_OTP_DOMAINS.some((d) => low.endsWith(d));
}

function isRefreshableExpired401(acc) {
  return Boolean(isCookieExpiredLock(acc) && !isUnreachableOtpDomain(acc.label));
}

function isDeadLock(acc) {
  return Boolean(acc && acc.muse_locked && !isCookieExpiredLock(acc));
}

function getPoolSummary() {
  const now = nowSec();
  cleanupExpiredLeases(now);
  const all = Array.from(state.accounts.values());
  const total = all.length;
  const todayKey = pacingDayKey(now);
  const createdTodayCount = all.filter(
    (a) => Number(a.created_at || 0) > 0 && pacingDayKey(Number(a.created_at)) === todayKey
  ).length;

  const liveVml = all.filter(
    (a) => a.enabled !== false && a.cookies && a.cookies.hatch_vml && !a.muse_locked && !inCooldown(a.id, now) && !inDailyRest(a, now)
  );
  const allExhausted = liveVml.length > 0 && liveVml.every((a) => accountExhausted(a));
  const skipEx = allExhausted ? false : state.skipExhausted;

  const aliveAccs = all.filter((a) => isAccountHealthy(a, now, skipEx));
  const alive = aliveAccs.length;
  const locked = all.filter((a) => a.muse_locked).length;
  const cookieExpiredCount = all.filter((a) => isCookieExpiredLock(a)).length;
  const deadCount = all.filter((a) => isDeadLock(a)).length;
  const exhausted = all.filter((a) => accountExhausted(a)).length;
  const maxDayLimit = Math.max(1, parseInt(state.dailyPacing.max_videos_per_day, 10) || 2);
  const dailyRestCount = all.filter((a) => a.enabled !== false && !a.muse_locked && !inCooldown(a.id, now) && inDailyRest(a, now)).length;
  const dailyDoneTodayCount = all.filter((a) => a.enabled !== false && !a.muse_locked && getDailyVideoCount(a, now) >= maxDayLimit).length;
  const cooldownCount = all.filter((a) => a.enabled !== false && !a.muse_locked && (inCooldown(a.id, now) || inDailyRest(a, now))).length;
  const disabledCount = all.filter((a) => a.enabled === false).length;

  const maxPerAcc = state.maxJobsPerAccount || 1;
  let totalSlots = 0;
  let lowQualityCount = 0;
  for (const a of aliveAccs) {
    const lim = effectiveLimit(a.id, maxPerAcc, now);
    if (lim <= 0) lowQualityCount++;
    totalSlots += lim;
  }

  let remoteUsedSlots = 0;
  const leasesList = [];
  for (const leases of state.activeLeases.values()) {
    remoteUsedSlots += leases.length;
    for (const l of leases) {
      leasesList.push({
        lease_id: l.lease_id,
        account_id: l.account_id,
        account_label: l.account_label,
        slot_number: l.slot_number,
        slot_label: `Slot ${l.slot_number}/${maxPerAcc}`,
        client_id: l.client_id,
        client_ip: l.client_ip,
        task_type: l.task_type,
        leased_at: l.leased_at,
        expires_at: l.expires_at,
        remaining_sec: Math.max(0, Math.floor(l.expires_at - now)),
        heartbeat_count: l.heartbeat_count,
      });
    }
  }

  const availableSlots = Math.max(0, totalSlots - remoteUsedSlots);
  const clientsDict = {};
  for (const [cid, c] of state.clients.entries()) {
    clientsDict[cid] = {
      ip: c.ip,
      is_tailscale: c.is_tailscale,
      first_seen: c.first_seen,
      last_seen: c.last_seen,
      active_seconds_ago: Math.max(0, Math.floor(now - c.last_seen)),
      total_leases: c.total_leases,
      success_count: c.success_count,
      error_count: c.error_count,
      last_task: c.last_task_type,
    };
  }

  return {
    server_time: now,
    uptime_sec: Math.floor(now - state.startTime),
    host_node: 'samsung-master',
    tailscale_ip: PUBLIC_BASE,
    hub_mode: 'server',
    effective_role: 'server',
    total_accounts: total,
    created_today_accounts: createdTodayCount,
    alive_accounts: alive,
    locked_accounts: locked,
    cookie_expired_accounts: cookieExpiredCount,
    dead_accounts: deadCount,
    exhausted_accounts: exhausted,
    cooldown_accounts: cooldownCount,
    daily_rest_accounts: dailyRestCount,
    daily_done_today_accounts: dailyDoneTodayCount,
    daily_pacing: Object.assign({}, state.dailyPacing, { day_key: pacingDayKey(now) }),
    disabled_accounts: disabledCount,
    low_quality_accounts: lowQualityCount,
    max_slots_per_account: maxPerAcc,
    account_dispatch_mode: state.dispatchMode,
    skip_exhausted: state.skipExhausted,
    total_slots: totalSlots,
    used_slots: remoteUsedSlots,
    remote_used_slots: remoteUsedSlots,
    local_used_slots: 0,
    available_slots: availableSlots,
    active_leases_count: remoteUsedSlots,
    available_for_lease: availableSlots,
    active_leases: leasesList,
    connected_clients: clientsDict,
    hub_proxy_enabled: state.proxyPoolEnabled,
    hub_proxy_count: state.proxyPool.length,
    hub_proxy_updated_at: state.proxyPoolUpdatedAt,
  };
}

// ==================== MACHINE SPEEDS CACHE (FOR iOS WIDGET) ====================
const speedCache = { ts: 0, data: null, pending: null };
async function getMachineSpeeds() {
  const now = nowSec();
  if (speedCache.data && now - speedCache.ts < 20) return speedCache.data;
  if (speedCache.pending) return speedCache.pending;
  speedCache.pending = (async () => {
    try {
      const r = await shopeePool.query(`
        SELECT claimed_by,
               COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '3 minutes')  AS c3,
               COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '5 minutes')  AS c5,
               COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '10 minutes') AS c10,
               COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '60 minutes') AS c60,
               COUNT(*) FILTER (
                   WHERE video_updated_at >= (
                       DATE_TRUNC('day', NOW() AT TIME ZONE 'Asia/Ho_Chi_Minh')
                       AT TIME ZONE 'Asia/Ho_Chi_Minh'
                   )
               ) AS c_today,
               ROUND(EXTRACT(EPOCH FROM (NOW() - MAX(video_updated_at)))::numeric, 0) AS sec_ago
        FROM shopee_products
        WHERE video_status = 'completed'
          AND video_updated_at >= LEAST(
              DATE_TRUNC('day', NOW() AT TIME ZONE 'Asia/Ho_Chi_Minh') AT TIME ZONE 'Asia/Ho_Chi_Minh',
              NOW() - INTERVAL '60 minutes'
          )
          AND claimed_by IS NOT NULL
        GROUP BY claimed_by
        ORDER BY c10 DESC, c_today DESC
      `);
      let totalToday = 0;
      const rows = r.rows.map((row) => {
        const ct = parseInt(row.c_today, 10) || 0;
        totalToday += ct;
        return {
          claimed_by: String(row.claimed_by || ''),
          c3: parseInt(row.c3, 10) || 0,
          c5: parseInt(row.c5, 10) || 0,
          c10: parseInt(row.c10, 10) || 0,
          c60: parseInt(row.c60, 10) || 0,
          c_today: ct,
          sec_ago: row.sec_ago !== null && row.sec_ago !== undefined ? parseInt(row.sec_ago, 10) : null,
        };
      });
      const payload = {
        success: true,
        has_today: true,
        total_today: totalToday,
        source: 'pg',
        cached_at: nowInt(),
        rows,
      };
      speedCache.ts = nowSec();
      speedCache.data = payload;
      return payload;
    } finally {
      speedCache.pending = null;
    }
  })();
  return speedCache.pending;
}

// ==================== EXPRESS APP & SECURITY MIDDLEWARE ====================
const app = express();
app.disable('x-powered-by');

// Strict security headers on every response (no XSS inline script execution, no framing, no sniffing)
app.use((req, res, next) => {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('X-Frame-Options', 'DENY');
  res.setHeader('Referrer-Policy', 'no-referrer');
  res.setHeader('Permissions-Policy', 'geolocation=(), microphone=(), camera=()');
  res.setHeader('Cross-Origin-Opener-Policy', 'same-origin');
  res.setHeader('Cross-Origin-Resource-Policy', 'same-origin');
  if (isHttpsReq(req)) {
    res.setHeader('Strict-Transport-Security', 'max-age=31536000; includeSubDomains');
  }
  if (req.path === '/' || req.path === '/admin' || req.path.startsWith('/api/') || req.path.startsWith('/admin/')) {
    res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, private');
    res.setHeader('Pragma', 'no-cache');
  }
  next();
});

// Tight CORS: allow same-origin + explicit local/muse extension origins only (no wildcard '*')
const ALLOWED_CORS_ORIGINS = new Set([
  PUBLIC_BASE,
  `http://127.0.0.1:${PORT}`,
  `http://localhost:${PORT}`,
  `http://192.168.1.81:${PORT}`,
  'https://muse.ai',
]);
app.use(cors({
  origin(origin, cb) {
    if (!origin) return cb(null, true); // non-browser / curl / Python workers
    if (ALLOWED_CORS_ORIGINS.has(origin) || origin.startsWith('chrome-extension://')) {
      return cb(null, true);
    }
    return cb(null, false);
  },
  credentials: true,
  methods: ['GET', 'POST', 'PATCH', 'DELETE', 'OPTIONS'],
  allowedHeaders: ['Content-Type', 'Authorization', 'X-Hub-Key', 'X-API-Key', 'X-Client-Id', 'X-Requested-With'],
}));
app.use(express.json({ limit: '50mb' }));

function extractKey(req) {
  // Query-string `?key=` intentionally DISABLED to prevent key leaks in browser history, Referer & Cloudflare logs.
  const xHub = String(req.headers['x-hub-key'] || '').trim();
  if (xHub) return xHub;
  const xApi = String(req.headers['x-api-key'] || '').trim();
  if (xApi) return xApi;
  const auth = String(req.headers.authorization || '').trim();
  if (auth.toLowerCase().startsWith('bearer ')) return auth.slice(7).trim();
  return '';
}

function checkCookieCsrf(req) {
  const m = String(req.method || 'GET').toUpperCase();
  if (m === 'GET' || m === 'HEAD' || m === 'OPTIONS') return true;
  if (String(req.headers['x-requested-with'] || '').trim().toLowerCase() === 'fetch') return true;
  const origin = String(req.headers.origin || '').trim();
  const host = String(req.headers.host || '').trim();
  if (origin && host) {
    try {
      const u = new URL(origin);
      if (u.host.toLowerCase() === host.toLowerCase()) return true;
    } catch (_) {}
  }
  return false;
}

function resolveAuthRole(req) {
  const strictDev = Boolean(state.deviceAccess && state.deviceAccess.enabled);
  const cand = extractKey(req);
  if (cand) {
    if (timingSafeEquals(cand, ADMIN_KEY)) return { role: 'admin', via: 'key' };
    if (timingSafeEquals(cand, HUB_API_KEY)) return { role: 'worker', via: 'key' };
    if (READONLY_KEY && timingSafeEquals(cand, READONLY_KEY)) return { role: 'readonly', via: 'key' };
    if (timingSafeEquals(cand, SHOPEE_API_KEY)) return { role: 'speed', via: 'key' };
    return { role: null, invalidKey: true, deviceDenied: strictDev };
  }
  if (strictDev) {
    const lan = getDirectLanPeerInfo(req);
    if (lan) {
      if (!checkCookieCsrf(req)) return { role: null, csrfFailed: true };
      return { role: 'admin', via: 'mac', mac: lan.mac, deviceLabel: lan.label };
    }
    const devHit = getTrustedDeviceFromReq(req);
    if (devHit) {
      if (!checkCookieCsrf(req)) return { role: null, csrfFailed: true };
      return { role: 'admin', via: 'device', deviceId: devHit.device.id, deviceLabel: devHit.device.label, rawDeviceToken: devHit.rawToken };
    }
    // In strict mode, legacy browser session cookies are rejected on untrusted devices.
    if (!state.deviceAccess.strict_disable_password_login) {
      const sess = getSessionFromReq(req);
      if (sess && sess.r) {
        if (!checkCookieCsrf(req)) return { role: null, csrfFailed: true };
        return { role: sess.r, via: 'cookie' };
      }
    }
    return { role: null, deviceDenied: true };
  }
  const sess = getSessionFromReq(req);
  if (sess && sess.r) {
    if (!checkCookieCsrf(req)) return { role: null, csrfFailed: true };
    return { role: sess.r, via: 'cookie' };
  }
  return { role: null };
}

function requireRole(allowedRoles) {
  const allowSet = new Set(allowedRoles);
  return function authMiddleware(req, res, next) {
    const ip = getRealClientIp(req);
    if (!checkAuthRateLimit(ip)) {
      return res.status(429).json({ detail: 'Quá nhiều lần xác thực thất bại. Vui lòng thử lại sau 15 phút.' });
    }
    const auth = resolveAuthRole(req);
    if (auth.csrfFailed) {
      return res.status(403).json({ detail: 'Yêu cầu không hợp lệ (CSRF header missing)' });
    }
    if (auth.role && allowSet.has(auth.role)) {
      req.authRole = auth.role;
      return next();
    }
    if (auth.role && !allowSet.has(auth.role)) {
      return res.status(403).json({
        detail: `Quyền '${auth.role}' không đủ truy cập chức năng quản trị này. Vui lòng dùng Admin Key.`,
      });
    }
    if (auth.invalidKey) recordAuthFailure(ip);
    if (auth.deviceDenied && !auth.invalidKey) {
      return res.status(403).json({
        detail: 'Truy cập bị từ chối: thiết bị không nằm trong danh sách được cấp phép.',
      });
    }
    return res.status(401).json({
      detail: 'Chưa xác thực hoặc khóa không hợp lệ.',
    });
  };
}

// 4-Tier RBAC:
// - adminAuth   : Admin Key or HttpOnly admin session cookie (Fleet Control, Export, Accounts CRUD, Proxies write, Auto-Heal)
// - monitorAuth : Admin or Readonly key/session (Read-only Fleet Nodes & Status monitoring)
// - hubAuth     : Worker Key or Admin (Runtime lease/heartbeat/release/report/checkin/ack + refresher read/push)
// - speedAuth   : Speed Widget / Readonly / Worker / Admin (/api/hub/machine-speeds)
const adminAuth = requireRole(['admin']);
const monitorAuth = requireRole(['admin', 'readonly']);
const hubAuth = requireRole(['admin', 'worker']);
const speedAuth = requireRole(['admin', 'readonly', 'worker', 'speed']);

// ==================== PUBLIC LOGIN GATE & AUTH-GATED ADMIN UI ====================
const HTML_CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src 'self'",
  "object-src 'none'",
  "frame-ancestors 'none'",
  "base-uri 'none'",
  "form-action 'self'",
].join('; ');

app.get('/health', (req, res) => {
  const directLocal = isLocalProxySocket(req) && !isProxiedRequest(req);
  const auth = resolveAuthRole(req);
  if (!directLocal && !auth.role) {
    return res.json({ status: 'ok' });
  }
  return res.json({
    status: 'ok',
    service: 'museai-hub',
    host: 'samsung-master',
    accounts: state.accounts.size,
    active_leases: state.leaseLookup.size,
    uptime_sec: Math.floor(nowSec() - state.startTime),
  });
});

app.post('/api/auth/login', (req, res) => {
  const ip = getRealClientIp(req);
  if (!checkAuthRateLimit(ip)) {
    return res.status(429).json({ ok: false, detail: 'Quá nhiều lần đăng nhập sai. Vui lòng thử lại sau 15 phút.' });
  }
  if (state.deviceAccess.enabled && state.deviceAccess.strict_disable_password_login) {
    const trusted = Boolean(getDirectLanPeerInfo(req) || getTrustedDeviceFromReq(req));
    if (!trusted) {
      recordAuthFailure(ip);
      return res.status(403).json({ ok: false, detail: 'Truy cập bị từ chối: thiết bị không được phép.' });
    }
    return res.json({ ok: true, role: 'admin' });
  }
  const key = String((req.body || {}).key || '').trim();
  if (!key) {
    return res.status(400).json({ ok: false, detail: 'Vui lòng nhập khóa truy cập.' });
  }
  let role = null;
  if (timingSafeEquals(key, ADMIN_KEY)) role = 'admin';
  else if (READONLY_KEY && timingSafeEquals(key, READONLY_KEY)) role = 'readonly';
  if (!role) {
    recordAuthFailure(ip);
    return res.status(401).json({ ok: false, detail: 'Khóa quản trị không đúng.' });
  }
  clearAuthFailures(ip);
  const token = signSessionToken(role, SESSION_TTL_SEC);
  setSessionCookie(req, res, token, SESSION_TTL_SEC);
  return res.json({ ok: true, role });
});

app.post('/api/auth/logout', (req, res) => {
  if (getSessionFromReq(req) && !checkCookieCsrf(req)) {
    return res.status(403).json({ ok: false, detail: 'CSRF check failed' });
  }
  clearSessionCookie(req, res);
  return res.json({ ok: true });
});

app.get('/api/auth/session', (req, res) => {
  const auth = resolveAuthRole(req);
  if (!auth.role) {
    return res.status(auth.deviceDenied ? 403 : 401).json({ ok: false, authenticated: false });
  }
  return res.json({
    ok: true,
    authenticated: true,
    role: auth.role,
    via: auth.via || '',
    device_label: auth.deviceLabel || '',
  });
});

// One-time device enrollment flow (GET renders confirm button so link-preview bots never consume the token)
app.get('/pair/:token', (req, res) => {
  res.setHeader('Content-Security-Policy', HTML_CSP);
  res.setHeader('X-Robots-Tag', 'noindex, nofollow');
  res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, private');
  res.setHeader('Referrer-Policy', 'same-origin');
  const ip = getRealClientIp(req);
  if (!checkAuthRateLimit(ip)) return res.status(429).type('html').send(renderDeniedHtml());
  const tok = String(req.params.token || '').trim();
  if (!/^[A-Za-z0-9_-]{20,128}$/.test(tok)) {
    recordAuthFailure(ip);
    console.log(`[Pair] GET denied (bad_format) ip=${ip}`);
    return res.status(403).type('html').send(renderDeniedHtml());
  }
  const hash = sha256Hex(tok);
  const now = nowInt();
  const entry = (state.deviceAccess.enroll_tokens || []).find(
    (t) => t && timingSafeEquals(t.token_hash, hash) && (t.expires_at || 0) > now && (t.uses || 0) < (t.max_uses || 1)
  );
  if (!entry) {
    recordAuthFailure(ip);
    console.log(`[Pair] GET denied (not_found_or_expired) ip=${ip}`);
    return res.status(403).type('html').send(renderDeniedHtml());
  }
  console.log(`[Pair] GET ok label=${entry.label} ip=${ip} host=${req.headers.host || ''}`);
  const safeLbl = escapeHtml(entry.label || 'Thiết bị mới');
  const safeTok = escapeHtml(tok);
  return res.status(200).type('html').send(
    `<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>Kích hoạt thiết bị</title><style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b1120;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif;padding:20px}.box{max-width:400px;width:100%;background:#131c31;border:1px solid #24324c;border-radius:14px;padding:24px;text-align:center}h1{margin:0 0 8px;font-size:19px}p{margin:0 0 18px;color:#94a3b8;font-size:13.5px;line-height:1.5}button{width:100%;background:#16a34a;color:#fff;border:0;border-radius:9px;padding:12px 16px;font-size:15px;font-weight:700;cursor:pointer}</style></head><body><div class="box"><h1>Kích hoạt thiết bị tin cậy</h1><p>Thiết bị: <b>${safeLbl}</b><br>Link chỉ dùng 1 lần duy nhất. Bấm nút bên dưới trên chính trình duyệt bạn muốn xem Hub.</p><form method="POST" action="/pair/${safeTok}"><button type="submit">Kích hoạt thiết bị này</button></form></div></body></html>`
  );
});

app.post('/pair/:token', async (req, res) => {
  res.setHeader('Content-Security-Policy', HTML_CSP);
  res.setHeader('X-Robots-Tag', 'noindex, nofollow');
  res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, private');
  res.setHeader('Referrer-Policy', 'same-origin');
  const ip = getRealClientIp(req);
  if (!checkAuthRateLimit(ip)) return res.status(429).type('html').send(renderDeniedHtml());
  const origin = String(req.headers.origin || '').trim();
  const host = String(req.headers.host || '').trim();
  const sfs = String(req.headers['sec-fetch-site'] || '').trim().toLowerCase();
  if (sfs === 'cross-site') {
    console.log(`[Pair] POST denied (cross_site) ip=${ip} origin=${origin} host=${host}`);
    return res.status(403).type('html').send(renderDeniedHtml());
  }
  if (origin && origin.toLowerCase() !== 'null' && host) {
    try {
      const originHost = new URL(origin).host.toLowerCase();
      if (originHost !== host.toLowerCase()) {
        console.log(`[Pair] POST denied (origin_mismatch) ip=${ip} origin=${origin} host=${host}`);
        return res.status(403).type('html').send(renderDeniedHtml());
      }
    } catch (_) {
      console.log(`[Pair] POST denied (origin_parse) ip=${ip} origin=${origin} host=${host}`);
      return res.status(403).type('html').send(renderDeniedHtml());
    }
  }
  const tok = String(req.params.token || '').trim();
  if (!/^[A-Za-z0-9_-]{20,128}$/.test(tok)) {
    recordAuthFailure(ip);
    console.log(`[Pair] POST denied (bad_format) ip=${ip}`);
    return res.status(403).type('html').send(renderDeniedHtml());
  }
  const hash = sha256Hex(tok);
  const now = nowInt();
  const entry = (state.deviceAccess.enroll_tokens || []).find(
    (t) => t && timingSafeEquals(t.token_hash, hash) && (t.expires_at || 0) > now && (t.uses || 0) < (t.max_uses || 1)
  );
  if (!entry) {
    recordAuthFailure(ip);
    console.log(`[Pair] POST denied (not_found_or_expired) ip=${ip}`);
    return res.status(403).type('html').send(renderDeniedHtml());
  }
  entry.uses = (entry.uses || 0) + 1;
  const rawDeviceToken = crypto.randomBytes(32).toString('base64url');
  const devRec = {
    id: 'dev_' + crypto.randomBytes(6).toString('hex'),
    label: String(entry.label || 'Trusted Device').slice(0, 64),
    token_hash: sha256Hex(rawDeviceToken),
    created_at: now,
    last_seen_at: now,
    last_ip: ip,
    user_agent: String(req.headers['user-agent'] || '').slice(0, 160),
  };
  state.deviceAccess.trusted_devices.push(devRec);
  await saveDeviceAccessPolicy();
  clearAuthFailures(ip);
  setDeviceCookie(req, res, rawDeviceToken, DEVICE_COOKIE_TTL_SEC);
  console.log(`[Pair] POST SUCCESS id=${devRec.id} label=${devRec.label} ip=${ip} origin=${origin || '(none)'}`);
  const safeLbl = escapeHtml(devRec.label);
  return res.status(200).type('html').send(
    `<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><meta http-equiv="refresh" content="1;url=/"><title>Kích hoạt thành công</title><style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b1120;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif;padding:20px}.box{max-width:400px;width:100%;background:#131c31;border:1px solid #166534;border-radius:14px;padding:24px;text-align:center}h1{margin:0 0 8px;font-size:19px;color:#4ade80}p{margin:0 0 18px;color:#94a3b8;font-size:13.5px;line-height:1.5}a{display:block;background:#16a34a;color:#fff;text-decoration:none;border-radius:9px;padding:12px 16px;font-size:15px;font-weight:700}</style></head><body><div class="box"><h1>✅ Đã kích hoạt thành công</h1><p>Thiết bị <b>${safeLbl}</b> đã được lưu vĩnh viễn. Đang chuyển vào Dashboard...</p><a href="/">Mở Dashboard ngay →</a></div></body></html>`
  );
});

app.get('/admin/security/device-access', adminAuth, (_req, res) => {
  const p = state.deviceAccess;
  const now = nowInt();
  return res.json({
    ok: true,
    enabled: Boolean(p.enabled),
    allowed_macs: p.allowed_macs || [],
    mac_labels: p.mac_labels || {},
    blocked_client_ids: p.blocked_client_ids || [],
    allowed_client_ids: p.allowed_client_ids || [],
    allow_local_loopback: Boolean(p.allow_local_loopback),
    strict_disable_password_login: Boolean(p.strict_disable_password_login),
    trusted_devices: (p.trusted_devices || []).map((d) => ({
      id: d.id,
      label: d.label,
      created_at: d.created_at,
      last_seen_at: d.last_seen_at,
      last_ip: d.last_ip || '',
      user_agent: d.user_agent || '',
    })),
    active_enroll_tokens_count: (p.enroll_tokens || []).filter((t) => (t.expires_at || 0) > now && (t.uses || 0) < (t.max_uses || 1)).length,
  });
});

app.post('/admin/security/device-access', adminAuth, async (req, res) => {
  applyDeviceAccessPolicyPatch(req.body || {});
  await saveDeviceAccessPolicy();
  return res.json({
    ok: true,
    enabled: state.deviceAccess.enabled,
    allowed_macs: state.deviceAccess.allowed_macs,
    mac_labels: state.deviceAccess.mac_labels,
    blocked_client_ids: state.deviceAccess.blocked_client_ids,
    allowed_client_ids: state.deviceAccess.allowed_client_ids,
    strict_disable_password_login: state.deviceAccess.strict_disable_password_login,
  });
});

app.post('/admin/security/device-access/pair-token', adminAuth, async (req, res) => {
  const b = req.body || {};
  const label = String(b.label || 'iPhone').trim().slice(0, 64) || 'iPhone';
  const ttlSec = Math.max(60, Math.min(86400, parseInt(b.ttl_sec || '1800', 10) || 1800));
  const maxUses = Math.max(1, Math.min(5, parseInt(b.max_uses || '1', 10) || 1));
  const now = nowInt();
  const rawTok = crypto.randomBytes(24).toString('base64url');
  state.deviceAccess.enroll_tokens.push({
    id: 'enr_' + crypto.randomBytes(4).toString('hex'),
    label,
    token_hash: sha256Hex(rawTok),
    created_at: now,
    expires_at: now + ttlSec,
    max_uses: maxUses,
    uses: 0,
  });
  await saveDeviceAccessPolicy();
  return res.json({
    ok: true,
    label,
    expires_at: now + ttlSec,
    max_uses: maxUses,
    pair_url: `${PUBLIC_BASE}/pair/${rawTok}`,
  });
});

app.post('/admin/security/device-access/revoke', adminAuth, async (req, res) => {
  const b = req.body || {};
  if (b.revoke_all) {
    state.deviceAccess.trusted_devices = [];
    state.deviceAccess.enroll_tokens = [];
  } else if (b.device_id) {
    const did = String(b.device_id).trim();
    state.deviceAccess.trusted_devices = (state.deviceAccess.trusted_devices || []).filter((d) => d.id !== did);
  }
  await saveDeviceAccessPolicy();
  return res.json({ ok: true, trusted_count: state.deviceAccess.trusted_devices.length });
});

const adminHtmlPath = path.join(__dirname, 'public', 'admin.html');
const adminAppJsPath = path.join(__dirname, 'public', 'admin-app.js');
const loginHtmlPath = path.join(__dirname, 'public', 'login.html');
const loginJsPath = path.join(__dirname, 'public', 'login.js');

function servePortalPage(req, res) {
  res.setHeader('Content-Security-Policy', HTML_CSP);
  if (state.deviceAccess.enabled) {
    const auth = resolveAuthRole(req);
    if (auth.role === 'admin' || auth.role === 'readonly') {
      if (auth.via === 'device' && auth.rawDeviceToken) {
        setDeviceCookie(req, res, auth.rawDeviceToken, DEVICE_COOKIE_TTL_SEC);
      }
      if (fs.existsSync(adminHtmlPath)) return res.sendFile(adminHtmlPath);
      return res.status(404).send('Dashboard missing');
    }
    return res.status(403).type('html').send(renderDeniedHtml());
  }
  const sess = getSessionFromReq(req);
  if (sess && (sess.r === 'admin' || sess.r === 'readonly')) {
    if (fs.existsSync(adminHtmlPath)) return res.sendFile(adminHtmlPath);
    return res.status(404).send('Dashboard missing');
  }
  if (fs.existsSync(loginHtmlPath)) return res.sendFile(loginHtmlPath);
  return res.status(401).type('text/plain').send('Authentication required');
}

app.get('/', servePortalPage);
app.get('/admin', servePortalPage);

app.get('/login.js', (_req, res) => {
  res.setHeader('Content-Security-Policy', HTML_CSP);
  if (state.deviceAccess.enabled) return res.status(403).type('text/plain').send('Forbidden');
  if (fs.existsSync(loginJsPath)) return res.type('application/javascript; charset=utf-8').sendFile(loginJsPath);
  return res.status(404).send('missing');
});

app.get('/admin/app.js', monitorAuth, (_req, res) => {
  res.setHeader('Content-Security-Policy', HTML_CSP);
  if (fs.existsSync(adminAppJsPath)) return res.type('application/javascript; charset=utf-8').sendFile(adminAppJsPath);
  return res.status(404).send('missing');
});

// ==================== /api/hub/* ENDPOINTS (100% WORKER COMPATIBLE) ====================
app.use('/api/hub', (req, res, next) => {
  const blockedCid = isBlockedClientRequest(req);
  if (blockedCid) {
    return res.status(403).json({
      ok: false,
      detail: `Truy cập bị từ chối: máy trạm '${blockedCid}' đã bị chặn.`,
    });
  }
  const allowCheck = checkClientAllowlist(req);
  if (!allowCheck.ok) {
    return res.status(403).json({
      ok: false,
      detail: allowCheck.detail,
    });
  }
  return next();
});

app.get('/api/hub/config', monitorAuth, (_req, res) => {
  res.json({
    success: true,
    mode: 'server',
    effective_role: 'server',
    is_client: false,
    is_server: true,
    owns_hub_ip: true,
    hub_server: PUBLIC_BASE,
    hub_title: HUB_TITLE,
    hub_badge: HUB_BADGE,
    client_id: 'SAMSUNG-MASTER',
    computer_name: 'SAMSUNG-MASTER',
  });
});

app.get('/api/hub/status', requireRole(['admin', 'readonly', 'worker']), (req, res) => {
  const ip = getRealClientIp(req);
  const cid = sanitizeClientId(req.headers['x-client-id']);
  if (cid) registerClientActivity(cid, ip, 'status');
  res.json(getPoolSummary());
});

app.get('/api/hub/accounts', hubAuth, (req, res) => {
  const aliveOnly = String(req.query.alive_only ?? 'true').toLowerCase() !== 'false';
  const includeCookies = String(req.query.include_cookies ?? 'true').toLowerCase() !== 'false';
  const limit = parseInt(req.query.limit || '0', 10) || 0;
  const now = nowSec();
  cleanupExpiredLeases(now);
  const maxPerAcc = state.maxJobsPerAccount || 1;

  let out = [];
  for (const a of state.accounts.values()) {
    if (aliveOnly && !isAccountHealthy(a, now, false)) continue;
    const item = Object.assign({}, a);
    if (!includeCookies) delete item.cookies;
    const leases = state.activeLeases.get(a.id) || [];
    const activeSlots = leases.length;
    item.max_slots = maxPerAcc;
    item.active_slots = activeSlots;
    item.free_slots = Math.max(0, maxPerAcc - activeSlots);
    item.is_full = activeSlots >= maxPerAcc;
    item.is_leased = activeSlots > 0;
    item.leased_by = leases.map((l) => l.client_id);
    item.lease_remaining_sec = leases.reduce((m, l) => Math.max(m, Math.max(0, Math.floor(l.expires_at - now))), 0);
    out.push(item);
  }
  if (limit > 0) out = out.slice(0, limit);
  res.json({
    server_time: now,
    total: out.length,
    max_slots_per_account: maxPerAcc,
    account_dispatch_mode: state.dispatchMode,
    accounts: out,
  });
});

app.get('/api/hub/accounts/:aid', hubAuth, (req, res) => {
  const acc = state.accounts.get(req.params.aid);
  if (!acc) return res.status(404).json({ detail: `Không tìm thấy tài khoản ID: ${req.params.aid}` });
  return res.json(acc);
});

app.post('/api/hub/lease', hubAuth, (req, res) => {
  const body = req.body || {};
  const clientId = String(body.client_id || 'unknown_client').trim();
  const taskType = String(body.task_type || 'video').trim();
  const timeoutSec = Math.max(60, Math.min(parseInt(body.timeout_sec, 10) || 300, 1800));
  const preferredId = body.preferred_id || null;
  const preferredLabel = body.preferred_label || null;
  const excludeIds = Array.isArray(body.exclude_ids)
    ? body.exclude_ids.filter(Boolean)
    : body.exclude_ids
      ? [String(body.exclude_ids)]
      : [];
  const skipExhaustedArg = body.skip_exhausted;
  const clientIp = getRealClientIp(req);

  const now = nowSec();
  registerClientActivity(clientId, clientIp, taskType);
  cleanupExpiredLeases(now);

  const maxPerAcc = state.maxJobsPerAccount || 1;
  let useSkip = skipExhaustedArg === undefined || skipExhaustedArg === null ? state.skipExhausted : Boolean(skipExhaustedArg);

  const all = Array.from(state.accounts.values());
  const liveVml = all.filter(
    (a) => a.enabled !== false && a.cookies && a.cookies.hatch_vml && !a.muse_locked && !inCooldown(a.id, now) && !inDailyRest(a, now)
  );
  if (useSkip && liveVml.length > 0 && liveVml.every((a) => accountExhausted(a))) {
    useSkip = false;
  }

  let pool = [];
  let aliveCount = 0;
  const maxDayLimit = Math.max(1, parseInt(state.dailyPacing.max_videos_per_day, 10) || 2);
  for (const a of all) {
    if (!isAccountHealthy(a, now, useSkip)) continue;
    let effLim = effectiveLimit(a.id, maxPerAcc, now);
    if (state.dailyPacing.enabled) {
      effLim = Math.min(effLim, Math.max(0, maxDayLimit - getDailyVideoCount(a, now)));
    }
    if (effLim <= 0) continue;
    aliveCount++;
    const curSlots = (state.activeLeases.get(a.id) || []).length;
    if (curSlots < effLim) pool.push({ acc: a, slots: curSlots });
  }

  if (excludeIds.length > 0 && pool.length > 1) {
    const exSet = new Set(excludeIds);
    const filtered = pool.filter((item) => !exSet.has(item.acc.id));
    if (filtered.length > 0) pool = filtered;
  }

  if (pool.length === 0) {
    let minRem = 15;
    for (const leases of state.activeLeases.values()) {
      for (const l of leases) minRem = Math.min(minRem, l.expires_at - now);
    }
    const waitSec = Math.max(2, Math.floor(minRem));
    return res.status(503).json({
      detail: `Toàn bộ ${aliveCount * maxPerAcc} Slots của máy chủ đang bận hết. Vui lòng đợi ${waitSec}s.`,
    });
  }

  const stagger = state.staggerSeconds;
  const readyPool = pool.filter(
    (item) => item.slots === 0 || now - (state.lastAcquireTs.get(item.acc.id) || 0) >= stagger
  );
  if (readyPool.length === 0) {
    let soonest = stagger;
    for (const item of pool) {
      soonest = Math.min(soonest, Math.max(1, stagger - (now - (state.lastAcquireTs.get(item.acc.id) || 0))));
    }
    return res.status(503).json({ detail: `Đang chờ độ trễ lệch pha máy ảo Muse (${Math.floor(soonest)}s)...` });
  }

  readyPool.sort((x, y) => compareCandidates(x, y, now));
  let chosen = readyPool[0];
  if (preferredId) {
    const m = readyPool.find((x) => x.acc.id === preferredId && x.acc.ok !== false);
    if (m) chosen = m;
  } else if (preferredLabel) {
    const plLow = String(preferredLabel).toLowerCase();
    const m = readyPool.find((x) => String(x.acc.label || '').toLowerCase() === plLow);
    if (m) chosen = m;
  }

  const acc = chosen.acc;
  const leaseId = crypto.randomBytes(16).toString('hex');
  const slotNumber = chosen.slots + 1;
  const lease = {
    lease_id: leaseId,
    account_id: acc.id,
    account_label: acc.label || acc.id,
    slot_number: slotNumber,
    client_id: clientId,
    client_ip: clientIp,
    task_type: taskType,
    leased_at: now,
    expires_at: now + timeoutSec,
    timeout_sec: timeoutSec,
    last_heartbeat: now,
    heartbeat_count: 0,
  };

  if (!state.activeLeases.has(acc.id)) state.activeLeases.set(acc.id, []);
  state.activeLeases.get(acc.id).push(lease);
  state.leaseLookup.set(leaseId, acc.id);

  const clientInfo = state.clients.get(clientId);
  if (clientInfo) clientInfo.total_leases++;

  state.lastAcquireTs.set(acc.id, now);
  acc.last_used = now;
  acc.use_count = (acc.use_count || 0) + 1;
  markDirty(acc.id);

  const assignedProxy = pickHubProxy();
  const leasedAcc = assignedProxy ? Object.assign({}, acc, { proxy: assignedProxy, _hub_proxy: true }) : acc;

  return res.json({
    success: true,
    message: 'Thành công',
    lease_id: leaseId,
    slot_number: slotNumber,
    slot_label: `Slot ${slotNumber}/${maxPerAcc}`,
    expires_at: lease.expires_at,
    timeout_sec: lease.timeout_sec,
    hub_proxy: assignedProxy,
    hub_proxy_enabled: state.proxyPoolEnabled && state.proxyPool.length > 0,
    account: leasedAcc,
  });
});

// Centralized Proxy Pool endpoints (read by workers, managed from Web Admin)
app.get('/api/hub/proxies', hubAuth, (req, res) => {
  const ip = getRealClientIp(req);
  const cid = String(req.headers['x-client-id'] || '').trim();
  if (cid) registerClientActivity(cid, ip, 'proxies');
  const active = state.proxyPoolEnabled && state.proxyPool.length > 0;
  return res.json({
    success: true,
    enabled: active,
    configured_enabled: state.proxyPoolEnabled,
    count: active ? state.proxyPool.length : 0,
    total_stored: state.proxyPool.length,
    updated_at: state.proxyPoolUpdatedAt,
    proxies: active ? state.proxyPool : [],
  });
});

app.get('/admin/proxies', hubAuth, (_req, res) => {
  return res.json({
    success: true,
    enabled: state.proxyPoolEnabled,
    count: state.proxyPool.length,
    updated_at: state.proxyPoolUpdatedAt,
    proxies: state.proxyPool,
  });
});

app.post('/admin/proxies', adminAuth, async (req, res) => {
  const b = req.body || {};
  let nextList = state.proxyPool;
  if (b.proxies !== undefined) {
    const parsed = normalizeProxyList(b.proxies);
    nextList = b.append ? normalizeProxyList([...state.proxyPool, ...parsed]) : parsed;
  }
  const nextEnabled = b.enabled !== undefined ? Boolean(b.enabled) : state.proxyPoolEnabled;
  const nowTs = nowInt();
  state.proxyPool = nextList;
  state.proxyPoolEnabled = nextEnabled;
  state.proxyPoolUpdatedAt = nowTs;
  state.proxySeq = 0;
  await saveSetting(
    'hub_proxy_pool',
    JSON.stringify({ enabled: state.proxyPoolEnabled, proxies: state.proxyPool, updated_at: nowTs })
  );
  return res.json({
    success: true,
    enabled: state.proxyPoolEnabled,
    count: state.proxyPool.length,
    updated_at: nowTs,
  });
});

function extendLease(leaseId, extendSec) {
  const now = nowSec();
  const ext = Math.max(30, Math.min(parseInt(extendSec, 10) || 180, 600));
  const aid = state.leaseLookup.get(leaseId);
  if (!aid) return { ok: false, msg: 'Phiên thuê không tồn tại hoặc đã hết hạn', rem: 0 };
  const leases = state.activeLeases.get(aid) || [];
  const lease = leases.find((l) => l.lease_id === leaseId);
  if (!lease) return { ok: false, msg: 'Phiên thuê không tồn tại hoặc đã hết hạn', rem: 0 };
  const maxExpiry = lease.leased_at + 600;
  lease.expires_at = Math.min(maxExpiry, now + ext);
  lease.last_heartbeat = now;
  lease.heartbeat_count++;
  return { ok: true, msg: 'Gia hạn thành công', rem: Math.max(0, Math.floor(lease.expires_at - now)) };
}

app.post('/api/hub/heartbeat', hubAuth, (req, res) => {
  const leaseId = String((req.body || {}).lease_id || '').trim();
  if (!leaseId) return res.status(400).json({ detail: "Thiếu tham số 'lease_id'" });
  const r = extendLease(leaseId, (req.body || {}).extend_sec);
  if (!r.ok) return res.status(404).json({ detail: r.msg });
  return res.json({ success: true, message: r.msg, remaining_sec: r.rem });
});

app.post('/api/hub/heartbeat-batch', hubAuth, (req, res) => {
  const rawIds = (req.body || {}).lease_ids;
  if (!Array.isArray(rawIds)) return res.status(400).json({ detail: "Thiếu danh sách 'lease_ids'" });
  const ext = parseInt((req.body || {}).extend_sec, 10) || 90;
  let extended = 0;
  let missing = 0;
  for (const lid of rawIds) {
    const s = String(lid || '').trim();
    if (!s) continue;
    if (extendLease(s, ext).ok) extended++;
    else missing++;
  }
  return res.json({ success: true, extended, missing });
});

app.post('/api/hub/release', hubAuth, (req, res) => {
  const body = req.body || {};
  const leaseId = String(body.lease_id || '').trim();
  let aid = body.account_id ? String(body.account_id).trim() : '';
  let cid = String(body.client_id || '').trim();
  const status = String(body.status || 'success').trim().toLowerCase();
  const errorMsg = String(body.error_message || body.note || '').trim();

  if (!aid && leaseId) aid = state.leaseLookup.get(leaseId) || '';
  let slotNum = 1;
  if (aid && state.activeLeases.has(aid)) {
    const leases = state.activeLeases.get(aid);
    const idx = leaseId ? leases.findIndex((l) => l.lease_id === leaseId) : 0;
    if (idx >= 0 && leases[idx]) {
      slotNum = leases[idx].slot_number;
      if (!cid) cid = leases[idx].client_id;
      leases.splice(idx, 1);
      if (leases.length === 0) state.activeLeases.delete(aid);
    }
  }
  if (leaseId) state.leaseLookup.delete(leaseId);

  if (cid && state.clients.has(cid)) {
    const c = state.clients.get(cid);
    if (status === 'success') c.success_count++;
    else c.error_count++;
  }

  if (!aid) return res.json({ success: false, message: 'Không tìm thấy thông tin phiên thuê' });

  const fb = Object.assign({}, body, { status });
  if (errorMsg && !fb.error_message) fb.error_message = errorMsg;
  if (status === 'success' && fb.vm_ok === undefined && fb.ok === undefined) {
    fb.vm_ok = true;
    if (fb.from_sdk !== false && fb.video_success === undefined) {
      fb.video_success = true;
      fb._counted_from_release = true;
    }
  }
  if (status === 'success' && fb.vm_ok && !fb.video_success) {
    fb.video_success = true;
    fb._counted_from_release = true;
    if (cid) {
      const now = nowSec();
      const key = `${cid}::${aid}`;
      const list = (state.releaseCountedOk.get(key) || []).filter((t) => now - t <= 180);
      list.push(now);
      state.releaseCountedOk.set(key, list.slice(-8));
    }
  }

  applyAccountFeedback(aid, cid, fb);
  return res.json({ success: true, message: `Đã giải phóng Slot ${slotNum} của tài khoản về nhóm dùng chung` });
});

app.post('/api/hub/report', hubAuth, (req, res) => {
  const body = req.body || {};
  const aid = String(body.account_id || '').trim();
  const cid = String(body.client_id || '').trim();
  const ip = getRealClientIp(req);
  if (cid) registerClientActivity(cid, ip, 'report');
  if (!aid) return res.status(400).json({ detail: 'Thiếu account_id' });
  applyAccountFeedback(aid, cid, body);
  return res.json({ success: true });
});

app.get('/api/hub/sync', hubAuth, (req, res) => {
  const ip = getRealClientIp(req);
  const cid = String(req.headers['x-client-id'] || `client_${ip}`);
  registerClientActivity(cid, ip, 'sync');
  const now = nowSec();
  cleanupExpiredLeases(now);
  const accs = Array.from(state.accounts.values()).filter((a) => isAccountHealthy(a, now, false));
  res.json({ sync_time: now, total: accs.length, accounts: accs });
});

app.post('/api/hub/import', adminAuth, async (req, res) => {
  const body = req.body || {};
  const added = [];
  const autoEnable = body.enabled !== undefined ? Boolean(body.enabled) : true;

  if (body.batch) {
    for (const item of parseBatchText(body.batch)) {
      const acc = addOrUpdateAccount({ label: item.label, cookies: item.cookies, enabled: autoEnable });
      added.push({ id: acc.id, label: acc.label });
    }
  } else if (body.cookies || body.cookie_header) {
    const cookies =
      body.cookies && typeof body.cookies === 'object' && Object.keys(body.cookies).length > 0
        ? body.cookies
        : normalizeCookieHeader(body.cookie_header || '');
    if (Object.keys(cookies).length > 0) {
      const acc = addOrUpdateAccount({
        label: body.label || '',
        cookies,
        cookies_exp: body.expires || body.cookies_exp || {},
        enabled: autoEnable,
      });
      added.push({ id: acc.id, label: acc.label });
    }
  }

  if (added.length === 0) {
    return res.status(400).json({ detail: "Thiếu dữ liệu tài khoản ('batch' hoặc 'cookies')" });
  }
  await flushDirtyAccounts();
  return res.json({ success: true, added_count: added.length, added, accounts: added });
});

app.get('/api/hub/export', adminAuth, (req, res) => {
  const fmt = String(req.query.format || 'txt').toLowerCase();
  const aliveOnly = String(req.query.alive_only ?? 'true').toLowerCase() !== 'false';
  const now = nowSec();
  cleanupExpiredLeases(now);
  const accs = Array.from(state.accounts.values()).filter((a) => !aliveOnly || isAccountHealthy(a, now, false));
  if (fmt === 'json') {
    res.setHeader('Content-Disposition', 'attachment; filename=muse_accounts_hub.json');
    return res.json(accs);
  }
  const lines = accs.map((a) => {
    const hdr = Object.entries(a.cookies || {}).map(([k, v]) => `${k}=${v}`).join('; ');
    return `${a.label || a.id}|${hdr}`;
  });
  res.setHeader('Content-Disposition', 'attachment; filename=muse_accounts_hub.txt');
  res.type('text/plain; charset=utf-8').send(lines.join('\n') + '\n');
});

app.get('/api/hub/machine-speeds', speedAuth, async (_req, res) => {
  try {
    const data = await getMachineSpeeds();
    return res.json(data);
  } catch (err) {
    return res.status(502).json({ success: false, detail: `Lỗi truy vấn tốc độ PG: ${err.message}` });
  }
});

// ==================== /admin/* MANAGEMENT ENDPOINTS ====================
app.get('/admin/accounts', monitorAuth, (req, res) => {
  const now = nowSec();
  const nowI = nowInt();
  cleanupExpiredLeases(now);
  const q = String(req.query.q || '').trim().toLowerCase();
  const filter = String(req.query.filter || 'all').trim().toLowerCase();
  const page = Math.max(1, parseInt(req.query.page || '1', 10) || 1);
  const pageSize = Math.max(10, Math.min(parseInt(req.query.page_size || '100', 10) || 100, 500));

  const items = [];
  for (const a of state.accounts.values()) {
    const ck = a.cookies || {};
    const hasVml = Boolean(ck.hatch_vml);
    const dailyRestRem = dailyRestRemainingSec(a, now);
    const cdRem = Math.max(Math.max(0, Math.floor((state.cooldownUntil.get(a.id) || 0) - now)), dailyRestRem);
    const busySlots = (state.activeLeases.get(a.id) || []).length;
    const { rate, n } = qualityRate(a.id);
    const exh = accountExhausted(a);
    const isAlive = Boolean(a.enabled !== false && hasVml && !a.muse_locked && cdRem === 0 && !exh);

    const lockKind = a.muse_locked ? (isCookieExpiredLock(a) ? 'cookie_expired' : 'dead') : null;

    if (q && !(String(a.label || '').toLowerCase().includes(q) || a.id.includes(q) || String(a.note || '').toLowerCase().includes(q))) {
      continue;
    }
    if (filter === 'alive' && !isAlive) continue;
    if (filter === 'locked' && !a.muse_locked) continue;
    if (filter === 'cookie_expired' && lockKind !== 'cookie_expired') continue;
    if (filter === 'dead' && lockKind !== 'dead') continue;
    if (filter === 'cooldown' && cdRem <= 0) continue;
    if (filter === 'exhausted' && !exh && !isQuotaExhaustedBadge(a)) continue;
    if (filter === 'disabled' && a.enabled !== false) continue;
    if (filter === 'busy' && busySlots <= 0) continue;

    items.push({
      id: a.id,
      label: a.label,
      enabled: a.enabled !== false,
      muse_locked: Boolean(a.muse_locked),
      lock_kind: lockKind,
      ok: a.ok,
      note: a.note || '',
      use_count: a.use_count || 0,
      success_count: a.success_count || 0,
      last_used: a.last_used,
      last_success_at: a.last_success_at,
      created_at: a.created_at,
      expires_at: a.expires_at,
      cookie_count: Object.keys(ck).length,
      essential_ok: ESSENTIAL_COOKIES.every((k) => Boolean(ck[k])),
      has_vml: hasVml,
      is_alive: isAlive,
      quota_exhausted: exh,
      quota: a.quota || null,
      cooldown_remaining: cdRem,
      daily_video_count: getDailyVideoCount(a, now),
      daily_video_limit: state.dailyPacing.max_videos_per_day,
      daily_rest_remaining: dailyRestRem,
      busy_slots: busySlots,
      quality_rate: rate !== null ? Math.round(rate * 100) : null,
      quality_samples: n,
      expired: Boolean(a.expires_at && a.expires_at <= nowI),
    });
  }

  items.sort((x, y) => (y.busy_slots - x.busy_slots) || ((y.success_count || 0) - (x.success_count || 0)));
  const total = items.length;
  const start = (page - 1) * pageSize;
  res.json({
    success: true,
    total,
    page,
    page_size: pageSize,
    accounts: items.slice(start, start + pageSize),
  });
});

// Compatible with gui_auto_login.py POST /admin/accounts
app.post('/admin/accounts', hubAuth, async (req, res) => {
  const body = req.body || {};
  const added = [];
  const autoEnable = body.enabled !== undefined ? Boolean(body.enabled) : true;
  if (body.batch) {
    for (const item of parseBatchText(body.batch)) {
      const acc = addOrUpdateAccount({ label: item.label, cookies: item.cookies, enabled: autoEnable });
      added.push({ id: acc.id, label: acc.label, proxy: acc.proxy || null });
    }
  } else {
    const cookies =
      body.cookies && typeof body.cookies === 'object' && Object.keys(body.cookies).length > 0
        ? body.cookies
        : normalizeCookieHeader(body.cookie_header || '');
    if (Object.keys(cookies).length === 0) {
      return res.status(400).json({ detail: 'Không có cookie hợp lệ' });
    }
    const acc = addOrUpdateAccount({
      label: body.label || '',
      cookies,
      cookies_exp: body.expires || body.cookies_exp || {},
      enabled: autoEnable,
    });
    added.push({ id: acc.id, label: acc.label, proxy: acc.proxy || null });
  }
  await flushDirtyAccounts();
  return res.json({ success: true, count: added.length, added });
});

app.patch('/admin/accounts/:aid', adminAuth, async (req, res) => {
  const acc = state.accounts.get(req.params.aid);
  if (!acc) return res.status(404).json({ detail: 'Không tìm thấy tài khoản' });
  const body = req.body || {};
  if (body.enabled !== undefined) acc.enabled = Boolean(body.enabled);
  if (body.muse_locked !== undefined) {
    acc.muse_locked = Boolean(body.muse_locked);
    if (!acc.muse_locked) acc.ok = null;
  }
  if (body.label !== undefined && String(body.label).trim()) {
    state.labelIndex.delete(String(acc.label || '').toLowerCase());
    acc.label = String(body.label).trim();
    state.labelIndex.set(acc.label.toLowerCase(), acc.id);
  }
  if (body.clear_cooldown) purgeRuntime(acc.id);
  markDirty(acc.id);
  await flushDirtyAccounts();
  return res.json({ success: true, account: { id: acc.id, label: acc.label, enabled: acc.enabled, muse_locked: acc.muse_locked } });
});

app.delete('/admin/accounts/:aid', adminAuth, async (req, res) => {
  const aid = req.params.aid;
  const acc = state.accounts.get(aid);
  if (!acc) return res.status(404).json({ detail: 'Không tìm thấy tài khoản' });
  state.accounts.delete(aid);
  state.labelIndex.delete(String(acc.label || '').toLowerCase());
  state.dirtyIds.delete(aid);
  state.activeLeases.delete(aid);
  purgeRuntime(aid);
  await hubPool.query('DELETE FROM muse_accounts WHERE id = $1', [aid]);
  return res.json({ success: true, deleted: aid });
});

app.post('/admin/accounts/bulk-enable', adminAuth, async (req, res) => {
  const flag = Boolean((req.body || {}).enabled);
  for (const a of state.accounts.values()) {
    a.enabled = flag;
    markDirty(a.id);
  }
  await flushDirtyAccounts();
  return res.json({ success: true, enabled: flag, count: state.accounts.size });
});

app.post('/admin/accounts/clear-quality', adminAuth, (_req, res) => {
  const cleared = state.outcomes.size;
  state.outcomes.clear();
  state.outcomeTs.clear();
  state.lastFailTs.clear();
  return res.json({ success: true, cleared, summary: getPoolSummary() });
});

app.post('/admin/accounts/reset-all', adminAuth, async (_req, res) => {
  const nowI = nowInt();
  let count = 0;
  for (const a of state.accounts.values()) {
    a.checked_at = nowI;
    if (!a.cookies || !a.cookies.hatch_vml) {
      a.muse_locked = true;
      a.ok = false;
      a.note = 'Thiếu cookie máy ảo (hatch_vml)';
    } else {
      a.muse_locked = false;
      a.ok = true;
      a.note = 'Đã reset — sẵn sàng chạy lại';
      if (!a.expires_at || a.expires_at <= nowI) {
        a.expiry_anchor = nowI;
        a.expires_at = accountExpiry(a.cookies_exp, nowI);
      }
      count++;
    }
    markDirty(a.id);
  }
  state.cooldownUntil.clear();
  state.quotaStreak.clear();
  state.stuckStreak.clear();
  state.timeoutStreak.clear();
  state.attachStreak.clear();
  state.outcomes.clear();
  state.outcomeTs.clear();
  state.lastFailTs.clear();
  state.latencyEwma.clear();
  await flushDirtyAccounts();
  return res.json({ success: true, reset_count: count });
});

app.get('/admin/accounts/export-expired', hubAuth, (req, res) => {
  const includeUnreachable = String(req.query.include_unreachable || req.query.all || '').trim() === '1';
  const reachableLines = [];
  const unreachableLines = [];
  for (const a of state.accounts.values()) {
    if (!isCookieExpiredLock(a)) continue;
    const lbl = String(a.label || '').trim();
    if (!lbl) continue;
    const low = lbl.toLowerCase();
    const formatted = TEMPMAIL_PLUS_DOMAINS.some((d) => low.endsWith(d))
      ? `${lbl}|https://tempmail.plus/en/?${lbl}`
      : lbl;
    if (isUnreachableOtpDomain(low)) {
      if (includeUnreachable) unreachableLines.push(formatted);
    } else {
      reachableLines.push(formatted);
    }
  }
  const lines = includeUnreachable ? reachableLines.concat(unreachableLines) : reachableLines;
  res.setHeader('Content-Disposition', 'attachment; filename=muse_cookie_expired_401.txt');
  res.type('text/plain; charset=utf-8').send(lines.join('\n') + (lines.length ? '\n' : ''));
});

function parseSemverTuple(ver) {
  const m = String(ver || '').match(/(\d+)\.(\d+)\.(\d+)/);
  return m ? [parseInt(m[1], 10), parseInt(m[2], 10), parseInt(m[3], 10)] : [0, 0, 0];
}

function versionAtLeast(ver, minTuple) {
  const cur = parseSemverTuple(ver);
  for (let i = 0; i < 3; i++) {
    if (cur[i] !== minTuple[i]) return cur[i] > minTuple[i];
  }
  return true;
}

function pickBestRefreshNode(now) {
  const cands = [];
  for (const [cid, n] of state.remoteNodes.entries()) {
    if (now - (n.last_seen || 0) > 18) continue;
    if (!versionAtLeast(n.version, [1, 3, 23])) continue;
    const c = n.capacity || {};
    const cpu = Number.isFinite(Number(c.cpu_pct)) ? Number(c.cpu_pct) : 50;
    const inflight = Number(c.in_flight || 0);
    cands.push({ cid, cpu, inflight });
  }
  if (cands.length === 0) return null;
  cands.sort((a, b) => a.cpu - b.cpu || a.inflight - b.inflight || a.cid.localeCompare(b.cid));
  return cands[0].cid;
}

app.post('/admin/accounts/refresh-expired', adminAuth, async (req, res) => {
  const b = req.body || {};
  const now = nowSec();
  let expiredCount = 0;
  let refreshableCount = 0;
  for (const a of state.accounts.values()) {
    if (isCookieExpiredLock(a)) {
      expiredCount++;
      if (isRefreshableExpired401(a)) refreshableCount++;
    }
  }
  if (refreshableCount === 0) {
    const skipped = expiredCount - refreshableCount;
    const msg = skipped > 0
      ? `Không có TK 401 khả dụng để refresh (${skipped} TK thuộc domain bỏ qua: ${UNREACHABLE_OTP_DOMAINS.join(', ')})`
      : 'Không có tài khoản hết cookie (401) nào cần lấy lại';
    return res.json({ ok: true, dispatched: false, expired_count: expiredCount, refreshable_count: 0, message: msg });
  }
  let targetCid = String(b.client_id || '').trim();
  if (!targetCid) targetCid = pickBestRefreshNode(now) || '';
  if (!targetCid) {
    return res.status(400).json({ detail: 'Chưa có máy trạm v1.3.23+ nào đang online để chạy refresh cookie 0-Chrome' });
  }
  const threads = Math.max(10, Math.min(100, parseInt(b.threads, 10) || 60));
  const maxCount = Math.max(10, Math.min(1000, parseInt(b.max_count, 10) || 250));
  state.lastAutoRefresh401 = now;
  const cmd = enqueueRemoteCommandForNode(targetCid, 'refresh_expired_cookies', {
    params: { threads, max_count: maxCount },
    issued_by: 'admin',
  });
  return res.json({
    ok: true,
    dispatched: true,
    client_id: targetCid,
    expired_count: expiredCount,
    refreshable_count: refreshableCount,
    cmd,
    message: `Đã gửi lệnh tự lấy lại cookie 0-Chrome cho ${refreshableCount} TK 401 khả dụng tới máy ${targetCid}`,
  });
});

app.post('/admin/accounts/bulk-delete', adminAuth, async (req, res) => {
  const mode = String((req.body || {}).mode || '').trim().toLowerCase();
  const maxHours = Math.max(1, Number((req.body || {}).max_hours || 50));
  const now = nowSec();
  const toDelete = [];
  let protectedExpired = 0;
  for (const a of state.accounts.values()) {
    if (mode === 'dead' || mode === 'locked') {
      if (isDeadLock(a)) toDelete.push(a.id);
      else if (isCookieExpiredLock(a)) protectedExpired++;
    } else if (mode === 'cookie_expired') {
      if (isCookieExpiredLock(a)) toDelete.push(a.id);
    } else if (mode === 'exhausted' && (accountExhausted(a) || isQuotaExhaustedBadge(a))) {
      toDelete.push(a.id);
    } else if (mode === 'stale') {
      if ((state.activeLeases.get(a.id) || []).length > 0) continue;
      if (isCookieExpiredLock(a)) {
        protectedExpired++;
        continue;
      }
      const ref = Number(a.last_success_at || 0) > 0 ? Number(a.last_success_at) : Number(a.created_at || 0);
      if (ref > 0 && now - ref >= maxHours * 3600) toDelete.push(a.id);
    } else if (mode === 'all') {
      toDelete.push(a.id);
    }
  }
  if (toDelete.length > 0) {
    for (const aid of toDelete) {
      const a = state.accounts.get(aid);
      if (a) state.labelIndex.delete(String(a.label || '').toLowerCase());
      state.accounts.delete(aid);
      state.dirtyIds.delete(aid);
      state.activeLeases.delete(aid);
      purgeRuntime(aid);
    }
    await hubPool.query('DELETE FROM muse_accounts WHERE id = ANY($1::text[])', [toDelete]);
  }
  return res.json({ success: true, mode, deleted_count: toDelete.length, protected_cookie_expired: protectedExpired });
});

app.post('/admin/settings', adminAuth, async (req, res) => {
  const b = req.body || {};
  if (b.max_jobs_per_account !== undefined) {
    state.maxJobsPerAccount = parseInt(b.max_jobs_per_account, 10) >= 2 ? 2 : 1;
    await saveSetting('max_jobs_per_account', state.maxJobsPerAccount);
  }
  if (b.dispatch_mode !== undefined && ['even', 'smart', 'concentrate'].includes(String(b.dispatch_mode))) {
    state.dispatchMode = String(b.dispatch_mode);
    await saveSetting('dispatch_mode', state.dispatchMode);
  }
  if (b.skip_exhausted !== undefined) {
    state.skipExhausted = Boolean(b.skip_exhausted);
    await saveSetting('skip_exhausted', state.skipExhausted);
  }
  let dailyPacingRecomputed = null;
  if (b.daily_pacing && typeof b.daily_pacing === 'object') {
    applyDailyPacingConfigPatch(b.daily_pacing);
    dailyPacingRecomputed = recomputeDailyRestAfterConfigChange();
    await saveSetting('daily_pacing_config', JSON.stringify(state.dailyPacing));
  }
  return res.json({
    success: true,
    max_jobs_per_account: state.maxJobsPerAccount,
    dispatch_mode: state.dispatchMode,
    skip_exhausted: state.skipExhausted,
    daily_pacing: state.dailyPacing,
    daily_pacing_recomputed: dailyPacingRecomputed,
  });
});

app.post('/api/hub/daily-pacing', hubAuth, async (req, res) => {
  const raw = (req.body || {}).max_videos_per_day;
  const n = parseInt(raw, 10);
  const preset = DAILY_PACING_PRESETS[n];
  if (!preset || String(n) !== String(raw).trim()) {
    return res.status(400).json({ detail: 'Chỉ hỗ trợ preset 2 hoặc 15 video/acc/ngày.' });
  }
  applyDailyPacingConfigPatch(preset);
  const recomputed = recomputeDailyRestAfterConfigChange();
  await saveSetting('daily_pacing_config', JSON.stringify(state.dailyPacing));
  return res.json({
    success: true,
    daily_pacing: Object.assign({}, state.dailyPacing, { day_key: pacingDayKey() }),
    recomputed,
  });
});

// Bulk migration endpoint (used once to push accounts.json from CT2A cleanly into PG)
app.post('/admin/migrate-raw', adminAuth, async (req, res) => {
  const list = Array.isArray((req.body || {}).accounts) ? req.body.accounts : [];
  if (list.length === 0) return res.status(400).json({ detail: 'Thiếu mảng accounts' });
  const client = await hubPool.connect();
  let inserted = 0;
  try {
    await client.query('BEGIN');
    for (const raw of list) {
      if (!raw || !raw.id) continue;
      const acc = rowToAccount(raw);
      await upsertAccountRow(client, acc);
      state.accounts.set(acc.id, acc);
      if (acc.label) state.labelIndex.set(acc.label.trim().toLowerCase(), acc.id);
      inserted++;
    }
    await client.query('COMMIT');
  } catch (err) {
    try { await client.query('ROLLBACK'); } catch (_) {}
    return res.status(500).json({ detail: err.message });
  } finally {
    client.release();
  }
  return res.json({ success: true, imported: inserted, total_accounts: state.accounts.size });
});

// ==================== REMOTE FLEET CONTROL RELAY ====================
const REMOTE_ALLOWED_ACTIONS = new Set([
  'load_products',
  'start_batch',
  'stop_batch',
  'set_threads',
  'reload_ui',
  'restart_app',
  'upgrade_and_restart',
  'shutdown_app',
  'reconnect_vpn',
  'cleanup_disk',
  'offload_disk',
  'refresh_expired_cookies',
]);

function parseBarkInput(rawVal) {
  const s = String(rawVal || '').trim();
  if (!s) return { key: '', server: `https://${BARK_ALLOWED_HOST}`, error: null };
  let extracted = s;
  if (/^https?:\/\//i.test(s)) {
    let u;
    try {
      u = new URL(s);
    } catch (_) {
      return { key: '', server: '', error: 'URL Bark không hợp lệ.' };
    }
    if (u.protocol !== 'https:' || u.hostname.toLowerCase() !== BARK_ALLOWED_HOST || (u.port && u.port !== '443')) {
      return {
        key: '',
        server: '',
        error: `Chặn SSRF: chỉ chấp nhận Bark key thuần hoặc URL https://${BARK_ALLOWED_HOST}/KEY.`,
      };
    }
    const segs = u.pathname.split('/').filter(Boolean);
    extracted = segs[0] || '';
  } else {
    extracted = s.replace(/^\/+|\/+$/g, '').split('/')[0] || '';
  }
  if (!/^[A-Za-z0-9_-]{8,128}$/.test(extracted)) {
    return {
      key: '',
      server: '',
      error: 'Bark Key không hợp lệ (chỉ chấp nhận ký tự A-Z, a-z, 0-9, _, - dài 8..128 ký tự).',
    };
  }
  return { key: extracted, server: `https://${BARK_ALLOWED_HOST}`, error: null };
}

function validateBarkSound(rawSound) {
  const s = String(rawSound || '').trim().toLowerCase();
  return BARK_ALLOWED_SOUNDS.has(s) ? s : 'alarm';
}

function applyAutoHealConfigPatch(patch) {
  if (!patch || typeof patch !== 'object') return { ok: true };
  const cfg = state.autoHeal;
  if (patch.bark_server !== undefined && String(patch.bark_server || '').trim()) {
    const srvNorm = String(patch.bark_server).trim().replace(/\/+$/, '').toLowerCase();
    if (srvNorm !== `https://${BARK_ALLOWED_HOST}`) {
      return { ok: false, error: `Chặn SSRF: bark_server cố định chỉ cho phép https://${BARK_ALLOWED_HOST}.` };
    }
  }
  if (patch.bark_key !== undefined) {
    const parsed = parseBarkInput(patch.bark_key);
    if (parsed.error) return { ok: false, error: parsed.error };
    cfg.bark_key = parsed.key;
    cfg.bark_server = `https://${BARK_ALLOWED_HOST}`;
  }
  if (patch.enabled !== undefined) cfg.enabled = Boolean(patch.enabled);
  if (patch.telegram_bot_token !== undefined) cfg.telegram_bot_token = String(patch.telegram_bot_token || '').trim();
  if (patch.telegram_chat_id !== undefined) cfg.telegram_chat_id = String(patch.telegram_chat_id || '').trim();
  if (patch.bark_sound !== undefined && String(patch.bark_sound || '').trim()) {
    cfg.bark_sound = validateBarkSound(patch.bark_sound);
  }
  if (patch.min_alive_accounts !== undefined) cfg.min_alive_accounts = Math.max(10, Math.min(2000, parseInt(patch.min_alive_accounts, 10) || 120));
  if (patch.zero_vpm_minutes !== undefined) cfg.zero_vpm_minutes = Math.max(2, Math.min(30, parseInt(patch.zero_vpm_minutes, 10) || 6));
  if (patch.max_restarts_per_hour !== undefined) cfg.max_restarts_per_hour = Math.max(0, Math.min(10, parseInt(patch.max_restarts_per_hour, 10) || 2));
  if (patch.min_disk_gb !== undefined) cfg.min_disk_gb = Math.max(1.0, Math.min(50.0, Number(patch.min_disk_gb) || 3.0));
  if (patch.out_disk_guard_gb !== undefined) cfg.out_disk_guard_gb = Math.max(5.0, Math.min(100.0, Number(patch.out_disk_guard_gb) || 16.0));
  if (patch.auto_refresh_401_enabled !== undefined) cfg.auto_refresh_401_enabled = Boolean(patch.auto_refresh_401_enabled);
  if (patch.auto_refresh_401_threshold !== undefined) cfg.auto_refresh_401_threshold = Math.max(5, Math.min(500, parseInt(patch.auto_refresh_401_threshold, 10) || 20));
  if (patch.auto_refresh_401_cooldown_s !== undefined) cfg.auto_refresh_401_cooldown_s = Math.max(180, Math.min(7200, parseInt(patch.auto_refresh_401_cooldown_s, 10) || 900));
  if (patch.save_queue_stuck_threshold !== undefined) cfg.save_queue_stuck_threshold = Math.max(20, Math.min(500, parseInt(patch.save_queue_stuck_threshold, 10) || 80));
  if (patch.offline_alert_minutes !== undefined) cfg.offline_alert_minutes = Math.max(1, Math.min(30, parseInt(patch.offline_alert_minutes, 10) || 3));
  if (patch.node_enabled && typeof patch.node_enabled === 'object') {
    cfg.node_enabled = Object.assign({}, cfg.node_enabled, patch.node_enabled);
  }
  if (patch.paused_nodes && typeof patch.paused_nodes === 'object') {
    cfg.paused_nodes = Object.assign({}, cfg.paused_nodes, patch.paused_nodes);
  }
  return { ok: true };
}

async function saveAutoHealConfig() {
  try {
    await saveSetting('auto_heal_config', JSON.stringify(state.autoHeal));
  } catch (err) {
    console.error('[AutoHeal] Save config error:', err && err.message ? err.message : err);
  }
}

function enqueueRemoteCommandForNode(cid, action, opts = {}) {
  const now = nowSec();
  const cmd = {
    id: 'rcmd_' + crypto.randomBytes(6).toString('hex'),
    client_id: cid,
    action,
    params: opts.params && typeof opts.params === 'object' ? opts.params : {},
    auto_start: opts.auto_start && typeof opts.auto_start === 'object' ? opts.auto_start : null,
    stop_first: Boolean(opts.stop_first),
    force: Boolean(opts.force),
    issued_by: opts.issued_by || 'admin',
    created_at: now,
  };
  const q = state.remoteCmdQueues.get(cid) || [];
  q.push(cmd);
  if (q.length > 30) q.splice(0, q.length - 30);
  state.remoteCmdQueues.set(cid, q);
  return cmd;
}

// Termux/Android su-shell lacks /etc/resolv.conf -> default dns.lookup fails with ENOTFOUND.
// Fall back to explicit public IPv4 resolvers (1.1.1.1 / 8.8.8.8) so Telegram & Bark work 24/7.
const _fallbackDnsResolver = new dns.Resolver();
try { _fallbackDnsResolver.setServers(['1.1.1.1', '8.8.8.8', '9.9.9.9']); } catch (_) {}

function externalDnsLookup(hostname, options, callback) {
  let opts = options;
  let cb = callback;
  if (typeof opts === 'function') {
    cb = opts;
    opts = {};
  }
  const wantAll = Boolean(opts && opts.all);
  dns.lookup(hostname, { family: 4, all: wantAll }, (err, address, family) => {
    if (!err && address && (!wantAll || address.length > 0)) {
      return wantAll ? cb(null, address) : cb(null, address, family || 4);
    }
    _fallbackDnsResolver.resolve4(hostname, (rErr, addrs) => {
      if (rErr || !addrs || addrs.length === 0) {
        return cb(err || rErr || new Error(`DNS ENOTFOUND ${hostname}`));
      }
      if (wantAll) return cb(null, addrs.map((a) => ({ address: a, family: 4 })));
      return cb(null, addrs[0], 4);
    });
  });
}

function telegramApiRequest(botToken, method, bodyObj = null) {
  return new Promise((resolve) => {
    const tok = String(botToken || '').trim();
    if (!tok) return resolve({ ok: false, error: 'Chưa cấu hình Telegram Bot Token' });
    const postData = bodyObj ? JSON.stringify(bodyObj) : null;
    const req = https.request(
      {
        hostname: 'api.telegram.org',
        path: `/bot${encodeURIComponent(tok)}/${method}`,
        method: postData ? 'POST' : 'GET',
        timeout: 10000,
        lookup: externalDnsLookup,
        headers: postData
          ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(postData) }
          : {},
      },
      (resp) => {
        let raw = '';
        resp.on('data', (chunk) => { raw += chunk; });
        resp.on('end', () => {
          try {
            resolve(JSON.parse(raw || '{}'));
          } catch (_) {
            resolve({ ok: false, error: `HTTP ${resp.statusCode}` });
          }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve({ ok: false, error: 'Telegram timeout' }); });
    req.on('error', (e) => resolve({ ok: false, error: e.message }));
    if (postData) req.write(postData);
    req.end();
  });
}

const CRITICAL_ALARM_RULES = new Set([
  'OFFLINE',
  'OUT_DISK_GUARD',
  'LOW_OUT_DISK',
  'SAVE_QUEUE_STUCK',
  'ZERO_VPM_STAGE2',
  'MUSE_OUTAGE',
  'CRITICAL_ALARM',
]);
const INFO_ONLY_RULES = new Set(['COOKIE_401_REFRESH']);

function classifyRuleSeverity(rule) {
  const r = String(rule || '').toUpperCase();
  if (CRITICAL_ALARM_RULES.has(r)) return 'critical';
  if (INFO_ONLY_RULES.has(r)) return 'info';
  return 'warning';
}

function safeExternalDnsLookup(hostname, options, callback) {
  let opts = options;
  let cb = callback;
  if (typeof opts === 'function') {
    cb = opts;
    opts = {};
  }
  const wantAll = Boolean(opts && opts.all);
  externalDnsLookup(hostname, opts, (err, address, family) => {
    if (err) return cb(err);
    if (wantAll && Array.isArray(address)) {
      const pub = address.filter((item) => item && !isPrivateIpv4(item.address));
      if (!pub.length) return cb(new Error(`SSRF blocked: private IP resolved for ${hostname}`));
      return cb(null, pub);
    }
    if (isPrivateIpv4(address)) {
      return cb(new Error(`SSRF blocked: private IP ${address} for ${hostname}`));
    }
    return cb(null, address, family || 4);
  });
}

function sendBarkAlert({ title, body, severity = 'critical', sound = '', group = 'MuseAI', url = '' } = {}) {
  return new Promise((resolve) => {
    const cfg = state.autoHeal;
    const key = String(cfg.bark_key || '').trim();
    if (!key) return resolve({ ok: false, error: 'Chưa cấu hình Bark Key' });
    if (!/^[A-Za-z0-9_-]{8,128}$/.test(key)) {
      return resolve({ ok: false, error: 'Bark Key không hợp lệ' });
    }
    const isCrit = severity === 'critical';
    const chosenSound = validateBarkSound(sound || (isCrit ? (cfg.bark_sound || 'alarm') : 'bell'));
    const payload = {
      device_key: key,
      title: String(title || '🚨 MuseAI Hub Cảnh báo').slice(0, 160),
      body: String(body || '').slice(0, 1800),
      group: String(group || (isCrit ? 'MuseAI-Alarm' : 'MuseAI-Warn')),
      sound: chosenSound,
      level: isCrit ? 'critical' : 'timeSensitive',
      isArchive: 1,
      url: url || `${PUBLIC_BASE}/admin`,
    };
    if (isCrit) {
      payload.volume = 10;
      payload.call = 1; // Continuous 30s alarm ringtone on iOS Bark
    }
    const postData = JSON.stringify(payload);
    // Hard-locked HTTPS-only outbound push to api.day.app with private-IP DNS guard (blocks SSRF)
    const req = https.request(
      {
        hostname: BARK_ALLOWED_HOST,
        port: 443,
        path: '/push',
        method: 'POST',
        timeout: 10000,
        lookup: safeExternalDnsLookup,
        headers: {
          'Content-Type': 'application/json; charset=utf-8',
          'Content-Length': Buffer.byteLength(postData),
        },
      },
      (resp) => {
        let raw = '';
        resp.on('data', (chunk) => { raw += chunk; });
        resp.on('end', () => {
          try {
            const j = JSON.parse(raw || '{}');
            const ok = resp.statusCode >= 200 && resp.statusCode < 300 && (j.code === 200 || j.code === undefined);
            resolve({ ok, code: j.code || resp.statusCode, message: j.message || raw.slice(0, 120) });
          } catch (_) {
            resolve({ ok: resp.statusCode >= 200 && resp.statusCode < 300, code: resp.statusCode, message: raw.slice(0, 120) });
          }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve({ ok: false, error: 'Bark timeout' }); });
    req.on('error', (e) => resolve({ ok: false, error: e.message }));
    req.write(postData);
    req.end();
  });
}

async function discoverTelegramChatId() {
  const cfg = state.autoHeal;
  if (!cfg.telegram_bot_token) return { ok: false, error: 'Chưa có Bot Token' };
  const upd = await telegramApiRequest(cfg.telegram_bot_token, 'getUpdates');
  if (!upd || !upd.ok || !Array.isArray(upd.result)) {
    return { ok: false, error: (upd && (upd.description || upd.error)) || 'Lỗi gọi getUpdates' };
  }
  for (let i = upd.result.length - 1; i >= 0; i--) {
    const u = upd.result[i];
    const msg = u && (u.message || u.edited_message || u.channel_post || (u.my_chat_member && u.my_chat_member.chat ? { chat: u.my_chat_member.chat } : null));
    const chatId = msg && msg.chat && msg.chat.id !== undefined ? String(msg.chat.id) : '';
    if (chatId) {
      cfg.telegram_chat_id = chatId;
      await saveAutoHealConfig();
      return { ok: true, chat_id: chatId, title: msg.chat.username || msg.chat.first_name || msg.chat.title || chatId };
    }
  }
  return { ok: false, error: 'Chưa thấy tin nhắn nào — hãy nhắn /start cho bot Telegram rồi bấm lại' };
}

async function sendTelegramAlert(text) {
  const cfg = state.autoHeal;
  if (!cfg.telegram_bot_token) return false;
  if (!cfg.telegram_chat_id) {
    const disc = await discoverTelegramChatId();
    if (!disc.ok) return false;
  }
  const r = await telegramApiRequest(cfg.telegram_bot_token, 'sendMessage', {
    chat_id: cfg.telegram_chat_id,
    text: String(text || '').slice(0, 3800),
    disable_web_page_preview: true,
  });
  return Boolean(r && r.ok);
}

async function recordHealEvent(cid, rule, action, message, notifyTg = true, severityOverride = null) {
  const sev = severityOverride || classifyRuleSeverity(rule);
  let tgSent = false;
  let barkSent = false;
  const icon = sev === 'critical' ? '🚨' : (sev === 'warning' ? '⚠️' : '🛡️');
  if (notifyTg) {
    tgSent = await sendTelegramAlert(`${icon} [MuseAI ${sev === 'critical' ? 'BÁO ĐỘNG' : 'Auto-Heal'}]\nMáy: ${cid}\nSự cố: ${rule}\nXử lý: ${action}\nChi tiết: ${message}`);
    if (sev !== 'info' && state.autoHeal.bark_key) {
      const br = await sendBarkAlert({
        title: `${icon} [${cid}] ${rule}`,
        body: `${action}: ${message}`,
        severity: sev,
      });
      barkSent = Boolean(br && br.ok);
    }
  }
  state.autoHealLogs.push({
    ts: nowSec(),
    client_id: cid,
    rule,
    action,
    message,
    severity: sev,
    tg_sent: tgSent,
    bark_sent: barkSent,
  });
  if (state.autoHealLogs.length > 80) {
    state.autoHealLogs.splice(0, state.autoHealLogs.length - 80);
  }
  console.log(`[AutoHeal] ${cid} | ${rule} (${sev}) -> ${action}: ${message} (tg=${tgSent}, bark=${barkSent})`);
}

function getHealRuntime(cid) {
  let rt = state.autoHealRuntime.get(cid);
  if (!rt) {
    rt = {
      zero_vpm_since: 0,
      save_stuck_since: 0,
      stopped_since: 0,
      offline_alerted: false,
      last_vpn_fix: 0,
      last_disk_fix: 0,
      last_start_fix: 0,
      last_stuck_alert: 0,
      last_stall_stage1: 0,
      restart_timestamps: [],
      last_action: '',
      last_reason: '',
    };
    state.autoHealRuntime.set(cid, rt);
  }
  return rt;
}

function isNodeAutoHealActive(cid) {
  const cfg = state.autoHeal;
  if (!cfg.enabled) return false;
  if (cfg.paused_nodes && cfg.paused_nodes[cid]) return false;
  return cfg.node_enabled && cfg.node_enabled[cid] === true;
}

let _lastTgDiscoverTry = 0;
async function runAutoHealTick() {
  const cfg = state.autoHeal;
  const now = nowSec();

  // Auto-discover Telegram chat_id once user messages the bot
  if (cfg.telegram_bot_token && !cfg.telegram_chat_id && now - _lastTgDiscoverTry >= 60) {
    _lastTgDiscoverTry = now;
    const disc = await discoverTelegramChatId();
    if (disc.ok) {
      await sendTelegramAlert(`✅ Đã kết nối Bot Auto-Heal MuseAI Hub (chat_id=${disc.chat_id}).\nHệ thống sẽ tự giám sát 24/7 và báo về đây khi có sự cố hoặc tự sửa lỗi.`);
    }
  }

  if (!cfg.enabled) return;

  // Count healthy accounts and reachable HTTP-401 cookie-expired accounts
  cleanupExpiredLeases(now);
  let aliveCount = 0;
  let expired401Count = 0;
  let refreshable401Count = 0;
  for (const a of state.accounts.values()) {
    if (isAccountHealthy(a, now, true)) aliveCount++;
    else if (isCookieExpiredLock(a)) {
      expired401Count++;
      if (isRefreshableExpired401(a)) refreshable401Count++;
    }
  }

  // 0) Auto-Refresh HTTP-401 expired cookies (0-Chrome) delegated to the lowest-CPU online v1.3.23+ workstation
  //    Skip domains with broken OTP inbox (e.g. @monteam.net) so Watchdog never loops 0/250 every 30 minutes.
  const refEnabled = cfg.auto_refresh_401_enabled !== false;
  const refThresh = Math.max(5, parseInt(cfg.auto_refresh_401_threshold, 10) || 20);
  const refCool = Math.max(180, parseInt(cfg.auto_refresh_401_cooldown_s, 10) || 900);
  if (refEnabled && refreshable401Count >= refThresh && now - (state.lastAutoRefresh401 || 0) >= refCool) {
    const bestCid = pickBestRefreshNode(now);
    if (bestCid) {
      state.lastAutoRefresh401 = now;
      enqueueRemoteCommandForNode(bestCid, 'refresh_expired_cookies', {
        params: { threads: 60, max_count: 250 },
        issued_by: 'auto_heal',
      });
      const skippedCnt = expired401Count - refreshable401Count;
      const skipNote = skippedCnt > 0 ? ` (bỏ qua ${skippedCnt} TK ${UNREACHABLE_OTP_DOMAINS.join(',')})` : '';
      await recordHealEvent(
        bestCid,
        'COOKIE_401_REFRESH',
        'refresh_expired_cookies',
        `Phát hiện ${refreshable401Count} TK 401 khả dụng >= ${refThresh}${skipNote} -> tự giao máy ${bestCid} lấy lại cookie 0-Chrome.`
      );
    }
  }

  for (const [cid, n] of state.remoteNodes.entries()) {
    if (!isNodeAutoHealActive(cid)) continue;
    const rt = getHealRuntime(cid);
    const age = now - (n.last_seen || 0);
    const u = n.ui_state || {};
    const c = n.capacity || {};
    rt.restart_timestamps = rt.restart_timestamps.filter((t) => now - t < 3600);

    // 1) Offline / crash detection
    if (age >= (cfg.offline_alert_minutes || 3) * 60) {
      if (!rt.offline_alerted) {
        rt.offline_alerted = true;
        rt.last_action = 'alert_offline';
        rt.last_reason = `Mất kết nối ${Math.round(age / 60)} phút`;
        await recordHealEvent(cid, 'OFFLINE', 'alert', `Máy mất kết nối Hub ${Math.round(age / 60)} phút (tắt app / mất mạng / treo Windows). Dùng Chay_MESUAI_247.bat để tự mở lại khi crash.`);
      }
      continue;
    } else if (rt.offline_alerted && age <= 20) {
      rt.offline_alerted = false;
      await recordHealEvent(cid, 'RECOVERED', 'online', `Máy đã online trở lại (v${n.version || '?'}).`);
    }

    if (age > 20) continue; // transiently stale, wait next tick

    // 2) Low disk auto-cleanup (< min_disk_gb on app_data or system_temp)
    const dApp = Number(c.disk_free_app_gb);
    const dTmp = Number(c.disk_free_temp_gb);
    const dOut = Number(c.disk_free_out_gb);
    const lowDisks = [];
    if (Number.isFinite(dApp) && dApp > 0 && dApp < cfg.min_disk_gb) lowDisks.push(`app_data=${dApp}GB`);
    if (Number.isFinite(dTmp) && dTmp > 0 && dTmp < cfg.min_disk_gb) lowDisks.push(`temp=${dTmp}GB`);
    if (lowDisks.length > 0 && now - rt.last_disk_fix >= 900) {
      rt.last_disk_fix = now;
      rt.last_action = 'cleanup_disk';
      rt.last_reason = `Ổ sắp đầy (${lowDisks.join(', ')})`;
      enqueueRemoteCommandForNode(cid, 'cleanup_disk', { issued_by: 'auto_heal' });
      await recordHealEvent(cid, 'LOW_DISK', 'cleanup_disk', `Ổ trống thấp (${lowDisks.join(', ')}) -> tự chạy dọn temp/cache/media mồ côi.`);
    }

    // 2b) Disk-Guard: khi ổ lưu video đích sắp đầy và KHÔNG còn ổ dự phòng spillover (hoặc tụt <= 10 GB khẩn cấp)
    // -> tự dừng lịch sự + nhả SP về DB + tạm ngưng Auto-Heal máy này + báo Telegram (không để tràn ngược sang NVMe D: / lỗi 507!)
    const outGuardGb = Math.max(5.0, Number(cfg.out_disk_guard_gb || 16.0));
    const noSpillover = c.has_spillover_drive === false;
    const criticalOutDisk = u.running && Number.isFinite(dOut) && dOut > 0 && ((noSpillover && dOut <= outGuardGb) || dOut <= 10.0);
    if (criticalOutDisk) {
      rt.last_disk_fix = now;
      rt.last_action = 'stop_batch_disk_guard';
      rt.last_reason = `Disk-Guard: ổ đích ${c.out_dir || '?'} còn ${dOut}GB`;
      state.autoHeal.paused_nodes[cid] = now;
      await saveAutoHealConfig();
      enqueueRemoteCommandForNode(cid, 'stop_batch', { force: false, issued_by: 'auto_heal' });
      await recordHealEvent(
        cid,
        'OUT_DISK_GUARD',
        'stop_batch',
        `Ổ đích ${c.out_dir || '?'} chỉ còn ${dOut} GB trống (${noSpillover ? 'không còn ổ dự phòng spillover' : 'mức khẩn cấp <=10GB'}) -> tự dừng lịch sự, nhả SP chờ về DB và tạm khóa Auto-Heal để tránh đầy cứng/507. Dọn ổ xong bấm Chạy lại!`
      );
      continue;
    } else if (Number.isFinite(dOut) && dOut > 0 && dOut < cfg.min_disk_gb && now - rt.last_disk_fix >= 1200) {
      rt.last_disk_fix = now;
      await recordHealEvent(cid, 'LOW_OUT_DISK', 'alert', `Ổ lưu video (${c.out_dir || '?'}) chỉ còn ${dOut} GB trống — hãy dọn hoặc đổi thư mục xuất!`);
    }

    // 3) Stuck save queue / HDD hang detection (alert without killing data/media!)
    const saveRunning = Number(c.save_running || 0);
    if (saveRunning >= cfg.save_queue_stuck_threshold) {
      if (!rt.save_stuck_since) rt.save_stuck_since = now;
      if (now - rt.save_stuck_since >= 180 && now - rt.last_stuck_alert >= 1200) {
        rt.last_stuck_alert = now;
        rt.last_action = 'alert_save_stuck';
        rt.last_reason = `Kẹt ${saveRunning} job lưu`;
        await recordHealEvent(
          cid,
          'SAVE_QUEUE_STUCK',
          'alert',
          `Đang kẹt ${saveRunning} job lưu/ghép ra ${c.out_dir || '?'} suốt ${Math.round((now - rt.save_stuck_since) / 60)}p (nghi đơ ổ đĩa). Giữ nguyên app không tự tắt để bảo toàn clip trong ssd_stage & data/media!`
        );
      }
      continue;
    } else {
      rt.save_stuck_since = 0;
    }

    // 4) ProtonVPN tunnel drop or 429 storm auto-reconnect
    // Chỉ reconnect khi MẤT HẲN local_vpn (rơi về hub_proxy) hoặc tụt >= 50% số tunnel (VD <= 1/4, <= 2/5) liên tục >= 90s.
    // KHÔNG xé sập 3/4 hoặc 4/5 tunnel đang chạy ngon lành!
    const expVpn = Number(c.expected_vpn_tunnels || 0);
    const curPxCnt = Number(c.proxy_count || 0);
    const rate429 = Number(c.rate_429_5m || 0);
    const fail5m = Number(c.fail_5m || 0);
    const lostLocalVpn = expVpn >= 1 && c.proxy_mode !== 'local_vpn';
    const severeDrop = expVpn >= 2 && c.proxy_mode === 'local_vpn' && curPxCnt <= Math.floor(expVpn / 2);
    const vpnDroppedNow = lostLocalVpn || severeDrop;
    if (vpnDroppedNow) {
      if (!rt.vpn_bad_since) rt.vpn_bad_since = now;
    } else {
      rt.vpn_bad_since = 0;
    }
    const vpnDropped = vpnDroppedNow && rt.vpn_bad_since > 0 && now - rt.vpn_bad_since >= 90;
    const storm429 = c.proxy_mode === 'local_vpn' && rate429 >= 0.45 && fail5m >= 40;
    if ((vpnDropped || storm429) && now - rt.last_vpn_fix >= 900) {
      rt.last_vpn_fix = now;
      rt.vpn_bad_since = 0;
      rt.last_action = 'reconnect_vpn';
      const why = vpnDropped
        ? (lostLocalVpn
            ? `Mất local VPN (rơi về ${c.proxy_mode || 'hub_proxy'}, kỳ vọng ${expVpn} tunnel)`
            : `Tụt nặng tunnel VPN (${curPxCnt}/${expVpn})`)
        : `Bão HTTP 429 (${Math.round(rate429 * 100)}% / ${fail5m} lỗi 5p)`;
      rt.last_reason = why;
      enqueueRemoteCommandForNode(cid, 'reconnect_vpn', { issued_by: 'auto_heal' });
      await recordHealEvent(cid, 'VPN_DEGRADED', 'reconnect_vpn', `${why} -> tự kết nối lại Multi-Tunnel ProtonVPN.`);
    }

    // Account-pool guard: if Hub has < min_alive_accounts, do NOT restart/start machines (just waiting for cooldowns!)
    if (aliveCount < cfg.min_alive_accounts) {
      rt.zero_vpm_since = 0;
      rt.stopped_since = 0;
      continue;
    }

    // 5) Unexpectedly stopped while Hub has healthy accounts
    if (n.ui_connected && !u.running) {
      if (!rt.stopped_since) rt.stopped_since = now;
      if (now - rt.stopped_since >= 120 && now - rt.last_start_fix >= 300) {
        rt.last_start_fix = now;
        rt.stopped_since = 0;
        const thr = Number(u.threads) || 100;
        rt.last_action = 'start_batch';
        rt.last_reason = `Dừng bất ngờ (Hub còn ${aliveCount} TK)`;
        enqueueRemoteCommandForNode(cid, 'start_batch', {
          params: { threads: thr, auto_load: true, skip_check_clips: true },
          issued_by: 'auto_heal',
        });
        await recordHealEvent(cid, 'BATCH_STOPPED', 'start_batch', `Batch dừng ngoài ý muốn trong khi Hub còn ${aliveCount} TK sống -> tự tải SP & chạy lại (${thr} luồng).`);
      }
      continue;
    } else {
      rt.stopped_since = 0;
    }

    // 6) Frozen / 0 vid/p stall detection while running & Hub has plenty of accounts
    const vpm = Number(c.goodput_vpm || 0);
    const ok5m = c.ok_5m !== undefined ? Number(c.ok_5m) : (vpm > 0 ? 1 : 0);
    const batchAge = Number(u.batch_elapsed_s || 0);
    if (u.running && n.uptime_s > 240 && batchAge > 240 && vpm < 0.5 && ok5m === 0) {
      if (!rt.zero_vpm_since) rt.zero_vpm_since = now;
      const stalledMin = (now - rt.zero_vpm_since) / 60;
      if (stalledMin >= cfg.zero_vpm_minutes) {
        if (now - rt.last_stall_stage1 >= cfg.zero_vpm_minutes * 60 * 2.5) {
          // Stage 1: reconnect VPN (if local_vpn) or reload UI + restart batch
          rt.last_stall_stage1 = now;
          rt.zero_vpm_since = now; // reset timer to observe Stage 1 effect for another zero_vpm_minutes
          if (c.proxy_mode === 'local_vpn' || expVpn >= 1) {
            rt.last_action = 'reconnect_vpn';
            rt.last_reason = `0 vid/p ${Math.round(stalledMin)}p (bậc 1: nối lại VPN)`;
            enqueueRemoteCommandForNode(cid, 'reconnect_vpn', { issued_by: 'auto_heal' });
            await recordHealEvent(cid, 'ZERO_VPM_STAGE1', 'reconnect_vpn', `0 vid/p liên tục ${Math.round(stalledMin)}p dù Hub còn ${aliveCount} TK -> bậc 1: tự nối lại VPN.`);
          } else {
            rt.last_action = 'reload_ui';
            rt.last_reason = `0 vid/p ${Math.round(stalledMin)}p (bậc 1: reload UI)`;
            enqueueRemoteCommandForNode(cid, 'reload_ui', { issued_by: 'auto_heal' });
            await recordHealEvent(cid, 'ZERO_VPM_STAGE1', 'reload_ui', `0 vid/p liên tục ${Math.round(stalledMin)}p dù Hub còn ${aliveCount} TK -> bậc 1: tải lại giao diện.`);
          }
        } else if (rt.restart_timestamps.length < cfg.max_restarts_per_hour) {
          // Stage 2: still 0 vid/p after Stage 1 -> clean restart with auto_start
          rt.restart_timestamps.push(now);
          rt.zero_vpm_since = 0;
          const thr = Number(u.threads) || 100;
          rt.last_action = 'restart_app';
          rt.last_reason = `0 vid/p sau bậc 1 -> restart (${rt.restart_timestamps.length}/${cfg.max_restarts_per_hour}h)`;
          enqueueRemoteCommandForNode(cid, 'restart_app', {
            auto_start: { threads: thr, auto_load: true, skip_check_clips: true },
            stop_first: true,
            force: true,
            issued_by: 'auto_heal',
          });
          await recordHealEvent(cid, 'ZERO_VPM_STAGE2', 'restart_app', `Vẫn 0 vid/p sau bước cứu bậc 1 (Hub còn ${aliveCount} TK) -> tự khởi động lại MuseAI & tự chạy lại (${thr} luồng).`);
        }
      }
    } else {
      rt.zero_vpm_since = 0;
    }
  }
}

setInterval(() => {
  runAutoHealTick().catch((e) => console.error('[AutoHeal] Tick error:', e && e.message ? e.message : e));
}, 30000);

app.get('/admin/autoheal', monitorAuth, (_req, res) => {
  const cfg = state.autoHeal;
  const runtime = {};
  for (const [cid, rt] of state.autoHealRuntime.entries()) {
    runtime[cid] = {
      active: isNodeAutoHealActive(cid),
      paused: Boolean(cfg.paused_nodes && cfg.paused_nodes[cid]),
      zero_vpm_sec: rt.zero_vpm_since ? Math.round(nowSec() - rt.zero_vpm_since) : 0,
      restarts_1h: rt.restart_timestamps.length,
      last_action: rt.last_action,
      last_reason: rt.last_reason,
    };
  }
  return res.json({
    ok: true,
    config: {
      enabled: cfg.enabled,
      telegram_bot_token_set: Boolean(cfg.telegram_bot_token),
      telegram_bot_token_masked: cfg.telegram_bot_token ? `${cfg.telegram_bot_token.slice(0, 10)}...${cfg.telegram_bot_token.slice(-6)}` : '',
      telegram_chat_id: cfg.telegram_chat_id || '',
      bark_key_set: Boolean(cfg.bark_key),
      bark_key_masked: cfg.bark_key ? `${cfg.bark_key.slice(0, 4)}...${cfg.bark_key.slice(-4)}` : '',
      bark_server: cfg.bark_server || 'https://api.day.app',
      bark_sound: cfg.bark_sound || 'alarm',
      min_alive_accounts: cfg.min_alive_accounts,
      zero_vpm_minutes: cfg.zero_vpm_minutes,
      max_restarts_per_hour: cfg.max_restarts_per_hour,
      min_disk_gb: cfg.min_disk_gb,
      save_queue_stuck_threshold: cfg.save_queue_stuck_threshold,
      offline_alert_minutes: cfg.offline_alert_minutes,
      auto_refresh_401_enabled: cfg.auto_refresh_401_enabled !== false,
      node_enabled: cfg.node_enabled || {},
      paused_nodes: cfg.paused_nodes || {},
    },
    runtime,
    logs: state.autoHealLogs.slice(-30).reverse(),
  });
});

app.post('/admin/autoheal/config', adminAuth, async (req, res) => {
  const b = req.body || {};
  if (b.node_toggle && typeof b.node_toggle === 'object' && b.node_toggle.client_id) {
    const cid = sanitizeClientId(b.node_toggle.client_id);
    if (!cid) return res.status(400).json({ ok: false, detail: 'client_id không hợp lệ' });
    const on = Boolean(b.node_toggle.enabled);
    state.autoHeal.node_enabled[cid] = on;
    if (on) delete state.autoHeal.paused_nodes[cid];
    else state.autoHeal.paused_nodes[cid] = nowSec();
  }
  const patch = Object.assign({}, b);
  delete patch.node_toggle;
  // Don't overwrite token/key with blank unless explicitly cleared
  if (patch.telegram_bot_token === '') delete patch.telegram_bot_token;
  if (patch.bark_key === '') delete patch.bark_key;
  const applied = applyAutoHealConfigPatch(patch);
  if (!applied.ok) {
    return res.status(400).json({ ok: false, detail: applied.error });
  }
  await saveAutoHealConfig();
  return res.json({
    ok: true,
    enabled: state.autoHeal.enabled,
    telegram_chat_id: state.autoHeal.telegram_chat_id,
    bark_key_set: Boolean(state.autoHeal.bark_key),
  });
});

app.post('/admin/autoheal/test-bark', adminAuth, async (req, res) => {
  const b = req.body || {};
  if (b.bark_server && String(b.bark_server).trim().replace(/\/+$/, '').toLowerCase() !== `https://${BARK_ALLOWED_HOST}`) {
    return res.status(400).json({ ok: false, detail: `Chặn SSRF: chỉ cho phép https://${BARK_ALLOWED_HOST}.` });
  }
  if (b.bark_key && String(b.bark_key).trim()) {
    const parsed = parseBarkInput(b.bark_key);
    if (parsed.error) return res.status(400).json({ ok: false, detail: parsed.error });
    state.autoHeal.bark_key = parsed.key;
    state.autoHeal.bark_server = `https://${BARK_ALLOWED_HOST}`;
    await saveAutoHealConfig();
  }
  if (b.bark_sound && String(b.bark_sound).trim()) {
    state.autoHeal.bark_sound = validateBarkSound(b.bark_sound);
    await saveAutoHealConfig();
  }
  if (!state.autoHeal.bark_key) {
    return res.status(400).json({ ok: false, detail: 'Chưa nhập Bark Key (cài app Bark trên iPhone rồi dán Key vào ô Bark)' });
  }
  const sev = b.critical === false ? 'warning' : 'critical';
  const r = await sendBarkAlert({
    title: `🚨 [MuseAI Hub] Test Báo Động ${sev === 'critical' ? 'KHẨN CẤP (30s)' : 'Cảnh báo'}`,
    body: `Kết nối Bark iOS thành công! Host: ${PUBLIC_BASE} · ${state.accounts.size} TK. Khi có sự cố nặng, iPhone sẽ tự hú chuông + rung xuyên Im lặng.`,
    severity: sev,
  });
  if (!r || !r.ok) {
    return res.status(400).json({ ok: false, detail: `Gửi Bark thất bại: ${(r && (r.error || r.message)) || 'unknown'}` });
  }
  return res.json({ ok: true, severity: sev, bark_server: `https://${BARK_ALLOWED_HOST}`, sound: state.autoHeal.bark_sound });
});

app.post('/admin/autoheal/alarm', adminAuth, async (req, res) => {
  const b = req.body || {};
  const cid = String(b.client_id || 'FLEET').trim();
  const rule = String(b.rule || 'CRITICAL_ALARM').trim();
  const action = String(b.action || 'alert').trim();
  const message = String(b.message || 'Phát hiện sự cố nghiêm trọng trên hệ thống MuseAI').trim();
  const sev = b.severity === 'warning' ? 'warning' : (b.severity === 'info' ? 'info' : 'critical');
  await recordHealEvent(cid, rule, action, message, true, sev);
  const last = state.autoHealLogs[state.autoHealLogs.length - 1] || {};
  return res.json({ ok: true, severity: sev, tg_sent: Boolean(last.tg_sent), bark_sent: Boolean(last.bark_sent) });
});

app.post('/admin/autoheal/test-telegram', adminAuth, async (req, res) => {
  const b = req.body || {};
  if (b.telegram_bot_token && String(b.telegram_bot_token).trim()) {
    state.autoHeal.telegram_bot_token = String(b.telegram_bot_token).trim();
    await saveAutoHealConfig();
  }
  if (b.telegram_chat_id && String(b.telegram_chat_id).trim()) {
    state.autoHeal.telegram_chat_id = String(b.telegram_chat_id).trim();
    await saveAutoHealConfig();
  }
  let discovered = null;
  if (!state.autoHeal.telegram_chat_id || b.discover) {
    discovered = await discoverTelegramChatId();
    if (!discovered.ok && !state.autoHeal.telegram_chat_id) {
      return res.status(400).json({ ok: false, detail: discovered.error });
    }
  }
  const ok = await sendTelegramAlert(`✅ [MuseAI Hub] Test Telegram Auto-Heal thành công!\nHost: ${PUBLIC_BASE}\nTài khoản: ${state.accounts.size} | Proxy Hub: ${state.proxyPool.length}`);
  if (!ok) return res.status(400).json({ ok: false, detail: 'Gửi tin nhắn Telegram thất bại — kiểm tra Bot Token / Chat ID' });
  return res.json({ ok: true, chat_id: state.autoHeal.telegram_chat_id, discovered });
});

app.post('/api/hub/remote/checkin', hubAuth, (req, res) => {
  const b = req.body || {};
  const cid = sanitizeClientId(b.client_id || req.headers['x-client-id']);
  if (!cid) return res.status(400).json({ detail: 'Thiếu hoặc sai định dạng client_id' });
  const now = nowSec();
  const ip = getRealClientIp(req);
  const prev = state.remoteNodes.get(cid) || {};
  state.remoteNodes.set(cid, {
    client_id: cid,
    computer_name: String(b.computer_name || prev.computer_name || cid),
    version: String(b.version || prev.version || ''),
    pid: Number(b.pid || prev.pid || 0),
    uptime_s: Number(b.uptime_s || 0),
    ip,
    last_seen: now,
    ui_connected: Boolean(b.ui_connected),
    ui_state: b.ui_state && typeof b.ui_state === 'object' ? b.ui_state : (prev.ui_state || {}),
    capacity: b.capacity && typeof b.capacity === 'object' ? b.capacity : (prev.capacity || {}),
  });
  registerClientActivity(cid, ip, 'remote_checkin');
  // Auto-arm Auto-Heal for machines actively running unless explicitly turned off by admin
  if (b.ui_state && b.ui_state.running === true && state.autoHeal.node_enabled[cid] === undefined) {
    state.autoHeal.node_enabled[cid] = true;
    saveAutoHealConfig().catch(() => {});
  }

  const q = state.remoteCmdQueues.get(cid) || [];
  let cmds = [];
  if (q.length > 0) {
    cmds = q.filter((c) => now - (c.created_at || 0) <= 180);
    state.remoteCmdQueues.delete(cid);
  }
  return res.json({ ok: true, commands: cmds, server_time: now });
});

app.post('/api/hub/remote/ack', hubAuth, (req, res) => {
  const b = req.body || {};
  const cid = sanitizeClientId(b.client_id || req.headers['x-client-id']);
  const now = nowSec();
  if (cid) {
    const node = state.remoteNodes.get(cid);
    if (node) {
      node.last_seen = now;
      if (b.ui_state && typeof b.ui_state === 'object') node.ui_state = b.ui_state;
    }
  }
  if (b.cmd_id) {
    state.remoteHistory.push({
      cmd_id: String(b.cmd_id),
      client_id: cid || 'unknown',
      action: String(b.action || ''),
      ok: Boolean(b.ok),
      message: String(b.message || ''),
      result: b.result ?? null,
      acked_at: now,
    });
    if (state.remoteHistory.length > 100) {
      state.remoteHistory.splice(0, state.remoteHistory.length - 100);
    }
    if (String(b.action || '') === 'refresh_expired_cookies') {
      const icon = b.ok ? '✅' : '⚠️';
      sendTelegramAlert(`${icon} [MuseAI Auto-Refresh 401]\nMáy: ${cid || 'unknown'}\nKết quả: ${String(b.message || 'Xong')}`).catch(() => {});
    }
  }
  return res.json({ ok: true });
});

app.get('/admin/remote/nodes', monitorAuth, (_req, res) => {
  const now = nowSec();
  cleanupExpiredLeases(now);
  const leaseCounts = new Map();
  for (const list of state.activeLeases.values()) {
    for (const l of list) {
      const cid = l.client_id || '';
      if (cid) leaseCounts.set(cid, (leaseCounts.get(cid) || 0) + 1);
    }
  }
  const seen = new Set();
  const nodes = [];
  for (const [cid, n] of state.remoteNodes.entries()) {
    seen.add(cid);
    const age = Math.max(0, Math.round(now - (n.last_seen || 0)));
    const online = age <= 18;
    nodes.push({
      client_id: cid,
      computer_name: n.computer_name || cid,
      version: n.version || '',
      ip: n.ip || '',
      pid: n.pid || 0,
      uptime_s: n.uptime_s || 0,
      last_seen_ago_s: age,
      online,
      remote_ready: online,
      ui_connected: online && Boolean(n.ui_connected),
      ui_state: n.ui_state || {},
      capacity: n.capacity || {},
      active_leases: leaseCounts.get(cid) || 0,
      pending_commands: (state.remoteCmdQueues.get(cid) || []).length,
      auto_heal_active: isNodeAutoHealActive(cid),
      auto_heal_paused: Boolean(state.autoHeal.paused_nodes && state.autoHeal.paused_nodes[cid]),
    });
  }
  // Include legacy clients (e.g. v1.3.13) that are leasing accounts but haven't checked in via remote relay yet
  for (const [cid, c] of state.clients.entries()) {
    if (seen.has(cid)) continue;
    const age = Math.max(0, Math.round(now - (c.last_seen || 0)));
    if (age > 900) continue;
    nodes.push({
      client_id: cid,
      computer_name: cid,
      version: '<1.3.16',
      ip: c.ip || '',
      pid: 0,
      uptime_s: 0,
      last_seen_ago_s: age,
      online: age <= 90,
      remote_ready: false,
      ui_connected: false,
      ui_state: {},
      capacity: {},
      active_leases: leaseCounts.get(cid) || 0,
      pending_commands: 0,
    });
  }
  nodes.sort((a, b) => Number(b.remote_ready) - Number(a.remote_ready) || Number(b.online) - Number(a.online) || a.client_id.localeCompare(b.client_id));
  return res.json({
    ok: true,
    server_time: now,
    nodes,
    recent_results: state.remoteHistory.slice(-20).reverse(),
  });
});

app.post('/admin/remote/command', adminAuth, async (req, res) => {
  const b = req.body || {};
  const action = String(b.action || '').trim().toLowerCase();
  if (!REMOTE_ALLOWED_ACTIONS.has(action)) {
    return res.status(400).json({ detail: `Lệnh không hợp lệ: '${action}'` });
  }
  const targetRaw = String(b.client_id || '').trim();
  if (!targetRaw) return res.status(400).json({ detail: 'Thiếu client_id (hoặc "ALL")' });

  const now = nowSec();
  let targets = [];
  if (targetRaw.toUpperCase() === 'ALL') {
    for (const [cid, n] of state.remoteNodes.entries()) {
      if (now - (n.last_seen || 0) <= 18) targets.push(cid);
    }
    if (targets.length === 0) {
      return res.status(400).json({ detail: 'Không có máy trạm v1.3.16+ nào đang online để gửi lệnh' });
    }
  } else {
    targets = [targetRaw];
  }

  const params = b.params && typeof b.params === 'object' ? b.params : {};
  const autoStart = b.auto_start && typeof b.auto_start === 'object' ? b.auto_start : null;
  const issued = [];
  let healCfgDirty = false;
  for (const cid of targets) {
    if (action === 'stop_batch' || action === 'shutdown_app') {
      state.autoHeal.paused_nodes[cid] = now;
      healCfgDirty = true;
    } else if (action === 'start_batch') {
      delete state.autoHeal.paused_nodes[cid];
      if (state.autoHeal.node_enabled[cid] === undefined) state.autoHeal.node_enabled[cid] = true;
      healCfgDirty = true;
    }
    issued.push(enqueueRemoteCommandForNode(cid, action, {
      params,
      auto_start: autoStart,
      stop_first: Boolean(b.stop_first),
      force: Boolean(b.force),
      issued_by: 'admin',
    }));
  }
  if (healCfgDirty) saveAutoHealConfig().catch(() => {});

  const waitMs = Math.max(0, Math.min(18000, parseInt(b.wait_ms || '0', 10) || 0));
  const acks = {};
  if (waitMs > 0) {
    const deadline = Date.now() + waitMs;
    const wantedIds = new Set(issued.map((c) => c.id));
    while (Date.now() < deadline && Object.keys(acks).length < wantedIds.size) {
      for (let i = state.remoteHistory.length - 1; i >= 0; i--) {
        const h = state.remoteHistory[i];
        if (wantedIds.has(h.cmd_id) && !acks[h.client_id]) {
          acks[h.client_id] = h;
        }
      }
      if (Object.keys(acks).length >= wantedIds.size) break;
      await new Promise((r) => setTimeout(r, 250));
    }
  }

  return res.json({
    ok: true,
    action,
    targets,
    commands: issued,
    acks,
  });
});

// ==================== CENTRALIZED VPN LEASE POOL ====================
const VPN_DEFAULT_TTL_SEC = 120;
const VPN_MAX_TTL_SEC = 300;
const VPN_DEFAULT_COOLDOWN_SEC = 190;
const HUB_VPN_MAX_PER_CLIENT = Math.max(1, Math.min(20, parseInt(process.env.HUB_VPN_MAX_PER_CLIENT || '6', 10) || 6));
const HUB_VPN_MAX_GLOBAL = Math.max(1, Math.min(30, parseInt(process.env.HUB_VPN_MAX_GLOBAL || '18', 10) || 18));
const HUB_VPN_MAX_PER_ACCOUNT = Math.max(1, Math.min(10, parseInt(process.env.HUB_VPN_MAX_PER_ACCOUNT || '9', 10) || 9));
const HUB_VPN_MAX_PER_CLIENT_ACCOUNT = Math.max(1, Math.min(10, parseInt(process.env.HUB_VPN_MAX_PER_CLIENT_ACCOUNT || '3', 10) || 3));

function normClientId(raw) {
  return String(raw || '').trim().toLowerCase();
}

function pruneVpnLeases(now) {
  for (const [key, lease] of state.vpnLeases.entries()) {
    if (!lease || (lease.expires_at || 0) <= now) {
      state.vpnLeases.delete(key);
    }
  }
  for (const [key, cd] of state.vpnCooldowns.entries()) {
    if (!cd || (cd.until || 0) <= now) {
      state.vpnCooldowns.delete(key);
    }
  }
}

function normVpnName(raw) {
  return String(raw || '').trim().toLowerCase();
}

function vpnAccountGroup(name) {
  const s = normVpnName(name);
  const m = s.match(/^(?:wg|acc)(\d+)-/);
  if (m && m[1]) return `acc${m[1]}`;
  return 'acc1';
}

app.post('/api/hub/vpn/lease', hubAuth, (req, res) => {
  const now = nowSec();
  pruneVpnLeases(now);
  const b = req.body || {};
  const clientId = String(b.client_id || req.headers['x-client-id'] || '').trim().slice(0, 80);
  const clientKey = normClientId(clientId);
  if (!clientKey) return res.status(400).json({ ok: false, detail: 'Thiếu client_id' });

  const rawCandidates = Array.isArray(b.candidates) ? b.candidates : [];
  const seen = new Set();
  const candidates = [];
  for (const c of rawCandidates) {
    const k = normVpnName(c);
    if (k && !seen.has(k)) {
      seen.add(k);
      candidates.push(k);
    }
  }
  if (candidates.length === 0) {
    return res.status(400).json({ ok: false, detail: 'Danh sách candidates rỗng' });
  }

  const ttlSec = Math.max(30, Math.min(VPN_MAX_TTL_SEC, parseInt(b.ttl_sec || VPN_DEFAULT_TTL_SEC, 10) || VPN_DEFAULT_TTL_SEC));
  const maxPerClient = Math.max(1, Math.min(HUB_VPN_MAX_PER_CLIENT, parseInt(b.max_per_client || String(HUB_VPN_MAX_PER_CLIENT), 10) || HUB_VPN_MAX_PER_CLIENT));
  const maxGlobal = Math.max(1, Math.min(HUB_VPN_MAX_GLOBAL, parseInt(b.max_global || String(HUB_VPN_MAX_GLOBAL), 10) || HUB_VPN_MAX_GLOBAL));
  const maxPerAccount = Math.max(1, Math.min(HUB_VPN_MAX_PER_ACCOUNT, parseInt(b.max_per_account || String(HUB_VPN_MAX_PER_ACCOUNT), 10) || HUB_VPN_MAX_PER_ACCOUNT));
  const maxPerClientAccount = Math.max(1, Math.min(HUB_VPN_MAX_PER_CLIENT_ACCOUNT, parseInt(b.max_per_client_account || String(HUB_VPN_MAX_PER_CLIENT_ACCOUNT), 10) || HUB_VPN_MAX_PER_CLIENT_ACCOUNT));
  const shuffle = b.shuffle !== false;

  let clientActive = 0;
  const acctGlobal = {};
  const acctClient = {};
  for (const lease of state.vpnLeases.values()) {
    const ag = lease.account_group || vpnAccountGroup(lease.vpn_name);
    acctGlobal[ag] = (acctGlobal[ag] || 0) + 1;
    if (normClientId(lease.client_id) === clientKey) {
      clientActive++;
      acctClient[ag] = (acctClient[ag] || 0) + 1;
    }
  }
  const globalActive = state.vpnLeases.size;

  if (clientActive >= maxPerClient) {
    return res.json({
      ok: false,
      reason: 'client_limit_reached',
      wait_sec: 5,
      client_active: clientActive,
      global_active: globalActive,
      max_per_client: maxPerClient,
      max_global: maxGlobal,
    });
  }
  if (globalActive >= maxGlobal) {
    return res.json({
      ok: false,
      reason: 'global_limit_reached',
      wait_sec: 10,
      client_active: clientActive,
      global_active: globalActive,
      max_per_client: maxPerClient,
      max_global: maxGlobal,
    });
  }

  const order = candidates.slice();
  if (shuffle && order.length > 1) {
    for (let i = order.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      const tmp = order[i];
      order[i] = order[j];
      order[j] = tmp;
    }
  }
  // Balance evenly across ProtonVPN accounts (prefer account with fewest leases on this client, then fewest globally)
  order.sort((a, bName) => {
    const ga = vpnAccountGroup(a);
    const gb = vpnAccountGroup(bName);
    const dc = (acctClient[ga] || 0) - (acctClient[gb] || 0);
    if (dc !== 0) return dc;
    return (acctGlobal[ga] || 0) - (acctGlobal[gb] || 0);
  });

  const canTakeAccount = (name) => {
    const ag = vpnAccountGroup(name);
    if ((acctGlobal[ag] || 0) >= maxPerAccount) return false;
    if ((acctClient[ag] || 0) >= maxPerClientAccount) return false;
    return true;
  };

  // Priority 1: completely free, within per-account cap, and not in any cooldown
  // Priority 2: free, within per-account cap, and in cooldown only from this same client_id
  let chosen = '';
  for (const name of order) {
    if (state.vpnLeases.has(name)) continue;
    if (!canTakeAccount(name)) continue;
    if (!state.vpnCooldowns.has(name)) {
      chosen = name;
      break;
    }
  }
  if (!chosen) {
    for (const name of order) {
      if (state.vpnLeases.has(name)) continue;
      if (!canTakeAccount(name)) continue;
      const cd = state.vpnCooldowns.get(name);
      if (cd && normClientId(cd.prev_client) === clientKey) {
        chosen = name;
        break;
      }
    }
  }

  if (!chosen) {
    return res.json({
      ok: false,
      reason: 'all_busy',
      wait_sec: 10,
      client_active: clientActive,
      global_active: globalActive,
      max_per_client: maxPerClient,
      max_global: maxGlobal,
    });
  }

  const chosenAcct = vpnAccountGroup(chosen);
  const clientIp = String(req.headers['cf-connecting-ip'] || req.headers['x-forwarded-for'] || req.ip || '').split(',')[0].trim();
  state.vpnCooldowns.delete(chosen);
  state.vpnLeases.set(chosen, {
    vpn_name: chosen,
    account_group: chosenAcct,
    client_id: clientId,
    client_ip: clientIp,
    leased_at: now,
    expires_at: now + ttlSec,
    last_heartbeat: now,
  });

  return res.json({
    ok: true,
    vpn_name: chosen,
    account_group: chosenAcct,
    account_active: (acctGlobal[chosenAcct] || 0) + 1,
    max_per_account: maxPerAccount,
    lease_ttl: ttlSec,
    client_active: clientActive + 1,
    global_active: state.vpnLeases.size,
    max_per_client: maxPerClient,
    max_global: maxGlobal,
  });
});

app.post('/api/hub/vpn/heartbeat', hubAuth, (req, res) => {
  const now = nowSec();
  pruneVpnLeases(now);
  const b = req.body || {};
  const clientId = String(b.client_id || req.headers['x-client-id'] || '').trim().slice(0, 80);
  const clientKey = normClientId(clientId);
  if (!clientKey) return res.status(400).json({ ok: false, detail: 'Thiếu client_id' });

  const ttlSec = Math.max(30, Math.min(VPN_MAX_TTL_SEC, parseInt(b.ttl_sec || VPN_DEFAULT_TTL_SEC, 10) || VPN_DEFAULT_TTL_SEC));
  const maxPerClient = Math.max(1, Math.min(HUB_VPN_MAX_PER_CLIENT, parseInt(b.max_per_client || String(HUB_VPN_MAX_PER_CLIENT), 10) || HUB_VPN_MAX_PER_CLIENT));
  const maxGlobal = Math.max(1, Math.min(HUB_VPN_MAX_GLOBAL, parseInt(b.max_global || String(HUB_VPN_MAX_GLOBAL), 10) || HUB_VPN_MAX_GLOBAL));
  const maxPerAccount = Math.max(1, Math.min(HUB_VPN_MAX_PER_ACCOUNT, parseInt(b.max_per_account || String(HUB_VPN_MAX_PER_ACCOUNT), 10) || HUB_VPN_MAX_PER_ACCOUNT));
  const names = Array.isArray(b.vpn_names) ? b.vpn_names.map(normVpnName).filter(Boolean) : [];
  const clientIp = String(req.headers['cf-connecting-ip'] || req.headers['x-forwarded-for'] || req.ip || '').split(',')[0].trim();

  let clientActive = 0;
  const acctGlobal = {};
  for (const lease of state.vpnLeases.values()) {
    const ag = lease.account_group || vpnAccountGroup(lease.vpn_name);
    acctGlobal[ag] = (acctGlobal[ag] || 0) + 1;
    if (normClientId(lease.client_id) === clientKey) clientActive++;
  }

  const renewed = [];
  const lost = [];
  for (const name of names) {
    const cur = state.vpnLeases.get(name);
    const ag = vpnAccountGroup(name);
    if (cur && normClientId(cur.client_id) === clientKey) {
      cur.expires_at = now + ttlSec;
      cur.last_heartbeat = now;
      renewed.push(name);
    } else if (
      !cur &&
      !state.vpnCooldowns.has(name) &&
      clientActive < maxPerClient &&
      state.vpnLeases.size < maxGlobal &&
      (acctGlobal[ag] || 0) < maxPerAccount
    ) {
      // Restore after Hub restart if nobody else took it and it was not just released
      state.vpnLeases.set(name, {
        vpn_name: name,
        account_group: ag,
        client_id: clientId,
        client_ip: clientIp,
        leased_at: now,
        expires_at: now + ttlSec,
        last_heartbeat: now,
      });
      clientActive++;
      acctGlobal[ag] = (acctGlobal[ag] || 0) + 1;
      renewed.push(name);
    } else {
      lost.push({ vpn_name: name, held_by: cur ? cur.client_id : '' });
    }
  }
  return res.json({
    ok: true,
    renewed,
    lost,
    global_active: state.vpnLeases.size,
  });
});

app.post('/api/hub/vpn/release', hubAuth, (req, res) => {
  const now = nowSec();
  pruneVpnLeases(now);
  const b = req.body || {};
  const clientId = String(b.client_id || req.headers['x-client-id'] || '').trim().slice(0, 80);
  const clientKey = normClientId(clientId);
  if (!clientKey) return res.status(400).json({ ok: false, detail: 'Thiếu client_id' });

  const releaseAll = Boolean(b.release_all);
  const cooldownSec = Math.max(0, Math.min(600, parseInt(b.cooldown_sec !== undefined ? b.cooldown_sec : VPN_DEFAULT_COOLDOWN_SEC, 10) || 0));
  const reason = String(b.reason || 'released').slice(0, 80);
  const targets = releaseAll
    ? Array.from(state.vpnLeases.entries()).filter(([, l]) => normClientId(l.client_id) === clientKey).map(([k]) => k)
    : (Array.isArray(b.vpn_names) ? b.vpn_names.map(normVpnName).filter(Boolean) : []);

  const released = [];
  for (const name of targets) {
    const cur = state.vpnLeases.get(name);
    if (cur && normClientId(cur.client_id) === clientKey) {
      state.vpnLeases.delete(name);
      if (cooldownSec > 0) {
        state.vpnCooldowns.set(name, {
          until: now + cooldownSec,
          prev_client: clientId,
          reason,
        });
      }
      released.push(name);
    }
  }
  return res.json({
    ok: true,
    released,
    global_active: state.vpnLeases.size,
  });
});

app.get('/api/hub/vpn/status', requireRole(['admin', 'readonly', 'worker']), (_req, res) => {
  const now = nowSec();
  pruneVpnLeases(now);
  const leases = [];
  const byClient = {};
  const byAccount = {};
  for (const l of state.vpnLeases.values()) {
    const ag = l.account_group || vpnAccountGroup(l.vpn_name);
    leases.push({
      vpn_name: l.vpn_name,
      account_group: ag,
      client_id: l.client_id,
      client_ip: l.client_ip || '',
      held_sec: Math.max(0, Math.round(now - (l.leased_at || now))),
      ttl_left_sec: Math.max(0, Math.round((l.expires_at || now) - now)),
    });
    const cidNorm = String(l.client_id || '').trim().toUpperCase();
    if (!byClient[cidNorm]) byClient[cidNorm] = [];
    byClient[cidNorm].push(l.vpn_name);
    if (!byAccount[ag]) byAccount[ag] = [];
    byAccount[ag].push(l.vpn_name);
  }
  const accountCounts = {};
  for (const [ag, arr] of Object.entries(byAccount)) {
    accountCounts[ag] = arr.length;
  }
  const cooldowns = [];
  for (const [name, cd] of state.vpnCooldowns.entries()) {
    cooldowns.push({
      vpn_name: name,
      account_group: vpnAccountGroup(name),
      prev_client: cd.prev_client || '',
      left_sec: Math.max(0, Math.round((cd.until || now) - now)),
      reason: cd.reason || '',
    });
  }
  return res.json({
    ok: true,
    server_time: now,
    active_count: leases.length,
    cooldown_count: cooldowns.length,
    by_client: byClient,
    by_account: byAccount,
    account_counts: accountCounts,
    leases,
    cooldowns,
  });
});

// Graceful flush on stop so recent cooldowns/counters survive restart
async function gracefulShutdown(sig) {
  try {
    console.log(`[MuseAI Hub] Received ${sig}, flushing ${state.dirtyIds.size} dirty accounts...`);
    await flushDirtyAccounts();
  } catch (err) {
    console.error('[MuseAI Hub] Flush error on shutdown:', err && err.message ? err.message : err);
  }
  process.exit(0);
}
process.on('SIGTERM', () => gracefulShutdown('SIGTERM'));
process.on('SIGINT', () => gracefulShutdown('SIGINT'));

// ==================== STARTUP ====================
(async () => {
  try {
    await initDatabase();
    app.listen(PORT, '0.0.0.0', () => {
      console.log(`[MuseAI Hub] Listening on 0.0.0.0:${PORT} (DB=${HUB_DB_NAME} via ${PG_HOST}, accounts=${state.accounts.size})`);
    });
  } catch (err) {
    console.error('[MuseAI Hub] Fatal startup error:', err);
    process.exit(1);
  }
})();
