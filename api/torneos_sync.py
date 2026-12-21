"""
MatchBot — Sincronización de torneos desde Google Sheets.

La hoja de torneos del club (una fila por partido: Fecha, Hora, Cancha,
Categoría, Jornada, Pareja 1, Pareja 2, Set 1/2/3, Torneo) se lee cada pocos
minutos y cada partido se refleja en bookings_mirror como un BLOQUEO de cancha
(source='torneo'), para que esa cancha/hora quede ocupada y ni el bot, ni la
página, ni el panel la dupliquen.

Sentido único: hoja → MatchBot. La hoja sigue siendo la fuente del torneo
(y del sitio somoscpv.com). Aquí solo bloqueamos canchas.
"""
import logging
import os
import re
import csv
import io
from datetime import datetime, timedelta, date as date_cls

import httpx

from db.database import execute
from api import settings as app_settings, local_availability as la

logger = logging.getLogger("matchbot.torneos")

OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))

# URL de exportación CSV de la hoja (editable en settings 'torneos_sheet_csv')
DEFAULT_SHEET = ("https://docs.google.com/spreadsheets/d/"
                 "11-uUCMvrJM9nFh3inxPoe7pXbvln64nURLd4xasY9qM/export?format=csv&gid=1707631948")

_last = {"ok": None, "when": None, "partidos": 0, "error": None}


def _sheet_url() -> str:
    try:
        u = app_settings.get("torneos_sheet_csv", "").strip()
    except Exception:
        u = ""
    return u or DEFAULT_SHEET


def _parse_hora(s: str) -> tuple[int, int] | None:
    """'7 pm' → (19,0); '8:30 pm' → (20,30); '9 am' → (9,0)."""
    s = (s or "").strip().lower().replace(".", "")
    m = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        return None
    h = int(m.group(1))
    mnt = int(m.group(2) or 0)
    ap = m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if not (0 <= h <= 23):
        return None
    return (h, mnt)


def _parse_fecha(s: str, now_local: datetime) -> date_cls | None:
    """'21/12' → fecha del año en curso (o el próximo si ya pasó por mucho)."""
    s = (s or "").strip()
    m = re.match(r"(\d{1,2})[/\-](\d{1,2})(?:[/\-](\d{2,4}))?", s)
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    yr = m.group(3)
    try:
        if yr:
            y = int(yr)
            if y < 100:
                y += 2000
            return date_cls(y, mo, d)
        # sin año: usa el actual; si quedó muy en el pasado, usa el próximo
        cand = date_cls(now_local.year, mo, d)
        if (now_local.date() - cand).days > 45:
            cand = date_cls(now_local.year + 1, mo, d)
        return cand
    except ValueError:
        return None


def _court_map() -> dict:
    """{'1': 'Cancha 1 - Massey Ferguson', ..., 'futbol': 'Futbol 1'}."""
    courts = la.courts()
    padel = [c for c in courts if c["sport"] == "PADEL"]
    football = [c for c in courts if c["sport"] != "PADEL"]
    m = {}
    for i, c in enumerate(padel, start=1):
        m[str(i)] = c["name"]
    for i, c in enumerate(football, start=1):
        m[f"futbol{i}"] = c["name"]
    if football:
        m["futbol"] = football[0]["name"]
        m["futból"] = football[0]["name"]
        m["7"] = football[0]["name"]
    return m


def _map_court(raw: str, cmap: dict) -> str | None:
    key = (raw or "").strip().lower()
    key = key.replace("cancha", "").replace("techada", "").strip()
    # número suelto
    mnum = re.search(r"\d+", key)
    if "fut" in key:
        return cmap.get("futbol")
    if mnum:
        return cmap.get(mnum.group(0))
    return cmap.get(key)


async def sync() -> dict:
    """Lee la hoja y reconstruye los bloqueos de torneo (futuros) en el espejo."""
    global _last
    now_local = datetime.utcnow() + timedelta(hours=OFFSET)
    url = _sheet_url()
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            r = await client.get(url)
            if r.status_code != 200:
                _last = {"ok": False, "when": now_local.isoformat(timespec="seconds"),
                         "partidos": 0, "error": f"HTTP {r.status_code}"}
                return _last
            text = r.text
    except Exception as e:
        _last = {"ok": False, "when": now_local.isoformat(timespec="seconds"),
                 "partidos": 0, "error": str(e)[:150]}
        logger.error(f"torneos sync fetch failed: {e}")
        return _last

    cmap = _court_map()
    rows = list(csv.DictReader(io.StringIO(text)))

    def col(row, *names):
        for n in names:
            for k in row:
                if k and k.strip().lower() == n:
                    return (row[k] or "").strip()
        return ""

    partidos = []
    for row in rows:
        fecha = col(row, "fecha")
        hora = col(row, "hora")
        cancha = col(row, "cancha")
        if not (fecha and hora and cancha):
            continue
        d = _parse_fecha(fecha, now_local)
        hm = _parse_hora(hora)
        court = _map_court(cancha, cmap)
        if not (d and hm and court):
            continue
        local_dt = datetime(d.year, d.month, d.day, hm[0], hm[1])
        # solo futuros (desde hoy)
        if local_dt < now_local - timedelta(hours=3):
            continue
        start_utc = local_dt - timedelta(hours=OFFSET)
        sport = next((c["sport"] for c in la.courts() if c["name"] == court), "PADEL")
        dur = la.sport_duration(sport)
        cat = col(row, "categoría", "categoria")
        jor = col(row, "jornada")
        p1 = col(row, "pareja 1", "pareja1")
        p2 = col(row, "pareja 2", "pareja2")
        torneo = col(row, "torneo")
        etiqueta = "🏆 Torneo"
        if torneo:
            etiqueta += f" {torneo}"
        if cat:
            etiqueta += f" · {cat}"
        if jor:
            etiqueta += f" J{jor}"
        vs = " vs ".join([x for x in [p1, p2] if x]) or "Partido"
        partidos.append({
            "start_utc": start_utc, "court": court, "sport": sport, "dur": dur,
            "name": f"{etiqueta}", "notes": f"{vs}",
        })

    # Reconstruir: borra los bloqueos de torneo FUTUROS y reinserta
    try:
        execute("""DELETE FROM bookings_mirror
                   WHERE source='torneo' AND start_utc >= %s""",
                [datetime.utcnow() - timedelta(hours=3)])
    except Exception as e:
        logger.error(f"torneos sync delete failed: {e}")

    from api import mirror
    n = 0
    for p in partidos:
        iso = p["start_utc"].strftime("%Y-%m-%dT%H:%M:%S")
        mid = f"torneo-{p['court'][:6]}-{iso}".replace(" ", "")
        try:
            mirror.record(match_id=mid, court=p["court"], sport=p["sport"], start_utc=iso,
                          duration=p["dur"], name=p["name"], phone="", price=0,
                          payment_type="TORNEO", source="torneo", notes=p["notes"])
            execute("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                    [p["start_utc"] + timedelta(minutes=p["dur"]), mid])
            n += 1
        except Exception as e:
            logger.error(f"torneo block insert failed: {e}")

    _last = {"ok": True, "when": now_local.isoformat(timespec="seconds"),
             "partidos": n, "error": None}
    logger.info(f"🏆 Torneos sync: {n} partidos bloqueados")
    return _last


def status() -> dict:
    return dict(_last)
