"""HTML for the cf-ddns web UI (no external assets; works under a strict CSP)."""

from __future__ import annotations

import html


def esc(s: str) -> str:
    return html.escape(s or "", quote=True)


BASE_CSS = r"""
  :root {
    --bg: #f6f7f9; --panel: #fff; --text: #1d2330; --muted: #667085; --border: #e4e7ec;
    --accent: #f38020; --accent-text: #fff; --ok: #12805c; --warn: #b54708; --err: #c01048; --info: #175cd3;
    --input: #fff;
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #0f1218; --panel: #171b23; --text: #e6e8ec; --muted: #98a2b3; --border: #262c36;
            --ok: #32d583; --warn: #fdb022; --err: #f97066; --info: #84adff; --input: #0f1218; }
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; font: 14px/1.5 system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
  a { color: inherit; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }
  .muted { color: var(--muted); }
  button, .btn { font: inherit; font-weight: 600; border-radius: 8px; padding: 7px 14px; cursor: pointer; text-decoration: none;
                 border: 1px solid var(--border); background: var(--panel); color: var(--text); display: inline-block; }
  button.primary, .btn.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-text); }
  button.danger { background: var(--err); border-color: var(--err); color: #fff; }
  button.link { border: 0; background: none; padding: 2px 6px; font-weight: 500; color: var(--info); }
  button.link.danger { color: var(--err); background: none; }
  button:disabled { opacity: .6; cursor: progress; }
  input, select { font: inherit; color: var(--text); background: var(--input); border: 1px solid var(--border); border-radius: 8px; padding: 7px 10px; width: 100%; }
  input:focus, select:focus, button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; font-weight: 500; }
  .error { color: var(--err); }
"""

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
{{BASE_CSS}}
  header { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 24px;
           border-bottom: 1px solid var(--border); background: var(--panel); flex-wrap: wrap; }
  header h1 { font-size: 18px; margin: 0; display: flex; align-items: center; gap: 10px; }
  header h1::before { content: ""; width: 10px; height: 10px; border-radius: 50%; background: var(--accent); }
  .who { display: flex; align-items: center; gap: 10px; }
  .role { font-size: 11px; text-transform: uppercase; letter-spacing: .05em; font-weight: 700; padding: 2px 8px; border-radius: 999px;
          background: var(--bg); border: 1px solid var(--border); color: var(--muted); }
  main { max-width: 1150px; margin: 0 auto; padding: 24px; display: grid; gap: 20px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .card .label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
  .card .value { font-size: 18px; font-weight: 600; margin-top: 4px; word-break: break-all; font-variant-numeric: tabular-nums; }
  section { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  section h2 { font-size: 14px; margin: 0; padding: 10px 16px; border-bottom: 1px solid var(--border); display: flex;
               justify-content: space-between; align-items: center; gap: 12px; min-height: 50px; }
  .scroll { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th, td { text-align: left; padding: 9px 16px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  th { color: var(--muted); font-weight: 500; font-size: 12px; white-space: nowrap; }
  tr:last-child td { border-bottom: 0; }
  tr.zone td { background: var(--bg); font-weight: 600; font-size: 12px; color: var(--muted); padding-top: 6px; padding-bottom: 6px; }
  tr.off td { opacity: .55; }
  td.actions { white-space: nowrap; text-align: right; }
  td.nw { white-space: nowrap; }
  .pill { display: inline-block; padding: 0 8px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid currentColor; white-space: nowrap; }
  .src { display: inline-block; font-size: 11px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; padding: 0 6px;
         border-radius: 4px; background: var(--bg); color: var(--muted); border: 1px solid var(--border); }
  .src.ui { color: var(--info); border-color: currentColor; }
  .s-unchanged, .s-updated, .s-created { color: var(--ok); }
  .s-dry-run { color: var(--info); } .s-pending, .s-disabled { color: var(--muted); } .s-error { color: var(--err); }
  #logs { max-height: 320px; overflow: auto; padding: 8px 16px; font-family: ui-monospace, Menlo, monospace; font-size: 12px; }
  #logs div { white-space: pre-wrap; word-break: break-word; }
  .l-ERROR { color: var(--err); } .l-WARNING { color: var(--warn); } .l-DEBUG { color: var(--muted); }
  .banner { padding: 10px 16px; border-radius: 8px; border: 1px solid var(--err); color: var(--err); display: none; }
  .banner.notice { border-color: var(--warn); color: var(--warn); }
  dialog { border: 1px solid var(--border); border-radius: 12px; background: var(--panel); color: var(--text); padding: 0; width: min(520px, 94vw); }
  dialog::backdrop { background: rgba(10, 12, 16, .55); }
  dialog form { padding: 20px; display: grid; gap: 14px; }
  dialog h3 { margin: 0; font-size: 16px; }
  .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .check { display: flex; gap: 8px; align-items: center; font-size: 14px; color: var(--text); margin: 0; }
  .check input { width: auto; }
  .preview { font-size: 13px; color: var(--muted); }
  .dlg-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
  @media (max-width: 760px) { .hide-sm { display: none; } main { padding: 12px; } .row { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<header>
  <h1>{{TITLE}}</h1>
  <div class="who">
    <span id="syncstate" class="muted"></span>
    <button id="sync" class="primary" hidden>Sync now</button>
    <span id="user" class="muted"></span><span id="role" class="role" hidden></span>
    <a id="logout" class="btn" href="auth/logout" hidden>Sign out</a>
  </div>
</header>
<main>
  <div id="banner" class="banner"></div>
  <div id="notice" class="banner notice"></div>
  <div class="cards">
    <div class="card"><div class="label">Public IPv4</div><div class="value" id="ipv4">–</div></div>
    <div class="card"><div class="label">Public IPv6</div><div class="value" id="ipv6">–</div></div>
    <div class="card"><div class="label">Last sync</div><div class="value" id="last">–</div></div>
    <div class="card"><div class="label">Next sync</div><div class="value" id="next">–</div></div>
    <div class="card"><div class="label">Records</div><div class="value" id="count">–</div></div>
  </div>
  <section>
    <h2><span>DNS records <span class="muted" id="meta"></span></span><button id="add" class="primary" hidden>Add record</button></h2>
    <div class="scroll">
    <table>
      <thead><tr><th>Name</th><th>Type</th><th>Content</th><th class="hide-sm">Proxied</th><th>Status</th>
        <th class="hide-sm">Details</th><th class="hide-sm">Source</th><th></th></tr></thead>
      <tbody id="records"></tbody>
    </table>
    </div>
  </section>
  <section>
    <h2><span>Recent log</span></h2>
    <div id="logs"></div>
  </section>
</main>

<dialog id="dlg">
  <form id="recform" method="dialog">
    <h3 id="dlg-title">Add record</h3>
    <div class="row">
      <div><label for="f-name">Name</label><input id="f-name" placeholder="www, @, * or a full name" autocomplete="off" required></div>
      <div><label for="f-zone">Zone</label><input id="f-zone" list="zones" placeholder="auto-detect" autocomplete="off"><datalist id="zones"></datalist></div>
    </div>
    <div class="preview" id="f-preview"></div>
    <div class="row">
      <div><label for="f-proxied">Cloudflare proxy</label>
        <select id="f-proxied"><option value="">Default</option><option value="true">Proxied</option><option value="false">DNS only</option></select></div>
      <div><label for="f-ttl">TTL (seconds)</label><input id="f-ttl" type="number" min="1" max="86400" placeholder="default"></div>
    </div>
    <label class="check"><input id="f-enabled" type="checkbox" checked> Keep this record updated</label>
    <div class="error" id="f-error"></div>
    <div class="dlg-actions"><button type="button" id="f-cancel">Cancel</button><button type="submit" class="primary" id="f-save">Save</button></div>
  </form>
</dialog>

<dialog id="del">
  <form id="delform" method="dialog">
    <h3>Remove <code id="d-name"></code>?</h3>
    <div class="muted">cf-ddns will stop updating this record.</div>
    <label class="check"><input id="d-purge" type="checkbox"> Also delete it from Cloudflare (only entries cf-ddns created or that point at this IP)</label>
    <div class="error" id="d-error"></div>
    <div class="dlg-actions"><button type="button" id="d-cancel">Cancel</button><button type="submit" class="danger" id="d-ok">Remove</button></div>
  </form>
</dialog>

<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let me = null, status = null, zonesLoaded = false, editing = null, deleting = null;

function ago(iso) {
  if (!iso) return "never";
  const d = (Date.now() - new Date(iso).getTime()) / 1000;
  if (Math.abs(d) < 5) return "just now";
  const a = Math.abs(d), u = a < 60 ? [a, "s"] : a < 3600 ? [a / 60, "m"] : a < 86400 ? [a / 3600, "h"] : [a / 86400, "d"];
  const t = Math.round(u[0]) + u[1];
  return d >= 0 ? t + " ago" : "in " + t;
}
async function api(method, url, body) {
  const opts = {method, cache: "no-store", headers: {"X-Requested-With": "cf-ddns"}};
  if (body !== undefined) { opts.body = JSON.stringify(body); opts.headers["Content-Type"] = "application/json"; }
  const r = await fetch(url, opts);
  if (r.status === 401) { location.href = "auth/login?next=" + encodeURIComponent(location.pathname); throw new Error("signed out"); }
  let data = null; try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((data && (data.detail || data.error)) || ("HTTP " + r.status));
  return data;
}
const can = (p) => me && me.permissions.includes(p);
const canEdit = () => can("manage") && status && status.config.ui_records_enabled;

async function loadMe() {
  me = await api("GET", "api/me");
  $("user").textContent = me.method === "anonymous" ? "" : me.display_name;
  $("user").title = [me.email, me.groups.length ? "groups: " + me.groups.join(", ") : ""].filter(Boolean).join("\n");
  $("role").textContent = me.role; $("role").hidden = false;
  $("logout").hidden = !me.can_logout;
  $("sync").hidden = !can("sync");
  if (me.notice) { $("notice").textContent = me.notice; $("notice").style.display = "block"; }
}

function render() {
  const st = status, v = st.config.ip_versions;
  $("ipv4").textContent = v.includes(4) ? (st.ips.v4 || (st.ip_errors.v4 ? "lookup failed" : "–")) : "disabled";
  $("ipv6").textContent = v.includes(6) ? (st.ips.v6 || (st.ip_errors.v6 ? "lookup failed" : "–")) : "disabled";
  $("last").textContent = ago(st.last_sync); $("last").title = st.last_sync || "";
  $("next").textContent = st.syncing ? "running…" : ago(st.next_sync); $("next").title = st.next_sync || "";
  const names = new Set(st.records.map(r => r.name));
  const bad = new Set(st.records.filter(r => r.status === "error").map(r => r.name)).size;
  $("count").innerHTML = names.size + (bad ? ` <span class="s-error">(${bad} failing)</span>` : "");
  $("meta").textContent = `· every ${st.config.interval}s` + (st.config.dry_run ? " · DRY RUN" : "");
  $("syncstate").textContent = st.syncing ? "syncing…" : "";
  $("add").hidden = !canEdit();
  if (canEdit() && !st.config.storage_persistent) {
    $("notice").textContent = "UI-managed records are stored in memory only and will be lost on restart (" + st.config.storage + ").";
    $("notice").style.display = "block";
  }
  let html = "", zone = null;
  for (const r of st.records) {
    if (r.zone !== zone) { zone = r.zone; html += `<tr class="zone"><td colspan="8">${esc(zone || "zone not resolved yet")}</td></tr>`; }
    const by = r.meta && r.meta.updated_by ? `${r.source === "ui" ? "edited" : ""} by ${r.meta.updated_by} ${ago(r.meta.updated_at)}` : "";
    const actions = r.source === "ui" && canEdit() && r.type === (st.config.ip_versions.includes(4) ? "A" : "AAAA")
      ? `<button class="link" data-edit="${esc(r.name)}">Edit</button><button class="link danger" data-del="${esc(r.name)}">Remove</button>` : "";
    html += `<tr class="${r.enabled ? "" : "off"}"><td><code>${esc(r.name)}</code></td><td>${esc(r.type)}</td><td><code>${esc(r.content || "–")}</code></td>`
      + `<td class="hide-sm nw">${r.proxied ? "yes" : "no"}${r.proxied_setting === null ? ' <span class="muted">(default)</span>' : ""}</td>`
      + `<td><span class="pill s-${esc(r.status)}">${esc(r.status)}</span></td>`
      + `<td class="hide-sm muted" title="${esc(r.last_checked || "")}">${esc(r.message)}${r.last_changed ? " · changed " + esc(ago(r.last_changed)) : ""}</td>`
      + `<td class="hide-sm"><span class="src ${esc(r.source)}" title="${esc(r.source === "ui" ? "Added in the web UI " + by : "Defined in environment variables (read-only here)")}">${r.source === "ui" ? "UI" : "env"}</span></td>`
      + `<td class="actions">${actions}</td></tr>`;
  }
  $("records").innerHTML = html || `<tr><td colspan="8" class="muted">No records yet.${canEdit() ? " Use “Add record” to start." : ""}</td></tr>`;
}

async function refresh() {
  try {
    const [st, logs] = await Promise.all([api("GET", "api/status"), api("GET", "api/logs")]);
    status = st;
    $("banner").style.display = "none";
    render();
    const box = $("logs"), atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 4;
    box.innerHTML = logs.map(l => `<div class="l-${esc(l.level)}">${esc(l.time.replace("T", " ").replace("+00:00", "Z"))} ${esc(l.level.padEnd(7))} ${esc(l.message)}</div>`).join("");
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (e) {
    $("banner").textContent = "Cannot reach cf-ddns: " + e.message;
    $("banner").style.display = "block";
  }
}

function fqdn() {
  const n = $("f-name").value.trim().toLowerCase().replace(/\.$/, ""), z = $("f-zone").value.trim().toLowerCase().replace(/\.$/, "");
  if (!n) return "";
  if (!z) return n;
  if (n === "@") return z;
  return (n === z || n.endsWith("." + z)) ? n : n + "." + z;
}
function updatePreview() {
  const f = fqdn();
  $("f-preview").textContent = f ? "Record: " + f + (!$("f-zone").value.trim() ? " (zone detected automatically)" : "") : "";
}
async function loadZones() {
  if (zonesLoaded) return;
  try {
    const z = await api("GET", "api/zones");
    $("zones").innerHTML = z.zones.map(n => `<option value="${esc(n)}">`).join("");
    zonesLoaded = true;
  } catch (e) {}
}
function openEditor(rec) {
  editing = rec;
  $("dlg-title").textContent = rec ? "Edit " + rec.name : "Add record";
  $("f-name").value = rec ? rec.name : ""; $("f-zone").value = rec ? (rec.zone || "") : "";
  $("f-name").disabled = $("f-zone").disabled = !!rec;
  $("f-proxied").value = rec && rec.proxied_setting !== null ? String(rec.proxied_setting) : "";
  $("f-ttl").value = rec && rec.ttl_setting !== null ? rec.ttl_setting : "";
  $("f-enabled").checked = rec ? rec.enabled : true;
  $("f-error").textContent = "";
  const d = status ? status.config : null;
  $("f-proxied").options[0].text = "Default (" + (d && d.proxied_default ? "proxied" : "DNS only") + ")";
  $("f-ttl").placeholder = "default (" + (d && d.ttl_default !== 1 ? d.ttl_default : "auto") + ")";
  updatePreview(); loadZones();
  $("dlg").showModal();
  (rec ? $("f-proxied") : $("f-name")).focus();
}
$("f-name").addEventListener("input", updatePreview);
$("f-zone").addEventListener("input", updatePreview);
$("f-cancel").addEventListener("click", () => $("dlg").close());
$("recform").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const p = $("f-proxied").value, ttl = $("f-ttl").value.trim();
  const body = {proxied: p === "" ? null : p === "true", ttl: ttl === "" ? null : Number(ttl), enabled: $("f-enabled").checked};
  $("f-save").disabled = true; $("f-error").textContent = "";
  try {
    if (editing) await api("PUT", "api/records/" + encodeURIComponent(editing.name), body);
    else await api("POST", "api/records", {...body, name: $("f-name").value.trim(), zone: $("f-zone").value.trim() || null});
    $("dlg").close(); refresh(); setTimeout(refresh, 2500);
  } catch (e) { $("f-error").textContent = e.message; }
  finally { $("f-save").disabled = false; }
});

$("d-cancel").addEventListener("click", () => $("del").close());
$("delform").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("d-ok").disabled = true; $("d-error").textContent = "";
  try {
    await api("DELETE", "api/records/" + encodeURIComponent(deleting) + ($("d-purge").checked ? "?purge=1" : ""));
    $("del").close(); refresh();
  } catch (e) { $("d-error").textContent = e.message; }
  finally { $("d-ok").disabled = false; }
});

$("records").addEventListener("click", (ev) => {
  const b = ev.target.closest("button"); if (!b || !status) return;
  if (b.dataset.edit) openEditor(status.records.find(r => r.name === b.dataset.edit));
  if (b.dataset.del) { deleting = b.dataset.del; $("d-name").textContent = deleting; $("d-purge").checked = false; $("d-error").textContent = ""; $("del").showModal(); }
});
$("add").addEventListener("click", () => openEditor(null));
$("sync").addEventListener("click", async () => {
  $("sync").disabled = true;
  try { await api("POST", "api/sync"); } catch (e) { $("banner").textContent = e.message; $("banner").style.display = "block"; }
  setTimeout(() => { $("sync").disabled = false; refresh(); }, 1500);
});

loadMe().then(refresh).catch(e => { $("banner").textContent = e.message; $("banner").style.display = "block"; });
setInterval(() => { if (!$("dlg").open && !$("del").open) refresh(); }, 5000);
</script>
</body>
</html>
"""

LOGIN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in · {{TITLE}}</title>
<style>
{{BASE_CSS}}
  body { min-height: 100vh; display: grid; place-items: center; padding: 16px; }
  .box { width: min(380px, 100%); background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 28px; display: grid; gap: 16px; }
  h1 { font-size: 18px; margin: 0; display: flex; align-items: center; gap: 10px; }
  h1::before { content: ""; width: 10px; height: 10px; border-radius: 50%; background: var(--accent); }
  form { display: grid; gap: 12px; }
  .full { width: 100%; text-align: center; padding: 9px 14px; }
  .or { display: flex; align-items: center; gap: 10px; color: var(--muted); font-size: 12px; }
  .or::before, .or::after { content: ""; flex: 1; border-top: 1px solid var(--border); }
  .msg { padding: 8px 12px; border-radius: 8px; border: 1px solid currentColor; font-size: 13px; }
</style>
</head>
<body>
<div class="box">
  <h1>{{TITLE}}</h1>
  {{MESSAGE}}
  {{OIDC}}
  {{DIVIDER}}
  {{LOCAL}}
</div>
</body>
</html>
"""

MESSAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{HEADING}} · {{TITLE}}</title>
<style>
{{BASE_CSS}}
  body { min-height: 100vh; display: grid; place-items: center; padding: 16px; }
  .box { width: min(440px, 100%); background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 28px; display: grid; gap: 14px; }
  h1 { font-size: 18px; margin: 0; }
</style>
</head>
<body>
<div class="box">
  <h1>{{HEADING}}</h1>
  <div class="muted">{{MESSAGE}}</div>
  <div><a class="btn" href="{{LINK}}">{{LINK_TEXT}}</a></div>
</div>
</body>
</html>
"""


def _fill(template: str, **values: str) -> str:
    out = template.replace("{{BASE_CSS}}", BASE_CSS)
    for k, v in values.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def render_index(title: str) -> str:
    return _fill(INDEX_HTML, TITLE=esc(title))


def render_login(title: str, error: str, next_url: str, local: bool, oidc_name: str, logged_out: bool) -> str:
    message = ""
    if error:
        message = f'<div class="msg error" role="alert">{esc(error)}</div>'
    elif logged_out:
        message = '<div class="msg muted">You have been signed out.</div>'
    oidc = ""
    if oidc_name:
        from urllib.parse import quote

        oidc = f'<a class="btn primary full" href="/auth/oidc?next={esc(quote(next_url))}">Sign in with {esc(oidc_name)}</a>'
    local_form = ""
    if local:
        btn = "btn full" if oidc_name else "btn primary full"
        local_form = (
            '<form method="post" action="/auth/login">'
            f'<input type="hidden" name="next" value="{esc(next_url)}">'
            '<div><label for="u">Username</label><input id="u" name="username" autocomplete="username" required autofocus></div>'
            '<div><label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required></div>'
            f'<button class="{btn}" type="submit">Sign in</button>'
            "</form>"
        )
    divider = '<div class="or">or</div>' if oidc and local_form else ""
    return _fill(LOGIN_HTML, TITLE=esc(title), MESSAGE=message, OIDC=oidc, DIVIDER=divider, LOCAL=local_form)


def render_message(title: str, heading: str, message: str, link: str, link_text: str) -> str:
    return _fill(MESSAGE_HTML, TITLE=esc(title), HEADING=esc(heading), MESSAGE=esc(message), LINK=esc(link), LINK_TEXT=esc(link_text))
