/* FWX crew stations admin: approve or ignore new stations, name them, make keys for gateways and revoke them.
 * Built for a phone at the burn. Uses the same admin key as /admin (localStorage "fwx-admin-token").
 * A push for a new station links here as /admin/stations#s=<station id>.
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const ago = (iso) => {
    if (!iso) return "never";
    const m = (Date.now() - Date.parse(iso)) / 60e3;
    return m < 1 ? "just now" : m < 90 ? `${Math.round(m)} min ago` : m < 2880 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`;
  };
  const COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
  const v = (x, d = 0, u = "") => (x == null ? "–" : `${(+x).toFixed(d)}${u}`);
  let token = "", D = null, focus = null, map = null, marks = null;

  try {
    const h = location.hash.match(/t=([^&]+)/);
    if (h) { token = decodeURIComponent(h[1]); localStorage.setItem("fwx-admin-token", token); }
    token = token || localStorage.getItem("fwx-admin-token") || "";
  } catch (_) {}
  const fs = location.hash.match(/s=([^&]+)/);
  if (fs) focus = decodeURIComponent(fs[1]);

  function toast(msg) {
    const t = $("toast"); t.textContent = msg; t.hidden = false;
    clearTimeout(toast.t); toast.t = setTimeout(() => (t.hidden = true), 2600);
  }

  async function api(path, body) {
    const r = await fetch(path, {
      method: body ? "POST" : "GET", cache: "no-store",
      headers: { "X-Admin-Token": token, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (r.status === 404 && path.startsWith("/api/admin")) throw new Error("locked");
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.status);
    return r.json();
  }

  const grpName = (id) => (D.groups.find((g) => g.id === id) || {}).name || id;
  const gwLabel = (id) => (D.gateways.find((g) => g.id === id) || {}).label || id || "?";

  function wxGrid(r) {
    if (!r) return `<p class="muted">No readings kept.</p>`;
    const wd = r.wd != null ? COMPASS[Math.round(r.wd / 22.5) % 16] + " " : "";
    return `<div class="wx">
      <div><span>Temp</span><b>${v(r.temp, 1, "°")}</b></div>
      <div><span>RH</span><b>${v(r.rh, 0, "%")}</b></div>
      <div><span>Wind km/h</span><b>${wd}${v(r.ws)}</b></div>
      <div><span>Gust</span><b>${v(r.gust)}</b></div>
      <div><span>Rain 1 h</span><b>${v(r.rain1h, 1)}</b></div>
      <div><span>Battery</span><b>${v(r.batt, 2, " V")}</b></div></div>`;
  }

  function card(s) {
    const r = s.latest, pend = s.status === "pending";
    return `<div class="card ${pend ? "pending" : ""}${focus === s.id ? " hl" : ""}" id="c-${esc(s.id)}" data-id="${esc(s.id)}">
      <div class="top"><span class="id">${esc(s.name || s.sid)}</span>
        <span><span class="tag ${s.status}">${s.status}</span>${s.private ? ` <span class="tag private">private</span>` : ""}</span></div>
      <div class="muted">${s.name ? `${esc(s.sid)} · ` : ""}${esc(grpName(s.grp))} · via ${esc(gwLabel(s.gateway))} · last heard ${ago(s.last_seen)} · ${s.n24} readings in 24 h</div>
      <div class="muted">${s.lat != null ? `${(+s.lat).toFixed(5)}, ${(+s.lon).toFixed(5)}` : "no position"}${r ? ` · reading at ${new Date(r.t).toLocaleTimeString("en-CA", { hour: "2-digit", minute: "2-digit", hour12: false })}` : ""}
        ${s.lat != null ? ` · <a href="#" data-act="zoom">show on map</a>` : ""} · <a href="/station?ids=${encodeURIComponent("crew:" + s.id)}" target="_blank" rel="noopener">history</a></div>
      ${wxGrid(r)}
      ${pend ? `<input type="text" data-f="name" placeholder="Name it (e.g. Burn unit 4 north)" value="${esc(s.name || "")}">
        <div class="btns"><button class="go" data-act="approve">Approve</button><button class="danger" data-act="ignore">Ignore</button></div>`
        : `<details><summary>Edit</summary>
          <div class="row"><input type="text" data-f="name" placeholder="Name" value="${esc(s.name || "")}"><button class="small" data-act="rename">Save</button></div>
          <div class="btns">${s.status === "approved"
            ? `<button data-act="${s.private ? "public" : "private"}">${s.private ? "Make public" : "Make private"}</button><button class="danger" data-act="ignore">Ignore</button>`
            : `<button class="go" data-act="approve">Approve</button>`}</div></details>`}
    </div>`;
  }

  function render() {
    const pend = D.stations.filter((s) => s.status === "pending"), rest = D.stations.filter((s) => s.status !== "pending");
    $("pend-n").textContent = pend.length || ""; $("pend-n").hidden = !pend.length;
    $("pend-none").hidden = !!pend.length;
    $("pend").innerHTML = pend.map(card).join("");
    $("stns").innerHTML = rest.length ? rest.map(card).join("") : `<p class="muted">No approved or ignored stations yet.</p>`;

    $("gws").innerHTML = D.gateways.length ? D.gateways.map((g) => `<div class="gw${g.revoked ? " revoked" : ""}">
        <div><b>${esc(g.label)}</b> <span class="muted">${esc(grpName(g.grp))}</span><br>
        <span class="muted">${g.revoked ? `revoked ${ago(g.revoked)}` : `last post ${ago(g.last_seen)} · ${g.posts} posts`}</span></div>
        ${g.revoked ? "" : `<button class="small danger" data-gw="${esc(g.id)}">Revoke</button>`}</div>`).join("")
      : `<p class="muted">No gateways yet${D.groups.length ? "" : "; add a group first"}.</p>`;
    $("gw-grp").innerHTML = D.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
    $("gw-add-d").hidden = !D.groups.length;

    $("grps").innerHTML = D.groups.length ? D.groups.map((g) => `<div class="gw"><div><b>${esc(g.name)}</b><br>
        <span class="muted">${g.private ? "private: none of its stations are public" : "public: approved stations show on the map"}</span></div>
        <button class="small" data-grp="${esc(g.id)}" data-priv="${g.private ? 0 : 1}">${g.private ? "Make public" : "Make private"}</button></div>`).join("")
      : `<p class="muted">No groups yet. Make one for each crew or base that runs stations.</p>`;

    drawMap();
    if (focus) {
      const el = document.getElementById(`c-${focus}`);
      if (el) { el.scrollIntoView({ behavior: "smooth", block: "start" }); zoomTo(focus, false); }
      focus = null; history.replaceState(null, "", "/admin/stations");
    }
  }

  function drawMap() {
    if (!window.L) return;
    if (!map) {
      map = L.map("map", { zoomControl: true, attributionControl: true }).setView([49.8, -99.6], 8);
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 18, attribution: "© OpenStreetMap" }).addTo(map);
      marks = L.layerGroup().addTo(map);
    }
    marks.clearLayers();
    const pts = [];
    for (const s of D.stations) {
      if (s.lat == null || s.status === "ignored") continue;
      const col = s.status === "pending" ? "#b26a00" : s.private ? "#303f9f" : "#2e7d32";
      L.circleMarker([s.lat, s.lon], { radius: 9, color: "#fff", weight: 2, fillColor: col, fillOpacity: 0.95 })
        .bindTooltip(esc(s.name || s.sid)).on("click", () => document.getElementById(`c-${s.id}`)?.scrollIntoView({ behavior: "smooth" }))
        .addTo(marks);
      pts.push([s.lat, s.lon]);
    }
    $("map-note").textContent = pts.length ? "Orange: waiting · green: public · blue: private" : "No station positions yet.";
    if (pts.length && !drawMap.fitted) { map.fitBounds(pts, { padding: [30, 30], maxZoom: 13 }); drawMap.fitted = true; }
  }
  function zoomTo(id, scroll = true) {
    const s = D.stations.find((x) => x.id === id);
    if (map && s?.lat != null) { map.setView([s.lat, s.lon], 13); if (scroll) window.scrollTo({ top: $("map").getBoundingClientRect().top + scrollY - 70, behavior: "smooth" }); }
  }

  async function load() {
    try {
      D = await api("/api/admin/crew");
      $("locked").hidden = true; $("app").hidden = false;
      render();
    } catch (e) {
      if (e.message === "locked") { $("locked").hidden = false; $("app").hidden = true; }
      else toast(`Couldn't load: ${e.message}`);
    }
  }

  async function act(path, body, msg) {
    try { await api(path, body); if (msg) toast(msg); await load(); }
    catch (e) { toast(`Failed: ${e.message}`); }
  }

  document.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-act],[data-gw],[data-grp]");
    if (!b) return;
    ev.preventDefault();
    if (b.dataset.gw) {
      const g = D.gateways.find((x) => x.id === b.dataset.gw);
      if (!confirm(`Revoke ${g.label}? Its key stops working at once and can't be restored; make a new gateway to replace it.`)) return;
      b.disabled = true;
      return act("/api/admin/crew/revoke", { id: g.id }, `${g.label} revoked`);
    }
    if (b.dataset.grp) return act("/api/admin/crew/group-set", { id: b.dataset.grp, private: b.dataset.priv === "1" });
    const c = b.closest(".card"), id = c.dataset.id, name = c.querySelector("[data-f=name]")?.value.trim();
    const a = b.dataset.act;
    if (a === "zoom") return zoomTo(id);
    b.disabled = true;
    if (a === "approve") return act("/api/admin/crew/station", { id, status: "approved", ...(name ? { name } : {}) }, "Approved: it's on the map");
    if (a === "ignore") return act("/api/admin/crew/station", { id, status: "ignored" }, "Ignored: its readings will be refused");
    if (a === "rename") return act("/api/admin/crew/station", { id, name }, "Saved");
    if (a === "private" || a === "public") return act("/api/admin/crew/station", { id, private: a === "private" });
  });

  $("gw-add").onclick = async () => {
    const grp = $("gw-grp").value, label = $("gw-label").value.trim() || "gateway";
    try {
      const k = await api("/api/admin/crew/gateway", { group: grp, label });
      $("gw-label").value = ""; $("gw-add-d").open = false;
      const host = location.origin;
      $("newkey").innerHTML = `<div class="keybox"><b>Key for ${esc(k.label)}</b> — shown this once. Copy it into the gateway now.
        <code id="nk">${esc(k.key)}</code>
        <div class="btns"><button class="go" id="nk-copy">Copy key</button><button id="nk-done">Done, hide it</button></div>
        <details><summary>Test it</summary><pre>curl -X POST ${esc(host)}/api/ingest \\
  -H "Authorization: Bearer ${esc(k.key)}" \\
  -H "Content-Type: application/json" \\
  -d '{"readings":[{"station":"test-1","t":"${new Date().toISOString().slice(0, 19)}Z","lat":49.79,"lon":-99.63,"temp":-2,"rh":70,"ws":10}]}'</pre></details></div>`;
      $("nk-copy").onclick = async () => { try { await navigator.clipboard.writeText(k.key); toast("Key copied"); } catch (_) { toast("Select the key and copy it"); } };
      $("nk-done").onclick = () => { $("newkey").innerHTML = ""; };
      await load();
    } catch (e) { toast(`Failed: ${e.message}`); }
  };
  $("grp-add").onclick = () => { const name = $("grp-name").value.trim(); if (!name) return; $("grp-name").value = ""; act("/api/admin/crew/group", { name }, "Group added"); };
  $("tok-go").onclick = () => { token = $("tok").value.trim(); try { localStorage.setItem("fwx-admin-token", token); } catch (_) {} load(); };
  window.addEventListener("hashchange", () => { const m = location.hash.match(/s=([^&]+)/); if (m) { focus = decodeURIComponent(m[1]); load(); } });

  load();
  setInterval(() => { if (!document.hidden && !$("newkey").innerHTML && !document.activeElement?.matches?.("input")) load(); }, 30e3);
})();
