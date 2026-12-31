"""
MatchBot — Shell visual formal compartido (estilo ERP / Sistema Mostrador).
Barra lateral azul marino + topbar + tarjetas blancas. Lo usan todas las
páginas del panel para que todo se vea igual de formal.

Uso:
    from api import ui
    body = "<div class='mb-card'>...</div>"
    html = ui.shell(active="corte", title="Corte de caja",
                    subtitle="Cierre del día", body=body,
                    actions="<a class='mb-btn ghost' href='...'>Exportar</a>",
                    is_admin=True)
"""

# (key, icon, label, href, section)
NAV = [
    ("calendario", "📅", "Calendario", "/panel", ""),
    ("pos", "🛒", "Caja (mostrador)", "/panel/pos", "VENTAS"),
    ("corte", "💲", "Corte de caja", "/panel/corte", "VENTAS"),
    ("monederos", "💰", "Monederos", "/panel/monederos", "VENTAS"),
    ("productos", "📦", "Catálogo productos", "/panel/productos", "INVENTARIO"),
    ("conteo", "🔢", "Conteo físico", "/panel/conteo", "INVENTARIO"),
    ("precios", "🏷️", "Precios", "/panel/precios", "CONFIGURACIÓN"),
    ("festivos", "📆", "Festivos", "/panel/festivos", "CONFIGURACIÓN"),
    ("salon", "🏫", "Salón / clases", "/panel/salon", "CONFIGURACIÓN"),
    ("torneos", "🏆", "Torneos", "/panel/torneos", "CONFIGURACIÓN"),
    ("config", "⚙️", "Configuración", "/panel/config", "ADMIN"),
    ("usuarios", "👤", "Usuarios", "/panel/usuarios", "ADMIN"),
]

# Secciones que solo ve el superadmin
ADMIN_ONLY = {"config", "usuarios"}

# Qué puede ver cada rol (None = todo menos ADMIN_ONLY)
ROLE_ALLOWED = {
    "caja": {"calendario", "pos", "corte"},
}


def allowed_keys(role):
    """Keys de NAV visibles para el rol dado."""
    role = (role or "staff").lower()
    if role == "superadmin":
        return {k for k, *_ in NAV}
    if role in ROLE_ALLOWED:
        return set(ROLE_ALLOWED[role])
    # staff: todo menos admin
    return {k for k, *_ in NAV if k not in ADMIN_ONLY}


def can_access(role, key):
    return key in allowed_keys(role)


ROLE_LBL = {"superadmin": "Super admin", "staff": "Staff", "caja": "Cajero"}

THEME = """
:root{
  --navy:#17223f; --navy-2:#1e2b4d; --blue:#2563eb; --blue-d:#1d4ed8;
  --bg:#eef2f7; --card:#ffffff; --line:#e4e9f1; --ink:#172036; --muted:#7a869c;
  --green:#16a34a; --red:#dc2626; --amber:#b45309;
}
*{box-sizing:border-box}
body{font-family:-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;background:var(--bg);
  color:var(--ink);margin:0;line-height:1.45;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}
/* Layout */
.mb-shell{display:flex;min-height:100vh}
.mb-side{width:236px;flex:0 0 236px;background:var(--navy);color:#cdd6ea;position:sticky;top:0;align-self:flex-start;
  height:100vh;overflow-y:auto;padding:0 0 20px}
.mb-brand{display:flex;align-items:center;gap:10px;padding:18px 18px 14px;font-weight:800;color:#fff;font-size:18px}
.mb-brand .logo{width:34px;height:34px;border-radius:9px;background:linear-gradient(135deg,#2fa84a,#2563eb);
  display:flex;align-items:center;justify-content:center;font-size:18px}
.mb-biz{margin:4px 14px 10px;background:var(--blue);color:#fff;border-radius:10px;padding:11px 14px;font-weight:700;
  display:flex;justify-content:space-between;align-items:center;font-size:14px}
.mb-sec{color:#6b7797;font-size:10.5px;font-weight:800;letter-spacing:.8px;padding:14px 20px 5px}
.mb-nav a{display:flex;align-items:center;gap:11px;padding:10px 20px;font-size:14.5px;color:#c3cde3;font-weight:600}
.mb-nav a .ic{width:20px;text-align:center;font-size:15px}
.mb-nav a:hover{background:rgba(255,255,255,.06);color:#fff}
.mb-nav a.on{background:var(--blue);color:#fff}
.mb-side .foot{border-top:1px solid rgba(255,255,255,.1);margin-top:14px;padding:14px 20px 0;font-size:13px}
.mb-side .foot .u{font-weight:700;color:#fff} .mb-side .foot .r{color:#8794b2;font-size:11px;text-transform:uppercase;letter-spacing:.5px}
.mb-side .foot a{display:block;color:#aab6d2;padding:7px 0;font-size:13.5px}
.mb-side .foot a:hover{color:#fff}
/* Main */
.mb-main{flex:1;min-width:0;display:flex;flex-direction:column}
.mb-top{background:#fff;border-bottom:1px solid var(--line);padding:16px 26px;display:flex;justify-content:space-between;
  align-items:center;gap:12px;flex-wrap:wrap;position:sticky;top:0;z-index:20}
.mb-top h1{margin:0;font-size:20px;font-weight:800} .mb-top .sub{color:var(--muted);font-size:13.5px;margin-top:2px}
.mb-top .date{color:var(--muted);font-size:13px}
.mb-body{padding:22px 26px 48px;max-width:1240px;width:100%}
/* Cards */
.mb-card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin-bottom:18px;
  box-shadow:0 1px 3px rgba(23,32,54,.05)}
.mb-card h2{margin:0 0 4px;font-size:17px;font-weight:800}
.mb-card .ch{color:var(--muted);font-size:13px;margin-bottom:14px}
.mb-grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px} @media(max-width:860px){.mb-grid2{grid-template-columns:1fr}}
/* Buttons */
.mb-btn{display:inline-flex;align-items:center;gap:7px;background:var(--blue);color:#fff;border:0;border-radius:10px;
  padding:12px 18px;font-size:14.5px;font-weight:700;cursor:pointer}
.mb-btn:hover{background:var(--blue-d)} .mb-btn.block{width:100%;justify-content:center}
.mb-btn.ghost{background:#fff;color:var(--ink);border:1px solid var(--line)} .mb-btn.ghost:hover{background:#f6f8fc}
.mb-btn.green{background:var(--green)} .mb-btn.red{background:var(--red)}
.mb-btn:disabled{opacity:.5;cursor:not-allowed}
/* Tables */
.mb-tbl{width:100%;border-collapse:collapse}
.mb-tbl th{text-align:left;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.4px;
  font-weight:800;padding:10px 12px;border-bottom:1px solid var(--line)}
.mb-tbl td{padding:12px;border-bottom:1px solid var(--line);font-size:14.5px}
.mb-tbl tr:last-child td{border-bottom:0}
.mb-tbl .r{text-align:right} .mb-tbl .b{font-weight:800}
/* Rows / inputs */
.mb-row{display:flex;justify-content:space-between;align-items:center;padding:12px 0;border-bottom:1px solid var(--line)}
.mb-row:last-child{border-bottom:0}
.mb-in{width:100%;font-size:16px;padding:13px 14px;border:1px solid var(--line);border-radius:10px;background:#fff}
.mb-lbl{font-size:12.5px;font-weight:700;color:var(--muted);margin:14px 0 6px;display:block}
.mb-pill{display:inline-block;padding:4px 11px;border-radius:999px;font-size:12px;font-weight:800}
.mb-aviso{padding:12px 16px;border-radius:10px;margin-bottom:16px;font-weight:600}
.mb-aviso.ok{background:#e7f6ec;color:#15803d} .mb-aviso.err{background:#fdecec;color:#b91c1c}
.mb-muted{color:var(--muted)}
/* Mobile sidebar */
.mb-burger{display:none;background:none;border:0;font-size:22px;cursor:pointer;color:var(--ink)}
@media(max-width:820px){
  .mb-side{position:fixed;left:0;top:0;z-index:60;transform:translateX(-100%);transition:transform .2s;box-shadow:0 0 40px rgba(0,0,0,.3)}
  .mb-shell.open .mb-side{transform:translateX(0)}
  .mb-burger{display:block}
  .mb-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:55}
  .mb-shell.open .mb-backdrop{display:block}
}
@media print{ .mb-side,.mb-top{display:none} .mb-body{padding:0} .mb-card{box-shadow:none;border:1px solid #ccc} }
"""


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def reskin(active, title, legacy_html, subtitle="", is_admin=False,
           user="Admin", actions="", biz="Club Pádel Victoria", role=None, date_str=""):
    """Envuelve una página 'legacy' (con su propio <header> verde) en el shell azul.
    Extrae su <style> y su <body>, quita el header viejo y lo mete en la barra lateral."""
    import re
    styles = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", legacy_html, re.S))
    # Quitar reglas que chocan con el shell (body, header, .wrap)
    for sel in (r"body", r"header\s+h1", r"header\s+a", r"header"):
        styles = re.sub(sel + r"\s*\{[^{}]*\}", "", styles)
    styles = re.sub(r"\.wrap\s*\{[^{}]*\}", ".wrap{width:100%}", styles)
    m = re.search(r"<body[^>]*>(.*)</body>", legacy_html, re.S)
    inner = m.group(1) if m else legacy_html
    inner = re.sub(r"<header.*?</header>", "", inner, flags=re.S)
    # Separar <script> para pasarlos como extra_js
    scripts = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", inner, re.S))
    inner = re.sub(r"<script[^>]*>.*?</script>", "", inner, flags=re.S)
    return shell(active=active, title=title, subtitle=subtitle, body=inner,
                 actions=actions, is_admin=is_admin, user=user, biz=biz, role=role,
                 extra_css=styles, extra_js=scripts, date_str=date_str)


def shell(active="", title="", subtitle="", body="", actions="",
          is_admin=False, biz="Club Pádel Victoria", user="Admin", role=None,
          extra_css="", extra_js="", date_str=""):
    # Rol efectivo (compat: is_admin => superadmin si no se pasó rol)
    role_key = (role or ("superadmin" if is_admin else "staff")).lower()
    allowed = allowed_keys(role_key)
    role_lbl = ROLE_LBL.get(role_key, role_key.title())
    # Barra lateral
    nav_html = ""
    cur_sec = None
    for key, ic, label, href, sec in NAV:
        if key not in allowed:
            continue
        if sec != cur_sec:
            if sec:
                nav_html += f'<div class="mb-sec">{sec}</div>'
            cur_sec = sec
        on = " on" if key == active else ""
        nav_html += f'<a href="{href}" class="{on.strip()}"><span class="ic">{ic}</span>{_esc(label)}</a>'
    acts = f'<div class="acts">{actions}</div>' if actions else ""
    date_html = f'<span class="date">{_esc(date_str)}</span>' if date_str else ""
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>{_esc(title)} — MatchBot</title>
<style>{THEME}
{extra_css}
.mb-top .acts{{display:flex;gap:10px;align-items:center}}
</style></head><body>
<div class="mb-shell" id="shell">
  <div class="mb-backdrop" onclick="mbToggle()"></div>
  <aside class="mb-side">
    <div class="mb-brand"><span class="logo">🎾</span> MatchBot</div>
    <div class="mb-biz"><span>{_esc(biz)}</span><span>▾</span></div>
    <nav class="mb-nav">{nav_html}</nav>
    <div class="foot">
      <div class="u">{_esc(user)}</div><div class="r">{_esc(role_lbl)}</div>
      <a href="/panel">← Ir al calendario</a>
      <a href="/panel/logout">⎋ Cerrar sesión</a>
    </div>
  </aside>
  <main class="mb-main">
    <header class="mb-top">
      <div style="display:flex;align-items:center;gap:12px">
        <button class="mb-burger" onclick="mbToggle()">☰</button>
        <div><h1>{_esc(title)}</h1>{f'<div class="sub">{_esc(subtitle)}</div>' if subtitle else ''}</div>
      </div>
      <div style="display:flex;gap:14px;align-items:center">{acts}{date_html}</div>
    </header>
    <div class="mb-body">
      {body}
    </div>
  </main>
</div>
<script>
function mbToggle(){{document.getElementById('shell').classList.toggle('open');}}
{extra_js}
</script>
</body></html>"""
