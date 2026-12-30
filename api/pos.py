"""
MatchBot — Integración con el POS (Sistema Mostrador).

Cuando el staff marca una reserva como PAGADA (con su forma de pago), además de
actualizar la base de MatchBot, se dispara un webhook al Sistema Mostrador para
que el ingreso entre al Corte Z junto con tiendita y bar:

  POST {pos_webhook_url}
  headers: X-API-Key: {pos_api_key}
  body: {empresa_id, monto, forma_pago:<código>, fuente:"matchbot",
         ref:<match_id>, concepto, fecha}

Config (editable en /panel/config):
  pos_webhook_url, pos_api_key, pos_empresa_id,
  pos_formas = "efectivo:01,debito:02,transferencia:03,credito:04"
"""
import logging
import os
from datetime import datetime, timedelta

import httpx

from db.database import execute
from api import settings as st

logger = logging.getLogger("matchbot.pos")
OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))

FORMAS = [("efectivo", "Efectivo"), ("debito", "Débito"),
          ("transferencia", "Transferencia"), ("credito", "Crédito")]


def ensure_cols():
    for col, ddl in (("paid", "BOOLEAN DEFAULT FALSE"),
                     ("forma_pago", "TEXT"),
                     ("paid_at", "TIMESTAMP"),
                     ("pos_sent", "BOOLEAN DEFAULT FALSE")):
        try:
            execute(f"ALTER TABLE bookings_mirror ADD COLUMN IF NOT EXISTS {col} {ddl}")
        except Exception:
            pass


def _forma_code(forma: str) -> str:
    """Convierte 'efectivo' → el código que espera el POS (de pos_formas)."""
    raw = st.get("pos_formas", "efectivo:01,debito:02,transferencia:03,credito:04")
    for part in raw.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            if k.strip().lower() == (forma or "").strip().lower():
                return v.strip()
    return forma or ""


async def _send_webhook(match_id: str, monto: float, forma: str, concepto: str, when_local):
    url = st.get("pos_webhook_url", "").strip()
    if not url:
        return {"ok": False, "skipped": "sin pos_webhook_url"}
    key = st.get("pos_api_key", "").strip()
    try:
        empresa = int(st.get_float("pos_empresa_id", 0))
    except Exception:
        empresa = 0
    payload = {
        "empresa_id": empresa,
        "monto": round(float(monto or 0), 2),
        "forma_pago": _forma_code(forma),
        "fuente": "matchbot",
        "ref": match_id,
        "concepto": concepto[:120],
        "fecha": (when_local or datetime.utcnow()).strftime("%Y-%m-%d %H:%M"),
    }
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-API-Key"] = key
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(url, json=payload, headers=headers)
        if 200 <= r.status_code < 300:
            execute("UPDATE bookings_mirror SET pos_sent=TRUE WHERE match_id=%s", [match_id])
            return {"ok": True}
        logger.warning(f"POS webhook {r.status_code}: {r.text[:200]}")
        return {"ok": False, "error": f"POS respondió {r.status_code}"}
    except Exception as e:
        logger.error(f"POS webhook error: {e}")
        return {"ok": False, "error": str(e)[:150]}


async def mark_paid(match_id: str, forma: str, monto=None, by: str = "panel") -> dict:
    ensure_cols()
    row = execute("SELECT * FROM bookings_mirror WHERE match_id=%s", [match_id], fetch_one=True)
    if not row:
        return {"ok": False, "error": "Reserva no encontrada"}
    row = dict(row)
    if monto in (None, ""):
        monto = float(row.get("price") or 0)
    try:
        monto = float(monto)
    except (TypeError, ValueError):
        monto = float(row.get("price") or 0)
    try:
        execute("""UPDATE bookings_mirror SET paid=TRUE, forma_pago=%s, price=%s,
                   payment_type='PAGADO', paid_at=NOW(), updated_at=NOW() WHERE match_id=%s""",
                [forma, monto, match_id])
    except Exception as e:
        logger.error(f"mark_paid update failed: {e}")
        return {"ok": False, "error": "No se pudo marcar pagada"}
    when_local = (row.get("start_utc") + timedelta(hours=OFFSET)) if row.get("start_utc") else None
    concepto = f"{row.get('court','')} · {row.get('customer_name','')}"
    # Registrar en la CAJA de MatchBot (para el corte del día)
    try:
        from api import caja
        src = row.get("source") or ""
        caja_src = "clase" if src in ("clase",) else ("salon" if src in ("salon",) else "cancha")
        caja.record_sale(monto, forma, [{"n": concepto, "p": monto, "q": 1}],
                         source=caja_src, ref=match_id, vendedor=by)
    except Exception as e:
        logger.warning(f"caja record from court failed: {e}")
    # Webhook al POS central (opcional, si está configurado)
    hook = await _send_webhook(match_id, monto, forma, concepto, when_local)
    return {"ok": True, "pos": hook}


def por_cobrar(days_ahead: int = 2) -> list[dict]:
    """Reservas (hoy y próximos días) aún no pagadas ni canceladas."""
    ensure_cols()
    now_local = datetime.utcnow() + timedelta(hours=OFFSET)
    start = (now_local.replace(hour=0, minute=0, second=0) - timedelta(days=1)) - timedelta(hours=OFFSET)
    end = (now_local.replace(hour=0, minute=0, second=0) + timedelta(days=days_ahead + 1)) - timedelta(hours=OFFSET)
    try:
        rows = execute("""SELECT match_id, court, sport, start_utc, duration, customer_name,
                                 phone10, price, COALESCE(paid,FALSE) AS paid, source
                          FROM bookings_mirror
                          WHERE COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
                            AND COALESCE(paid,FALSE)=FALSE
                            AND start_utc >= %s AND start_utc < %s
                          ORDER BY start_utc""", [start, end], fetch_all=True) or []
    except Exception as e:
        logger.error(f"por_cobrar failed: {e}")
        return []
    out = []
    for r in rows:
        loc = r["start_utc"] + timedelta(hours=OFFSET) if r["start_utc"] else None
        out.append({"match_id": r["match_id"], "court": r["court"], "local": loc,
                    "name": r["customer_name"] or "Reserva", "phone": r["phone10"] or "",
                    "price": float(r["price"] or 0), "source": r["source"]})
    return out


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg="", ok=True):
    items = por_cobrar()
    DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
    MES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
    url_set = bool(st.get("pos_webhook_url", "").strip())
    rows = ""
    for it in items:
        c = it["local"]
        cuando = f'{DIAS[c.weekday()]} {c.day} {MES[c.month]} · {c.strftime("%H:%M")}' if c else ""
        opts = "".join(f'<option value="{k}">{v}</option>' for k, v in FORMAS)
        rows += (
            f'<div class="r"><div class="ri"><b>{_esc(it["name"])}</b>'
            f'<div class="rd">{_esc(it["court"])} · {cuando}{" · +52 "+_esc(it["phone"]) if it["phone"] else ""}</div></div>'
            f'<form method="post" action="/api/panel/cobrar" class="cf">'
            f'<input type="hidden" name="match_id" value="{_esc(it["match_id"])}">'
            f'<input type="number" name="monto" value="{it["price"]:.0f}" step="10" min="0" class="m">'
            f'<select name="forma">{opts}</select>'
            f'<button class="cob">💵 Cobrada</button></form></div>')
    lista = rows or '<div class="empty">🎉 No hay reservas por cobrar. Todo al corriente.</div>'
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    warn = "" if url_set else ('<div class="aviso err">⚠️ Falta configurar el POS (URL del webhook) en '
                               '⚙️ Configuración. Por ahora se marca pagada en MatchBot pero NO se envía al POS.</div>')
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Por cobrar — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}}
*{{box-sizing:border-box}} body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.9;font-size:14px;text-decoration:none}}
.wrap{{max-width:720px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:16px;margin:16px 0}}
.r{{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:12px 0;border-top:1px solid var(--line);flex-wrap:wrap}}
.r:first-of-type{{border-top:0}} .rd{{color:var(--muted);font-size:13px;margin-top:2px}}
.cf{{display:flex;gap:6px;align-items:center}} .cf .m{{width:80px;padding:9px;border:1.5px solid var(--line);border-radius:9px;font-size:15px}}
.cf select{{padding:9px;border:1.5px solid var(--line);border-radius:9px;font-size:14px}}
.cob{{background:var(--green);color:#fff;border:0;border-radius:9px;padding:10px 12px;font-weight:800;cursor:pointer;white-space:nowrap}}
.empty{{text-align:center;color:var(--muted);padding:26px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
.hint{{font-size:13px;color:var(--muted);text-align:center;margin-top:10px}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>💵 Por cobrar en caja</h1></div></header>
<div class="wrap">
{warn}{aviso}
<div class="card">{lista}</div>
<p class="hint">Al tocar <b>Cobrada</b> se marca pagada aquí y (si el POS está configurado) se manda al Sistema Mostrador con su forma de pago, para que entre al mismo Corte Z.</p>
</div></body></html>"""
