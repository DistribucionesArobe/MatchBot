"""
MatchBot — Panel de administración estilo Playtomic Manager.
Secciones: Calendario, Clientes, Premios, Pagos, Reservas, Reportes.
Tema claro, sidebar izquierdo, grid de canchas × horas.
"""
import os
import logging
from datetime import datetime, timedelta, date as date_cls

from db.database import execute

logger = logging.getLogger("matchbot.panel")

OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
DAYS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
MONTHS = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

GRID_START_MIN = 6 * 60 + 30   # 06:30
GRID_END_MIN = 23 * 60 + 30    # 23:30
PX_PER_MIN = 1.0


def _esc(s) -> str:
    return (str(s or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _local(dt_utc: datetime) -> datetime:
    return dt_utc + timedelta(hours=OFFSET)


def _fmt_hhmm(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0").lower()


def _parse_dt(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(iso)[:19])
    except (ValueError, TypeError):
        return None


def _match_price(m: dict) -> str:
    """Total price from registrations ('75 MXN' x4 → $300)."""
    try:
        total = 0
        found = False
        for reg in (m.get("registration_info") or {}).get("registrations", []):
            p = reg.get("price") or ""
            digits = "".join(ch for ch in str(p) if ch.isdigit() or ch == ".")
            if digits:
                total += float(digits)
                found = True
        if found:
            return f"${total:.0f}"
    except Exception:
        pass
    return "—"


def _match_row(m: dict) -> dict | None:
    """Normalize a Playtomic match for display."""
    start = _parse_dt(m.get("start_date"))
    end = _parse_dt(m.get("end_date"))
    if not start:
        return None
    start_l = _local(start)
    dur = int((end - start).total_seconds() // 60) if end else 90
    players, is_bot = [], False
    for t in m.get("teams", []):
        for p in t.get("players", []):
            nm = p.get("name") or ""
            if nm:
                players.append(nm)
            mid = str(p.get("merchant_player_id") or "")
            if mid.startswith("guest:") and "(" in nm:
                is_bot = True
    pay = str((m.get("registration_info") or {}).get("payments_status", "")).upper()
    pname = (", ".join(players) or "Reserva")
    lower = pname.lower()
    sport = str(m.get("sport_id", ""))
    if "cerrado" in lower or "bloqueo" in lower or "mantenimiento" in lower:
        kind = "cerrado"
    elif "clase" in lower or "academia" in lower or "campamento" in lower or "torneo" in lower:
        kind = "clase"
    elif "FOOT" in sport.upper():
        kind = "futbol"
    elif is_bot:
        kind = "bot"
    else:
        kind = "normal"
    return {
        "id": str(m.get("match_id") or m.get("id") or ""),
        "start_l": start_l,
        "dur": dur,
        "court": m.get("resource_name", "?"),
        "players": pname,
        "bot": is_bot,
        "paid": pay == "PAID",
        "price": _match_price(m),
        "status": str(m.get("status", "")).upper(),
        "sport": sport,
        "kind": kind,
    }


def _mirror_row(r: dict) -> dict | None:
    """Normaliza una fila de bookings_mirror para el panel (mismo shape que _match_row)."""
    start = r.get("start_utc")
    if not start:
        return None
    if isinstance(start, str):
        start = _parse_dt(start)
    if not start:
        return None
    end = r.get("end_utc")
    if isinstance(end, str):
        end = _parse_dt(end)
    dur = int(r.get("duration") or 0)
    if not dur and end:
        dur = int((end - start).total_seconds() // 60)
    dur = dur or 90
    start_l = _local(start)
    name = (r.get("customer_name") or "").strip() or "Reserva"
    phone = (r.get("phone10") or "")
    players = name + (f" ({phone})" if phone else "")
    sport = str(r.get("sport") or "")
    source = str(r.get("source") or "")
    price_v = r.get("price")
    try:
        price = f"${float(price_v):.0f}" if price_v and float(price_v) > 0 else "—"
    except (TypeError, ValueError):
        price = "—"
    pay = str(r.get("payment_type") or "").upper()
    lower = name.lower()
    if "cerrado" in lower or "bloqueo" in lower or "mantenimiento" in lower:
        kind = "cerrado"
    elif "clase" in lower or "academia" in lower or "torneo" in lower:
        kind = "clase"
    elif "FOOT" in sport.upper() or "FUT" in sport.upper():
        kind = "futbol"
    elif source in ("bot", "web", "llamada"):
        kind = "bot"
    else:
        kind = "normal"
    return {
        "id": str(r.get("match_id") or ""),
        "start_l": start_l,
        "dur": dur,
        "court": (r.get("court") or "?"),
        "players": players,
        "bot": source in ("bot", "web", "llamada"),
        "paid": pay in ("PAID", "PAGADO"),
        "price": price,
        "status": str(r.get("status") or "").upper(),
        "sport": sport,
        "kind": kind,
        "source": source,
    }


def load_mirror_rows() -> list[dict]:
    """Carga todas las reservas del espejo local (fuente del panel, sin Playtomic)."""
    from db.database import execute
    try:
        rows = execute("""
            SELECT match_id, court, sport, start_utc, end_utc, duration,
                   customer_name, phone10, price, payment_type, status, source
            FROM bookings_mirror
            ORDER BY start_utc DESC
        """, fetch_all=True) or []
    except Exception as e:
        logger.error(f"load_mirror_rows failed: {e}")
        return []
    return [row for row in (_mirror_row(dict(r)) for r in rows) if row]


# ─────────────────────────────────────────────────────
# SECCIONES
# ─────────────────────────────────────────────────────

def calendar_html(courts: list[str], day_matches: list[dict], day: date_cls) -> str:
    """Grid: canchas como columnas, horas como filas, bloques verdes."""
    total_min = GRID_END_MIN - GRID_START_MIN
    height = int(total_min * PX_PER_MIN)

    # Time gutter (hour marks)
    gutter = ""
    t = GRID_START_MIN
    while t <= GRID_END_MIN:
        top = int((t - GRID_START_MIN) * PX_PER_MIN)
        hh, mm = divmod(t, 60)
        ampm = "am" if hh < 12 else "pm"
        h12 = hh % 12 or 12
        gutter += f'<div class="tmark" style="top:{top}px">{h12}:{mm:02d} {ampm}</div>'
        t += 60

    cols = ""
    for court in courts:
        blocks = ""
        for b in day_matches:
            if b["court"] != court or b["start_l"].date() != day:
                continue
            if "CANCEL" in b["status"]:
                continue
            start_min = b["start_l"].hour * 60 + b["start_l"].minute
            top = int(max(0, (start_min - GRID_START_MIN)) * PX_PER_MIN)
            h = int(b["dur"] * PX_PER_MIN) - 2
            pay_pill = '<span class="pill paid">Pagado</span>' if b["paid"] else '<span class="pill unpaid">Unpaid</span>'
            bot_tag = ' <span class="pill botp">🤖</span>' if b["bot"] else ""
            end_l = b["start_l"] + timedelta(minutes=b["dur"])
            blocks += (
                f'<div class="block k-{b.get("kind", "normal")}" '
                f'data-mid="{_esc(b.get("id", ""))}" data-dur="{b["dur"]}" '
                f'style="top:{top}px;height:{h}px">'
                f'{pay_pill}{bot_tag}'
                f'<div class="bname">{_esc(b["players"][:40])}</div>'
                f'<div class="btime">{_fmt_hhmm(b["start_l"])} - {_fmt_hhmm(end_l)}</div>'
                f'</div>'
            )
        cols += (
            f'<div class="court-col"><div class="court-head">{_esc(court)}</div>'
            f'<div class="court-body" data-court="{_esc(court)}" '
            f'style="height:{height}px">{blocks}</div></div>'
        )

    legend = (
        '<div class="legend">'
        '<span><i class="sw k-normal"></i> Reserva club</span>'
        '<span><i class="sw k-bot"></i> Reserva del bot</span>'
        '<span><i class="sw k-futbol"></i> Fútbol</span>'
        '<span><i class="sw k-clase"></i> Clase / academia</span>'
        '<span><i class="sw k-cerrado"></i> Cerrado</span>'
        '</div>'
    )
    return legend + (
        f'<div class="cal-wrap">'
        f'<div class="gutter"><div class="court-head"></div>'
        f'<div class="gutter-body" style="height:{height}px">{gutter}</div></div>'
        f'{cols}</div>'
    )


def clientes_html() -> str:
    # Base de clientes registrados + actividad de sellos (join por últimos 10 dígitos)
    try:
        rows = execute("""
            SELECT c.phone10, c.name, c.birthday, c.source,
                   COALESCE(c.bookings_count, 0) AS reservas,
                   c.last_booking_at AS ultima,
                   COALESCE(l.sellos, 0) AS sellos_total
            FROM club_customers c
            LEFT JOIN (
                SELECT RIGHT(wa_phone, 10) AS p10,
                       COUNT(*) FILTER (WHERE status='stamped') AS sellos
                FROM loyalty_bookings GROUP BY RIGHT(wa_phone, 10)
            ) l ON l.p10 = c.phone10
            ORDER BY reservas DESC, c.created_at DESC
            LIMIT 200
        """, fetch_all=True) or []
    except Exception as e:
        logger.error(f"panel clientes query: {e}")
        rows = []

    # Clientes con actividad de sellos que aún no se registran con nombre
    extra = []
    try:
        known = {r["phone10"] for r in rows}
        for r in execute("""
            SELECT RIGHT(wa_phone,10) AS p10, COUNT(*) AS reservas,
                   COUNT(*) FILTER (WHERE status='stamped') AS sellos,
                   MAX(created_at) AS ultima
            FROM loyalty_bookings GROUP BY RIGHT(wa_phone,10)
        """, fetch_all=True) or []:
            if r["p10"] not in known:
                extra.append(r)
    except Exception:
        pass

    if not rows and not extra:
        return '<div class="empty">Aún no hay clientes registrados. Se registran solos al hacer su primera reserva por el bot o por llamada.</div>'

    body = ""
    for r in rows:
        cycle = int(r["sellos_total"]) % 10
        fuente = "📞" if (r.get("source") == "llamada") else "💬"
        body += (
            f'<tr><td><b>{_esc(r["name"] or "Sin nombre")}</b> {fuente}</td>'
            f'<td>+52 {_esc(r["phone10"])}</td>'
            f'<td>{r["birthday"] or "—"}</td>'
            f'<td>{r["reservas"]}</td>'
            f'<td>🎾 {cycle}/10</td>'
            f'<td>{r["ultima"].strftime("%d/%m/%Y") if r["ultima"] else "—"}</td></tr>'
        )
    for r in extra:
        cycle = int(r["sellos"]) % 10
        body += (
            f'<tr><td><i>Sin registrar</i></td>'
            f'<td>+52 {_esc(r["p10"])}</td><td>—</td>'
            f'<td>{r["reservas"]}</td>'
            f'<td>🎾 {cycle}/10</td>'
            f'<td>{r["ultima"].strftime("%d/%m/%Y") if r["ultima"] else "—"}</td></tr>'
        )
    return (
        '<table class="tbl"><tr><th>Cliente</th><th>Teléfono</th><th>🎂 Cumple</th>'
        '<th>Reservas</th><th>Tarjeta</th><th>Última</th></tr>' + body + '</table>'
    )


def premios_html() -> str:
    try:
        rows = execute("""
            SELECT wa_phone, reward_type, earned_at, used_at
            FROM loyalty_rewards ORDER BY earned_at DESC LIMIT 100
        """, fetch_all=True) or []
    except Exception as e:
        logger.error(f"panel premios query: {e}")
        rows = []
    if not rows:
        return '<div class="empty">Todavía nadie gana premios. Al sello 5: mitad de precio · Al 10: cancha gratis.</div>'
    body = ""
    for r in rows:
        tipo = "🆓 Cancha GRATIS (10 sellos)" if r["reward_type"] == "free" else "½ Mitad de precio (5 sellos)"
        estado = ('<span class="pill paid">Usado</span>' if r["used_at"]
                  else '<span class="pill unpaid">Pendiente</span>')
        body += (
            f'<tr><td>+{_esc(r["wa_phone"])}</td><td>{tipo}</td>'
            f'<td>{r["earned_at"].strftime("%d/%m/%Y") if r["earned_at"] else "—"}</td>'
            f'<td>{estado}</td></tr>'
        )
    return ('<table class="tbl"><tr><th>Cliente</th><th>Premio</th>'
            '<th>Ganado</th><th>Estado</th></tr>' + body + '</table>')


def monederos_html() -> str:
    """Sección Monederos dentro de Pagos: recargas + saldos."""
    try:
        from api import wallet
        packs = wallet.packages()
        balances = wallet.all_balances()
        txs = wallet.recent_tx(15)
    except Exception as e:
        logger.error(f"panel monederos: {e}")
        packs, balances, txs = [], [], []

    pack_btns = "".join(
        f'<button type="button" class="packbtn" '
        f'onclick="document.getElementById(\'w_paid\').value={p["paga"]:.0f};'
        f'document.getElementById(\'w_credit\').value={p["recibe"]:.0f}">'
        f'Paga ${p["paga"]:.0f} → recibe ${p["recibe"]:.0f}</button> '
        for p in packs)

    form = (
        '<div class="walletform"><h3>💰 Registrar recarga de monedero</h3>'
        '<form method="post" action="/api/wallet/recarga">'
        '<label>Teléfono del cliente (10 dígitos)<br>'
        '<input name="phone" required pattern="[0-9 +]{10,15}" placeholder="8341234567"></label> '
        f'<div style="margin:8px 0">{pack_btns}</div>'
        '<label>Pagó $<input id="w_paid" name="paid" type="number" step="1" required></label> '
        '<label>Abonar $<input id="w_credit" name="credit" type="number" step="1" required></label> '
        '<button type="submit" class="savebtn">Abonar saldo</button>'
        '</form><p class="hint">Al abonar, el cliente recibe aviso por WhatsApp y sus '
        'reservas se pagan solas con su saldo.</p></div>'
    )

    if balances:
        rows = "".join(
            f'<tr><td>+52 {_esc(b["phone10"])}</td>'
            f'<td><b>${float(b["saldo"]):.0f}</b></td>'
            f'<td>{b["ultima"].strftime("%d/%m/%Y") if b["ultima"] else "—"}</td></tr>'
            for b in balances)
        saldos = ('<h3>Saldos actuales</h3><table class="tbl">'
                  '<tr><th>Cliente</th><th>Saldo</th><th>Último mov.</th></tr>'
                  + rows + '</table>')
    else:
        saldos = '<div class="empty">Aún no hay monederos con saldo.</div>'

    if txs:
        rows = "".join(
            f'<tr><td>{t["created_at"].strftime("%d/%m %H:%M") if t["created_at"] else ""}</td>'
            f'<td>+52 {_esc(t["phone10"])}</td>'
            f'<td style="color:{"#0a7d3b" if float(t["amount"])>0 else "#b02a2a"}">'
            f'{"+" if float(t["amount"])>0 else ""}{float(t["amount"]):.0f}</td>'
            f'<td>{_esc(t.get("concept") or "")}</td></tr>'
            for t in txs)
        movs = ('<h3>Últimos movimientos</h3><table class="tbl">'
                '<tr><th>Fecha</th><th>Cliente</th><th>Monto</th><th>Concepto</th></tr>'
                + rows + '</table>')
    else:
        movs = ''

    return form + saldos + movs


def pagos_html(upcoming: list[dict]) -> str:
    wallet_block = monederos_html()
    if not upcoming:
        return wallet_block + '<div class="empty">No hay reservas próximas.</div>'
    body = ""
    for b in upcoming:
        estado = ('<span class="pill paid">Pagado</span>' if b["paid"]
                  else '<span class="pill unpaid">Por cobrar</span>')
        body += (
            f'<tr><td>{DAYS[b["start_l"].weekday()][:3]} {b["start_l"].day}/{b["start_l"].month} · {_fmt_hhmm(b["start_l"])}</td>'
            f'<td>{_esc(b["court"])}</td><td>{_esc(b["players"][:35])}</td>'
            f'<td><b>{b["price"]}</b></td><td>{estado}</td></tr>'
        )
    return wallet_block + (
        '<h3>Reservas próximas</h3>'
        '<table class="tbl"><tr><th>Cuándo</th><th>Cancha</th>'
        '<th>Cliente</th><th>Precio</th><th>Pago</th></tr>' + body + '</table>')


def reservas_html(upcoming: list[dict]) -> str:
    if not upcoming:
        return '<div class="empty">No hay reservas próximas.</div>'
    body = ""
    last_day = None
    for b in upcoming:
        d = b["start_l"].date()
        if d != last_day:
            last_day = d
            body += (f'<tr><td colspan="4" class="dayhead">'
                     f'{DAYS[d.weekday()]} {d.day} {MONTHS[d.month]}</td></tr>')
        origen = '<span class="pill botp">🤖 Bot</span>' if b["bot"] else '<span class="pill clubp">🏢 Club</span>'
        body += (
            f'<tr><td class="hora">{_fmt_hhmm(b["start_l"])}</td>'
            f'<td>{"⚽" if "FOOT" in b["sport"] else "🎾"} {_esc(b["court"])}</td>'
            f'<td>{_esc(b["players"][:40])}</td><td>{origen}</td></tr>'
        )
    return '<table class="tbl">' + body + '</table>'


def _price_num(price_str: str) -> float:
    try:
        d = "".join(ch for ch in str(price_str) if ch.isdigit() or ch == ".")
        return float(d) if d else 0.0
    except ValueError:
        return 0.0


def reportes_html(all_rows: list = None, courts: list = None) -> str:
    """Reportes estilo Playtomic: ingresos, ocupación, clientes y monedero."""
    all_rows = all_rows or []
    courts = courts or []
    now_l = _local(datetime.utcnow())

    def _q(sql):
        try:
            return execute(sql, fetch_one=True) or {}
        except Exception:
            return {}

    # ── Este mes (según reservas visibles de Playtomic) ──
    mes = [r for r in all_rows
           if r["start_l"].year == now_l.year and r["start_l"].month == now_l.month
           and "CANCEL" not in r["status"] and r.get("kind") != "cerrado"]
    ingresos = sum(_price_num(r["price"]) for r in mes)
    del_bot = sum(1 for r in mes if r["bot"])
    pct_bot = f"{del_bot * 100 // len(mes)}%" if mes else "—"

    # Ocupación del mes transcurrido: minutos reservados / disponibles
    ocupacion = "—"
    try:
        from api import settings as st
        from datetime import date as _date, timedelta as _tdd
        dias, disponibles = 0, 0
        d = _date(now_l.year, now_l.month, 1)
        while d <= now_l.date():
            o, c = st.club_hours(d.weekday())
            disponibles += max(0, c - o) * max(len(courts), 1)
            d += _tdd(days=1)
            dias += 1
        reservados = sum(r["dur"] for r in mes if r["start_l"].date() <= now_l.date())
        if disponibles:
            ocupacion = f"{reservados * 100 // disponibles}%"
    except Exception as e:
        logger.error(f"reporte ocupacion: {e}")

    MES_N = MONTHS[now_l.month]
    cards1 = [
        (len(mes), f"Reservas en {MES_N}"),
        (f"${ingresos:,.0f}", f"Ingresos estimados {MES_N}"),
        (pct_bot, "Hechas por el bot 🤖"),
        (ocupacion, "Ocupación del mes"),
    ]

    # ── Clientes y lealtad ──
    nuevos_mes = _q("SELECT COUNT(*) AS n FROM club_customers WHERE created_at >= date_trunc('month', NOW())").get("n", 0)
    registrados = _q("SELECT COUNT(*) AS n FROM club_customers WHERE name IS NOT NULL").get("n", 0)
    jugadas = _q("SELECT COUNT(*) AS n FROM loyalty_bookings WHERE status='stamped'").get("n", 0)
    premios = _q("SELECT COUNT(*) AS n FROM loyalty_rewards").get("n", 0)
    cards2 = [
        (registrados, "Clientes registrados"),
        (nuevos_mes, f"Nuevos en {MES_N}"),
        (jugadas, "Partidos jugados (sellos)"),
        (premios, "Premios ganados"),
    ]

    # ── Monedero ──
    saldo_total = _q("SELECT COALESCE(SUM(amount),0) AS s FROM wallet_tx").get("s", 0)
    recargado = _q("SELECT COALESCE(SUM(amount),0) AS s FROM wallet_tx WHERE amount > 0 AND created_at >= date_trunc('month', NOW())").get("s", 0)
    pagado = _q("SELECT COALESCE(-SUM(amount),0) AS s FROM wallet_tx WHERE amount < 0 AND created_at >= date_trunc('month', NOW())").get("s", 0)
    cards3 = [
        (f"${float(saldo_total):,.0f}", "Saldo vivo en monederos"),
        (f"${float(recargado):,.0f}", f"Recargado en {MES_N}"),
        (f"${float(pagado):,.0f}", f"Pagado con monedero en {MES_N}"),
    ]

    def _cards(items):
        h = '<div class="cards">'
        for num, lbl in items:
            h += f'<div class="card"><div class="num">{num}</div><div class="lbl">{lbl}</div></div>'
        return h + '</div>'

    # ── Por cancha este mes ──
    por_cancha = {}
    for r in mes:
        pc = por_cancha.setdefault(r["court"], {"n": 0, "ing": 0.0})
        pc["n"] += 1
        pc["ing"] += _price_num(r["price"])
    tabla_canchas = ""
    if por_cancha:
        filas = "".join(
            f'<tr><td>{_esc(c)}</td><td>{v["n"]}</td><td>${v["ing"]:,.0f}</td></tr>'
            for c, v in sorted(por_cancha.items(), key=lambda kv: -kv[1]["n"]))
        tabla_canchas = (f'<h3>Por cancha en {MES_N}</h3>'
                         '<table class="tbl"><tr><th>Cancha</th><th>Reservas</th>'
                         '<th>Ingresos est.</th></tr>' + filas + '</table>')

    # ── Top clientes del mes ──
    tabla_top = ""
    try:
        tops = execute("""
            SELECT c.name, c.phone10, COUNT(lb.id) AS n
            FROM loyalty_bookings lb
            JOIN club_customers c ON c.phone10 = RIGHT(lb.wa_phone, 10)
            WHERE lb.created_at >= date_trunc('month', NOW())
              AND lb.status <> 'cancelled'
            GROUP BY c.name, c.phone10 ORDER BY n DESC LIMIT 8
        """, fetch_all=True) or []
        if tops:
            filas = "".join(
                f'<tr><td><b>{_esc(t["name"] or "Sin nombre")}</b></td>'
                f'<td>+52 {_esc(t["phone10"])}</td><td>{t["n"]}</td></tr>'
                for t in tops)
            tabla_top = (f'<h3>Top clientes de {MES_N} (vía bot)</h3>'
                         '<table class="tbl"><tr><th>Cliente</th><th>Teléfono</th>'
                         '<th>Reservas</th></tr>' + filas + '</table>')
    except Exception as e:
        logger.error(f"reporte top clientes: {e}")

    return (
        f'<h3>💵 Negocio en {MES_N}</h3>' + _cards(cards1)
        + '<h3>👥 Clientes</h3>' + _cards(cards2)
        + '<h3>💰 Monedero</h3>' + _cards(cards3)
        + tabla_canchas + tabla_top
        + '<p class="hint">Ingresos estimados según los precios registrados en las reservas '
          'visibles de Playtomic. Detalle del uso del bot: <a href="/stats">/stats</a></p>'
    )


# ─────────────────────────────────────────────────────
# PÁGINA
# ─────────────────────────────────────────────────────

PAGE = """<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>MatchBot Manager — Club de Padel Victoria</title>
<style>
* { margin:0; padding:0; box-sizing:border-box; }
body { font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:#eef2f7; color:#172036; display:flex; min-height:100vh; margin:0; }
.sidebar { width:236px; background:#17223f; color:#cdd6ea; padding:1rem 0; flex-shrink:0; position:sticky; top:0; align-self:flex-start; height:100vh; overflow-y:auto; }
.brand { font-weight:800; font-size:1.05rem; padding:0.4rem 1.25rem 1rem; color:#fff; }
.brand span { color:#4ade80; }
.nav-item { display:flex; align-items:center; gap:0.6rem; padding:0.65rem 1.25rem; font-size:0.88rem; color:#c3cde3; cursor:pointer; border-left:3px solid transparent; text-decoration:none; font-weight:600; }
.nav-item:hover { background:rgba(255,255,255,.06); color:#fff; }
.nav-item.active { background:#2563eb; border-left-color:#2563eb; color:#fff; font-weight:700; }
.main { flex:1; min-width:0; padding:1.25rem 1.5rem; overflow-x:auto; }
.topbar { display:flex; align-items:center; justify-content:space-between; margin-bottom:1rem; flex-wrap:wrap; gap:0.5rem; }
.topbar h1 { font-size:1.1rem; }
.datenav { display:flex; align-items:center; gap:0.4rem; }
.datenav a, .datenav span.cur { background:white; border:1px solid #e5e7eb; border-radius:8px; padding:0.4rem 0.8rem; font-size:0.8rem; text-decoration:none; color:#0f172a; font-weight:600; }
.datenav a:hover { border-color:#10b981; }
section { display:none; }
section.visible { display:block; }
/* Calendario */
.cal-wrap { display:flex; background:white; border:1px solid #e5e7eb; border-radius:12px; overflow-x:auto; }
.gutter { width:70px; flex-shrink:0; border-right:1px solid #f3f4f6; }
.gutter-body { position:relative; }
.tmark { position:absolute; right:8px; font-size:0.65rem; color:#9ca3af; transform:translateY(-50%); }
.court-col { flex:1; min-width:130px; border-right:1px solid #f3f4f6; }
.court-head { height:44px; display:flex; align-items:center; justify-content:center; font-size:0.72rem; font-weight:700; text-align:center; border-bottom:1px solid #e5e7eb; padding:0 4px; }
.court-body { position:relative; background:repeating-linear-gradient(to bottom, #fff, #fff 59px, #f3f4f6 59px, #f3f4f6 60px); }
.block { position:absolute; left:3px; right:3px; border-radius:6px; padding:3px 6px; overflow:hidden; font-size:0.65rem; }
.block.k-normal { background:#d3f1dd; border:1px solid #a7e3bc; }
.block.k-bot { background:#dbeafe; border:1px solid #93c5fd; }
.block.k-bot .bname { color:#1e3a8a; }
.block.k-futbol { background:#ffedd5; border:1px solid #fdba74; }
.block.k-futbol .bname { color:#9a3412; }
.block.k-clase { background:#ede9fe; border:1px solid #c4b5fd; }
.block.k-clase .bname { color:#5b21b6; }
.block.k-cerrado { background:#f3f4f6; border:1px solid #d1d5db; }
.block.k-cerrado .bname { color:#6b7280; }
.legend { display:flex; flex-wrap:wrap; gap:0.9rem; margin-bottom:0.6rem; font-size:0.7rem; color:#4b5563; }
.legend .sw { display:inline-block; width:12px; height:12px; border-radius:3px; margin-right:4px; vertical-align:-2px; }
.sw.k-normal { background:#d3f1dd; border:1px solid #a7e3bc; }
.sw.k-bot { background:#dbeafe; border:1px solid #93c5fd; }
.sw.k-futbol { background:#ffedd5; border:1px solid #fdba74; }
.sw.k-clase { background:#ede9fe; border:1px solid #c4b5fd; }
.sw.k-cerrado { background:#f3f4f6; border:1px solid #d1d5db; }
.bname { font-weight:700; color:#14532d; margin-top:2px; }
.btime { color:#4b5563; font-size:0.6rem; }
.pill { display:inline-block; font-size:0.56rem; font-weight:700; padding:1px 6px; border-radius:99px; }
.pill.unpaid { background:#dc2626; color:white; }
.pill.paid { background:#10b981; color:white; }
.pill.botp { background:#064e3b; color:#6ee7b7; }
.pill.clubp { background:#1e3a8a; color:#93c5fd; }
/* Tablas */
.tbl { width:100%; border-collapse:collapse; background:white; border-radius:12px; overflow:hidden; border:1px solid #e5e7eb; }
.tbl th { background:#0f172a; color:white; font-size:0.68rem; text-transform:uppercase; letter-spacing:0.04em; padding:0.6rem 0.9rem; text-align:left; }
.tbl td { padding:0.55rem 0.9rem; font-size:0.8rem; border-bottom:1px solid #f3f4f6; }
.dayhead { background:#ecfdf5; color:#047857; font-weight:800; font-size:0.72rem; }
.hora { font-weight:700; color:#d97706; white-space:nowrap; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:0.75rem; }
.card { background:white; border:1px solid #e5e7eb; border-radius:12px; padding:1rem; }
.card .num { font-size:1.7rem; font-weight:800; color:#10b981; }
.card .lbl { font-size:0.7rem; color:#6b7280; margin-top:0.2rem; }
.empty { background:white; border:1px solid #e5e7eb; border-radius:12px; padding:2rem; text-align:center; color:#6b7280; font-size:0.85rem; }
.walletform { background:white; border:1px solid #e5e7eb; border-radius:12px; padding:1.2rem; margin-bottom:1rem; }
.walletform h3, #pagos h3, #reportes h3, #clientes h3, #usuarios h3 { margin:0.9rem 0 0.8rem; font-size:0.95rem; }
.walletform label { font-size:0.8rem; color:#374151; margin-right:0.8rem; }
.walletform input { border:1px solid #d1d5db; border-radius:8px; padding:6px 8px; margin:2px 6px 8px 0; width:130px; }
.packbtn { background:#eef2ff; border:1px solid #c7d2fe; color:#3730a3; border-radius:8px; padding:5px 10px; font-size:0.78rem; cursor:pointer; margin-bottom:4px; }
.savebtn { background:#111827; color:white; border:none; border-radius:8px; padding:8px 16px; cursor:pointer; }
.hint { color:#6b7280; font-size:0.75rem; margin:0.5rem 0 0; }
.hint { font-size:0.75rem; color:#6b7280; margin-top:0.75rem; }
.hint a { color:#059669; }
.userchip { margin-top:auto; padding:0.8rem 1rem; font-size:0.75rem; color:#9ca3af; border-top:1px solid #1f2937; }
.userchip a { color:#f87171; text-decoration:none; margin-left:6px; }
.userform { background:white; border:1px solid #e5e7eb; border-radius:12px; padding:1.2rem; margin-bottom:1rem; }
.userform label { font-size:0.8rem; color:#374151; margin-right:0.8rem; }
.userform input, .userform select { border:1px solid #d1d5db; border-radius:8px; padding:6px 8px; margin:2px 6px 8px 0; }
.modal-bg { display:none; position:fixed; inset:0; background:rgba(17,24,39,.45); z-index:50; align-items:center; justify-content:center; }
.modal { background:white; border-radius:16px; padding:1.1rem 1.3rem; width:330px; max-width:94vw; max-height:88vh; overflow-y:auto; box-shadow:0 20px 50px rgba(0,0,0,.2); }
.modal h3 { margin:0 0 0.2rem; font-size:1.05rem; }
.modal-sub { color:#6b7280; font-size:0.82rem; margin:0 0 0.6rem; }
.modal label { display:block; font-size:0.78rem; color:#374151; margin-bottom:0.5rem; }
.modal input, .modal select { width:100%; border:1px solid #d1d5db; border-radius:8px; padding:8px; margin-top:3px; box-sizing:border-box; }
.modal-btns { display:flex; gap:8px; justify-content:flex-end; margin-top:0.8rem; }
.multi-toggle { display:flex; align-items:center; gap:7px; background:#fff7e6; border:1px solid #f0d9a0; border-radius:8px; padding:7px 9px; font-size:0.76rem; font-weight:600; cursor:pointer; }
.multi-toggle input { width:auto; margin:0; }
.court-checks { display:flex; flex-direction:column; gap:4px; margin-top:4px; max-height:150px; overflow:auto; }
.cc { display:flex; align-items:center; gap:8px; background:#f3f8f6; border:1px solid #e3ece8; border-radius:7px; padding:6px 9px; font-size:0.8rem; margin:0; cursor:pointer; }
.cc input { width:17px; height:17px; margin:0; accent-color:#2fa84a; flex:none; }
.cc.todas { background:#eaf6ee; border-color:#bfe4cb; font-weight:700; }
.cancelbtn { background:#f3f4f6; border:1px solid #d1d5db; border-radius:8px; padding:8px 14px; cursor:pointer; }
.dangerbtn { background:#dc2626; color:white; border:none; border-radius:8px; padding:8px 14px; cursor:pointer; }
.dangerbtn:disabled { opacity:0.6; }
#fab { display:none; position:fixed; bottom:20px; right:20px; width:58px; height:58px;
       border-radius:50%; background:#10b981; color:white; font-size:1.5rem; border:none;
       box-shadow:0 10px 24px rgba(16,185,129,.45); z-index:45; cursor:pointer;
       align-items:center; justify-content:center; }
.block[data-mid] { cursor:grab; }
.block.dragging { opacity:0.75; box-shadow:0 10px 24px rgba(0,0,0,.3); z-index:30; cursor:grabbing; }
.toast { position:fixed; bottom:22px; right:22px; background:#111827; color:white; padding:10px 16px;
         border-radius:10px; font-size:0.85rem; z-index:99; box-shadow:0 8px 24px rgba(0,0,0,.25); }
.toast.bad { background:#b02a2a; }
.configform { background:white; border:1px solid #e5e7eb; border-radius:12px; padding:1.2rem; margin-bottom:1rem; }
.configform label { display:inline-block; font-size:0.8rem; color:#374151; margin:0 1rem 0.7rem 0; }
.configform input { display:block; border:1px solid #d1d5db; border-radius:8px; padding:7px 9px; margin-top:3px; width:150px; }
.configform input.wide { width:330px; }
.configform h4 { margin:0.8rem 0 0.5rem; font-size:0.85rem; color:#111827; }
@media (max-width: 840px) {
  html, body { height:auto; }
  body { flex-direction:column; height:auto; overflow:visible; }
  .main { height:auto; overflow-x:auto; overflow-y:visible; }
  .sidebar { width:100%; height:auto; display:flex; flex-direction:row; align-items:center;
             overflow-x:auto; overflow-y:visible; padding:0.3rem 0.5rem; border-right:none;
             border-bottom:1px solid #e5e7eb; position:sticky; top:0; z-index:40; background:white; }
  .brand { display:none; }
  .nav-item { white-space:nowrap; padding:0.5rem 0.6rem; border-left:none; font-size:0.78rem; }
  .userchip { margin:0 0 0 auto; border-top:none; padding:0 0.5rem; white-space:nowrap; }
  .main { padding:0.7rem; }
  .topbar h1 { font-size:1rem; }
  .legend { display:none; }
  .cal-wrap { overflow-x:auto; }
  .court-col { min-width:120px; }
  .court-head { font-size:0.68rem; }
  .cards { grid-template-columns:repeat(2, 1fr); }
  #fab { display:flex; }
  .modal-bg { align-items:flex-start; padding-top:4vh; overflow-y:auto; }
  .modal { width:92vw; max-width:92vw; max-height:88vh; overflow-y:auto;
           padding:1.1rem; box-sizing:border-box; }
  /* iOS hace zoom si los campos tienen letra <16px — esto lo evita */
  .modal input, .modal select, .modal textarea,
  .walletform input, .userform input, .userform select,
  .configform input, textarea { font-size:16px; }
  .modal label { font-size:0.85rem; }
}
</style></head><body>
<div class="sidebar">
  <div class="brand">Match<span>Bot</span> Manager</div>
  %NAV_MAIN%
  %NAV_USUARIOS%
  <div class="userchip">%USERCHIP%</div>
</div>
<div class="main">
  <div class="topbar">
    <h1 id="title">📅 Calendario</h1>
    <div class="datenav">
      <a href="/panel?date=%PREV%">←</a>
      <span class="cur" style="position:relative;cursor:pointer" title="Toca para elegir fecha"
        onclick="var i=document.getElementById('datepick'); if(i.showPicker){try{i.showPicker();return}catch(e){}} i.focus();i.click();">📅 %DATELABEL%
        <input type="date" id="datepick" value="%DAYISO%" aria-label="Elegir fecha"
          onchange="if(this.value)location='/panel?date='+this.value"
          style="position:absolute;left:0;bottom:-6px;width:1px;height:1px;opacity:0;border:0;padding:0">
      </span>
      <a href="/panel?date=%NEXT%">→</a>
      <a href="/panel">Hoy</a>
    </div>
  </div>
  <section id="calendario" class="visible">%CALENDARIO%</section>
  <section id="reservas">%RESERVAS%</section>
  <section id="clientes">%CLIENTES%</section>
  <section id="premios">%PREMIOS%</section>
  <section id="pagos">%PAGOS%</section>
  <section id="reportes">%REPORTES%</section>
  <section id="torneos">%TORNEOS%</section>
  <section id="usuarios">%USUARIOS%</section>
  <section id="config">%CONFIG%</section>
</div>

<button id="fab" title="Nueva reserva">➕</button>

<div id="bookmodal" class="modal-bg">
  <form class="modal" method="post" action="/api/panel/book">
    <h3>➕ Nueva reserva</h3>
    <p class="modal-sub" id="bm_court_label"></p>
    <label class="multi-toggle"><input type="checkbox" id="bm_multi" onchange="toggleMulti()">
      <span>🎉 Reserva múltiple (varias canchas) — para fiestas/eventos</span></label>
    <label id="bm_court_single">Cancha<br><select name="court" id="bm_court">%COURT_OPTS%</select></label>
    <label id="bm_court_multi" style="display:none">Canchas (elige una o varias)
      <div class="court-checks" id="bm_courts">
        <label class="cc todas"><input type="checkbox" id="bm_all" onchange="toggleAll()"><span>✅ Todas las canchas</span></label>
        %COURT_CHECKS%</div></label>
    <input type="hidden" name="date" value="%DAYISO%">
    <label>Hora de inicio<br><input type="time" name="time" id="bm_time" step="1800" required></label>
    <label>Duración<br><select name="duration" id="bm_dur">
      <option value="60">60 minutos</option>
      <option value="90">90 minutos</option>
      <option value="120">120 minutos</option>
    </select></label>
    <label>Nombre del cliente<br><input name="name" id="bm_name" required placeholder="Juan Pérez"></label>
    <label>Teléfono (opcional, para avisos y sellos)<br><input name="phone" placeholder="8341234567"></label>
    <label>Cobro<br><select name="cobro" id="bm_cobro">
      <option value="single">Pago único (uno paga todo)</option>
      <option value="split">Dividido entre jugadores</option>
    </select></label>
    <label id="bm_players_wrap" style="display:none">¿Entre cuántos se divide?<br>
      <input type="number" name="players" id="bm_players" min="1" max="14" value="4"></label>
    <div class="modal-btns">
      <button type="button" class="cancelbtn" onclick="closeBookModal()">Cancelar</button>
      <button type="submit" class="savebtn">Crear reserva</button>
    </div>
  </form>
</div>

<div id="detailmodal" class="modal-bg">
  <div class="modal">
    <h3 id="dm_name">Reserva</h3>
    <p class="modal-sub" id="dm_info"></p>
    <div class="modal-btns">
      <button type="button" class="cancelbtn" onclick="closeDetail()">Cerrar</button>
      <button type="button" class="okbtn" id="dm_cobrar" style="background:#2fa84a;color:#fff">💵 Cobrar</button>
      <button type="button" class="dangerbtn" id="dm_cancel">🗑️ Cancelar reserva</button>
    </div>
  </div>
</div>

<div id="cobromodal" class="modal-bg">
  <div class="modal" style="width:420px">
    <h3>💵 Cobrar reserva</h3>
    <p class="modal-sub" id="co_info"></p>
    <div id="co_estado" style="display:flex;justify-content:space-between;align-items:center;background:#f3f6fb;border-radius:9px;padding:9px 12px;font-weight:700;font-size:0.9rem;margin-bottom:10px">
      <span>Total <b id="co_price">$0</b></span><span id="co_badge"></span>
    </div>
    <div id="co_lines"></div>
    <button type="button" class="cancelbtn" style="width:100%;margin-top:6px" onclick="coAdd()">＋ Agregar jugador</button>
    <div style="display:flex;justify-content:space-between;align-items:center;margin-top:12px;font-weight:800">
      <span>Capturado</span><span id="co_sum">$0</span>
    </div>
    <div style="display:flex;justify-content:space-between;align-items:center;margin-top:2px;color:#6b7280;font-size:0.85rem">
      <span id="co_falta_l">Falta</span><span id="co_falta">$0</span>
    </div>
    <div class="modal-btns">
      <button type="button" class="cancelbtn" onclick="closeCobro()">Cerrar</button>
      <button type="button" class="okbtn" id="co_save" style="background:#2563eb;color:#fff" onclick="coSave()">💾 Guardar cobro</button>
    </div>
    <p style="color:#6b7280;font-size:0.72rem;margin:8px 0 0">Cada jugador entra al Corte con su método. Se guarda todo de una sola vez.</p>
  </div>
</div>

<script>
var titles ={calendario:'📅 Calendario', reservas:'📋 Reservas', clientes:'👥 Clientes',
              premios:'🎟️ Premios', pagos:'💵 Pagos', reportes:'📊 Reportes',
              usuarios:'👤 Usuarios', config:'⚙️ Configuración', torneos:'🏆 Torneos'};
document.querySelectorAll('.nav-item[data-s]').forEach(function(it){
  it.addEventListener('click', function(){
    document.querySelectorAll('.nav-item').forEach(function(n){ n.classList.remove('active'); });
    it.classList.add('active');
    var s = it.dataset.s;
    document.querySelectorAll('section').forEach(function(sec){ sec.classList.remove('visible'); });
    document.getElementById(s).classList.add('visible');
    document.getElementById('title').textContent = titles[s];
  });
});

// ── Crear reserva picando el calendario ──
var PX_MIN = %PXMIN%, GRID_START = %GRIDSTART%, DAYISO = '%DAYISO%';
function closeBookModal(){ document.getElementById('bookmodal').style.display='none'; }
function toggleMulti(){
  var on = document.getElementById('bm_multi').checked;
  document.getElementById('bm_court_single').style.display = on ? 'none' : 'block';
  document.getElementById('bm_court_multi').style.display = on ? 'block' : 'none';
  document.getElementById('bm_court').disabled = on;
  // al activar múltiple, marca la cancha que se había elegido
  if (on) {
    var sel = document.getElementById('bm_court').value;
    document.querySelectorAll('#bm_courts input[name=courts]').forEach(function(c){ c.checked = (c.value === sel); });
    document.getElementById('bm_all').checked = false;
  }
}
function toggleAll(){
  var on = document.getElementById('bm_all').checked;
  document.querySelectorAll('#bm_courts input[name=courts]').forEach(function(c){ c.checked = on; });
}
document.getElementById('bookmodal').addEventListener('click', function(e){
  if (e.target === this) closeBookModal();
});
function toast(msg, bad){
  var t = document.createElement('div');
  t.className = 'toast' + (bad ? ' bad' : '');
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(function(){ t.remove(); }, 3500);
}
// Enviar sin salir de la página: el cuadro aparece al recargar el calendario
document.querySelector('#bookmodal form').addEventListener('submit', function(e){
  e.preventDefault();
  var f = e.target;
  var btn = f.querySelector('.savebtn');
  btn.disabled = true; btn.textContent = 'Creando...';
  fetch('/api/panel/book?ajax=1', {method:'POST', body:new FormData(f)})
    .then(function(r){ return r.json(); })
    .then(function(d){
      if (d.ok) {
        var m = d.multi ? ('✅ ' + d.created + ' canchas reservadas para ' + d.name + (d.skipped ? ' (' + d.skipped + ' ocupadas)' : ''))
                        : ('✅ Reserva creada para ' + d.name);
        toast(m + ' — actualizando...');
        setTimeout(function(){ location.href = '/panel?date=' + DAYISO; }, 2500);
      } else {
        toast('😕 ' + (d.error || 'No se pudo crear'), true);
        btn.disabled = false; btn.textContent = 'Crear reserva';
      }
    })
    .catch(function(){ toast('😕 Error de red', true);
      btn.disabled = false; btn.textContent = 'Crear reserva'; });
});

// ── Detalle de reserva: clic para ver y cancelar ──
function closeDetail(){ document.getElementById('detailmodal').style.display='none'; }
document.getElementById('detailmodal').addEventListener('click', function(e){
  if (e.target === this) closeDetail();
});
function openDetail(bl){
  var name = (bl.querySelector('.bname')||{}).textContent || 'Reserva';
  var time = (bl.querySelector('.btime')||{}).textContent || '';
  var court = (bl.parentElement.dataset||{}).court || '';
  document.getElementById('dm_name').textContent = '🎾 ' + name;
  document.getElementById('dm_info').textContent = court + ' · ' + time +
    ' — arrastra el cuadro para cambiar hora o cancha';
  var cob = document.getElementById('dm_cobrar');
  if (cob) cob.onclick = function(){ openCobro(bl.dataset.mid); };
  var btn = document.getElementById('dm_cancel');
  btn.disabled = false; btn.textContent = '🗑️ Cancelar reserva';
  btn.onclick = function(){
    if (!confirm('¿Cancelar la reserva de ' + name + ' (' + time + ')? Esto no se puede deshacer.')) return;
    btn.disabled = true; btn.textContent = 'Cancelando...';
    var fd = new FormData();
    fd.append('match_id', bl.dataset.mid);
    fetch('/api/panel/cancel', {method:'POST', body:fd})
      .then(function(r){ return r.json(); })
      .then(function(d){
        if (d.ok) { toast('✅ Reserva cancelada'); setTimeout(function(){ location.reload(); }, 2000); }
        else { toast('😕 ' + (d.error || 'No se pudo cancelar'), true);
               btn.disabled = false; btn.textContent = '🗑️ Cancelar reserva'; }
      })
      .catch(function(){ toast('😕 Error de red', true);
        btn.disabled = false; btn.textContent = '🗑️ Cancelar reserva'; });
  };
  document.getElementById('detailmodal').style.display = 'flex';
}

// ── Cobro en la misma ventana ──
var CO_MID='', CO_PRICE=0, CO_FORMAS=[['efectivo','Efectivo'],['debito','Débito'],['credito','Crédito'],['transferencia','Transfer'],['monedero','Monedero (saldo)']];
function coMoney(n){ return '$'+(Math.round(n*100)/100).toLocaleString('es-MX'); }
function closeCobro(){ document.getElementById('cobromodal').style.display='none'; }
function coFormaSel(){ return '<select class="co_f" style="width:118px;flex:0 0 auto">'+CO_FORMAS.map(function(f){return '<option value="'+f[0]+'">'+f[1]+'</option>';}).join('')+'</select>'; }
function coLineHtml(name, monto){
  return '<div class="co_line" style="display:flex;gap:6px;align-items:center;margin-bottom:7px">'+
    '<input class="co_n" value="'+(name||'')+'" placeholder="Jugador" style="flex:1;min-width:0">'+
    '<input class="co_m" type="number" step="10" min="0" value="'+(monto||0)+'" style="width:76px" oninput="coCalc()">'+
    coFormaSel()+
    '<button type="button" onclick="this.parentElement.remove();coCalc()" style="background:none;border:0;color:#dc2626;font-size:1rem;cursor:pointer">✕</button></div>';
}
function coAdd(name, monto){ document.getElementById('co_lines').insertAdjacentHTML('beforeend', coLineHtml(name,monto)); coCalc(); }
function coCalc(){
  var sum=0; document.querySelectorAll('#co_lines .co_m').forEach(function(i){ sum+=parseFloat(i.value||'0')||0; });
  document.getElementById('co_sum').textContent=coMoney(sum);
  var falta=CO_PRICE-sum;
  document.getElementById('co_falta_l').textContent = falta>=0 ? 'Falta' : 'Sobra';
  document.getElementById('co_falta').textContent=coMoney(Math.abs(falta));
  document.getElementById('co_falta').style.color = Math.abs(falta)<0.01 ? '#16a34a' : (falta>0?'#b45309':'#dc2626');
}
function openCobro(mid){
  CO_MID=mid; closeDetail();
  document.getElementById('co_lines').innerHTML='<div style="color:#6b7280;padding:8px">Cargando…</div>';
  document.getElementById('cobromodal').style.display='flex';
  fetch('/api/panel/cobro-estado/'+encodeURIComponent(mid)).then(function(r){return r.json();}).then(function(d){
    if(!d.ok){ document.getElementById('co_lines').innerHTML='<div style="color:#dc2626">'+(d.error||'Error')+'</div>'; return; }
    CO_PRICE=d.remaining>0 ? d.remaining : d.price;
    document.getElementById('co_info').textContent=d.court+' · '+d.when;
    document.getElementById('co_price').textContent=coMoney(d.price);
    var badge=document.getElementById('co_badge');
    if(d.fully_paid){ badge.innerHTML='<span style="background:#e7f6ec;color:#15803d;padding:3px 10px;border-radius:999px;font-size:.8rem">✅ Pagado</span>'; }
    else { badge.innerHTML='<span style="background:#fff4e0;color:#9a6b00;padding:3px 10px;border-radius:999px;font-size:.8rem">Pendiente '+coMoney(d.remaining)+'</span>'; }
    document.getElementById('co_lines').innerHTML='';
    var players=d.players||[]; var n=players.length||1; var base=Math.floor((CO_PRICE/n));
    players.forEach(function(nm,i){ var amt = i===n-1 ? (CO_PRICE-base*(n-1)) : base; coAdd(nm, amt); });
    coCalc();
  }).catch(function(){ document.getElementById('co_lines').innerHTML='<div style="color:#dc2626">Error de red</div>'; });
}
function coSave(){
  var lines=[];
  document.querySelectorAll('#co_lines .co_line').forEach(function(ln){
    var m=parseFloat(ln.querySelector('.co_m').value||'0')||0;
    if(m>0) lines.push({participante:(ln.querySelector('.co_n').value||'Jugador'), monto:m, forma:ln.querySelector('.co_f').value});
  });
  if(!lines.length){ toast('Captura al menos un pago', true); return; }
  var btn=document.getElementById('co_save'); btn.disabled=true; btn.textContent='Guardando…';
  fetch('/api/panel/cobrar/multi',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({match_id:CO_MID, lines:lines})})
    .then(function(r){return r.json();}).then(function(d){
      btn.disabled=false; btn.textContent='💾 Guardar cobro';
      if(d.ok){ toast('✅ Cobro guardado'+(d.fully_paid?' (pagado completo)':'')); closeCobro(); setTimeout(function(){location.reload();},1200); }
      else { toast('😕 '+(d.error||'Error'), true); }
    }).catch(function(){ btn.disabled=false; btn.textContent='💾 Guardar cobro'; toast('😕 Error de red', true); });
}

document.getElementById('fab').addEventListener('click', function(){
  var now = new Date();
  var mins = Math.min(Math.max(now.getHours()*60 + 30*Math.ceil(now.getMinutes()/30), GRID_START), GRID_START + 960);
  var hh = String(Math.floor(mins/60)).padStart(2,'0');
  document.getElementById('bm_time').value = hh + ':' + String(mins%60).padStart(2,'0');
  document.getElementById('bm_court_label').textContent = 'Elige la cancha y la hora';
  document.getElementById('bookmodal').style.display = 'flex';
});

// ── Arrastrar una reserva para moverla de hora/cancha ──
(function(){
  var drag = null;
  function minsToHHMM(mins){
    var hh = String(Math.floor(mins/60)).padStart(2,'0');
    return hh + ':' + String(mins%60).padStart(2,'0');
  }
  document.querySelectorAll('.block[data-mid]').forEach(function(bl){
    if (!bl.dataset.mid) return;
    bl.addEventListener('mousedown', function(e){
      e.preventDefault();
      drag = { bl: bl, startY: e.clientY, startX: e.clientX,
               origBody: bl.parentElement, origTop: parseInt(bl.style.top),
               moved: false };
    });
  });
  document.addEventListener('mousemove', function(e){
    if (!drag) return;
    if (!drag.moved && Math.abs(e.clientY-drag.startY)+Math.abs(e.clientX-drag.startX) < 6) return;
    drag.moved = true;
    drag.bl.classList.add('dragging');
    drag.bl.style.pointerEvents = 'none';
    var under = document.elementFromPoint(e.clientX, e.clientY);
    var body = under && under.closest ? under.closest('.court-body') : null;
    if (body) {
      if (drag.bl.parentElement !== body) body.appendChild(drag.bl);
      var rect = body.getBoundingClientRect();
      var mins = GRID_START + (e.clientY - rect.top) / PX_MIN;
      mins = Math.round(mins/30)*30;
      drag.curMins = mins;
      drag.curBody = body;
      drag.bl.style.top = ((mins - GRID_START) * PX_MIN) + 'px';
    }
  });
  document.addEventListener('mouseup', function(e){
    if (!drag) return;
    var d = drag; drag = null;
    d.bl.classList.remove('dragging');
    d.bl.style.pointerEvents = '';
    if (!d.moved) { openDetail(d.bl); return; }
    if (!d.curBody) return;
    var court = d.curBody.dataset.court;
    var hhmm = minsToHHMM(d.curMins);
    if (!confirm('¿Mover esta reserva a ' + court + ' a las ' + hhmm + '?')) {
      location.reload(); return;
    }
    toast('Moviendo reserva...');
    var fd = new FormData();
    fd.append('match_id', d.bl.dataset.mid);
    fd.append('court', court);
    fd.append('date', DAYISO);
    fd.append('time', hhmm);
    fd.append('duration', d.bl.dataset.dur || '90');
    fetch('/api/panel/move', {method:'POST', body:fd})
      .then(function(r){ return r.json(); })
      .then(function(r2){
        if (r2.ok) { toast('✅ Reserva movida — actualizando calendario...');
                     setTimeout(function(){ location.reload(); }, 2500); }
        else { toast('😕 ' + (r2.error || 'No se pudo mover'), true);
               setTimeout(function(){ location.reload(); }, 1800); }
      })
      .catch(function(){ toast('😕 Error de red', true);
                         setTimeout(function(){ location.reload(); }, 1800); });
  });
})();
document.getElementById('bm_cobro').addEventListener('change', function(){
  document.getElementById('bm_players_wrap').style.display =
    this.value === 'split' ? 'block' : 'none';
});
document.querySelectorAll('.court-body').forEach(function(body){
  body.style.cursor = 'crosshair';
  body.addEventListener('click', function(e){
    if (e.target.closest('.block')) return;  // ya hay reserva ahí
    var rect = body.getBoundingClientRect();
    var mins = GRID_START + (e.clientY - rect.top) / PX_MIN;
    mins = Math.round(mins / 30) * 30;
    var hh = String(Math.floor(mins / 60)).padStart(2, '0');
    var mm = String(mins % 60).padStart(2, '0');
    var court = body.dataset.court || '';
    var isFut = /f[uú]t?bol/i.test(court);
    document.getElementById('bm_court').value = court;
    document.getElementById('bm_court_label').textContent = '🎾 ' + court;
    document.getElementById('bm_time').value = hh + ':' + mm;
    document.getElementById('bm_dur').value = isFut ? '60' : '90';
    document.getElementById('bm_players').value = isFut ? 7 : 4;
    document.getElementById('bookmodal').style.display = 'flex';
    document.getElementById('bm_name').focus();
  });
});
</script>
</body></html>"""


def torneos_html() -> str:
    """🏆 Ligas y torneos: crear (pegando nombres de Excel) + lista."""
    try:
        from api import tournaments
        lista = tournaments.list_all()
    except Exception as e:
        logger.error(f"panel torneos: {e}")
        lista = []
    form = (
        '<div class="userform"><h3>🏆 Nuevo torneo o liga</h3>'
        '<form method="post" action="/api/panel/torneos">'
        '<label>Nombre<input name="name" required placeholder="Torneo Navideño 2026"></label>'
        '<label>Deporte<select name="sport">'
        '<option value="padel">🎾 Pádel</option>'
        '<option value="futbol">⚽ Fútbol</option></select></label>'
        '<label>Formato<select name="fmt">'
        '<option value="grupos">Grupos + eliminatoria</option>'
        '<option value="liga">Liga (todos contra todos)</option></select></label>'
        '<p class="hint">Pega los nombres desde Excel, uno por renglón. '
        'En pádel pega la pareja completa en un renglón '
        '(ej. <i>Juan Pérez / Luis García</i>). Los grupos se arman al azar.</p>'
        '<textarea name="players" required rows="8" '
        'style="width:100%;max-width:480px;border:1px solid #d1d5db;'
        'border-radius:8px;padding:8px" '
        'placeholder="Juan Pérez / Luis García&#10;Caro G. / Marcela V.&#10;..."></textarea>'
        '<div style="margin-top:0.6rem"><button type="submit" class="savebtn">'
        'Crear y sortear grupos</button></div></form></div>'
    )
    tabla = ""
    if lista:
        filas = "".join(
            f'<tr><td><a href="/panel/torneo/{t["id"]}"><b>{_esc(t["name"])}</b></a></td>'
            f'<td>{"🎾" if t["sport"] == "padel" else "⚽"}</td>'
            f'<td>{_esc(t["fmt"])}</td><td>{_esc(t["status"])}</td>'
            f'<td>{t["created_at"].strftime("%d/%m/%Y") if t["created_at"] else ""}</td></tr>'
            for t in lista)
        tabla = ('<table class="tbl"><tr><th>Torneo</th><th></th><th>Formato</th>'
                 '<th>Estado</th><th>Creado</th></tr>' + filas + '</table>')
    else:
        tabla = '<div class="empty">Aún no hay torneos. ¡Crea el primero!</div>'
    return form + tabla


def config_page_html() -> str:
    """Página de Configuración propia, bonita, con horarios POR DÍA."""
    try:
        from api import settings as st
        v = st.all_values()
    except Exception as e:
        logger.error(f"config page: {e}")
        v = {}

    DOW = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

    def _v(k, d=""):
        return _esc(v.get(k, d))

    # Filas de horario por día (con interruptor de Cerrado)
    day_rows = ""
    for i, d in enumerate(DOW):
        cerrado = v.get(f"h_d{i}_cerrado") == "1"
        chk = " checked" if cerrado else ""
        closed_cls = " closed" if cerrado else ""
        day_rows += (
            f'<div class="dayrow{closed_cls}" id="dr{i}">'
            f'<div class="dayhead"><div class="dayname">{d}</div>'
            f'<label class="switch"><input type="checkbox" name="h_d{i}_cerrado" value="1"{chk} '
            f'onchange="document.getElementById(\'dr{i}\').classList.toggle(\'closed\',this.checked)">'
            f'<span>Cerrado</span></label></div>'
            f'<div class="daytimes">'
            f'<label>Abre<input type="time" name="h_d{i}_abre" value="{_v(f"h_d{i}_abre","06:30")}"></label>'
            f'<span class="dash">–</span>'
            f'<label>Cierra<input type="time" name="h_d{i}_cierra" value="{_v(f"h_d{i}_cierra","23:00")}"></label>'
            f'</div></div>')

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Configuración — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 90px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.92;font-size:14px;text-decoration:none}}
.wrap{{max-width:680px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:18px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:20px;margin:16px 0}}
.card h2{{font-size:17px;margin:0 0 4px;color:var(--green-d);display:flex;align-items:center;gap:8px}}
.card .sub{{font-size:13px;color:var(--muted);margin:0 0 14px}}
.dayrow{{padding:12px 0;border-top:1px solid var(--line)}}
.dayrow:first-of-type{{border-top:0}}
.dayhead{{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}}
.dayname{{font-weight:800;font-size:15px}}
.switch{{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:700;color:var(--muted);cursor:pointer}}
.switch input{{width:18px;height:18px;accent-color:var(--danger,#c0392b)}}
.daytimes{{display:flex;align-items:flex-end;gap:8px}}
.daytimes label{{display:flex;flex-direction:column;font-size:11px;font-weight:700;color:var(--muted);gap:3px}}
.daytimes input{{font-size:16px;padding:9px 10px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.dash{{padding-bottom:9px;color:var(--muted);font-weight:700}}
.dayrow.closed .daytimes{{opacity:.35;pointer-events:none}}
.dayrow.closed .dayname::after{{content:" · Cerrado";color:var(--danger,#c0392b);font-size:12px;font-weight:700}}
.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase;letter-spacing:.3px}}
input.t,textarea.t{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff;font-family:inherit}}
textarea.t{{font-family:ui-monospace,Menlo,monospace;font-size:14px}}
.two{{display:flex;gap:12px}} .two>div{{flex:1}}
.hint{{font-size:13px;color:var(--muted);margin-top:8px}} .hint a{{color:var(--green-d);font-weight:700;text-decoration:none}}
.links{{display:flex;flex-wrap:wrap;gap:10px;margin-top:4px}}
.links a{{background:#eef7f3;color:var(--green-d);font-weight:700;text-decoration:none;padding:10px 14px;border-radius:10px;font-size:14px}}
.savebar{{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid var(--line);
padding:12px 16px calc(12px + env(safe-area-inset-bottom));box-shadow:0 -4px 18px rgba(20,48,36,.08)}}
.savebar .wrap{{padding:0 16px}}
.savebtn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:14px;padding:15px;font-size:16px;font-weight:800;cursor:pointer}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>⚙️ Configuración del club</h1></div></header>
<form method="post" action="/api/panel/settings">
<div class="wrap">
  <div class="card">
    <h2>🕐 Horarios por día</h2>
    <p class="sub">A qué hora abre y cierra el club cada día. El bot y la página del cliente ofrecen canchas solo en este rango.</p>
    {day_rows}
  </div>

  <div class="card">
    <h2>💲 Precios</h2>
    <p class="sub">Precio base por reserva. Para precios por hora o promos, usa el módulo de Precios.</p>
    <div class="two">
      <div><label class="fld">Pádel — precio base (MXN)</label>
        <input class="t" type="number" name="precio_respaldo" value="{_v('precio_respaldo')}"></div>
      <div><label class="fld">Fútbol — precio base (MXN)</label>
        <input class="t" type="number" name="precio_futbol" value="{_v('precio_futbol')}"></div>
    </div>
    <div class="two">
      <div><label class="fld">Precio de clase (MXN)</label>
        <input class="t" type="number" name="precio_clase" value="{_v('precio_clase')}"></div>
      <div><label class="fld">Salón — la hora al profe (MXN)</label>
        <input class="t" type="number" name="precio_salon_hora" value="{_v('precio_salon_hora')}"></div>
    </div>
    <div class="links" style="margin-top:12px"><a href="/panel/precios">💲 Precios por día y hora →</a></div>
  </div>

  <div class="card">
    <h2>💰 Monedero</h2>
    <p class="sub">Paquetes de recarga, formato <code>paga:recibe</code> separados por coma.</p>
    <input class="t" type="text" name="paquetes_monedero" value="{_v('paquetes_monedero')}">
  </div>

  <div class="card">
    <h2>🚫 Cancelación</h2>
    <p class="sub">Con cuántas horas de anticipación puede el cliente cancelar en línea.</p>
    <label class="fld">Horas mínimas antes</label>
    <input class="t" type="number" name="cancel_horas" min="0" value="{_v('cancel_horas')}">
  </div>

  <div class="card">
    <h2>🎾 Canchas</h2>
    <p class="sub">Una cancha por línea, formato <code>Nombre|DEPORTE</code> (PADEL o FOOTBALL7).</p>
    <textarea class="t" name="canchas" rows="8">{_v('canchas')}</textarea>
  </div>

  <div class="card">
    <h2>🧾 Conexión con el POS (Sistema Mostrador)</h2>
    <p class="sub">Al marcar una reserva "Cobrada", MatchBot avisa al POS para que entre al mismo Corte Z. Estos datos te los da la cuenta del POS.</p>
    <label class="fld">URL del webhook del POS</label>
    <input class="t" type="text" name="pos_webhook_url" value="{_v('pos_webhook_url')}" placeholder="https://sistemamostrador.com/api/ingresos-externos">
    <div class="two">
      <div><label class="fld">API key</label><input class="t" type="text" name="pos_api_key" value="{_v('pos_api_key')}"></div>
      <div><label class="fld">Empresa (id) para canchas</label><input class="t" type="text" name="pos_empresa_id" value="{_v('pos_empresa_id')}"></div>
    </div>
    <label class="fld">Códigos de forma de pago (forma:código, por coma)</label>
    <input class="t" type="text" name="pos_formas" value="{_v('pos_formas')}" placeholder="efectivo:01,debito:02,transferencia:03,credito:04">
  </div>

  <div class="card">
    <h2>📱 Teléfonos de aviso</h2>
    <div class="two">
      <div><label class="fld">WhatsApp de avisos</label>
        <input class="t" type="text" name="tel_avisos" value="{_v('tel_avisos')}"></div>
      <div><label class="fld">WhatsApp para clases</label>
        <input class="t" type="text" name="tel_clases" value="{_v('tel_clases')}"></div>
    </div>
  </div>

  <div class="card">
    <h2>📂 Otros módulos</h2>
    <div class="links">
      <a href="/panel/precios">💲 Precios</a>
      <a href="/panel/festivos">📅 Días festivos</a>
      <a href="/panel/recurrentes">🔁 Reservas fijas</a>
    </div>
  </div>
</div>
<div class="savebar"><div class="wrap"><button class="savebtn" type="submit">Guardar configuración</button></div></div>
</form>
</body></html>"""


def config_html() -> str:
    """⚙️ Configuración (solo superadmin): horarios, precios, monedero, teléfonos."""
    try:
        from api import settings as st
        v = st.all_values()
    except Exception as e:
        logger.error(f"panel config: {e}")
        return '<div class="empty">No se pudo cargar la configuración.</div>'

    def inp(key, tipo="text", wide=False):
        cls = ' class="wide"' if wide else ""
        return (f'<label>{st.LABELS.get(key, key)}'
                f'<input{cls} type="{tipo}" name="{key}" value="{_esc(v.get(key, ""))}"></label>')

    return (
        '<form class="configform" method="post" action="/api/panel/settings" '
        'onsubmit="this.querySelector(\'button\').disabled=true">'
        '<h3>⚙️ Configuración del club</h3>'
        '<p class="hint">Estos valores los usa el bot de WhatsApp, la recepcionista '
        'de voz y este panel. Los cambios aplican en ~1 minuto.</p>'
        '<h4>🕐 Horarios (los usa el bot para ofrecer canchas)</h4>'
        + inp("h_lv_abre", "time") + inp("h_lv_cierra", "time")
        + inp("h_sab_abre", "time") + inp("h_sab_cierra", "time")
        + inp("h_dom_abre", "time") + inp("h_dom_cierra", "time")
        + '<h4>💲 Precios</h4>'
        + inp("precio_respaldo", "number") + inp("precio_clase", "number")
        + '<h4>💰 Monedero</h4>'
        + inp("paquetes_monedero", "text", wide=True)
        + '<h4>🎾 Canchas (una por línea: <code>Nombre|DEPORTE</code>)</h4>'
        + '<label class="wide">Canchas del club'
        + f'<textarea name="canchas" rows="8" style="width:100%;font-size:15px;'
          f'padding:10px;border:1.5px solid #e3ece8;border-radius:10px;font-family:monospace">'
          f'{_esc(v.get("canchas",""))}</textarea></label>'
        + '<p class="hint">Deportes: PADEL o FOOTBALL7. Ej: <code>Cancha 1 - Massey Ferguson|PADEL</code></p>'
        + '<h4>📱 Teléfonos de aviso</h4>'
        + inp("tel_avisos") + inp("tel_clases")
        + '<h4>📄 Más ajustes</h4>'
        + '<p class="hint"><a href="/panel/festivos">📅 Días festivos / cierres</a> · '
          '<a href="/panel/precios">💲 Precios por día y hora</a> · '
          '<a href="/panel/recurrentes">🔁 Reservas fijas</a></p>'
        + '<div style="margin-top:0.8rem"><button type="submit" class="savebtn">'
          'Guardar configuración</button></div>'
        '</form>'
    )


def usuarios_html() -> str:
    """Sección Usuarios (solo superadmin): crear staff y ver cuentas."""
    try:
        from api import auth
        users = auth.list_users()
    except Exception as e:
        logger.error(f"panel usuarios: {e}")
        users = []
    form = (
        '<div class="userform"><h3>➕ Crear o actualizar usuario</h3>'
        '<form method="post" action="/api/panel/users">'
        '<label>Usuario<input name="username" required placeholder="caro"></label>'
        '<label>Nombre<input name="name" required placeholder="Caro García"></label>'
        '<label>Contraseña<input name="password" type="password" required></label>'
        '<label>Rol<select name="role">'
        '<option value="staff">Staff (ver + recargas)</option>'
        '<option value="caja">Cajero (solo Caja y Corte)</option>'
        '<option value="superadmin">Super admin</option></select></label> '
        '<button type="submit" class="savebtn">Guardar</button>'
        '</form><p class="hint">Si el usuario ya existe, se actualiza su contraseña y rol. '
        'Para desactivar: agrega ?off=usuario a /api/panel/users</p></div>'
    )
    rows = "".join(
        f'<tr><td><b>{_esc(u["name"] or u["username"])}</b></td>'
        f'<td>{_esc(u["username"])}</td>'
        f'<td>{"👑 Super admin" if u["role"]=="superadmin" else ("🧾 Cajero" if u["role"]=="caja" else "👔 Staff")}</td>'
        f'<td>{"✅ Activo" if u["active"] else "⛔ Inactivo"}</td></tr>'
        for u in users)
    tabla = ('<table class="tbl"><tr><th>Nombre</th><th>Usuario</th>'
             '<th>Rol</th><th>Estado</th></tr>' + rows + '</table>') if users else ''
    return form + tabla


def usuarios_page_html(msg: str = "", ok: bool = True) -> str:
    """Página de Usuarios (solo superadmin): crear, editar, activar/desactivar."""
    try:
        from api import auth
        users = auth.list_users()
    except Exception as e:
        logger.error(f"usuarios page: {e}")
        users = []

    rows = ""
    for u in users:
        un = _esc(u["username"]); nm = _esc(u["name"] or u["username"])
        rol = u["role"]
        rol_lbl = {"superadmin": "👑 Super admin", "caja": "🧾 Cajero"}.get(rol, "👔 Staff")
        estado = ('<span class="pill ok">✅ Activo</span>' if u["active"]
                  else '<span class="pill off">⛔ Inactivo</span>')
        if u["active"]:
            toggle = (f'<form method="post" action="/api/panel/users?off={un}" style="display:inline">'
                      f'<button class="b-off">Desactivar</button></form>')
        else:
            toggle = (f'<form method="post" action="/api/panel/users?on={un}" style="display:inline">'
                      f'<button class="b-on">Activar</button></form>')
        edit = (f'<button class="b-edit" onclick="editar(\'{un}\',\'{_esc(u["name"] or "")}\',\'{rol}\')">✏️ Editar</button>')
        rows += (f'<div class="urow"><div><b>{nm}</b> <span class="u-tag">{rol_lbl}</span>'
                 f'<div class="u-d">usuario: {un} · {estado}</div></div>'
                 f'<div class="u-actions">{edit}{toggle}</div></div>')
    lista = rows or '<div class="empty">No hay usuarios.</div>'
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""

    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Usuarios — MatchBot</title>
<style>
:root{{--green:#2fa84a;--green-d:#1f7a37;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.45}}
header{{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:18px 20px;border-bottom:4px solid #c9a23c}}
header h1{{margin:0;font-size:20px}} header a{{color:#fff;opacity:.92;font-size:14px;text-decoration:none}}
.wrap{{max-width:640px;margin:0 auto;padding:0 16px}}
.card{{background:#fff;border-radius:18px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:20px;margin:16px 0}}
.card h2{{font-size:17px;margin:0 0 4px;color:var(--green-d)}}
.sub{{font-size:13px;color:var(--muted);margin:0 0 12px}}
label.fld{{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 5px;text-transform:uppercase;letter-spacing:.3px}}
input,select{{width:100%;font-size:16px;padding:12px;border:1.5px solid var(--line);border-radius:10px;background:#fff}}
.btn{{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:12px;padding:14px;font-size:16px;font-weight:800;cursor:pointer;margin-top:16px}}
.urow{{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:12px 0;border-top:1px solid var(--line);flex-wrap:wrap}}
.urow:first-of-type{{border-top:0}}
.u-tag{{font-size:11px;font-weight:800;color:var(--green-d);background:#e7f5ec;padding:2px 8px;border-radius:6px}}
.u-d{{color:var(--muted);font-size:13px;margin-top:3px}}
.pill{{font-size:11px;font-weight:800;padding:1px 7px;border-radius:6px}}
.pill.ok{{background:#e7f5ec;color:#1f7a37}}.pill.off{{background:#fdecea;color:#c0392b}}
.u-actions{{display:flex;gap:6px}}
.b-edit,.b-off,.b-on{{border:1.5px solid var(--line);background:#fff;border-radius:9px;padding:8px 10px;font-size:13px;font-weight:700;cursor:pointer}}
.b-off{{color:var(--danger);border-color:#ecc6c2}} .b-on{{color:var(--green-d);border-color:#bfe4cb}}
.empty{{text-align:center;color:var(--muted);padding:24px}}
.aviso{{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}}
.aviso.ok{{background:#e7f5ec;color:#1f7a37}}.aviso.err{{background:#fdecea;color:#c0392b}}
</style></head><body>
<header><div class="wrap"><a href="/panel">← Panel</a><h1>👤 Usuarios</h1></div></header>
<div class="wrap">
{aviso}
<div class="card">
  <h2 id="formtitle">➕ Nuevo usuario</h2>
  <p class="sub">El usuario entra con su <b>usuario</b> y <b>contraseña</b>. Staff ve todo y hace recargas; Super admin además configura y administra usuarios.</p>
  <form method="post" action="/api/panel/users">
    <label class="fld">Usuario (para iniciar sesión)</label>
    <input id="f_user" name="username" required placeholder="caro" autocapitalize="off">
    <label class="fld">Nombre</label>
    <input id="f_name" name="name" required placeholder="Caro García">
    <label class="fld" id="f_passlbl">Contraseña</label>
    <input id="f_pass" name="password" type="password" placeholder="mínimo 6 caracteres">
    <label class="fld">Rol</label>
    <select id="f_role" name="role">
      <option value="staff">👔 Staff (ver + recargas)</option>
      <option value="caja">🧾 Cajero (solo Calendario, Caja y Corte)</option>
      <option value="superadmin">👑 Super admin</option>
    </select>
    <button class="btn" type="submit">Guardar usuario</button>
    <button type="button" class="b-edit" style="width:100%;margin-top:8px;display:none" id="f_cancel" onclick="nuevo()">Cancelar edición</button>
  </form>
</div>
<div class="card"><h2>Usuarios</h2>{lista}</div>
</div>
<script>
function editar(user,name,role){{
  document.getElementById('f_user').value=user;
  document.getElementById('f_user').readOnly=true;
  document.getElementById('f_name').value=name;
  document.getElementById('f_role').value=role;
  document.getElementById('f_pass').value='';
  document.getElementById('f_passlbl').innerHTML='Contraseña <span style="text-transform:none;font-weight:500">(déjala vacía para no cambiarla)</span>';
  document.getElementById('formtitle').textContent='✏️ Editar: '+user;
  document.getElementById('f_cancel').style.display='block';
  window.scrollTo(0,0);
}}
function nuevo(){{
  document.getElementById('f_user').value='';document.getElementById('f_user').readOnly=false;
  document.getElementById('f_name').value='';document.getElementById('f_pass').value='';
  document.getElementById('f_role').value='staff';
  document.getElementById('f_passlbl').textContent='Contraseña';
  document.getElementById('formtitle').textContent='➕ Nuevo usuario';
  document.getElementById('f_cancel').style.display='none';
}}
</script>
</body></html>"""


async def render_panel(playtomic, date_str: str = None, user: dict = None) -> str:
    now_local = _local(datetime.utcnow())
    try:
        day = date_cls.fromisoformat(date_str) if date_str else now_local.date()
    except ValueError:
        day = now_local.date()

    # Datos del espejo LOCAL de MatchBot (ya no dependemos de Playtomic).
    # Todas las reservas (bot, voz, web, panel y el histórico de Playtomic)
    # viven en bookings_mirror.
    all_rows = load_mirror_rows()
    day_rows = [r for r in all_rows if r["start_l"].date() == day and "CANCEL" not in r["status"]]
    upcoming = sorted(
        [r for r in all_rows if r["start_l"].date() >= now_local.date() and "CANCEL" not in r["status"]],
        key=lambda r: r["start_l"],
    )

    # Canchas desde la configuración local (sin Playtomic)
    try:
        from api import local_availability as la
        courts = [c["name"] for c in la.courts()]
    except Exception:
        courts = sorted({r["court"] for r in day_rows})

    tenant = os.getenv("PLAYTOMIC_TENANT_ID", "")
    label = f"{DAYS[day.weekday()]} {day.day} {MONTHS[day.month]}"
    if day == now_local.date():
        label = "Hoy · " + label

    is_super = bool(user and user.get("role") == "superadmin")
    role = (user or {}).get("role") or "staff"
    # Menú principal según rol. Cajero: solo Calendario, Caja, Corte.
    _all_main = [
        ('<div class="nav-item active" data-s="calendario">📅 Calendario</div>', "calendario"),
        ('<div class="nav-item" data-s="clientes">👥 Clientes</div>', "clientes"),
        ('<div class="nav-item" data-s="premios">🎟️ Premios</div>', "premios"),
        ('<div class="nav-item" data-s="reportes">📊 Reportes</div>', "reportes"),
        ('<div class="nav-item" data-s="torneos">🏆 Torneos</div>', "torneos"),
        ('<a class="nav-item" href="/panel/recurrentes">🔁 Fijas</a>', "fijas"),
        ('<a class="nav-item" href="/panel/pos">🛒 Caja</a>', "pos"),
        ('<a class="nav-item" href="/panel/corte">🧾 Corte</a>', "corte"),
        ('<a class="nav-item" href="/panel/monederos">💰 Monedero</a>', "monederos"),
        ('<a class="nav-item" href="/panel/salon">🏫 Salón</a>', "salon"),
        ('<a class="nav-item" href="/panel/precios">💲 Precios</a>', "precios"),
        ('<a class="nav-item" href="/panel/festivos">📅 Festivos</a>', "festivos"),
    ]
    CAJA_OK = {"calendario", "pos", "corte"}
    if role == "caja":
        nav_main = "".join(h for h, k in _all_main if k in CAJA_OK)
    else:
        nav_main = "".join(h for h, k in _all_main)
    nav_usuarios = ('<div class="nav-sec">ADMIN</div>'
                    '<a class="nav-item" href="/panel/config">⚙️ Configuración</a>'
                    '<a class="nav-item" href="/panel/usuarios">👤 Usuarios</a>'
                    if is_super else "")
    userchip = ""
    if user:
        rol = "👑" if is_super else "👔"
        userchip = (f'{rol} {_esc(user.get("name") or user.get("sub") or "")} '
                    f'<a href="/panel/logout">Salir</a>')

    html = (PAGE
        .replace("%PXMIN%", str(PX_PER_MIN))
        .replace("%GRIDSTART%", str(GRID_START_MIN))
        .replace("%DAYISO%", day.isoformat())
        .replace("%COURT_OPTS%", "".join(f'<option value="{_esc(c)}">{_esc(c)}</option>' for c in courts))
        .replace("%COURT_CHECKS%", "".join(
            f'<label class="cc"><input type="checkbox" name="courts" value="{_esc(c)}"><span>{_esc(c)}</span></label>'
            for c in courts))
        .replace("%NAV_MAIN%", nav_main)
        .replace("%NAV_USUARIOS%", nav_usuarios)
        .replace("%USERCHIP%", userchip)
        .replace("%TORNEOS%", torneos_html())
        .replace("%USUARIOS%", usuarios_html() if is_super else "")
        .replace("%CONFIG%", config_html() if is_super else "")
        .replace("%TENANT%", tenant)
        .replace("%PREV%", (day - timedelta(days=1)).isoformat())
        .replace("%NEXT%", (day + timedelta(days=1)).isoformat())
        .replace("%DATELABEL%", label)
        .replace("%CALENDARIO%", calendar_html(courts, day_rows, day))
        .replace("%RESERVAS%", reservas_html(upcoming))
        .replace("%CLIENTES%", clientes_html())
        .replace("%PREMIOS%", premios_html())
        .replace("%PAGOS%", pagos_html(upcoming))
        .replace("%REPORTES%", reportes_html(all_rows, courts))
    )
    return html
