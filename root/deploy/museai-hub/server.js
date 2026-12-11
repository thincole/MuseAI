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
const express = require('express');
const cors = require('cors');
const { Pool } = require('pg');

const PORT = parseInt(process.env.MUSE_HUB_PORT || '18610', 10) || 18610;
const HUB_API_KEY = String(process.env.MUSE2API_KEY || process.env.MUSE_HUB_KEY || 'm2a_museai_video_studio_2026').trim();
const ADMIN_KEY = String(process.env.MUSE2API_ADMIN_KEY || process.env.PHONESIGN_SECRET || 'ThinAPTM').trim();
const SHOPEE_API_KEY = String(process.env.SHOPEE_API_KEY || 'shopee_secret_2026').trim();
const PUBLIC_BASE = String(process.env.MUSE2API_PUBLIC_BASE || 'https://hub.aptm.io.vn').replace(/\/$/, '');

const TERMUX_PG_SOCK_DIR = '/data/data/com.termux/files/usr/tmp';
const PG_HOST = process.env.PGHOST || (fs.existsSync(path.join(TERMUX_PG_SOCK_DIR, '.s.PGSQL.5432')) ? TERMUX_PG_SOCK_DIR : '127.0.0.1');
const PG_PORT = parseInt(process.env.PGPORT || '5432', 10) || 5432;
const PG_USER = process.env.PGUSER || 'postgres';
const PG_PASSWORD = process.env.PGPASSWORD || 'postgres123';
const HUB_DB_NAME = process.env.MUSE_HUB_DB || 'museai_hub';
const SHOPEE_DB_NAME = process.env.SHOPEE_DB_NAME || 'shopee_db';

const ESSENTIAL_COOKIES = ['hatch_sess', 'hatch_gw', 'hatch_vml', 'hatch_native_auth_device'];
const VML_TTL = 2 * 86400;
const STUCK_COOLDOWN_AFTER = 2;
const STUCK_COOLDOWN_SECONDS = Math.max(60, parseInt(process.env.MUSE2API_STUCK_COOLDOWN_MIN || '60', 10) * 60);
const QUOTA_COOLDOWN_TIERS = String(process.env.MUSE2API_QUOTA_COOLDOWN_HOURS || '2,4,6')
  .split(',')
  .map((s) => Math.max(300, Math.round(parseFloat(s.trim()) * 3600)))
  .filter((n) => Number.isFinite(n) && n > 0);
if (QUOTA_COOLDOWN_TIERS.length === 0) QUOTA_COOLDOWN_TIERS.push(7200, 14400, 21600);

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

function isProxiedRequest(req) {
  return Boolean(req.headers['cf-connecting-ip'] || req.headers['cf-ray'] || req.headers['x-forwarded-for']);
}

function getRealClientIp(req) {
  const cfIp = String(req.headers['cf-connecting-ip'] || '').trim();
  if (cfIp) return cfIp;
  const xff = String(req.headers['x-forwarded-for'] || '').trim();
  if (xff) return xff.split(',')[0].trim();
  return String(req.socket?.remoteAddress || 'unknown').replace(/^::ffff:/, '');
}

function timingSafeEquals(a, b) {
  if (!a || !b) return false;
  const ba = Buffer.from(String(a), 'utf8');
  const bb = Buffer.from(String(b), 'utf8');
  if (ba.length !== bb.length) return false;
  return crypto.timingSafeEqual(ba, bb);
}

// ==================== IN-MEMORY STATE + PG SYNC ====================
const state = {
  startTime: nowSec(),
  maxJobsPerAccount: 1,
  dispatchMode: 'even', // 'even' | 'smart' | 'concentrate'
  skipExhausted: true,
  staggerSeconds: 15.0,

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
};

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
  `);

  const setRows = await hubPool.query('SELECT key, value FROM hub_settings');
  for (const r of setRows.rows) {
    if (r.key === 'max_jobs_per_account') state.maxJobsPerAccount = parseInt(r.value, 10) >= 2 ? 2 : 1;
    else if (r.key === 'dispatch_mode' && ['even', 'smart', 'concentrate'].includes(r.value)) state.dispatchMode = r.value;
    else if (r.key === 'skip_exhausted') state.skipExhausted = r.value !== 'false' && r.value !== '0';
    else if (r.key === 'hub_proxy_pool') {
      try {
        const parsed = JSON.parse(r.value);
        if (parsed && typeof parsed === 'object') {
          state.proxyPoolEnabled = Boolean(parsed.enabled);
          state.proxyPool = normalizeProxyList(parsed.proxies);
          state.proxyPoolUpdatedAt = Number(parsed.updated_at) || 0;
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
      checked_at, muse_locked, quota, cooldown_until, quota_streak, updated_at
    ) VALUES (
      $1,$2,$3::jsonb,$4::jsonb,$5,$6,$7,
      $8,$9,$10,$11,$12,
      $13,$14,$15,$16,$17,
      $18,$19,$20,$21,$22,
      $23,$24,$25::jsonb,$26,$27,NOW()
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
  if (rate >= 0.15) return Math.min(baseLimit, 1);
  if (now - (state.outcomeTs.get(aid) || 0) >= QUALITY_PROBE_AFTER) return Math.min(baseLimit, 1);
  return 0;
}

function isAccountHealthy(acc, now = nowSec(), skipExhausted = null) {
  if (!acc || acc.enabled === false) return false;
  if (acc.muse_locked) return false;
  if (inCooldown(acc.id, now)) return false;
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

function recordQuotaExhausted(aid) {
  const n = (state.quotaStreak.get(aid) || 0) + 1;
  state.quotaStreak.set(aid, n);
  const sec = QUOTA_COOLDOWN_TIERS[Math.min(n - 1, QUOTA_COOLDOWN_TIERS.length - 1)];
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
    const sec = neverOk ? 3 * 3600 : 3600;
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
  if (!clientId) return;
  const now = nowSec();
  const isTs = isTailscaleIp(ip);
  let c = state.clients.get(clientId);
  if (!c) {
    c = {
      client_id: clientId,
      ip,
      first_seen: now,
      last_seen: now,
      total_leases: 0,
      success_count: 0,
      error_count: 0,
      last_task_type: taskType,
      is_tailscale: isTs,
    };
    state.clients.set(clientId, c);
  } else {
    c.last_seen = now;
    if (ip) c.ip = ip;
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

  if (fb.vm_ok) {
    acc.ok = true;
    acc.last_keepalive = nowInt();
    acc.checked_at = nowInt();
    acc.expires_at = accountExpiry(acc.cookies_exp, acc.expiry_anchor || acc.created_at);
    acc.note = errMsg.includes('Noise OK') ? `${prefix}${errMsg}`.slice(0, 300) : 'Phiên hợp lệ · Sẵn sàng';
    recordVmOk(aid, fb.duration_s);
    markDirty(aid);
  } else if (!isIp429 && !isNetworkFb && fb.outcome_ok !== undefined && fb.outcome_ok !== null) {
    recordOutcome(aid, Boolean(fb.outcome_ok));
  }

  if (fb.vm_stuck) recordVmStuck(aid);
  if (fb.attach_fail) state.attachStreak.set(aid, (state.attachStreak.get(aid) || 0) + 1);
  if (fb.timeout_fail) recordTimeout(aid);

  const isQuotaFb =
    Boolean(fb.quota_exhausted) ||
    status === 'quota_exhausted' ||
    (!isIp429 && ['hết hạn ngạch', 'hết hạn mức', 'video_daily_budget', 'daily_budget'].some((k) => errLow.includes(k)));

  if (isQuotaFb) {
    recordQuotaExhausted(aid);
  } else if (fb.cooldown_seconds) {
    const cd = Number(fb.cooldown_seconds);
    if (Number.isFinite(cd) && cd > 0) {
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
      acc.success_count = (acc.success_count || 0) + 1;
      acc.last_success_at = nowInt();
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
  };
  state.accounts.set(aid, acc);
  state.labelIndex.set(acc.label.toLowerCase(), aid);
  markDirty(aid);
  return acc;
}

function getPoolSummary() {
  const now = nowSec();
  cleanupExpiredLeases(now);
  const all = Array.from(state.accounts.values());
  const total = all.length;

  const liveVml = all.filter(
    (a) => a.enabled !== false && a.cookies && a.cookies.hatch_vml && !a.muse_locked && !inCooldown(a.id, now)
  );
  const allExhausted = liveVml.length > 0 && liveVml.every((a) => accountExhausted(a));
  const skipEx = allExhausted ? false : state.skipExhausted;

  const aliveAccs = all.filter((a) => isAccountHealthy(a, now, skipEx));
  const alive = aliveAccs.length;
  const locked = all.filter((a) => a.muse_locked).length;
  const exhausted = all.filter((a) => accountExhausted(a)).length;
  const cooldownCount = all.filter((a) => a.enabled !== false && !a.muse_locked && inCooldown(a.id, now)).length;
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
    alive_accounts: alive,
    locked_accounts: locked,
    exhausted_accounts: exhausted,
    cooldown_accounts: cooldownCount,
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

// ==================== EXPRESS APP & AUTH ====================
const app = express();
app.use(cors());
app.use(express.json({ limit: '50mb' }));

function extractKey(req) {
  const xHub = String(req.headers['x-hub-key'] || '').trim();
  if (xHub) return xHub;
  const xApi = String(req.headers['x-api-key'] || '').trim();
  if (xApi) return xApi;
  const qKey = String(req.query.key || '').trim();
  if (qKey) return qKey;
  const auth = String(req.headers.authorization || '').trim();
  if (auth.toLowerCase().startsWith('bearer ')) return auth.slice(7).trim();
  return '';
}

function hubAuth(req, res, next) {
  const directIp = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
  if (!isProxiedRequest(req) && (directIp === '127.0.0.1' || directIp === '::1' || isTailscaleIp(directIp))) {
    return next();
  }
  const cand = extractKey(req);
  if (timingSafeEquals(cand, HUB_API_KEY) || timingSafeEquals(cand, ADMIN_KEY)) {
    return next();
  }
  return res.status(401).json({
    detail: "API Key không hợp lệ. Vui lòng cung cấp key trong Header 'Authorization: Bearer <key>' hoặc 'X-Hub-Key'.",
  });
}

function speedAuth(req, res, next) {
  const directIp = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
  if (!isProxiedRequest(req) && (directIp === '127.0.0.1' || directIp === '::1' || isTailscaleIp(directIp))) {
    return next();
  }
  const cand = extractKey(req);
  if (
    timingSafeEquals(cand, HUB_API_KEY) ||
    timingSafeEquals(cand, ADMIN_KEY) ||
    timingSafeEquals(cand, SHOPEE_API_KEY)
  ) {
    return next();
  }
  return res.status(401).json({ detail: 'API Key không hợp lệ' });
}

// ==================== PUBLIC & WEB ADMIN UI ====================
app.get('/health', (_req, res) => {
  res.json({
    status: 'ok',
    service: 'museai-hub',
    host: 'samsung-master',
    accounts: state.accounts.size,
    active_leases: state.leaseLookup.size,
    uptime_sec: Math.floor(nowSec() - state.startTime),
  });
});

const adminHtmlPath = path.join(__dirname, 'public', 'admin.html');
app.get('/', (_req, res) => {
  if (fs.existsSync(adminHtmlPath)) return res.sendFile(adminHtmlPath);
  return res.json({ service: 'MuseAI Account Hub (Samsung Master)', admin: '/admin', health: '/health' });
});
app.get('/admin', (_req, res) => {
  if (fs.existsSync(adminHtmlPath)) return res.sendFile(adminHtmlPath);
  return res.status(404).send('admin.html missing');
});

// ==================== /api/hub/* ENDPOINTS (100% WORKER COMPATIBLE) ====================
app.get('/api/hub/config', (_req, res) => {
  res.json({
    success: true,
    mode: 'server',
    effective_role: 'server',
    is_client: false,
    is_server: true,
    owns_hub_ip: true,
    hub_server: PUBLIC_BASE,
    client_id: 'SAMSUNG-MASTER',
    computer_name: 'SAMSUNG-MASTER',
  });
});

app.get('/api/hub/status', hubAuth, (req, res) => {
  const ip = getRealClientIp(req);
  const cid = String(req.headers['x-client-id'] || '').trim();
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
    (a) => a.enabled !== false && a.cookies && a.cookies.hatch_vml && !a.muse_locked && !inCooldown(a.id, now)
  );
  if (useSkip && liveVml.length > 0 && liveVml.every((a) => accountExhausted(a))) {
    useSkip = false;
  }

  let pool = [];
  let aliveCount = 0;
  for (const a of all) {
    if (!isAccountHealthy(a, now, useSkip)) continue;
    const effLim = effectiveLimit(a.id, maxPerAcc, now);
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

app.post('/admin/proxies', hubAuth, async (req, res) => {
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

app.post('/api/hub/import', hubAuth, async (req, res) => {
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

app.get('/api/hub/export', hubAuth, (req, res) => {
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
app.get('/admin/accounts', hubAuth, (req, res) => {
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
    const cdRem = Math.max(0, Math.floor((state.cooldownUntil.get(a.id) || 0) - now));
    const busySlots = (state.activeLeases.get(a.id) || []).length;
    const { rate, n } = qualityRate(a.id);
    const exh = accountExhausted(a);
    const isAlive = Boolean(a.enabled !== false && hasVml && !a.muse_locked && cdRem === 0 && !exh);

    if (q && !(String(a.label || '').toLowerCase().includes(q) || a.id.includes(q) || String(a.note || '').toLowerCase().includes(q))) {
      continue;
    }
    if (filter === 'alive' && !isAlive) continue;
    if (filter === 'locked' && !a.muse_locked) continue;
    if (filter === 'cooldown' && cdRem <= 0) continue;
    if (filter === 'exhausted' && !exh && !isQuotaExhaustedBadge(a)) continue;
    if (filter === 'disabled' && a.enabled !== false) continue;
    if (filter === 'busy' && busySlots <= 0) continue;

    items.push({
      id: a.id,
      label: a.label,
      enabled: a.enabled !== false,
      muse_locked: Boolean(a.muse_locked),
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

app.patch('/admin/accounts/:aid', hubAuth, async (req, res) => {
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

app.delete('/admin/accounts/:aid', hubAuth, async (req, res) => {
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

app.post('/admin/accounts/bulk-enable', hubAuth, async (req, res) => {
  const flag = Boolean((req.body || {}).enabled);
  for (const a of state.accounts.values()) {
    a.enabled = flag;
    markDirty(a.id);
  }
  await flushDirtyAccounts();
  return res.json({ success: true, enabled: flag, count: state.accounts.size });
});

app.post('/admin/accounts/clear-quality', hubAuth, (_req, res) => {
  const cleared = state.outcomes.size;
  state.outcomes.clear();
  state.outcomeTs.clear();
  state.lastFailTs.clear();
  return res.json({ success: true, cleared, summary: getPoolSummary() });
});

app.post('/admin/accounts/reset-all', hubAuth, async (_req, res) => {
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

app.post('/admin/accounts/bulk-delete', hubAuth, async (req, res) => {
  const mode = String((req.body || {}).mode || '').trim().toLowerCase();
  const maxHours = Math.max(1, Number((req.body || {}).max_hours || 50));
  const now = nowSec();
  const toDelete = [];
  for (const a of state.accounts.values()) {
    if (mode === 'locked' && a.muse_locked) toDelete.push(a.id);
    else if (mode === 'exhausted' && (accountExhausted(a) || isQuotaExhaustedBadge(a))) toDelete.push(a.id);
    else if (mode === 'stale') {
      if ((state.activeLeases.get(a.id) || []).length > 0) continue;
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
  return res.json({ success: true, mode, deleted_count: toDelete.length });
});

app.post('/admin/settings', hubAuth, async (req, res) => {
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
  return res.json({
    success: true,
    max_jobs_per_account: state.maxJobsPerAccount,
    dispatch_mode: state.dispatchMode,
    skip_exhausted: state.skipExhausted,
  });
});

// Bulk migration endpoint (used once to push accounts.json from CT2A cleanly into PG)
app.post('/admin/migrate-raw', hubAuth, async (req, res) => {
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
]);

app.post('/api/hub/remote/checkin', hubAuth, (req, res) => {
  const b = req.body || {};
  const cid = String(b.client_id || req.headers['x-client-id'] || '').trim();
  if (!cid) return res.status(400).json({ detail: 'Thiếu client_id' });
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
  const cid = String(b.client_id || req.headers['x-client-id'] || '').trim();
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
  }
  return res.json({ ok: true });
});

app.get('/admin/remote/nodes', hubAuth, (_req, res) => {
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

app.post('/admin/remote/command', hubAuth, async (req, res) => {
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
  for (const cid of targets) {
    const cmd = {
      id: 'rcmd_' + crypto.randomBytes(6).toString('hex'),
      client_id: cid,
      action,
      params,
      auto_start: autoStart,
      stop_first: Boolean(b.stop_first),
      force: Boolean(b.force),
      created_at: now,
    };
    const q = state.remoteCmdQueues.get(cid) || [];
    q.push(cmd);
    if (q.length > 30) q.splice(0, q.length - 30);
    state.remoteCmdQueues.set(cid, q);
    issued.push(cmd);
  }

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
