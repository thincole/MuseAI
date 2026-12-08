// Variables used by Scriptable.
// These must be at the very top of the file. Do not edit.
// icon-color: orange; icon-glyph: bolt;

/**
 * MuseAI Speed & Today Monitor — iOS Widget (Scriptable)
 * Phiên bản iPhone của taskbar_speed_monitor.pyw / Mo_Thanh_Toc_Do.bat
 * Hiển thị tốc độ (vid/phút) + tổng số video đã tạo trong ngày hôm nay (giờ VN).
 *
 * Nguồn dữ liệu:
 * 1) Ưu tiên Hub Server (https://hub.aptm.io.vn/api/hub/machine-speeds) -> có c_today + total_today (cache 20s)
 * 2) Tự fallback sang https://db.aptm.io.vn/api/machine-speeds nếu Hub chưa khởi động lại / ngoại tuyến
 *
 * Parameter tuỳ chọn khi Edit Widget trên iPhone:
 * - Để trống: hiện đúng 3 máy XEON-CT2A, XEON-APTM, XEON-VOTINH + tổng hôm nay (cửa sổ 3p)
 * - "all": hiện toàn bộ máy đang chạy
 * - "XEON-CT2A,XEON-APTM": chỉ định máy riêng
 * - "window=5" hoặc "window=10;all": đổi cửa sổ 3p/5p/10p
 */

const DEFAULT_CONFIG = {
  hubBase: "https://hub.aptm.io.vn",
  apiBase: "https://db.aptm.io.vn",
  apiKey: "shopee_secret_2026",
  machines: ["XEON-CT2A", "XEON-APTM", "XEON-VOTINH"],
  autoAllMachines: false,
  showOthers: false,
  windowMinutes: 3, // 3 | 5 | 10
  refreshMinutes: 1,
  cacheFileName: "museai_speed_widget_cache.json",
};

const PALETTE = {
  bgTop: "#141416",
  bgBottom: "#0c0c0e",
  pillGoldBg: "#1c1a14",
  pillGoldBorder: "#fbbf24",
  pillAlertBg: "#2a1416",
  pillAlertBorder: "#f87171",
  bolt: "#f97316",
  machineText: "#d1d5db",
  goldText: "#fbbf24",
  alertText: "#f87171",
  todayText: "#34d399",
  mutedText: "#9ca3af",
};

function shortMachineName(name) {
  const s = String(name || "").trim();
  const upper = s.toUpperCase();
  for (const prefix of ["XEON-", "DESKTOP-", "PC-"]) {
    if (upper.startsWith(prefix) && s.length > prefix.length) {
      return s.slice(prefix.length);
    }
  }
  return s.length > 10 ? s.slice(0, 10) : s;
}

function normalizeMachines(items) {
  const raw = Array.isArray(items)
    ? items.map((x) => String(x || "").trim())
    : String(items || "").replace(/[;\n]/g, ",").split(",").map((x) => x.trim());
  const out = [];
  const seen = new Set();
  for (const m of raw) {
    if (!m) continue;
    const low = m.toLowerCase();
    if (!seen.has(low)) {
      seen.add(low);
      out.push(m);
    }
  }
  return out;
}

function parseWidgetConfig(paramText) {
  const cfg = {
    ...DEFAULT_CONFIG,
    machines: [...DEFAULT_CONFIG.machines],
  };
  const raw = String(paramText || "").trim();
  if (!raw) return cfg;

  const parts = raw.split(";").map((s) => s.trim()).filter(Boolean);
  for (const part of parts) {
    const low = part.toLowerCase();
    if (low === "all" || low === "*") {
      cfg.autoAllMachines = true;
      cfg.showOthers = true;
    } else if (/^(window|w)\s*=\s*(3|5|10)$/i.test(part)) {
      cfg.windowMinutes = Number(part.split("=")[1]);
    } else if (/^(3|5|10)p?$/i.test(low)) {
      cfg.windowMinutes = Number(low.replace("p", ""));
    } else if (low.startsWith("hub=")) {
      const h = part.slice(4).trim();
      if (h) cfg.hubBase = h;
    } else if (low.startsWith("machines=")) {
      const list = normalizeMachines(part.slice(9));
      if (list.length) {
        cfg.machines = list;
        cfg.autoAllMachines = false;
      }
    } else {
      const list = normalizeMachines(part);
      if (list.length) {
        cfg.machines = list;
        cfg.autoAllMachines = false;
      }
    }
  }
  return cfg;
}

function fmtAgo(secAgo) {
  if (secAgo === null || secAgo === undefined || Number.isNaN(Number(secAgo))) return ">60p";
  const sec = Math.max(0, Math.round(Number(secAgo)));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}p${String(s).padStart(2, "0")}s`;
}

function fmtTime(tsMs) {
  const d = new Date(tsMs || Date.now());
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function fmtNum(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  return String(Math.round(Number(val))).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function fmtK(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(Math.round(n));
}

function round1(val) {
  return Math.round(val * 10) / 10;
}

function parseTodayField(r) {
  const raw = r ? (r.c_today !== undefined ? r.c_today : r.today) : null;
  if (raw === null || raw === undefined || raw === "") return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

function transformApiRows(rows, cfg, meta = {}) {
  const byName = new Map();
  let anyRowHasToday = Boolean(meta.has_today);
  let allRowsTodaySum = 0;

  for (const r of rows || []) {
    const key = String(r.claimed_by || "").trim();
    if (!key) continue;
    const c3 = Number(r.c3 || 0);
    const c5 = Number(r.c5 || 0);
    const c10 = Number(r.c10 || 0);
    const c60 = Number(r.c60 || 0);
    const cToday = parseTodayField(r);
    if (cToday !== null) {
      anyRowHasToday = true;
      allRowsTodaySum += cToday;
    }
    const secAgo = r.sec_ago !== null && r.sec_ago !== undefined ? Number(r.sec_ago) : null;
    byName.set(key, {
      name: key,
      c3,
      c5,
      c10,
      c60,
      c_today: cToday,
      r3: round1(c3 / 3.0),
      r5: round1(c5 / 5.0),
      r10: round1(c10 / 10.0),
      sec_ago: secAgo,
    });
  }

  const primary = [];
  const seenLow = new Set();
  for (const m of cfg.machines) {
    const low = m.toLowerCase();
    if (seenLow.has(low)) continue;
    seenLow.add(low);
    let info = byName.get(m);
    if (!info) {
      for (const [k, v] of byName.entries()) {
        if (k.toLowerCase() === low) {
          info = v;
          break;
        }
      }
    }
    if (!info) {
      info = {
        name: m,
        c3: 0,
        c5: 0,
        c10: 0,
        c60: 0,
        c_today: anyRowHasToday ? 0 : null,
        r3: 0.0,
        r5: 0.0,
        r10: 0.0,
        sec_ago: null,
      };
    }
    primary.push(info);
  }

  let others = [];
  for (const [k, v] of byName.entries()) {
    if (!seenLow.has(k.toLowerCase()) && (v.c10 > 0 || (cfg.autoAllMachines && (v.c_today || 0) > 0))) {
      others.push(v);
    }
  }
  others.sort((a, b) => (b.c10 - a.c10) || ((b.c_today || 0) - (a.c_today || 0)));

  if (cfg.autoAllMachines && others.length > 0) {
    primary.push(...others);
    others = [];
  }

  const rateKey = cfg.windowMinutes === 5 ? "r5" : cfg.windowMinutes === 10 ? "r10" : "r3";
  const allActive = [...primary];
  for (const o of others) {
    if (!allActive.some((p) => p.name.toLowerCase() === o.name.toLowerCase())) {
      allActive.push(o);
    }
  }

  const totalRate = round1(primary.reduce((acc, it) => acc + Number(it[rateKey] || 0), 0));
  const totalAllRate = round1(allActive.reduce((acc, it) => acc + Number(it[rateKey] || 0), 0));

  let totalToday = null;
  let totalAllToday = null;
  if (anyRowHasToday) {
    totalToday = primary.reduce((acc, it) => acc + Number(it.c_today || 0), 0);
    const metaTotal = meta.total_today !== null && meta.total_today !== undefined ? Number(meta.total_today) : NaN;
    totalAllToday = Number.isFinite(metaTotal) ? metaTotal : allRowsTodaySum;
  }

  return {
    primary,
    others,
    rateKey,
    totalRate,
    totalAllRate,
    hasToday: anyRowHasToday,
    totalToday,
    totalAllToday,
  };
}

function readLocalCache(fileName) {
  try {
    const fm = FileManager.local();
    const p = fm.joinPath(fm.documentsDirectory(), fileName);
    if (fm.fileExists(p)) {
      return JSON.parse(fm.readString(p));
    }
  } catch (_) {}
  return null;
}

function writeLocalCache(fileName, payload) {
  try {
    const fm = FileManager.local();
    const p = fm.joinPath(fm.documentsDirectory(), fileName);
    fm.writeString(p, JSON.stringify(payload));
  } catch (_) {}
}

async function requestJson(url, apiKey, timeoutSec = 8) {
  const req = new Request(url);
  req.method = "GET";
  req.timeoutInterval = timeoutSec;
  req.headers = {
    "X-API-Key": apiKey,
    "User-Agent": "MuseAI-iOS-Widget/1.1",
  };
  const data = await req.loadJSON();
  const code = req.response && req.response.statusCode ? Number(req.response.statusCode) : 200;
  if (code >= 400) {
    throw new Error(`HTTP ${code}`);
  }
  if (!data || !data.success || !Array.isArray(data.rows)) {
    throw new Error((data && (data.error || data.detail)) || "API không trả rows hợp lệ");
  }
  return data;
}

function sleepMs(ms) {
  return new Promise((resolve) => {
    if (typeof Timer !== "undefined") {
      try {
        const t = new Timer();
        t.timeInterval = ms; // Scriptable Timer.timeInterval dùng mili-giây
        t.repeats = false;
        t.schedule(() => resolve());
        return;
      } catch (_) {}
    }
    if (typeof setTimeout !== "undefined") {
      setTimeout(resolve, ms);
    } else {
      resolve();
    }
  });
}

async function fetchSpeedSnapshot(cfg) {
  const endpoints = [];
  if (cfg.hubBase) {
    endpoints.push({ isHub: true, url: `${cfg.hubBase.replace(/\/+$/, "")}/api/hub/machine-speeds`, timeout: 6 });
  }
  if (cfg.apiBase) {
    endpoints.push({ isHub: false, url: `${cfg.apiBase.replace(/\/+$/, "")}/api/machine-speeds`, timeout: 3.5 });
  }

  let chosen = null;
  let lastErr = null;
  for (const ep of endpoints) {
    try {
      let d = await requestJson(ep.url, cfg.apiKey, ep.timeout);
      if (ep.isHub && d.cached_at) {
        const cAt = Number(d.cached_at) * 1000;
        if (Number.isFinite(cAt) && (Date.now() - cAt) > 45000) {
          // Đánh thức server làm mới nền (~0.8s nhờ index mới) rồi lấy ngay số tươi mới
          await sleepMs(1100);
          try {
            const d2 = await requestJson(ep.url, cfg.apiKey, ep.timeout);
            if ((Number(d2.cached_at || 0) * 1000) >= cAt) d = d2;
          } catch (_) {}
        }
      }
      if (!chosen) chosen = d;
      const hasToday = Boolean(d.has_today) || d.rows.some((r) => parseTodayField(r) !== null);
      if (hasToday) {
        chosen = d;
        break;
      }
    } catch (err) {
      lastErr = err;
    }
  }

  if (chosen) {
    const serverTs = chosen.cached_at ? Number(chosen.cached_at) * 1000 : Date.now();
    const ts = Number.isFinite(serverTs) && serverTs > 0 ? serverTs : Date.now();
    const ageMs = Math.max(0, Date.now() - ts);
    const meta = { has_today: chosen.has_today, total_today: chosen.total_today };
    const parsed = transformApiRows(chosen.rows || [], cfg, meta);
    writeLocalCache(cfg.cacheFileName, { ts, rows: chosen.rows || [], meta });
    return { ok: true, stale: ageMs > 120000, error: "", ts, ...parsed };
  }

  const cached = readLocalCache(cfg.cacheFileName);
  if (cached && Array.isArray(cached.rows)) {
    const parsed = transformApiRows(cached.rows, cfg, cached.meta || {});
    return {
      ok: true,
      stale: true,
      error: String(lastErr && lastErr.message ? lastErr.message : lastErr),
      ts: cached.ts || Date.now(),
      ...parsed,
    };
  }
  return {
    ok: false,
    stale: false,
    error: String(lastErr && lastErr.message ? lastErr.message : lastErr),
    ts: Date.now(),
    primary: [],
    others: [],
    rateKey: "r3",
    totalRate: 0.0,
    totalAllRate: 0.0,
    hasToday: false,
    totalToday: null,
    totalAllToday: null,
  };
}

function applyWidgetBackground(w) {
  const grad = new LinearGradient();
  grad.locations = [0, 1];
  grad.colors = [new Color(PALETTE.bgTop), new Color(PALETTE.bgBottom)];
  w.backgroundGradient = grad;
}

function addInlinePill(container, item, rateKey, options = {}) {
  const compact = Boolean(options.compact);
  const twoLine = Boolean(options.twoLine);
  const compactTwoLine = Boolean(options.compactTwoLine);
  const dense = Boolean(options.dense);
  const rate = Number(item[rateKey] || 0);
  const isDead = rate <= 0.0;
  const short = shortMachineName(item.name);
  const hasTodayVal = item.c_today !== null && item.c_today !== undefined;
  const todayStr = hasTodayVal ? fmtNum(item.c_today) : "--";

  const pill = container.addStack();
  pill.backgroundColor = new Color(isDead ? PALETTE.pillAlertBg : PALETTE.pillGoldBg, 0.96);
  pill.borderColor = new Color(isDead ? PALETTE.pillAlertBorder : PALETTE.pillGoldBorder, 0.48);
  pill.borderWidth = 1;
  pill.cornerRadius = compactTwoLine ? 7 : 8;

  if (compactTwoLine) {
    pill.layoutVertically();
    pill.setPadding(2, dense ? 6 : 7, 2, dense ? 6 : 7);

    const top = pill.addStack();
    top.layoutHorizontally();
    top.centerAlignContent();
    const bolt = top.addText("⚡");
    bolt.font = Font.boldSystemFont(dense ? 10 : 10.5);
    bolt.textColor = new Color(PALETTE.bolt);
    top.addSpacer(2);
    const nameTxt = top.addText(short);
    nameTxt.font = Font.semiboldSystemFont(dense ? 10 : 10.5);
    nameTxt.textColor = new Color(PALETTE.machineText);
    nameTxt.lineLimit = 1;
    nameTxt.minimumScaleFactor = 0.7;
    top.addSpacer();
    const rateTxt = top.addText(`${rate.toFixed(1)}/p`);
    rateTxt.font = Font.boldSystemFont(dense ? 10 : 11);
    rateTxt.textColor = new Color(isDead ? PALETTE.alertText : PALETTE.goldText);
    rateTxt.lineLimit = 1;
    rateTxt.minimumScaleFactor = 0.75;

    pill.addSpacer(1);
    const bot = pill.addStack();
    bot.layoutHorizontally();
    bot.centerAlignContent();
    const tdTxt = bot.addText(`HN: ${todayStr}`);
    tdTxt.font = Font.semiboldSystemFont(dense ? 9 : 9.5);
    tdTxt.textColor = new Color(hasTodayVal ? PALETTE.todayText : PALETTE.mutedText);
    tdTxt.lineLimit = 1;
    tdTxt.minimumScaleFactor = 0.75;
    bot.addSpacer();
    const agoTxt = bot.addText(fmtAgo(item.sec_ago));
    agoTxt.font = Font.regularSystemFont(dense ? 8.5 : 9);
    agoTxt.textColor = new Color(PALETTE.mutedText);
    agoTxt.lineLimit = 1;
    agoTxt.minimumScaleFactor = 0.75;
    return pill;
  }

  if (twoLine) {
    pill.layoutVertically();
    pill.setPadding(6, 7, 6, 7);

    const top = pill.addStack();
    top.layoutHorizontally();
    top.centerAlignContent();
    const bolt = top.addText("⚡");
    bolt.font = Font.boldSystemFont(10.5);
    bolt.textColor = new Color(PALETTE.bolt);
    top.addSpacer(2);
    const nameTxt = top.addText(short);
    nameTxt.font = Font.semiboldSystemFont(10.5);
    nameTxt.textColor = new Color(PALETTE.machineText);
    nameTxt.lineLimit = 1;
    nameTxt.minimumScaleFactor = 0.7;
    top.addSpacer();
    const agoTxt = top.addText(fmtAgo(item.sec_ago));
    agoTxt.font = Font.regularSystemFont(9.5);
    agoTxt.textColor = new Color(PALETTE.mutedText);
    agoTxt.lineLimit = 1;
    agoTxt.minimumScaleFactor = 0.7;

    pill.addSpacer(4);
    const rateTxt = pill.addText(`${rate.toFixed(1)} vid/p`);
    rateTxt.font = Font.boldSystemFont(14);
    rateTxt.textColor = new Color(isDead ? PALETTE.alertText : PALETTE.goldText);
    rateTxt.lineLimit = 1;
    rateTxt.minimumScaleFactor = 0.68;

    pill.addSpacer(3);
    const tdTxt = pill.addText(`HN: ${todayStr}`);
    tdTxt.font = Font.boldSystemFont(11);
    tdTxt.textColor = new Color(hasTodayVal ? PALETTE.todayText : PALETTE.mutedText);
    tdTxt.lineLimit = 1;
    tdTxt.minimumScaleFactor = 0.7;
    return pill;
  }

  pill.layoutHorizontally();
  pill.centerAlignContent();
  pill.setPadding(compact ? 4 : 5, compact ? 7 : 9, compact ? 4 : 5, compact ? 7 : 9);

  const bolt = pill.addText("⚡");
  bolt.font = Font.boldSystemFont(compact ? 11 : 12);
  bolt.textColor = new Color(PALETTE.bolt);
  pill.addSpacer(3);

  const nameTxt = pill.addText(short);
  nameTxt.font = Font.semiboldSystemFont(compact ? 11 : 12);
  nameTxt.textColor = new Color(PALETTE.machineText);
  nameTxt.lineLimit = 1;
  nameTxt.minimumScaleFactor = 0.7;

  pill.addSpacer(compact ? 4 : 6);

  const rateTxtStr = (compact && options.showTodayInline) || options.showMeta
    ? `${rate.toFixed(1)}/p`
    : `${rate.toFixed(1)} vid/p`;
  const valTxt = pill.addText(rateTxtStr);
  valTxt.font = Font.boldSystemFont(compact ? 11 : 12);
  valTxt.textColor = new Color(isDead ? PALETTE.alertText : PALETTE.goldText);
  valTxt.lineLimit = 1;
  valTxt.minimumScaleFactor = 0.7;

  if (options.showTodayInline) {
    pill.addSpacer(3);
    const tdInline = pill.addText(`· ${todayStr}`);
    tdInline.font = Font.semiboldSystemFont(10);
    tdInline.textColor = new Color(PALETTE.todayText);
    tdInline.lineLimit = 1;
    tdInline.minimumScaleFactor = 0.65;
  } else if (!compact && options.showMeta) {
    pill.addSpacer();
    const metaTxt = pill.addText(`HN: ${todayStr} · ${fmtAgo(item.sec_ago)}`);
    metaTxt.font = Font.mediumSystemFont(10);
    metaTxt.textColor = new Color(item.c_today !== null && item.c_today !== undefined ? PALETTE.todayText : PALETTE.mutedText);
    metaTxt.lineLimit = 1;
    metaTxt.minimumScaleFactor = 0.7;
  }
  return pill;
}

function buildLockScreenWidget(snap, cfg, family) {
  const w = new ListWidget();
  const items = snap.primary || [];
  if (family === "accessoryInline") {
    if (!snap.ok) {
      w.addText("⚡ MuseAI: DB lỗi");
      return w;
    }
    const parts = items.slice(0, 2).map(
      (it) => `${shortMachineName(it.name)} ${Number(it[snap.rateKey] || 0).toFixed(1)}`
    );
    parts.push(`Σ${snap.totalRate.toFixed(1)}`);
    const inlineToday = cfg.showOthers ? snap.totalAllToday : snap.totalToday;
    if (snap.hasToday) parts.push(`HN:${fmtK(inlineToday)}`);
    const t = w.addText(`⚡ ${parts.join(" · ")}`);
    t.lineLimit = 1;
    return w;
  }

  // accessoryRectangular
  if (!snap.ok) {
    const h = w.addText("⚡ MuseAI Speed");
    h.font = Font.boldSystemFont(12);
    const e = w.addText("DB lỗi kết nối");
    e.font = Font.regularSystemFont(11);
    return w;
  }
  const rectToday = cfg.showOthers ? snap.totalAllToday : snap.totalToday;
  const hnHdr = snap.hasToday ? ` · HN ${fmtNum(rectToday)}` : "";
  const head = w.addText(`⚡ Σ ${snap.totalRate.toFixed(1)}/p${hnHdr}`);
  head.font = Font.boldSystemFont(11);
  head.lineLimit = 1;
  head.minimumScaleFactor = 0.75;
  for (const it of items.slice(0, 3)) {
    const r = Number(it[snap.rateKey] || 0).toFixed(1);
    const td = it.c_today !== null && it.c_today !== undefined ? ` · ${fmtNum(it.c_today)}` : ` (${fmtAgo(it.sec_ago)})`;
    const row = w.addText(`${shortMachineName(it.name)}: ${r}/p${td}`);
    row.font = Font.mediumSystemFont(11);
    row.lineLimit = 1;
    row.minimumScaleFactor = 0.75;
  }
  return w;
}

function buildWidget(snap, cfg, family) {
  if (family === "accessoryInline" || family === "accessoryRectangular" || family === "accessoryCircular") {
    return buildLockScreenWidget(snap, cfg, family);
  }

  const w = new ListWidget();
  applyWidgetBackground(w);
  w.refreshAfterDate = new Date(Date.now() + cfg.refreshMinutes * 60 * 1000);

  if (!snap.ok) {
    w.setPadding(12, 14, 12, 14);
    const errPill = w.addStack();
    errPill.layoutHorizontally();
    errPill.centerAlignContent();
    errPill.backgroundColor = new Color(PALETTE.pillAlertBg, 0.96);
    errPill.borderColor = new Color(PALETTE.pillAlertBorder, 0.55);
    errPill.borderWidth = 1;
    errPill.cornerRadius = 8;
    errPill.setPadding(6, 10, 6, 10);
    const t = errPill.addText("⚡ DB lỗi kết nối");
    t.font = Font.boldSystemFont(13);
    t.textColor = new Color(PALETTE.alertText);
    w.addSpacer(6);
    const msg = w.addText(snap.error || "Không gọi được /api/machine-speeds");
    msg.font = Font.regularSystemFont(10);
    msg.textColor = new Color(PALETTE.mutedText);
    msg.lineLimit = 3;
    return w;
  }

  const items = snap.primary || [];
  const timeLabel = `${fmtTime(snap.ts)}${snap.stale ? " (cache)" : ""}`;
  const todayMainLabel = snap.hasToday ? fmtNum(snap.totalToday) : "--";
  const todayAllLabel = snap.hasToday ? fmtNum(snap.totalAllToday) : "--";

  if (family === "small") {
    w.setPadding(8, 9, 8, 9);
    const hdr = w.addStack();
    hdr.layoutHorizontally();
    hdr.centerAlignContent();
    const title = hdr.addText(`⚡ ${cfg.windowMinutes}p · ${snap.totalRate.toFixed(1)}/p`);
    title.font = Font.boldSystemFont(10.5);
    title.textColor = new Color(PALETTE.goldText);
    title.lineLimit = 1;
    title.minimumScaleFactor = 0.75;
    hdr.addSpacer();
    const tm = hdr.addText(timeLabel);
    tm.font = Font.regularSystemFont(9.5);
    tm.textColor = new Color(snap.stale ? PALETTE.alertText : PALETTE.mutedText);

    w.addSpacer(4);
    for (let i = 0; i < Math.min(3, items.length); i++) {
      addInlinePill(w, items[i], snap.rateKey, { compactTwoLine: true, dense: true });
      if (i < Math.min(3, items.length) - 1) w.addSpacer(3);
    }
    w.addSpacer();
    const ftr = w.addText(
      snap.hasToday
        ? `Hôm nay (${items.length} máy): ${todayMainLabel} vid`
        : `Tổng tốc độ: ${snap.totalRate.toFixed(1)} vid/p`
    );
    ftr.font = Font.semiboldSystemFont(9.5);
    ftr.textColor = new Color(snap.hasToday ? PALETTE.todayText : PALETTE.mutedText);
    ftr.lineLimit = 1;
    ftr.minimumScaleFactor = 0.7;
    return w;
  }

  if (family === "medium") {
    w.setPadding(8, 11, 8, 11);
    const hdr = w.addStack();
    hdr.layoutHorizontally();
    hdr.centerAlignContent();
    const title = hdr.addText(`⚡ MuseAI (${cfg.windowMinutes}p)`);
    title.font = Font.boldSystemFont(12.5);
    title.textColor = new Color("#f3f4f6");
    title.lineLimit = 1;
    title.minimumScaleFactor = 0.8;
    hdr.addSpacer();
    const rightHdr = hdr.addText(`Σ ${snap.totalRate.toFixed(1)} vid/p · ${timeLabel}`);
    rightHdr.font = Font.semiboldSystemFont(10.5);
    rightHdr.textColor = new Color(snap.stale ? PALETTE.alertText : PALETTE.goldText);
    rightHdr.lineLimit = 1;
    rightHdr.minimumScaleFactor = 0.75;

    w.addSpacer(6);
    if (items.length <= 3) {
      // Bố cục 3 thẻ ngang giống hệt thanh Taskbar Windows kèm chỉ số hôm nay
      const row = w.addStack();
      row.layoutHorizontally();
      for (let i = 0; i < items.length; i++) {
        addInlinePill(row, items[i], snap.rateKey, { twoLine: true });
        if (i < items.length - 1) row.addSpacer(6);
      }
    } else {
      // Bố cục 2 cột x 3 dòng (khi dùng Parameter "all"): mỗi thẻ có dòng 2 riêng cho HN:
      const showItems = items.slice(0, 6);
      for (let i = 0; i < showItems.length; i += 2) {
        const row = w.addStack();
        row.layoutHorizontally();
        addInlinePill(row, showItems[i], snap.rateKey, { compactTwoLine: true });
        row.addSpacer(6);
        if (i + 1 < showItems.length) {
          addInlinePill(row, showItems[i + 1], snap.rateKey, { compactTwoLine: true });
        } else {
          const ghost = row.addStack();
          ghost.layoutVertically();
          const sp = ghost.addStack();
          sp.addSpacer();
        }
        if (i + 2 < showItems.length) w.addSpacer(3);
      }
    }

    w.addSpacer();
    const ftrRow = w.addStack();
    ftrRow.layoutHorizontally();
    ftrRow.centerAlignContent();
    const ftrLabel = snap.hasToday
      ? `Hôm nay (${items.length} máy): ${cfg.showOthers ? todayAllLabel : todayMainLabel} video`
      : "Hôm nay: -- (chưa kết nối Hub/PG)";
    const ftrToday = ftrRow.addText(ftrLabel);
    ftrToday.font = Font.semiboldSystemFont(10.5);
    ftrToday.textColor = new Color(snap.hasToday ? PALETTE.todayText : PALETTE.mutedText);
    ftrToday.lineLimit = 1;
    ftrToday.minimumScaleFactor = 0.75;
    return w;
  }

  // large / extraLarge
  w.setPadding(12, 14, 12, 14);
  const hdr = w.addStack();
  hdr.layoutHorizontally();
  hdr.centerAlignContent();
  const title = hdr.addText(`⚡ MuseAI Speed (${cfg.windowMinutes}p)`);
  title.font = Font.boldSystemFont(14);
  title.textColor = new Color("#f3f4f6");
  hdr.addSpacer();
  const largeRate = cfg.showOthers ? snap.totalAllRate : snap.totalRate;
  const sum = hdr.addText(`Σ ${largeRate.toFixed(1)} vid/p · ${timeLabel}`);
  sum.font = Font.semiboldSystemFont(11);
  sum.textColor = new Color(snap.stale ? PALETTE.alertText : PALETTE.goldText);

  w.addSpacer(4);
  const largeToday = cfg.showOthers ? todayAllLabel : todayMainLabel;
  const largeSub = snap.hasToday
    ? `Hôm nay (${items.length} máy): ${largeToday} video`
    : "Hôm nay: -- (chờ Hub/PG)";
  const subToday = w.addText(largeSub);
  subToday.font = Font.semiboldSystemFont(11);
  subToday.textColor = new Color(snap.hasToday ? PALETTE.todayText : PALETTE.mutedText);
  subToday.lineLimit = 1;
  subToday.minimumScaleFactor = 0.75;

  w.addSpacer(7);
  const others = cfg.showOthers ? (snap.others || []) : [];
  const maxPrimaryRows = others.length > 0 ? 5 : 8;
  for (let i = 0; i < Math.min(maxPrimaryRows, items.length); i++) {
    addInlinePill(w, items[i], snap.rateKey, { showMeta: true });
    w.addSpacer(5);
  }

  if (others.length > 0) {
    w.addSpacer(3);
    const subHdr = w.addText("Máy khác đang chạy:");
    subHdr.font = Font.semiboldSystemFont(11);
    subHdr.textColor = new Color(PALETTE.mutedText);
    w.addSpacer(4);
    const maxExtra = Math.max(0, 8 - Math.min(5, items.length));
    for (let i = 0; i < Math.min(maxExtra, others.length); i++) {
      addInlinePill(w, others[i], snap.rateKey, { showMeta: true });
      w.addSpacer(4);
    }
  }
  w.addSpacer();
  return w;
}

function fillUITable(table, snap, cfg) {
  table.removeAllRows();

  const hRow = new UITableRow();
  hRow.isHeader = true;
  hRow.height = 58;
  const tblRate = cfg.showOthers ? snap.totalAllRate : snap.totalRate;
  const tblToday = cfg.showOthers ? snap.totalAllToday : snap.totalToday;
  const hnSub = snap.hasToday
    ? `Hôm nay (${snap.primary.length} máy): ${fmtNum(tblToday)} video`
    : "Hôm nay: -- (chưa kết nối Hub/PG)";
  const hCell = hRow.addText(
    `⚡ MuseAI (${cfg.windowMinutes}p) · Σ ${tblRate.toFixed(1)} vid/p`,
    snap.ok
      ? `${hnSub} · Lúc ${fmtTime(snap.ts)}${snap.stale ? " (cache)" : ""}`
      : `Lỗi kết nối: ${snap.error}`
  );
  hCell.titleColor = new Color(snap.ok ? PALETTE.goldText : PALETTE.alertText);
  hCell.subtitleColor = new Color(snap.hasToday ? PALETTE.todayText : PALETTE.mutedText);
  table.addRow(hRow);

  const combined = cfg.showOthers ? [...(snap.primary || []), ...(snap.others || [])] : [...(snap.primary || [])];
  for (const it of combined) {
    const r = Number(it[snap.rateKey] || 0);
    const tdStr = it.c_today !== null && it.c_today !== undefined ? `HN: ${fmtNum(it.c_today)}` : "HN: --";
    const row = new UITableRow();
    row.height = 54;
    const left = row.addText(
      `${it.name}`,
      `${tdStr} · 3p: ${it.r3.toFixed(1)} · 5p: ${it.r5.toFixed(1)} · 1h: ${it.c60} · ${fmtAgo(it.sec_ago)}`
    );
    left.widthWeight = 70;
    const right = row.addText(`${r.toFixed(1)} vid/p`);
    right.widthWeight = 30;
    right.rightAligned();
    right.titleColor = new Color(r <= 0 ? PALETTE.alertText : PALETTE.goldText);
    row.onSelect = () => {
      const w = buildWidget(snap, cfg, "medium");
      w.presentMedium();
    };
    table.addRow(row);
  }

  const actRow = new UITableRow();
  actRow.height = 46;
  const btnRefresh = actRow.addButton("🔄 Làm mới ngay");
  btnRefresh.onTap = async () => {
    const fresh = await fetchSpeedSnapshot(cfg);
    fillUITable(table, fresh, cfg);
    table.reload();
  };
  const btnPreview = actRow.addButton("📱 Xem Widget");
  btnPreview.onTap = () => {
    const w = buildWidget(snap, cfg, "medium");
    w.presentMedium();
  };
  table.addRow(actRow);
}

async function presentInAppTable(snap, cfg) {
  const table = new UITable();
  table.showSeparators = true;
  fillUITable(table, snap, cfg);

  let timer = null;
  let closed = false;
  if (typeof Timer !== "undefined") {
    try {
      timer = new Timer();
      timer.timeInterval = 15000; // 15 giây (Scriptable Timer dùng mili-giây)
      timer.repeats = true;
      timer.schedule(async () => {
        if (closed) return;
        const fresh = await fetchSpeedSnapshot(cfg);
        if (!closed) {
          fillUITable(table, fresh, cfg);
          table.reload();
        }
      });
    } catch (_) {
      timer = null;
    }
  }

  try {
    await table.present(false);
  } finally {
    closed = true;
    if (timer) {
      try { timer.invalidate(); } catch (_) {}
    }
  }
}

async function main() {
  const rawParam = typeof args !== "undefined" ? args.widgetParameter : "";
  const cfg = parseWidgetConfig(rawParam);
  const snap = await fetchSpeedSnapshot(cfg);

  if (typeof config !== "undefined" && config.runsInWidget) {
    const family = config.widgetFamily || "medium";
    const widget = buildWidget(snap, cfg, family);
    Script.setWidget(widget);
    Script.complete();
    return;
  }

  await presentInAppTable(snap, cfg);
  if (typeof Script !== "undefined" && Script.complete) {
    Script.complete();
  }
}

if (typeof Script !== "undefined") {
  (async () => {
    try {
      await main();
    } catch (err) {
      if (config && config.runsInWidget) {
        const w = new ListWidget();
        applyWidgetBackground(w);
        const t = w.addText(`⚡ Lỗi widget: ${err && err.message ? err.message : err}`);
        t.textColor = new Color(PALETTE.alertText);
        t.font = Font.mediumSystemFont(11);
        Script.setWidget(w);
      }
      if (Script.complete) Script.complete();
    }
  })();
}
