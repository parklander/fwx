/* Crew station history: readings over a range as stacked charts sharing one time axis and one crosshair,
 * with the forecast at the station's position for comparison (single station), several stations side by side,
 * and a CSV of every reading. URL: /station?ids=crew:<group>:<station>[,…]&range=24h|3d|7d|30d  or &from=…&to=…
 * If this browser holds the admin key (from /admin), pending and private stations can be viewed too.
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
  const PAL = ["#c0392b", "#1f77b4", "#2a9d8f", "#e09f3e", "#6a4c93", "#3d5a80", "#d1495b", "#588157"];
  const ONE = { temp: "#c0392b", rh: "#1f77b4", ws: "#1d2329", gust: "#e07a1f", wd: "#1d2329", rain: "#2a7fbf", batt: "#588157" };
  const FC = "#8a949c";
  const RANGES = { "24h": 24, "3d": 72, "7d": 168, "30d": 720 };
  const fmtT = (ms, o) => new Date(ms).toLocaleString("en-CA", { hour12: false, ...o });
  const n0 = (v) => (v == null ? "–" : Math.round(v)), n1 = (v) => (v == null ? "–" : (+v).toFixed(1));
  const ms = (iso) => Date.parse(iso);

  let token = "";
  try { token = localStorage.getItem("fwx-admin-token") || ""; } catch (_) {}
  const q = new URLSearchParams(location.search);
  let ids = (q.get("ids") || q.get("id") || "").split(",").filter(Boolean);
  let range = q.get("range") || (q.get("from") ? "custom" : "24h");
  let cFrom = q.get("from"), cTo = q.get("to");
  let D = null, showFc = true, panels = [], T0 = 0, T1 = 0;

  async function api(path, raw) {
    const r = await fetch(path, { cache: "no-store", headers: token ? { "X-Admin-Token": token } : {} });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.status);
    return raw ? r : r.json();
  }
  function rangeParams() {
    if (range === "custom" && cFrom && cTo) return { from: new Date(cFrom).toISOString(), to: new Date(cTo).toISOString() };
    const to = new Date(), from = new Date(to - (RANGES[range] || 24) * 3600e3);
    return { from: from.toISOString(), to: to.toISOString() };
  }
  function syncUrl() {
    const p = new URLSearchParams({ ids: ids.join(",") });
    if (range === "custom") { p.set("from", cFrom); p.set("to", cTo); } else p.set("range", range);
    history.replaceState(null, "", `/station?${p}`);
  }

  async function load() {
    if (!ids.length) { $("title").textContent = "No station chosen"; $("charts").innerHTML = `<div class="empty">Open a crew station's history from its map popup.</div>`; return; }
    syncUrl();
    document.querySelectorAll("#chips button").forEach((b) => b.classList.toggle("on", b.dataset.r === range));
    $("custom").hidden = range !== "custom";
    if (range === "custom" && !(cFrom && cTo)) return;
    $("charts").innerHTML = `<div class="empty">Loading…</div>`;
    const p = rangeParams();
    try {
      D = await api(`/api/crew/history?${new URLSearchParams({ ids: ids.join(","), ...p })}`);
    } catch (e) {
      $("title").textContent = "Station history"; $("charts").innerHTML = `<div class="empty">Couldn't load: ${esc(e.message)}</div>`; return;
    }
    T0 = ms(D.from); T1 = ms(D.to);
    head(); stats(); draw(); loadPicker();
  }

  function head() {
    const S = D.stations;
    $("title").textContent = S.length === 1 ? S[0].name : `${S.length} stations`;
    $("who").innerHTML = S.map((s, i) => `<span>${S.length > 1 ? `<i class="sw" style="background:${PAL[i % PAL.length]}"></i>` : ""}<b>${S.length > 1 ? esc(s.name) : ""}</b>
      <span class="muted">${S.length > 1 ? "" : `${esc(s.sid)} · `}${esc(s.owner)}${s.status !== "approved" ? ` · <b>${esc(s.status)}</b>` : ""}${s.private ? " · private" : ""}
      · last heard ${s.last_seen ? fmtT(ms(s.last_seen), { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "–"}</span>
      ${S.length > 1 ? `<button class="x" data-rm="${esc(s.id)}" title="Remove">×</button>` : ""}</span>`).join("");
    $("prov").hidden = false;
    $("fc-l").hidden = S.length !== 1 || !D.forecast || !D.forecast.t?.length;
    const b = S.find((s) => s.bucket_min)?.bucket_min;
    $("note").innerHTML = [
      b ? `So many readings that the charts show ${b}-minute steps: mean temperature, RH and wind, the highest gust and the lowest RH in each step. The CSV has every reading.` : "",
      D.forecast?.t?.length && S.length === 1 ? `Dashed grey: the ${esc(D.forecast.model)} forecast for this position (hourly; Open-Meteo keeps only yesterday onward)${D.forecast.stale ? ", from an older fetch" : ""}.` : "",
      `Times are ${Intl.DateTimeFormat().resolvedOptions().timeZone}.`].filter(Boolean).join(" ");
  }

  function stats() {
    const S = D.stations;
    const at = (r) => fmtT(ms(r.t), { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    const ext = (rows, k, f) => rows.filter((r) => r[k] != null).reduce((a, r) => (!a || f(r[k], a[k]) ? r : a), null);
    $("stats").innerHTML = S.map((s, i) => {
      const R = s.rows; if (!R.length) return `<div><span>${esc(s.name)}</span><b>No readings in this range</b></div>`;
      const hi = ext(R, "temp", (a, b) => a > b), lo = ext(R, "temp", (a, b) => a < b);
      const rk = s.bucket_min ? "rh_min" : "rh", dry = ext(R, rk, (a, b) => a < b);
      const gk = R.some((r) => r.gust != null) ? "gust" : "ws", gu = ext(R, gk, (a, b) => a > b);
      const wet = ext(R, "rain1h", (a, b) => a > b);
      const tag = S.length > 1 ? `<i class="sw" style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${PAL[i % PAL.length]};margin-right:4px"></i>${esc(s.name)} · ` : "";
      return `<div><span>${tag}High / low</span><b>${n1(hi?.temp)}° / ${n1(lo?.temp)}°</b><small>${hi ? at(hi) : ""}</small></div>
        <div><span>${tag}Lowest RH</span><b>${n0(dry?.[rk])}%</b><small>${dry ? at(dry) : ""}</small></div>
        <div><span>${tag}Strongest ${gk === "gust" ? "gust" : "wind"}</span><b>${n0(gu?.[gk])} km/h</b><small>${gu ? at(gu) : ""}</small></div>
        <div><span>${tag}Wettest hour</span><b>${n1(wet?.rain1h)} mm</b><small>${R.length} ${s.bucket_min ? `${s.bucket_min}-min steps` : "readings"}</small></div>`;
    }).join("");
  }

  // ---- charts --------------------------------------------------------------------------------------------
  function gapMs(rows, bucket) {
    if (rows.length < 3) return 3600e3;
    const d = []; for (let i = 1; i < rows.length; i++) d.push(ms(rows[i].t) - ms(rows[i - 1].t));
    d.sort((a, b) => a - b);
    return Math.max(d[d.length >> 1] * 3, (bucket || 0) * 2.5 * 60e3, 20 * 60e3);
  }
  function niceTicks(lo, hi, n = 4) {
    const span = hi - lo || 1, step0 = span / n, mag = 10 ** Math.floor(Math.log10(step0));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= step0);
    const out = []; for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(6));
    return out;
  }
  function timeTicks(W) {
    const span = T1 - T0, target = Math.max(3, Math.floor(W / 70));
    const hrs = [1, 2, 3, 6, 12, 24, 48, 96, 168].find((h) => span / (h * 3600e3) <= target) || 168;
    const out = [], d = new Date(T0); d.setMinutes(0, 0, 0);
    if (hrs >= 24) d.setHours(0); else d.setHours(Math.ceil(d.getHours() / hrs) * hrs);
    for (let t = d.getTime(); t <= T1; ) {
      if (t >= T0) out.push(t);
      const n = new Date(t); hrs >= 24 ? n.setDate(n.getDate() + hrs / 24) : n.setHours(n.getHours() + hrs); t = n.getTime();
    }
    return { out, hrs };
  }

  function makePanel(def, W) {
    const H = def.h || (W < 600 ? 120 : 150), L = 34, R = 10, Tp = 6, B = 18;
    const x = (t) => L + ((t - T0) / (T1 - T0)) * (W - L - R);
    let lo = Infinity, hi = -Infinity;
    for (const s of def.series) for (const p of s.pts) if (p[1] != null) { lo = Math.min(lo, p[1]); hi = Math.max(hi, p[1]); }
    if (!isFinite(lo)) return null;
    if (def.min != null) lo = Math.min(lo, def.min); if (def.max != null) hi = Math.max(hi, def.max);
    if (def.floor != null) lo = Math.max(lo, def.floor); if (def.ceil != null) hi = Math.min(hi, def.ceil);
    if (hi - lo < (def.minSpan || 1)) { const m = (hi + lo) / 2; lo = m - (def.minSpan || 1) / 2; hi = m + (def.minSpan || 1) / 2; if (def.floor != null && lo < def.floor) { hi += def.floor - lo; lo = def.floor; } }
    const pad = (hi - lo) * 0.06; if (def.floor == null || lo > def.floor) lo -= pad; hi += pad;
    const ticks = def.ticks || niceTicks(lo, hi);
    if (def.ticks) { lo = def.ticks[0]; hi = def.ticks[def.ticks.length - 1]; }
    const y = (v) => Tp + (1 - (v - lo) / (hi - lo)) * (H - Tp - B);
    const g = [];
    for (const v of ticks) g.push(`<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)"/><text x="${L - 4}" y="${y(v) + 3.5}" text-anchor="end">${def.tickFmt ? def.tickFmt(v) : v}</text>`);
    const { out: tt, hrs } = timeTicks(W);
    for (const t of tt) {
      const midnight = new Date(t).getHours() === 0;
      g.push(`<line x1="${x(t)}" x2="${x(t)}" y1="${Tp}" y2="${H - B}" stroke="${midnight ? "#cfd6db" : "var(--grid)"}"/>`);
      const lab = midnight || hrs >= 24 ? fmtT(t, { weekday: "short", day: "numeric" }) : fmtT(t, { hour: "2-digit", minute: "2-digit" });
      g.push(`<text x="${x(t)}" y="${H - 5}" text-anchor="middle"${midnight ? ' style="font-weight:600"' : ""}>${lab}</text>`);
    }
    for (const s of def.series) {
      const pts = s.pts.filter((p) => p[1] != null && p[0] >= T0 - 3600e3 && p[0] <= T1 + 3600e3);
      if (s.kind === "dots") {
        for (const [t, v] of pts) g.push(`<circle cx="${x(t).toFixed(1)}" cy="${y(v).toFixed(1)}" r="${s.r || 1.8}" fill="${s.color}" opacity="${s.op || 0.85}"/>`);
      } else if (s.kind === "bars") {
        const bw = Math.max(1.5, ((W - L - R) * (s.stepMs || 600e3)) / (T1 - T0) - 0.5);
        for (const [t, v] of pts) if (v > 0) g.push(`<rect x="${(x(t) - bw / 2).toFixed(1)}" y="${y(v).toFixed(1)}" width="${bw.toFixed(1)}" height="${(y(lo) - y(v)).toFixed(1)}" fill="${s.color}" opacity=".8"/>`);
      } else {
        let d = "", prev = null;
        for (const [t, v] of pts) { d += `${prev == null || t - prev > s.gap ? "M" : "L"}${x(t).toFixed(1)},${y(v).toFixed(1)}`; prev = t; }
        if (d) g.push(`<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${s.w || 1.6}"${s.dash ? ' stroke-dasharray="4 3"' : ""} stroke-linejoin="round"/>`);
      }
    }
    const svg = `<svg viewBox="0 0 ${W} ${H}" height="${H}" data-p="${def.key}">${g.join("")}
      <line class="xh" x1="0" x2="0" y1="${Tp}" y2="${H - B}" stroke="#1d2329" stroke-width="1" visibility="hidden"/></svg>`;
    return { def, svg, x, L, R, W };
  }

  function draw() {
    const S = D.stations, multi = S.length > 1, W = Math.max(300, $("charts").clientWidth || 600);
    const F = !multi && showFc && D.forecast?.t?.length ? D.forecast : null;
    const fpts = (k) => (F ? F.t.map((t, i) => [ms(t), F[k][i]]) : []);
    const ser = (k, opts = {}) => S.map((s, i) => ({
      pts: s.rows.map((r) => [ms(r.t), r[k]]), color: multi ? PAL[i % PAL.length] : opts.color, gap: gapMs(s.rows, s.bucket_min), ...opts,
      ...(multi ? { color: PAL[i % PAL.length] } : {}),
    }));
    const anyK = (k) => S.some((s) => s.rows.some((r) => r[k] != null));
    const defs = [
      { key: "temp", title: "Temperature", unit: "°C", minSpan: 4, series: [...(F ? [{ pts: fpts("temp"), color: FC, dash: 1, gap: 7200e3 }] : []), ...ser("temp", { color: ONE.temp })] },
      { key: "rh", title: "Relative humidity", unit: "%", floor: 0, ceil: 100, minSpan: 20, series: [...(F ? [{ pts: fpts("rh"), color: FC, dash: 1, gap: 7200e3 }] : []), ...ser("rh", { color: ONE.rh })] },
      { key: "ws", title: multi ? "Wind" : "Wind and gusts", unit: "km/h", floor: 0, minSpan: 10, series: [
        ...(F ? [{ pts: fpts("ws"), color: FC, dash: 1, gap: 7200e3 }] : []),
        ...(multi ? [] : ser("gust", { color: ONE.gust, kind: "dots", r: 1.6 })), ...ser("ws", { color: ONE.ws })] },
      { key: "wd", title: "Wind direction", unit: "from", h: W < 600 ? 90 : 105, ticks: [0, 90, 180, 270, 360], tickFmt: (v) => ["N", "E", "S", "W", "N"][v / 90],
        series: [...(F ? [{ pts: fpts("wd"), color: FC, kind: "dots", r: 1.4, op: 0.6 }] : []), ...ser("wd", { color: ONE.wd, kind: "dots", r: 1.7 })] },
      ...(anyK("rain1h") ? [{ key: "rain1h", title: "Rain, last hour", unit: "mm", floor: 0, minSpan: 1, h: W < 600 ? 80 : 95,
        series: ser("rain1h", { color: ONE.rain, kind: multi ? "line" : "bars", stepMs: (S[0].bucket_min || 10) * 60e3 }) }] : []),
      ...(anyK("batt") ? [{ key: "batt", title: "Battery", unit: "V", minSpan: 0.4, h: W < 600 ? 70 : 85, series: ser("batt", { color: ONE.batt, w: 1.2 }) }] : []),
    ];
    panels = defs.map((d) => makePanel(d, W)).filter(Boolean);
    $("charts").innerHTML = panels.length ? panels.map((p) => `<div class="panel"><h3>${p.def.title} <i>${p.def.unit}</i></h3>${p.svg}</div>`).join("")
      : `<div class="empty">No readings in this range.</div>`;
    document.querySelectorAll("#charts svg").forEach((svg) => {
      const move = (ev) => {
        const r = svg.getBoundingClientRect(), p = panels[0];
        const px = ((ev.clientX - r.left) / r.width) * p.W;
        const t = T0 + ((px - p.L) / (p.W - p.L - p.R)) * (T1 - T0);
        if (t < T0 || t > T1) return;
        cross(t);
      };
      svg.addEventListener("pointermove", move);
      svg.addEventListener("pointerdown", move);
    });
  }

  function nearest(rows, t, tol) {
    let best = null, bd = Infinity;
    let lo = 0, hi = rows.length - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (ms(rows[m].t) < t) lo = m + 1; else hi = m; }
    for (const i of [lo - 1, lo]) { const r = rows[i]; if (r) { const d = Math.abs(ms(r.t) - t); if (d < bd) { bd = d; best = r; } } }
    return bd <= tol ? best : null;
  }
  function cross(t) {
    const p0 = panels[0], X = p0.x(t);
    document.querySelectorAll("#charts .xh").forEach((l) => { l.setAttribute("x1", X); l.setAttribute("x2", X); l.setAttribute("visibility", "visible"); });
    const S = D.stations, multi = S.length > 1;
    const parts = S.map((s, i) => {
      const r = nearest(s.rows, t, gapMs(s.rows, s.bucket_min) / 2);
      const sw = multi ? `<i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${PAL[i % PAL.length]};margin-right:4px"></i>` : "";
      if (!r) return `<span class="r">${sw}${multi ? esc(s.name) + ": " : ""}no reading</span>`;
      const wd = r.wd != null ? COMPASS[Math.round(r.wd / 22.5) % 16] + " " : "";
      return `<span class="r">${sw}${multi ? esc(s.name) + ": " : ""}<b>${n1(r.temp)}°</b> · RH <b>${n0(r.rh)}%</b>${r.rh_min != null && s.bucket_min ? ` (min ${n0(r.rh_min)})` : ""} · ${wd}<b>${n0(r.ws)}</b>${r.gust != null ? ` g${n0(r.gust)}` : ""} km/h${r.rain1h ? ` · ${n1(r.rain1h)} mm` : ""}</span>`;
    });
    if (!multi && showFc && D.forecast?.t?.length) {
      const F = D.forecast, rows = F.t.map((tt, i) => ({ t: tt, i }));
      const f = nearest(rows, t, 1800e3);
      if (f) parts.push(`<span class="r" style="color:${FC}">Forecast ${n1(F.temp[f.i])}° · RH ${n0(F.rh[f.i])}% · ${n0(F.ws[f.i])} g${n0(F.gust[f.i])} km/h</span>`);
    }
    $("readout").innerHTML = `<span class="t">${fmtT(t, { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span>${parts.join("")}`;
  }

  // ---- controls ----------------------------------------------------------------------------------------
  async function loadPicker() {
    try {
      const j = await api("/api/crew/stations");
      const others = j.stations.filter((s) => !ids.includes(s.id));
      $("cmp").hidden = !others.length || ids.length >= 8;
      $("cmp").innerHTML = `<option value="">+ Compare…</option>` + others.map((s) => `<option value="${esc(s.id)}">${esc(s.name)} · ${esc(s.owner)}</option>`).join("");
    } catch (_) { $("cmp").hidden = true; }
  }
  $("cmp").onchange = () => { const v = $("cmp").value; if (v && !ids.includes(v)) { ids.push(v); load(); } };
  $("who").onclick = (e) => { const b = e.target.closest("[data-rm]"); if (b) { ids = ids.filter((x) => x !== b.dataset.rm); load(); } };
  $("chips").onclick = (e) => {
    const b = e.target.closest("button"); if (!b) return;
    range = b.dataset.r;
    if (range === "custom") {
      const p = rangeParams(), loc = (iso) => { const d = new Date(iso); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
      if (!$("c-from").value) $("c-from").value = loc(D ? D.from : p.from);
      if (!$("c-to").value) $("c-to").value = loc(D ? D.to : p.to);
      document.querySelectorAll("#chips button").forEach((x) => x.classList.toggle("on", x === b));
      $("custom").hidden = false; return;
    }
    load();
  };
  $("c-go").onclick = () => { cFrom = $("c-from").value; cTo = $("c-to").value; if (cFrom && cTo) load(); };
  $("fc").onchange = () => { showFc = $("fc").checked; draw(); };
  $("csv").onclick = async () => {
    const b = $("csv"); b.disabled = true; const was = b.textContent; b.textContent = "Preparing…";
    try {
      const r = await api(`/api/crew/history.csv?${new URLSearchParams({ ids: ids.join(","), ...rangeParams() })}`, true);
      const blob = await r.blob(), name = (r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || "fwx-stations.csv";
      const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(blob), download: name });
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    } catch (e) { alert(`CSV failed: ${e.message}`); }
    b.disabled = false; b.textContent = was;
  };
  let rz; window.addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => D && draw(), 150); });
  if (range === "custom" && cFrom) { const loc = (iso) => { const d = new Date(iso); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); }; $("c-from").value = loc(cFrom); $("c-to").value = loc(cTo); cFrom = $("c-from").value; cTo = $("c-to").value; }
  load();
})();
