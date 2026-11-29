/* Nightshift – shared base: theme (shift change), i18n, fetch helper */

const NS = {
  lang: localStorage.getItem("ns-lang") || document.documentElement.lang || "de",
  theme: localStorage.getItem("ns-theme") || "auto",
  dict: {},

  applyTheme() {
    let t = this.theme;
    if (t === "auto") {
      t = window.matchMedia("(prefers-color-scheme: light)").matches
        ? "light" : "dark";
    }
    document.documentElement.dataset.theme = t;
  },

  toggleTheme() {
    const current = document.documentElement.dataset.theme;
    this.theme = current === "light" ? "dark" : "light";
    localStorage.setItem("ns-theme", this.theme);
    this.applyTheme();
  },

  async loadLang(lang) {
    this.lang = lang;
    localStorage.setItem("ns-lang", lang);
    document.documentElement.lang = lang;
    try {
      const r = await fetch(`/static/i18n/${lang}.json`);
      this.dict = await r.json();
    } catch (e) {
      this.dict = {};
    }
    this.translatePage();
    document.dispatchEvent(new CustomEvent("ns:lang"));
  },

  t(key) {
    return this.dict[key] || key;
  },

  translatePage() {
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = this.t(el.dataset.i18n);
    });
    document.querySelectorAll("[data-i18n-ph]").forEach((el) => {
      el.placeholder = this.t(el.dataset.i18nPh);
    });
    document.querySelectorAll("[data-i18n-title]").forEach((el) => {
      el.title = this.t(el.dataset.i18nTitle);
    });
  },

  async api(path, opts = {}) {
    const r = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    let data = {};
    try { data = await r.json(); } catch (e) { /* empty body */ }
    if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
    return data;
  },
};

/* The library-growth run as a whole (Discover page and Download page).
   The queue shows one package of 40 at a time; this shows all of them. */
NS.watchDiscoverRun = function (root) {
  if (!root) return;
  let timer = null;
  const fmt = (n) => Number(n || 0).toLocaleString();
  const tr = (key, vars) => Object.entries(vars || {}).reduce(
    (s, [k, v]) => s.split("{" + k + "}").join(v), NS.t(key));
  root.innerHTML =
    '<div class="progress-head"><span class="run-status">…</span>' +
    '<span class="progress-pct run-pct">0%</span></div>' +
    '<div class="bar"><i class="run-bar"></i></div>' +
    '<p class="hint run-detail" style="margin:0.7rem 0 0"></p>';
  const q = (c) => root.querySelector(c);
  async function tick() {
    clearTimeout(timer);
    let r = {};
    try { r = await NS.api("/api/discover/run"); } catch (e) { /* offline */ }
    const recent = r.finished && Date.now() / 1000 - r.finished < 86400;
    if (!r.total || (r.finished && !recent)) {
      root.classList.remove("active");
      timer = setTimeout(tick, 60000); return;
    }
    const pct = Math.round(100 * (r.checked || 0) / r.total);
    root.className = root.className.replace(/\b(active|done|err)\b/g, "").trim() +
      " active" + (r.finished ? " done" : r.stalled ? " err" : "");
    q(".run-pct").textContent = pct + "%";
    q(".run-bar").style.width = pct + "%";
    q(".run-status").textContent = tr(r.finished ? "run.finished" : "run.status",
      { n: fmt(r.checked), total: fmt(r.total) });
    const parts = [tr("run.loaded", { n: fmt(r.loaded) })];
    if (r.missing) parts.push(tr("run.missing", { n: fmt(r.missing) }));
    if (r.stalled) {
      parts.unshift(tr("run.stalled", { p: r.done_packages, total: r.packages }));
    } else if (!r.finished) {
      // One package at a time: the running one follows the finished ones.
      const p = Math.min(r.done_packages + 1, r.packages);
      parts.unshift(tr("run.package", { p, total: r.packages }));
      const times = r.package_times || [];
      if (times.length) {
        const avg = times.reduce((a, b) => a + b, 0) / times.length;
        const left = (r.packages - r.done_packages) * avg -
          (r.current_started ? Math.min(Date.now() / 1000 - r.current_started, avg) : 0);
        const eta = new Date(Date.now() + Math.max(left, 0) * 1000);
        parts.push(tr("run.eta", { t: eta.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) }));
      }
    }
    q(".run-detail").textContent = parts.join(" · ");
    timer = setTimeout(tick, r.finished || r.stalled ? 60000 : 15000);
  }
  tick();
  document.addEventListener("ns:lang", tick);
};

NS.applyTheme();

document.addEventListener("DOMContentLoaded", () => {
  NS.loadLang(NS.lang);

  const toggle = document.getElementById("shift-toggle");
  if (toggle) toggle.addEventListener("click", () => NS.toggleTheme());

  const langSel = document.getElementById("lang-select");
  if (langSel) {
    langSel.value = NS.lang;
    langSel.addEventListener("change", (e) => NS.loadLang(e.target.value));
  }

  const logout = document.getElementById("logout-btn");
  if (logout) {
    logout.addEventListener("click", async () => {
      await NS.api("/api/logout", { method: "POST" });
      location.href = "/login";
    });
  }
});
