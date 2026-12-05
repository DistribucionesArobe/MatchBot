"""
MatchBot — Días festivos / cierres del club.

Permite marcar fechas (o rangos) en las que el club NO abre: Navidad, frío,
mantenimiento, etc. La disponibilidad local respeta estas fechas: ese día no
se ofrecen horarios ni en el bot ni en la página del cliente.
"""
import logging
from datetime import date as date_cls

from db.database import execute

logger = logging.getLogger("matchbot.holidays")


def ensure_table():
    execute("""
        CREATE TABLE IF NOT EXISTS holidays (
            id SERIAL PRIMARY KEY,
            name TEXT,
            start_date DATE,
            end_date DATE,
            annual BOOLEAN DEFAULT FALSE,
            month INT,
            day INT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    # Columnas nuevas para tablas que ya existían
    for col, ddl in (("annual", "BOOLEAN DEFAULT FALSE"), ("month", "INT"), ("day", "INT")):
        try:
            execute(f"ALTER TABLE holidays ADD COLUMN IF NOT EXISTS {col} {ddl}")
        except Exception:
            pass


def add(name: str, start_date: str, end_date: str = "", annual: bool = False) -> dict:
    ensure_table()
    name = (name or "").strip()[:80] or "Cerrado"
    try:
        sd = date_cls.fromisoformat(start_date)
    except Exception:
        return {"ok": False, "error": "Fecha inválida"}
    if annual:
        # Se repite cada año: guardamos día y mes
        try:
            execute("""INSERT INTO holidays (name, annual, month, day)
                       VALUES (%s, TRUE, %s, %s)""", [name, sd.month, sd.day])
        except Exception as e:
            logger.error(f"holidays.add annual failed: {e}")
            return {"ok": False, "error": "No se pudo guardar"}
        return {"ok": True}
    # Cierre temporal por rango
    try:
        ed = date_cls.fromisoformat(end_date) if end_date else sd
    except Exception:
        ed = sd
    if ed < sd:
        ed = sd
    try:
        execute("""INSERT INTO holidays (name, start_date, end_date, annual)
                   VALUES (%s,%s,%s,FALSE)""", [name, sd, ed])
    except Exception as e:
        logger.error(f"holidays.add failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True}


def delete(hid: int):
    try:
        execute("DELETE FROM holidays WHERE id=%s", [hid])
    except Exception as e:
        logger.error(f"holidays.delete failed: {e}")


def list_all() -> list[dict]:
    ensure_table()
    try:
        rows = execute("SELECT * FROM holidays ORDER BY start_date DESC", fetch_all=True) or []
    except Exception as e:
        logger.error(f"holidays.list failed: {e}")
        return []
    return [dict(r) for r in rows]


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg: str = "", ok: bool = True) -> str:
    import os
    from datetime import datetime, timedelta
    offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
    today = (datetime.utcnow() + timedelta(hours=offset)).date().isoformat()
    rows = list_all()
    MESES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

    def fmt(d):
        return f"{d.day} {MESES[d.month]} {d.year}" if d else ""
    if rows:
        items = ""
        for r in rows:
            if r.get("annual"):
                rango = f'{r.get("day")} {MESES[int(r.get("month") or 1)]} · cada año 🔁'
            else:
                rango = fmt(r["start_date"])
                if r.get("end_date") and r["end_date"] != r["start_date"]:
                    rango += " → " + fmt(r["end_date"])
            items += (f'<div class="rule"><div class="rule-h"><b>{_esc(r["name"])}</b></div>'
                      f'<div class="rule-d">📅 {rango}</div>'
                      f'<form method="post" action="/api/panel/festivo/borrar" '
                      f'onsubmit="return confirm(\'¿Quitar este día festivo?\')">'
                      f'<input type="hidden" name="id" value="{r["id"]}">'
                      f'<button class="btn-del">🗑️ Quitar</button></form></div>')
        lista = f'<div class="rules">{items}</div>'
    else:
        lista = '<div class="empty">Aún no hay días cerrados. Agrega el primero arriba. 👆</div>'

    aviso = ""
    if msg:
        aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>'

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Días festivos — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--ink:#143024;--muted:#6a807c;--line:#e3ece8;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#f1f6f3;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.9;font-size:14px;text-decoration:none}}
.wrap{{max-width:620px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:18px;margin:16px 0}}
h2{{font-size:17px;margin:0 0 12px;color:var(--green-d)}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 4px;text-transform:uppercase;letter-spacing:.3px}}
input{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.row{{display:flex;gap:10px}}.row>div{{flex:1}}
.hint{{font-size:13px;color:var(--muted);margin:6px 0 0}}
.ckbig{{display:flex;align-items:center;gap:10px;background:#eef7f3;border:1.5px solid var(--line);border-radius:12px;padding:12px 14px;margin:12px 0;font-size:15px;font-weight:700;cursor:pointer}}
.ckbig input{{width:22px;height:22px;accent-color:var(--green)}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:16px}}
.rule{{border:1px solid var(--line);border-left:5px solid var(--danger);border-radius:12px;padding:14px;margin:10px 0}}
.rule-h{{font-size:16px}}.rule-d{{color:var(--muted);font-size:14px;margin-top:3px}}
.btn-del{{background:#fff;color:var(--danger);border:1.5px solid var(--danger);border-radius:10px;padding:8px 12px;font-size:13px;font-weight:700;cursor:pointer;margin-top:10px}}
.empty{{text-align:center;color:var(--muted);padding:30px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>📅 Días festivos / cierres</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
<h2>Cerrar una fecha</h2>
<form method="post" action="/api/panel/festivo">
  <label class="fld">Motivo</label>
  <input type="text" name="name" placeholder="Ej. Navidad, Año Nuevo, mantenimiento" required>
  <label class="ckbig"><input type="checkbox" name="annual" value="1" checked
    onchange="document.getElementById('endwrap').style.display=this.checked?'none':'block'">
    <span>🔁 Se repite cada año (ej. 25 dic, 1 ene)</span></label>
  <div class="row">
    <div><label class="fld">Fecha</label><input type="date" name="start_date" value="{today}" required></div>
    <div id="endwrap" style="display:none"><label class="fld">Hasta (solo cierre temporal)</label><input type="date" name="end_date"></div>
  </div>
  <p class="hint">Si marcas "cada año", solo cuenta el <b>día y el mes</b> (se repite siempre). Desmárcalo para un cierre temporal con fechas exactas (ej. frío este fin de semana).</p>
  <button class="btn" type="submit">Cerrar esta fecha</button>
</form>
</div>
<div class="card"><h2>Días cerrados</h2>{lista}</div>
</div></body></html>"""


def is_closed(date_str: str) -> tuple[bool, str]:
    """¿El club está cerrado esa fecha? → (True/False, nombre del festivo)."""
    ensure_table()
    try:
        d = date_cls.fromisoformat(date_str)
    except Exception:
        return (False, "")
    try:
        row = execute("""
            SELECT name FROM holidays
            WHERE (COALESCE(annual,FALSE)=TRUE AND month=%s AND day=%s)
               OR (COALESCE(annual,FALSE)=FALSE AND start_date <= %s AND end_date >= %s)
            LIMIT 1
        """, [d.month, d.day, d, d], fetch_one=True)
    except Exception as e:
        logger.error(f"holidays.is_closed failed: {e}")
        return (False, "")
    return (True, row["name"]) if row else (False, "")
