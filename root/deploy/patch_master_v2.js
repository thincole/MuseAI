/**
 * patch_master_v2.js — Tự động gắn 6 API Vòng 2 (/api/thinaptm/v2/*) vào server Node :3000 trên máy Master.
 * - Tự tìm tiến trình Node đang mở cổng 3000 (hoặc nhận đường dẫn file server làm tham số dòng lệnh).
 * - Tự sao lưu file gốc (*.bak_before_v2), copy master_db_v2_routes.js cạnh file server,
 *   nhận diện đúng tên biến Express `app` và pg `pool`, chèn 2 dòng đăng ký trước `listen(...)`.
 * - Chạy `node --check` xác minh cú pháp; lỗi tự khôi phục bản gốc.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const { execFileSync, execSync } = require('child_process');

function detectServerEntryFromPort3000() {
  try {
    const ps =
      "$c = Get-NetTCPConnection -LocalPort 3000 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; " +
      "if ($c) { (Get-CimInstance Win32_Process -Filter \"ProcessId=$($c.OwningProcess)\").CommandLine }";
    const cmdline = execFileSync('powershell', ['-NoProfile', '-Command', ps], { encoding: 'utf8' }).trim();
    if (!cmdline) return null;
    console.log('[*] Tiến trình Node cổng 3000:', cmdline);
    // Tìm file .js / .cjs / .mjs trong command line
    const matches = cmdline.match(/(?:"([^"]+\.(?:js|cjs|mjs))"|([A-Za-z]:\\[^\s"]+\.(?:js|cjs|mjs))|([^\s"]+\.(?:js|cjs|mjs)))/gi) || [];
    for (const raw of matches) {
      const cleaned = raw.replace(/^"|"$/g, '').trim();
      if (fs.existsSync(cleaned) && !/node\.exe$/i.test(cleaned)) {
        return path.resolve(cleaned);
      }
    }
  } catch (err) {
    console.warn('[!] Không tự đọc được tiến trình cổng 3000:', err.message);
  }
  return null;
}

function patchServerFile(entryFile, routesSrcFile) {
  const serverDir = path.dirname(entryFile);
  const routesDst = path.join(serverDir, 'master_db_v2_routes.js');
  if (path.resolve(routesSrcFile) !== path.resolve(routesDst)) {
    fs.copyFileSync(routesSrcFile, routesDst);
    console.log('[✓] Đã copy master_db_v2_routes.js ->', routesDst);
  }

  let src = fs.readFileSync(entryFile, 'utf8');
  if (src.includes('registerShopeeV2Routes')) {
    console.log('[✓] File server đã gắn registerShopeeV2Routes từ trước (đã cập nhật master_db_v2_routes.js mới nhất).');
    return true;
  }

  // Nhận diện tên biến Express app và pg Pool
  const appMatch = src.match(/(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*express\s*\(\s*\)/);
  const poolMatch = src.match(/(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*new\s+(?:pg\.)?Pool\s*\(/);
  const appVar = appMatch ? appMatch[1] : 'app';
  const poolVar = poolMatch ? poolMatch[1] : 'pool';
  console.log(`[*] Nhận diện biến: Express=${appVar}, PG Pool=${poolVar}`);

  const listenRe = new RegExp(`(^|\\r?\\n)([ \\t]*${appVar}\\.listen\\s*\\()`);
  const mListen = src.match(listenRe);
  if (!mListen) {
    throw new Error(`Không tìm thấy '${appVar}.listen(' trong ${entryFile} để chèn tự động. Hãy dán thủ công 2 dòng require('./master_db_v2_routes').registerShopeeV2Routes(${appVar}, ${poolVar});`);
  }

  const backupFile = entryFile + '.bak_before_v2';
  if (!fs.existsSync(backupFile)) {
    fs.writeFileSync(backupFile, src, 'utf8');
    console.log('[✓] Đã sao lưu file gốc ->', backupFile);
  }

  const snippet =
    `\n// --- MuseAI Vong 2 (PH_V2) HTTP API (auto-patched) ---\n` +
    `require('./master_db_v2_routes').registerShopeeV2Routes(${appVar}, ${poolVar});\n`;
  const patched = src.replace(listenRe, `$1${snippet}$2`);
  fs.writeFileSync(entryFile, patched, 'utf8');

  try {
    execFileSync(process.execPath, ['--check', entryFile], { stdio: 'pipe' });
    console.log('[✓] Kiểm tra cú pháp (node --check) OK:', entryFile);
  } catch (chkErr) {
    fs.writeFileSync(entryFile, src, 'utf8');
    throw new Error('node --check thất bại, đã khôi phục file gốc: ' + (chkErr.stderr ? chkErr.stderr.toString() : chkErr.message));
  }
  return true;
}

function main() {
  const routesSrc = path.join(__dirname, 'master_db_v2_routes.js');
  if (!fs.existsSync(routesSrc)) {
    console.error('[LỖI] Thiếu file master_db_v2_routes.js cùng thư mục:', routesSrc);
    process.exit(1);
  }

  const argFile = process.argv[2] ? path.resolve(process.argv[2]) : null;
  const entryFile = argFile && fs.existsSync(argFile) ? argFile : detectServerEntryFromPort3000();
  if (!entryFile) {
    console.error('[LỖI] Không tự tìm thấy file server Node đang chạy cổng 3000.');
    console.error('Hãy chạy lại kèm đường dẫn file server.js, ví dụ:');
    console.error('  node patch_master_v2.js "D:\\ShopeeDB\\server.js"');
    process.exit(2);
  }

  console.log('[*] File server mục tiêu:', entryFile);
  patchServerFile(entryFile, routesSrc);
  console.log('');
  console.log('[HOÀN TẤT] Hãy khởi động lại service/cửa sổ Node cổng 3000 trên máy Master (PM2: pm2 restart all),');
  console.log('sau đó kiểm tra: https://db.aptm.io.vn/api/thinaptm/v2/job-status/40000000000');
}

try {
  main();
} catch (err) {
  console.error('[LỖI]', err.message || err);
  process.exit(1);
}
