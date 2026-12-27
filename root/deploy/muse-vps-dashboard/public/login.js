(() => {
  const form = document.getElementById("loginForm");
  const inp = document.getElementById("accessKey");
  const btn = document.getElementById("loginBtn");
  const err = document.getElementById("errMsg");

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.textContent = "";
    const key = (inp.value || "").trim();
    if (!key) return;
    btn.disabled = true;
    btn.textContent = "Đang xác thực...";
    try {
      const r = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok) {
        err.textContent = d.error || "Đăng nhập thất bại";
        btn.disabled = false;
        btn.textContent = "Đăng nhập";
        inp.focus();
        inp.select();
        return;
      }
      window.location.replace("/");
    } catch (ex) {
      err.textContent = "Lỗi kết nối máy chủ: " + ex.message;
      btn.disabled = false;
      btn.textContent = "Đăng nhập";
    }
  });
})();
