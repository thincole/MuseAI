/**
 * master_db_v2_routes.js — Drop-in Express routes cho chế độ Vòng 2 (PH_V2) trên máy Master (db.aptm.io.vn :3000).
 *
 * Cách gắn vào server Express trên máy Master (192.168.1.81:3000):
 *   1. Copy file này vào cùng thư mục với server.js / index.js trên máy Master.
 *   2. Thêm 2 dòng sau khi khởi tạo `app` và `pool` (pg.Pool):
 *        const { registerShopeeV2Routes } = require('./master_db_v2_routes');
 *        registerShopeeV2Routes(app, pool);
 *      (nếu đã có middleware kiểm tra X-API-Key riêng thì truyền thêm tham số thứ 3: registerShopeeV2Routes(app, pool, authMiddleware))
 *   3. Khởi động lại service Node :3000 trên máy Master.
 *
 * Độc lập hoàn toàn với CT2A / Hub — mọi máy lẻ dùng acc Muse riêng hay máy trạm ở bất kỳ đâu
 * đều chạy Vòng 2 thẳng qua https://db.aptm.io.vn.
 */

'use strict';

function defaultApiKeyAuth(req, res, next) {
  const expected = String(process.env.SHOPEE_API_KEY || process.env.API_KEY || 'shopee_secret_2026').trim();
  if (!expected) return next();
  const got = String(
    req.headers['x-api-key'] ||
    (req.headers.authorization || '').replace(/^Bearer\s+/i, '') ||
    req.query.api_key ||
    ''
  ).trim();
  if (got && got === expected) return next();
  return res.status(401).json({ success: false, error: 'Invalid API key' });
}

function registerShopeeV2Routes(app, pool, authMiddleware) {
  const auth = typeof authMiddleware === 'function' ? authMiddleware : defaultApiKeyAuth;

  // 1. POST /api/thinaptm/v2/claim — Claim lô SP Vòng 2+ (completed ở Vòng trước, commission_rate > 0)
  //    Không bao giờ đụng vào hàng đợi pending/processing của Vòng 1.
  app.post('/api/thinaptm/v2/claim', auth, async (req, res) => {
    const body = req.body || {};
    const clientId = String(body.client_id || '').trim();
    if (!clientId) {
      return res.status(400).json({ success: false, error: 'Thiếu client_id' });
    }
    const market = String(body.market || 'PH').trim().toUpperCase() || 'PH';
    const limit = Math.max(1, Math.min(parseInt(body.limit, 10) || 2000, 5000));
    const sortBy = String(body.sort_by || 'sold').trim().toLowerCase();
    const minItemId = Number.isFinite(Number(body.min_item_id)) ? Number(body.min_item_id) : 40000000000;
    const minSold = Math.max(0, parseInt(body.min_sold, 10) || 0);
    const minPrice = Number.isFinite(Number(body.min_price)) ? Number(body.min_price) : 0;
    const hasMaxPrice = body.max_price !== undefined && body.max_price !== null && String(body.max_price).trim() !== '';
    const maxPrice = hasMaxPrice && Number.isFinite(Number(body.max_price)) ? Number(body.max_price) : null;
    const rnd = Math.max(2, parseInt(body.target_round, 10) || 2);
    const prevRnd = rnd - 1;
    const procStatus = `processing_v${rnd}`;
    const includeExisting = body.include_existing !== false;

    const cols =
      'item_id, shop_id, name, price, sold, rating, image_url, product_url, commission_rate, market, monthly_sold';
    const retCols = cols
      .split(',')
      .map((c) => 'p.' + c.trim())
      .join(', ');
    const orderSql =
      sortBy === 'commission'
        ? 'commission_rate DESC, sold DESC'
        : 'monthly_sold DESC NULLS LAST, sold DESC, commission_rate DESC';

    const buildFilter = (startIdx) => {
      const parts = [
        `market = $${startIdx}`,
        'commission_rate > 0',
        `item_id >= $${startIdx + 1}`,
        `COALESCE(sold, 0) >= $${startIdx + 2}`,
        `COALESCE(price, 0) >= $${startIdx + 3}`,
        "COALESCE(image_url, '') <> ''",
      ];
      const params = [market, minItemId, minSold, minPrice];
      if (maxPrice !== null) {
        parts.push(`COALESCE(price, 0) <= $${startIdx + 4}`);
        params.push(maxPrice);
      }
      return { whereSql: parts.join(' AND '), params, nextIdx: startIdx + params.length };
    };

    const client = await pool.connect();
    try {
      await client.query('BEGIN');
      let rows = [];

      if (includeExisting) {
        const f1 = buildFilter(3);
        const r1 = await client.query(
          `SELECT ${cols} FROM shopee_products ` +
            `WHERE video_status = $1 AND claimed_by = $2 AND ${f1.whereSql} ` +
            `ORDER BY ${orderSql} LIMIT $${f1.nextIdx}`,
          [procStatus, clientId, ...f1.params, limit]
        );
        rows = r1.rows.slice();
      }

      let pickedNew = 0;
      const remain = Math.max(0, limit - rows.length);
      if (remain > 0) {
        const f2 = buildFilter(2);
        const limitIdx = f2.nextIdx;
        const procIdx = f2.nextIdx + 1;
        const cidIdx = f2.nextIdx + 2;
        const r2 = await client.query(
          `WITH picked AS ( ` +
            `  SELECT item_id FROM shopee_products ` +
            `  WHERE video_status = 'completed' AND video_round = $1 AND ${f2.whereSql} ` +
            `  ORDER BY ${orderSql} LIMIT $${limitIdx} ` +
            `  FOR UPDATE SKIP LOCKED ` +
            `) ` +
            `UPDATE shopee_products p ` +
            `SET video_status = $${procIdx}, claimed_by = $${cidIdx}, claimed_at = NOW() ` +
            `FROM picked WHERE p.item_id = picked.item_id ` +
            `RETURNING ${retCols}`,
          [prevRnd, ...f2.params, remain, procStatus, clientId]
        );
        pickedNew = r2.rows.length;
        rows = rows.concat(r2.rows);
      }

      await client.query('COMMIT');
      const products = rows.map((r) => ({
        item_id: r.item_id !== null && r.item_id !== undefined ? Number(r.item_id) : 0,
        shop_id: r.shop_id !== null && r.shop_id !== undefined ? Number(r.shop_id) : 0,
        name: r.name || '',
        price: r.price !== null && r.price !== undefined ? Number(r.price) : 0,
        sold: parseInt(r.sold, 10) || 0,
        rating: r.rating !== null && r.rating !== undefined ? Number(r.rating) : 0,
        image_url: r.image_url || '',
        product_url: r.product_url || '',
        commission_rate: r.commission_rate !== null && r.commission_rate !== undefined ? Number(r.commission_rate) : 0,
        market: r.market || market,
        monthly_sold: r.monthly_sold !== null && r.monthly_sold !== undefined ? parseInt(r.monthly_sold, 10) : null,
        video_round: rnd,
      }));
      return res.json({ success: true, count: products.length, picked_new: pickedNew, products });
    } catch (err) {
      try {
        await client.query('ROLLBACK');
      } catch (_) {}
      return res.status(500).json({ success: false, error: err.message || String(err) });
    } finally {
      client.release();
    }
  });

  // 2. POST /api/thinaptm/v2/complete — Báo cáo hoàn tất / trả hàng chờ / bỏ qua V2 (giữ nguyên completed V1)
  app.post('/api/thinaptm/v2/complete', auth, async (req, res) => {
    const body = req.body || {};
    const itemIdRaw = String(body.item_id || '').trim();
    if (!/^\d+$/.test(itemIdRaw)) {
      return res.status(400).json({ success: false, error: 'item_id không hợp lệ' });
    }
    const status = String(body.status || 'completed').trim();
    const videoPath = body.video_path || null;
    const rnd = Math.max(2, parseInt(body.video_round, 10) || 2);
    const requeueToV2 = Boolean(body.requeue_to_v2);
    const procStatus = `processing_v${rnd}`;

    try {
      let result;
      if (status === 'completed') {
        result = await pool.query(
          `UPDATE shopee_products
           SET video_status = 'completed',
               video_round = GREATEST(COALESCE(video_round, 1), $1),
               video_path = COALESCE($2, video_path),
               created_by_tool = $3,
               video_updated_at = NOW()
           WHERE item_id = $4`,
          [rnd, videoPath, `museai_v${rnd}`, itemIdRaw]
        );
      } else if (requeueToV2) {
        result = await pool.query(
          `UPDATE shopee_products
           SET video_status = 'completed', video_round = $1, claimed_by = NULL, claimed_at = NULL
           WHERE item_id = $2 AND video_status = $3`,
          [rnd - 1, itemIdRaw, procStatus]
        );
      } else {
        result = await pool.query(
          `UPDATE shopee_products
           SET video_status = 'completed', video_round = -1, claimed_by = NULL, claimed_at = NULL
           WHERE item_id = $1 AND video_status = $2`,
          [itemIdRaw, procStatus]
        );
      }
      return res.json({ success: true, updated: result.rowCount || 0 });
    } catch (err) {
      return res.status(500).json({ success: false, error: err.message || String(err) });
    }
  });

  // 3. POST /api/thinaptm/v2/release — Giải phóng các SP processing_v2 của một máy trạm
  app.post('/api/thinaptm/v2/release', auth, async (req, res) => {
    const body = req.body || {};
    const clientId = String(body.client_id || '').trim();
    if (!clientId) {
      return res.status(400).json({ success: false, error: 'Thiếu client_id' });
    }
    try {
      const result = await pool.query(
        `UPDATE shopee_products
         SET video_status = 'completed', video_round = 1, claimed_by = NULL, claimed_at = NULL
         WHERE video_status = 'processing_v2' AND claimed_by = $1`,
        [clientId]
      );
      return res.json({ success: true, released_v2: result.rowCount || 0 });
    } catch (err) {
      return res.status(500).json({ success: false, error: err.message || String(err) });
    }
  });

  // 4. POST /api/thinaptm/v2/skip-blacklist — Đánh dấu bỏ qua V2 vĩnh viễn (video_round = -1), giữ nguyên completed V1
  app.post('/api/thinaptm/v2/skip-blacklist', auth, async (req, res) => {
    const body = req.body || {};
    const clientId = String(body.client_id || '').trim();
    const rnd = Math.max(2, parseInt(body.target_round, 10) || 2);
    const procStatus = `processing_v${rnd}`;
    const rawIds = Array.isArray(body.item_ids) ? body.item_ids : [];
    const ids = rawIds.map((x) => String(x || '').trim()).filter((x) => /^\d+$/.test(x));
    if (!clientId || ids.length === 0) {
      return res.json({ success: true, marked_db: 0 });
    }
    try {
      const result = await pool.query(
        `UPDATE shopee_products
         SET video_status = 'completed', video_round = -1, claimed_by = NULL, claimed_at = NULL
         WHERE item_id = ANY($1::bigint[]) AND video_status = $2 AND claimed_by = $3`,
        [ids, procStatus, clientId]
      );
      return res.json({ success: true, marked_db: result.rowCount || 0 });
    } catch (err) {
      return res.status(500).json({ success: false, error: err.message || String(err) });
    }
  });

  // 5. POST /api/thinaptm/v2/reclaim-stale — Dọn các SP kẹt processing_v2 quá N giờ
  app.post('/api/thinaptm/v2/reclaim-stale', auth, async (req, res) => {
    const body = req.body || {};
    const hours = Number.isFinite(Number(body.hours)) ? Number(body.hours) : 24;
    const market = String(body.market || 'PH').trim().toUpperCase() || 'PH';
    try {
      const sel = await pool.query(
        `SELECT item_id, claimed_by, claimed_at FROM shopee_products
         WHERE market = $1 AND video_status = 'processing_v2'
           AND claimed_at < NOW() - ($2 * INTERVAL '1 hour')`,
        [market, hours]
      );
      if (sel.rows.length === 0) {
        return res.json({ success: true, reclaimed_v2: 0, rows: [] });
      }
      const ids = sel.rows.map((r) => String(r.item_id));
      const upd = await pool.query(
        `UPDATE shopee_products
         SET video_status = 'completed', video_round = 1, claimed_by = NULL, claimed_at = NULL
         WHERE market = $1 AND video_status = 'processing_v2' AND item_id = ANY($2::bigint[])`,
        [market, ids]
      );
      return res.json({
        success: true,
        reclaimed_v2: upd.rowCount || 0,
        rows: sel.rows.map((r) => ({
          item_id: Number(r.item_id),
          claimed_by: r.claimed_by,
          claimed_at: String(r.claimed_at),
          round: 2,
        })),
      });
    } catch (err) {
      return res.status(500).json({ success: false, error: err.message || String(err) });
    }
  });

  // 6. GET /api/thinaptm/v2/job-status/:item_id — Kiểm tra quyền sở hữu & video_round trước khi render
  app.get('/api/thinaptm/v2/job-status/:item_id', auth, async (req, res) => {
    const itemIdRaw = String(req.params.item_id || '').trim();
    if (!/^\d+$/.test(itemIdRaw)) {
      return res.json({ success: true, found: false });
    }
    try {
      const r = await pool.query(
        `SELECT claimed_by, video_status, COALESCE(video_round, 1) AS video_round
         FROM shopee_products WHERE item_id = $1`,
        [itemIdRaw]
      );
      if (r.rows.length === 0) {
        return res.json({ success: true, found: false, claimed_by: '', video_status: '', video_round: 1 });
      }
      const row = r.rows[0];
      return res.json({
        success: true,
        found: true,
        claimed_by: String(row.claimed_by || ''),
        video_status: String(row.video_status || ''),
        video_round: parseInt(row.video_round, 10) || 1,
      });
    } catch (err) {
      return res.status(500).json({ success: false, error: err.message || String(err) });
    }
  });

  // =========================================================================
  // 7. SHARED PROTONVPN LEASE POOL (PostgreSQL trên Master Phone db.aptm.io.vn)
  //    Dùng chung cho cả 3 máy (dù chạy hub / hub2 / hub3) + cả 2 tool (MuseAI & Reg MuseAcc):
  //    - Tối đa 6 VPN / máy (client_key không phân biệt hoa/thường)
  //    - Tối đa 3 VPN / tài khoản ProtonVPN / máy (acc1=wg-*, acc2=wg2-*)
  //    - Tối đa 9 VPN / tài khoản toàn hệ thống & 18 VPN tổng (20 slot - 2 dự phòng)
  //    - Không bao giờ trùng file .conf (PrivateKey) giữa 3 máy & giữ cooldown 190s xả UDP
  // =========================================================================
  const VPN_DEFAULT_TTL_SEC = 120;
  const VPN_MAX_TTL_SEC = 300;
  const VPN_DEFAULT_COOLDOWN_SEC = 190;
  const VPN_LOCK_KEY = 720260618;
  const DB_VPN_MAX_PER_CLIENT = Math.max(1, Math.min(20, parseInt(process.env.DB_VPN_MAX_PER_CLIENT || '6', 10) || 6));
  const DB_VPN_MAX_GLOBAL = Math.max(1, Math.min(30, parseInt(process.env.DB_VPN_MAX_GLOBAL || '18', 10) || 18));
  const DB_VPN_MAX_PER_ACCOUNT = Math.max(1, Math.min(10, parseInt(process.env.DB_VPN_MAX_PER_ACCOUNT || '9', 10) || 9));
  const DB_VPN_MAX_PER_CLIENT_ACCOUNT = Math.max(1, Math.min(10, parseInt(process.env.DB_VPN_MAX_PER_CLIENT_ACCOUNT || '3', 10) || 3));

  let vpnSchemaReady = false;
  let vpnSchemaPromise = null;
  async function ensureVpnSchema(clientOrPool) {
    if (vpnSchemaReady) return;
    if (!vpnSchemaPromise) {
      vpnSchemaPromise = (async () => {
        await clientOrPool.query(`
          CREATE TABLE IF NOT EXISTS vpn_leases (
            vpn_name        TEXT PRIMARY KEY,
            account_group   TEXT NOT NULL DEFAULT 'acc1',
            client_id       TEXT NOT NULL DEFAULT '',
            client_key      TEXT NOT NULL DEFAULT '',
            tool            TEXT NOT NULL DEFAULT '',
            client_ip       TEXT NOT NULL DEFAULT '',
            leased_at       TIMESTAMPTZ,
            expires_at      TIMESTAMPTZ,
            last_heartbeat  TIMESTAMPTZ,
            cooldown_until  TIMESTAMPTZ,
            prev_client_key TEXT NOT NULL DEFAULT '',
            reason          TEXT NOT NULL DEFAULT ''
          );
          CREATE INDEX IF NOT EXISTS idx_vpn_leases_expires ON vpn_leases (expires_at);
          CREATE INDEX IF NOT EXISTS idx_vpn_leases_client_key ON vpn_leases (client_key);
        `);
        vpnSchemaReady = true;
      })().catch((err) => {
        vpnSchemaPromise = null;
        throw err;
      });
    }
    return vpnSchemaPromise;
  }

  function normVpnName(raw) {
    return String(raw || '').trim().toLowerCase().slice(0, 120);
  }
  function normClientKey(raw) {
    return String(raw || '').trim().toLowerCase().slice(0, 80);
  }
  function vpnAccountGroup(name) {
    const s = normVpnName(name);
    const m = s.match(/^(?:wg|acc)(\d+)-/);
    if (m && m[1]) return `acc${m[1]}`;
    return 'acc1';
  }
  function extractClientIp(req) {
    return String(req.headers['cf-connecting-ip'] || req.headers['x-forwarded-for'] || req.ip || '')
      .split(',')[0]
      .trim()
      .slice(0, 64);
  }

  // POST /api/vpn/lease
  app.post('/api/vpn/lease', auth, async (req, res) => {
    const b = req.body || {};
    const clientId = String(b.client_id || req.headers['x-client-id'] || '').trim().slice(0, 80);
    const clientKey = normClientKey(clientId);
    if (!clientKey) return res.status(400).json({ ok: false, detail: 'Thiếu client_id' });
    const tool = String(b.tool || '').trim().toLowerCase().slice(0, 32);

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
    const maxPerClient = Math.max(1, Math.min(DB_VPN_MAX_PER_CLIENT, parseInt(b.max_per_client || String(DB_VPN_MAX_PER_CLIENT), 10) || DB_VPN_MAX_PER_CLIENT));
    const maxGlobal = Math.max(1, Math.min(DB_VPN_MAX_GLOBAL, parseInt(b.max_global || String(DB_VPN_MAX_GLOBAL), 10) || DB_VPN_MAX_GLOBAL));
    const maxPerAccount = Math.max(1, Math.min(DB_VPN_MAX_PER_ACCOUNT, parseInt(b.max_per_account || String(DB_VPN_MAX_PER_ACCOUNT), 10) || DB_VPN_MAX_PER_ACCOUNT));
    const maxPerClientAccount = Math.max(1, Math.min(DB_VPN_MAX_PER_CLIENT_ACCOUNT, parseInt(b.max_per_client_account || String(DB_VPN_MAX_PER_CLIENT_ACCOUNT), 10) || DB_VPN_MAX_PER_CLIENT_ACCOUNT));
    const shuffle = b.shuffle !== false;
    const clientIp = extractClientIp(req);

    const client = await pool.connect();
    try {
      await ensureVpnSchema(client);
      await client.query('BEGIN');
      await client.query('SELECT pg_advisory_xact_lock($1)', [VPN_LOCK_KEY]);
      await client.query(`
        DELETE FROM vpn_leases
        WHERE (expires_at IS NULL OR expires_at <= NOW())
          AND (cooldown_until IS NULL OR cooldown_until <= NOW())
      `);
      const activeRes = await client.query(`
        SELECT vpn_name, account_group, client_key,
               (expires_at IS NOT NULL AND expires_at > NOW()) AS is_active,
               (cooldown_until IS NOT NULL AND cooldown_until > NOW()) AS is_cooldown,
               prev_client_key
        FROM vpn_leases
      `);

      const activeSet = new Set();
      const cooldownMap = new Map();
      let clientActive = 0;
      let globalActive = 0;
      const acctGlobal = {};
      const acctClient = {};

      for (const row of activeRes.rows) {
        const vn = normVpnName(row.vpn_name);
        if (row.is_active) {
          activeSet.add(vn);
          globalActive++;
          const ag = row.account_group || vpnAccountGroup(vn);
          acctGlobal[ag] = (acctGlobal[ag] || 0) + 1;
          if (normClientKey(row.client_key) === clientKey) {
            clientActive++;
            acctClient[ag] = (acctClient[ag] || 0) + 1;
          }
        } else if (row.is_cooldown) {
          cooldownMap.set(vn, normClientKey(row.prev_client_key));
        }
      }

      if (clientActive >= maxPerClient) {
        await client.query('COMMIT');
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
        await client.query('COMMIT');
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

      let chosen = '';
      for (const name of order) {
        if (activeSet.has(name)) continue;
        if (!canTakeAccount(name)) continue;
        if (!cooldownMap.has(name)) {
          chosen = name;
          break;
        }
      }
      if (!chosen) {
        for (const name of order) {
          if (activeSet.has(name)) continue;
          if (!canTakeAccount(name)) continue;
          if (cooldownMap.get(name) === clientKey) {
            chosen = name;
            break;
          }
        }
      }

      if (!chosen) {
        await client.query('COMMIT');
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
      await client.query(
        `INSERT INTO vpn_leases
           (vpn_name, account_group, client_id, client_key, tool, client_ip, leased_at, expires_at, last_heartbeat, cooldown_until, prev_client_key, reason)
         VALUES ($1, $2, $3, $4, $5, $6, NOW(), NOW() + ($7 * INTERVAL '1 second'), NOW(), NULL, '', '')
         ON CONFLICT (vpn_name) DO UPDATE SET
           account_group = EXCLUDED.account_group,
           client_id = EXCLUDED.client_id,
           client_key = EXCLUDED.client_key,
           tool = EXCLUDED.tool,
           client_ip = EXCLUDED.client_ip,
           leased_at = NOW(),
           expires_at = NOW() + ($7 * INTERVAL '1 second'),
           last_heartbeat = NOW(),
           cooldown_until = NULL,
           prev_client_key = '',
           reason = ''`,
        [chosen, chosenAcct, clientId, clientKey, tool, clientIp, ttlSec]
      );
      await client.query('COMMIT');

      return res.json({
        ok: true,
        vpn_name: chosen,
        account_group: chosenAcct,
        account_active: (acctGlobal[chosenAcct] || 0) + 1,
        max_per_account: maxPerAccount,
        lease_ttl: ttlSec,
        client_active: clientActive + 1,
        global_active: globalActive + 1,
        max_per_client: maxPerClient,
        max_global: maxGlobal,
        source: 'master_db',
      });
    } catch (err) {
      try { await client.query('ROLLBACK'); } catch (_) {}
      return res.status(500).json({ ok: false, detail: err.message || String(err) });
    } finally {
      client.release();
    }
  });

  // POST /api/vpn/heartbeat
  app.post('/api/vpn/heartbeat', auth, async (req, res) => {
    const b = req.body || {};
    const clientId = String(b.client_id || req.headers['x-client-id'] || '').trim().slice(0, 80);
    const clientKey = normClientKey(clientId);
    if (!clientKey) return res.status(400).json({ ok: false, detail: 'Thiếu client_id' });
    const tool = String(b.tool || '').trim().toLowerCase().slice(0, 32);

    const ttlSec = Math.max(30, Math.min(VPN_MAX_TTL_SEC, parseInt(b.ttl_sec || VPN_DEFAULT_TTL_SEC, 10) || VPN_DEFAULT_TTL_SEC));
    const maxPerClient = Math.max(1, Math.min(DB_VPN_MAX_PER_CLIENT, parseInt(b.max_per_client || String(DB_VPN_MAX_PER_CLIENT), 10) || DB_VPN_MAX_PER_CLIENT));
    const maxGlobal = Math.max(1, Math.min(DB_VPN_MAX_GLOBAL, parseInt(b.max_global || String(DB_VPN_MAX_GLOBAL), 10) || DB_VPN_MAX_GLOBAL));
    const maxPerAccount = Math.max(1, Math.min(DB_VPN_MAX_PER_ACCOUNT, parseInt(b.max_per_account || String(DB_VPN_MAX_PER_ACCOUNT), 10) || DB_VPN_MAX_PER_ACCOUNT));
    const names = Array.isArray(b.vpn_names) ? Array.from(new Set(b.vpn_names.map(normVpnName).filter(Boolean))) : [];
    const clientIp = extractClientIp(req);

    const client = await pool.connect();
    try {
      await ensureVpnSchema(client);
      await client.query('BEGIN');
      await client.query('SELECT pg_advisory_xact_lock($1)', [VPN_LOCK_KEY]);
      await client.query(`
        DELETE FROM vpn_leases
        WHERE (expires_at IS NULL OR expires_at <= NOW())
          AND (cooldown_until IS NULL OR cooldown_until <= NOW())
      `);
      const allRes = await client.query(`
        SELECT vpn_name, account_group, client_id, client_key,
               (expires_at IS NOT NULL AND expires_at > NOW()) AS is_active,
               (cooldown_until IS NOT NULL AND cooldown_until > NOW()) AS is_cooldown
        FROM vpn_leases
      `);

      const byName = new Map();
      let clientActive = 0;
      let globalActive = 0;
      const acctGlobal = {};
      for (const r of allRes.rows) {
        const vn = normVpnName(r.vpn_name);
        byName.set(vn, r);
        if (r.is_active) {
          globalActive++;
          const ag = r.account_group || vpnAccountGroup(vn);
          acctGlobal[ag] = (acctGlobal[ag] || 0) + 1;
          if (normClientKey(r.client_key) === clientKey) clientActive++;
        }
      }

      const renewed = [];
      const lost = [];
      for (const name of names) {
        const cur = byName.get(name);
        const ag = vpnAccountGroup(name);
        if (cur && cur.is_active && normClientKey(cur.client_key) === clientKey) {
          await client.query(
            `UPDATE vpn_leases
             SET expires_at = NOW() + ($2 * INTERVAL '1 second'),
                 last_heartbeat = NOW(),
                 client_ip = COALESCE(NULLIF($3, ''), client_ip),
                 tool = COALESCE(NULLIF($4, ''), tool)
             WHERE vpn_name = $1`,
            [name, ttlSec, clientIp, tool]
          );
          renewed.push(name);
        } else if (
          (!cur || (!cur.is_active && !cur.is_cooldown)) &&
          clientActive < maxPerClient &&
          globalActive < maxGlobal &&
          (acctGlobal[ag] || 0) < maxPerAccount
        ) {
          await client.query(
            `INSERT INTO vpn_leases
               (vpn_name, account_group, client_id, client_key, tool, client_ip, leased_at, expires_at, last_heartbeat, cooldown_until, prev_client_key, reason)
             VALUES ($1, $2, $3, $4, $5, $6, NOW(), NOW() + ($7 * INTERVAL '1 second'), NOW(), NULL, '', '')
             ON CONFLICT (vpn_name) DO UPDATE SET
               account_group = EXCLUDED.account_group,
               client_id = EXCLUDED.client_id,
               client_key = EXCLUDED.client_key,
               tool = EXCLUDED.tool,
               client_ip = EXCLUDED.client_ip,
               leased_at = NOW(),
               expires_at = NOW() + ($7 * INTERVAL '1 second'),
               last_heartbeat = NOW(),
               cooldown_until = NULL,
               prev_client_key = '',
               reason = ''`,
            [name, ag, clientId, clientKey, tool, clientIp, ttlSec]
          );
          clientActive++;
          globalActive++;
          acctGlobal[ag] = (acctGlobal[ag] || 0) + 1;
          renewed.push(name);
        } else {
          lost.push({ vpn_name: name, held_by: cur && cur.is_active ? cur.client_id : '' });
        }
      }
      await client.query('COMMIT');
      return res.json({ ok: true, renewed, lost, global_active: globalActive, source: 'master_db' });
    } catch (err) {
      try { await client.query('ROLLBACK'); } catch (_) {}
      return res.status(500).json({ ok: false, detail: err.message || String(err) });
    } finally {
      client.release();
    }
  });

  // POST /api/vpn/release
  app.post('/api/vpn/release', auth, async (req, res) => {
    const b = req.body || {};
    const clientId = String(b.client_id || req.headers['x-client-id'] || '').trim().slice(0, 80);
    const clientKey = normClientKey(clientId);
    if (!clientKey) return res.status(400).json({ ok: false, detail: 'Thiếu client_id' });
    const tool = String(b.tool || '').trim().toLowerCase().slice(0, 32);

    const releaseAll = Boolean(b.release_all);
    const cooldownSec = Math.max(0, Math.min(600, parseInt(b.cooldown_sec !== undefined ? b.cooldown_sec : VPN_DEFAULT_COOLDOWN_SEC, 10) || 0));
    const reason = String(b.reason || 'released').slice(0, 80);
    const reqNames = Array.isArray(b.vpn_names) ? Array.from(new Set(b.vpn_names.map(normVpnName).filter(Boolean))) : [];

    const client = await pool.connect();
    try {
      await ensureVpnSchema(client);
      await client.query('BEGIN');
      await client.query('SELECT pg_advisory_xact_lock($1)', [VPN_LOCK_KEY]);

      let released = [];
      if (releaseAll) {
        const whereTool = tool ? 'AND tool = $2' : '';
        const params = tool ? [clientKey, tool] : [clientKey];
        if (cooldownSec > 0) {
          const r = await client.query(
            `UPDATE vpn_leases
             SET expires_at = NULL,
                 cooldown_until = NOW() + ($${params.length + 1} * INTERVAL '1 second'),
                 prev_client_key = client_key,
                 reason = $${params.length + 2}
             WHERE client_key = $1 AND expires_at IS NOT NULL AND expires_at > NOW() ${whereTool}
             RETURNING vpn_name`,
            [...params, cooldownSec, reason]
          );
          released = r.rows.map((x) => x.vpn_name);
        } else {
          const r = await client.query(
            `DELETE FROM vpn_leases
             WHERE client_key = $1 AND expires_at IS NOT NULL AND expires_at > NOW() ${whereTool}
             RETURNING vpn_name`,
            params
          );
          released = r.rows.map((x) => x.vpn_name);
        }
      } else if (reqNames.length > 0) {
        if (cooldownSec > 0) {
          const r = await client.query(
            `UPDATE vpn_leases
             SET expires_at = NULL,
                 cooldown_until = NOW() + ($3 * INTERVAL '1 second'),
                 prev_client_key = client_key,
                 reason = $4
             WHERE client_key = $1 AND vpn_name = ANY($2::text[]) AND expires_at IS NOT NULL AND expires_at > NOW()
             RETURNING vpn_name`,
            [clientKey, reqNames, cooldownSec, reason]
          );
          released = r.rows.map((x) => x.vpn_name);
        } else {
          const r = await client.query(
            `DELETE FROM vpn_leases
             WHERE client_key = $1 AND vpn_name = ANY($2::text[]) AND expires_at IS NOT NULL AND expires_at > NOW()
             RETURNING vpn_name`,
            [clientKey, reqNames]
          );
          released = r.rows.map((x) => x.vpn_name);
        }
      }

      const cntRes = await client.query(`SELECT COUNT(*)::int AS cnt FROM vpn_leases WHERE expires_at IS NOT NULL AND expires_at > NOW()`);
      await client.query('COMMIT');
      return res.json({
        ok: true,
        released,
        global_active: (cntRes.rows[0] && cntRes.rows[0].cnt) || 0,
        source: 'master_db',
      });
    } catch (err) {
      try { await client.query('ROLLBACK'); } catch (_) {}
      return res.status(500).json({ ok: false, detail: err.message || String(err) });
    } finally {
      client.release();
    }
  });

  // POST /api/vpn/reset — Xóa sạch toàn bộ (hoặc theo client_id/tool) bảng vpn_leases trên Master DB
  app.post('/api/vpn/reset', auth, async (req, res) => {
    const b = req.body || {};
    const clientKey = normClientKey(b.client_id || '');
    const tool = String(b.tool || '').trim().toLowerCase().slice(0, 32);
    try {
      await ensureVpnSchema(pool);
      let r;
      if (clientKey && tool) {
        r = await pool.query(`DELETE FROM vpn_leases WHERE client_key = $1 AND tool = $2`, [clientKey, tool]);
      } else if (clientKey) {
        r = await pool.query(`DELETE FROM vpn_leases WHERE client_key = $1`, [clientKey]);
      } else if (tool) {
        r = await pool.query(`DELETE FROM vpn_leases WHERE tool = $1`, [tool]);
      } else {
        r = await pool.query(`DELETE FROM vpn_leases`);
      }
      return res.json({ ok: true, cleared: r.rowCount || 0, source: 'master_db' });
    } catch (err) {
      return res.status(500).json({ ok: false, detail: err.message || String(err) });
    }
  });

  // GET /api/vpn/status — Toàn cảnh VPN của cả 3 máy (dù chạy hub / hub2 / hub3)
  app.get('/api/vpn/status', auth, async (_req, res) => {
    try {
      await ensureVpnSchema(pool);
      await pool.query(`
        DELETE FROM vpn_leases
        WHERE (expires_at IS NULL OR expires_at <= NOW())
          AND (cooldown_until IS NULL OR cooldown_until <= NOW())
      `);
      const r = await pool.query(`
        SELECT vpn_name, account_group, client_id, client_key, tool, client_ip,
               EXTRACT(EPOCH FROM (NOW() - leased_at))::int AS held_sec,
               EXTRACT(EPOCH FROM (expires_at - NOW()))::int AS ttl_left_sec,
               EXTRACT(EPOCH FROM (cooldown_until - NOW()))::int AS cd_left_sec,
               (expires_at IS NOT NULL AND expires_at > NOW()) AS is_active,
               (cooldown_until IS NOT NULL AND cooldown_until > NOW()) AS is_cooldown,
               prev_client_key, reason
        FROM vpn_leases
        ORDER BY client_key, vpn_name
      `);

      const leases = [];
      const cooldowns = [];
      const byClient = {};
      const byAccount = {};
      const byTool = {};

      for (const row of r.rows) {
        const ag = row.account_group || vpnAccountGroup(row.vpn_name);
        if (row.is_active) {
          const cidLabel = String(row.client_id || row.client_key || '').trim().toUpperCase();
          leases.push({
            vpn_name: row.vpn_name,
            account_group: ag,
            client_id: cidLabel,
            tool: row.tool || '',
            client_ip: row.client_ip || '',
            held_sec: Math.max(0, Number(row.held_sec) || 0),
            ttl_left_sec: Math.max(0, Number(row.ttl_left_sec) || 0),
          });
          if (!byClient[cidLabel]) byClient[cidLabel] = [];
          byClient[cidLabel].push(row.vpn_name);
          if (!byAccount[ag]) byAccount[ag] = [];
          byAccount[ag].push(row.vpn_name);
          const tk = row.tool || 'unknown';
          byTool[tk] = (byTool[tk] || 0) + 1;
        } else if (row.is_cooldown) {
          cooldowns.push({
            vpn_name: row.vpn_name,
            account_group: ag,
            prev_client: String(row.prev_client_key || '').toUpperCase(),
            left_sec: Math.max(0, Number(row.cd_left_sec) || 0),
            reason: row.reason || '',
          });
        }
      }
      const accountCounts = {};
      for (const [ag, arr] of Object.entries(byAccount)) {
        accountCounts[ag] = arr.length;
      }
      return res.json({
        ok: true,
        source: 'master_db',
        server_time: Date.now() / 1000,
        active_count: leases.length,
        cooldown_count: cooldowns.length,
        max_per_client: DB_VPN_MAX_PER_CLIENT,
        max_global: DB_VPN_MAX_GLOBAL,
        max_per_account: DB_VPN_MAX_PER_ACCOUNT,
        max_per_client_account: DB_VPN_MAX_PER_CLIENT_ACCOUNT,
        by_client: byClient,
        by_account: byAccount,
        by_tool: byTool,
        account_counts: accountCounts,
        leases,
        cooldowns,
      });
    } catch (err) {
      return res.status(500).json({ ok: false, detail: err.message || String(err) });
    }
  });
}

module.exports = { registerShopeeV2Routes };
