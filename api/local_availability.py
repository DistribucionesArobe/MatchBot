"""
MatchBot — Disponibilidad 100% local (sin Playtomic).

Playtomic blindó su login (reCAPTCHA + refresh atado al navegador), así que
el bot ya no puede consultar disponibilidad allá. Este módulo la calcula solo
con datos de MatchBot:

  - Canchas: setting 'canchas' (una por línea "Nombre|DEPORTE"), con default
    = las 7 canchas reales del club.
  - Ocupación: tabla bookings_mirror (reservas no canceladas) del día.
  - Horario: settings.club_hours(weekday).

Horas en local (Cd. Victoria, UTC-6). El espejo guarda en UTC.
"""
import logging
import os
from datetime import datetime, timedelta

from db.database import execute
from api import settings as app_settings

logger = logging.getLogger("matchbot.local_avail")

OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
DUR_DEFAULT = 90   # minutos por slot (pádel)
STEP = 30          # cada media hora
# Duración por deporte (minutos)
SPORT_DUR = {"FOOTBALL7": 60, "FUTSAL": 60, "FOOTBALL_OTHERS": 60, "SALON": 60}


def sport_duration(sport: str) -> int:
    return SPORT_DUR.get((sport or "").upper(), DUR_DEFAULT)

# Canchas reales del club (default si el setting 'canchas' no está puesto)
DEFAULT_COURTS = [
    ("Cancha 1 - Massey Ferguson", "PADEL"),
    ("Cancha 2 - GMC", "PADEL"),
    ("Cancha Techada 3 - Honda Plaza", "PADEL"),
    ("Cancha Techada 4 - Aceromax", "PADEL"),
    ("Cancha Techada 5 - Hospital Providencial", "PADEL"),
    ("Cancha Techada 6 - MG Motor", "PADEL"),
    ("Futbol 1", "FOOTBALL7"),
    ("Salón", "SALON"),
]

SPORT_LABELS = {"PADEL": "Pádel", "FOOTBALL7": "Fútbol 7", "FUTSAL": "Futsal", "SALON": "Salón"}


def courts() -> list[dict]:
    """Lista de canchas del club [{name, sport, sport_label}]."""
    raw = app_settings.get("canchas", "").strip()
    pairs = []
    if raw:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                name, sport = line.split("|", 1)
            else:
                name, sport = line, "PADEL"
            name = name.strip()
            sport = sport.strip().upper() or "PADEL"
            if name:
                pairs.append((name, sport))
    if not pairs:
        pairs = DEFAULT_COURTS
    return [{"name": n, "sport": s, "sport_label": SPORT_LABELS.get(s, s.title())}
            for n, s in pairs]


# Deportes que NO se muestran en la página pública del cliente (son internos:
# el Salón se reserva solo por el link de clases y el panel).
PRIVATE_SPORTS = {"SALON"}


def sports(include_private: bool = False) -> list[dict]:
    """Deportes disponibles [{sport, label, n_courts}]. Por defecto oculta los
    privados (Salón), para no mostrarlos en la página pública."""
    out = {}
    for c in courts():
        if not include_private and c["sport"] in PRIVATE_SPORTS:
            continue
        out.setdefault(c["sport"], {"sport": c["sport"], "label": c["sport_label"], "n_courts": 0})
        out[c["sport"]]["n_courts"] += 1
    return list(out.values())


def _busy_by_court(date_str: str) -> dict:
    """Intervalos ocupados (UTC) por nombre de cancha, para la fecha local."""
    # Rango UTC que cubre el día local completo
    day = datetime.fromisoformat(date_str)
    start_local = day.replace(hour=0, minute=0, second=0)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local - timedelta(hours=OFFSET)
    end_utc = end_local - timedelta(hours=OFFSET)
    busy: dict[str, list] = {}
    try:
        rows = execute("""
            SELECT court, start_utc, end_utc, duration
            FROM bookings_mirror
            WHERE COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
              AND start_utc >= %s AND start_utc < %s
        """, [start_utc, end_utc], fetch_all=True) or []
        for r in rows:
            s = r["start_utc"]
            e = r["end_utc"]
            if e is None and s is not None:
                e = s + timedelta(minutes=int(r["duration"] or DUR_DEFAULT))
            if s and e:
                busy.setdefault((r["court"] or "").strip(), []).append((s, e))
    except Exception as ex:
        logger.error(f"_busy_by_court failed: {ex}")
    return busy


def availability(date_str: str, sport: str = None) -> list[dict]:
    """Canchas con sus horas libres para la fecha (y deporte opcional).
    Devuelve [{name, sport, sport_label, slots:[{time, start_local, start_utc,
    duration}]}]. Solo horas futuras."""
    # Días festivos / cierres: ese día no se ofrecen horarios
    try:
        from api import holidays
        closed, _ = holidays.is_closed(date_str)
        if closed:
            return []
    except Exception:
        pass

    try:
        wd = datetime.fromisoformat(date_str).weekday()
        if app_settings.is_day_closed(wd):
            return []
        open_min, close_min = app_settings.club_hours(wd)
    except Exception:
        open_min, close_min = 390, 1410

    busy = _busy_by_court(date_str)
    now_utc = datetime.utcnow()
    result = []
    want = sport.upper() if sport else None
    for c in courts():
        if want and c["sport"] != want:
            continue
        # Oculta espacios privados (Salón) salvo que se pidan explícitamente
        if not want and c["sport"] in PRIVATE_SPORTS:
            continue
        court_busy = busy.get(c["name"], [])
        dur = sport_duration(c["sport"])
        slots = []
        t = open_min
        while t + dur <= close_min:
            hh, mm = divmod(t, 60)
            local_dt = datetime.fromisoformat(f"{date_str}T{hh:02d}:{mm:02d}:00")
            start_utc = local_dt - timedelta(hours=OFFSET)
            end_utc = start_utc + timedelta(minutes=dur)
            if start_utc > now_utc:
                overlap = any(s < end_utc and e > start_utc for s, e in court_busy)
                if not overlap:
                    try:
                        from api import pricing
                        price = pricing.price_for(c["name"], local_dt, dur)
                    except Exception:
                        price = 0
                    slots.append({
                        "time": f"{hh:02d}:{mm:02d}",
                        "start_local": local_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                        "start_utc": start_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                        "duration": dur,
                        "price": price,
                    })
            t += STEP
        result.append({**c, "slots": slots})
    return result


def is_slot_free(court_name: str, start_utc_str: str, duration: int = DUR_DEFAULT) -> bool:
    """Revalida que una cancha/hora siga libre (anti doble-reserva)."""
    try:
        start = datetime.fromisoformat(start_utc_str[:19])
    except Exception:
        return False
    end = start + timedelta(minutes=duration)
    try:
        rows = execute("""
            SELECT start_utc, end_utc, duration FROM bookings_mirror
            WHERE court=%s AND COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
              AND start_utc < %s
            ORDER BY start_utc DESC LIMIT 50
        """, [court_name, end], fetch_all=True) or []
        for r in rows:
            s = r["start_utc"]
            e = r["end_utc"] or (s + timedelta(minutes=int(r["duration"] or duration)))
            if s and e and s < end and e > start:
                return False
    except Exception as ex:
        logger.error(f"is_slot_free failed: {ex}")
        return False
    return True


def my_bookings(phone: str, include_past: bool = False) -> list[dict]:
    """Reservas de un cliente por teléfono (últimos 10 dígitos)."""
    p10 = "".join(c for c in (phone or "") if c.isdigit())[-10:]
    if len(p10) < 10:
        return []
    try:
        rows = execute("""
            SELECT match_id, court, sport, start_utc, end_utc, duration,
                   customer_name, price, status, source
            FROM bookings_mirror
            WHERE phone10=%s AND COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
            ORDER BY start_utc DESC LIMIT 100
        """, [p10], fetch_all=True) or []
    except Exception as ex:
        logger.error(f"my_bookings failed: {ex}")
        return []
    out = []
    now_utc = datetime.utcnow()
    for r in rows:
        s = r["start_utc"]
        if not s:
            continue
        is_past = s < now_utc
        if is_past and not include_past:
            continue
        local = s + timedelta(hours=OFFSET)
        out.append({
            "match_id": r["match_id"],
            "court": r["court"],
            "sport": r["sport"],
            "sport_label": SPORT_LABELS.get((r["sport"] or "").upper(), r["sport"] or ""),
            "start_local": local,
            "duration": r["duration"] or DUR_DEFAULT,
            "customer_name": r["customer_name"],
            "price": float(r["price"] or 0),
            "status": r["status"],
            "is_past": is_past,
        })
    return out
