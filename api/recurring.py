"""
MatchBot — Reservas recurrentes (fijas).

Una regla recurrente guarda: nombre (y teléfono opcional), día(s) de la semana,
hora, cancha(s), duración, y rango de fechas (desde / hasta). Al crearla se
generan automáticamente todas las reservas en bookings_mirror (source
'recurrente'), que bloquean esas canchas y aparecen en el panel y en la
disponibilidad del cliente. Cancelar la serie cancela todas las ocurrencias
futuras.

Zona horaria local = Cd. Victoria (UTC-6). El espejo guarda en UTC.
"""
import logging
import os
import re
from datetime import datetime, timedelta, date as date_cls

from db.database import execute
from api import mirror, local_availability as la, customers, settings as st

logger = logging.getLogger("matchbot.recurring")

OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
DOW = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]


def ensure_table():
    execute("""
        CREATE TABLE IF NOT EXISTS recurring_rules (
            id SERIAL PRIMARY KEY,
            name TEXT,
            phone10 TEXT,
            courts TEXT,
            weekdays TEXT,
            time TEXT,
            duration INT DEFAULT 90,
            start_date DATE,
            end_date DATE,
            price NUMERIC(10,2) DEFAULT 0,
            created_by TEXT,
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())[:20]


def create_rule(name: str, phone: str, courts: list[str], weekdays: list[int],
                time_str: str, duration: int, start_date: str, end_date: str,
                created_by: str = "") -> dict:
    """Crea la regla y genera todas las ocurrencias. Devuelve conteos."""
    ensure_table()
    name = (name or "").strip()[:80]
    p10 = "".join(c for c in (phone or "") if c.isdigit())[-10:]
    courts = [c for c in courts if c]
    weekdays = sorted(set(int(w) for w in weekdays))
    if not name or not courts or not weekdays or not time_str:
        return {"ok": False, "error": "Faltan datos (nombre, día, horario o cancha)"}
    try:
        hh, mm = [int(x) for x in time_str.split(":")[:2]]
        sd = date_cls.fromisoformat(start_date)
        ed = date_cls.fromisoformat(end_date)
    except Exception:
        return {"ok": False, "error": "Fecha u hora inválida"}
    if ed < sd:
        return {"ok": False, "error": "La fecha final debe ser igual o posterior a la inicial"}
    duration = int(duration or 90)
    try:
        price = st.get_float("precio_respaldo", 0)
    except Exception:
        price = 0

    # Deporte por cancha
    court_sport = {c["name"]: c["sport"] for c in la.courts()}

    row = execute("""
        INSERT INTO recurring_rules
            (name, phone10, courts, weekdays, time, duration, start_date, end_date, price, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, [name, p10, ",".join(courts), ",".join(str(w) for w in weekdays),
          time_str, duration, sd, ed, price, created_by], fetch_one=True)
    rule_id = row["id"] if row else None

    created, skipped = 0, 0
    d = sd
    while d <= ed:
        if d.weekday() in weekdays:
            for court in courts:
                local_dt = datetime(d.year, d.month, d.day, hh, mm)
                start_utc = local_dt - timedelta(hours=OFFSET)
                start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%S")
                if not la.is_slot_free(court, start_iso, duration):
                    skipped += 1
                    continue
                mid = f"rec-{rule_id}-{_slug(court)}-{d.isoformat()}"
                sport = court_sport.get(court, "PADEL")
                mirror.record(match_id=mid, court=court, sport=sport, start_utc=start_iso,
                              duration=duration, name=name, phone=p10, price=price,
                              payment_type="RECURRENTE", source="recurrente",
                              notes=f"🔁 Reserva fija de {name} (regla #{rule_id})")
                execute("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                        [start_utc + timedelta(minutes=duration), mid])
                created += 1
        d += timedelta(days=1)

    if p10 and len(p10) == 10 and not customers.registered_name(p10):
        try:
            customers.save_name(p10, name.title(), source="recurrente")
        except Exception:
            pass

    return {"ok": True, "rule_id": rule_id, "created": created, "skipped": skipped}


def list_rules(active_only: bool = True) -> list[dict]:
    ensure_table()
    q = "SELECT * FROM recurring_rules"
    if active_only:
        q += " WHERE active = TRUE"
    q += " ORDER BY created_at DESC"
    try:
        rows = execute(q, fetch_all=True) or []
    except Exception as e:
        logger.error(f"list_rules failed: {e}")
        return []
    out = []
    for r in rows:
        d = dict(r)
        d["weekday_labels"] = ", ".join(DOW[int(w)] for w in str(d.get("weekdays") or "").split(",") if w != "")
        d["court_list"] = [c for c in str(d.get("courts") or "").split(",") if c]
        out.append(d)
    return out


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg: str = "", ok: bool = True) -> str:
    """Página del panel para crear/ver reservas recurrentes."""
    today = (datetime.utcnow() + timedelta(hours=OFFSET)).date().isoformat()
    courts = la.courts()
    court_boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="courts" value="{_esc(c["name"])}">'
        f'<span>{_esc(c["name"])}</span></label>' for c in courts)
    dow_boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="weekdays" value="{i}"><span>{d}</span></label>'
        for i, d in enumerate(DOW))

    # Lista de reglas activas
    rules = list_rules(active_only=True)
    if rules:
        items = ""
        for r in rules:
            tel = f' · 📞 {_esc(r["phone10"])}' if r.get("phone10") else ""
            items += (
                f'<div class="rule"><div class="rule-h"><b>{_esc(r["name"])}</b>{tel}</div>'
                f'<div class="rule-d">🗓️ {_esc(r["weekday_labels"])} · ⏰ {_esc(r["time"])} · '
                f'{int(r.get("duration") or 90)} min</div>'
                f'<div class="rule-d">🎾 {_esc(", ".join(r["court_list"]))}</div>'
                f'<div class="rule-d">Del {_esc(r["start_date"])} al {_esc(r["end_date"])}</div>'
                f'<form method="post" action="/api/panel/recurrente/cancel" '
                f'onsubmit="return confirm(\'¿Cancelar toda la serie de {_esc(r["name"])}? '
                f'Se cancelan las reservas futuras.\')">'
                f'<input type="hidden" name="rule_id" value="{r["id"]}">'
                f'<button class="btn-del">🗑️ Cancelar serie</button></form></div>')
        rules_html = f'<div class="rules">{items}</div>'
    else:
        rules_html = '<div class="empty">Aún no hay reservas fijas. Crea la primera arriba. 👆</div>'

    aviso = ""
    if msg:
        cls = "ok" if ok else "err"
        aviso = f'<div class="aviso {cls}">{_esc(msg)}</div>'

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Reservas fijas — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--ink:#143024;--muted:#6a807c;--line:#e3ece8;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#f1f6f3;color:var(--ink);
margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;
border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}}
header a{{color:#fff;opacity:.9;font-size:14px;text-decoration:none}}
.wrap{{max-width:720px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:18px;margin:16px 0}}
h2{{font-size:17px;margin:0 0 12px;color:var(--green-d)}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 4px;text-transform:uppercase;letter-spacing:.3px}}
input[type=text],input[type=tel],input[type=time],input[type=date],input[type=number],select{{
width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.row{{display:flex;gap:10px}}.row>div{{flex:1}}
.checks{{display:flex;flex-wrap:wrap;gap:8px;margin-top:6px}}
.ck{{display:inline-flex;align-items:center;gap:6px;background:#f3f8f6;border:1.5px solid var(--line);
border-radius:10px;padding:8px 12px;font-size:14px;font-weight:600;cursor:pointer}}
.ck input{{accent-color:var(--green);width:18px;height:18px}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;
padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:16px}}
.rule{{border:1px solid var(--line);border-left:5px solid var(--green);border-radius:12px;padding:14px;margin:10px 0}}
.rule-h{{font-size:16px}}.rule-d{{color:var(--muted);font-size:14px;margin-top:3px}}
.btn-del{{background:#fff;color:var(--danger);border:1.5px solid var(--danger);border-radius:10px;
padding:8px 12px;font-size:13px;font-weight:700;cursor:pointer;margin-top:10px}}
.empty{{text-align:center;color:var(--muted);padding:30px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a>
<h1>🔁 Reservas fijas (recurrentes)</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
<h2>Nueva reserva fija</h2>
<form method="post" action="/api/panel/recurrente">
  <label class="fld">Nombre de la persona</label>
  <input type="text" name="name" placeholder="Ej. Juan Pérez" required>
  <label class="fld">Teléfono (opcional)</label>
  <input type="tel" name="phone" inputmode="numeric" placeholder="10 dígitos">
  <label class="fld">Día(s) de la semana</label>
  <div class="checks">{dow_boxes}</div>
  <label class="fld">Cancha(s)</label>
  <div class="checks">{court_boxes}</div>
  <div class="row">
    <div><label class="fld">Hora</label><input type="time" name="time" value="19:00" required></div>
    <div><label class="fld">Duración (min)</label><input type="number" name="duration" value="90" step="30" min="30"></div>
  </div>
  <div class="row">
    <div><label class="fld">Desde</label><input type="date" name="start_date" value="{today}" required></div>
    <div><label class="fld">Hasta</label><input type="date" name="end_date" value="{today}" required></div>
  </div>
  <button class="btn" type="submit">Crear reserva fija</button>
</form>
</div>
<div class="card">
<h2>Reservas fijas activas</h2>
{rules_html}
</div>
</div></body></html>"""


def cancel_rule(rule_id: int) -> dict:
    """Cancela la serie: marca inactiva la regla y cancela ocurrencias FUTURAS."""
    ensure_table()
    now_utc = datetime.utcnow()
    try:
        execute("UPDATE recurring_rules SET active=FALSE WHERE id=%s", [rule_id])
        res = execute("""
            UPDATE bookings_mirror SET status='CANCELED', updated_at=NOW()
            WHERE match_id LIKE %s AND start_utc >= %s
              AND COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
        """, [f"rec-{rule_id}-%", now_utc])
    except Exception as e:
        logger.error(f"cancel_rule failed: {e}")
        return {"ok": False, "error": "No se pudo cancelar la serie"}
    return {"ok": True}
