// Variables used by Scriptable.
// These must be at the very top of the file. Do not edit.
// icon-color: orange; icon-glyph: bolt;

/**
 * MuseAI Speed Monitor — iOS Widget (Scriptable)
 * Phiên bản iPhone của taskbar_speed_monitor.pyw / Mo_Thanh_Toc_Do.bat
 *
 * Cách dùng nhanh trên iPhone:
 * 1. Tải app "Scriptable" miễn phí trên App Store.
 * 2. Tạo script mới -> dán toàn bộ file này -> đặt tên "MuseAI Speed".
 * 3. Ra Màn hình chính -> giữ trống -> bấm "+" -> chọn "Scriptable" (Small / Medium / Large).
 * 4. Nhấn giữ widget -> "Edit Widget" -> chọn Script: "MuseAI Speed".
 *    (Tuỳ chọn) Ô "Parameter" có thể nhập:
 *      - Để trống: dùng danh sách mặc định (XEON-VOTINH, XEON-may2, XEON-CT2A · cửa sổ 3p)
 *      - "all": hiện toàn bộ máy đang chạy
 *      - "XEON-VOTINH,XEON-may2": chỉ định máy riêng
 *      - "window=5;all" hoặc "window=10;XEON-VOTINH": đổi cửa sổ 3p/5p/10p
 */

const DEFAULT_CONFIG = {
  apiBase: "https://db.aptm.io.vn",
  apiKey: "shopee_secret_2026",
  machines: ["XEON-VOTINH", "XEON-may2", "XEON-CT2A"],
  autoAllMachines: false,
  windowMinutes: 3, // 3 | 5 | 10
  refreshMinutes: 5,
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
    } else if (/^(window|w)\s*=\s*(3|5|10)$/i.test(part)) {
      cfg.windowMinutes = Number(part.split("=")[1]);
    } else if (/^(3|5|10)p?$/i.test(low)) {
      cfg.windowMinutes = Number(low.replace("p", ""));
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

function round1(val) {
  return Math.round(val * 10) / 10;
}

function transformApiRows(rows, cfg) {
  const byName = new Map();
  for (const r of rows || []) {
    const key = String(r.claimed_by || "").trim();
    if (!key) continue;
    const c3 = Number(r.c3 || 0);
    const c5 = Number(r.c5 || 0);
    const c10 = Number(r.c10 || 0);
    const c60 = Number(r.c60 || 0);
    const secAgo = r.sec_ago !== null && r.sec_ago !== undefined ? Number(r.sec_ago) : null;
    byName.set(key, {
      name: key,
      c3,
      c5,
      c10,
      c60,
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
      info = { name: m, c3: 0, c5: 0, c10: 0, c60: 0, r3: 0.0, r5: 0.0, r10: 0.0, sec_ago: null };
    }
    primary.push(info);
  }

  let others = [];
  for (const [k, v] of byName.entries()) {
    if (!seenLow.has(k.toLowerCase()) && v.c10 > 0) {
      others.push(v);
    }
  }
  others.sort((a, b) => b.c10 - a.c10);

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
  return { primary, others, rateKey, totalRate, totalAllRate };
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

async function fetchSpeedSnapshot(cfg) {
  const url = `${cfg.apiBase.replace(/\/+$/, "")}/api/machine-speeds`;
  try {
    const req = new Request(url);
    req.method = "GET";
    req.timeoutInterval = 8;
    req.headers = {
      "X-API-Key": cfg.apiKey,
      "User-Agent": "MuseAI-iOS-Widget/1.0",
    };
    const data = await req.loadJSON();
    if (!data || !data.success) {
      throw new Error((data && data.error) || "API không trả success=true");
    }
    const ts = Date.now();
    const parsed = transformApiRows(data.rows || [], cfg);
    writeLocalCache(cfg.cacheFileName, { ts, rows: data.rows || [] });
    return { ok: true, stale: false, error: "", ts, ...parsed };
  } catch (err) {
    const cached = readLocalCache(cfg.cacheFileName);
    if (cached && Array.isArray(cached.rows)) {
      const parsed = transformApiRows(cached.rows, cfg);
      return {
        ok: true,
        stale: true,
        error: String(err && err.message ? err.message : err),
        ts: cached.ts || Date.now(),
        ...parsed,
      };
    }
    return {
      ok: false,
      stale: false,
      error: String(err && err.message ? err.message : err),
      ts: Date.now(),
      primary: [],
      others: [],
      rateKey: "r3",
      totalRate: 0.0,
      totalAllRate: 0.0,
    };
  }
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
  const rate = Number(item[rateKey] || 0);
  const isDead = rate <= 0.0;
  const short = shortMachineName(item.name);

  const pill = container.addStack();
  pill.backgroundColor = new Color(isDead ? PALETTE.pillAlertBg : PALETTE.pillGoldBg, 0.96);
  pill.borderColor = new Color(isDead ? PALETTE.pillAlertBorder : PALETTE.pillGoldBorder, 0.48);
  pill.borderWidth = 1;
  pill.cornerRadius = 8;

  if (twoLine) {
    pill.layoutVertically();
    pill.setPadding(7, 8, 7, 8);

    const top = pill.addStack();
    top.layoutHorizontally();
    top.centerAlignContent();
    const bolt = top.addText("⚡");
    bolt.font = Font.boldSystemFont(11);
    bolt.textColor = new Color(PALETTE.bolt);
    top.addSpacer(3);
    const nameTxt = top.addText(short);
    nameTxt.font = Font.semiboldSystemFont(11);
    nameTxt.textColor = new Color(PALETTE.machineText);
    nameTxt.lineLimit = 1;
    nameTxt.minimumScaleFactor = 0.75;

    pill.addSpacer(3);
    const rateTxt = pill.addText(`${rate.toFixed(1)} vid/p`);
    rateTxt.font = Font.boldSystemFont(15);
    rateTxt.textColor = new Color(isDead ? PALETTE.alertText : PALETTE.goldText);
    rateTxt.lineLimit = 1;
    rateTxt.minimumScaleFactor = 0.75;

    pill.addSpacer(2);
    const metaTxt = pill.addText(`1h: ${item.c60} · ${fmtAgo(item.sec_ago)}`);
    metaTxt.font = Font.regularSystemFont(10);
    metaTxt.textColor = new Color(PALETTE.mutedText);
    metaTxt.lineLimit = 1;
    metaTxt.minimumScaleFactor = 0.75;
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
  nameTxt.minimumScaleFactor = 0.75;

  pill.addSpacer(compact ? 4 : 6);

  const valTxt = pill.addText(`${rate.toFixed(1)} vid/p`);
  valTxt.font = Font.boldSystemFont(compact ? 11 : 12);
  valTxt.textColor = new Color(isDead ? PALETTE.alertText : PALETTE.goldText);
  valTxt.lineLimit = 1;
  valTxt.minimumScaleFactor = 0.75;

  if (!compact && options.showMeta) {
    pill.addSpacer();
    const metaTxt = pill.addText(`${item.c60}/h · ${fmtAgo(item.sec_ago)}`);
    metaTxt.font = Font.regularSystemFont(10);
    metaTxt.textColor = new Color(PALETTE.mutedText);
    metaTxt.lineLimit = 1;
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
  const head = w.addText(`⚡ MuseAI · Σ ${snap.totalRate.toFixed(1)} vid/p (${cfg.windowMinutes}p)`);
  head.font = Font.boldSystemFont(11);
  head.lineLimit = 1;
  for (const it of items.slice(0, 3)) {
    const r = Number(it[snap.rateKey] || 0).toFixed(1);
    const row = w.addText(`${shortMachineName(it.name)}: ${r} vid/p (${fmtAgo(it.sec_ago)})`);
    row.font = Font.mediumSystemFont(11);
    row.lineLimit = 1;
    row.minimumScaleFactor = 0.8;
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

  if (family === "small") {
    w.setPadding(10, 10, 10, 10);
    const hdr = w.addStack();
    hdr.layoutHorizontally();
    hdr.centerAlignContent();
    const title = hdr.addText(`⚡ ${cfg.windowMinutes}p`);
    title.font = Font.boldSystemFont(12);
    title.textColor = new Color(PALETTE.goldText);
    hdr.addSpacer();
    const tm = hdr.addText(timeLabel);
    tm.font = Font.regularSystemFont(10);
    tm.textColor = new Color(snap.stale ? PALETTE.alertText : PALETTE.mutedText);

    w.addSpacer(6);
    for (let i = 0; i < Math.min(3, items.length); i++) {
      addInlinePill(w, items[i], snap.rateKey, { compact: true });
      if (i < Math.min(3, items.length) - 1) w.addSpacer(5);
    }
    w.addSpacer();
    const ftr = w.addText(`Tổng: ${snap.totalRate.toFixed(1)} vid/p`);
    ftr.font = Font.semiboldSystemFont(10);
    ftr.textColor = new Color(PALETTE.mutedText);
    return w;
  }

  if (family === "medium") {
    w.setPadding(11, 13, 11, 13);
    const hdr = w.addStack();
    hdr.layoutHorizontally();
    hdr.centerAlignContent();
    const title = hdr.addText(`⚡ MuseAI Speed (${cfg.windowMinutes}p)`);
    title.font = Font.boldSystemFont(13);
    title.textColor = new Color("#f3f4f6");
    hdr.addSpacer();
    const rightHdr = hdr.addText(`Σ ${snap.totalRate.toFixed(1)} vid/p · ${timeLabel}`);
    rightHdr.font = Font.semiboldSystemFont(11);
    rightHdr.textColor = new Color(snap.stale ? PALETTE.alertText : PALETTE.goldText);

    w.addSpacer(8);
    if (items.length <= 3) {
      // Bố cục 3 thẻ ngang giống hệt thanh Taskbar Windows
      const row = w.addStack();
      row.layoutHorizontally();
      for (let i = 0; i < items.length; i++) {
        addInlinePill(row, items[i], snap.rateKey, { twoLine: true });
        if (i < items.length - 1) row.addSpacer();
      }
    } else {
      const showItems = items.slice(0, 6);
      for (let i = 0; i < showItems.length; i += 2) {
        const row = w.addStack();
        row.layoutHorizontally();
        addInlinePill(row, showItems[i], snap.rateKey, { compact: true });
        if (i + 1 < showItems.length) {
          row.addSpacer(6);
          addInlinePill(row, showItems[i + 1], snap.rateKey, { compact: true });
        }
        if (i + 2 < showItems.length) w.addSpacer(5);
      }
    }

    w.addSpacer();
    const others = snap.others || [];
    const ftrText = others.length
      ? `Máy khác (${snap.totalAllRate.toFixed(1)} tổng): ` +
        others.slice(0, 3).map((o) => `${shortMachineName(o.name)} ${Number(o[snap.rateKey] || 0).toFixed(1)}`).join(" · ")
      : `Cập nhật ${timeLabel} · Nhấn để xem chi tiết`;
    const ftr = w.addText(ftrText);
    ftr.font = Font.regularSystemFont(10);
    ftr.textColor = new Color(PALETTE.mutedText);
    ftr.lineLimit = 1;
    ftr.minimumScaleFactor = 0.8;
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
  const sum = hdr.addText(`Tổng: ${snap.totalAllRate.toFixed(1)} vid/p · ${timeLabel}`);
  sum.font = Font.semiboldSystemFont(11);
  sum.textColor = new Color(snap.stale ? PALETTE.alertText : PALETTE.goldText);

  w.addSpacer(8);
  for (let i = 0; i < Math.min(5, items.length); i++) {
    addInlinePill(w, items[i], snap.rateKey, { showMeta: true });
    w.addSpacer(5);
  }

  const others = snap.others || [];
  if (others.length > 0) {
    w.addSpacer(4);
    const subHdr = w.addText("Máy khác đang chạy:");
    subHdr.font = Font.semiboldSystemFont(11);
    subHdr.textColor = new Color(PALETTE.mutedText);
    w.addSpacer(4);
    const maxExtra = Math.max(0, 9 - Math.min(5, items.length));
    for (let i = 0; i < Math.min(maxExtra, others.length); i++) {
      addInlinePill(w, others[i], snap.rateKey, { compact: true, showMeta: true });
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
  hRow.height = 54;
  const hCell = hRow.addText(
    `⚡ MuseAI Tốc Độ (${cfg.windowMinutes}p) · Tổng ${snap.totalAllRate.toFixed(1)} vid/p`,
    snap.ok
      ? `Cập nhật lúc ${fmtTime(snap.ts)}${snap.stale ? " (dữ liệu cache)" : ""} · Nhấn dòng để xem thử Widget`
      : `Lỗi kết nối: ${snap.error}`
  );
  hCell.titleColor = new Color(snap.ok ? PALETTE.goldText : PALETTE.alertText);
  hCell.subtitleColor = new Color(PALETTE.mutedText);
  table.addRow(hRow);

  const combined = [...(snap.primary || []), ...(snap.others || [])];
  for (const it of combined) {
    const r = Number(it[snap.rateKey] || 0);
    const row = new UITableRow();
    row.height = 52;
    const left = row.addText(
      `${it.name}`,
      `3p: ${it.r3.toFixed(1)} · 5p: ${it.r5.toFixed(1)} · 10p: ${it.r10.toFixed(1)} · 1h: ${it.c60} · ${fmtAgo(it.sec_ago)}`
    );
    left.widthWeight = 72;
    const right = row.addText(`${r.toFixed(1)} vid/p`);
    right.widthWeight = 28;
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
  await table.present(false);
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
