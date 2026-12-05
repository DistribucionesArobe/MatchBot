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
            pct_off NUMERIC(5,2),
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    try:
        execute("ALTER TABLE price_rules ADD COLUMN IF NOT EXISTS pct_off NUMERIC(5,2)")
    except Exception:
        pass


def _min(hhmm: str, default: int) -> int:
    try:
        h, m = str(hhmm).split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:
        return default


def add(name, courts, weekdays, time_start, time_end, price,
        date_start="", date_end="", pct_off=None) -> dict:
    ensure_table()
    name = (name or "").strip()[:80] or "Franja"
    courts = ",".join([c for c in (courts or []) if c])
    weekdays = ",".join(str(int(w)) for w in (weekdays or []))
    # ¿Descuento % o precio fijo?
    pct = None
    if pct_off not in (None, "", 0, "0"):
        try:
            pct = float(pct_off)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Descuento inválido"}
        price_v = None
    else:
        try:
            price_v = float(price)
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
            (name,courts,weekdays,time_start,time_end,date_start,date_end,price,pct_off)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [name, courts, weekdays, (time_start or "00:00")[:5],
             (time_end or "23:59")[:5], ds, de, price_v, pct])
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
    # Precio base según deporte de la cancha (fútbol tiene su propio precio)
    sport = ""
    try:
        from api import local_availability as la
        for c in la.courts():
            if c["name"] == court:
                sport = c["sport"]
                break
    except Exception:
        pass
    try:
        if "FOOT" in sport.upper() or "FUT" in sport.upper():
            fallback = st.get_float("precio_futbol", 0) or float(os.getenv("FOOTBALL_PRICE", "400"))
        else:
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

    def _matches(r):
        courts = [c for c in str(r.get("courts") or "").split(",") if c]
        if courts and court not in courts:
            return False
        wds = [int(w) for w in str(r.get("weekdays") or "").split(",") if w != ""]
        if wds and wd not in wds:
            return False
        ts = _min(r.get("time_start"), 0)
        te = _min(r.get("time_end"), 24 * 60)
        if not (ts <= minute < te):
            return False
        ds, de = r.get("date_start"), r.get("date_end")
        if ds and day < ds:
            return False
        if de and day > de:
            return False
        return True

    best = None
    best_dated = False
    best_created = None
    best_discount = 0.0
    for r in rows:
        if not _matches(r):
            continue
        pct = r.get("pct_off")
        if pct not in (None, ""):
            # Regla de descuento %: tomamos el mayor
            try:
                best_discount = max(best_discount, float(pct))
            except (TypeError, ValueError):
                pass
            continue
        # Regla de precio fijo: prioridad por fechas y recencia
        ds, de = r.get("date_start"), r.get("date_end")
        has_dates = bool(ds or de)
        created = r.get("created_at")
        if best is None or (has_dates and not best_dated) or \
           (has_dates == best_dated and created and best_created and created > best_created):
            best = r
            best_dated = has_dates
            best_created = created

    base = fallback
    if best is not None:
        try:
            base = float(best.get("price") or fallback)
        except (TypeError, ValueError):
            base = fallback
    if best_discount > 0:
        base = base * (1 - min(best_discount, 100) / 100.0)
    return round(base, 2)


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg: str = "", ok: bool = True) -> str:
    from api import local_availability as la
    from api import settings as st
    courts = la.courts()
    court_boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="courts" value="{_esc(c["name"])}">'
        f'<span>{_esc(c["name"])}</span></label>' for c in courts)
    dow_full = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    dow_boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="weekdays" value="{i}"><span>{d}</span></label>'
        for i, d in enumerate(dow_full))

    try:
        base = st.get_float("precio_respaldo", 0)
    except Exception:
        base = 0

    rules = list_all()
    # Agrupar franjas por día de la semana
    by_day = {i: [] for i in range(7)}
    for r in rules:
        wds = [int(w) for w in str(r.get("weekdays") or "").split(",") if w != ""]
        if not wds:
            wds = list(range(7))
        for wd in wds:
            by_day[wd].append(r)

    def band_line(r):
        canchas = ", ".join(r["court_list"]) if r["court_list"] else "todas"
        promo = ""
        if r.get("date_start") or r.get("date_end"):
            promo = ' <span class="promo">promo</span>'
        pct = r.get("pct_off")
        if pct not in (None, ""):
            val = f'<span class="bprice disc">-{float(pct):.0f}%</span>'
        else:
            val = f'<span class="bprice">${float(r.get("price") or 0):.0f}</span>'
        return (f'<div class="band"><div class="band-i">'
                f'<span class="hrs">{_esc(r["time_start"])}–{_esc(r["time_end"])}</span>'
                f'{val}{promo}</div>'
                f'<div class="band-d">{_esc(r["name"])} · 🎾 {_esc(canchas)}</div>'
                f'<form method="post" action="/api/panel/precio/borrar" style="display:inline" '
                f'onsubmit="return confirm(\'¿Quitar esta franja?\')">'
                f'<input type="hidden" name="id" value="{r["id"]}">'
                f'<button class="x">✕</button></form></div>')

    day_rows = ""
    for i, d in enumerate(dow_full):
        bands = sorted(by_day[i], key=lambda r: _min(r.get("time_start"), 0))
        if bands:
            inner = "".join(band_line(b) for b in bands)
        else:
            inner = f'<div class="band empty-b">Sin franjas · se cobra el precio base (${base:.0f})</div>'
        day_rows += (f'<div class="dayrow"><div class="dayname">{d}</div>'
                     f'<div class="bands">{inner}</div></div>')

    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Precios — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.92;font-size:14px;text-decoration:none}}
.wrap{{max-width:680px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:18px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:20px;margin:16px 0}}
.card h2{{font-size:17px;margin:0 0 4px;color:var(--green-d)}}
.card .sub{{font-size:13px;color:var(--muted);margin:0 0 12px}}
.dayrow{{padding:12px 0;border-top:1px solid var(--line)}}
.dayrow:first-of-type{{border-top:0}}
.dayname{{font-weight:800;font-size:15px;margin-bottom:8px}}
.bands{{display:flex;flex-direction:column;gap:8px}}
.band{{background:#f3f8f6;border:1.5px solid var(--line);border-radius:12px;padding:10px 12px;position:relative}}
.band-i{{display:flex;align-items:center;gap:10px}}
.hrs{{font-weight:800;font-size:15px}}
.bprice{{background:#e7f5ec;color:#1f7a37;font-weight:800;padding:2px 10px;border-radius:8px;font-size:14px}}
.bprice.disc{{background:#fdeaea;color:#c0392b}}
.promo{{background:#fff4e0;color:#b8860b;font-weight:800;padding:2px 8px;border-radius:7px;font-size:11px;text-transform:uppercase}}
.seg{{display:flex;gap:8px;margin-top:6px}}
.seg label{{flex:1;text-align:center;background:#f3f8f6;border:1.5px solid var(--line);border-radius:10px;padding:10px;font-weight:700;font-size:14px;cursor:pointer}}
.seg input{{display:none}}
.seg input:checked+span{{color:var(--green-d)}}
.seg label:has(input:checked){{background:#e7f5ec;border-color:var(--green)}}
.quick{{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}}
.todaybtn{{flex:1;background:#fff4e0;color:#b8860b;border:1.5px solid #e9cf8a;border-radius:10px;padding:10px 12px;font-size:14px;font-weight:800;cursor:pointer;white-space:nowrap}}
.band-d{{color:var(--muted);font-size:13px;margin-top:3px}}
.empty-b{{color:var(--muted);font-size:13px;background:transparent;border-style:dashed}}
.x{{position:absolute;top:8px;right:8px;background:#fff;border:1.5px solid var(--line);color:var(--danger);
border-radius:8px;width:28px;height:28px;font-size:14px;font-weight:800;cursor:pointer;line-height:1}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase;letter-spacing:.3px}}
input[type=text],input[type=time],input[type=date],input[type=number]{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.two{{display:flex;gap:12px}}.two>div{{flex:1}}
.checks{{display:flex;flex-wrap:wrap;gap:8px;margin-top:6px}}
.ck{{display:inline-flex;align-items:center;gap:6px;background:#f3f8f6;border:1.5px solid var(--line);border-radius:10px;padding:8px 12px;font-size:14px;font-weight:600;cursor:pointer}}
.ck input{{accent-color:var(--green);width:18px;height:18px}}
details{{margin-top:12px}} summary{{cursor:pointer;font-weight:700;color:var(--green-d);font-size:14px}}
.hint{{font-size:13px;color:var(--muted);margin-top:8px}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:16px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>💲 Precios por día y hora</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
  <h2>➕ Agregar franja de precio</h2>
  <p class="sub">Elige el precio para ciertos días y una franja de horas. Puedes crear varias franjas por día.</p>
  <form method="post" action="/api/panel/precio" id="pf">
    <label class="fld">Tipo</label>
    <div class="seg">
      <label><input type="radio" name="modo" value="fijo" checked onchange="onModo()"><span>💲 Precio fijo</span></label>
      <label><input type="radio" name="modo" value="desc" onchange="onModo()"><span>🏷️ % de descuento</span></label>
    </div>
    <div id="box-fijo">
      <label class="fld">Precio (MXN)</label>
      <input type="number" name="price" step="10" min="0" placeholder="Ej. 300">
    </div>
    <div id="box-desc" style="display:none">
      <label class="fld">Descuento (%)</label>
      <input type="number" name="pct_off" step="5" min="0" max="100" placeholder="Ej. 50">
    </div>
    <div class="two">
      <div><label class="fld">Desde la hora</label><input type="time" name="time_start" value="06:30"></div>
      <div><label class="fld">Hasta la hora</label><input type="time" name="time_end" value="23:30"></div>
    </div>
    <label class="fld">Días (ninguno = todos)</label>
    <div class="checks">{dow_boxes}</div>
    <label class="fld">Vigencia (opcional) — vacío = siempre</label>
    <div class="two">
      <div><label class="fld" style="margin-top:0">Desde</label><input type="date" name="date_start" id="d1"></div>
      <div><label class="fld" style="margin-top:0">Hasta</label><input type="date" name="date_end" id="d2"></div>
    </div>
    <div class="quick">
      <button type="button" class="todaybtn" onclick="rango(0)">⚡ Hoy</button>
      <button type="button" class="todaybtn" onclick="rango(6)">📅 7 días</button>
      <button type="button" class="todaybtn" onclick="finde()">🎾 Este fin</button>
    </div>
    <details style="margin-top:12px">
      <summary>Más opciones (nombre, canchas)</summary>
      <label class="fld">Nombre (opcional)</label>
      <input type="text" name="name" placeholder="Ej. Horario pico, Promo relámpago">
      <label class="fld">Cancha(s) — ninguna = todas</label>
      <div class="checks">{court_boxes}</div>
    </details>
    <button class="btn" type="submit">Guardar</button>
  </form>
  <script>
  function onModo(){{
    var desc=document.querySelector('input[name=modo]:checked').value==='desc';
    document.getElementById('box-fijo').style.display=desc?'none':'block';
    document.getElementById('box-desc').style.display=desc?'block':'none';
  }}
  function iso(d){{return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);}}
  function sugerirDesc(){{
    if(!document.querySelector('input[name=pct_off]').value){{
      document.querySelector('input[name=modo][value=desc]').checked=true;onModo();
      document.querySelector('input[name=pct_off]').value=50;
    }}
  }}
  function rango(dias){{
    var t=new Date();var e=new Date();e.setDate(e.getDate()+dias);
    document.getElementById('d1').value=iso(t);document.getElementById('d2').value=iso(e);
    sugerirDesc();
  }}
  function finde(){{
    var t=new Date();var g=t.getDay();           // 0=dom
    var addSat=(6-g+7)%7;var sat=new Date();sat.setDate(t.getDate()+addSat);
    var sun=new Date(sat);sun.setDate(sat.getDate()+1);
    document.getElementById('d1').value=iso(sat);document.getElementById('d2').value=iso(sun);
    sugerirDesc();
  }}
  </script>
</div>
<div class="card">
  <h2>🗓️ Precios por día</h2>
  <p class="sub">Precio base si nada aplica: <b>${base:.0f}</b> (se cambia en Configuración).</p>
  {day_rows}
</div>
</div></body></html>"""
