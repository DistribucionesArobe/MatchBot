"""
MatchBot — Monedero del club (saldo precargado).

Los clientes compran paquetes (ej. pagan $1,000 y reciben $1,300 de saldo).
El staff registra la recarga desde /panel (sección Pagos) y el bot:
  - avisa al cliente por WhatsApp que su saldo se abonó
  - al reservar (chat o llamada), si el saldo alcanza, la reserva queda
    PAGADA automáticamente con el monedero y se anota en Playtomic
  - comando *saldo* para que el cliente consulte su monedero

Todo se guarda como transacciones (wallet_tx); el saldo es la suma.
Clave canónica de cliente: últimos 10 dígitos del teléfono (igual que customers).
"""
import logging
import os
from datetime import datetime, timedelta

from db.database import execute

logger = logging.getLogger("matchbot.wallet")

DEFAULT_EXPIRY_DAYS = 30
_FAR = datetime(2999, 1, 1)


def _phone10(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def packages() -> list[dict]:
    """Paquetes de recarga (editables en /panel > Configuración)."""
    try:
        from api import settings as st
        raw = st.get("paquetes_monedero")
    except Exception:
        raw = os.getenv("WALLET_PACKAGES", "1000:1300,2000:2300")
    out = []
    for part in raw.split(","):
        try:
            paga, recibe = part.strip().split(":")
            out.append({"paga": float(paga), "recibe": float(recibe)})
        except ValueError:
            continue
    return out


def ensure_tables():
    execute("""
        CREATE TABLE IF NOT EXISTS wallet_tx (
            id SERIAL PRIMARY KEY,
            phone10 TEXT NOT NULL,
            amount NUMERIC(10,2) NOT NULL,
            paid NUMERIC(10,2),
            concept TEXT,
            match_id TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    execute("CREATE INDEX IF NOT EXISTS wallet_tx_phone ON wallet_tx (phone10)")
    # Vencimiento de las recargas (lotes)
    try:
        execute("ALTER TABLE wallet_tx ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP")
    except Exception:
        pass


def balance(phone: str) -> float:
    """Saldo disponible = recargas NO vencidas, descontando pagos por orden
    de vencimiento (se usa primero lo que vence antes)."""
    key = _phone10(phone)
    if not key:
        return 0.0
    try:
        rows = execute("""SELECT amount, expires_at FROM wallet_tx
                          WHERE phone10=%s ORDER BY created_at""",
                       [key], fetch_all=True) or []
    except Exception as e:
        logger.error(f"wallet balance failed: {e}")
        return 0.0
    credits, debit_total = [], 0.0
    for r in rows:
        amt = float(r["amount"])
        if amt > 0:
            credits.append([amt, r["expires_at"]])  # [restante, vence]
        else:
            debit_total += -amt
    # Consumir pagos de los lotes que vencen antes
    credits.sort(key=lambda c: c[1] or _FAR)
    for c in credits:
        if debit_total <= 0:
            break
        take = min(c[0], debit_total)
        c[0] -= take
        debit_total -= take
    now = datetime.utcnow()
    bal = sum(c[0] for c in credits if (c[1] is None or c[1] > now))
    return round(bal, 2)


def credit(phone: str, credited: float, paid: float | None = None,
           concept: str = "Recarga", created_by: str = "panel",
           days: int | None = DEFAULT_EXPIRY_DAYS) -> float:
    """Abona saldo con vencimiento (days=None o 0 = sin vencimiento)."""
    key = _phone10(phone)
    expires = None
    if days and days > 0:
        expires = datetime.utcnow() + timedelta(days=int(days))
    execute("""
        INSERT INTO wallet_tx (phone10, amount, paid, concept, created_by, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, [key, credited, paid, concept, created_by, expires])
    return balance(key)


def debit(phone: str, amount: float, match_id: str = "",
          concept: str = "Pago de reserva") -> float:
    """Descuenta saldo (amount positivo). Devuelve el saldo nuevo."""
    key = _phone10(phone)
    execute("""
        INSERT INTO wallet_tx (phone10, amount, concept, match_id, created_by)
        VALUES (%s, %s, %s, %s, 'bot')
    """, [key, -abs(amount), concept, match_id])
    return balance(key)


def recargas_hoy(offset_hours: int = -6) -> dict:
    """Recargas de monedero hechas hoy (hora local del club).
    'paid' = dinero real que recibió el club por esas recargas."""
    now_local = datetime.utcnow() + timedelta(hours=offset_hours)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_local - timedelta(hours=offset_hours)
    try:
        rows = execute("""SELECT COALESCE(SUM(paid),0) AS pagado,
                                 COALESCE(SUM(amount),0) AS abonado,
                                 COUNT(*) AS n
                          FROM wallet_tx
                          WHERE amount > 0 AND created_at >= %s""",
                       [start_utc], fetch_one=True)
        r = dict(rows) if rows else {}
        return {"pagado": float(r.get("pagado") or 0),
                "abonado": float(r.get("abonado") or 0),
                "n": int(r.get("n") or 0)}
    except Exception as e:
        logger.error(f"recargas_hoy failed: {e}")
        return {"pagado": 0.0, "abonado": 0.0, "n": 0}


def try_pay(phone: str, price: float, match_id: str = "") -> dict | None:
    """Si el saldo alcanza, cobra automáticamente.
    Devuelve {'paid': price, 'remaining': saldo} o None si no alcanza."""
    if price <= 0:
        return None
    try:
        bal = balance(phone)
        if bal + 0.01 >= price:
            remaining = debit(phone, price, match_id)
            return {"paid": price, "remaining": remaining}
    except Exception as e:
        logger.error(f"wallet try_pay failed: {e}")
    return None


def saldo_message(phone: str) -> str:
    bal = balance(phone)
    packs = " · ".join(f"paga ${p['paga']:.0f} y recibe ${p['recibe']:.0f}"
                       for p in packages())
    if bal > 0:
        return (f"💰 *Tu monedero del club*\n\n"
                f"Saldo disponible: *${bal:.0f} MXN*\n\n"
                f"Tus reservas se pagan automáticamente con tu saldo. "
                f"Recarga en el club: {packs}.")
    return (f"💰 *Tu monedero del club*\n\n"
            f"No tienes saldo por ahora.\n\n"
            f"Recarga en el club y tus reservas se pagan solas: {packs}.")


def next_expiry(phone: str):
    """Fecha en que vence el próximo saldo disponible (o None)."""
    key = _phone10(phone)
    now = datetime.utcnow()
    try:
        row = execute("""SELECT MIN(expires_at) AS e FROM wallet_tx
                         WHERE phone10=%s AND amount>0 AND expires_at IS NOT NULL
                           AND expires_at > %s""", [key, now], fetch_one=True)
        return row["e"] if row else None
    except Exception:
        return None


def all_balances(limit: int = 300) -> list[dict]:
    """Saldo disponible (no vencido) por cliente."""
    try:
        phones = execute("""SELECT DISTINCT phone10, MAX(created_at) AS ultima
                            FROM wallet_tx GROUP BY phone10
                            HAVING MAX(created_at) > NOW() - INTERVAL '365 days'
                            ORDER BY MAX(created_at) DESC LIMIT %s""",
                         [limit], fetch_all=True) or []
    except Exception as e:
        logger.error(f"all_balances failed: {e}")
        return []
    out = []
    for r in phones:
        bal = balance(r["phone10"])
        if bal > 0.009:
            out.append({"phone10": r["phone10"], "saldo": bal,
                        "ultima": r["ultima"], "vence": next_expiry(r["phone10"])})
    out.sort(key=lambda x: x["saldo"], reverse=True)
    return out


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def page_html(msg: str = "", ok: bool = True) -> str:
    """Página del panel: recargar monedero (monto o paquete) con vencimiento."""
    from api import customers
    packs = packages()
    # Opciones de paquete para el selector
    pack_opts = ""
    for idx, p in enumerate(packs, start=1):
        pack_opts += (f'<option value="pack:{p["paga"]}:{p["recibe"]}">'
                      f'Paquete {idx}: paga ${p["paga"]:.0f} y recibe ${p["recibe"]:.0f}</option>')

    bals = all_balances()
    MESES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

    def fmt(d):
        return f"{d.day} {MESES[d.month]}" if d else "—"
    if bals:
        rows_html = ""
        for b in bals:
            nombre = ""
            try:
                nombre = customers.registered_name(b["phone10"]) or ""
            except Exception:
                pass
            quien = _esc(nombre) if nombre else f'+52 {b["phone10"]}'
            vence = f'vence {fmt(b.get("vence"))}' if b.get("vence") else 'sin venc.'
            rows_html += (f'<div class="bal"><div><b>{quien}</b>'
                          f'<div class="bal-d">+52 {b["phone10"]} · {vence}</div></div>'
                          f'<span class="saldo">${b["saldo"]:.0f}</span></div>')
        lista = rows_html
    else:
        lista = '<div class="empty">Nadie tiene saldo por ahora.</div>'

    # Recargas recientes con quién las hizo
    recientes = ""
    try:
        txs = [t for t in recent_tx(40) if float(t.get("amount") or 0) > 0][:15]
    except Exception:
        txs = []
    if txs:
        for t in txs:
            who = _esc(t.get("created_by") or "—")
            try:
                cuando = t["created_at"].strftime("%d/%m %H:%M") if t.get("created_at") else ""
            except Exception:
                cuando = ""
            nom = ""
            try:
                nom = customers.registered_name(t["phone10"]) or ""
            except Exception:
                pass
            quien_cli = _esc(nom) if nom else f'+52 {t["phone10"]}'
            recientes += (f'<div class="bal"><div><b>+${float(t["amount"]):.0f}</b> a {quien_cli}'
                          f'<div class="bal-d">por <b>{who}</b> · {cuando}</div></div></div>')
        recientes = f'<div class="card"><h2>🧾 Recargas recientes</h2>{recientes}</div>'

    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Monedero — MatchBot</title>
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
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase;letter-spacing:.3px}}
input,select{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff;font-family:inherit}}
.two{{display:flex;gap:12px}}.two>div{{flex:1}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:16px}}
.bal{{display:flex;justify-content:space-between;align-items:center;padding:12px 0;border-top:1px solid var(--line)}}
.bal:first-of-type{{border-top:0}}
.bal-d{{color:var(--muted);font-size:13px;margin-top:2px}}
.saldo{{background:#e7f5ec;color:#1f7a37;font-weight:800;padding:4px 12px;border-radius:10px;font-size:16px}}
.empty{{text-align:center;color:var(--muted);padding:24px}}
.hint{{font-size:13px;color:var(--muted);margin-top:8px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>💰 Monederos</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
  <h2>➕ Recargar monedero</h2>
  <p class="sub">Aplica un paquete o un monto personalizado al saldo de un cliente.</p>
  <form method="post" action="/api/wallet/recarga">
    <label class="fld">Teléfono del cliente (10 dígitos)</label>
    <input type="tel" name="phone" inputmode="numeric" maxlength="14" placeholder="Ej. 8341234567" required>
    <label class="fld">Nombre (opcional)</label>
    <input type="text" name="name" placeholder="Para registrarlo si es nuevo">
    <label class="fld">Tipo de recarga</label>
    <select id="tipo" onchange="onTipo()">
      <option value="custom">Monto personalizado</option>
      {pack_opts}
    </select>
    <div id="custombox" class="two">
      <div><label class="fld">Paga (MXN)</label><input id="paid" type="number" name="paid" step="10" min="0" placeholder="0"></div>
      <div><label class="fld">Recibe de saldo (MXN)</label><input id="credit" type="number" name="credit" step="10" min="0" placeholder="0"></div>
    </div>
    <label class="fld">Vence en (días)</label>
    <input type="number" name="days" value="30" step="1" min="0">
    <p class="hint">Pon <b>0</b> para que no venza. Por defecto 30 días.</p>
    <button class="btn" type="submit">Aplicar recarga</button>
  </form>
</div>
<div class="card">
  <h2>💵 Saldos activos</h2>
  <p class="sub">Solo cuenta el saldo no vencido.</p>
  {lista}
</div>
{recientes}
</div>
<script>
function onTipo(){{
  var t=document.getElementById('tipo').value;
  var paid=document.getElementById('paid'), credit=document.getElementById('credit');
  var box=document.getElementById('custombox');
  if(t.indexOf('pack:')===0){{
    var p=t.split(':'); paid.value=p[1]; credit.value=p[2];
    box.style.opacity=.6; paid.readOnly=true; credit.readOnly=true;
  }} else {{
    box.style.opacity=1; paid.readOnly=false; credit.readOnly=false;
    // en personalizado, al escribir "paga" copiamos a "recibe" si recibe está vacío
  }}
}}
document.getElementById('paid').addEventListener('input',function(){{
  var c=document.getElementById('credit');
  if(document.getElementById('tipo').value==='custom' && !c.value) c.value=this.value;
}});
</script>
</body></html>"""


def recent_tx(limit: int = 30) -> list[dict]:
    rows = execute("""
        SELECT phone10, amount, paid, concept, created_by, created_at
        FROM wallet_tx ORDER BY created_at DESC LIMIT %s
    """, [limit], fetch_all=True) or []
    return [dict(r) for r in rows]
