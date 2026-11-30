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
    if (!r.ok) {
      // A code names a translated text (err.<code>); the server's own words
      // are English and only the fallback.
      const key = data.code ? "err." + data.code : null;
      const e = new Error((key && this.dict[key]) || data.error || `HTTP ${r.status}`);
      e.code = data.code;
      throw e;
    }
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
  const el = (tag, cls, text) => {
    const e = document.createElement(tag); if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text; return e;
  };
  // Several people can have a run; they go through the queue one after the
  // other, so only the first unfinished one moves - the others wait.
  function block(r, named) {
    const pct = Math.round(100 * (r.checked || 0) / r.total);
    const wrap = el("div", "progress-wrap active" + (r.finished ? " done" : r.stalled ? " err" : ""));
    wrap.style.margin = "0";
    const head = el("div", "progress-head");
    const status = tr(r.finished ? "run.finished" : "run.status",
      { n: fmt(r.checked), total: fmt(r.total) });
    head.appendChild(el("span", "", (named ? (r.account || r.user) + " · " : "") + status));
    head.appendChild(el("span", "progress-pct", pct + "%"));
    const bar = el("div", "bar"); const i = el("i"); i.style.width = pct + "%"; bar.appendChild(i);
    const parts = [tr("run.loaded", { n: fmt(r.loaded) })];
    if (r.missing) parts.push(tr("run.missing", { n: fmt(r.missing) }));
    if (r.stalled) {
      parts.unshift(tr("run.stalled", { p: r.done_packages, total: r.packages }));
    } else if (r.waiting) {
      parts.unshift(tr("run.waiting", { total: r.packages }));
    } else if (!r.finished) {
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
    wrap.appendChild(head); wrap.appendChild(bar);
    wrap.appendChild(el("p", "hint", parts.join(" · ")));
    wrap.lastChild.style.margin = "0.7rem 0 0";
    return wrap;
  }
  async function tick() {
    clearTimeout(timer);
    let runs = [];
    try { runs = (await NS.api("/api/discover/run")).runs || []; } catch (e) { /* offline */ }
    runs = runs.filter((r) => r.total);
    root.innerHTML = "";
    root.classList.toggle("active", runs.length > 0);
    const named = new Set(runs.map((r) => (r.account || r.user || "").toLowerCase())).size > 1;
    runs.forEach((r, n) => {
      const b = block(r, named);
      if (n) b.style.marginTop = "1.2rem";
      root.appendChild(b);
    });
    const moving = runs.some((r) => !r.finished && !r.stalled);
    timer = setTimeout(tick, moving ? 15000 : 60000);
  }
  tick();
  document.addEventListener("ns:lang", tick);
  document.addEventListener("ns:runs", tick);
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
