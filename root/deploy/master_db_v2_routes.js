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
}

module.exports = { registerShopeeV2Routes };
