'use strict';

(function () {
  // Wipe legacy plaintext key if present from older versions
  try { localStorage.removeItem('muse_hub_key'); } catch (_) {}

  const form = document.getElementById('loginForm');
  const keyInput = document.getElementById('accessKey');
  const btn = document.getElementById('loginBtn');
  const errEl = document.getElementById('errMsg');
  if (!form || !keyInput || !btn) return;

  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const key = keyInput.value.trim();
    if (!key) {
      if (errEl) errEl.textContent = 'Vui lòng nhập khóa truy cập.';
      return;
    }
    btn.disabled = true;
    if (errEl) errEl.textContent = '';
    try {
      const resp = await fetch('/api/auth/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'fetch',
        },
        body: JSON.stringify({ key }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) {
        if (errEl) errEl.textContent = data.detail || ('Đăng nhập thất bại (HTTP ' + resp.status + ')');
        keyInput.select();
        return;
      }
      keyInput.value = '';
      window.location.replace('/');
    } catch (e) {
      if (errEl) errEl.textContent = 'Lỗi kết nối: ' + (e && e.message ? e.message : String(e));
    } finally {
      btn.disabled = false;
    }
  });
})();
