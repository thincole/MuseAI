(() => {
  let latestData = null;
  let cfgDirty = false;
  let mailCfgDirty = false;
  let protonDirty = false;
  let renderCfgDirty = false;
  let hubImpDirty = false;
  let hubPollTimer = null;
  let refreshTimer = null;

  const $ = (id) => document.getElementById(id);
  const fmtInt = (n) => (n === null || n === undefined || Number.isNaN(Number(n))) ? "--" : Number(n).toLocaleString("vi-VN");
  const fmtVnd = (n) => (n === null || n === undefined || Number.isNaN(Number(n))) ? "--" : Number(n).toLocaleString("vi-VN") + "đ";

  let toastTimer = null;
  function showToast(msg, kind = "info") {
    const el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.style.borderColor = kind === "err" ? "#ef4444" : (kind === "ok" ? "#22c55e" : "#38bdf8");
    el.style.display = "block";
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.style.display = "none"; }, 4200);
  }

  function makeEl(tag, attrs = {}, text = null) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "className") el.className = v;
      else if (k === "style") el.setAttribute("style", v);
      else if (k.startsWith("data-")) el.setAttribute(k, String(v));
      else el[k] = v;
    }
    if (text !== null) el.textContent = String(text);
    return el;
  }

  async function apiFetch(url, opts = {}) {
    const r = await fetch(url, opts);
    if (r.status === 401) {
      window.location.replace("/login");
      throw new Error("Phiên đăng nhập hết hạn");
    }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || d.detail || ("HTTP " + r.status));
    return d;
  }

  function addKpiCard(container, title, pillText, pillClass, valueText, valueColor, subLines, meterPct = null) {
    const card = makeEl("div", { className: "stat" });
    const kRow = makeEl("div", { className: "k" });
    kRow.appendChild(makeEl("span", {}, title));
    if (pillText) kRow.appendChild(makeEl("span", { className: "pill " + pillClass }, pillText));
    const vEl = makeEl("div", { className: "v", style: valueColor ? `color:${valueColor}` : "" }, valueText);
    const subEl = makeEl("div", { className: "sub" });
    subLines.forEach((line, idx) => {
      if (idx > 0) subEl.appendChild(document.createElement("br"));
      subEl.appendChild(document.createTextNode(line));
    });
    card.appendChild(kRow);
    card.appendChild(vEl);
    card.appendChild(subEl);
    if (meterPct !== null) {
      const m = makeEl("div", { className: "bar-meter" });
      const fill = makeEl("div", { style: `width:${Math.max(0, Math.min(100, meterPct))}%` });
      m.appendChild(fill);
      card.appendChild(m);
    }
    container.appendChild(card);
  }

  function renderKpis(d) {
    const grid = $("kpiGrid");
    grid.replaceChildren();
    const reg = d.reg || {};
    const sm = d.shopmailmmo || {};
    const gw = d.gateways || {};
    const vid = gw.video || {};
    const wh = d.warehouse || {};
    const roles = wh.roles || {};
    const sys = d.system || {};

    // 1. Tổng acc đã reg
    addKpiCard(
      grid,
      "Tổng Acc Muse Đã Reg",
      `${reg.success_rate_pct || 0}% OK`,
      (reg.success_rate_pct || 0) >= 50 ? "p-ok" : "p-warn",
      fmtInt(reg.reg_total),
      "#38bdf8",
      [
        `1 giờ qua: +${fmtInt(reg.reg_last_1h)} acc/giờ`,
        `TB: ${reg.acc_per_gmail_total || 0} acc / Gmail (${fmtInt(reg.gmails_with_acc_total)} mail ra acc)`,
      ]
    );

    // 2. Reg hôm nay
    addKpiCard(
      grid,
      `Reg Hôm Nay (${reg.today || ""})`,
      `Hôm qua: ${fmtInt(reg.reg_yesterday)}`,
      "p-pri",
      fmtInt(reg.reg_today),
      "#4ade80",
      [
        `Gmail thuê hôm nay: ${fmtInt(reg.mails_rented_today)} mail`,
        `Giá TB hôm nay: ${reg.cost_per_acc_today_vnd ? fmtVnd(reg.cost_per_acc_today_vnd) + "/acc" : "chưa có"}`,
      ]
    );

    // 3. Số dư ShopMailMMO (LIVE)
    const bal = sm.balance;
    const balLow = typeof bal === "number" && bal < 50000;
    const balColor = !sm.online ? "#f87171" : (balLow ? "#fbbf24" : "#4ade80");
    addKpiCard(
      grid,
      "Số Dư ShopMailMMO",
      sm.online ? "LIVE" : "LỖI API",
      sm.online ? (balLow ? "p-warn" : "p-ok") : "p-err",
      sm.online ? fmtVnd(bal) : (sm.error ? "Offline" : "--"),
      balColor,
      sm.online
        ? [
            `Thuê thêm được ~${fmtInt(sm.est_more_gmails)} Gmail (${fmtVnd(sm.unit_price)}/mail)`,
            `Ước tính reg thêm ~${fmtInt(sm.est_more_accs)} acc Muse`,
          ]
        : [sm.error || "Không gọi được API ShopMailMMO"]
    );

    // 4. Tiền đã tiêu (Hôm nay / Tổng)
    addKpiCard(
      grid,
      "Tiền Đã Tiêu (Thực Chi)",
      `Tổng: ${fmtVnd(reg.spend_net_total_vnd)}`,
      "p-dim",
      fmtVnd(reg.spend_net_today_vnd),
      "#fbbf24",
      [
        `Hôm qua: ${fmtVnd(reg.spend_net_yesterday_vnd)} · Tổng thuê: ${fmtInt(reg.mails_rented_total)} mail`,
        `Giá TB toàn bộ: ${reg.cost_per_acc_total_vnd ? fmtVnd(reg.cost_per_acc_total_vnd) + "/acc" : "--"} (hoàn ${fmtInt(reg.refund_orders_total)} đơn)`,
      ]
    );

    // 5. Kho Gmail ShopMailMMO
    const stockOk = typeof sm.stock === "number" && sm.stock > 0;
    addKpiCard(
      grid,
      "Kho Gmail ShopMailMMO",
      stockOk ? "CÒN HÀNG" : "HẾT KHO",
      stockOk ? "p-ok" : "p-err",
      sm.stock !== null && sm.stock !== undefined ? fmtInt(sm.stock) : "--",
      stockOk ? "#38bdf8" : "#f87171",
      [
        `Dịch vụ: ${sm.service || "otp_gmail_museai"} (${fmtVnd(sm.unit_price)})`,
        `Pool đang vắt trên VPS: ${fmtInt(reg.mails_active_pool)} sống / ${fmtInt(reg.mails_expired)} hết hạn`,
      ]
    );

    // 6. Cổng Video Live
    const tn = d.tenant || {};
    const vPort = tn.vnoise_port || 18652;
    const vOnline = vid.status === "ok";
    const vPaused = !!d.controls?.video_paused;
    addKpiCard(
      grid,
      `Cổng Video Noise (:${vPort})`,
      vPaused ? "TẠM DỪNG" : (vOnline ? `p90: ${vid.p90 ? Math.round(vid.p90) + "s" : "--"}` : "OFFLINE"),
      vPaused ? "p-warn" : (vOnline ? "p-ok" : "p-err"),
      `${fmtInt(vid.dang || 0)} / ${fmtInt(vid.tran || 0)} luồng`,
      "#c084fc",
      [
        `TK sẵn sàng: ${fmtInt(vid.tk_du || 0)} (${fmtInt(vid.tk_ranh || 0)} slot rảnh)`,
        `Video hôm nay: ${fmtInt(reg.videos_today)} · Hôm qua: ${fmtInt(reg.videos_yesterday)}`,
      ]
    );

    // 7. Kho Tài Khoản
    if (tn.isolated) {
      addKpiCard(
        grid,
        "Kho TK Muse (Riêng)",
        `Vai video: ${fmtInt(roles.video || 0)}`,
        (roles.video || 0) > 0 ? "p-ok" : "p-warn",
        fmtInt(wh.muse2api_total || 0),
        "#e2e8f0",
        [
          `Đang kích hoạt tạo video: ${fmtInt(wh.muse2api_enabled || 0)} TK`,
          `Tách biệt 100% — tự nạp từ Auto-Reg / Hub riêng / Cookie`,
        ]
      );
    } else {
      addKpiCard(
        grid,
        "Kho TK Nóng (Muse2API)",
        `Mục tiêu: ${fmtInt(wh.target_kho || 0)}`,
        "p-dim",
        fmtInt(wh.muse2api_total || 0),
        "#e2e8f0",
        [
          `Vai video: ${fmtInt(roles.video || 0)} · Dự trữ: ${fmtInt(roles.du_tru || 0)} · LLM: ${fmtInt(roles.llm || 0)}`,
          `Đang bật trong Muse2API: ${fmtInt(wh.muse2api_enabled || 0)} TK`,
        ]
      );
    }

    // 8. Tài nguyên VPS & ProtonVPN
    addKpiCard(
      grid,
      "Tài Nguyên VPS & Proton",
      `Load ${String(sys.loadavg || "").split(" ")[0] || "--"}`,
      (sys.ram_used_pct || 0) >= 85 ? "p-warn" : "p-ok",
      `${sys.ram_avail_gb ?? "--"} GB RAM trống`,
      "#34d399",
      [
        `Đĩa trống: ${sys.disk_free_gb ?? "--"}/${sys.disk_total_gb ?? "--"} GB · ${sys.cpu_cores || 0} CPU`,
        tn.isolated
          ? `ProtonVPN riêng: ${tn.proton_configured ? "Đã cài (" + (tn.proton_user_masked || "OK") + ")" : "Chưa cài"} · ${tn.reg_lanes || 2} làn reg`
          : `ProtonVPN: ${sys.proton_accounts || 0} TK · Còn trống: ${sys.proton_free_slots ?? "?"} kết nối`,
      ],
      sys.ram_used_pct || 0
    );

    // 9. Nguồn Gmail otpcodesms.com
    const ocs = d.otpcodesms || {};
    const ocsOnline = !!ocs.online;
    const ocsBal = ocs.balance;
    const ocsLow = typeof ocsBal === "number" && ocsBal < 30000;
    const ocsVal = ocs.api_key_set
      ? (ocsOnline ? fmtVnd(ocsBal) : "Lỗi API")
      : "Chưa cài";
    const ocsColor = !ocs.api_key_set ? "#94a3b8" : (!ocsOnline ? "#f87171" : (ocsLow ? "#fbbf24" : "#38bdf8"));
    const ocsVers = Array.isArray(ocs.versions) && ocs.versions.length ? ocs.versions : [ocs.version || "v4"];
    const ocsSrvTag = ocsVers.map((v) => String(v).toUpperCase()).join("→");
    const ocsPill = ocs.enabled
      ? (ocsOnline ? `BẬT · ${ocsSrvTag}` : "BẬT · LỖI API")
      : (ocs.api_key_set ? "ĐÃ CÀI · TẮT" : "CHƯA BẬT");
    const ocsPillCls = ocs.enabled ? (ocsOnline ? "p-ok" : "p-err") : "p-dim";
    const sStats = ocs.server_stats || {};
    const srvDetails = ocsVers
      .map((v) => {
        const st = sStats[v];
        if (!st) return `${v.toUpperCase()}: --`;
        const stk = st.stock !== null && st.stock !== undefined ? ` (${fmtInt(st.stock)})` : "";
        return `${v.toUpperCase()}: ${fmtVnd(st.price)}${stk}`;
      })
      .join(" · ");
    const ocsStockTxt = ocs.stock !== null && ocs.stock !== undefined ? ` · Kho: ${fmtInt(ocs.stock)}` : "";
    const ocsPriceTxt = ocs.unit_price ? ` (${fmtVnd(ocs.unit_price)}/mail)` : "";
    addKpiCard(
      grid,
      "Thuê Gmail otpcodesms.com",
      ocsPill,
      ocsPillCls,
      ocsVal,
      ocsColor,
      ocs.api_key_set
        ? (ocsOnline
            ? [
                `DV ${ocs.service || "museai"} · ${srvDetails || (ocsPriceTxt + ocsStockTxt)}`,
                ocs.est_more_gmails
                  ? `Thuê thêm ~${fmtInt(ocs.est_more_gmails)} Gmail (~${fmtInt(ocs.est_more_accs)} acc) · Pool: ${fmtInt(ocs.pool_active)} sống / ${fmtInt(ocs.pool_expired)} xong`
                  : `Pool đang vắt: ${fmtInt(ocs.pool_active)} sống / ${fmtInt(ocs.pool_expired)} xong`,
              ]
            : [ocs.error || "Không kết nối được otpcodesms.com"])
        : [
            "Hỗ trợ Server Gmail V4 (650đ) · V2 (750đ) · V3 · V1",
            "Dán API Key bên dưới để chạy dự phòng khi ShopMailMMO hết kho",
          ]
    );
  }

  function renderHourlyChart(d) {
    const reg = d.reg || {};
    const arr = Array.isArray(reg.reg_today_by_hour) ? reg.reg_today_by_hour : new Array(24).fill(0);
    const maxV = Math.max(1, ...arr);
    const curHour = parseInt((d.generated_at || "").slice(11, 13), 10);
    $("todayLabel").textContent = reg.today || "--";
    $("hourlySummary").textContent = `${fmtInt(reg.reg_today || 0)} acc hôm nay`;

    const wrap = $("hourlyChart");
    wrap.replaceChildren();
    arr.forEach((v, hr) => {
      const col = makeEl("div", { className: "bar-col", title: `${String(hr).padStart(2, "0")}:00 — ${v} acc` });
      col.appendChild(makeEl("div", { className: "bar-val" }, v > 0 ? String(v) : ""));
      const pct = v > 0 ? Math.max(6, Math.round((v / maxV) * 100)) : 2;
      const cls = v === 0 ? "bar-fill zero" : (hr === curHour ? "bar-fill cur" : "bar-fill");
      col.appendChild(makeEl("div", { className: cls, style: `height:${pct}%` }));
      col.appendChild(makeEl("div", { className: "bar-lbl" }, String(hr).padStart(2, "0")));
      wrap.appendChild(col);
    });

    const bar = $("failSummaryBar");
    bar.replaceChildren();
    bar.appendChild(makeEl("span", {}, `Tổng lượt thử (CSV): ${fmtInt(reg.attempts_total)} · Thành công: ${fmtInt(reg.ok_total_csv)} · Lỗi: ${fmtInt(reg.fail_total_csv)}`));
    const topF = (reg.top_fail_reasons || []).slice(0, 3).map((x) => `${x.reason}: ${x.count}`).join(" · ");
    if (topF) bar.appendChild(makeEl("span", {}, `Top lỗi: ${topF}`));
  }

  function renderDailyTable(d) {
    const rows = (d.reg && Array.isArray(d.reg.daily)) ? d.reg.daily : [];
    $("dailyDaysBadge").textContent = `${rows.length} ngày`;
    const tb = $("dailyTbody");
    tb.replaceChildren();
    if (!rows.length) {
      const tr = makeEl("tr");
      tr.appendChild(makeEl("td", { colSpan: 8, style: "text-align:center;color:#94a3b8;padding:16px" }, "Chưa có dữ liệu theo ngày."));
      tb.appendChild(tr);
      return;
    }
    rows.forEach((r) => {
      const tr = makeEl("tr");
      const isToday = r.date === d.reg?.today;
      const tdDate = makeEl("td");
      tdDate.appendChild(makeEl("b", {}, r.date));
      if (isToday) tdDate.appendChild(makeEl("span", { className: "pill p-pri", style: "margin-left:6px" }, "Hôm nay"));
      tr.appendChild(tdDate);
      tr.appendChild(makeEl("td", { className: "num", style: "color:#4ade80;font-weight:700" }, fmtInt(r.reg_ok)));
      tr.appendChild(makeEl("td", { className: "num" }, fmtInt(r.gmails_rented)));
      tr.appendChild(makeEl("td", { className: "num" }, r.acc_per_gmail ? `${r.acc_per_gmail}x` : "--"));
      tr.appendChild(makeEl("td", { className: "num", style: "color:#94a3b8" }, fmtInt(r.refund_orders)));
      tr.appendChild(makeEl("td", { className: "num", style: "color:#fbbf24;font-weight:700" }, fmtVnd(r.spend_net_vnd)));
      tr.appendChild(makeEl("td", { className: "num" }, r.cost_per_acc_vnd ? fmtVnd(r.cost_per_acc_vnd) : "--"));
      tr.appendChild(makeEl("td", { className: "num", style: "color:#c084fc;font-weight:700" }, fmtInt(r.videos_ok)));
      tb.appendChild(tr);
    });
  }

  function renderRecentAccounts(d) {
    const q = ($("searchAccInput").value || "").trim().toLowerCase();
    const list = (d.reg && Array.isArray(d.reg.recent_accounts)) ? d.reg.recent_accounts : [];
    const filtered = q
      ? list.filter((a) => (a.muse || "").toLowerCase().includes(q) || (a.gmail || "").toLowerCase().includes(q))
      : list;
    const tb = $("recentAccTbody");
    tb.replaceChildren();
    if (!filtered.length) {
      const tr = makeEl("tr");
      tr.appendChild(makeEl("td", { colSpan: 4, style: "text-align:center;color:#94a3b8;padding:14px" }, "Không có tài khoản khớp bộ lọc."));
      tb.appendChild(tr);
      return;
    }
    filtered.forEach((a) => {
      const tr = makeEl("tr");
      tr.appendChild(makeEl("td", { style: "color:#94a3b8" }, a.time || "--"));
      tr.appendChild(makeEl("td", { style: "color:#38bdf8;font-family:monospace" }, a.muse || "--"));
      tr.appendChild(makeEl("td", { style: "font-family:monospace" }, a.gmail || "--"));
      tr.appendChild(makeEl("td", {}, a.invite || "--"));
      tb.appendChild(tr);
    });
  }

  function applyTenantUi(d) {
    const tn = d.tenant || {};
    const iso = !!tn.isolated;
    if (tn.title && $("dashTitleText")) $("dashTitleText").textContent = "☁️ " + tn.title;
    if (tn.badge && $("dashBadgeText")) $("dashBadgeText").textContent = tn.badge;
    if (tn.title) document.title = `${tn.title}${tn.badge ? " — " + tn.badge : ""}`;

    const maxT = tn.max_threads || 120;
    if ($("rdThreadsLabel")) $("rdThreadsLabel").textContent = `Luồng render tối đa (1–${maxT})`;
    if ($("rdThreads")) $("rdThreads").max = String(maxT);
    const maxFF = tn.max_ffmpeg || 6;
    if ($("rdFfmpeg")) $("rdFfmpeg").max = String(maxFF);

    if ($("cfgQltkMinWrap")) $("cfgQltkMinWrap").style.display = iso ? "none" : "";
    if ($("protonAuthSection")) $("protonAuthSection").style.display = iso ? "" : "none";
    if ($("manualCookieBox")) $("manualCookieBox").style.display = iso ? "" : "none";
    if ($("hubOpenLink")) $("hubOpenLink").style.display = iso ? "none" : "";
    if ($("hubImpEnableVideoWrap")) $("hubImpEnableVideoWrap").style.display = iso ? "none" : "";
    if (iso && $("hubCardTitle")) {
      $("hubCardTitle").textContent = "☁️ Nạp Tài Khoản Muse (Từ Hub Riêng Hoặc Dán Cookie Trực Tiếp)";
    }
    if (iso && $("hubImpUrl")) {
      $("hubImpUrl").placeholder = "https://hub-cua-ban.example.com (tùy chọn)";
    }
    if (iso && $("btnRunQltk")) {
      $("btnRunQltk").textContent = "♻️ Đồng bộ TK ngay";
    }
    if (iso) {
      const pPill = $("protonStatusPill");
      if (pPill) {
        pPill.textContent = tn.proton_configured ? "✅ Đã cấu hình" : "⚠️ Chưa cài ProtonVPN";
        pPill.className = "pill " + (tn.proton_configured ? "p-ok" : "p-warn");
      }
      if ($("protonUserMasked")) $("protonUserMasked").textContent = tn.proton_user_masked || "chưa có";
      const maxL = tn.max_reg_lanes || 3;
      if ($("protonLanesLabel")) $("protonLanesLabel").textContent = `Số làn Reg (1–${maxL})`;
      if ($("protonLanes")) {
        $("protonLanes").max = String(maxL);
        if (!protonDirty) $("protonLanes").value = String(tn.reg_lanes ?? 2);
      }
    }
  }

  function renderControlsAndServices(d) {
    const c = d.controls || {};
    const sm = d.shopmailmmo || {};
    const vid = (d.gateways && d.gateways.video) || {};

    const btnReg = $("btnToggleReg");
    btnReg.textContent = c.reg_paused ? "▶ Bật lại Reg" : "⏸ Dừng Reg";
    btnReg.className = c.reg_paused ? "ok" : "warn";

    const btnVid = $("btnToggleVideo");
    btnVid.textContent = c.video_paused ? "▶ Mở lại Video" : "⏸ Tạm dừng Video";
    btnVid.className = c.video_paused ? "ok" : "sec";

    if (!cfgDirty) {
      $("cfgTran24h").value = String(c.tran_24h ?? 2);
      $("cfgMoiTk").value = String(c.moi_tk ?? 1);
      $("cfgNganSach").value = String(c.ngan_sach ?? 14);
      $("cfgQltkMin").value = String(c.qltk_video_min ?? 2000);
    }

    const dang = Number(vid.dang || 0);
    $("cfgInFlightHint").textContent = dang > 0
      ? `⚠️ Đang có ${dang} video chạy (chỉ nên lưu, đợi về 0 hãy restart)`
      : "✅ Đang rảnh (0 video chạy) — restart an toàn";

    $("shopmailKeyMasked").textContent = sm.api_key_masked || "chưa có";
    $("shopmailEmail").textContent = sm.email || "--";

    const ocs = d.otpcodesms || {};
    if ($("ocsKeyMasked")) $("ocsKeyMasked").textContent = ocs.api_key_masked || (ocs.api_key_set ? "đã lưu" : "chưa có");
    if (!mailCfgDirty) {
      if ($("cfgUseShopmail")) $("cfgUseShopmail").checked = ocs.shopmail_auto_refill !== false;
      if ($("cfgUseOtpCodeSms")) $("cfgUseOtpCodeSms").checked = !!ocs.otpcodesms_auto_refill;
      if ($("cfgOtpMode")) $("cfgOtpMode").value = ocs.gmail_otp_mode || "auto";
      if ($("cfgOcsVersion")) $("cfgOcsVersion").value = ocs.version || "v4";
      const vs = Array.isArray(ocs.versions) && ocs.versions.length ? ocs.versions : [ocs.version || "v4"];
      if ($("cfgOcsSrvV4")) $("cfgOcsSrvV4").checked = vs.includes("v4");
      if ($("cfgOcsSrvV2")) $("cfgOcsSrvV2").checked = vs.includes("v2");
      if ($("cfgOcsSrvV3")) $("cfgOcsSrvV3").checked = vs.includes("v3");
      if ($("cfgOcsSrvV1")) $("cfgOcsSrvV1").checked = vs.includes("v1");
      if ($("cfgOcsService")) $("cfgOcsService").value = ocs.service || "museai";
      if ($("cfgOcsQty")) $("cfgOcsQty").value = String(ocs.refill_qty ?? 3);
      if ($("cfgOcsBase")) $("cfgOcsBase").value = ocs.api_base || "https://otpcodesms.com";
    }

    const sys = d.system || {};
    $("sysResBadge").textContent = `${sys.hostname || "vps"} · Uptime ${sys.uptime_hours || 0}h`;

    const svcGrid = $("svcGrid");
    svcGrid.replaceChildren();
    (d.services || []).forEach((s) => {
      const box = makeEl("div", { className: "svc-item" });
      const left = makeEl("div");
      left.appendChild(makeEl("div", { style: "font-weight:600" }, s.label));
      const ok = s.status === "active" || s.status === "running";
      left.appendChild(makeEl("span", { className: "pill " + (ok ? "p-ok" : "p-err"), style: "margin-top:3px" }, s.status));
      box.appendChild(left);
      if (s.restartable) {
        const b = makeEl("button", {
          className: "sec",
          type: "button",
          style: "padding:4px 8px;font-size:11px",
          "data-restart-unit": s.unit,
        }, "↻ Restart");
        box.appendChild(b);
      }
      svcGrid.appendChild(box);
    });

    const logs = (d.reg && Array.isArray(d.reg.recent_logs)) ? d.reg.recent_logs : [];
    $("regLogBox").textContent = logs.length ? logs.join("\n") : "Chưa có dòng nhật ký reg gần đây.";
  }

  function renderVpsRenderPanel(d) {
    const rd = d.render || {};
    const cfg = rd.config || {};
    const st = rd.status || {};
    const sto = rd.storage || {};

    const stateMap = {
      running: ["🟢 Đang render 24/7", "p-ok"],
      waiting_accounts: ["😴 Chờ TK mở khóa 24h", "p-warn"],
      waiting_jobs: ["⏳ Chờ SP mới từ DB", "p-pri"],
      draining: ["🟡 Đang dừng êm...", "p-warn"],
      disk_low: ["🔴 Đĩa VPS sắp đầy", "p-err"],
      stopped: ["⏸ Đang tắt", "p-dim"],
      service_stopped: ["🔴 Service tắt", "p-err"],
    };
    const [sTxt, sCls] = stateMap[st.state] || [st.state || "--", "p-dim"];
    const pill = $("renderStatePill");
    pill.textContent = sTxt;
    pill.className = "pill " + sCls;

    $("renderMetricsBadge").textContent =
      `Luồng ${st.active_workers || 0} (Muse ${st.in_flight_muse || 0} · FFmpeg ${st.in_flight_ffmpeg || 0}) · ${st.vpm || 0} vid/p · Xong nay: ${fmtInt(st.completed_today || 0)} · Tổng: ${fmtInt(st.completed_total || 0)}`;

    const btnT = $("btnToggleRender");
    const isEn = !!cfg.enabled;
    btnT.textContent = isEn ? "⏹ Dừng êm Render VPS" : "▶ Bật Render 24/7";
    btnT.className = isEn ? "warn" : "ok";

    if (!renderCfgDirty) {
      $("rdRoundMode").value = cfg.round_mode || "v2";
      $("rdMarket").value = cfg.market || "PH";
      $("rdSortBy").value = cfg.sort_by || "commission";
      $("rdMinComm").value = String(cfg.min_commission ?? 1);
      $("rdMinSold").value = String(cfg.min_sold ?? 0);
      $("rdMinMonthly").value = String(cfg.min_monthly_sold ?? 0);
      $("rdMinPrice").value = String(cfg.min_price ?? 0);
      $("rdMaxPrice").value = cfg.max_price === null || cfg.max_price === undefined ? "" : String(cfg.max_price);
      $("rdMinItemId").value = String(cfg.min_item_id ?? 1);
      $("rdThreads").value = String(cfg.threads ?? 20);
      $("rdFfmpeg").value = String(cfg.ffmpeg_concurrency ?? 2);
      $("rdLang").value = cfg.lang || "ph";
      $("rdStyle").value = cfg.review_style || "🎲 Random V2 (Không mặt)";
      $("rdOutro").value = cfg.outro_variant || "blur_card_pan_rl";
      $("rdMinDisk").value = String(cfg.min_disk_free_gb ?? 15);
      $("rdOutputFolder").value = cfg.output_folder || "";
      $("rdGroupByDate").checked = cfg.group_by_date !== false;
      $("rdAutoThreads").checked = cfg.auto_threads !== false;
    }
    updateRenderOutputPreview(sto.videos_root || "/var/lib/shopapi/muse/videos");

    const tn = d.tenant || {};
    const capTxt = (tn.max_warehouse_gb && tn.max_warehouse_gb > 0) ? ` / tối đa ${tn.max_warehouse_gb} GB` : "";
    $("renderStorageSummary").textContent =
      `📦 Kho chờ tải về PC: ${fmtInt(sto.file_count || 0)} video (${sto.total_gb >= 1 ? sto.total_gb + " GB" : (sto.total_mb || 0) + " MB"}${capTxt}) · Đĩa VPS trống: ${st.disk_free_gb ?? "--"} GB`;

    const tb = $("renderFoldersTbody");
    tb.replaceChildren();
    const folders = Array.isArray(sto.by_folder) ? sto.by_folder : [];
    if (!folders.length) {
      const tr = makeEl("tr");
      tr.appendChild(makeEl("td", { colSpan: 3, style: "text-align:center;color:#94a3b8;padding:14px" }, "Chưa có video nào chờ tải về máy tính."));
      tb.appendChild(tr);
    } else {
      folders.forEach((f) => {
        const tr = makeEl("tr");
        tr.appendChild(makeEl("td", { style: "font-family:monospace;color:#38bdf8" }, f.folder));
        tr.appendChild(makeEl("td", { className: "num", style: "font-weight:700;color:#4ade80" }, fmtInt(f.count)));
        tr.appendChild(makeEl("td", { className: "num" }, `${f.mb} MB`));
        tb.appendChild(tr);
      });
    }

    const rlogs = Array.isArray(st.recent_logs) ? st.recent_logs : [];
    $("renderLogBox").textContent = rlogs.length ? rlogs.join("\n") : "Chưa có nhật ký render trên VPS.";
  }

  function renderHubImportPanel(d) {
    const hi = d.hub_import || {};
    const cfg = hi.config || {};
    const st = hi.status || {};
    if (!$("hubImportCard")) return;

    if ($("hubImpKeyMasked")) {
      $("hubImpKeyMasked").textContent = cfg.hub_api_key_masked || (cfg.hub_api_key_set ? "đã lưu" : "chưa có");
    }
    if (!hubImpDirty) {
      const tn = d.tenant || {};
      if ($("hubImpUrl")) $("hubImpUrl").value = cfg.hub_url || (tn.isolated ? "" : "https://hub.aptm.io.vn");
      if ($("hubImpClientId")) $("hubImpClientId").value = cfg.client_id ?? (tn.client_id || "VPS-KT18");
      if ($("hubImpLimit")) $("hubImpLimit").value = String(cfg.limit ?? 300);
      if ($("hubImpAliveOnly")) $("hubImpAliveOnly").checked = cfg.alive_only !== false;
      if ($("hubImpReqVml")) $("hubImpReqVml").checked = cfg.require_vml !== false;
      if ($("hubImpEnableVideo")) $("hubImpEnableVideo").checked = cfg.enable_video !== false;
    }

    const pill = $("hubImportPill");
    const btnPull = $("btnHubPull");
    if (st.running) {
      pill.textContent = `⏳ Đang kéo (${fmtInt((st.imported_hot || 0) + (st.imported_cold || 0))}/${fmtInt(st.candidate_new || 0)})`;
      pill.className = "pill p-warn";
      if (btnPull) btnPull.disabled = true;
      if (!hubPollTimer) {
        hubPollTimer = setInterval(pollHubImportStatus, 2500);
      }
    } else {
      if (btnPull) btnPull.disabled = false;
      if (st.last_error) {
        pill.textContent = "❌ Lỗi gần nhất";
        pill.className = "pill p-err";
      } else if (st.finished_at) {
        pill.textContent = "✅ Hoàn tất";
        pill.className = "pill p-ok";
      } else {
        pill.textContent = cfg.hub_api_key_set ? "Sẵn sàng" : "Chưa có API Key";
        pill.className = "pill p-dim";
      }
      if (hubPollTimer) {
        clearInterval(hubPollTimer);
        hubPollTimer = null;
      }
    }

    if ($("hubImportBadge")) {
      $("hubImportBadge").textContent = `Tổng đã kéo từ Hub: ${fmtInt(st.total_imported_lifetime || 0)} TK`;
    }

    if (st.last_summary && $("hubImportSummary")) {
      $("hubImportSummary").textContent = st.last_summary;
    }
    const hlogs = Array.isArray(st.recent_logs) ? st.recent_logs : [];
    const lbox = $("hubImportLogBox");
    if (lbox) {
      if (hlogs.length) {
        lbox.style.display = "block";
        lbox.textContent = hlogs.join("\n");
        lbox.scrollTop = lbox.scrollHeight;
      } else {
        lbox.style.display = "none";
      }
    }
  }

  async function pollHubImportStatus() {
    try {
      const r = await apiFetch("/api/hub-import/status");
      renderHubImportPanel({ hub_import: r });
      if (!r?.status?.running) {
        await loadOverview(false);
      }
    } catch (_) {}
  }

  async function loadOverview(force = false) {
    try {
      const d = await apiFetch("/api/overview" + (force ? "?refresh=1" : ""));
      latestData = d;
      $("serverTimeBadge").textContent = d.generated_at || "--";
      applyTenantUi(d);
      renderKpis(d);
      renderVpsRenderPanel(d);
      renderHubImportPanel(d);
      renderHourlyChart(d);
      renderDailyTable(d);
      renderRecentAccounts(d);
      renderControlsAndServices(d);
    } catch (e) {
      showToast("Lỗi tải dữ liệu: " + e.message, "err");
    }
  }

  // Event bindings (no inline onclick)
  ["cfgTran24h", "cfgMoiTk", "cfgNganSach", "cfgQltkMin"].forEach((id) => {
    $(id).addEventListener("input", () => { cfgDirty = true; });
  });
  ["cfgUseShopmail", "cfgUseOtpCodeSms", "cfgOtpMode", "cfgOcsVersion", "cfgOcsSrvV4", "cfgOcsSrvV2", "cfgOcsSrvV3", "cfgOcsSrvV1", "cfgOcsService", "cfgOcsQty", "cfgOcsBase", "newOtpCodeSmsKey"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", () => { mailCfgDirty = true; });
    el.addEventListener("change", () => { mailCfgDirty = true; });
  });

  $("cfgOcsVersion")?.addEventListener("change", () => {
    const v = $("cfgOcsVersion")?.value || "v4";
    const mapChk = { v4: "cfgOcsSrvV4", v2: "cfgOcsSrvV2", v3: "cfgOcsSrvV3", v1: "cfgOcsSrvV1" };
    if (mapChk[v] && $(mapChk[v])) $(mapChk[v]).checked = true;
  });
  function updateRenderOutputPreview(rootOverride) {
    const el = $("rdOutputPreview");
    if (!el) return;
    const root = (rootOverride || latestData?.render?.storage?.videos_root || "/var/lib/shopapi/muse/videos").replace(/\/+$/, "");
    let custom = ($("rdOutputFolder")?.value || "").trim().replace(/\\/g, "/");
    if (custom.startsWith(root + "/")) custom = custom.slice(root.length + 1);
    else if (custom === root) custom = "";
    custom = custom.replace(/^\/+|\/+$/g, "");
    const mkt = ($("rdMarket")?.value || "PH").toUpperCase();
    const rmode = $("rdRoundMode")?.value || "v2";
    const rndTag = rmode === "v1" ? "V1" : (rmode === "v2" ? "V2" : "V1|V2");
    const grp = custom || `${mkt}_${rndTag}`;
    const byDate = $("rdGroupByDate") ? !!$("rdGroupByDate").checked : true;
    const now = new Date();
    const dd = String(now.getDate()).padStart(2, "0");
    const mm = String(now.getMonth() + 1).padStart(2, "0");
    const yyyy = now.getFullYear();
    const tail = byDate ? `${dd}-${mm}-${yyyy}/<item_id>.mp4` : `<item_id>.mp4`;
    el.textContent = `📁 Đường dẫn lưu trên VPS: ${root}/${grp}/${tail}  (Windows sync mặc định -> D:\\${grp.replace(/\//g, "\\")}\\${tail.replace(/\//g, "\\")})`;
  }

  [
    "rdRoundMode", "rdMarket", "rdSortBy", "rdMinComm", "rdMinSold", "rdMinMonthly",
    "rdMinPrice", "rdMaxPrice", "rdMinItemId", "rdThreads", "rdFfmpeg",
    "rdLang", "rdStyle", "rdOutro", "rdMinDisk", "rdOutputFolder", "rdGroupByDate", "rdAutoThreads",
  ].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", () => { renderCfgDirty = true; updateRenderOutputPreview(); });
    el.addEventListener("change", () => { renderCfgDirty = true; updateRenderOutputPreview(); });
  });

  function collectRenderCfgPayload() {
    const mpRaw = ($("rdMaxPrice").value || "").trim();
    return {
      round_mode: $("rdRoundMode").value,
      market: $("rdMarket").value,
      sort_by: $("rdSortBy").value,
      min_commission: parseFloat($("rdMinComm").value) || 0,
      min_sold: parseInt($("rdMinSold").value, 10) || 0,
      min_monthly_sold: parseInt($("rdMinMonthly").value, 10) || 0,
      min_price: parseFloat($("rdMinPrice").value) || 0,
      max_price: mpRaw === "" ? null : parseFloat(mpRaw),
      min_item_id: parseInt($("rdMinItemId").value, 10) || 0,
      threads: parseInt($("rdThreads").value, 10) || 20,
      auto_threads: !!$("rdAutoThreads").checked,
      ffmpeg_concurrency: parseInt($("rdFfmpeg").value, 10) || 2,
      lang: $("rdLang").value,
      review_style: $("rdStyle").value,
      outro_variant: $("rdOutro").value,
      output_folder: ($("rdOutputFolder")?.value || "").trim(),
      group_by_date: $("rdGroupByDate") ? !!$("rdGroupByDate").checked : true,
      min_disk_free_gb: parseFloat($("rdMinDisk").value) || 15,
    };
  }

  $("btnSaveRenderCfg").addEventListener("click", async () => {
    try {
      const r = await apiFetch("/api/render/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectRenderCfgPayload()),
      });
      renderCfgDirty = false;
      showToast(r.message || "Đã lưu cấu hình Render VPS!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi lưu cấu hình Render: " + e.message, "err");
    }
  });

  $("btnToggleRender").addEventListener("click", async () => {
    const curEn = !!latestData?.render?.config?.enabled;
    try {
      if (!curEn && renderCfgDirty) {
        await apiFetch("/api/render/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(collectRenderCfgPayload()),
        });
        renderCfgDirty = false;
      }
      const r = await apiFetch("/api/render/toggle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !curEn }),
      });
      showToast(r.message || "Đã cập nhật trạng thái Render VPS!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi bật/tắt Render VPS: " + e.message, "err");
    }
  });

  ["hubImpUrl", "hubImpKey", "hubImpClientId", "hubImpLimit", "hubImpAliveOnly", "hubImpReqVml", "hubImpEnableVideo"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", () => { hubImpDirty = true; });
    el.addEventListener("change", () => { hubImpDirty = true; });
  });

  function collectHubImpPayload() {
    const p = {
      hub_url: ($("hubImpUrl")?.value || "https://hub.aptm.io.vn").trim(),
      client_id: ($("hubImpClientId")?.value || "").trim(),
      limit: Math.max(0, parseInt($("hubImpLimit")?.value, 10) || 0),
      alive_only: !!$("hubImpAliveOnly")?.checked,
      require_vml: !!$("hubImpReqVml")?.checked,
      enable_video: !!$("hubImpEnableVideo")?.checked,
      auto_bump_qltk_min: !!$("hubImpEnableVideo")?.checked,
    };
    const k = ($("hubImpKey")?.value || "").trim();
    if (k) p.hub_api_key = k;
    return p;
  }

  $("btnHubSave")?.addEventListener("click", async () => {
    try {
      const r = await apiFetch("/api/hub-import/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectHubImpPayload()),
      });
      hubImpDirty = false;
      if ($("hubImpKey")) $("hubImpKey").value = "";
      showToast(r.message || "Đã lưu cấu hình Hub!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi lưu cấu hình Hub: " + e.message, "err");
    }
  });

  $("btnHubCheck")?.addEventListener("click", async () => {
    const sum = $("hubImportSummary");
    if (sum) sum.textContent = "⏳ Đang kết nối kiểm tra kho tài khoản trên hub.aptm.io.vn...";
    try {
      const r = await apiFetch("/api/hub-import/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectHubImpPayload()),
      });
      hubImpDirty = false;
      if ($("hubImpKey")) $("hubImpKey").value = "";
      if (sum) sum.textContent = "✅ " + (r.message || "Kết nối Hub thành công!");
      showToast(r.message || "Kiểm tra Hub OK!", "ok");
    } catch (e) {
      if (sum) sum.textContent = "❌ " + e.message;
      showToast("Lỗi kiểm tra Hub: " + e.message, "err");
    }
  });

  $("btnHubPull")?.addEventListener("click", async () => {
    const p = collectHubImpPayload();
    const limTxt = p.limit > 0 ? `tối đa ${p.limit} TK mới` : "TẤT CẢ TK sống mới";
    if (!confirm(`Kéo ${limTxt} từ ${p.hub_url} về kho Muse2API trên VPS để tạo video?`)) return;
    try {
      const r = await apiFetch("/api/hub-import/pull", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(p),
      });
      hubImpDirty = false;
      if ($("hubImpKey")) $("hubImpKey").value = "";
      showToast(r.message || "Đã bắt đầu kéo TK từ Hub!", "ok");
      await pollHubImportStatus();
      if (!hubPollTimer) hubPollTimer = setInterval(pollHubImportStatus, 2500);
    } catch (e) {
      showToast("Lỗi kéo TK từ Hub: " + e.message, "err");
    }
  });

  $("btnReleaseStuck").addEventListener("click", async () => {
    const cid = latestData?.tenant?.client_id || latestData?.render?.config?.client_id || "VPS-KT18";
    if (!confirm(`Nhả toàn bộ SP đang kẹt processing của ${cid} về lại Database Shopee?`)) return;
    try {
      const r = await apiFetch("/api/render/release-stuck", { method: "POST" });
      showToast(r.message || "Đã nhả SP kẹt!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi nhả SP kẹt: " + e.message, "err");
    }
  });

  ["protonUser", "protonPass", "protonLanes"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", () => { protonDirty = true; });
    el.addEventListener("change", () => { protonDirty = true; });
  });

  $("btnSaveProtonAuth")?.addEventListener("click", async () => {
    const payload = {
      username: ($("protonUser")?.value || "").trim(),
      password: ($("protonPass")?.value || "").trim(),
      lanes: parseInt($("protonLanes")?.value, 10) || 2,
    };
    try {
      const r = await apiFetch("/api/actions/update-proton-auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      protonDirty = false;
      if ($("protonUser")) $("protonUser").value = "";
      if ($("protonPass")) $("protonPass").value = "";
      showToast(r.message || "Đã lưu cấu hình ProtonVPN!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi lưu ProtonVPN: " + e.message, "err");
    }
  });

  $("btnImportManualCookies")?.addEventListener("click", async () => {
    const raw = ($("manualCookieTxt")?.value || "").trim();
    if (!raw) { showToast("Chưa dán danh sách cookie!", "err"); return; }
    try {
      const r = await apiFetch("/api/actions/import-cookies", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch: raw }),
      });
      if ($("manualCookieTxt")) $("manualCookieTxt").value = "";
      showToast(r.message || "Đã nạp cookie vào kho Video riêng!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi nạp cookie: " + e.message, "err");
    }
  });

  $("searchAccInput").addEventListener("input", () => {
    if (latestData) renderRecentAccounts(latestData);
  });

  $("btnRefreshNow").addEventListener("click", () => {
    showToast("Đang cập nhật dữ liệu mới nhất (+ShopMailMMO live)...", "info");
    loadOverview(true);
  });

  $("btnLogout").addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    window.location.replace("/login");
  });

  $("btnToggleReg").addEventListener("click", async () => {
    const curPaused = !!latestData?.controls?.reg_paused;
    const msg = curPaused ? "Bật lại Auto-Reg tài khoản Muse?" : "Tạm dừng Auto-Reg tài khoản Muse trên VPS?";
    if (!confirm(msg)) return;
    try {
      const r = await apiFetch("/api/actions/reg-toggle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paused: !curPaused }),
      });
      showToast(r.message || "Đã cập nhật trạng thái Reg", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi: " + e.message, "err");
    }
  });

  $("btnToggleVideo").addEventListener("click", async () => {
    const curPaused = !!latestData?.controls?.video_paused;
    try {
      const r = await apiFetch("/api/actions/video-toggle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paused: !curPaused }),
      });
      showToast(r.message || "Đã cập nhật trạng thái cổng video", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi: " + e.message, "err");
    }
  });

  $("btnRunQltk").addEventListener("click", async () => {
    try {
      const r = await apiFetch("/api/actions/run-qltk", { method: "POST" });
      showToast(r.message || "Đã chạy quan-ly-tk", "ok");
    } catch (e) {
      showToast("Lỗi: " + e.message, "err");
    }
  });

  async function saveVideoCfg(restartNow) {
    const payload = {
      tran_24h: parseInt($("cfgTran24h").value, 10) || 2,
      moi_tk: parseInt($("cfgMoiTk").value, 10) || 1,
      ngan_sach: parseInt($("cfgNganSach").value, 10) || 14,
      qltk_video_min: parseInt($("cfgQltkMin").value, 10) || 2000,
      restart_now: restartNow,
    };
    try {
      const r = await apiFetch("/api/actions/update-video-config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      cfgDirty = false;
      showToast(r.message || "Đã lưu cấu hình!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Lỗi lưu cấu hình: " + e.message, "err");
    }
  }

  $("btnSaveCfg").addEventListener("click", () => saveVideoCfg(false));
  $("btnSaveRestartCfg").addEventListener("click", () => saveVideoCfg(true));

  $("btnLoadOcsServices")?.addEventListener("click", async () => {
    const btn = $("btnLoadOcsServices");
    if (btn) btn.disabled = true;
    try {
      const payload = {
        version: $("cfgOcsVersion")?.value || "v3",
        api_base: ($("cfgOcsBase")?.value || "https://otpcodesms.com").trim(),
      };
      const nk = ($("newOtpCodeSmsKey")?.value || "").trim();
      if (nk) payload.api_key = nk;
      const r = await apiFetch("/api/actions/otpcodesms-services", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const svcs = Array.isArray(r.services) ? r.services : [];
      const picker = $("ocsServicePicker");
      const wrap = $("ocsServicePickerWrap");
      if (picker && wrap) {
        picker.replaceChildren();
        picker.appendChild(makeEl("option", { value: "" }, `-- Chọn dịch vụ Gmail ${(r.version || "v3").toUpperCase()} (${svcs.length} dịch vụ · số dư ${fmtVnd(r.balance)}) --`));
        svcs.forEach((s) => {
          const stk = s.stock !== null && s.stock !== undefined ? ` · kho ${fmtInt(s.stock)}` : "";
          const tm = s.timeout_minutes ? ` · ${s.timeout_minutes}p` : "";
          const lbl = `${s.name} [${s.service}] — ${fmtVnd(s.price)}${stk}${tm}`;
          picker.appendChild(makeEl("option", { value: s.service }, lbl));
        });
        wrap.style.display = "block";
      }
      showToast(r.message || `Đã tải ${svcs.length} dịch vụ otpcodesms!`, "ok");
    } catch (e) {
      showToast("Lỗi tải DS dịch vụ otpcodesms: " + e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  $("ocsServicePicker")?.addEventListener("change", () => {
    const v = $("ocsServicePicker")?.value || "";
    if (v && $("cfgOcsService")) {
      $("cfgOcsService").value = v;
      mailCfgDirty = true;
      showToast(`Đã chọn mã dịch vụ: ${v} — bấm "Lưu & Áp dụng nguồn Gmail" để lưu!`, "info");
    }
  });

  $("btnSaveMailSources")?.addEventListener("click", async () => {
    const priVer = $("cfgOcsVersion")?.value || "v4";
    const pickedVers = [priVer];
    [["v4", "cfgOcsSrvV4"], ["v2", "cfgOcsSrvV2"], ["v3", "cfgOcsSrvV3"], ["v1", "cfgOcsSrvV1"]].forEach(([ver, cid]) => {
      if ($(cid)?.checked && !pickedVers.includes(ver)) pickedVers.push(ver);
    });
    const payload = {
      shopmail_auto_refill: !!$("cfgUseShopmail")?.checked,
      otpcodesms_auto_refill: !!$("cfgUseOtpCodeSms")?.checked,
      gmail_otp_mode: $("cfgOtpMode")?.value || "auto",
      otpcodesms_version: priVer,
      otpcodesms_versions: pickedVers,
      otpcodesms_service: ($("cfgOcsService")?.value || "museai").trim(),
      otpcodesms_refill_qty: parseInt($("cfgOcsQty")?.value, 10) || 3,
      otpcodesms_api_base: ($("cfgOcsBase")?.value || "https://otpcodesms.com").trim(),
      restart_reg: true,
    };
    const nk = ($("newOtpCodeSmsKey")?.value || "").trim();
    if (nk) payload.otpcodesms_api_key = nk;
    try {
      const r = await apiFetch("/api/actions/update-mail-sources", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      mailCfgDirty = false;
      if ($("newOtpCodeSmsKey")) $("newOtpCodeSmsKey").value = "";
      showToast(r.message || "Đã lưu cấu hình nguồn thuê Gmail!", "ok");
      await loadOverview(true);
    } catch (e) {
      showToast("Lỗi lưu nguồn Gmail: " + e.message, "err");
    }
  });

  $("btnSaveShopmailKey").addEventListener("click", async () => {
    const k = ($("newShopmailKey").value || "").trim();
    if (!k) { showToast("Vui lòng nhập API Key ShopMailMMO mới", "err"); return; }
    try {
      const r = await apiFetch("/api/actions/update-shopmailmmo-key", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: k }),
      });
      $("newShopmailKey").value = "";
      showToast(r.message || "Đã cập nhật API Key ShopMailMMO!", "ok");
      await loadOverview(true);
    } catch (e) {
      showToast("Lỗi cập nhật key: " + e.message, "err");
    }
  });

  $("svcGrid").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-restart-unit]");
    if (!btn) return;
    const unit = btn.getAttribute("data-restart-unit");
    if (!confirm(`Restart dịch vụ ${unit}?`)) return;
    try {
      const r = await apiFetch("/api/actions/restart-service", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ unit, force: false }),
      });
      showToast(r.message || "Đã restart!", "ok");
      await loadOverview(false);
    } catch (e) {
      showToast("Không thể restart: " + e.message, "err");
    }
  });

  function setupAutoRefresh() {
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = setInterval(() => {
      if ($("autoRefreshChk").checked && document.visibilityState === "visible") {
        loadOverview(false);
      }
    }, 15000);
  }

  loadOverview(true);
  setupAutoRefresh();
})();
