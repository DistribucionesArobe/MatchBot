"""
MatchBot — Clases / Salón por profesor, con link para alumnos.

Modelo:
  - El club da de alta a cada PROFESOR (nombre, teléfono, precio por clase).
    Cada profesor tiene un LINK propio (/clase/{slug}) que comparte con sus
    alumnos.
  - El ALUMNO entra por ese link, reserva su clase (bloques de 1 h) y ve su
    cuenta: clases tomadas, cuánto lleva y cuánto ha pagado (saldo).
  - El club registra los pagos de cada alumno.

Datos:
  - salon_teachers  : profesores (slug único)
  - salon_classes   : cada clase (profesor, alumno, cuándo, horas, cargo)
  - salon_payments  : pagos por alumno
La clase también bloquea el espacio 'Salón' en bookings_mirror.
"""
import logging
import os
import secrets
from datetime import datetime, timedelta

from db.database import execute
from api import mirror, local_availability as la

logger = logging.getLogger("matchbot.salon")

OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
COURT = "Salón"
BASE = os.getenv("PUBLIC_BASE_URL", "https://matchbot.live")


def _p10(phone):
    d = "".join(c for c in (phone or "") if c.isdigit())
    return d[-10:] if len(d) >= 10 else d


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def ensure_tables():
    execute("""CREATE TABLE IF NOT EXISTS salon_teachers (
        id SERIAL PRIMARY KEY, name TEXT, phone10 TEXT UNIQUE, rate NUMERIC(10,2) DEFAULT 0,
        slug TEXT UNIQUE, pkey TEXT, active BOOLEAN DEFAULT TRUE, created_at TIMESTAMP DEFAULT NOW())""")
    # Columnas que pudieron faltar en tablas creadas por versiones previas
    for col, ddl in (("slug", "TEXT"), ("pkey", "TEXT"), ("rate", "NUMERIC(10,2) DEFAULT 0"),
                     ("active", "BOOLEAN DEFAULT TRUE")):
        try:
            execute(f"ALTER TABLE salon_teachers ADD COLUMN IF NOT EXISTS {col} {ddl}")
        except Exception:
            pass
    execute("""CREATE TABLE IF NOT EXISTS salon_classes (
        id SERIAL PRIMARY KEY, prof10 TEXT, alumno10 TEXT, alumno_name TEXT,
        start_utc TIMESTAMP, hours NUMERIC(4,1) DEFAULT 1, charge NUMERIC(10,2) DEFAULT 0,
        club_charge NUMERIC(10,2) DEFAULT 0, match_id TEXT, created_at TIMESTAMP DEFAULT NOW())""")
    try:
        execute("ALTER TABLE salon_classes ADD COLUMN IF NOT EXISTS club_charge NUMERIC(10,2) DEFAULT 0")
    except Exception:
        pass
    # Pagos alumno→profe (cobro del profe)
    execute("""CREATE TABLE IF NOT EXISTS salon_payments (
        id SERIAL PRIMARY KEY, alumno10 TEXT, prof10 TEXT, amount NUMERIC(10,2),
        note TEXT, created_by TEXT, created_at TIMESTAMP DEFAULT NOW())""")
    # Pagos profe→club (la hora del salón)
    execute("""CREATE TABLE IF NOT EXISTS salon_club_payments (
        id SERIAL PRIMARY KEY, prof10 TEXT, amount NUMERIC(10,2),
        note TEXT, created_by TEXT, created_at TIMESTAMP DEFAULT NOW())""")
    try:
        from api import settings as st
        if COURT not in [c["name"] for c in la.courts()]:
            raw = st.get("canchas", "")
            st.set_value("canchas", (raw.rstrip() + "\n" + f"{COURT}|SALON").strip())
    except Exception as e:
        logger.warning(f"salon ensure court failed: {e}")


# ─── Profesores ───
def add_teacher(name, phone, rate):
    ensure_tables()
    p10 = _p10(phone); name = (name or "").strip()[:80]
    if not name or len(p10) < 10:
        return {"ok": False, "error": "Nombre y teléfono (10 díg.) requeridos"}
    try:
        rate = float(rate or 0)
    except (TypeError, ValueError):
        rate = 0
    ex = execute("SELECT slug, pkey FROM salon_teachers WHERE phone10=%s", [p10], fetch_one=True)
    slug = (ex or {}).get("slug") or secrets.token_urlsafe(5).replace("_", "").replace("-", "")[:7].lower()
    pkey = (ex or {}).get("pkey") or secrets.token_urlsafe(6).replace("_", "").replace("-", "")[:8]
    try:
        execute("""INSERT INTO salon_teachers (name, phone10, rate, slug, pkey) VALUES (%s,%s,%s,%s,%s)
                   ON CONFLICT (phone10) DO UPDATE SET name=EXCLUDED.name, rate=EXCLUDED.rate,
                     pkey=COALESCE(salon_teachers.pkey, EXCLUDED.pkey), active=TRUE""",
                [name, p10, rate, slug, pkey])
    except Exception as e:
        logger.error(f"add_teacher failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


def teacher_by_slug(slug):
    r = execute("SELECT * FROM salon_teachers WHERE slug=%s AND active=TRUE", [(slug or "").strip().lower()], fetch_one=True)
    return dict(r) if r else None


def teacher_by_phone(phone):
    r = execute("SELECT * FROM salon_teachers WHERE phone10=%s", [_p10(phone)], fetch_one=True)
    return dict(r) if r else None


def list_teachers():
    ensure_tables()
    try:
        rows = execute("SELECT * FROM salon_teachers ORDER BY name", fetch_all=True) or []
    except Exception:
        rows = []
    return [dict(r) for r in rows]


def set_teacher_active(phone, active):
    execute("UPDATE salon_teachers SET active=%s WHERE phone10=%s", [bool(active), _p10(phone)])


# ─── Clases (reserva del alumno) ───
def book_class(slug, alumno_name, alumno_phone, start_local_iso, hours=1.0):
    ensure_tables()
    import uuid as _uuid
    prof = teacher_by_slug(slug)
    if not prof:
        return {"ok": False, "error": "Link de profesor no válido"}
    a10 = _p10(alumno_phone); alumno_name = (alumno_name or "").strip()[:80]
    if not alumno_name or len(a10) < 10:
        return {"ok": False, "error": "Pon tu nombre y teléfono (10 díg.)"}
    try:
        local_dt = datetime.fromisoformat(start_local_iso[:19])
    except Exception:
        return {"ok": False, "error": "Fecha u hora inválida"}
    dur = int(round(float(hours) * 60))
    start_utc = local_dt - timedelta(hours=OFFSET)
    start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%S")
    if local_dt < datetime.utcnow() + timedelta(hours=OFFSET):
        return {"ok": False, "error": "Elige una fecha y hora futura"}
    if not la.is_slot_free(COURT, start_iso, dur):
        return {"ok": False, "error": "El Salón ya está ocupado a esa hora. Elige otra."}
    charge = float(prof["rate"]) * float(hours)          # cobro del profe al alumno
    try:
        from api import settings as st
        club_rate = st.get_float("precio_salon_hora", 0)
    except Exception:
        club_rate = 0
    club_charge = float(club_rate) * float(hours)        # cobro del club al profe (la hora)
    mid = "clase-" + _uuid.uuid4().hex[:16]
    try:
        # En el calendario/ingresos del club, la reserva vale la HORA (club_charge)
        mirror.record(match_id=mid, court=COURT, sport="SALON", start_utc=start_iso, duration=dur,
                      name=f"Clase: {alumno_name} con {prof['name']}", phone=a10, price=club_charge,
                      payment_type="CLASE", source="clase",
                      notes=f"Clase con {prof['name']} · {hours:g} h")
        execute("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                [start_utc + timedelta(minutes=dur), mid])
        execute("""INSERT INTO salon_classes (prof10, alumno10, alumno_name, start_utc, hours, charge, club_charge, match_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                [prof["phone10"], a10, alumno_name, start_utc, hours, charge, club_charge, mid])
        from api import customers
        customers.touch_booking(a10, source="clase")
        if not customers.registered_name(a10):
            customers.save_name(a10, alumno_name.title(), source="clase")
    except Exception as e:
        logger.error(f"book_class failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True, "charge": charge, "prof": prof["name"]}


def alumno_account(alumno_phone, prof10=None):
    a10 = _p10(alumno_phone)
    q = "SELECT COALESCE(SUM(charge),0) AS cargo, COALESCE(SUM(hours),0) AS horas, COUNT(*) AS n FROM salon_classes WHERE alumno10=%s"
    p = [a10]
    if prof10:
        q += " AND prof10=%s"; p.append(prof10)
    c = execute(q, p, fetch_one=True) or {}
    pq = "SELECT COALESCE(SUM(amount),0) AS pagado FROM salon_payments WHERE alumno10=%s"
    pp = [a10]
    if prof10:
        pq += " AND prof10=%s"; pp.append(prof10)
    pg = execute(pq, pp, fetch_one=True) or {}
    cargo = float(c.get("cargo") or 0); pagado = float(pg.get("pagado") or 0)
    return {"clases": int(c.get("n") or 0), "horas": float(c.get("horas") or 0),
            "cargo": cargo, "pagado": pagado, "saldo": cargo - pagado}


def profe_club_account(prof10) -> dict:
    """Lo que el PROFE le debe al CLUB por la hora del salón."""
    c = execute("""SELECT COALESCE(SUM(club_charge),0) AS cargo, COALESCE(SUM(hours),0) AS horas
                   FROM salon_classes WHERE prof10=%s""", [prof10], fetch_one=True) or {}
    p = execute("SELECT COALESCE(SUM(amount),0) AS pagado FROM salon_club_payments WHERE prof10=%s",
                [prof10], fetch_one=True) or {}
    cargo = float(c.get("cargo") or 0); pagado = float(p.get("pagado") or 0)
    return {"horas": float(c.get("horas") or 0), "cargo": cargo, "pagado": pagado, "saldo": cargo - pagado}


def add_club_payment(prof_phone, amount, note="", created_by="panel") -> dict:
    ensure_tables()
    p10 = _p10(prof_phone)
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Monto inválido"}
    if len(p10) < 10 or amount <= 0:
        return {"ok": False, "error": "Profesor y monto requeridos"}
    try:
        execute("""INSERT INTO salon_club_payments (prof10, amount, note, created_by)
                   VALUES (%s,%s,%s,%s)""", [p10, amount, (note or "")[:120], created_by])
    except Exception as e:
        logger.error(f"add_club_payment failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


def alumnos_de_profe(prof10):
    rows = execute("""SELECT alumno10, MAX(alumno_name) AS nombre, COUNT(*) AS n,
                             COALESCE(SUM(charge),0) AS cargo, COALESCE(SUM(hours),0) AS horas
                      FROM salon_classes WHERE prof10=%s GROUP BY alumno10
                      ORDER BY MAX(start_utc) DESC""", [prof10], fetch_all=True) or []
    out = []
    for r in rows:
        ac = alumno_account(r["alumno10"], prof10)
        out.append({"phone10": r["alumno10"], "nombre": r["nombre"], **ac})
    return out


def alumno_classes(alumno_phone, future_only=False):
    a10 = _p10(alumno_phone)
    rows = execute("""SELECT c.*, t.name AS prof_name FROM salon_classes c
                      LEFT JOIN salon_teachers t ON t.phone10=c.prof10
                      WHERE c.alumno10=%s ORDER BY c.start_utc DESC LIMIT 60""",
                   [a10], fetch_all=True) or []
    out = []
    now = datetime.utcnow()
    for r in rows:
        if future_only and r["start_utc"] and r["start_utc"] < now:
            continue
        loc = r["start_utc"] + timedelta(hours=OFFSET) if r["start_utc"] else None
        out.append({"prof": r["prof_name"], "local": loc, "hours": float(r["hours"] or 1),
                    "charge": float(r["charge"] or 0)})
    return out


def add_payment(alumno_phone, amount, prof_phone="", note="", created_by="panel"):
    ensure_tables()
    a10 = _p10(alumno_phone); p10 = _p10(prof_phone)
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Monto inválido"}
    if len(a10) < 10 or amount <= 0:
        return {"ok": False, "error": "Alumno y monto requeridos"}
    try:
        execute("""INSERT INTO salon_payments (alumno10, prof10, amount, note, created_by)
                   VALUES (%s,%s,%s,%s,%s)""", [a10, p10, amount, (note or "")[:120], created_by])
    except Exception as e:
        logger.error(f"salon add_payment failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


# ─── PÁGINA ADMIN (panel) ───
def panel_html(msg="", ok=True):
    teachers = list_teachers()
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    blocks = ""
    for t in teachers:
        link = f"{BASE}/clase/{t['slug']}"
        estado = "✅" if t.get("active") else "⛔"
        als = alumnos_de_profe(t["phone10"])
        cuenta = profe_club_account(t["phone10"])
        scls = "deuda" if cuenta["saldo"] > 0.5 else "ok2"
        # Cuenta del profe CON EL CLUB (la hora)
        arows = (
            f'<div class="al"><div><b>Debe al club (la hora)</b>'
            f'<div class="td">{cuenta["horas"]:g} h · cargo ${cuenta["cargo"]:.0f} · pagado ${cuenta["pagado"]:.0f}</div></div>'
            f'<div class="anums"><span class="{scls}" style="font-size:16px">saldo ${cuenta["saldo"]:.0f}</span>'
            f'<form method="post" action="/api/panel/salon/pago-club" class="pf">'
            f'<input type="hidden" name="prof" value="{_esc(t["phone10"])}">'
            f'<input type="number" name="amount" placeholder="$ abono" min="0" step="10" required>'
            f'<button class="mini">Cobrar</button></form></div></div>')
        # Resumen de alumnos (eso lo cobra el profe)
        n_al = len(als)
        deben_profe = sum(a["saldo"] for a in als if a["saldo"] > 0)
        arows += (f'<div class="al"><div><b>Alumnos del profe</b>'
                  f'<div class="td">{n_al} alumno(s) · le deben ${deben_profe:.0f} (lo cobra el profe)</div></div></div>')
        blocks += (
            f'<div class="card"><div class="ph"><h2>{estado} {_esc(t["name"])}</h2>'
            f'<span class="rate">${float(t["rate"]):.0f}/clase</span></div>'
            f'<div class="linkrow"><input value="{link}" readonly onclick="this.select()">'
            f'<button class="mini" onclick="copyL(\'{link}\')">📋 Alumnos</button></div>'
            f'<p class="sub">Link para los <b>alumnos</b> de {_esc(t["name"])} (ahí reservan).</p>'
            f'<div class="linkrow"><input value="{BASE}/profe/{t["slug"]}?k={t.get("pkey","")}" readonly onclick="this.select()">'
            f'<button class="mini" onclick="copyL(\'{BASE}/profe/{t["slug"]}?k={t.get("pkey","")}\')">📋 Profe</button></div>'
            f'<p class="sub">Link <b>privado del profe</b>: ve sus clases y quién le debe.</p>'
            f'<div class="als">{arows}</div></div>')
    if not teachers:
        blocks = '<div class="card"><div class="empty">Aún no hay profesores. Agrega el primero. 👇</div></div>'

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Clases · Salón — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}}
*{{box-sizing:border-box}} body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2a86aa,#1f6a88);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.9;font-size:14px;text-decoration:none}}
.wrap{{max-width:720px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:18px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:18px;margin:16px 0}}
.ph{{display:flex;justify-content:space-between;align-items:center}} .ph h2{{margin:0;font-size:17px;color:var(--green-d)}}
.rate{{background:#e7f5ec;color:#1f7a37;font-weight:800;padding:3px 10px;border-radius:8px;font-size:13px}}
.sub{{font-size:12px;color:var(--muted);margin:8px 0}}
.linkrow{{display:flex;gap:8px;margin-top:10px}} .linkrow input{{flex:1;font-size:13px;padding:9px;border:1.5px solid var(--line);border-radius:9px;background:#f7faf9}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase}}
input,select{{width:100%;font-size:16px;padding:11px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.two{{display:flex;gap:10px}}.two>div{{flex:1}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:13px;font-size:16px;font-weight:800;cursor:pointer;margin-top:14px}}
.mini{{background:var(--blue);color:#fff;border:0;border-radius:8px;padding:8px 11px;font-size:13px;font-weight:700;cursor:pointer;white-space:nowrap}}
.al{{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 0;border-top:1px solid var(--line);flex-wrap:wrap}}
.td{{color:var(--muted);font-size:12px;margin-top:2px}}
.anums{{display:flex;gap:10px;align-items:center;font-size:12px;font-weight:700;flex-wrap:wrap}}
.anums .deuda{{color:var(--danger)}} .anums .ok2{{color:var(--green-d)}}
.pf{{display:flex;gap:4px}} .pf input{{width:84px;padding:7px}}
.empty{{text-align:center;color:var(--muted);padding:22px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>🏫 Clases · profesores y alumnos</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
  <h2 style="margin:0 0 4px;color:var(--green-d)">➕ Agregar profesor</h2>
  <p class="sub">Das de alta al profe y recibe su link para compartir con sus alumnos.</p>
  <form method="post" action="/api/panel/salon/maestro">
    <label class="fld">Nombre del profesor</label><input name="name" placeholder="Prof. Caro García" required>
    <div class="two">
      <div><label class="fld">Teléfono (10 díg.)</label><input name="phone" inputmode="numeric" required></div>
      <div><label class="fld">Precio por clase (MXN)</label><input type="number" name="rate" step="10" min="0" required></div>
    </div>
    <button class="btn" type="submit">Guardar profesor</button>
  </form>
</div>
{blocks}
</div>
<script>
function copyL(u){{navigator.clipboard&&navigator.clipboard.writeText(u);var t=document.createElement('div');
t.textContent='Link copiado ✓';t.style.cssText='position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:#143024;color:#fff;padding:10px 16px;border-radius:10px;font-weight:700;z-index:9';document.body.appendChild(t);setTimeout(function(){{t.remove()}},1800);}}
</script>
</body></html>"""


def profe_upcoming(prof10, limit=50):
    rows = execute("""SELECT alumno_name, alumno10, start_utc, hours, charge FROM salon_classes
                      WHERE prof10=%s AND start_utc >= %s ORDER BY start_utc LIMIT %s""",
                   [prof10, datetime.utcnow() - timedelta(hours=3), limit], fetch_all=True) or []
    out = []
    for r in rows:
        loc = r["start_utc"] + timedelta(hours=OFFSET) if r["start_utc"] else None
        out.append({"alumno": r["alumno_name"], "phone": r["alumno10"], "local": loc,
                    "hours": float(r["hours"] or 1), "charge": float(r["charge"] or 0)})
    return out


def profe_html(slug, key, msg="", ok=True):
    prof = execute("SELECT * FROM salon_teachers WHERE slug=%s", [(slug or "").strip().lower()], fetch_one=True)
    prof = dict(prof) if prof else None
    if not prof or (prof.get("pkey") or "") != (key or ""):
        return "<!doctype html><meta charset=utf-8><body style='font-family:sans-serif;text-align:center;padding:50px'>" \
               "<h2>Acceso no válido</h2><p>Pídele al club tu link de profesor.</p></body>"
    DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
    MESES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
    up = profe_upcoming(prof["phone10"])
    prox = ""
    for c in up:
        cuando = (f'{DIAS[c["local"].weekday()]} {c["local"].day} {MESES[c["local"].month]} · {c["local"].strftime("%H:%M")}'
                  if c["local"] else "")
        prox += (f'<div class="cl"><div><b>{_esc(c["alumno"])}</b> <span class="tel">+52 {_esc(c["phone"])}</span>'
                 f'<div class="td">{cuando} · {c["hours"]:g} h</div></div><span class="ch">${c["charge"]:.0f}</span></div>')
    prox = prox or '<div class="empty">No tienes clases próximas.</div>'

    als = alumnos_de_profe(prof["phone10"])
    arows = ""
    for a in als:
        scls = "deuda" if a["saldo"] > 0.5 else "ok2"
        arows += (f'<div class="cl"><div><b>{_esc(a["nombre"])}</b> <span class="tel">+52 {_esc(a["phone10"])}</span>'
                  f'<div class="td">{a["clases"]} clases · pagado ${a["pagado"]:.0f}</div></div>'
                  f'<div class="pcol"><span class="ch {scls}">${a["saldo"]:.0f}</span>'
                  f'<form method="post" action="/profe/{slug}/pago?k={_esc(key)}" class="pf">'
                  f'<input type="hidden" name="alumno" value="{_esc(a["phone10"])}">'
                  f'<input type="number" name="amount" placeholder="$ pago" min="0" step="10" required>'
                  f'<button class="mini">Cobré</button></form></div></div>')
    arows = arows or '<div class="empty">Aún no tienes alumnos.</div>'
    totdeuda = sum(a["saldo"] for a in als if a["saldo"] > 0)
    club = profe_club_account(prof["phone10"])

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>{_esc(prof['name'])} · clases</title>
<style>
:root{{--navy:#012f58;--navy-l:#0a4a84;--gold:#c9a23c;--ink:#0f2033;--muted:#64768a;--line:#dde5ef;--ok:#1f8f4e;--danger:#c0392b}}
*{{box-sizing:border-box}} body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef2f7;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,var(--navy),var(--navy-l));color:#fff;padding:18px;border-bottom:4px solid var(--gold)}}
header h1{{margin:0;font-size:19px}} header p{{margin:3px 0 0;font-size:13px;opacity:.9}}
.wrap{{max-width:560px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 24px rgba(1,47,88,.1);padding:18px;margin:14px 0}}
.card h2{{margin:0 0 10px;font-size:16px;color:var(--navy)}}
.cl{{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:11px 0;border-top:1px solid var(--line)}}
.cl:first-of-type{{border-top:0}} .td{{color:var(--muted);font-size:12px;margin-top:2px}}
.tel{{color:var(--muted);font-size:12px}} .ch{{font-weight:800}} .ch.deuda{{color:var(--danger)}} .ch.ok2{{color:var(--ok)}}
.empty{{text-align:center;color:var(--muted);padding:18px}}
.sum{{background:#fdeaea;color:var(--danger);border-radius:12px;padding:12px;text-align:center;font-weight:800;margin-bottom:6px}}
.pcol{{display:flex;flex-direction:column;align-items:flex-end;gap:5px}}
.pf{{display:flex;gap:4px}} .pf input{{width:78px;padding:7px;border:1.5px solid var(--line);border-radius:8px;font-size:14px}}
.mini{{background:var(--navy);color:#fff;border:0;border-radius:8px;padding:7px 9px;font-size:12px;font-weight:700;cursor:pointer;white-space:nowrap}}
.clubcard{{background:#fff7e6;border:1px solid #f0d9a0}} .clubcard .big{{font-size:22px;font-weight:800}}
.aviso{{padding:12px 14px;border-radius:10px;margin:12px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><h1>👩‍🏫 {_esc(prof['name'])}</h1><p>Panel del profesor · Club de Pádel Victoria</p></header>
<div class="wrap">
{f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ''}
<div class="card"><h2>🗓️ Próximas clases</h2>{prox}</div>
<div class="card"><h2>👥 Mis alumnos · lo que TE deben a ti</h2>
  {('<div class="sum">Te deben en total: $'+str(round(totdeuda))+'</div>') if totdeuda>0 else ''}
  {arows}
  <p class="td" style="margin-top:10px">Cuando un alumno te pague, pon el monto y toca <b>Cobré</b>. Es tu cobro, lo registras tú.</p>
</div>
<div class="card clubcard"><h2>🏛️ Tu cuenta con el club (la hora del salón)</h2>
  <p>Usaste <b>{club['horas']:g} h</b> · cargo ${club['cargo']:.0f} · pagado ${club['pagado']:.0f}</p>
  <p class="big" style="color:{'#c0392b' if club['saldo']>0.5 else '#1f8f4e'}">Debes al club: ${club['saldo']:.0f}</p>
  <p class="td">El club cobra la hora del salón. Esto lo registra el club cuando le pagas.</p>
</div>
</div></body></html>"""


# ─── PÁGINA PÚBLICA DEL ALUMNO (/clase/{slug}) ───
def student_html(slug, msg="", ok=True):
    prof = teacher_by_slug(slug)
    if not prof:
        return "<!doctype html><meta charset=utf-8><body style='font-family:sans-serif;text-align:center;padding:50px'>" \
               "<h2>Link no válido</h2><p>Pídele a tu profesor el link correcto.</p></body>"
    from datetime import date as _d
    today = (datetime.utcnow() + timedelta(hours=OFFSET)).date().isoformat()
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Clases con {_esc(prof['name'])}</title>
<style>
:root{{--navy:#012f58;--navy-l:#0a4a84;--gold:#c9a23c;--ink:#0f2033;--muted:#64768a;--line:#dde5ef;--ok:#1f8f4e;--danger:#c0392b}}
*{{box-sizing:border-box}} body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef2f7;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,var(--navy),var(--navy-l));color:#fff;padding:18px;border-bottom:4px solid var(--gold);text-align:center}}
header h1{{margin:0;font-size:20px}} header p{{margin:3px 0 0;font-size:13px;opacity:.9}}
.wrap{{max-width:520px;margin:0 auto;padding:0 16px}}
.tabs{{display:flex;gap:8px;margin:14px 0}} .tab{{flex:1;background:#fff;border:1.5px solid var(--line);border-radius:12px;padding:11px;font-weight:800;text-align:center;cursor:pointer}}
.tab.on{{background:var(--navy);color:#fff;border-color:var(--navy)}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 24px rgba(1,47,88,.1);padding:18px;margin:12px 0}}
label{{display:block;font-size:12px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase}}
input{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px}}
.two{{display:flex;gap:10px}}.two>div{{flex:1}}
.btn{{display:block;width:100%;background:var(--navy);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:14px}}
.sec{{display:none}} .sec.on{{display:block}}
.cl{{border-left:4px solid var(--navy);background:#f7faff;border-radius:10px;padding:12px;margin:10px 0}}
.saldo{{font-size:22px;font-weight:800}} .deuda{{color:var(--danger)}} .ok{{color:var(--ok)}}
.aviso{{padding:12px 14px;border-radius:10px;margin:12px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
.price{{background:#eef2fb;color:var(--navy);font-weight:800;padding:3px 10px;border-radius:8px}}
.rrow{{display:flex;gap:8px;align-items:center;margin-top:8px}} .rrow input{{flex:1}}
.rrow .del{{background:#fff;color:var(--danger);border:1.5px solid var(--line);border-radius:9px;width:40px;height:44px;font-size:18px;cursor:pointer;flex:none}}
.addrow{{display:block;width:100%;background:#eef2fb;color:var(--navy);border:1.5px dashed #b9c9e4;border-radius:11px;padding:11px;font-weight:800;cursor:pointer;margin-top:10px}}
</style></head><body>
<header><h1>🎾 Clases con {_esc(prof['name'])}</h1><p>Club de Pádel Victoria · reserva tu clase</p></header>
<div class="wrap">
{aviso}
<div class="tabs"><div class="tab on" id="t1" onclick="tab(1)">Reservar clase</div><div class="tab" id="t2" onclick="tab(2)">Mis clases</div></div>

<section class="sec on" id="s1">
<div class="card">
  <p>Clase de 1 hora con <b>{_esc(prof['name'])}</b> · <span class="price">${float(prof['rate']):.0f}</span> c/u</p>
  <form method="post" action="/clase/{slug}/reservar" id="rf" onsubmit="remember()">
    <label>Tu nombre</label><input id="f_name" name="name" placeholder="Tu nombre completo" required>
    <label>Tu teléfono (10 dígitos)</label><input id="f_phone" name="phone" inputmode="numeric" maxlength="14" required>
    <label>Clases que quieres reservar</label>
    <div id="rows"></div>
    <button type="button" class="addrow" onclick="addRow()">➕ Agregar otra clase</button>
    <button class="btn" type="submit">Reservar</button>
  </form>
</div>
</section>

<section class="sec" id="s2">
<div class="card">
  <label>Tu teléfono</label>
  <input id="myphone" inputmode="numeric" placeholder="10 dígitos">
  <button class="btn" onclick="mine()">Ver mis clases y saldo</button>
  <div id="mineBox"></div>
</div>
</section>
</div>
<script>
var TODAY='{today}';
function tab(n){{document.getElementById('t1').classList.toggle('on',n===1);document.getElementById('t2').classList.toggle('on',n===2);
document.getElementById('s1').classList.toggle('on',n===1);document.getElementById('s2').classList.toggle('on',n===2);}}
function addRow(fecha,hora){{
  var d=document.createElement('div');d.className='rrow';
  d.innerHTML='<input type="date" name="fecha" value="'+(fecha||TODAY)+'" required>'+
    '<input type="time" name="hora" value="'+(hora||'17:00')+'" step="3600" required>'+
    '<button type="button" class="del" onclick="this.parentNode.remove()">×</button>';
  document.getElementById('rows').appendChild(d);
}}
function remember(){{
  try{{localStorage.setItem('cpv_al_name',document.getElementById('f_name').value);
  localStorage.setItem('cpv_al_phone',document.getElementById('f_phone').value);}}catch(e){{}}
}}
(function(){{
  try{{var n=localStorage.getItem('cpv_al_name'),p=localStorage.getItem('cpv_al_phone');
  if(n)document.getElementById('f_name').value=n;
  if(p){{document.getElementById('f_phone').value=p;document.getElementById('myphone').value=p;}}}}catch(e){{}}
  addRow();  // primera fila
}})();
async function mine(){{
  var p=document.getElementById('myphone').value.replace(/\\D/g,'');if(p.length<10)return;
  var box=document.getElementById('mineBox');box.innerHTML='<p>Buscando…</p>';
  var d=await (await fetch('/clase/{slug}/mis?phone='+p)).json();
  var h='<div class="cl">Saldo: <span class="saldo '+(d.saldo>0?'deuda':'ok')+'">$'+Math.round(d.saldo)+'</span>'+
    '<div style="font-size:13px;color:#64768a">'+d.clases+' clases · pagado $'+Math.round(d.pagado)+'</div></div>';
  (d.lista||[]).forEach(function(c){{h+='<div class="cl"><b>'+c.cuando+'</b> · $'+Math.round(c.charge)+'</div>';}});
  if(!d.lista||!d.lista.length)h+='<p style="color:#64768a">Aún no tienes clases.</p>';
  box.innerHTML=h;
}}
</script>
</body></html>"""
