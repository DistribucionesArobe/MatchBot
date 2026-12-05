"""
MatchBot — Precios por día, hora y fechas (precios especiales / promos).

Una regla de precio define: nombre, cancha(s), día(s) de la semana, rango de
hora, (opcional) rango de fechas, y el precio. Al cotizar una reserva se busca
la regla que aplique; si ninguna aplica se usa el precio de respaldo
(settings 'precio_respaldo').

Prioridad: las reglas con rango de FECHAS (promos/temporada) ganan sobre las
reglas base; entre iguales, la más reciente.
"""
import logging
import os
from datetime import datetime, date as date_cls

from db.database import execute
from api import settings as st

logger = logging.getLogger("matchbot.pricing")

DOW = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]


def ensure_table():
    execute("""
        CREATE TABLE IF NOT EXISTS price_rules (
            id SERIAL PRIMARY KEY,
            name TEXT,
            courts TEXT,
            weekdays TEXT,
            time_start TEXT,
            time_end TEXT,
            date_start DATE,
            date_end DATE,
            price NUMERIC(10,2),
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)


def _min(hhmm: str, default: int) -> int:
    try:
        h, m = str(hhmm).split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:
        return default


def add(name, courts, weekdays, time_start, time_end, price,
        date_start="", date_end="") -> dict:
    ensure_table()
    name = (name or "").strip()[:80] or "Precio"
    courts = ",".join([c for c in (courts or []) if c])
    weekdays = ",".join(str(int(w)) for w in (weekdays or []))
    try:
        price = float(price)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Precio inválido"}
    ds = de = None
    try:
        if date_start:
            ds = date_cls.fromisoformat(date_start)
        if date_end:
            de = date_cls.fromisoformat(date_end)
    except Exception:
        return {"ok": False, "error": "Fecha inválida"}
    try:
        execute("""INSERT INTO price_rules
            (name,courts,weekdays,time_start,time_end,date_start,date_end,price)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            [name, courts, weekdays, (time_start or "00:00")[:5],
             (time_end or "23:59")[:5], ds, de, price])
    except Exception as e:
        logger.error(f"pricing.add failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


def delete(rid: int):
    try:
        execute("DELETE FROM price_rules WHERE id=%s", [rid])
    except Exception as e:
        logger.error(f"pricing.delete failed: {e}")


def list_all() -> list[dict]:
    ensure_table()
    try:
        rows = execute("SELECT * FROM price_rules WHERE active=TRUE ORDER BY created_at DESC",
                       fetch_all=True) or []
    except Exception as e:
        logger.error(f"pricing.list failed: {e}")
        return []
    out = []
    for r in rows:
        d = dict(r)
        d["court_list"] = [c for c in str(d.get("courts") or "").split(",") if c]
        d["weekday_labels"] = (", ".join(DOW[int(w)] for w in str(d.get("weekdays") or "").split(",") if w != "")
                               or "Todos los días")
        out.append(d)
    return out


def price_for(court: str, local_dt: datetime, duration: int = 90) -> float:
    """Precio aplicable para esa cancha/fecha/hora. Fallback = precio_respaldo."""
    ensure_table()
    try:
        fallback = st.get_float("precio_respaldo", 0) or float(os.getenv("FALLBACK_PRICE", "300"))
    except Exception:
        fallback = float(os.getenv("FALLBACK_PRICE", "300"))
    try:
        rows = execute("SELECT * FROM price_rules WHERE active=TRUE", fetch_all=True) or []
    except Exception as e:
        logger.error(f"price_for query failed: {e}")
        return fallback

    wd = local_dt.weekday()
    minute = local_dt.hour * 60 + local_dt.minute
    day = local_dt.date()
    best = None
    best_dated = False
    best_created = None
    for r in rows:
        courts = [c for c in str(r.get("courts") or "").split(",") if c]
        if courts and court not in courts:
            continue
        wds = [int(w) for w in str(r.get("weekdays") or "").split(",") if w != ""]
        if wds and wd not in wds:
            continue
        ts = _min(r.get("time_start"), 0)
        te = _min(r.get("time_end"), 24 * 60)
        if not (ts <= minute < te):
            continue
        ds, de = r.get("date_start"), r.get("date_end")
        has_dates = bool(ds or de)
        if ds and day < ds:
            continue
        if de and day > de:
            continue
        # Prioridad: con fechas gana; luego el más reciente
        created = r.get("created_at")
        if best is None or (has_dates and not best_dated) or \
           (has_dates == best_dated and created and best_created and created > best_created):
            best = r
            best_dated = has_dates
            best_created = created
    if best is None:
        return fallback
    try:
        return float(best.get("price") or fallback)
    except (TypeError, ValueError):
        return fallback


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg: str = "", ok: bool = True) -> str:
    from api import local_availability as la
    courts = la.courts()
    court_boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="courts" value="{_esc(c["name"])}">'
        f'<span>{_esc(c["name"])}</span></label>' for c in courts)
    dow_full = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    dow_boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="weekdays" value="{i}"><span>{d}</span></label>'
        for i, d in enumerate(dow_full))

    rules = list_all()
    if rules:
        items = ""
        for r in rules:
            canchas = ", ".join(r["court_list"]) or "Todas las canchas"
            fechas = ""
            if r.get("date_start") or r.get("date_end"):
                fechas = f'<div class="rule-d">📆 {r.get("date_start") or "…"} → {r.get("date_end") or "…"}</div>'
            items += (f'<div class="rule"><div class="rule-h"><b>{_esc(r["name"])}</b> '
                      f'<span class="price">${float(r["price"]):.0f}</span></div>'
                      f'<div class="rule-d">🗓️ {_esc(r["weekday_labels"])} · ⏰ {_esc(r["time_start"])}–{_esc(r["time_end"])}</div>'
                      f'<div class="rule-d">🎾 {_esc(canchas)}</div>{fechas}'
                      f'<form method="post" action="/api/panel/precio/borrar" '
                      f'onsubmit="return confirm(\'¿Quitar esta regla de precio?\')">'
                      f'<input type="hidden" name="id" value="{r["id"]}">'
                      f'<button class="btn-del">🗑️ Quitar</button></form></div>')
        lista = f'<div class="rules">{items}</div>'
    else:
        lista = '<div class="empty">Aún no hay reglas de precio. Se usa el precio de respaldo.</div>'

    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Precios — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--ink:#143024;--muted:#6a807c;--line:#e3ece8;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#f1f6f3;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.9;font-size:14px;text-decoration:none}}
.wrap{{max-width:720px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:18px;margin:16px 0}}
h2{{font-size:17px;margin:0 0 6px;color:var(--green-d)}}
.hint{{font-size:13px;color:var(--muted);margin:0 0 10px}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 4px;text-transform:uppercase;letter-spacing:.3px}}
input[type=text],input[type=time],input[type=date],input[type=number]{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.row{{display:flex;gap:10px}}.row>div{{flex:1}}
.checks{{display:flex;flex-wrap:wrap;gap:8px;margin-top:6px}}
.ck{{display:inline-flex;align-items:center;gap:6px;background:#f3f8f6;border:1.5px solid var(--line);border-radius:10px;padding:8px 12px;font-size:14px;font-weight:600;cursor:pointer}}
.ck input{{accent-color:var(--green);width:18px;height:18px}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:16px}}
.rule{{border:1px solid var(--line);border-left:5px solid var(--green);border-radius:12px;padding:14px;margin:10px 0}}
.rule-h{{font-size:16px;display:flex;justify-content:space-between;align-items:center}}
.price{{background:#e7f5ec;color:#1f7a37;font-weight:800;padding:3px 10px;border-radius:8px}}
.rule-d{{color:var(--muted);font-size:14px;margin-top:3px}}
.btn-del{{background:#fff;color:var(--danger);border:1.5px solid var(--danger);border-radius:10px;padding:8px 12px;font-size:13px;font-weight:700;cursor:pointer;margin-top:10px}}
.empty{{text-align:center;color:var(--muted);padding:30px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>💲 Precios por día y hora</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
<h2>Nueva regla de precio</h2>
<p class="hint">Define un precio para ciertos días, horas y canchas. Para una
promo temporal, agrega un rango de fechas. Si nada aplica, se usa el precio de respaldo de Configuración.</p>
<form method="post" action="/api/panel/precio">
  <label class="fld">Nombre</label>
  <input type="text" name="name" placeholder="Ej. Horario pico, Promo fin de semana" required>
  <div class="row">
    <div><label class="fld">Precio (MXN)</label><input type="number" name="price" step="10" min="0" required></div>
  </div>
  <label class="fld">Día(s) — vacío = todos</label>
  <div class="checks">{dow_boxes}</div>
  <div class="row">
    <div><label class="fld">Desde la hora</label><input type="time" name="time_start" value="06:30"></div>
    <div><label class="fld">Hasta la hora</label><input type="time" name="time_end" value="23:30"></div>
  </div>
  <label class="fld">Cancha(s) — vacío = todas</label>
  <div class="checks">{court_boxes}</div>
  <label class="fld">Promo: rango de fechas (opcional)</label>
  <div class="row">
    <div><input type="date" name="date_start"></div>
    <div><input type="date" name="date_end"></div>
  </div>
  <button class="btn" type="submit">Guardar precio</button>
</form>
</div>
<div class="card"><h2>Reglas de precio activas</h2>{lista}</div>
</div></body></html>"""
