"""
MatchBot — Salón (unidad rentable por hora) + cuenta corriente por maestro.

El Salón se renta en bloques de 1 hora. Los maestros dan clases ahí y el
sistema lleva su cuenta:
  - horas usadas  = suma de la duración de sus reservas de Salón
  - cargo         = suma del precio de esas reservas (tarifa del maestro × horas)
  - pagado        = suma de sus pagos registrados
  - saldo         = cargo − pagado   (lo que debe)

Las reservas de Salón viven en bookings_mirror (court='Salón', source='salon',
phone10 = teléfono del maestro). Los pagos en salon_payments.
"""
import logging
import os
from datetime import datetime, timedelta

from db.database import execute
from api import mirror, local_availability as la

logger = logging.getLogger("matchbot.salon")

OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
COURT = "Salón"


def _p10(phone: str) -> str:
    d = "".join(c for c in (phone or "") if c.isdigit())
    return d[-10:] if len(d) >= 10 else d


def ensure_tables():
    execute("""
        CREATE TABLE IF NOT EXISTS salon_teachers (
            id SERIAL PRIMARY KEY,
            name TEXT,
            phone10 TEXT UNIQUE,
            rate NUMERIC(10,2) DEFAULT 0,
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    execute("""
        CREATE TABLE IF NOT EXISTS salon_payments (
            id SERIAL PRIMARY KEY,
            phone10 TEXT,
            amount NUMERIC(10,2),
            note TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    # Asegura que exista el espacio "Salón" en la config de canchas
    try:
        from api import settings as st
        names = [c["name"] for c in la.courts()]
        if COURT not in names:
            raw = st.get("canchas", "")
            st.set_value("canchas", (raw.rstrip() + "\n" + f"{COURT}|SALON").strip())
    except Exception as e:
        logger.warning(f"salon ensure court failed: {e}")


# ─── Maestros ───
def add_teacher(name, phone, rate) -> dict:
    ensure_tables()
    p10 = _p10(phone)
    name = (name or "").strip()[:80]
    if not name or len(p10) < 10:
        return {"ok": False, "error": "Nombre y teléfono (10 díg.) requeridos"}
    try:
        rate = float(rate or 0)
    except (TypeError, ValueError):
        rate = 0
    try:
        execute("""INSERT INTO salon_teachers (name, phone10, rate) VALUES (%s,%s,%s)
                   ON CONFLICT (phone10) DO UPDATE SET name=EXCLUDED.name,
                     rate=EXCLUDED.rate, active=TRUE""", [name, p10, rate])
    except Exception as e:
        logger.error(f"add_teacher failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


def set_teacher_active(phone, active: bool):
    execute("UPDATE salon_teachers SET active=%s WHERE phone10=%s", [active, _p10(phone)])


def teacher_by_phone(phone) -> dict | None:
    row = execute("SELECT * FROM salon_teachers WHERE phone10=%s", [_p10(phone)], fetch_one=True)
    return dict(row) if row else None


def list_teachers() -> list[dict]:
    ensure_tables()
    try:
        rows = execute("SELECT * FROM salon_teachers ORDER BY name", fetch_all=True) or []
    except Exception as e:
        logger.error(f"list_teachers failed: {e}")
        return []
    return [dict(r) for r in rows]


# ─── Uso del Salón (reserva) ───
def book(phone, name, start_local_iso, hours: float = 1.0, price=None, created_by="panel") -> dict:
    """Registra una reserva de Salón a nombre de un maestro (o cliente)."""
    ensure_tables()
    import uuid as _uuid
    p10 = _p10(phone)
    try:
        local_dt = datetime.fromisoformat(start_local_iso[:19])
    except Exception:
        return {"ok": False, "error": "Fecha u hora inválida"}
    dur = int(round(float(hours) * 60))
    start_utc = local_dt - timedelta(hours=OFFSET)
    start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%S")
    # Precio: el dado, o tarifa del maestro × horas
    if price in (None, ""):
        t = teacher_by_phone(p10)
        rate = float(t["rate"]) if t else 0
        price = rate * float(hours)
    try:
        price = float(price)
    except (TypeError, ValueError):
        price = 0
    if not la.is_slot_free(COURT, start_iso, dur):
        return {"ok": False, "error": "El Salón ya está ocupado a esa hora"}
    mid = "salon-" + _uuid.uuid4().hex[:16]
    try:
        mirror.record(match_id=mid, court=COURT, sport="SALON", start_utc=start_iso,
                      duration=dur, name=(name or "Salón"), phone=p10, price=price,
                      payment_type="SALON", source="salon",
                      notes=f"Salón · {hours:g} h · creada por {created_by}")
        execute("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                [start_utc + timedelta(minutes=dur), mid])
    except Exception as e:
        logger.error(f"salon book failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True, "match_id": mid, "price": price}


# ─── Pagos ───
def add_payment(phone, amount, note="", created_by="panel") -> dict:
    ensure_tables()
    p10 = _p10(phone)
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Monto inválido"}
    if len(p10) < 10 or amount <= 0:
        return {"ok": False, "error": "Teléfono y monto requeridos"}
    try:
        execute("""INSERT INTO salon_payments (phone10, amount, note, created_by)
                   VALUES (%s,%s,%s,%s)""", [p10, amount, note[:120], created_by])
    except Exception as e:
        logger.error(f"salon add_payment failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


# ─── Cuenta ───
def account(phone) -> dict:
    """Cuenta de un maestro: horas, cargo, pagado, saldo."""
    p10 = _p10(phone)
    try:
        u = execute("""SELECT COALESCE(SUM(duration),0) AS mins, COALESCE(SUM(price),0) AS cargo
                       FROM bookings_mirror
                       WHERE court=%s AND phone10=%s AND COALESCE(status,'') NOT ILIKE '%%CANCEL%%'""",
                    [COURT, p10], fetch_one=True) or {}
        pg = execute("SELECT COALESCE(SUM(amount),0) AS pagado FROM salon_payments WHERE phone10=%s",
                     [p10], fetch_one=True) or {}
    except Exception as e:
        logger.error(f"salon account failed: {e}")
        return {"horas": 0, "cargo": 0, "pagado": 0, "saldo": 0}
    horas = float(u.get("mins") or 0) / 60.0
    cargo = float(u.get("cargo") or 0)
    pagado = float(pg.get("pagado") or 0)
    return {"horas": round(horas, 1), "cargo": cargo, "pagado": pagado, "saldo": cargo - pagado}


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg: str = "", ok: bool = True) -> str:
    teachers = list_teachers()
    today = (datetime.utcnow() + timedelta(hours=OFFSET)).date().isoformat()
    opts = "".join(f'<option value="{_esc(t["phone10"])}">{_esc(t["name"])} · ${float(t["rate"]):.0f}/h</option>'
                   for t in teachers if t.get("active"))
    rows = ""
    for t in teachers:
        ac = account(t["phone10"])
        estado = '✅' if t.get("active") else '⛔'
        saldo_cls = "deuda" if ac["saldo"] > 0.5 else "alcorriente"
        rows += (
            f'<div class="tr"><div class="ti"><b>{_esc(t["name"])}</b> {estado}'
            f'<div class="td">+52 {_esc(t["phone10"])} · ${float(t["rate"]):.0f}/h · {ac["horas"]:g} h usadas</div></div>'
            f'<div class="tnums"><div><span class="lbl2">Cargo</span>${ac["cargo"]:.0f}</div>'
            f'<div><span class="lbl2">Pagado</span>${ac["pagado"]:.0f}</div>'
            f'<div class="{saldo_cls}"><span class="lbl2">Saldo</span>${ac["saldo"]:.0f}</div></div></div>')
    lista = rows or '<div class="empty">Aún no hay maestros. Agrega el primero arriba.</div>'
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Salón — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2a86aa,#1f6a88);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.92;font-size:14px;text-decoration:none}}
.wrap{{max-width:700px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:18px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:20px;margin:16px 0}}
.card h2{{font-size:17px;margin:0 0 4px;color:var(--green-d)}}
.sub{{font-size:13px;color:var(--muted);margin:0 0 12px}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase;letter-spacing:.3px}}
input,select{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.two{{display:flex;gap:12px}}.two>div{{flex:1}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:14px}}
.btn.blue{{background:var(--blue)}}
.tr{{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:12px 0;border-top:1px solid var(--line);flex-wrap:wrap}}
.tr:first-of-type{{border-top:0}}
.td{{color:var(--muted);font-size:13px;margin-top:2px}}
.tnums{{display:flex;gap:14px;text-align:right;font-weight:800}}
.tnums .lbl2{{display:block;font-size:10px;font-weight:700;color:var(--muted);text-transform:uppercase}}
.deuda{{color:var(--danger)}} .alcorriente{{color:var(--green-d)}}
.empty{{text-align:center;color:var(--muted);padding:24px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
details summary{{cursor:pointer;font-weight:800;color:var(--green-d)}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>🏫 Salón · maestros</h1></div></header>
<div class="wrap">
{aviso}

<div class="card">
  <h2>🗓️ Reservar Salón (clase)</h2>
  <p class="sub">Bloquea el Salón para un maestro. Se cobra su tarifa por hora y entra a su cuenta.</p>
  <form method="post" action="/api/panel/salon/reservar">
    <label class="fld">Maestro</label>
    <select name="phone" required>{opts or '<option value="">— agrega un maestro primero —</option>'}</select>
    <div class="two">
      <div><label class="fld">Fecha</label><input type="date" name="fecha" value="{today}" required></div>
      <div><label class="fld">Hora</label><input type="time" name="hora" value="17:00" step="3600" required></div>
    </div>
    <label class="fld">Horas</label>
    <input type="number" name="horas" value="1" step="1" min="1">
    <button class="btn blue" type="submit">Reservar y cobrar a su cuenta</button>
  </form>
</div>

<div class="card">
  <h2>💵 Registrar pago de maestro</h2>
  <form method="post" action="/api/panel/salon/pago">
    <label class="fld">Maestro</label>
    <select name="phone" required>{opts or '<option value="">—</option>'}</select>
    <div class="two">
      <div><label class="fld">Monto (MXN)</label><input type="number" name="amount" step="10" min="0" required></div>
      <div><label class="fld">Nota (opcional)</label><input type="text" name="note" placeholder="Efectivo, transfer…"></div>
    </div>
    <button class="btn" type="submit">Registrar pago</button>
  </form>
</div>

<div class="card">
  <h2>👩‍🏫 Maestros y sus cuentas</h2>
  {lista}
  <details style="margin-top:14px"><summary>➕ Agregar / editar maestro</summary>
    <form method="post" action="/api/panel/salon/maestro">
      <label class="fld">Nombre</label><input name="name" placeholder="Prof. Caro" required>
      <div class="two">
        <div><label class="fld">Teléfono (10 díg.)</label><input name="phone" inputmode="numeric" required></div>
        <div><label class="fld">Tarifa por hora (MXN)</label><input type="number" name="rate" step="10" min="0" required></div>
      </div>
      <button class="btn" type="submit">Guardar maestro</button>
    </form>
  </details>
</div>
</div></body></html>"""


def recent_uses(phone, limit=20) -> list[dict]:
    p10 = _p10(phone)
    try:
        rows = execute("""SELECT start_utc, duration, price FROM bookings_mirror
                          WHERE court=%s AND phone10=%s AND COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
                          ORDER BY start_utc DESC LIMIT %s""", [COURT, p10, limit], fetch_all=True) or []
    except Exception:
        rows = []
    out = []
    for r in rows:
        loc = r["start_utc"] + timedelta(hours=OFFSET) if r["start_utc"] else None
        out.append({"local": loc, "horas": (r["duration"] or 60) / 60.0, "cargo": float(r["price"] or 0)})
    return out
