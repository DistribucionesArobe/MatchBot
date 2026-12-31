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
    # Pagos por participante de una reserva (pago dividido)
    try:
        execute("""CREATE TABLE IF NOT EXISTS booking_payments (
            id SERIAL PRIMARY KEY, match_id TEXT, participante TEXT, amount NUMERIC(10,2),
            forma TEXT, created_by TEXT, created_at TIMESTAMP DEFAULT NOW())""")
    except Exception:
        pass


def _guests(match_id):
    try:
        rows = execute("SELECT name, phone10 FROM booking_guests WHERE match_id=%s ORDER BY id",
                       [match_id], fetch_all=True) or []
        return [{"name": r["name"], "phone": r.get("phone10") or ""} for r in rows]
    except Exception:
        return []


def booking_cobro_state(match_id):
    """Participantes de la reserva con su parte y lo ya pagado."""
    ensure_cols()
    row = execute("SELECT * FROM bookings_mirror WHERE match_id=%s", [match_id], fetch_one=True)
    if not row:
        return None
    row = dict(row)
    price = float(row.get("price") or 0)
    # Participantes = titular + invitados
    titular = (row.get("customer_name") or "Titular").split("(")[0].strip() or "Titular"
    parts = [{"name": titular, "phone": row.get("phone10") or ""}]
    parts += _guests(match_id)
    n = max(1, len(parts))
    split = round(price / n, 2)
    # Pagos ya hechos por participante
    pagos = execute("SELECT participante, COALESCE(SUM(amount),0) AS a FROM booking_payments "
                    "WHERE match_id=%s GROUP BY participante", [match_id], fetch_all=True) or []
    paid_by = {p["participante"]: float(p["a"]) for p in pagos}
    paid_total = sum(paid_by.values())
    for p in parts:
        p["share"] = split
        p["paid"] = paid_by.get(p["name"], 0) >= split - 0.01 and split > 0
    loc = (row["start_utc"] + timedelta(hours=OFFSET)) if row.get("start_utc") else None
    return {"match_id": match_id, "court": row.get("court"), "price": price,
            "paid_total": paid_total, "remaining": max(0, price - paid_total),
            "fully_paid": bool(row.get("paid")) or (price > 0 and paid_total >= price - 0.01),
            "when": loc, "source": row.get("source"), "participants": parts,
            "customer": row.get("customer_name")}


async def cobrar_participante(match_id, participante, amount, forma, by="panel"):
    ensure_cols()
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Monto inválido"}
    if amount <= 0:
        return {"ok": False, "error": "Monto inválido"}
    row = execute("SELECT * FROM bookings_mirror WHERE match_id=%s", [match_id], fetch_one=True)
    if not row:
        return {"ok": False, "error": "Reserva no encontrada"}
    row = dict(row)
    forma = (forma or "efectivo").strip().lower()
    # Pago con monedero: descuenta saldo del cliente (no entra efectivo nuevo)
    saldo_rest = None
    if forma == "monedero":
        from api import wallet
        phone = row.get("phone10") or ""
        if not phone:
            return {"ok": False, "error": "La reserva no tiene teléfono para el monedero"}
        try:
            bal = wallet.balance(phone)
        except Exception:
            bal = 0
        if bal + 0.01 < amount:
            return {"ok": False, "error": f"Saldo insuficiente (tiene ${bal:.0f})"}
        saldo_rest = wallet.debit(phone, amount, match_id=match_id,
                                  concept=f"Pago reserva ({participante})")
    execute("""INSERT INTO booking_payments (match_id, participante, amount, forma, created_by)
               VALUES (%s,%s,%s,%s,%s)""", [match_id, participante[:80], amount, forma, by])
    # A la caja (para el corte)
    try:
        from api import caja
        src = row.get("source") or ""
        csrc = "clase" if src == "clase" else ("salon" if src == "salon" else "cancha")
        caja.record_sale(amount, forma, [{"n": f"{row.get('court','')} · {participante}", "p": amount, "q": 1}],
                         source=csrc, ref=match_id, vendedor=by)
    except Exception as e:
        logger.warning(f"caja from cobro failed: {e}")
    # ¿Ya se pagó todo?
    st = booking_cobro_state(match_id)
    if st and st["remaining"] <= 0.01:
        execute("UPDATE bookings_mirror SET paid=TRUE, paid_at=NOW() WHERE match_id=%s", [match_id])
    # Webhook opcional
    when_local = (row.get("start_utc") + timedelta(hours=OFFSET)) if row.get("start_utc") else None
    await _send_webhook(match_id + "-" + participante[:8], amount, forma,
                        f"{row.get('court','')} · {participante}", when_local)
    return {"ok": True}


def cobro_estado_json(match_id):
    """Datos que necesita el modal de cobro en el calendario."""
    st = booking_cobro_state(match_id)
    if not st:
        return None
    court = (st.get("court") or "")
    single = any(w in court.lower() for w in ("futbol", "fútbol", "salón", "salon"))
    parts = st.get("participants") or []
    titular = parts[0]["name"] if parts else (st.get("customer") or "Titular")
    # Jugadores sugeridos: los que haya (titular + invitados), o 4 en pádel / 1 en futbol-salón
    names = [p["name"] for p in parts]
    if len(names) <= 1:
        n = 1 if single else 4
        names = [titular] + [f"Jugador {i}" for i in range(2, n + 1)]
    loc = st.get("when")
    return {"ok": True, "match_id": match_id, "court": court,
            "price": st["price"], "paid_total": st["paid_total"],
            "remaining": st["remaining"], "fully_paid": st["fully_paid"],
            "titular": titular, "players": names,
            "when": loc.strftime("%d/%m %H:%M") if loc else ""}


async def cobrar_multi(match_id, lines, by="panel"):
    """Registra varios pagos (uno por jugador) en un solo movimiento.
    lines = [{participante, monto, forma}]. Evita el doble cobro: es un solo guardado."""
    captured = 0
    for ln in (lines or []):
        try:
            monto = float(ln.get("monto"))
        except (TypeError, ValueError):
            continue
        if monto <= 0:
            continue
        res = await cobrar_participante(match_id, ln.get("participante") or "Jugador",
                                        monto, ln.get("forma") or "efectivo", by)
        if not res.get("ok"):
            return res  # p.ej. saldo insuficiente en monedero
        captured += 1
    if not captured:
        return {"ok": False, "error": "No capturaste ningún pago"}
    st = booking_cobro_state(match_id)
    return {"ok": True, "paid_total": st["paid_total"], "remaining": st["remaining"],
            "fully_paid": st["fully_paid"], "price": st["price"]}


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
            f'<div class="cf">'
            f'<form method="post" action="/api/panel/cobrar" class="cf">'
            f'<input type="hidden" name="match_id" value="{_esc(it["match_id"])}">'
            f'<input type="number" name="monto" value="{it["price"]:.0f}" step="10" min="0" class="m">'
            f'<select name="forma">{opts}</select>'
            f'<button class="cob">💵 Cobrada</button></form>'
            f'<a class="split" href="/panel/cobrar/{_esc(it["match_id"])}" title="Pago dividido por jugador">👥</a>'
            f'</div></div>')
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
.split{{display:inline-flex;align-items:center;justify-content:center;width:40px;height:40px;border:1.5px solid var(--line);border-radius:9px;text-decoration:none;font-size:18px}}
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


def cobrar_html(match_id, msg="", ok=True):
    """Cobro por reserva — pago por participante, ligado a la caja (estilo Playtomic)."""
    st2 = booking_cobro_state(match_id)
    DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
    MES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
    if not st2:
        return """<!doctype html><meta charset=utf-8><body style="font-family:sans-serif;padding:40px;text-align:center">
        <h2>Reserva no encontrada</h2><a href="/panel">← Panel</a></body>"""
    c = st2["when"]
    cuando = f'{DIAS[c.weekday()]} {c.day} {MES[c.month]} · {c.strftime("%H:%M")}' if c else ""
    opts = "".join(f'<option value="{k}">{v}</option>' for k, v in FORMAS)
    opts += '<option value="monedero">💰 Monedero (saldo)</option>'
    parts = ""
    for p in st2["participants"]:
        if p["paid"]:
            parts += (f'<div class="p paid"><div class="pi"><b>{_esc(p["name"])}</b>'
                      f'<div class="pd">${p["share"]:.0f}</div></div>'
                      f'<span class="badge">✅ Pagado</span></div>')
        else:
            parts += (
                f'<div class="p"><div class="pi"><b>{_esc(p["name"])}</b>'
                f'<div class="pd">Le toca ${p["share"]:.0f}</div></div>'
                f'<form method="post" action="/api/panel/cobrar/participante" class="pf">'
                f'<input type="hidden" name="match_id" value="{_esc(match_id)}">'
                f'<input type="hidden" name="participante" value="{_esc(p["name"])}">'
                f'<input type="number" name="monto" value="{p["share"]:.0f}" step="10" min="0" class="m">'
                f'<select name="forma">{opts}</select>'
                f'<button class="cob">Cobrar</button></form></div>')
    # Cobrar todo de un solo pago
    rem = st2["remaining"]
    todo = ""
    if not st2["fully_paid"] and rem > 0.01:
        todo = (
            f'<form method="post" action="/api/panel/cobrar/todo" class="allf">'
            f'<input type="hidden" name="match_id" value="{_esc(match_id)}">'
            f'<div class="allrow"><span>Cobrar <b>todo</b> en un pago (${rem:.0f})</span>'
            f'<select name="forma">{opts}</select>'
            f'<button class="coball">💵 Cobrar todo</button></div></form>')
    estado = ('<span class="st ok">✅ Pagado completo</span>' if st2["fully_paid"]
              else f'<span class="st pend">Pendiente ${rem:.0f} de ${st2["price"]:.0f}</span>')
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Cobrar reserva — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--gold:#c9a23c;--ink:#143024;--muted:#6a807c;--line:#e8efec}}
*{{box-sizing:border-box}} body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid var(--gold)}}
header h1{{margin:4px 0 0;font-size:20px}} header a{{color:#fff;opacity:.9;font-size:14px;text-decoration:none}}
.wrap{{max-width:620px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:16px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:18px;margin:16px 0}}
.resv{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px}}
.resv .t{{font-size:18px;font-weight:800}} .resv .s{{color:var(--muted);font-size:14px}}
.st{{font-weight:800;font-size:14px;padding:5px 12px;border-radius:999px}}
.st.ok{{background:#e7f5ec;color:var(--green-d)}} .st.pend{{background:#fff4e0;color:#9a6b00}}
.p{{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:14px 0;border-top:1px solid var(--line);flex-wrap:wrap}}
.pi b{{font-size:16px}} .pd{{color:var(--muted);font-size:13px;margin-top:2px}}
.p.paid{{opacity:.75}}
.badge{{background:#e7f5ec;color:var(--green-d);font-weight:800;padding:6px 12px;border-radius:999px;font-size:14px}}
.pf{{display:flex;gap:6px;align-items:center}} .m{{width:74px;padding:9px;border:1.5px solid var(--line);border-radius:9px;font-size:15px}}
select{{padding:9px;border:1.5px solid var(--line);border-radius:9px;font-size:14px;background:#fff}}
.cob{{background:var(--green);color:#fff;border:0;border-radius:9px;padding:10px 14px;font-weight:800;cursor:pointer}}
.allf{{margin-top:16px;border-top:2px dashed var(--line);padding-top:14px}}
.allrow{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:space-between}}
.coball{{background:var(--blue);color:#fff;border:0;border-radius:10px;padding:11px 16px;font-weight:800;cursor:pointer}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:var(--green-d)}}.aviso.err{{background:#fdecea;color:#c0392b}}
.hint{{font-size:13px;color:var(--muted);text-align:center;margin-top:12px}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>💵 Cobrar reserva</h1></div></header>
<div class="wrap">{aviso}
<div class="card">
  <div class="resv"><div><div class="t">{_esc(st2["court"])}</div><div class="s">{cuando} · {_esc(st2["customer"] or "")}</div></div>{estado}</div>
  {parts}
  {todo}
</div>
<p class="hint">Cada cobro entra al <b>Corte del día</b> con su forma de pago. El pago dividido reparte el precio entre los jugadores (titular + invitados).</p>
</div></body></html>"""


async def cobrar_todo(match_id, forma, by="panel"):
    """Cobra todo lo que resta de una reserva en un solo pago."""
    st2 = booking_cobro_state(match_id)
    if not st2:
        return {"ok": False, "error": "Reserva no encontrada"}
    rem = st2["remaining"]
    if rem <= 0.01:
        return {"ok": True}
    return await cobrar_participante(match_id, "Pago completo", rem, forma, by)
