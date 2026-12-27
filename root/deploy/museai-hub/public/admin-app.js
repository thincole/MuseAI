'use strict';

(function () {
  // Wipe legacy plaintext key from localStorage (migrated to HttpOnly session cookie)
  try { localStorage.removeItem('muse_hub_key'); } catch (_) {}

  let curPage = 1;
  const remoteThreadDrafts = new Map();
  let daDirty = false;
  let daLastAllowed = [];
  let daLastPairUrl = '';

  function el(tag, props, children) {
    const node = document.createElement(tag);
    if (props && typeof props === 'object') {
      for (const [k, v] of Object.entries(props)) {
        if (v === undefined || v === null) continue;
        if (k === 'className') node.className = String(v);
        else if (k === 'textContent') node.textContent = String(v);
        else if (k === 'style' && typeof v === 'object') Object.assign(node.style, v);
        else if (k === 'dataset' && typeof v === 'object') {
          for (const [dk, dv] of Object.entries(v)) node.dataset[dk] = String(dv);
        } else if (k === 'disabled') {
          node.disabled = Boolean(v);
        } else {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (Array.isArray(children)) {
      for (const ch of children) {
        if (ch === undefined || ch === null || ch === false) continue;
        if (typeof ch === 'string' || typeof ch === 'number') {
          node.appendChild(document.createTextNode(String(ch)));
        } else {
          node.appendChild(ch);
        }
      }
    }
    return node;
  }

  function clearEl(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function toast(msg) {
    const t = document.getElementById('toast');
    if (!t) return;
    t.textContent = String(msg || '');
    t.style.display = 'block';
    clearTimeout(t._tm);
    t._tm = setTimeout(() => { t.style.display = 'none'; }, 3200);
  }

  function fmtSec(s) {
    if (!s || s <= 0) return '-';
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return h > 0 ? `${h}h${m}p` : `${m}p${s % 60}s`;
  }

  function fmtTs(ts) {
    if (!ts) return '-';
    const d = new Date(ts * 1000);
    return d.toTimeString().slice(0, 8);
  }

  async function api(path, opt) {
    const o = Object.assign({ credentials: 'same-origin' }, opt || {});
    o.headers = Object.assign(
      { 'Content-Type': 'application/json', 'X-Requested-With': 'fetch' },
      (opt && opt.headers) || {}
    );
    const r = await fetch(path, o);
    if (r.status === 401) {
      window.location.replace('/');
      throw new Error('Phiên đăng nhập đã hết hạn');
    }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || d.error || ('HTTP ' + r.status));
    return d;
  }

  async function downloadWithAuth(url, fallbackName) {
    const r = await fetch(url, {
      method: 'GET',
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'fetch' },
    });
    if (r.status === 401) {
      window.location.replace('/');
      return;
    }
    if (!r.ok) {
      const errObj = await r.json().catch(() => ({}));
      throw new Error(errObj.detail || ('HTTP ' + r.status));
    }
    const blob = await r.blob();
    const cd = r.headers.get('content-disposition') || '';
    const m = /filename="?([^";]+)"?/i.exec(cd);
    const fname = m && m[1] ? m[1] : fallbackName;
    const objUrl = URL.createObjectURL(blob);
    const a = el('a', { href: objUrl, download: fname, style: { display: 'none' } });
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 5000);
  }

  async function loadConfig() {
    try {
      const [cfg, sess] = await Promise.all([
        api('/api/hub/config').catch(() => null),
        api('/api/auth/session').catch(() => null),
      ]);
      if (cfg && cfg.hub_title) {
        const t = document.getElementById('hubTitleTxt');
        if (t) t.textContent = cfg.hub_title;
        document.title = cfg.hub_title + ' — ' + (cfg.hub_badge || 'Samsung Master');
      }
      if (cfg && cfg.hub_badge) {
        const b = document.getElementById('hubBadgeTxt');
        if (b) {
          b.textContent = cfg.hub_badge;
          if (/#2|#3|team\s*[23]|hub\s*[23]/i.test((cfg.hub_title || '') + ' ' + cfg.hub_badge)) {
            b.style.color = '#fbbf24';
            b.style.borderColor = '#b45309';
            b.style.background = 'rgba(245,158,11,.15)';
          }
        }
      }
      if (sess && sess.role) {
        const rb = document.getElementById('authRoleBadge');
        if (rb) {
          rb.textContent = sess.role === 'admin' ? '🔒 Admin Session' : '👁️ Read-Only Session';
          rb.className = 'pill ' + (sess.role === 'admin' ? 'p-ok' : 'p-warn');
        }
      }
    } catch (_) {}
  }

  async function loadStatus() {
    const d = await api('/api/hub/status');
    const cfgSlots = document.getElementById('cfgSlots');
    const cfgMode = document.getElementById('cfgMode');
    const cfgDailyLimit = document.getElementById('cfgDailyLimit');
    if (cfgSlots) cfgSlots.value = String(d.max_slots_per_account || 1);
    if (cfgMode) cfgMode.value = d.account_dispatch_mode || 'even';
    if (cfgDailyLimit && d.daily_pacing) {
      cfgDailyLimit.querySelectorAll('option[data-custom="1"]').forEach((o) => o.remove());
      const dp = d.daily_pacing;
      const curVal = dp.enabled ? String(dp.max_videos_per_day || 2) : 'off';
      if (curVal === '2' || curVal === '15') {
        cfgDailyLimit.value = curVal;
      } else {
        const opt = document.createElement('option');
        opt.value = curVal;
        opt.dataset.custom = '1';
        opt.textContent = dp.enabled ? `${curVal} video/acc/ngày (tuỳ chỉnh)` : 'Đang tắt giới hạn';
        cfgDailyLimit.appendChild(opt);
        cfgDailyLimit.value = curVal;
      }
    }

    const cards = [
      ['Tổng TK', d.total_accounts, '#e2e8f0'],
      ['Reg hôm nay', d.created_today_accounts ?? 0, '#22d3ee'],
      ['Sẵn sàng', d.alive_accounts, '#4ade80'],
      ['Slots rảnh / Tổng', `${d.available_slots} / ${d.total_slots}`, '#38bdf8'],
      ['Đang thuê', d.active_leases_count, '#a78bfa'],
      ['Nghỉ cooldown', d.cooldown_accounts ?? 0, '#fbbf24'],
      ['Nghỉ / Đủ hạn ngày', `${d.daily_rest_accounts ?? 0} / ${d.daily_done_today_accounts ?? 0}`, '#22d3ee'],
      ['Hết cookie (401)', d.cookie_expired_accounts ?? 0, '#fb923c'],
      ['Chết thật', d.dead_accounts ?? 0, '#f87171'],
      ['Proxy Trung Tâm', d.hub_proxy_enabled ? `BẬT (${d.hub_proxy_count || 0})` : `TẮT (${d.hub_proxy_count || 0})`, d.hub_proxy_enabled ? '#34d399' : '#94a3b8'],
    ];
    const grid = document.getElementById('statsGrid');
    clearEl(grid);
    for (const [k, v, c] of cards) {
      grid.appendChild(el('div', { className: 'stat' }, [
        el('div', { className: 'k', textContent: k }),
        el('div', { className: 'v', style: { color: c }, textContent: String(v ?? 0) }),
      ]));
    }

    const box = document.getElementById('clientsBox');
    clearEl(box);
    const cls = Object.entries(d.connected_clients || {});
    if (!cls.length) {
      box.textContent = 'Chưa có máy trạm nào kết nối.';
      return;
    }
    const tbody = el('tbody');
    for (const [id, c] of cls) {
      tbody.appendChild(el('tr', null, [
        el('td', null, [el('b', { textContent: id })]),
        el('td', { textContent: c.ip || '-' }),
        el('td', { textContent: `${c.active_seconds_ago ?? 0}s trước` }),
        el('td', { textContent: String(c.total_leases ?? 0) }),
        el('td', null, [
          el('span', { style: { color: '#4ade80' }, textContent: String(c.success_count ?? 0) }),
          ' / ',
          el('span', { style: { color: '#f87171' }, textContent: String(c.error_count ?? 0) }),
        ]),
      ]));
    }
    const tbl = el('table', null, [
      el('thead', null, [
        el('tr', null, ['Máy trạm', 'IP', 'Lần cuối', 'Tổng thuê', 'OK / Lỗi'].map((h) => el('th', { textContent: h }))),
      ]),
      tbody,
    ]);
    box.appendChild(tbl);
  }

  async function loadAccounts(page) {
    curPage = page || 1;
    const q = encodeURIComponent((document.getElementById('q')?.value || '').trim());
    const flt = encodeURIComponent(document.getElementById('filter')?.value || 'all');
    const d = await api(`/admin/accounts?page=${curPage}&page_size=60&filter=${flt}&q=${q}`);
    const pageInfo = document.getElementById('pageInfo');
    if (pageInfo) pageInfo.textContent = `Trang ${d.page} · ${d.total} TK`;

    const tbody = document.getElementById('accBody');
    clearEl(tbody);
    for (const a of (d.accounts || [])) {
      let badgeCls = 'pill p-ok';
      let badgeTxt = 'Sẵn sàng';
      if (!a.enabled) { badgeCls = 'pill p-dim'; badgeTxt = 'Tắt'; }
      else if (a.lock_kind === 'cookie_expired') { badgeCls = 'pill p-warn'; badgeTxt = 'Hết cookie 401'; }
      else if (a.muse_locked) { badgeCls = 'pill p-err'; badgeTxt = 'Chết / Khóa'; }
      else if (a.cooldown_remaining > 0) { badgeCls = 'pill p-warn'; badgeTxt = 'Nghỉ'; }
      else if (a.quota_exhausted) { badgeCls = 'pill p-err'; badgeTxt = 'Hết token'; }

      const statsChildren = [
        el('b', { textContent: String(a.success_count ?? 0) }),
        ` / ${a.use_count ?? 0}`,
      ];
      if (a.quality_rate !== null && a.quality_rate !== undefined) {
        statsChildren.push(' ', el('span', { style: { color: 'var(--dim)' }, textContent: `(${a.quality_rate}%)` }));
      }

      const actBtns = [
        el('button', {
          className: 'sec',
          type: 'button',
          dataset: { accAct: 'toggle', accId: a.id, accNext: a.enabled ? '0' : '1' },
          textContent: a.enabled ? 'Tắt' : 'Bật',
        }),
      ];
      if (a.muse_locked) {
        actBtns.push(el('button', {
          className: 'ok',
          type: 'button',
          dataset: { accAct: 'unlock', accId: a.id },
          textContent: 'Mở',
        }));
      }
      actBtns.push(el('button', {
        className: 'err',
        type: 'button',
        dataset: { accAct: 'delete', accId: a.id },
        textContent: 'Xóa',
      }));

      tbody.appendChild(el('tr', null, [
        el('td', null, [
          el('b', { textContent: a.label || a.id }),
          el('div', { className: 'sub-meta', textContent: `${a.id} · ${a.cookie_count ?? 0} ck` }),
        ]),
        el('td', null, [el('span', { className: badgeCls, textContent: badgeTxt })]),
        el('td', null, statsChildren),
        el('td', { textContent: `${fmtSec(a.cooldown_remaining)} · slot ${a.busy_slots ?? 0}` }),
        el('td', { className: 'note-cell', title: a.note || '', textContent: a.note || '-' }),
        el('td', { className: 'row' }, actBtns),
      ]));
    }
  }

  function getNodeThreadVal(cid, fallback) {
    if (remoteThreadDrafts.has(cid)) return remoteThreadDrafts.get(cid);
    const inputs = document.querySelectorAll('input[data-thr-cid]');
    for (const inp of inputs) {
      if (inp.dataset.thrCid === cid && inp.value) {
        return parseInt(inp.value, 10) || fallback || 300;
      }
    }
    return fallback || 300;
  }

  async function loadRemoteNodes() {
    const box = document.getElementById('remoteNodesBox');
    try {
      const d = await api('/admin/remote/nodes');
      const nodes = d.nodes || [];
      const readyCnt = nodes.filter((n) => n.remote_ready).length;
      const badge = document.getElementById('remoteFleetBadge');
      if (badge) {
        badge.textContent = `${readyCnt}/${nodes.length} máy sẵn sàng điều khiển`;
        badge.className = 'pill ' + (readyCnt > 0 ? 'p-ok' : 'p-warn');
      }

      if (document.activeElement && document.activeElement.dataset && document.activeElement.dataset.thrCid) {
        return; // không ghi đè khi đang gõ số luồng
      }
      clearEl(box);
      if (!nodes.length) {
        box.textContent = 'Chưa có máy trạm nào kết nối Hub.';
      } else {
        const tbody = el('tbody');
        for (const n of nodes) {
          const cid = String(n.client_id || '');
          const u = n.ui_state || {};
          const c = n.capacity || {};
          const curThr = Number(u.threads) || Number(c.in_flight) || 300;
          const thrVal = remoteThreadDrafts.has(cid) ? remoteThreadDrafts.get(cid) : curThr;

          let stPill;
          if (!n.online) stPill = el('span', { className: 'pill p-dim', textContent: `Offline (${n.last_seen_ago_s}s)` });
          else if (!n.remote_ready) stPill = el('span', { className: 'pill p-warn', textContent: 'Cần lên v1.3.16' });
          else if (u.running) stPill = el('span', { className: 'pill p-ok', textContent: 'Đang chạy' });
          else stPill = el('span', { className: 'pill p-dim', textContent: 'Đang dừng' });

          const uiSub = n.remote_ready
            ? el('div', { className: 'sub-meta', textContent: `UI: ${n.ui_connected ? 'Kết nối' : 'Chưa mở'} · SP: ${u.completed || 0}/${u.claimed_count || 0} (lỗi ${u.failed || 0})` })
            : el('div', { className: 'sub-meta', textContent: `Lease Hub: ${n.active_leases} · chạy update.bat 1 lần` });

          const perfNodes = [];
          if (n.remote_ready) {
            perfNodes.push(el('b', { textContent: `${c.goodput_vpm ?? 0} vid/p` }));
            perfNodes.push(` · ${c.in_flight ?? n.active_leases} luồng`);
            if (c.proxy_mode) {
              perfNodes.push(' · ');
              if (c.proxy_mode === 'local_vpn') {
                perfNodes.push(el('span', { style: { color: '#38bdf8' }, textContent: `VPN riêng (${c.proxy_count || 0})` }));
              } else if (c.proxy_mode === 'hub_proxy') {
                perfNodes.push(el('span', { style: { color: '#34d399' }, textContent: `Hub Proxy (${c.proxy_count || 0})` }));
              } else {
                perfNodes.push(`${c.proxy_mode} (${c.proxy_count || 0})`);
              }
            }
            if (c.save_running >= 50) {
              perfNodes.push(' · ', el('span', { style: { color: '#f87171' }, textContent: `kẹt lưu ${c.save_running}` }));
            }
            perfNodes.push(el('div', {
              className: 'sub-meta',
              textContent: `CPU ${c.cpu_pct ?? '-'}% · RAM ${c.ram_available_gb ?? '-'}GB · FF ${c.ffmpeg_active ?? 0}/${c.ffmpeg_limit ?? '-'} · Đĩa ${c.disk_free_app_gb ?? '-'}GB`,
            }));
          } else {
            perfNodes.push(`Lease: ${n.active_leases}`);
          }

          const thrInput = el('input', {
            type: 'number',
            min: '1',
            max: '1500',
            value: String(thrVal),
            dataset: { thrCid: cid },
            style: { width: '74px', padding: '5px 7px' },
          });

          const ctrlBtns = [];
          if (n.remote_ready) {
            const ahOn = !!n.auto_heal_active;
            ctrlBtns.push(el('button', {
              className: ahOn ? 'ok' : 'sec',
              type: 'button',
              title: 'Bật/tắt tự sửa lỗi cho máy này',
              dataset: { healCid: cid, healNext: ahOn ? '0' : '1' },
              textContent: `🛡️ ${ahOn ? 'Heal:ON' : 'Heal:OFF'}`,
            }));
          }
          const btnDefs = [
            ['sec', 'load_products', '📥 Tải SP', false],
            ['ok', 'start_batch', '▶ Chạy', false],
            ['warn', 'stop_batch', '⏹ Dừng', false],
            ['err', 'stop_batch', '⚡ Gấp', true],
            ['sec', 'set_threads', '⚙ Luồng', false],
            ['sec', 'reconnect_vpn', '🔌 VPN', false],
            ['sec', 'cleanup_disk', '🧹 Đĩa', false],
            ['sec', 'restart_app', '🔄 Restart', false],
            ['', 'upgrade_and_restart', '⬆ Update', false],
            ['err', 'shutdown_app', '⏻', false],
          ];
          for (const [clsName, act, lbl, isForce] of btnDefs) {
            const ds = { fleetCid: cid, fleetAct: act };
            if (isForce) ds.fleetForce = '1';
            ctrlBtns.push(el('button', {
              className: clsName || undefined,
              type: 'button',
              disabled: !n.remote_ready,
              dataset: ds,
              textContent: lbl,
            }));
          }

          tbody.appendChild(el('tr', null, [
            el('td', null, [
              el('b', { textContent: cid }),
              ' ',
              el('span', { className: 'badge', textContent: n.version || '?' }),
              el('div', { className: 'sub-meta', textContent: `${n.ip || '-'} · ${n.last_seen_ago_s}s trước` }),
            ]),
            el('td', null, [stPill, uiSub]),
            el('td', null, perfNodes),
            el('td', null, [thrInput]),
            el('td', { className: 'row', style: { gap: '5px' } }, ctrlBtns),
          ]));
        }
        box.appendChild(el('table', null, [
          el('thead', null, [
            el('tr', null, ['Máy trạm', 'Trạng thái', 'Hiệu suất / Tài nguyên', 'Luồng', 'Điều khiển nhanh'].map((h) => el('th', { textContent: h }))),
          ]),
          tbody,
        ]));
      }

      const logBox = document.getElementById('remoteLogBox');
      const logs = d.recent_results || [];
      if (logBox && logs.length) {
        logBox.style.display = 'block';
        clearEl(logBox);
        for (const r of logs.slice(0, 8)) {
          logBox.appendChild(el('div', null, [
            `[${fmtTs(r.acked_at)}] `,
            el('b', { textContent: r.client_id || '-' }),
            ` · ${r.action || '-'} · `,
            el('span', { style: { color: r.ok ? '#4ade80' : '#f87171' }, textContent: r.ok ? 'OK' : 'LỖI' }),
            ` — ${r.message || '-'}`,
          ]));
        }
      }
    } catch (e) {
      clearEl(box);
      box.textContent = 'Lỗi tải trạng thái máy trạm: ' + (e.message || e);
    }
  }

  async function sendFleetCmd(cid, action, extra) {
    if (action === 'shutdown_app' && !confirm(`Tắt hẳn MuseAI trên ${cid}? (Cần mở lại thủ công hoặc qua SSH)`)) return;
    if (action === 'upgrade_and_restart' && cid === 'ALL' && !confirm('Cập nhật GitHub và khởi động lại TẤT CẢ máy trạm đang online?')) return;
    const autoRestart = !!document.getElementById('remoteAutoStartChk')?.checked;
    const thr = cid === 'ALL' ? undefined : getNodeThreadVal(cid, 300);
    const body = { client_id: cid, action, params: Object.assign({}, extra || {}), wait_ms: 12000 };
    if (action === 'start_batch') {
      body.params.auto_load = true;
      body.params.skip_check_clips = true;
      if (thr) body.params.threads = thr;
    } else if (action === 'set_threads' && thr) {
      body.params.threads = thr;
    } else if (action === 'restart_app' || action === 'upgrade_and_restart') {
      body.wait_ms = action === 'upgrade_and_restart' ? 16000 : 8000;
      if (autoRestart) {
        body.auto_start = { auto_load: true, skip_check_clips: true };
        if (thr) body.auto_start.threads = thr;
      }
    }
    toast(`Đang gửi lệnh ${action} → ${cid}...`);
    try {
      const r = await api('/admin/remote/command', { method: 'POST', body: JSON.stringify(body) });
      const ackVals = Object.values(r.acks || {});
      if (ackVals.length) {
        toast(ackVals.map((a) => `${a.client_id}: ${a.message || (a.ok ? 'OK' : 'Lỗi')}`).join(' | '));
      } else {
        toast(`Đã gửi lệnh ${action} tới ${(r.targets || [cid]).join(', ')}`);
      }
      setTimeout(() => { loadRemoteNodes().catch(() => {}); loadStatus().catch(() => {}); }, 1200);
    } catch (e) {
      toast('Lỗi: ' + (e.message || e));
    }
  }

  async function loadAutoHeal() {
    try {
      const d = await api('/admin/autoheal');
      const c = d.config || {};
      const act = document.activeElement ? document.activeElement.id : '';
      document.getElementById('ahEnabled').checked = !!c.enabled;
      if (act !== 'ahChatId') document.getElementById('ahChatId').value = c.telegram_chat_id || '';
      if (act !== 'ahMinAlive') document.getElementById('ahMinAlive').value = c.min_alive_accounts ?? 120;
      if (act !== 'ahZeroMin') document.getElementById('ahZeroMin').value = c.zero_vpm_minutes ?? 6;
      if (act !== 'ahMaxRst') document.getElementById('ahMaxRst').value = c.max_restarts_per_hour ?? 2;
      if (act !== 'ahMinDisk') document.getElementById('ahMinDisk').value = c.min_disk_gb ?? 3;
      if (c.telegram_bot_token_set) {
        document.getElementById('ahBotToken').placeholder = `Đã lưu Bot (${c.telegram_bot_token_masked}) — nhập mới để đổi`;
      }
      if (c.bark_key_set) {
        document.getElementById('ahBarkKey').placeholder = `Đã lưu Bark Key (${c.bark_key_masked}) — nhập mới để đổi`;
      }
      if (act !== 'ahBarkSound' && c.bark_sound) {
        const sel = document.getElementById('ahBarkSound');
        if (sel) sel.value = c.bark_sound;
      }
      const b = document.getElementById('ahBadge');
      const tgSt = c.telegram_chat_id ? 'TG: OK' : (c.telegram_bot_token_set ? 'TG: chờ /start' : 'TG: chưa cài');
      const barkSt = c.bark_key_set ? 'Bark: 🚨 BẬT' : 'Bark: chưa cài';
      b.textContent = (c.enabled ? 'ĐANG BẬT' : 'ĐANG TẮT') + ' · ' + tgSt + ' · ' + barkSt;
      b.className = 'pill ' + (c.enabled ? ((c.telegram_chat_id || c.bark_key_set) ? 'p-ok' : 'p-warn') : 'p-dim');

      const box = document.getElementById('ahLogBox');
      clearEl(box);
      const logs = d.logs || [];
      if (!logs.length) {
        box.textContent = 'Chưa có sự kiện Auto-Heal nào.';
      } else {
        for (const l of logs.slice(0, 15)) {
          const icons = (l.bark_sent ? '🚨' : '') + (l.tg_sent ? '📨' : '');
          box.appendChild(el('div', null, [
            `[${fmtTs(l.ts)}] `,
            el('b', { textContent: l.client_id || '-' }),
            ' · ',
            el('span', { style: { color: '#fbbf24' }, textContent: l.rule || '-' }),
            ' → ',
            el('b', { textContent: l.action || '-' }),
            icons ? ` ${icons}` : '',
            ` — ${l.message || ''}`,
          ]));
        }
      }
    } catch (_) {}
  }

  async function loadHubProxies() {
    const d = await api('/admin/proxies');
    const en = !!d.enabled;
    const cnt = d.count || 0;
    document.getElementById('hubProxyEnabled').checked = en;
    document.getElementById('hubProxyTxt').value = (d.proxies || []).join('\n');
    const b = document.getElementById('hubProxyBadge');
    b.textContent = en ? `ĐANG BẬT · ${cnt} proxy` : `ĐANG TẮT · ${cnt} proxy`;
    b.className = 'pill ' + (en && cnt > 0 ? 'p-ok' : 'p-dim');
  }

  function parseClientIdList(rawText) {
    const tokens = String(rawText || '').split(/[\s,;]+/);
    const out = [];
    for (const tok of tokens) {
      const cleaned = tok.trim().replace(/[^A-Za-z0-9._-]/g, '').slice(0, 64).toLowerCase();
      if (cleaned && !out.includes(cleaned)) out.push(cleaned);
    }
    return out;
  }

  function setDaDirty(flag) {
    daDirty = Boolean(flag);
    const db = document.getElementById('daDirtyBadge');
    if (db) db.style.display = daDirty ? 'inline-block' : 'none';
  }

  function renderDeviceAccessChips(allowedList, blockedList) {
    const box = document.getElementById('daAllowedChips');
    if (!box) return;
    clearEl(box);
    if (!allowedList.length) {
      box.appendChild(el('span', { className: 'pill p-warn', textContent: 'Allowlist đang trống — mọi máy có API Key đều kết nối được' }));
    } else {
      for (const cid of allowedList) {
        box.appendChild(el('span', { className: 'chip' }, [
          `✅ ${cid}`,
          el('button', {
            type: 'button',
            title: `Gỡ ${cid} khỏi ô nhập`,
            dataset: { daRemoveAllow: cid },
            textContent: '×',
          }),
        ]));
      }
    }
    for (const cid of blockedList) {
      box.appendChild(el('span', { className: 'chip blk' }, [
        `⛔ ${cid}`,
        el('button', {
          type: 'button',
          title: `Gỡ ${cid} khỏi danh sách chặn`,
          dataset: { daRemoveBlock: cid },
          textContent: '×',
        }),
      ]));
    }
  }

  async function loadDeviceAccess(force) {
    const card = document.getElementById('deviceAccessCard');
    if (!card) return;
    try {
      const r = await fetch('/admin/security/device-access', {
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'fetch' },
      });
      if (r.status === 401) {
        window.location.replace('/');
        return;
      }
      if (r.status === 403) {
        card.style.display = 'none';
        return;
      }
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || d.error || ('HTTP ' + r.status));
      card.style.display = '';

      const allowList = Array.isArray(d.allowed_client_ids) ? d.allowed_client_ids : [];
      const blockList = Array.isArray(d.blocked_client_ids) ? d.blocked_client_ids : [];
      daLastAllowed = allowList.slice();

      const badge = document.getElementById('daStatusBadge');
      if (badge) {
        const allowTxt = allowList.length ? `${allowList.length} máy được phép` : 'Mở tất cả máy';
        const modeTxt = d.enabled ? 'Strict Device: BẬT' : 'Strict Device: TẮT';
        badge.textContent = `${modeTxt} · ${allowTxt}` + (blockList.length ? ` · chặn ${blockList.length}` : '');
        badge.className = 'pill ' + (allowList.length ? 'p-ok' : 'p-warn');
      }

      const summary = document.getElementById('daTrustedSummary');
      if (summary) {
        const devs = Array.isArray(d.trusted_devices) ? d.trusted_devices.length : 0;
        const macs = Array.isArray(d.allowed_macs) ? d.allowed_macs.length : 0;
        summary.textContent = `Thiết bị trình duyệt đã ghép đôi: ${devs} · MAC LAN: ${macs}`;
      }

      const actId = document.activeElement ? document.activeElement.id : '';
      const allowEl = document.getElementById('daAllowedClients');
      const blockEl = document.getElementById('daBlockedClients');
      if (force || (!daDirty && actId !== 'daAllowedClients' && actId !== 'daBlockedClients')) {
        if (allowEl) allowEl.value = allowList.join(', ');
        if (blockEl) blockEl.value = blockList.join(', ');
        setDaDirty(false);
        renderDeviceAccessChips(allowList, blockList);
      }
    } catch (e) {
      const badge = document.getElementById('daStatusBadge');
      if (badge) {
        badge.textContent = 'Lỗi tải chính sách: ' + (e.message || e);
        badge.className = 'pill p-err';
      }
    }
  }

  async function saveDeviceAccessLists(overrideAllow, overrideBlock) {
    const allowEl = document.getElementById('daAllowedClients');
    const blockEl = document.getElementById('daBlockedClients');
    const allowList = Array.isArray(overrideAllow) ? overrideAllow : parseClientIdList(allowEl ? allowEl.value : '');
    const blockList = Array.isArray(overrideBlock) ? overrideBlock : parseClientIdList(blockEl ? blockEl.value : '');

    if (daLastAllowed.length > 0 && allowList.length === 0) {
      if (!confirm('Để trống allowed_client_ids sẽ cho phép MỌI máy trạm có API Key kết nối vào Hub. Bạn chắc chắn muốn lưu?')) {
        return false;
      }
    }
    const overlap = allowList.filter((id) => blockList.includes(id));
    if (overlap.length) {
      toast(`Cảnh báo: ${overlap.join(', ')} đang nằm ở cả Allowlist lẫn Blocklist (Blocklist sẽ ưu tiên chặn!)`);
    }
    try {
      const r = await api('/admin/security/device-access', {
        method: 'POST',
        body: JSON.stringify({
          allowed_client_ids: allowList,
          blocked_client_ids: blockList,
        }),
      });
      const savedAllow = Array.isArray(r.allowed_client_ids) ? r.allowed_client_ids : allowList;
      const savedBlock = Array.isArray(r.blocked_client_ids) ? r.blocked_client_ids : blockList;
      daLastAllowed = savedAllow.slice();
      if (allowEl) allowEl.value = savedAllow.join(', ');
      if (blockEl) blockEl.value = savedBlock.join(', ');
      setDaDirty(false);
      renderDeviceAccessChips(savedAllow, savedBlock);
      toast(savedAllow.length
        ? `Đã lưu allowed_client_ids (${savedAllow.length}): ${savedAllow.join(', ')}`
        : 'Đã lưu: allowed_client_ids trống (cho phép mọi máy có API Key)');
      await Promise.all([loadDeviceAccess(true), loadStatus(), loadRemoteNodes()]);
      return true;
    } catch (e) {
      toast('Lỗi lưu allowed_client_ids: ' + (e.message || e));
      return false;
    }
  }

  async function refreshAll() {
    try {
      await Promise.all([loadStatus(), loadRemoteNodes(), loadAutoHeal(), loadAccounts(curPage), loadHubProxies(), loadDeviceAccess(false)]);
    } catch (e) {
      toast(e.message || String(e));
    }
  }

  // Event wiring (zero inline handlers)
  document.getElementById('btnRefreshAll')?.addEventListener('click', () => refreshAll());
  document.getElementById('btnLogout')?.addEventListener('click', async () => {
    try { await api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
    window.location.replace('/');
  });

  document.getElementById('btnSaveAutoHeal')?.addEventListener('click', async () => {
    try {
      const body = {
        enabled: document.getElementById('ahEnabled').checked,
        telegram_chat_id: document.getElementById('ahChatId').value.trim(),
        min_alive_accounts: +document.getElementById('ahMinAlive').value || 120,
        zero_vpm_minutes: +document.getElementById('ahZeroMin').value || 6,
        max_restarts_per_hour: +document.getElementById('ahMaxRst').value || 2,
        min_disk_gb: +document.getElementById('ahMinDisk').value || 3,
      };
      const tok = document.getElementById('ahBotToken').value.trim();
      if (tok) body.telegram_bot_token = tok;
      const bk = document.getElementById('ahBarkKey').value.trim();
      if (bk) body.bark_key = bk;
      const bs = document.getElementById('ahBarkSound')?.value;
      if (bs) body.bark_sound = bs;
      await api('/admin/autoheal/config', { method: 'POST', body: JSON.stringify(body) });
      document.getElementById('ahBotToken').value = '';
      document.getElementById('ahBarkKey').value = '';
      toast('Đã lưu cấu hình Auto-Heal (Telegram + Bark)');
      await Promise.all([loadAutoHeal(), loadRemoteNodes()]);
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  });

  async function runTestTg(discover) {
    const body = { discover: !!discover };
    const tok = document.getElementById('ahBotToken').value.trim();
    const cid = document.getElementById('ahChatId').value.trim();
    if (tok) body.telegram_bot_token = tok;
    if (cid && !discover) body.telegram_chat_id = cid;
    try {
      const r = await api('/admin/autoheal/test-telegram', { method: 'POST', body: JSON.stringify(body) });
      toast(`Telegram OK! Chat ID: ${r.chat_id}`);
      await loadAutoHeal();
    } catch (e) { toast(e.message || String(e)); }
  }
  document.getElementById('btnDiscoverTg')?.addEventListener('click', () => runTestTg(true));
  document.getElementById('btnTestTg')?.addEventListener('click', () => runTestTg(false));

  document.getElementById('btnTestBark')?.addEventListener('click', async () => {
    const body = { critical: true };
    const bk = document.getElementById('ahBarkKey').value.trim();
    const bs = document.getElementById('ahBarkSound')?.value;
    if (bk) body.bark_key = bk;
    if (bs) body.bark_sound = bs;
    try {
      const r = await api('/admin/autoheal/test-bark', { method: 'POST', body: JSON.stringify(body) });
      document.getElementById('ahBarkKey').value = '';
      toast(`🚨 Đã bắn báo động Bark (${r.sound}) tới iPhone!`);
      await loadAutoHeal();
    } catch (e) { toast(e.message || String(e)); }
  });

  async function saveSettings() {
    try {
      await api('/admin/settings', {
        method: 'POST',
        body: JSON.stringify({
          max_jobs_per_account: +document.getElementById('cfgSlots').value,
          dispatch_mode: document.getElementById('cfgMode').value,
        }),
      });
      toast('Đã lưu cấu hình Hub');
      loadStatus().catch(() => {});
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  }
  const DAILY_PACING_PRESETS = {
    2: { enabled: true, max_videos_per_day: 2, gap_min_hours: 5, gap_max_hours: 6, tz_offset_hours: 7 },
    15: { enabled: true, max_videos_per_day: 15, gap_min_hours: 0, gap_max_hours: 0, tz_offset_hours: 7 },
  };
  async function saveDailyLimit() {
    const sel = document.getElementById('cfgDailyLimit');
    const n = parseInt(sel?.value || '', 10);
    const preset = DAILY_PACING_PRESETS[n];
    if (!preset) return;
    try {
      const r = await api('/admin/settings', {
        method: 'POST',
        body: JSON.stringify({ daily_pacing: preset }),
      });
      const rec = r?.daily_pacing_recomputed;
      const extra = rec && rec.unlocked > 0
        ? ` · mở khoá ${rec.unlocked} TK`
        : (rec && rec.locked > 0 ? ` · khoá ${rec.locked} TK đã đủ ${n}/ngày` : '');
      toast(`Đã lưu: ${n} video/acc/ngày${n === 2 ? ' (nghỉ 5–6h)' : ' (chạy liền)'}${extra}`);
      loadStatus().catch(() => {});
    } catch (e) {
      toast('Lỗi: ' + (e.message || e));
      loadStatus().catch(() => {});
    }
  }
  document.getElementById('cfgSlots')?.addEventListener('change', saveSettings);
  document.getElementById('cfgMode')?.addEventListener('change', saveSettings);
  document.getElementById('cfgDailyLimit')?.addEventListener('change', saveDailyLimit);

  document.getElementById('btnClearQuality')?.addEventListener('click', async () => {
    try {
      const r = await api('/admin/accounts/clear-quality', { method: 'POST' });
      toast(`Đã gỡ phạt ${r.cleared} TK`);
      refreshAll();
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  });

  document.getElementById('btnResetAll')?.addEventListener('click', async () => {
    if (!confirm('Reset toàn bộ TK về sẵn sàng?')) return;
    try {
      const r = await api('/admin/accounts/reset-all', { method: 'POST' });
      toast(`Đã reset ${r.reset_count} TK`);
      refreshAll();
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  });

  document.getElementById('btnSaveProxies')?.addEventListener('click', async () => {
    try {
      const enabled = document.getElementById('hubProxyEnabled').checked;
      const proxies = document.getElementById('hubProxyTxt').value;
      const r = await api('/admin/proxies', { method: 'POST', body: JSON.stringify({ enabled, proxies }) });
      toast(`Đã lưu ${r.count} proxy (${r.enabled ? 'ĐANG BẬT' : 'ĐANG TẮT'})`);
      await Promise.all([loadHubProxies(), loadStatus()]);
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  });

  function onDeviceAccessInputChange() {
    setDaDirty(true);
    const allowEl = document.getElementById('daAllowedClients');
    const blockEl = document.getElementById('daBlockedClients');
    renderDeviceAccessChips(
      parseClientIdList(allowEl ? allowEl.value : ''),
      parseClientIdList(blockEl ? blockEl.value : '')
    );
  }
  document.getElementById('daAllowedClients')?.addEventListener('input', onDeviceAccessInputChange);
  document.getElementById('daBlockedClients')?.addEventListener('input', onDeviceAccessInputChange);

  document.getElementById('btnSaveClientAllowlist')?.addEventListener('click', () => {
    saveDeviceAccessLists();
  });

  async function quickAddClientIds() {
    const inp = document.getElementById('daQuickAddClient');
    const raw = inp ? inp.value : '';
    const toAdd = parseClientIdList(raw);
    if (!toAdd.length) return toast('Nhập ít nhất 1 Client ID hợp lệ (vd: vps-kt18)');
    const allowEl = document.getElementById('daAllowedClients');
    const cur = parseClientIdList(allowEl ? allowEl.value : '');
    let added = 0;
    for (const cid of toAdd) {
      if (!cur.includes(cid)) {
        cur.push(cid);
        added += 1;
      }
    }
    if (!added) {
      toast(`Client ID đã có sẵn trong allowed_client_ids: ${toAdd.join(', ')}`);
      if (inp) inp.value = '';
      return;
    }
    const ok = await saveDeviceAccessLists(cur);
    if (ok && inp) inp.value = '';
  }
  document.getElementById('btnQuickAddClient')?.addEventListener('click', quickAddClientIds);
  document.getElementById('daQuickAddClient')?.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      quickAddClientIds();
    }
  });

  document.getElementById('btnCreatePairLink')?.addEventListener('click', async () => {
    const lblInp = document.getElementById('daPairLabel');
    const label = (lblInp ? lblInp.value.trim() : '') || 'Browser Device';
    try {
      const r = await api('/admin/security/device-access/pair-token', {
        method: 'POST',
        body: JSON.stringify({ label, ttl_sec: 1800, max_uses: 1 }),
      });
      daLastPairUrl = String(r.pair_url || '');
      const box = document.getElementById('daPairUrlBox');
      if (box) {
        box.style.display = 'block';
        clearEl(box);
        box.appendChild(el('div', { className: 'row', style: { justifyContent: 'space-between', gap: '8px' } }, [
          el('div', null, [
            el('div', { style: { color: '#4ade80', marginBottom: '3px' }, textContent: `✅ Link ghép đôi 1 lần cho "${r.label}" (hết hạn lúc ${fmtTs(r.expires_at)}):` }),
            el('div', { style: { color: '#e2e8f0', wordBreak: 'break-all' }, textContent: daLastPairUrl }),
          ]),
          el('button', { type: 'button', className: 'sec', dataset: { daCopyPair: '1' }, textContent: '📋 Copy Link' }),
        ]));
      }
      if (lblInp) lblInp.value = '';
      toast(`Đã tạo link ghép đôi cho "${r.label}"`);
    } catch (e) {
      toast('Lỗi tạo link ghép đôi: ' + (e.message || e));
    }
  });

  document.getElementById('btnImportBatch')?.addEventListener('click', async () => {
    const txt = document.getElementById('batchTxt').value.trim();
    if (!txt) return toast('Chưa dán danh sách cookie');
    try {
      const r = await api('/api/hub/import', { method: 'POST', body: JSON.stringify({ batch: txt, enabled: true }) });
      document.getElementById('batchTxt').value = '';
      toast(`Đã nhập ${r.added_count} TK`);
      refreshAll();
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  });

  document.getElementById('btnExportExpired')?.addEventListener('click', async () => {
    try {
      await downloadWithAuth('/admin/accounts/export-expired?include_unreachable=1', 'expired_401_accounts.txt');
      toast('Đã tải danh sách TK 401');
    } catch (e) { toast('Lỗi xuất 401: ' + (e.message || e)); }
  });

  document.getElementById('btnRefresh401')?.addEventListener('click', async () => {
    try {
      const r = await api('/admin/accounts/refresh-expired', { method: 'POST', body: JSON.stringify({ threads: 60, max_count: 250 }) });
      toast(r.message || 'Đã gửi lệnh lấy lại cookie 401');
    } catch (e) { toast('Lỗi: ' + (e.message || e)); }
  });

  document.getElementById('q')?.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') loadAccounts(1).catch(() => {});
  });
  document.getElementById('filter')?.addEventListener('change', () => loadAccounts(1).catch(() => {}));
  document.getElementById('btnFilterAccs')?.addEventListener('click', () => loadAccounts(1).catch(() => {}));
  document.getElementById('btnPrevPage')?.addEventListener('click', () => loadAccounts(Math.max(1, curPage - 1)).catch(() => {}));
  document.getElementById('btnNextPage')?.addEventListener('click', () => loadAccounts(curPage + 1).catch(() => {}));

  // Global delegated click/input listener (zero inline handlers anywhere)
  document.addEventListener('click', async (ev) => {
    const btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
    if (!btn || btn.disabled) return;
    const ds = btn.dataset || {};

    if (ds.daRemoveAllow) {
      const allowEl = document.getElementById('daAllowedClients');
      const next = parseClientIdList(allowEl ? allowEl.value : '').filter((id) => id !== ds.daRemoveAllow);
      if (allowEl) allowEl.value = next.join(', ');
      onDeviceAccessInputChange();
      toast(`Đã bỏ "${ds.daRemoveAllow}" khỏi ô nhập — bấm "Lưu Allowlist / Blocklist" để áp dụng`);
      return;
    }
    if (ds.daRemoveBlock) {
      const blockEl = document.getElementById('daBlockedClients');
      const next = parseClientIdList(blockEl ? blockEl.value : '').filter((id) => id !== ds.daRemoveBlock);
      if (blockEl) blockEl.value = next.join(', ');
      onDeviceAccessInputChange();
      toast(`Đã bỏ "${ds.daRemoveBlock}" khỏi Blocklist — bấm "Lưu Allowlist / Blocklist" để áp dụng`);
      return;
    }
    if (ds.daCopyPair) {
      if (!daLastPairUrl) return;
      try {
        await navigator.clipboard.writeText(daLastPairUrl);
        toast('Đã copy link ghép đôi vào clipboard');
      } catch (_) {
        toast('Không tự copy được — hãy bôi đen link phía trên để copy');
      }
      return;
    }
    if (ds.fleetCid && ds.fleetAct) {
      const extra = ds.fleetForce === '1' ? { force: true } : {};
      return sendFleetCmd(ds.fleetCid, ds.fleetAct, extra);
    }
    if (ds.healCid && ds.healNext !== undefined) {
      const on = ds.healNext === '1';
      try {
        await api('/admin/autoheal/config', { method: 'POST', body: JSON.stringify({ node_toggle: { client_id: ds.healCid, enabled: on } }) });
        toast(`Auto-Heal ${ds.healCid}: ${on ? 'BẬT' : 'TẮT'}`);
        await Promise.all([loadRemoteNodes(), loadAutoHeal()]);
      } catch (e) { toast('Lỗi: ' + (e.message || e)); }
      return;
    }
    if (ds.exportFmt) {
      const fmt = ds.exportFmt === 'json' ? 'json' : 'txt';
      try {
        await downloadWithAuth(`/api/hub/export?format=${fmt}&alive_only=false`, `muse_accounts_hub.${fmt}`);
        toast(`Đã xuất file ${fmt.toUpperCase()}`);
      } catch (e) { toast('Lỗi xuất file: ' + (e.message || e)); }
      return;
    }
    if (ds.bulkEnable !== undefined) {
      const flag = ds.bulkEnable === '1';
      try {
        const r = await api('/admin/accounts/bulk-enable', { method: 'POST', body: JSON.stringify({ enabled: flag }) });
        toast(`${flag ? 'Bật' : 'Tắt'} ${r.count} TK`);
        refreshAll();
      } catch (e) { toast('Lỗi: ' + (e.message || e)); }
      return;
    }
    if (ds.bulkDelete) {
      const mode = ds.bulkDelete;
      const label = mode === 'dead' ? 'CHẾT THẬT (tự giữ lại toàn bộ TK chỉ hết hạn cookie 401)' : `nhóm '${mode}'`;
      if (!confirm(`Xóa toàn bộ TK ${label}?`)) return;
      try {
        const r = await api('/admin/accounts/bulk-delete', { method: 'POST', body: JSON.stringify({ mode }) });
        const keep = r.protected_cookie_expired ? ` · đã bảo vệ ${r.protected_cookie_expired} TK 401` : '';
        toast(`Đã xóa ${r.deleted_count} TK${keep}`);
        refreshAll();
      } catch (e) { toast('Lỗi: ' + (e.message || e)); }
      return;
    }
    if (ds.accAct && ds.accId) {
      const id = encodeURIComponent(ds.accId);
      try {
        if (ds.accAct === 'toggle') {
          await api(`/admin/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: ds.accNext === '1' }) });
          toast('Đã cập nhật');
          refreshAll();
        } else if (ds.accAct === 'unlock') {
          await api(`/admin/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ muse_locked: false, clear_cooldown: true }) });
          toast('Đã mở khóa TK');
          refreshAll();
        } else if (ds.accAct === 'delete') {
          if (!confirm('Xóa tài khoản này?')) return;
          await api(`/admin/accounts/${id}`, { method: 'DELETE' });
          toast('Đã xóa');
          refreshAll();
        }
      } catch (e) { toast('Lỗi: ' + (e.message || e)); }
    }
  });

  document.addEventListener('input', (ev) => {
    const inp = ev.target;
    if (inp && inp.dataset && inp.dataset.thrCid) {
      remoteThreadDrafts.set(inp.dataset.thrCid, parseInt(inp.value, 10) || 100);
    }
  });

  loadConfig();
  refreshAll();
  setInterval(() => {
    loadStatus().catch(() => {});
    loadRemoteNodes().catch(() => {});
    loadAutoHeal().catch(() => {});
  }, 5000);
})();
