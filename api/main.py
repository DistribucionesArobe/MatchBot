"""
MatchBot - Main FastAPI Application
https://matchbot.live
"""
import hashlib
import hmac
import json
import logging
import asyncio
import os
from datetime import date, datetime
from typing import Optional
from collections import defaultdict

from fastapi import FastAPI, Request, HTTPException, Query, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse

from config.settings import settings
from db.database import init_db, execute
from api.availability import get_available_slots, get_slots_summary
from api.bookings import (
    create_booking, confirm_booking, cancel_booking,
    get_bookings_for_date, get_customer_bookings, BookingError
)
from whatsapp.booking_flow import handle_message
from api.playtomic_client import playtomic

# ─── Logging ───
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
logger = logging.getLogger("matchbot")

# ─── App ───
app = FastAPI(title="MatchBot", version="1.0.0", docs_url="/docs")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict in production
    allow_methods=["*"],
    allow_headers=["*"],
)

# Archivos estáticos (logo, foto de portada del cliente, etc.)
try:
    from fastapi.staticfiles import StaticFiles
    _STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
    os.makedirs(_STATIC_DIR, exist_ok=True)
    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")
except Exception as _e:
    logging.getLogger("matchbot").warning(f"static mount failed: {_e}")

# ─── Message dedup & buffering (from CotizaExpress pattern) ───
_processed_msgs: dict[str, float] = {}
_msg_buffers: dict[str, list] = defaultdict(list)
_buffer_tasks: dict[str, asyncio.Task] = {}
MSG_DEDUP_WINDOW = 120  # seconds


# ─────────────────────────────────────────────────────
# STARTUP
# ─────────────────────────────────────────────────────

@app.on_event("startup")
async def startup():
    try:
        init_db()
        logger.info("🎾 MatchBot started — DB connected")
    except Exception as e:
        logger.warning(f"⚠️ DB not available: {e} — running without database")

    # Pre-load Playtomic court names at startup
    try:
        await playtomic._ensure_resource_names()
        logger.info(f"Playtomic court names loaded: {list(playtomic._resource_names.values())}")
    except Exception as e:
        logger.warning(f"Could not pre-load court names: {e}")

    # Daily self-check with WhatsApp alert on failure
    asyncio.create_task(_daily_health_loop())

    # Loyalty card: create tables + hourly stamp processing
    try:
        from api import loyalty
        loyalty.ensure_tables()
        logger.info("🎟️ Loyalty tables ready")
        from api import promos
        promos.ensure_tables()
        from api import customers
        customers.ensure_table()
        customers.ensure_guests_table()
        logger.info("📇 Customers table ready")
        from api import wallet
        wallet.ensure_tables()
        logger.info("💰 Wallet tables ready")
        from api import auth
        auth.ensure_table()
        auth.bootstrap_superadmin()
        logger.info("🔐 Panel auth ready")
        from api import settings as app_settings
        app_settings.ensure_table()
        logger.info("⚙️ Settings table ready")
        from api import mirror
        mirror.ensure_table()
        logger.info("🪞 Mirror table ready")
        from api import tournaments
        tournaments.ensure_table()
        logger.info("🏆 Tournaments table ready")
        from api import playtomic_auth_store
        playtomic_auth_store.ensure_table()
        logger.info("🔑 Playtomic token store ready")
        from api import recurring
        recurring.ensure_table()
        logger.info("🔁 Recurring rules table ready")
        from api import holidays
        holidays.ensure_table()
        from api import pricing
        pricing.ensure_table()
        from api import salon
        salon.ensure_tables()
        from api import pos
        pos.ensure_cols()
        from api import caja
        caja.ensure_tables()
        logger.info("📅💲🏫💵🛒 Holidays + pricing + salón + POS + caja ready")
    except Exception as e:
        logger.warning(f"Loyalty tables init failed: {e}")
    asyncio.create_task(_loyalty_loop())
    asyncio.create_task(_birthday_loop())
    asyncio.create_task(_mirror_loop())
    asyncio.create_task(_torneos_loop())

    logger.info("🎾 MatchBot started — matchbot.live")


async def _torneos_loop():
    """Cada 15 min: lee la hoja de torneos y bloquea esas canchas en el espejo."""
    await asyncio.sleep(25)
    while True:
        try:
            from api import torneos_sync
            await torneos_sync.sync()
        except Exception as e:
            logger.warning(f"torneos loop error: {e}")
        await asyncio.sleep(900)


# ─────────────────────────────────────────────────────
# LOYALTY — hourly stamp confirmation + reward notices
# ─────────────────────────────────────────────────────

async def _loyalty_loop():
    """Every hour: confirm stamps for played bookings and notify
    customers (and the owner) when a reward is unlocked."""
    from api import loyalty
    from whatsapp.sender import send_text
    await asyncio.sleep(300)  # wait for boot
    while True:
        try:
            events = await loyalty.process_pending(playtomic)
            phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
            token = os.getenv("WHATSAPP_TOKEN", "")
            notify_owner = os.getenv("CLUB_NOTIFY_PHONE", "528342546466")
            if phone_id and token:
                for ev in events:
                    try:
                        if ev["event"] == "half":
                            await send_text(phone_id, token, ev["phone"],
                                "🎉 *¡Llegaste a 5 sellos!*\n\n"
                                "Tu siguiente renta es a *MITAD DE PRECIO* 🎾\n"
                                "Se aplica automáticamente en tu próxima reserva.\n\n"
                                "Escribe *Reservar* para usarla.")
                            await send_text(phone_id, token, notify_owner,
                                f"🎟️ Cliente +{ev['phone']} llegó a 5 sellos — su próxima renta va a MITAD DE PRECIO.")
                        elif ev["event"] == "free":
                            await send_text(phone_id, token, ev["phone"],
                                "🏆 *¡COMPLETASTE TU TARJETA — 10 SELLOS!*\n\n"
                                "Tu siguiente renta es *GRATIS* 🎾🎉\n"
                                "Se aplica automáticamente en tu próxima reserva "
                                "y tu tarjeta empieza de nuevo.\n\n"
                                "Escribe *Reservar* para usarla.")
                            await send_text(phone_id, token, notify_owner,
                                f"🏆 Cliente +{ev['phone']} completó 10 sellos — su próxima renta es GRATIS.")
                        elif ev["event"] == "stamp":
                            await send_text(phone_id, token, ev["phone"],
                                f"🎟️ ¡Sello ganado por tu partido! Llevas *{ev['stamps']}/10*.\n"
                                f"Al sello 5: mitad de precio · Al 10: cancha gratis.\n"
                                f"Escribe *sellos* para ver tu tarjeta.")
                    except Exception as e:
                        logger.error(f"Loyalty notification failed: {e}")
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"Loyalty loop error: {e}")
        await asyncio.sleep(3600)  # every hour


# ─────────────────────────────────────────────────────
# ESPEJO LOCAL — copia de todas las reservas (cada 30 min)
# ─────────────────────────────────────────────────────

async def _mirror_loop():
    """Sincroniza el espejo local con Playtomic cada 30 minutos, para que
    MatchBot tenga copia completa de TODAS las reservas (incluidas las
    que el staff crea en el Manager)."""
    from api import mirror
    await asyncio.sleep(420)
    while True:
        try:
            await mirror.sync(playtomic)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"Mirror loop error: {e}")
        await asyncio.sleep(1800)


# ─────────────────────────────────────────────────────
# CUMPLEAÑOS — felicitación automática (plantilla promo)
# ─────────────────────────────────────────────────────

async def _birthday_loop():
    """Cada hora revisa si es ~11 AM local y felicita a los clientes
    que cumplen años hoy (una vez por año, respeta las bajas de promos)."""
    from api import customers, promos
    from whatsapp.sender import send_template, send_text
    await asyncio.sleep(600)
    offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
    while True:
        try:
            from datetime import datetime as _dt, timedelta as _td
            local = _dt.utcnow() + _td(hours=offset)
            if 11 <= local.hour < 12:
                cumpleaneros = customers.today_birthdays()
                if cumpleaneros:
                    phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
                    token = os.getenv("WHATSAPP_TOKEN", "")
                    notify_owner = os.getenv("CLUB_NOTIFY_PHONE", "528342546466")
                    optout = promos.opted_out_set()
                    for c in cumpleaneros:
                        to = c.get("wa_phone") or ("52" + c["phone10"])
                        if c["phone10"] in {p[-10:] for p in optout}:
                            customers.mark_bday_greeted(c["phone10"])
                            continue
                        first = (c.get("name") or "").split()[0]
                        msg = (f"🎂 ¡Feliz cumpleaños, {first}! 🎉 Todo el equipo del club "
                               f"te desea un gran día. Ven a celebrarlo a la cancha 🎾")
                        try:
                            await send_template(phone_id, token, to,
                                                promos.TEMPLATE_NAME, [msg],
                                                promos.TEMPLATE_LANG)
                            customers.mark_bday_greeted(c["phone10"])
                            await send_text(phone_id, token, notify_owner,
                                f"🎂 Hoy cumple años *{c.get('name')}* (+52 {c['phone10']}). "
                                f"Ya le mandé felicitación. ¡Échale porras si viene!")
                        except Exception as e:
                            logger.error(f"birthday greet failed for {c['phone10']}: {e}")
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"Birthday loop error: {e}")
        await asyncio.sleep(3600)


# ─────────────────────────────────────────────────────
# DAILY HEALTH CHECK — alerts club owner via WhatsApp
# ─────────────────────────────────────────────────────

async def _run_health_check() -> list[str]:
    """Verify the Playtomic integration end-to-end (without creating
    bookings). Returns a list of problems (empty = all good)."""
    problems = []
    try:
        # 1. Fresh login
        ok = await playtomic.login()
        if not ok:
            problems.append("Login a Playtomic falló")
            return problems

        # 2. Fresh tenant token with write permissions
        playtomic.tenant_token = None
        await playtomic.get_tenant_token()
        claims = getattr(playtomic, "_tenant_token_claims", {})
        scopes = claims.get("scopes", []) or []
        if "UP_MATCHES_RW" not in [str(s) for s in scopes]:
            problems.append("El token NO tiene permiso para crear reservas (UP_MATCHES_RW)")

        # 3. Availability for tomorrow
        from datetime import timedelta as _td
        offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
        local_now = datetime.utcnow() + _td(hours=offset)
        tomorrow = (local_now + _td(days=1)).strftime("%Y-%m-%d")
        avail = await playtomic.get_availability(tomorrow)
        if not avail:
            problems.append(f"Disponibilidad vacía para mañana ({tomorrow})")
    except Exception as e:
        problems.append(f"Error inesperado: {str(e)[:150]}")
    return problems


async def _send_health_alert(problems: list[str]):
    """Send WhatsApp alert to the club owner."""
    from whatsapp.sender import send_text
    phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
    token = os.getenv("WHATSAPP_TOKEN", "")
    notify = os.getenv("CLUB_NOTIFY_PHONE", "528342546466")
    if not phone_id or not token:
        logger.error("Health alert: WhatsApp credentials not configured")
        return
    msg = (
        "⚠️ *MatchBot — Alerta del chequeo automático*\n\n"
        + "\n".join(f"• {p}" for p in problems)
        + "\n\nEl bot podría no estar funcionando bien. "
        "Los clientes verán un mensaje de error si intentan reservar."
    )
    # send_alert: texto normal, y si la ventana de 24h está cerrada,
    # usa la plantilla aviso_club (se entrega siempre)
    from api.promos import send_alert
    await send_alert(phone_id, token, notify, msg)


_health_was_ok = True  # avoid repeated alerts; notify on state change only


async def _daily_health_loop():
    """Run the health check every 4 hours. Alert on failure, and send a
    recovery message when the problem clears. Only alerts on STATE
    CHANGES (no spam every 4h while broken)."""
    global _health_was_ok
    # Small delay after boot so deploys don't trigger noise
    await asyncio.sleep(600)
    while True:
        try:
            problems = await _run_health_check()
            if problems:
                logger.warning(f"Health check FAILED: {problems}")
                if _health_was_ok:
                    await _send_health_alert(problems)
                    _health_was_ok = False
            else:
                logger.info("Health check OK")
                if not _health_was_ok:
                    _health_was_ok = True
                    try:
                        from whatsapp.sender import send_text
                        phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
                        token = os.getenv("WHATSAPP_TOKEN", "")
                        notify = os.getenv("CLUB_NOTIFY_PHONE", "528342546466")
                        if phone_id and token:
                            from api.promos import send_alert as _sa
                            await _sa(phone_id, token, notify,
                                "✅ *MatchBot se recuperó* — el sistema de reservas vuelve a funcionar con normalidad.")
                    except Exception as e:
                        logger.error(f"Recovery notice failed: {e}")
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"Health loop error: {e}")
        await asyncio.sleep(4 * 3600)  # every 4 hours


@app.get("/api/voice/disponibilidad")
async def api_voice_disponibilidad(request: Request, date: str = Query("hoy")):
    """Herramienta del agente de voz: horarios libres."""
    from api import voice
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida o no configurada")
    return await voice.disponibilidad(playtomic, date)


@app.post("/api/voice/reservar")
async def api_voice_reservar(request: Request):
    """Herramienta del agente de voz: crear reserva."""
    from api import voice
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida o no configurada")
    body = await request.json()
    return await voice.reservar(
        playtomic,
        body.get("date", ""), body.get("time", ""),
        body.get("nombre", ""), body.get("telefono", ""),
    )


@app.post("/api/wallet/recarga")
async def api_wallet_recarga(request: Request):
    """Registrar recarga de monedero desde /panel (form). Requiere clave staff."""
    from fastapi.responses import HTMLResponse
    from api import wallet, customers
    from api import auth
    form = await request.form()
    user = auth.current_user(request)
    if not user:
        # Fallback para uso por API (curl): clave staff
        key = (form.get("key") or "").strip()
        staff_key = os.getenv("STAFF_KEY", "") or os.getenv("VOICE_API_KEY", "")
        if not staff_key or key != staff_key:
            return HTMLResponse(
                "<h3>❌ Inicia sesión en el panel para registrar recargas.</h3>"
                "<a href='/panel/login'>→ Iniciar sesión</a>", status_code=403)
    from fastapi.responses import RedirectResponse
    phone = (form.get("phone") or "").strip()
    name = (form.get("name") or "").strip()
    try:
        paid = float(form.get("paid") or 0)
        credited = float(form.get("credit") or 0)
        days = int(form.get("days") or 30)
    except ValueError:
        paid, credited, days = 0.0, 0.0, 30
    p10 = wallet._phone10(phone)
    if len(p10) != 10 or credited <= 0:
        return RedirectResponse(
            "/panel/monederos?ok=0&msg=Revisa el teléfono (10 díg.) y el monto",
            status_code=302)
    # Registrar nombre si lo dieron
    if name:
        try:
            if not customers.registered_name(p10):
                customers.save_name(p10, name.title(), source="panel")
        except Exception:
            pass

    venc = f", vence en {days} días" if days and days > 0 else ", sin vencimiento"
    quien = (user or {}).get("name") or (user or {}).get("sub") or "staff"
    new_balance = wallet.credit(p10, credited, paid,
                                concept=f"Recarga (pagó ${paid:.0f}{venc})",
                                created_by=quien, days=days)

    # Avisar al cliente por WhatsApp
    try:
        from api.promos import send_alert
        phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
        token = os.getenv("WHATSAPP_TOKEN", "")
        nombre = customers.registered_name(p10)
        saludo = f"¡Hola{', ' + nombre.split()[0] if nombre else ''}!"
        if phone_id and token:
            await send_alert(phone_id, token, "52" + p10,
                f"💰 {saludo} Tu monedero del club fue recargado.\n\n"
                f"➕ Abono: ${credited:.0f} MXN\n"
                f"💵 Saldo actual: *${new_balance:.0f} MXN*\n\n"
                f"Tus próximas reservas se pagan automáticamente con tu saldo. "
                f"Escribe *saldo* para consultarlo. 🎾")
    except Exception as e:
        logger.error(f"wallet recarga notify failed: {e}")

    return RedirectResponse(
        f"/panel/monederos?ok=1&msg=Recarga +${credited:.0f} a {p10} · saldo ${new_balance:.0f}",
        status_code=302)


@app.get("/api/voice/calling-settings")
async def api_voice_calling_settings(request: Request, creds: int = Query(0)):
    """Ver la config de llamadas (Calling API) del numero del bot."""
    from api import voice
    import httpx as _hx
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida o no configurada")
    token = os.getenv("WHATSAPP_TOKEN", "")
    phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
    url = f"https://graph.facebook.com/v25.0/{phone_id}/settings"
    if creds:
        url += "?include_sip_credentials=true"
    async with _hx.AsyncClient(timeout=20) as client:
        r = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    try:
        data = r.json()
    except Exception:
        data = {"raw": r.text}
    return {"status_code": r.status_code, "settings": data}


@app.post("/api/voice/enable-whatsapp-calling")
async def api_voice_enable_whatsapp_calling(request: Request):
    """Activa llamadas de WhatsApp en el numero del bot y las enruta por SIP
    al asistente de voz de Telnyx. NO afecta los mensajes del bot.
    Revertible con /api/voice/disable-whatsapp-calling."""
    from api import voice
    import httpx as _hx
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida o no configurada")
    token = os.getenv("WHATSAPP_TOKEN", "")
    phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
    sip_host = os.getenv(
        "VOICE_SIP_HOSTNAME",
        "assistant-d7187978-e40f-45ed-a59e-2a80de3d9e43.sip.telnyx.com")
    sip_port = int(os.getenv("VOICE_SIP_PORT", "5061"))
    payload = {
        "calling": {
            "status": "ENABLED",
            "call_icon_visibility": "DEFAULT",
            "sip": {
                "status": "ENABLED",
                "servers": [{"hostname": sip_host, "port": sip_port}],
            },
        }
    }
    async with _hx.AsyncClient(timeout=20) as client:
        r = await client.post(
            f"https://graph.facebook.com/v25.0/{phone_id}/settings",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            json=payload)
    try:
        data = r.json()
    except Exception:
        data = {"raw": r.text}
    return {"status_code": r.status_code, "result": data,
            "sip_host": sip_host, "sip_port": sip_port}


@app.post("/api/voice/disable-whatsapp-calling")
async def api_voice_disable_whatsapp_calling(request: Request):
    """Desactiva las llamadas de WhatsApp del numero del bot (reversa total)."""
    from api import voice
    import httpx as _hx
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida o no configurada")
    token = os.getenv("WHATSAPP_TOKEN", "")
    phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
    payload = {"calling": {"status": "DISABLED",
                           "sip": {"status": "DISABLED", "servers": []}}}
    async with _hx.AsyncClient(timeout=20) as client:
        r = await client.post(
            f"https://graph.facebook.com/v25.0/{phone_id}/settings",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            json=payload)
    try:
        data = r.json()
    except Exception:
        data = {"raw": r.text}
    return {"status_code": r.status_code, "result": data}


@app.get("/api/find-waba")
async def api_find_waba(candidates: str = Query("")):
    """Busca en que WABA vive el numero del bot (PHONE_NUMBER_ID_PADEL)."""
    import httpx as _hx
    token = os.getenv("WHATSAPP_TOKEN", "")
    target_phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
    results = {"target_phone_id": target_phone_id, "checked": {}}
    ids = [c.strip() for c in candidates.split(",") if c.strip()]
    if not ids:
        # WABAs vistos en el Business Manager del usuario (oct 2026)
        ids = ["4498523450386715", "2498253880588976", "1651710629422822",
               "1433446114449373", "1224835083125902", "2463184987468277"]
    async with _hx.AsyncClient(timeout=20) as client:
        for waba in ids:
            try:
                r = await client.get(
                    f"https://graph.facebook.com/v25.0/{waba}/phone_numbers",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if r.status_code == 200:
                    nums = r.json().get("data", [])
                    results["checked"][waba] = [
                        {"id": n.get("id"), "display": n.get("display_phone_number"),
                         "name": n.get("verified_name")} for n in nums
                    ]
                    if any(str(n.get("id")) == target_phone_id for n in nums):
                        results["FOUND"] = waba
                else:
                    results["checked"][waba] = f"{r.status_code}: {r.text[:120]}"
            except Exception as e:
                results["checked"][waba] = f"error: {str(e)[:100]}"
    return results


@app.get("/api/probe-availability")
async def api_probe_availability(date: str = Query("2026-11-06")):
    """TEMP: prueba variantes del endpoint de disponibilidad para
    descubrir el formato nuevo tras ENDPOINT_NOT_ALLOWED."""
    import httpx as _hx
    from api.playtomic_client import TENANT_ID as _TID, PLAYTOMIC_API as _API
    await playtomic.ensure_tenant_auth()
    tok = playtomic.tenant_token or playtomic.token
    mgr_headers = {
        "Authorization": f"Bearer {tok}",
        "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
        "x-authorization-scope": f"tenant:{_TID}",
    }
    plain = {"Authorization": f"Bearer {tok}"}
    base_params = {
        "sport_id": "PADEL",
        "tenant_id": _TID,
        "local_start_min": f"{date}T00:00:00",
        "local_start_max": f"{date}T23:59:59",
    }
    variants = {
        "v1 + user_id=me + plain": (f"{_API}/v1/availability", {**base_params, "user_id": "me"}, plain),
        "v1 + user_id=me + mgr_headers": (f"{_API}/v1/availability", {**base_params, "user_id": "me"}, mgr_headers),
        "v1 sin user_id + mgr_headers": (f"{_API}/v1/availability", base_params, mgr_headers),
        "v1 sin user_id + plain": (f"{_API}/v1/availability", base_params, plain),
        "v2 + mgr_headers": (f"{_API}/v2/availability", {**base_params, "user_id": "me"}, mgr_headers),
    }
    out = {}
    for label, (url, params, headers) in variants.items():
        try:
            r = await playtomic.client.get(url, params=params, headers=headers)
            if r.status_code == 200:
                data = r.json()
                n = len(data) if isinstance(data, list) else "?"
                out[label] = f"200 OK — {n} items"
            else:
                out[label] = f"{r.status_code}: {r.text[:100]}"
        except Exception as e:
            out[label] = f"err: {str(e)[:80]}"
    return out


@app.get("/api/create-promo-template")
async def api_create_promo_template(waba_id: str = Query(None)):
    """Crea la plantilla de promos 'promo_club' via API de Meta."""
    from api import promos
    token = os.getenv("WHATSAPP_TOKEN", "")
    if not token:
        return {"ok": False, "error": "WHATSAPP_TOKEN no configurado"}
    if waba_id:
        os.environ["WABA_ID"] = waba_id  # override para esta sesion
    return await promos.create_promo_template(token)


@app.get("/api/create-alert-template")
async def api_create_alert_template():
    """Crea la plantilla UTILITY 'aviso_club' para alertas internas."""
    from api import promos
    token = os.getenv("WHATSAPP_TOKEN", "")
    return await promos.create_alert_template(token)


@app.get("/api/promo-template-status")
async def api_promo_template_status():
    """Estado de aprobacion de la plantilla de promos."""
    from api import promos
    token = os.getenv("WHATSAPP_TOKEN", "")
    return await promos.template_status(token)


@app.get("/api/test-notify")
async def api_test_notify():
    """Send a test WhatsApp message to the club owner's notify phone."""
    from whatsapp.sender import send_text
    phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
    token = os.getenv("WHATSAPP_TOKEN", "")
    notify = os.getenv("CLUB_NOTIFY_PHONE", "528342546466")
    if not phone_id or not token:
        return {"ok": False, "error": "WhatsApp credentials not configured"}
    try:
        await send_text(phone_id, token, notify,
            "🔔 *Prueba de notificaciones MatchBot*\n\n"
            "Si estás viendo este mensaje, las alertas al club funcionan correctamente. ✅\n\n"
            "Por este medio te llegarán: nuevas reservas, cancelaciones, "
            "premios de clientes frecuentes y alertas del sistema.")
        return {"ok": True, "sent_to": notify}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


@app.get("/api/health-check")
async def api_health_check(send_alert: int = Query(0)):
    """Run the self-check now. ?send_alert=1 also sends the WhatsApp
    alert if there are problems (for testing the alert path)."""
    problems = await _run_health_check()
    if problems and send_alert:
        await _send_health_alert(problems)
    return {"ok": len(problems) == 0, "problems": problems}


# ─────────────────────────────────────────────────────
# CLUB ROUTING — map WhatsApp phone_number_id → club
# ─────────────────────────────────────────────────────

import os

# Env-based routing: PHONE_NUMBER_ID_PADEL → club_id 1, PHONE_NUMBER_ID_SALON → club_id 2
_PHONE_MAP = {}

def _build_phone_map():
    """Build phone_number_id → club mapping from env vars."""
    global _PHONE_MAP
    pairs = [
        (os.getenv("PHONE_NUMBER_ID_PADEL", ""), 1, "Club de Padel Victoria"),
        (os.getenv("PHONE_NUMBER_ID_SALON", ""), 2, "Salón Multiusos Victoria"),
    ]
    for phone_id, club_id, name in pairs:
        if phone_id:
            _PHONE_MAP[phone_id] = {
                "id": club_id,
                "name": name,
                "wa_phone_id": phone_id,
                "wa_token": os.getenv("WHATSAPP_TOKEN", ""),
            }

_build_phone_map()


def _resolve_club(phone_number_id: str) -> dict | None:
    """Resolve phone_number_id to club dict. Uses env vars ONLY.

    Only processes messages for explicitly configured phone numbers
    (PHONE_NUMBER_ID_PADEL, PHONE_NUMBER_ID_SALON). Messages from any
    other number (e.g. CotizaExpress / Aceromax) are ignored.
    """
    if phone_number_id in _PHONE_MAP:
        return _PHONE_MAP[phone_number_id]

    # No fallback - unknown numbers are intentionally ignored so that
    # MatchBot does not hijack messages meant for other bots/WABAs.
    return None


# ─────────────────────────────────────────────────────
# WHATSAPP WEBHOOK (Meta Cloud API)
# ─────────────────────────────────────────────────────

@app.get("/webhook")
async def webhook_verify(request: Request):
    """WhatsApp webhook verification (GET)."""
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == settings.WA_VERIFY_TOKEN:
        logger.info("Webhook verified")
        return PlainTextResponse(challenge)

    raise HTTPException(403, "Verification failed")


@app.post("/webhook")
async def webhook_receive(request: Request):
    """WhatsApp incoming message webhook (POST)."""
    body = await request.json()

    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages", [])

            if not messages:
                continue

            # Get phone_number_id to identify which club
            metadata = value.get("metadata", {})
            phone_number_id = metadata.get("phone_number_id", "")

            # Map phone_number_id → club using env vars
            club = _resolve_club(phone_number_id)
            if not club:
                logger.warning(f"Unknown phone_number_id: {phone_number_id}")
                continue

            # Extract WhatsApp profile name from contacts
            contacts = value.get("contacts", [])
            wa_profile_name = ""
            if contacts:
                wa_profile_name = contacts[0].get("profile", {}).get("name", "")

            for msg in messages:
                wa_msg_id = msg.get("id", "")

                # Dedup
                now = datetime.now().timestamp()
                if wa_msg_id in _processed_msgs:
                    continue
                _processed_msgs[wa_msg_id] = now

                # Clean old dedup entries
                cutoff = now - MSG_DEDUP_WINDOW
                stale = [k for k, v in _processed_msgs.items() if v < cutoff]
                for k in stale:
                    del _processed_msgs[k]

                sender = msg.get("from", "")

                # Log inbound message
                execute("""
                    INSERT INTO wa_messages (club_id, wa_phone, direction, message_type, content, wa_message_id)
                    VALUES (%s, %s, 'inbound', %s, %s::jsonb, %s)
                """, [club["id"], sender, msg.get("type", ""), json.dumps(msg), wa_msg_id])

                # Interactive replies (button/list taps) are deliberate
                # single actions — process IMMEDIATELY, no buffering.
                if msg.get("type") == "interactive":
                    buf_key = f"{club['id']}:{sender}"
                    # Cancel any pending buffered text for this user
                    if buf_key in _buffer_tasks:
                        _buffer_tasks[buf_key].cancel()
                        _buffer_tasks.pop(buf_key, None)
                        _msg_buffers.pop(buf_key, None)
                    asyncio.create_task(
                        _process_single(dict(club), sender, msg, wa_profile_name)
                    )
                    continue

                # Typed text: buffer briefly to group rapid messages
                buf_key = f"{club['id']}:{sender}"
                _msg_buffers[buf_key].append(msg)

                if buf_key in _buffer_tasks:
                    _buffer_tasks[buf_key].cancel()

                _buffer_tasks[buf_key] = asyncio.create_task(
                    _process_buffered(buf_key, dict(club), sender, wa_profile_name)
                )

    return JSONResponse({"status": "ok"})


async def _process_single(club: dict, sender: str, msg: dict, profile_name: str = ""):
    """Process one message immediately (used for button/list replies)."""
    try:
        await handle_message(club, sender, msg, profile_name=profile_name)
    except Exception as e:
        logger.error(f"Error handling interactive from {sender}: {e}", exc_info=True)


async def _process_buffered(buf_key: str, club: dict, sender: str, profile_name: str = ""):
    """Wait for buffer window, then process the last message."""
    await asyncio.sleep(settings.MSG_BUFFER_SECONDS)

    messages = _msg_buffers.pop(buf_key, [])
    _buffer_tasks.pop(buf_key, None)

    if not messages:
        return

    # Solo texto: procesar únicamente el último (intención final del usuario).
    # Si hay contactos compartidos u otros tipos, procesar TODOS en orden
    # (ej. mandó 3 contactos seguidos para su reserva).
    if all(m.get("type") == "text" for m in messages):
        messages = messages[-1:]
    for m in messages:
        try:
            await handle_message(club, sender, m, profile_name=profile_name)
        except Exception as e:
            logger.error(f"Error handling message from {sender}: {e}", exc_info=True)


# ─────────────────────────────────────────────────────
# ADMIN API — Courts
# ─────────────────────────────────────────────────────

@app.get("/api/clubs/{club_id}/courts")
async def api_get_courts(club_id: int):
    """Get all courts for a club."""
    courts = execute(
        "SELECT * FROM courts WHERE club_id = %s AND active = TRUE ORDER BY sort_order",
        [club_id], fetch_all=True
    )
    return [dict(c) for c in courts]


# ─────────────────────────────────────────────────────
# ADMIN API — Availability
# ─────────────────────────────────────────────────────

@app.get("/api/clubs/{club_id}/availability")
async def api_get_availability(
    club_id: int,
    date: str = Query(..., description="Date in YYYY-MM-DD format"),
    court_id: Optional[int] = None,
    court_type: Optional[str] = None,
):
    """Get available slots for a date."""
    try:
        target = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format. Use YYYY-MM-DD")

    slots = get_available_slots(club_id, target, court_id=court_id, court_type=court_type)
    return slots


# ─────────────────────────────────────────────────────
# ADMIN API — Bookings
# ─────────────────────────────────────────────────────

@app.get("/api/clubs/{club_id}/bookings")
async def api_get_bookings(
    club_id: int,
    date: str = Query(..., description="Date in YYYY-MM-DD format"),
):
    """Get all bookings for a date (admin calendar view)."""
    try:
        target = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format")

    bookings = get_bookings_for_date(club_id, target)
    # Serialize time objects
    for b in bookings:
        b["start_time"] = str(b["start_time"])[:5]
        b["end_time"] = str(b["end_time"])[:5]
        b["booking_date"] = str(b["booking_date"])
        if b.get("created_at"):
            b["created_at"] = str(b["created_at"])
        if b.get("updated_at"):
            b["updated_at"] = str(b["updated_at"])
        if b.get("cancelled_at"):
            b["cancelled_at"] = str(b["cancelled_at"])
    return bookings


@app.post("/api/clubs/{club_id}/bookings")
async def api_create_booking(club_id: int, request: Request):
    """Create a booking from admin panel."""
    data = await request.json()
    try:
        booking = create_booking(
            club_id=club_id,
            court_id=data["court_id"],
            booking_date=date.fromisoformat(data["booking_date"]),
            start_time=data["start_time"],
            end_time=data["end_time"],
            wa_phone=data.get("wa_phone", "admin"),
            customer_name=data.get("customer_name"),
            booking_type=data.get("booking_type", "regular"),
            payment_method=data.get("payment_method"),
            amount_cents=data.get("amount_cents", 0),
            notes=data.get("notes"),
        )
        # Serialize
        booking["start_time"] = str(booking["start_time"])[:5]
        booking["end_time"] = str(booking["end_time"])[:5]
        booking["booking_date"] = str(booking["booking_date"])
        return booking
    except BookingError as e:
        raise HTTPException(409, str(e))


@app.patch("/api/clubs/{club_id}/bookings/{booking_id}/confirm")
async def api_confirm_booking(club_id: int, booking_id: int, request: Request):
    """Confirm/pay a booking from admin."""
    data = await request.json()
    try:
        booking = confirm_booking(booking_id, data.get("payment_method", "cash"))
        return {"status": "confirmed", "booking_id": booking_id}
    except BookingError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/clubs/{club_id}/bookings/{booking_id}/cancel")
async def api_cancel_booking(club_id: int, booking_id: int):
    """Cancel a booking from admin."""
    try:
        cancel_booking(booking_id, club_id)
        return {"status": "cancelled", "booking_id": booking_id}
    except BookingError as e:
        raise HTTPException(400, str(e))


# ─────────────────────────────────────────────────────
# ADMIN API — Customers
# ─────────────────────────────────────────────────────

@app.get("/api/clubs/{club_id}/customers")
async def api_get_customers(
    club_id: int,
    search: Optional[str] = None,
    limit: int = 50,
):
    """List customers for a club."""
    if search:
        customers = execute("""
            SELECT * FROM customers
            WHERE club_id = %s AND (name ILIKE %s OR phone ILIKE %s)
            ORDER BY last_booking DESC NULLS LAST
            LIMIT %s
        """, [club_id, f"%{search}%", f"%{search}%", limit], fetch_all=True)
    else:
        customers = execute("""
            SELECT * FROM customers WHERE club_id = %s
            ORDER BY last_booking DESC NULLS LAST LIMIT %s
        """, [club_id, limit], fetch_all=True)

    return [dict(c) for c in customers]


# ─────────────────────────────────────────────────────
# ADMIN API — Dashboard Stats
# ─────────────────────────────────────────────────────

@app.get("/api/clubs/{club_id}/stats")
async def api_get_stats(club_id: int):
    """Dashboard summary stats."""
    today = date.today()

    today_bookings = execute(
        "SELECT COUNT(*) as cnt FROM bookings WHERE club_id = %s AND booking_date = %s AND status != 'cancelled'",
        [club_id, today], fetch_one=True
    )
    today_revenue = execute(
        "SELECT COALESCE(SUM(amount_cents), 0) as total FROM bookings WHERE club_id = %s AND booking_date = %s AND payment_status = 'paid'",
        [club_id, today], fetch_one=True
    )
    total_customers = execute(
        "SELECT COUNT(*) as cnt FROM customers WHERE club_id = %s",
        [club_id], fetch_one=True
    )

    return {
        "today_bookings": today_bookings["cnt"],
        "today_revenue_cents": today_revenue["total"],
        "total_customers": total_customers["cnt"],
    }


# ─────────────────────────────────────────────────────
# ADMIN API — Playtomic (list/cancel matches)
# ─────────────────────────────────────────────────────

@app.get("/api/playtomic/matches")
async def api_playtomic_matches(
    date: str = Query(None, description="Date YYYY-MM-DD (optional, shows all if omitted)"),
):
    """List Playtomic matches. Optionally filter by local date."""
    if date:
        matches = await playtomic.list_matches(date)
    else:
        matches = await playtomic.list_all_matches_raw()

    # Load resource names for display
    await playtomic._ensure_resource_names()

    # Summarize for easy reading
    summary = []
    for m in matches:
        resource_id = m.get("resource_id", "")
        court_name = playtomic._resource_names.get(resource_id, resource_id[:8])
        start_utc = m.get("start_date", m.get("start", ""))
        end_utc = m.get("end_date", m.get("end", ""))

        # Convert to local time for display
        local_start = ""
        local_end = ""
        if start_utc and "T" in start_utc:
            local_start = playtomic._local_time_str(start_utc.split("T")[1][:5])
        if end_utc and "T" in end_utc:
            local_end = playtomic._local_time_str(end_utc.split("T")[1][:5])

        # Extract player info
        players = []
        for team in m.get("teams", []):
            for p in team.get("players", []):
                name = p.get("name", "")
                phone = p.get("phone", "")
                if name or phone:
                    players.append({"name": name, "phone": phone})

        summary.append({
            "match_id": m.get("match_id", ""),
            "court": court_name,
            "resource_id": resource_id,
            "start_utc": start_utc,
            "end_utc": end_utc,
            "local_time": f"{local_start}-{local_end}" if local_start else "",
            "status": m.get("status", ""),
            "players": players,
        })
    return {"count": len(matches), "matches": summary}


@app.delete("/api/playtomic/matches/{match_id}")
async def api_playtomic_cancel(match_id: str):
    """Cancel a Playtomic match by ID (admin)."""
    result = await playtomic.cancel_match(match_id)
    if result.get("success"):
        return {"status": "cancelled", "match_id": match_id}
    raise HTTPException(400, result.get("error", "Cancel failed"))


@app.get("/api/playtomic/cancel-match")
async def api_playtomic_cancel_get(match_id: str = Query(...)):
    """TEMP: Cancel a match via GET (for remote admin without curl DELETE)."""
    result = await playtomic.cancel_match(match_id)
    return result


@app.get("/api/playtomic/matches-list")
async def api_playtomic_matches_list(date: str = Query(...)):
    """TEMP: List matches for a local date — id, name, court, time."""
    matches = await playtomic.list_matches(date)
    out = []
    for m in matches:
        players = []
        for t in m.get("teams", []):
            for p in t.get("players", []):
                players.append(p.get("name", "?"))
        out.append({
            "match_id": m.get("match_id"),
            "start": m.get("start_date"),
            "resource": m.get("resource_name"),
            "players": players,
            "owner_id": m.get("owner_id"),
            "origin": m.get("match_origin"),
        })
    return {"count": len(out), "matches": out,
            "list_debug": getattr(playtomic, "_last_list_debug", {})}


@app.get("/api/playtomic/match-raw")
async def api_playtomic_match_raw(match_id: str = Query(...)):
    """TEMP: Fetch raw match JSON to diff working vs broken bookings."""
    await playtomic.ensure_tenant_auth()
    if not playtomic.tenant_token:
        return {"error": "no tenant token"}
    headers = {
        "Authorization": f"Bearer {playtomic.tenant_token}",
        "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
        "x-authorization-scope": f"tenant:{os.getenv('PLAYTOMIC_TENANT_ID', '')}",
    }
    try:
        r = await playtomic.client.get(
            f"https://manager.playtomic.io/api/v1/matches/{match_id}",
            headers=headers,
        )
        if r.status_code == 200:
            return r.json()
        return {"error": f"{r.status_code}: {r.text[:300]}"}
    except Exception as e:
        return {"error": str(e)[:300]}


@app.post("/api/playtomic/cancel-bulk")
async def api_playtomic_cancel_bulk(request: Request):
    """Cancel multiple Playtomic matches at once (admin)."""
    data = await request.json()
    match_ids = data.get("match_ids", [])
    results = []
    for mid in match_ids:
        r = await playtomic.cancel_match(mid)
        results.append({"match_id": mid, **r})
    return {"results": results}


# ─────────────────────────────────────────────────────
# ADMIN API — Playtomic Diagnostics
# ─────────────────────────────────────────────────────

@app.get("/api/playtomic/search")
async def api_playtomic_search(date: str = Query("2026-07-05")):
    """Search for bookings across multiple Playtomic API endpoints."""
    return await playtomic.search_bookings(date)


@app.get("/api/playtomic/debug")
async def api_playtomic_debug(date: str = Query(None)):
    """Debug: show raw Playtomic responses for tenant info + availability."""
    import httpx
    from datetime import date as d, timedelta

    if not date:
        offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
        local_now = datetime.utcnow() + timedelta(hours=offset)
        date = local_now.strftime("%Y-%m-%d")

    tenant_id = os.getenv("PLAYTOMIC_TENANT_ID", "")
    api = "https://manager.playtomic.io/api"
    results = {"code_version": "v28-auth-versionless", "date": date, "tenant_id": tenant_id}

    # Stored refresh-token status (new captcha-free auth path)
    try:
        from api import playtomic_auth_store as _store
        _t = _store.get_tokens()
        results["stored_token"] = {
            "has_refresh": bool(_t.get("refresh_token")),
            "has_access": bool(_t.get("access_token")),
            "updated_at": str(_t.get("updated_at")) if _t.get("updated_at") else None,
        }
    except Exception as e:
        results["stored_token_error"] = str(e)[:150]

    # Force a refresh-auth attempt and capture its raw diagnostics
    try:
        playtomic.token = None
        playtomic.tenant_token = None
        await playtomic.login_via_refresh()
        results["refresh_debug"] = getattr(playtomic, "_last_refresh_debug", {})
    except Exception as e:
        results["refresh_debug_error"] = str(e)[:200]

    # Show bot auth status
    results["bot_logged_in"] = playtomic.token is not None
    results["bot_user_id"] = playtomic.user_id
    results["bot_resource_names"] = playtomic._resource_names
    results["bot_resource_sports"] = playtomic._resource_sports

    # Try login now if not logged in. Probe BOTH auth endpoints server-side
    # with the REAL credentials so we can see which one Playtomic accepts.
    # On success we only report "OK" + the response keys — never token values.
    if not playtomic.token:
        email = os.getenv("PLAYTOMIC_EMAIL", "")
        pwd = os.getenv("PLAYTOMIC_PASSWORD", "")

        def _safe(r):
            if r.status_code == 200:
                try:
                    return {"status": 200, "keys": list(r.json().keys())}
                except Exception:
                    return {"status": 200, "keys": "non-json"}
            return {"status": r.status_code, "response": r.text[:200]}

        login_probes = {}
        # a) NEW versionless, plain creds
        try:
            login_probes["versionless_plain"] = _safe(await playtomic.client.post(
                f"{api}/auth/login", json={"email": email, "password": pwd}))
        except Exception as e:
            login_probes["versionless_plain"] = {"error": str(e)[:150]}
        # b) NEW versionless, with customer scope
        try:
            login_probes["versionless_custscope"] = _safe(await playtomic.client.post(
                f"{api}/auth/login", json={"email": email, "password": pwd,
                "requested_user_scopes": [{"scope_type": "CUSTOMER", "scope_id": None, "role": "ROLE_CUSTOMER"}]}))
        except Exception as e:
            login_probes["versionless_custscope"] = {"error": str(e)[:150]}
        # c) OLD v3 for comparison
        try:
            login_probes["v3_scopes"] = _safe(await playtomic.client.post(
                f"{api}/v3/auth/login", json={"email": email, "password": pwd,
                "requested_user_scopes": [
                    {"role": "ROLE_ACTIVITY_MANAGER", "scope_id": tenant_id},
                    {"role": "ROLE_TENANT_MANAGER", "scope_id": tenant_id}]}))
        except Exception as e:
            login_probes["v3_scopes"] = {"error": str(e)[:150]}

        results["login_probes"] = login_probes
        results["email_set"] = bool(email)
        results["password_set"] = bool(pwd)

        # Run the real login() path and the tenant-token exchange
        try:
            login_ok = await playtomic.login()
            results["login_retry"] = login_ok
            results["bot_logged_in_after_retry"] = playtomic.token is not None
            if playtomic.token:
                c = playtomic._decode_token_claims(playtomic.token)
                results["login_token_roles"] = [k for k in c.keys() if k.startswith("role")]
                results["login_available_scopes"] = getattr(playtomic, "_available_scopes", [])
                tok_ok = await playtomic.get_tenant_token()
                results["tenant_exchange_ok"] = tok_ok
        except Exception as e:
            results["login_test_error"] = str(e)

    # Test availability via bot's own method
    try:
        bot_avail = await playtomic.get_availability(date)
        results["bot_availability_courts"] = len(bot_avail)
        results["bot_availability_slots"] = sum(len(c.get("slots", [])) for c in bot_avail)
        if bot_avail:
            results["bot_availability_preview"] = [
                {"name": c["name"], "slots": len(c["slots"])} for c in bot_avail
            ]
    except Exception as e:
        results["bot_availability_error"] = str(e)

    # Per-request status codes from the bot's availability queries
    results["avail_query_debug"] = getattr(playtomic, "_last_avail_debug", {})
    results["has_tenant_token"] = playtomic.tenant_token is not None
    # Last booking attempt result (statuses + error bodies)
    results["last_booking_debug"] = getattr(playtomic, "_last_booking_debug", {})

    # Check the OTHER tenant ("TO BE DELETED") — the bot's manager role
    # may be attached to it instead of the tenant we use
    ALT_TENANT = "04007e09-6f59-4ed1-bbef-13c80aa0c906"
    try:
        r = await playtomic.client.get(
            f"{api}/v1/tenants/{ALT_TENANT}",
            headers=playtomic._auth_headers(),
        )
        if r.status_code == 200:
            info = r.json()
            alt_resources = info.get("resources", info.get("facilities", []))
            results["alt_tenant_name"] = info.get("tenant_name", info.get("name", "?"))
            results["alt_tenant_resources"] = [
                {"id": x.get("resource_id", x.get("id", "")), "name": x.get("name", ""), "sport": x.get("sport_id", "")}
                for x in (alt_resources[:10] if isinstance(alt_resources, list) else [])
            ]
        else:
            results["alt_tenant_error"] = f"{r.status_code}: {r.text[:150]}"
    except Exception as e:
        results["alt_tenant_error"] = str(e)[:200]
    # Claims of the current tenant token (roles = manager permissions)
    results["tenant_token_claims"] = getattr(playtomic, "_tenant_token_claims", {})
    # Claims of the customer (login) token — do the roles exist at login?
    if playtomic.token:
        c = playtomic._decode_token_claims(playtomic.token)
        results["customer_token_claims"] = {
            "aud": c.get("aud"),
            "scopes": c.get("scopes"),
            "roles": [k for k in c.keys() if k.startswith("role")],
        }

    async with httpx.AsyncClient(timeout=10, http2=True, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://playtomic.io",
        "Referer": "https://playtomic.io/",
    }) as client:
        # 1. Tenant info
        try:
            r = await client.get(f"{api}/v1/tenants/{tenant_id}")
            info = r.json() if r.status_code == 200 else r.text
            # Extract just the keys and resources summary
            if isinstance(info, dict):
                resources = info.get("resources", info.get("facilities", []))
                results["tenant_keys"] = list(info.keys())
                results["resources_count"] = len(resources)
                results["resources"] = [
                    {k: v for k, v in r.items() if k in ("resource_id", "id", "name", "resource_name", "sport_id")}
                    for r in (resources[:10] if isinstance(resources, list) else [])
                ]
            else:
                results["tenant_raw"] = str(info)[:500]
        except Exception as e:
            results["tenant_error"] = str(e)

        # 2. Availability raw (first 2 items)
        try:
            offset_h = abs(int(os.getenv("CLUB_UTC_OFFSET", "-6")))
            from datetime import date as d, timedelta
            target = d.fromisoformat(date)
            next_day = (target + timedelta(days=1)).isoformat()

            r = await client.get(f"{api}/v1/availability", params={
                "user_id": "me", "sport_id": "PADEL", "tenant_id": tenant_id,
                "start_min": f"{date}T{offset_h:02d}:00:00",
                "start_max": f"{next_day}T{offset_h:02d}:00:00",
            })
            if r.status_code == 200:
                avail = r.json()
                results["availability_count"] = len(avail) if isinstance(avail, list) else "not a list"
                if isinstance(avail, list) and avail:
                    results["availability_sample_keys"] = list(avail[0].keys())
                    # Show first item with limited slots
                    sample = dict(avail[0])
                    if "slots" in sample:
                        sample["slots"] = sample["slots"][:3]
                    results["availability_sample"] = sample
            else:
                results["availability_error"] = f"{r.status_code}: {r.text[:300]}"
        except Exception as e:
            results["availability_error"] = str(e)

    # 3. Cached resource names
    results["cached_resource_names"] = playtomic._resource_names

    return results


# ─────────────────────────────────────────────────────
# Health check
# ─────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def root_client_site():
    """matchbot.live → página pública de reservas del cliente."""
    from api import client_site
    return HTMLResponse(client_site.page())


# ─────────── API pública de la cara al cliente (sin Playtomic) ───────────
async def _notify_club(text: str):
    """Avisa al WhatsApp del club (reserva en línea, cancelación, etc.)."""
    try:
        from whatsapp.sender import send_text
        from api import settings as st
        phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
        token = os.getenv("WHATSAPP_TOKEN", "")
        to = st.get("tel_avisos", "")
        if phone_id and token and to:
            await send_text(phone_id, token, to, text)
    except Exception as e:
        logger.warning(f"_notify_club failed: {e}")


def _web_dates(n: int = 10) -> list:
    """Próximos n días (local) en YYYY-MM-DD, empezando hoy."""
    from datetime import timedelta as _td
    offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
    today = (datetime.utcnow() + _td(hours=offset)).date()
    return [(today + _td(days=i)).isoformat() for i in range(n)]


@app.get("/api/web/config")
async def web_config():
    from api import local_availability as la, settings as st, client_site
    try:
        price = st.get_float("precio_respaldo", 0)
    except Exception:
        price = 0
    # Logo / foto de portada: setting (URL o /static/...) o archivo en /static
    logo = st.get("logo_url", "")
    hero = st.get("hero_url", "")
    sdir = os.path.join(os.path.dirname(__file__), "static")
    if not logo:
        for ext in ("png", "jpg", "jpeg", "webp"):
            if os.path.exists(os.path.join(sdir, f"logo.{ext}")):
                logo = f"/static/logo.{ext}"
                break
    if not hero:
        for ext in ("jpg", "jpeg", "png", "webp"):
            if os.path.exists(os.path.join(sdir, f"hero.{ext}")):
                hero = f"/static/hero.{ext}"
                break
    return JSONResponse({
        "club": client_site.CLUB_NAME,
        "sports": la.sports(),
        "dates": _web_dates(10),
        "price": price,
        "cancel_hours": int(st.get_float("cancel_horas", 12)),
        "logo": logo,
        "hero": hero,
    })


@app.get("/api/web/availability")
async def web_availability(date: str = Query(...), sport: str = Query(None)):
    from api import local_availability as la, holidays
    try:
        closed, reason = holidays.is_closed(date)
        if closed:
            return JSONResponse({"date": date, "courts": [], "closed": True, "reason": reason})
        courts = la.availability(date, sport)
    except Exception as e:
        return JSONResponse({"courts": [], "error": str(e)[:150]})
    return JSONResponse({"date": date, "courts": courts})


@app.post("/api/web/reservar")
async def web_reservar(request: Request):
    from api import local_availability as la, mirror, customers, settings as st
    import uuid as _uuid
    from datetime import timedelta as _td
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos"}, status_code=400)
    court = (body.get("court") or "").strip()
    start_utc = (body.get("start_utc") or "").strip()
    dur = int(body.get("duration") or 90)
    name = (body.get("name") or "").strip()[:80]
    phone = "".join(c for c in (body.get("phone") or "") if c.isdigit())
    if not court or not start_utc or len(name) < 2 or len(phone) < 10:
        return JSONResponse({"ok": False, "error": "Completa nombre y teléfono"}, status_code=400)
    # Revalidar que siga libre (anti doble reserva)
    if not la.is_slot_free(court, start_utc, dur):
        return JSONResponse({"ok": False, "error": "Ese horario se acaba de ocupar. Elige otro."})
    # Deporte de la cancha
    sport = "PADEL"
    for c in la.courts():
        if c["name"] == court:
            sport = c["sport"]
            break
    try:
        from api import pricing
        from datetime import datetime as _dt2, timedelta as _td2
        _loc = _dt2.fromisoformat(start_utc[:19]) + _td2(hours=int(os.getenv("CLUB_UTC_OFFSET", "-6")))
        price = pricing.price_for(court, _loc, dur)
    except Exception:
        price = st.get_float("precio_respaldo", 0)
    match_id = "web-" + _uuid.uuid4().hex[:16]
    try:
        mirror.record(match_id=match_id, court=court, sport=sport, start_utc=start_utc,
                      duration=dur, name=name, phone=phone, price=price,
                      payment_type="PENDING", source="web", notes="Reserva en línea (cliente)")
        # fija end_utc para ocupación correcta
        start_dt = datetime.fromisoformat(start_utc[:19])
        execute("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                [start_dt + _td(minutes=dur), match_id])
        customers.touch_booking(phone, source="web")
        if not customers.registered_name(phone):
            customers.save_name(phone, name.title(), source="web")
    except Exception as e:
        return JSONResponse({"ok": False, "error": "No se pudo guardar. Reintenta."})
    # Aviso al club
    try:
        local = start_dt + _td(hours=int(os.getenv("CLUB_UTC_OFFSET", "-6")))
        await _notify_club(f"🎾 Nueva reserva en línea\n{name} ({phone})\n{court}\n"
                           f"{local.strftime('%d/%m %H:%M')} · {dur} min")
    except Exception:
        pass
    return JSONResponse({"ok": True, "match_id": match_id})


@app.get("/api/web/mis-reservas")
async def web_mis_reservas(phone: str = Query(...)):
    from api import local_availability as la, settings as st
    from datetime import datetime as _dt, timedelta as _td
    rsv = la.my_bookings(phone, include_past=False)
    try:
        cancel_h = int(st.get_float("cancel_horas", 12))
    except Exception:
        cancel_h = 12
    now = _dt.utcnow()
    out = []
    for r in rsv:
        # can_cancel si falta más que la política
        start_utc = r["start_local"] - _td(hours=int(os.getenv("CLUB_UTC_OFFSET", "-6")))
        can = (start_utc - now).total_seconds() > cancel_h * 3600
        out.append({
            "match_id": r["match_id"], "court": r["court"],
            "sport_label": r["sport_label"],
            "start_local": r["start_local"].strftime("%Y-%m-%dT%H:%M:%S"),
            "duration": r["duration"], "price": r["price"],
            "can_cancel": can,
        })
    return JSONResponse({"reservas": out})


@app.post("/api/web/cancelar")
async def web_cancelar(request: Request):
    from api import mirror
    from datetime import datetime as _dt, timedelta as _td
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos"}, status_code=400)
    mid = (body.get("match_id") or "").strip()
    phone = "".join(c for c in (body.get("phone") or "") if c.isdigit())[-10:]
    if not mid or len(phone) < 10:
        return JSONResponse({"ok": False, "error": "Datos incompletos"}, status_code=400)
    row = execute("SELECT phone10, start_utc FROM bookings_mirror WHERE match_id=%s",
                  [mid], fetch_one=True)
    if not row or (row["phone10"] or "")[-10:] != phone:
        return JSONResponse({"ok": False, "error": "Reserva no encontrada"})
    # política de cancelación (configurable)
    from api import settings as st
    try:
        cancel_h = int(st.get_float("cancel_horas", 12))
    except Exception:
        cancel_h = 12
    if row["start_utc"] and (row["start_utc"] - _dt.utcnow()).total_seconds() < cancel_h * 3600:
        return JSONResponse({"ok": False,
                             "error": f"Ya es muy tarde para cancelar en línea (mínimo {cancel_h} h antes). Llama al club."})
    mirror.mark_cancelled(mid)
    return JSONResponse({"ok": True})


@app.get("/panel", response_class=HTMLResponse)
async def admin_panel(request: Request, date: str = Query(None)):
    """Panel de administración estilo Playtomic Manager (requiere login)."""
    from fastapi.responses import RedirectResponse
    from api import auth
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    from api.panel import render_panel
    return HTMLResponse(await render_panel(playtomic, date, user=user))


@app.get("/panel/login", response_class=HTMLResponse)
async def panel_login_page():
    from api import auth
    return HTMLResponse(auth.login_page())


@app.post("/panel/login")
async def panel_login(request: Request):
    from fastapi.responses import RedirectResponse
    from api import auth
    form = await request.form()
    user = auth.login(form.get("username", ""), form.get("password", ""))
    if not user:
        return HTMLResponse(auth.login_page("Usuario o contraseña incorrectos."),
                            status_code=401)
    resp = RedirectResponse("/panel", status_code=302)
    resp.set_cookie(auth.COOKIE, auth.make_token(user), httponly=True,
                    max_age=auth.SESSION_HOURS * 3600, samesite="lax")
    return resp


@app.get("/panel/logout")
async def panel_logout():
    from fastapi.responses import RedirectResponse
    from api import auth
    resp = RedirectResponse("/panel/login", status_code=302)
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.post("/api/panel/book")
async def panel_create_booking(request: Request, ajax: int = Query(0)):
    """Crear reserva desde el calendario del panel (staff o superadmin)."""
    from api import auth, customers, loyalty
    user = auth.current_user(request)
    if not user:
        if ajax:
            return {"ok": False, "error": "Sesión expirada, vuelve a entrar"}
        return HTMLResponse("<h3>❌ Inicia sesión para crear reservas.</h3>"
                            "<a href='/panel/login'>→ Iniciar sesión</a>", status_code=403)
    form = await request.form()
    # Una o varias canchas (reserva múltiple para fiestas/eventos)
    courts_sel = [c.strip() for c in form.getlist("courts") if c.strip()]
    single_court = (form.get("court") or "").strip()
    courts_sel = courts_sel or ([single_court] if single_court else [])
    multi = len(courts_sel) > 1
    date_str = (form.get("date") or "").strip()
    time_str = (form.get("time") or "").strip()[:5]
    name = (form.get("name") or "").strip()
    phone = "".join(ch for ch in (form.get("phone") or "") if ch.isdigit())
    cobro = form.get("cobro") or "single"
    try:
        duration = int(form.get("duration") or 90)
        players = int(form.get("players") or 4)
    except ValueError:
        duration, players = 90, 4
    back = f"<p><a href='/panel?date={date_str}'>← Volver al calendario</a></p>"
    if not (courts_sel and date_str and time_str and name):
        if ajax:
            return {"ok": False, "error": "Faltan datos (cancha, fecha, hora o nombre)"}
        return HTMLResponse(f"<h3>❌ Faltan datos (cancha, fecha, hora o nombre).</h3>{back}",
                            status_code=400)

    # Reserva LOCAL (sin Playtomic).
    from api import local_availability as la, mirror, settings as st, pricing
    import uuid as _uuid
    from datetime import datetime as _dt, timedelta as _td
    court_sport = {c["name"]: c["sport"] for c in la.courts()}

    offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
    try:
        local_dt = _dt.fromisoformat(f"{date_str}T{time_str}:00")
        utc_dt = local_dt - _td(hours=offset)
        start_iso = utc_dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        if ajax:
            return {"ok": False, "error": "Fecha u hora inválida"}
        return HTMLResponse(f"<h3>❌ Fecha u hora inválida.</h3>{back}", status_code=400)

    cobro_txt = ("PAGO ÚNICO" if cobro == "single"
                 else f"DIVIDIDO entre {players}")
    created, skipped, last_price = [], [], 0.0
    for court in courts_sel:
        sport = court_sport.get(court)
        if sport is None:
            skipped.append(f"{court} (no existe)")
            continue
        if not la.is_slot_free(court, start_iso, duration):
            skipped.append(court)
            continue
        try:
            price = pricing.price_for(court, local_dt, duration)
        except Exception:
            price = st.get_float("precio_respaldo", 0) or float(os.getenv("FALLBACK_PRICE", "300"))
        last_price = price
        notes = f"🖥️ Panel ({user.get('name') or user.get('sub')}) — {cobro_txt}"
        if multi:
            notes = "🎉 Reserva múltiple · " + notes
        match_id = "panel-" + _uuid.uuid4().hex[:16]
        try:
            mirror.record(match_id=match_id, court=court, sport=sport, start_utc=start_iso,
                          duration=duration, name=name, phone=phone, price=price,
                          payment_type=("SINGLE" if cobro == "single" else "SPLIT"),
                          source="panel", notes=notes)
            execute("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                    [utc_dt + _td(minutes=duration), match_id])
            created.append(court)
        except Exception as e:
            logger.error(f"panel book mirror ({court}): {e}")
            skipped.append(court)

    if not created:
        msg = "Esas canchas ya están ocupadas" if skipped else "No se pudo crear"
        if ajax:
            return {"ok": False, "error": msg}
        return HTMLResponse(f"<h3>😕 {msg}.</h3>{back}", status_code=502)

    # Cliente + sello (una vez)
    if phone and len(phone) >= 10:
        try:
            full = phone if len(phone) > 10 else "52" + phone
            customers.touch_booking(full, source="panel")
            if not customers.registered_name(full):
                customers.save_name(full, name.title(), source="panel")
            loyalty.record_booking(full, "panel-multi", start_iso)
        except Exception as e:
            logger.error(f"panel book customer/loyalty: {e}")

    if ajax:
        return {"ok": True, "name": name, "multi": multi,
                "created": len(created), "skipped": len(skipped)}
    det = f"{', '.join(created)} · {date_str} {time_str} · {duration} min"
    extra = f" · {len(skipped)} ocupadas" if skipped else ""
    return HTMLResponse(f"<h3>✅ {len(created)} reserva(s) para <b>{name}</b></h3>"
                        f"<p>{det}{extra}</p>{back}")


BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://matchbot.live")


def _game_info(match_id: str) -> dict | None:
    """Datos del partido desde el espejo local (para la página de invitados)."""
    row = execute("SELECT * FROM bookings_mirror WHERE match_id=%s",
                  [match_id], fetch_one=True)
    return dict(row) if row else None


def _game_page(match_id: str, msg: str = "", ok: bool = True) -> str:
    from api import tournaments, customers
    g = _game_info(match_id)
    if not g:
        return tournaments._pub_page("Partido",
            '<div class="err">No encontré ese partido. Pide el link de nuevo.</div>')
    try:
        from datetime import timedelta as _td
        offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
        local = g["start_utc"] + _td(hours=offset) if g.get("start_utc") else None
        DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
        cuando = (f"{DIAS[local.weekday()]} {local.day} a las "
                  f"{local.strftime('%H:%M')}") if local else ""
    except Exception:
        cuando = ""
    quien = (g.get("customer_name") or "Tu amigo").split("(")[0].strip()
    aviso = f'<div class="{"ok" if ok else "err"}">{tournaments._esc(msg)}</div>' if msg else ""
    guests = execute("SELECT name FROM booking_guests WHERE match_id=%s ORDER BY id",
                     [match_id], fetch_all=True) or []
    lista = "".join(f"<li>{tournaments._esc(x['name'])}</li>" for x in guests)
    cancelado = "CANCEL" in str(g.get("status") or "").upper()
    form = "" if cancelado else f"""
      <div class="card"><h2 style="margin-top:0">📝 Apúntate</h2>
      <form method="post" action="/j/{match_id}">
        <label>Tu nombre<input name="name" required placeholder="Juan Pérez"></label>
        <label>Tu celular (WhatsApp)<input name="phone" required
          pattern="[0-9 ]{{10,13}}" placeholder="8341234567"></label>
        <button class="go" type="submit">¡Voy a jugar! 🎾</button>
      </form></div>"""
    estado = '<div class="err">⚠️ Este partido fue cancelado.</div>' if cancelado else ""
    body = (f"<h2>🎾 ¡{tournaments._esc(quien)} te invitó a jugar!</h2>"
            f"<p><span class='pill'>📅 {cuando}</span> "
            f"<span class='pill'>🏟️ {tournaments._esc(g.get('court') or '')}</span></p>"
            f"{estado}{aviso}{form}"
            f"<h2>Ya se apuntaron</h2><ol>{lista or '<i>Nadie aún — sé el primero</i>'}</ol>"
            f"<p class='hint' style='color:#6b7280;font-size:0.78rem'>Al apuntarte "
            f"entras al club de clientes y acumulas sellos 🎟️ para canchas gratis.</p>")
    return tournaments._pub_page("Te invitaron a jugar", body)


@app.get("/j/{match_id}", response_class=HTMLResponse)
async def game_invite_view(match_id: str):
    """Página pública: invitación a un partido (link que reenvía el que reservó)."""
    return HTMLResponse(_game_page(match_id))


@app.post("/j/{match_id}", response_class=HTMLResponse)
async def game_invite_join(request: Request, match_id: str):
    from api import customers
    g = _game_info(match_id)
    if not g:
        return HTMLResponse(_game_page(match_id), status_code=404)
    form = await request.form()
    name = (form.get("name") or "").strip()
    phone = form.get("phone") or ""
    p10 = "".join(c for c in phone if c.isdigit())[-10:]
    dup = execute("SELECT 1 FROM booking_guests WHERE match_id=%s AND phone10=%s",
                  [match_id, p10], fetch_one=True)
    if dup:
        return HTMLResponse(_game_page(match_id, "Ya estabas apuntado 😉", True))
    okk = customers.add_guest(match_id, name, phone, g.get("phone10") or "")
    if not okk:
        return HTMLResponse(_game_page(match_id,
            "Revisa tu nombre y celular (10 dígitos).", False))
    try:
        await playtomic.add_guest_player(match_id, name, phone)
    except Exception as e:
        logger.error(f"playtomic add guest (web) failed: {e}")
    # Avisar al que reservó
    try:
        from api.promos import send_alert
        phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
        token = os.getenv("WHATSAPP_TOKEN", "")
        bp = g.get("phone10") or ""
        if phone_id and token and len(bp) == 10:
            await send_alert(phone_id, token, "52" + bp,
                f"🎾 *{name}* ya se apuntó a tu partido. ¡Equipo armado!")
    except Exception as e:
        logger.error(f"game join notify: {e}")
    return HTMLResponse(_game_page(match_id,
        f"✅ ¡Listo, {name}! Quedaste apuntado. Nos vemos en la cancha.", True))


@app.get("/torneos", response_class=HTMLResponse)
async def public_tournaments():
    """Página pública: torneos abiertos + crear el tuyo."""
    from api import tournaments
    return HTMLResponse(tournaments.render_public_list())


@app.post("/torneos/crear")
async def public_tournament_create(request: Request):
    from api import tournaments
    form = await request.form()
    name = (form.get("name") or "").strip()
    owner_name = (form.get("owner_name") or "").strip()
    owner_phone = form.get("owner_phone") or ""
    try:
        cuota = float(form.get("cuota") or 0)
        maxp = int(form.get("max_players") or 16)
    except ValueError:
        cuota, maxp = 0, 16
    if len(name) < 3 or len(owner_name) < 3:
        return HTMLResponse("<h3>Faltan datos.</h3><a href='/torneos'>← Volver</a>",
                            status_code=400)
    res = tournaments.create_public(name, form.get("sport") or "padel",
                                    form.get("fmt") or "grupos",
                                    owner_name, owner_phone, maxp, cuota)
    tid, key = res["id"], res["admin_key"]
    pub = f"{BASE_URL}/t/{tid}"
    adm = f"{BASE_URL}/t/{tid}/admin?key={key}"

    # WhatsApp al organizador con sus links + aviso al club
    try:
        from api.promos import send_alert
        phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
        token = os.getenv("WHATSAPP_TOKEN", "")
        p10 = "".join(c for c in owner_phone if c.isdigit())[-10:]
        if phone_id and token and len(p10) == 10:
            await send_alert(phone_id, token, "52" + p10,
                f"🏆 ¡Tu torneo *{name}* está creado!\n\n"
                f"📣 Link para que se inscriban (compártelo):\n{pub}\n\n"
                f"🔑 Tu link de organizador (NO lo compartas):\n{adm}\n\n"
                f"Cuando tengas a todos, entra a tu link de organizador y "
                f"pica *Cerrar inscripciones y sortear*. 🎾")
        from api import settings as st
        await send_alert(phone_id, token, st.get("tel_avisos"),
            f"🏆 Nuevo torneo público creado por {owner_name}: *{name}* "
            f"(cupo {maxp}). {pub}")
    except Exception as e:
        logger.error(f"tournament create notify: {e}")

    return HTMLResponse(tournaments._pub_page("Torneo creado", f"""
      <div class="ok"><b>🎉 ¡Tu torneo "{tournaments._esc(name)}" está creado!</b><br>
      Te mandamos los links por WhatsApp. Guárdalos:</div>
      <h2>📣 Link para inscribirse (compártelo)</h2>
      <div class="linkbox">{pub}</div>
      <h2>🔑 Tu link de organizador (privado)</h2>
      <div class="linkbox">{adm}</div>
      <p><a href="{pub}">Ver mi torneo →</a></p>"""))


@app.get("/t/{tid}", response_class=HTMLResponse)
async def public_tournament_view(tid: int):
    from api import tournaments
    t = tournaments.get(tid)
    if not t or not t.get("is_public"):
        return HTMLResponse("<h3>Torneo no encontrado.</h3>", status_code=404)
    return HTMLResponse(tournaments.render_public_tournament(t))


@app.post("/t/{tid}/inscribir")
async def public_tournament_join(request: Request, tid: int):
    from api import tournaments
    t = tournaments.get(tid)
    if not t or not t.get("is_public"):
        return HTMLResponse("<h3>Torneo no encontrado.</h3>", status_code=404)
    form = await request.form()
    r = tournaments.inscribir(tid, form.get("name") or "", form.get("phone") or "")
    t = tournaments.get(tid)
    if r.get("ok"):
        msg = (f"✅ ¡Inscrito! Eres el lugar {r['pos']} de {r['cupo']}. "
               f"El organizador avisará cuando empiece.")
        # Avisar al organizador cada inscripción
        try:
            from api.promos import send_alert
            phone_id = os.getenv("PHONE_NUMBER_ID_PADEL", "")
            token = os.getenv("WHATSAPP_TOKEN", "")
            op = t.get("owner_phone10") or ""
            if phone_id and token and len(op) == 10:
                await send_alert(phone_id, token, "52" + op,
                    f"🏆 *{t['name']}*: se inscribió "
                    f"{(form.get('name') or '').strip()} "
                    f"({r['pos']}/{r['cupo']}).")
        except Exception as e:
            logger.error(f"inscribir notify: {e}")
    else:
        msg = f"😕 {r.get('error')}"
    return HTMLResponse(tournaments.render_public_tournament(t, msg, r.get("ok", False)))


def _org_ok(t, request) -> bool:
    key = request.query_params.get("key", "")
    return bool(t and t.get("admin_key") and key == t["admin_key"])


@app.get("/t/{tid}/admin", response_class=HTMLResponse)
async def public_tournament_admin(request: Request, tid: int):
    from api import tournaments
    t = tournaments.get(tid)
    if not t:
        return HTMLResponse("<h3>Torneo no encontrado.</h3>", status_code=404)
    if not _org_ok(t, request):
        return HTMLResponse("<h3>🔒 Link de organizador inválido.</h3>", status_code=403)
    key = t["admin_key"]
    if t["status"] == "inscripcion":
        data = t["data"]
        filas = "".join(
            f'<li>{tournaments._esc(i["name"])} '
            f'<form method="post" style="display:inline" '
            f'action="/t/{tid}/quitar?key={key}&i={ix}">'
            f'<button style="border:none;background:none;color:#b02a2a;'
            f'cursor:pointer">✖ quitar</button></form></li>'
            for ix, i in enumerate(data.get("inscritos", [])))
        n = len(data.get("inscritos", []))
        body = f"""
        <h2>🔑 Organizador: {tournaments._esc(t["name"])}</h2>
        <div class="card"><b>📣 Link de inscripción (compártelo):</b>
        <div class="linkbox">{BASE_URL}/t/{tid}</div></div>
        <h2>Inscritos ({n}/{t.get("max_players")})</h2><ol>{filas or "<i>Nadie aún</i>"}</ol>
        <form method="post" action="/t/{tid}/cerrar?key={key}"
          onsubmit="return confirm('¿Cerrar inscripciones y sortear los grupos? Ya no podrán entrar más.')">
          <button class="go" {"disabled" if n < 3 else ""}>⚔️ Cerrar inscripciones y sortear
          {"(mínimo 3)" if n < 3 else ""}</button></form>"""
        return HTMLResponse(tournaments._pub_page("Organizador", body))
    # En juego: panel del organizador con captura (misma vista que el club)
    top = (f'<span class="badge">🔑 Modo organizador</span> '
           f'<a class="back" href="/t/{tid}">ver vista pública</a>')
    return HTMLResponse(tournaments.render_detail(
        t, base=f"/t/{tid}", qs=f"?key={key}", extra_top=top))


@app.post("/t/{tid}/quitar")
async def public_tournament_remove(request: Request, tid: int, i: int = Query(0)):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    t = tournaments.get(tid)
    if not _org_ok(t, request):
        return HTMLResponse("🔒", status_code=403)
    tournaments.quitar_inscrito(tid, i)
    return RedirectResponse(f"/t/{tid}/admin?key={t['admin_key']}", status_code=302)


@app.post("/t/{tid}/cerrar")
async def public_tournament_close(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    t = tournaments.get(tid)
    if not _org_ok(t, request):
        return HTMLResponse("🔒", status_code=403)
    tournaments.cerrar_y_sortear(tid)
    return RedirectResponse(f"/t/{tid}/admin?key={t['admin_key']}", status_code=302)


@app.post("/t/{tid}/score")
async def public_tournament_score(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    t = tournaments.get(tid)
    if not _org_ok(t, request):
        return HTMLResponse("🔒", status_code=403)
    form = await request.form()
    try:
        tournaments.set_score(tid, int(form.get("g")), int(form.get("f")),
                              int(form.get("sa")), int(form.get("sb")))
    except (TypeError, ValueError):
        pass
    return RedirectResponse(f"/t/{tid}/admin?key={t['admin_key']}", status_code=302)


@app.post("/t/{tid}/bracket")
async def public_tournament_bracket(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    t = tournaments.get(tid)
    if not _org_ok(t, request):
        return HTMLResponse("🔒", status_code=403)
    tournaments.gen_bracket(tid)
    return RedirectResponse(f"/t/{tid}/admin?key={t['admin_key']}", status_code=302)


@app.post("/t/{tid}/winner")
async def public_tournament_winner(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    t = tournaments.get(tid)
    if not _org_ok(t, request):
        return HTMLResponse("🔒", status_code=403)
    form = await request.form()
    try:
        tournaments.set_winner(tid, int(form.get("r")), int(form.get("m")),
                               int(form.get("w")))
    except (TypeError, ValueError):
        pass
    return RedirectResponse(f"/t/{tid}/admin?key={t['admin_key']}", status_code=302)


def _panel_user_or_none(request):
    from api import auth
    return auth.current_user(request)


@app.post("/api/panel/torneos")
async def panel_create_tournament(request: Request):
    """Crear torneo/liga desde el panel."""
    from fastapi.responses import RedirectResponse
    from api import tournaments
    if not _panel_user_or_none(request):
        return HTMLResponse("<h3>❌ Inicia sesión.</h3><a href='/panel/login'>→ Entrar</a>",
                            status_code=403)
    form = await request.form()
    players = [ln for ln in (form.get("players") or "").splitlines() if ln.strip()]
    if len(players) < 3 or not (form.get("name") or "").strip():
        return HTMLResponse("<h3>❌ Pon un nombre y al menos 3 participantes.</h3>"
                            "<a href='/panel'>← Volver</a>", status_code=400)
    tid = tournaments.create((form.get("name") or "").strip(),
                             form.get("sport") or "padel",
                             form.get("fmt") or "grupos", players)
    return RedirectResponse(f"/panel/torneo/{tid}", status_code=302)


@app.get("/panel/torneo/{tid}", response_class=HTMLResponse)
async def panel_tournament_detail(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    if not _panel_user_or_none(request):
        return RedirectResponse("/panel/login", status_code=302)
    t = tournaments.get(tid)
    if not t:
        return HTMLResponse("<h3>Torneo no encontrado.</h3><a href='/panel'>← Volver</a>",
                            status_code=404)
    return HTMLResponse(tournaments.render_detail(t))


@app.post("/api/panel/torneos/{tid}/score")
async def panel_tournament_score(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    if not _panel_user_or_none(request):
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    try:
        tournaments.set_score(tid, int(form.get("g")), int(form.get("f")),
                              int(form.get("sa")), int(form.get("sb")))
    except (TypeError, ValueError):
        pass
    return RedirectResponse(f"/panel/torneo/{tid}", status_code=302)


@app.post("/api/panel/torneos/{tid}/bracket")
async def panel_tournament_bracket(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    if not _panel_user_or_none(request):
        return RedirectResponse("/panel/login", status_code=302)
    tournaments.gen_bracket(tid)
    return RedirectResponse(f"/panel/torneo/{tid}", status_code=302)


@app.post("/api/panel/torneos/{tid}/winner")
async def panel_tournament_winner(request: Request, tid: int):
    from fastapi.responses import RedirectResponse
    from api import tournaments
    if not _panel_user_or_none(request):
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    try:
        tournaments.set_winner(tid, int(form.get("r")), int(form.get("m")),
                               int(form.get("w")))
    except (TypeError, ValueError):
        pass
    return RedirectResponse(f"/panel/torneo/{tid}", status_code=302)


@app.post("/api/panel/cancel")
async def panel_cancel_booking(request: Request):
    """Cancelar una reserva desde el panel (clic en el cuadro → Cancelar)."""
    from api import auth, loyalty
    user = auth.current_user(request)
    if not user:
        return {"ok": False, "error": "Sesión expirada, vuelve a entrar"}
    form = await request.form()
    match_id = (form.get("match_id") or "").strip()
    if not match_id:
        return {"ok": False, "error": "Falta la reserva"}
    from api import mirror
    try:
        mirror.mark_cancelled(match_id)
    except Exception as e:
        logger.error(f"panel cancel mirror: {e}")
        return {"ok": False, "error": "No se pudo cancelar"}
    try:
        loyalty.mark_cancelled(match_id)
    except Exception as e:
        logger.error(f"panel cancel loyalty: {e}")
    logger.info(f"Panel: reserva {match_id} cancelada por {user.get('sub')}")
    return {"ok": True}


@app.post("/api/panel/move")
async def panel_move_booking(request: Request):
    """Mover una reserva (drag & drop): crea en el nuevo lugar y cancela la vieja."""
    from api import auth
    user = auth.current_user(request)
    if not user:
        return {"ok": False, "error": "Sesión expirada, vuelve a entrar"}
    form = await request.form()
    match_id = (form.get("match_id") or "").strip()
    court = (form.get("court") or "").strip()
    date_str = (form.get("date") or "").strip()
    time_str = (form.get("time") or "").strip()[:5]
    try:
        duration = int(form.get("duration") or 90)
    except ValueError:
        duration = 90
    if not (match_id and court and date_str and time_str):
        return {"ok": False, "error": "Faltan datos del movimiento"}

    # Mover = actualizar cancha/hora en el espejo local (sin Playtomic).
    from api import local_availability as la
    from datetime import datetime as _dt, timedelta as _td
    row = execute("SELECT * FROM bookings_mirror WHERE match_id=%s", [match_id], fetch_one=True)
    if not row:
        return {"ok": False, "error": "No encontré la reserva original"}
    if "CANCEL" in str(row["status"] or "").upper():
        return {"ok": False, "error": "Esa reserva ya está cancelada"}

    # Validar cancha contra la config local
    if court not in [c["name"] for c in la.courts()]:
        return {"ok": False, "error": f"No encontré la cancha '{court}'"}

    offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
    try:
        local_dt = _dt.fromisoformat(f"{date_str}T{time_str}:00")
        utc_dt = local_dt - _td(hours=offset)
        start_iso = utc_dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return {"ok": False, "error": "Fecha u hora inválida"}

    # ¿Nuevo lugar libre? (ignorando la propia reserva)
    free = True
    end_new = utc_dt + _td(minutes=duration)
    try:
        clash = execute("""
            SELECT 1 FROM bookings_mirror
            WHERE court=%s AND match_id<>%s AND COALESCE(status,'') NOT ILIKE '%%CANCEL%%'
              AND start_utc < %s AND COALESCE(end_utc, start_utc + (duration||' minutes')::interval) > %s
            LIMIT 1
        """, [court, match_id, end_new, utc_dt], fetch_one=True)
        free = clash is None
    except Exception as e:
        logger.error(f"move clash check: {e}")
    if not free:
        return {"ok": False, "error": "Ese horario ya está ocupado"}

    try:
        execute("""UPDATE bookings_mirror
                   SET court=%s, start_utc=%s, end_utc=%s, duration=%s, updated_at=NOW()
                   WHERE match_id=%s""",
                [court, utc_dt, end_new, duration, match_id])
    except Exception as e:
        logger.error(f"move update failed: {e}")
        return {"ok": False, "error": "No se pudo mover"}
    logger.info(f"Panel: reserva {match_id} movida a {court} {start_iso} por {user.get('sub')}")
    return {"ok": True}


@app.post("/api/panel/settings")
async def panel_save_settings(request: Request):
    """Guardar la configuración del club (solo superadmin)."""
    from api import auth, settings as st
    user = auth.current_user(request)
    if not user or user.get("role") != "superadmin":
        return HTMLResponse("<h3>❌ Solo el super admin puede cambiar la configuración.</h3>"
                            "<a href='/panel'>← Volver</a>", status_code=403)
    form = await request.form()
    saved = []
    for key in st.DEFAULTS:
        if key in form:
            st.set_value(key, str(form.get(key) or ""))
            saved.append(key)
    # Checkboxes "Cerrado": si NO vienen en el form = destildado = abrir ese día
    for i in range(7):
        k = f"h_d{i}_cerrado"
        st.set_value(k, "1" if form.get(k) else "")
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/panel/config", status_code=302)


@app.get("/panel/recurrentes", response_class=HTMLResponse)
async def panel_recurrentes_page(request: Request):
    from api import auth, recurring
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    msg = qs.get("msg", "")
    ok = qs.get("ok", "1") == "1"
    return HTMLResponse(recurring.page_html(msg, ok))


@app.post("/api/panel/recurrente")
async def panel_recurrente_create(request: Request):
    from api import auth, recurring
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    courts = form.getlist("courts")
    weekdays = form.getlist("weekdays")
    res = recurring.create_rule(
        name=form.get("name", ""), phone=form.get("phone", ""),
        courts=courts, weekdays=weekdays, time_str=(form.get("time") or "")[:5],
        duration=int(form.get("duration") or 90),
        start_date=form.get("start_date", ""), end_date=form.get("end_date", ""),
        created_by=user.get("name") or user.get("sub") or "",
    )
    if res.get("ok"):
        m = f"✅ Reserva fija creada: {res['created']} reservas generadas"
        if res.get("skipped"):
            m += f" ({res['skipped']} saltadas por horario ocupado)"
        return RedirectResponse(f"/panel/recurrentes?ok=1&msg={m}", status_code=302)
    return RedirectResponse(f"/panel/recurrentes?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.post("/api/panel/recurrente/cancel")
async def panel_recurrente_cancel(request: Request):
    from api import auth, recurring
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    try:
        rid = int(form.get("rule_id") or 0)
    except ValueError:
        rid = 0
    recurring.cancel_rule(rid)
    return RedirectResponse("/panel/recurrentes?ok=1&msg=Serie cancelada", status_code=302)


@app.get("/panel/monederos", response_class=HTMLResponse)
async def panel_monederos_page(request: Request):
    from api import auth, wallet, ui
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    from api import ui as _ui
    if not _ui.can_access(user.get("role"), "monederos"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel", status_code=302)
    page = wallet.page_html(qs.get("msg", ""), qs.get("ok", "1") == "1")
    return HTMLResponse(ui.reskin("monederos", "Monederos", page, subtitle="Saldos, recargas y vencimientos",
                                  is_admin=(user.get("role") == "superadmin"), user=user.get("name") or "Admin", role=user.get("role")))


@app.get("/panel/pos", response_class=HTMLResponse)
async def panel_pos_page(request: Request):
    from api import auth, caja
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    return HTMLResponse(caja.pos_html(qs.get("msg", ""), qs.get("ok", "1") == "1",
                                      is_admin=(user.get("role") == "superadmin"),
                                      user=user.get("name") or "Admin", role=user.get("role")))


@app.get("/api/panel/wallet/saldo")
async def panel_wallet_saldo(request: Request):
    from api import auth, wallet
    user = auth.current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Sesión expirada"}, status_code=403)
    phone = (request.query_params.get("phone") or "").strip()
    try:
        bal = wallet.balance(phone)
        return JSONResponse({"ok": True, "saldo": float(bal)})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.post("/api/panel/pos/vender")
async def panel_pos_vender(request: Request):
    from api import auth, caja
    user = auth.current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Sesión expirada"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos"}, status_code=400)
    forma = (body.get("forma") or "efectivo").strip().lower()
    total = body.get("total")
    vend = user.get("name") or user.get("sub") or "caja"
    # Pago con monedero: descuenta saldo del cliente (no entra efectivo nuevo a la caja)
    if forma == "monedero":
        from api import wallet
        phone = (body.get("phone") or "").strip()
        if not phone:
            return JSONResponse({"ok": False, "error": "Falta el teléfono del cliente"}, status_code=400)
        try:
            bal = wallet.balance(phone)
        except Exception:
            bal = 0
        if bal + 0.01 < float(total or 0):
            return JSONResponse({"ok": False, "error": f"Saldo insuficiente (tiene ${bal:.0f})"}, status_code=400)
        wallet.debit(phone, float(total or 0), concept="Venta en caja (monedero)")
        res = caja.record_sale(total, "monedero", body.get("items", []), source="tienda",
                               ref=wallet._phone10(phone), vendedor=vend)
        if res.get("ok"):
            try:
                res["saldo"] = wallet.balance(phone)
            except Exception:
                pass
        return JSONResponse(res)
    res = caja.record_sale(total, forma, body.get("items", []), source="tienda", vendedor=vend)
    return JSONResponse(res)


@app.get("/panel/productos", response_class=HTMLResponse)
async def panel_productos_page(request: Request):
    from api import auth, caja
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    from api import ui as _ui
    if not _ui.can_access(user.get("role"), "productos"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel", status_code=302)
    return HTMLResponse(caja.productos_html(qs.get("msg", ""), qs.get("ok", "1") == "1",
                                            is_admin=(user.get("role") == "superadmin"),
                                            user=user.get("name") or "Admin", role=user.get("role")))


@app.post("/api/panel/productos/add")
async def panel_productos_add(request: Request):
    from api import auth, caja
    from fastapi.responses import RedirectResponse
    if not auth.current_user(request):
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    caja.add_product(f.get("name", ""), f.get("price", 0), f.get("category", ""))
    return RedirectResponse("/panel/productos?ok=1&msg=Producto guardado", status_code=302)


@app.post("/api/panel/productos/bulk")
async def panel_productos_bulk(request: Request):
    from api import auth, caja
    from fastapi.responses import RedirectResponse
    if not auth.current_user(request):
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    n = caja.bulk_add(f.get("texto", ""))
    return RedirectResponse(f"/panel/productos?ok=1&msg={n} productos importados", status_code=302)


@app.post("/api/panel/productos/borrar")
async def panel_productos_del(request: Request):
    from api import auth, caja
    from fastapi.responses import RedirectResponse
    if not auth.current_user(request):
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    try:
        caja.delete_product(int(f.get("id") or 0))
    except ValueError:
        pass
    return RedirectResponse("/panel/productos?ok=1&msg=Producto quitado", status_code=302)


@app.get("/panel/conteo", response_class=HTMLResponse)
async def panel_conteo_page(request: Request):
    from api import auth, caja
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    from api import ui as _ui
    if not _ui.can_access(user.get("role"), "conteo"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel", status_code=302)
    return HTMLResponse(caja.conteo_html(qs.get("msg", ""), qs.get("ok", "1") == "1",
                                         is_admin=(user.get("role") == "superadmin"),
                                         user=user.get("name") or "Admin", role=user.get("role")))


@app.post("/api/panel/conteo")
async def panel_conteo_save(request: Request):
    from api import auth, caja
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    counts = {}
    for k, v in f.items():
        if k.startswith("c_") and str(v).strip() != "":
            try:
                counts[int(k[2:])] = float(v)
            except ValueError:
                pass
    n = caja.apply_conteo(counts, by=(user.get("name") or user.get("sub") or "panel"))
    return RedirectResponse(f"/panel/conteo?ok=1&msg=Conteo guardado · {n} productos ajustados", status_code=302)


@app.post("/api/panel/productos/stock")
async def panel_productos_stock(request: Request):
    from api import auth, caja
    from fastapi.responses import RedirectResponse
    if not auth.current_user(request):
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    try:
        caja.add_stock(int(f.get("id") or 0), float(f.get("qty") or 0))
    except ValueError:
        pass
    return RedirectResponse("/panel/productos?ok=1&msg=Entrada registrada", status_code=302)


@app.get("/panel/corte", response_class=HTMLResponse)
async def panel_corte_page(request: Request):
    from api import auth, caja
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    corte = None
    if qs.get("corte"):
        try:
            corte = caja.get_corte(int(qs.get("corte")))
        except ValueError:
            corte = None
    is_admin = (user.get("role") == "superadmin")
    return HTMLResponse(caja.corte_html(qs.get("msg", ""), qs.get("ok", "1") == "1", corte,
                                        is_admin=is_admin, user=user.get("name") or "Admin", role=user.get("role")))


@app.post("/api/panel/corte/cerrar")
async def panel_corte_cerrar(request: Request):
    from api import auth, caja
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    res = caja.close_corte(by=(user.get("name") or user.get("sub") or "caja"),
                           contado=f.get("contado"), notas=f.get("notas", ""))
    if res.get("ok"):
        return RedirectResponse(f"/panel/corte?corte={res['corte_id']}&ok=1&msg=Corte cerrado", status_code=302)
    return RedirectResponse(f"/panel/corte?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.get("/panel/corte/export")
async def panel_corte_export(request: Request):
    from api import auth, caja
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    import csv, io
    from fastapi.responses import StreamingResponse
    tot = caja.corte_totals()
    fp = tot.get("by_forma", {})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Corte de caja — Club de Pádel Victoria"])
    w.writerow(["Total vendido", tot.get("total", 0)])
    w.writerow(["Movimientos", tot.get("n", 0)])
    w.writerow([])
    w.writerow(["Forma de pago", "Monto"])
    for k, v in caja.FORMAS:
        w.writerow([v, float(fp.get(k, 0) or 0)])
    w.writerow([caja.MONEDERO_LBL, float(fp.get(caja.MONEDERO, 0) or 0)])
    w.writerow([])
    w.writerow(["Historial de cortes"])
    w.writerow(["Fecha", "Cajero", "# Ventas", "Total", "Efectivo esperado", "Real", "Diferencia"])
    for c in caja.list_cortes(50):
        fecha = c.get("closed_at")
        w.writerow([fecha.strftime("%Y-%m-%d %H:%M") if fecha else "",
                    c.get("closed_by", ""), c.get("n_ventas", 0), float(c.get("total") or 0),
                    float(c.get("efectivo_esperado") or 0), float(c.get("efectivo_contado") or 0),
                    float(c.get("diferencia") or 0)])
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=corte_caja.csv"})


@app.get("/panel/caja", response_class=HTMLResponse)
async def panel_caja_page(request: Request):
    from api import auth, pos
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    return HTMLResponse(pos.page_html(qs.get("msg", ""), qs.get("ok", "1") == "1"))


@app.post("/api/panel/cobrar")
async def panel_cobrar(request: Request):
    from api import auth, pos
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    res = await pos.mark_paid(f.get("match_id", ""), f.get("forma", "efectivo"),
                              f.get("monto"), by=(user.get("name") or user.get("sub") or "panel"))
    if res.get("ok"):
        p = res.get("pos", {})
        m = "Cobrada ✓"
        if p.get("ok"):
            m += " y enviada al POS"
        elif p.get("skipped"):
            m += " (POS sin configurar)"
        elif p.get("error"):
            m += f" (POS: {p['error']})"
        return RedirectResponse(f"/panel/caja?ok=1&msg={m}", status_code=302)
    return RedirectResponse(f"/panel/caja?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.get("/panel/cobrar/{match_id}", response_class=HTMLResponse)
async def panel_cobrar_reserva(match_id: str, request: Request):
    from api import auth, pos
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    return HTMLResponse(pos.cobrar_html(match_id, qs.get("msg", ""), qs.get("ok", "1") == "1"))


@app.post("/api/panel/cobrar/participante")
async def panel_cobrar_participante(request: Request):
    from api import auth, pos
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    mid = f.get("match_id", "")
    res = await pos.cobrar_participante(mid, f.get("participante", ""), f.get("monto"),
                                        f.get("forma", "efectivo"),
                                        by=(user.get("name") or user.get("sub") or "panel"))
    if res.get("ok"):
        return RedirectResponse(f"/panel/cobrar/{mid}?ok=1&msg=Cobrado ✓", status_code=302)
    return RedirectResponse(f"/panel/cobrar/{mid}?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.post("/api/panel/cobrar/todo")
async def panel_cobrar_todo(request: Request):
    from api import auth, pos
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    mid = f.get("match_id", "")
    res = await pos.cobrar_todo(mid, f.get("forma", "efectivo"),
                                by=(user.get("name") or user.get("sub") or "panel"))
    if res.get("ok"):
        return RedirectResponse(f"/panel/cobrar/{mid}?ok=1&msg=Cobrado todo ✓", status_code=302)
    return RedirectResponse(f"/panel/cobrar/{mid}?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.get("/api/panel/cobro-estado/{match_id}")
async def panel_cobro_estado(match_id: str, request: Request):
    from api import auth, pos
    user = auth.current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Sesión expirada"}, status_code=403)
    data = pos.cobro_estado_json(match_id)
    if not data:
        return JSONResponse({"ok": False, "error": "Reserva no encontrada"}, status_code=404)
    return JSONResponse(data)


@app.post("/api/panel/cobrar/multi")
async def panel_cobrar_multi(request: Request):
    from api import auth, pos
    user = auth.current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Sesión expirada"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Datos inválidos"}, status_code=400)
    res = await pos.cobrar_multi(body.get("match_id", ""), body.get("lines", []),
                                 by=(user.get("name") or user.get("sub") or "panel"))
    return JSONResponse(res)


@app.get("/panel/salon", response_class=HTMLResponse)
async def panel_salon_page(request: Request):
    from api import auth, salon, ui
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    from api import ui as _ui
    if not _ui.can_access(user.get("role"), "salon"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel", status_code=302)
    page = salon.panel_html(qs.get("msg", ""), qs.get("ok", "1") == "1")
    return HTMLResponse(ui.reskin("salon", "Salón / clases", page, subtitle="Profesores, alumnos y cobros",
                                  is_admin=(user.get("role") == "superadmin"), user=user.get("name") or "Admin", role=user.get("role")))


@app.post("/api/panel/salon/maestro")
async def panel_salon_maestro(request: Request):
    from api import auth, salon
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    res = salon.add_teacher(f.get("name", ""), f.get("phone", ""), f.get("rate", 0))
    m = "Profesor guardado" if res.get("ok") else res.get("error", "Error")
    return RedirectResponse(f"/panel/salon?ok={1 if res.get('ok') else 0}&msg={m}", status_code=302)


@app.post("/api/panel/salon/pago")
async def panel_salon_pago(request: Request):
    from api import auth, salon
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    res = salon.add_payment(f.get("alumno", ""), f.get("amount", 0), f.get("prof", ""),
                            f.get("note", ""), created_by=(user.get("name") or user.get("sub") or "panel"))
    m = "Pago registrado" if res.get("ok") else res.get("error", "Error")
    return RedirectResponse(f"/panel/salon?ok={1 if res.get('ok') else 0}&msg={m}", status_code=302)


# ─── Página pública del alumno (link del profesor) ───
@app.get("/clase/{slug}", response_class=HTMLResponse)
async def clase_page(slug: str, request: Request):
    from api import salon
    qs = request.query_params
    return HTMLResponse(salon.student_html(slug, qs.get("msg", ""), qs.get("ok", "1") == "1"))


@app.post("/clase/{slug}/reservar")
async def clase_reservar(slug: str, request: Request):
    from api import salon
    from fastapi.responses import RedirectResponse
    f = await request.form()
    name = f.get("name", "")
    phone = f.get("phone", "")
    fechas = f.getlist("fecha")
    horas = f.getlist("hora")
    ok_n, total_charge, errs = 0, 0.0, []
    for i, fe in enumerate(fechas):
        ho = (horas[i] if i < len(horas) else "")[:5]
        if not (fe and ho):
            continue
        res = salon.book_class(slug, name, phone, f"{fe}T{ho}:00", hours=1)
        if res.get("ok"):
            ok_n += 1
            total_charge += res.get("charge", 0)
        else:
            errs.append(res.get("error", ""))
    if ok_n:
        m = f"¡{ok_n} clase(s) reservada(s)! Cargo total ${total_charge:.0f}"
        if errs:
            m += f" ({len(errs)} no se pudo: {errs[0]})"
        return RedirectResponse(f"/clase/{slug}?ok=1&msg={m}", status_code=302)
    return RedirectResponse(f"/clase/{slug}?ok=0&msg={(errs[0] if errs else 'No se pudo reservar')}",
                            status_code=302)


@app.get("/profe/{slug}", response_class=HTMLResponse)
async def profe_page(slug: str, request: Request, k: str = Query("")):
    from api import salon
    qs = request.query_params
    return HTMLResponse(salon.profe_html(slug, k, qs.get("msg", ""), qs.get("ok", "1") == "1"))


@app.post("/profe/{slug}/pago")
async def profe_pago(slug: str, request: Request, k: str = Query("")):
    from api import salon
    from fastapi.responses import RedirectResponse
    prof = salon.teacher_by_slug(slug)
    row = execute("SELECT pkey, phone10 FROM salon_teachers WHERE slug=%s",
                  [(slug or '').strip().lower()], fetch_one=True)
    if not row or (row.get("pkey") or "") != k:
        return HTMLResponse("<h3>Acceso no válido</h3>", status_code=403)
    f = await request.form()
    res = salon.add_payment(f.get("alumno", ""), f.get("amount", 0), row["phone10"],
                            note="cobro del profe", created_by="profe")
    m = "Pago registrado" if res.get("ok") else res.get("error", "Error")
    return RedirectResponse(f"/profe/{slug}?k={k}&ok={1 if res.get('ok') else 0}&msg={m}", status_code=302)


@app.post("/api/panel/salon/pago-club")
async def panel_salon_pago_club(request: Request):
    from api import auth, salon
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    f = await request.form()
    res = salon.add_club_payment(f.get("prof", ""), f.get("amount", 0),
                                 created_by=(user.get("name") or user.get("sub") or "panel"))
    m = "Pago del profe al club registrado" if res.get("ok") else res.get("error", "Error")
    return RedirectResponse(f"/panel/salon?ok={1 if res.get('ok') else 0}&msg={m}", status_code=302)


@app.get("/clase/{slug}/mis")
async def clase_mis(slug: str, phone: str = Query(...)):
    from api import salon
    prof = salon.teacher_by_slug(slug)
    p10 = prof["phone10"] if prof else None
    ac = salon.alumno_account(phone, p10)
    cls = salon.alumno_classes(phone)
    DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
    lista = [{"cuando": (f"{DIAS[c['local'].weekday()]} {c['local'].day} · {c['local'].strftime('%H:%M')}" if c['local'] else ""),
              "charge": c["charge"]} for c in cls]
    return JSONResponse({**ac, "lista": lista})


@app.get("/panel/usuarios", response_class=HTMLResponse)
async def panel_usuarios_page(request: Request):
    from api import auth, panel
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    if user.get("role") != "superadmin":
        return HTMLResponse("<h3>❌ Solo el super admin.</h3><a href='/panel'>← Volver</a>",
                            status_code=403)
    qs = request.query_params
    from api import ui
    page = panel.usuarios_page_html(qs.get("msg", ""), qs.get("ok", "1") == "1")
    return HTMLResponse(ui.reskin("usuarios", "Usuarios", page, subtitle="Altas, roles y accesos del panel",
                                  is_admin=True, user=user.get("name") or "Admin", role=user.get("role")))


@app.get("/panel/config", response_class=HTMLResponse)
async def panel_config_page(request: Request):
    from api import auth, panel
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    if user.get("role") != "superadmin":
        return HTMLResponse("<h3>❌ Solo el super admin.</h3><a href='/panel'>← Volver</a>",
                            status_code=403)
    from api import ui
    return HTMLResponse(ui.reskin("config", "Configuración", panel.config_page_html(),
                                  subtitle="Horarios, canchas, paquetes y POS",
                                  is_admin=True, user=user.get("name") or "Admin", role=user.get("role")))


@app.get("/panel/precios", response_class=HTMLResponse)
async def panel_precios_page(request: Request):
    from api import auth, pricing, ui
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    from api import ui as _ui
    if not _ui.can_access(user.get("role"), "precios"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel", status_code=302)
    page = pricing.page_html(qs.get("msg", ""), qs.get("ok", "1") == "1")
    return HTMLResponse(ui.reskin("precios", "Precios", page, subtitle="Precios por día, hora y promociones",
                                  is_admin=(user.get("role") == "superadmin"), user=user.get("name") or "Admin", role=user.get("role")))


@app.post("/api/panel/precio")
async def panel_precio_add(request: Request):
    from api import auth, pricing
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    modo = form.get("modo", "fijo")
    res = pricing.add(
        name=form.get("name", ""), courts=form.getlist("courts"),
        weekdays=form.getlist("weekdays"), time_start=form.get("time_start", ""),
        time_end=form.get("time_end", ""), price=form.get("price", ""),
        date_start=form.get("date_start", ""), date_end=form.get("date_end", ""),
        pct_off=(form.get("pct_off", "") if modo == "desc" else None))
    if res.get("ok"):
        return RedirectResponse("/panel/precios?ok=1&msg=Precio guardado", status_code=302)
    return RedirectResponse(f"/panel/precios?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.post("/api/panel/precio/borrar")
async def panel_precio_del(request: Request):
    from api import auth, pricing
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    try:
        pricing.delete(int(form.get("id") or 0))
    except ValueError:
        pass
    return RedirectResponse("/panel/precios?ok=1&msg=Regla quitada", status_code=302)


@app.get("/panel/festivos", response_class=HTMLResponse)
async def panel_festivos_page(request: Request):
    from api import auth, holidays, ui
    user = auth.current_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel/login", status_code=302)
    qs = request.query_params
    from api import ui as _ui
    if not _ui.can_access(user.get("role"), "festivos"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/panel", status_code=302)
    page = holidays.page_html(qs.get("msg", ""), qs.get("ok", "1") == "1")
    return HTMLResponse(ui.reskin("festivos", "Festivos", page, subtitle="Días de cierre del club",
                                  is_admin=(user.get("role") == "superadmin"), user=user.get("name") or "Admin", role=user.get("role")))


@app.post("/api/panel/festivo")
async def panel_festivo_add(request: Request):
    from api import auth, holidays
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    res = holidays.add(form.get("name", ""), form.get("start_date", ""),
                       form.get("end_date", ""), annual=bool(form.get("annual")))
    if res.get("ok"):
        return RedirectResponse("/panel/festivos?ok=1&msg=Fecha cerrada", status_code=302)
    return RedirectResponse(f"/panel/festivos?ok=0&msg={res.get('error','Error')}", status_code=302)


@app.post("/api/panel/festivo/borrar")
async def panel_festivo_del(request: Request):
    from api import auth, holidays
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user:
        return RedirectResponse("/panel/login", status_code=302)
    form = await request.form()
    try:
        holidays.delete(int(form.get("id") or 0))
    except ValueError:
        pass
    return RedirectResponse("/panel/festivos?ok=1&msg=Día quitado", status_code=302)


@app.get("/api/debug/apunto")
async def debug_apunto(request: Request, code: str = Query(""),
                       phone: str = Query("")):
    """Diagnóstico del flujo 'me apunto' paso a paso (X-Voice-Key)."""
    from api import voice, customers
    import traceback
    qkey = request.query_params.get("key", "")
    if not (voice._auth_ok(request)
            or (qkey and qkey == os.getenv("VOICE_API_KEY", ""))):
        raise HTTPException(403, "X-Voice-Key invalida")
    out = {}
    try:
        row = execute(
            "SELECT match_id, phone10, customer_name, court, start_utc, status "
            "FROM bookings_mirror WHERE match_id LIKE %s "
            "ORDER BY created_at DESC LIMIT 1", [code + "%"], fetch_one=True)
        out["paso1_mirror"] = dict(row) if row else "NO ENCONTRADO"
        if row:
            out["paso1_tipos"] = {k: type(v).__name__ for k, v in dict(row).items()}
    except Exception:
        out["paso1_mirror_ERROR"] = traceback.format_exc()[-800:]
        return out
    try:
        p10 = customers.phone10(phone or "5218118001161")
        out["paso2_phone10"] = p10
        ya = execute("SELECT 1 FROM booking_guests WHERE match_id=%s AND phone10=%s",
                     [row["match_id"] if row else "", p10], fetch_one=True)
        out["paso3_ya_apuntado"] = bool(ya)
    except Exception:
        out["paso3_ERROR"] = traceback.format_exc()[-800:]
        return out
    try:
        out["paso4_registered"] = customers.registered_name(phone or "5218118001161")
    except Exception:
        out["paso4_ERROR"] = traceback.format_exc()[-800:]
    try:
        from datetime import timedelta as _td
        if row and row.get("start_utc"):
            loc = row["start_utc"] + _td(hours=int(os.getenv("CLUB_UTC_OFFSET", "-6")))
            out["paso5_cuando"] = loc.strftime("%a %d %H:%M")
    except Exception:
        out["paso5_ERROR"] = traceback.format_exc()[-800:]
    return out


@app.get("/api/mirror/status")
async def mirror_status():
    """Estado del espejo local de reservas."""
    row = execute("SELECT COUNT(*) AS n, MAX(updated_at) AS last FROM bookings_mirror",
                  fetch_one=True) or {}
    by_src = execute("SELECT source, COUNT(*) AS n FROM bookings_mirror GROUP BY source",
                     fetch_all=True) or []
    # Cobertura de lo sincronizado desde Playtomic
    pt = execute("""SELECT MIN(start_utc) AS primero, MAX(start_utc) AS ultimo,
                           MAX(updated_at) AS ultima_sync
                    FROM bookings_mirror WHERE source='playtomic-sync'""",
                 fetch_one=True) or {}
    return {"total": int(row.get("n") or 0),
            "ultima_actualizacion": str(row.get("last") or ""),
            "por_fuente": {r["source"]: int(r["n"]) for r in by_src},
            "playtomic_cobertura": {
                "primera_reserva": str(pt.get("primero") or ""),
                "ultima_reserva": str(pt.get("ultimo") or ""),
                "ultima_sincronizacion": str(pt.get("ultima_sync") or ""),
            }}


@app.get("/api/torneos/sheet-status")
async def torneos_sheet_status():
    """Estado de la sincronización de la hoja de torneos."""
    from api import torneos_sync
    return torneos_sync.status()


@app.post("/api/torneos/sync-sheet")
async def torneos_sync_now(request: Request):
    """Forzar la lectura de la hoja de torneos (X-Voice-Key o superadmin)."""
    from api import auth, voice, torneos_sync
    user = auth.current_user(request)
    if not (user and user.get("role") == "superadmin") and not voice._auth_ok(request):
        raise HTTPException(403, "No autorizado")
    return await torneos_sync.sync()


@app.post("/api/mirror/sync")
async def mirror_sync_now(request: Request):
    """Forzar sincronización del espejo (X-Voice-Key)."""
    from api import voice, mirror
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida")
    return await mirror.sync(playtomic)


@app.post("/api/panel/reset-admin")
async def panel_reset_admin(request: Request):
    """Rescate: recrea el superadmin 'alejandro'. Requiere X-Voice-Key.
    Password = env SUPERADMIN_PASSWORD (o VOICE_API_KEY si no está)."""
    from api import auth, voice
    if not voice._auth_ok(request):
        raise HTTPException(403, "X-Voice-Key invalida")
    pwd = os.getenv("SUPERADMIN_PASSWORD", "") or os.getenv("VOICE_API_KEY", "")
    if not pwd:
        return {"ok": False, "error": "Sin SUPERADMIN_PASSWORD ni VOICE_API_KEY"}
    try:
        auth.ensure_table()
        auth.create_user("alejandro", pwd, "Alejandro", "superadmin")
        row = execute("SELECT COUNT(*) AS n FROM panel_users", fetch_one=True)
        return {"ok": True, "users": int(row["n"]) if row else 0,
                "msg": "Superadmin 'alejandro' recreado con la password de SUPERADMIN_PASSWORD (o la voice key)"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


@app.get("/panel/playtomic", response_class=HTMLResponse)
async def panel_playtomic_page(request: Request):
    """Página (solo superadmin) para pegar el refresh token de Playtomic."""
    from api import auth, playtomic_auth_store as store
    user = auth.current_user(request)
    if not user or user.get("role") != "superadmin":
        return HTMLResponse("<h3>❌ Solo el super admin.</h3><a href='/panel'>← Volver</a>",
                            status_code=403)
    toks = store.get_tokens()
    estado = "⚠️ Sin token guardado todavía."
    if toks.get("refresh_token"):
        upd = toks.get("updated_at")
        estado = f"✅ Hay un token guardado (actualizado: {upd})."
    snippet = (
        "copy((()=>{try{const p=JSON.parse(localStorage.getItem('playtomic:auth'));"
        "const rt=p.refreshToken&&p.refreshToken.value;"
        "const at=Object.values(p.accessTokens.customer||{})[0];"
        "return JSON.stringify({refresh_token:rt,access_token:at&&at.value});}"
        "catch(e){return 'ERROR: abre primero manager.playtomic.io y vuelve a intentar';}})())"
    )
    html = f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Conectar Playtomic — MatchBot</title>
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:720px;margin:0 auto;padding:20px;color:#1c2b2b;background:#f6f8f8}}
h2{{color:#0b6b5f}} .card{{background:#fff;border:1px solid #dde;border-radius:12px;padding:18px;margin:14px 0}}
code,pre{{background:#0b1f1d;color:#9fe;padding:10px;border-radius:8px;display:block;white-space:pre-wrap;word-break:break-all;font-size:12px}}
textarea{{width:100%;min-height:90px;font-size:16px;border:1px solid #cdd;border-radius:8px;padding:10px;box-sizing:border-box}}
button{{background:#0b6b5f;color:#fff;border:0;border-radius:10px;padding:12px 18px;font-size:16px;font-weight:600;cursor:pointer}}
.est{{font-size:15px;padding:10px;border-radius:8px;background:#eef6f4}}
ol li{{margin:8px 0;line-height:1.4}}
a{{color:#0b6b5f}}
</style></head><body>
<h2>🎾 Conectar el bot con Playtomic</h2>
<div class="est">{estado}</div>
<div class="card">
<b>Por qué:</b> Playtomic agregó una verificación anti-robot en su inicio de sesión,
así que el bot ya no puede entrar con contraseña. En vez de eso usa un "token" que
tú tomas una sola vez de tu sesión de Playtomic. Dura ~2 meses y se renueva solo.
</div>
<div class="card">
<b>Paso 1.</b> Abre <a href="https://manager.playtomic.io" target="_blank">manager.playtomic.io</a>
en otra pestaña y asegúrate de haber iniciado sesión.<br><br>
<b>Paso 2.</b> En ESA pestaña abre la consola (clic derecho → Inspeccionar → pestaña "Console"),
pega esto y presiona Enter. Copia el token a tu portapapeles automáticamente:
<pre>{snippet}</pre>
<b>Paso 3.</b> Regresa aquí, pega (Cmd+V) en el recuadro y guarda:
<form method="post" action="/api/panel/playtomic-token">
<textarea name="payload" placeholder='Pega aquí lo que copiaste (empieza con {{"refresh_token":...)'></textarea>
<br><br><button type="submit">Guardar y probar conexión</button>
</form>
</div>
<p><a href="/panel">← Volver al panel</a></p>
</body></html>"""
    return HTMLResponse(html)


@app.post("/api/panel/playtomic-token")
async def panel_playtomic_token(request: Request):
    """Guarda el refresh token y prueba la conexión al instante.
    Autoriza por login de superadmin (formulario) O por X-Voice-Key /
    campo 'key' (para captura programática desde el navegador). El token
    NUNCA pasa por el chat."""
    from api import auth, voice, playtomic_auth_store as store
    import json as _json

    # ── Autorización ──
    user = auth.current_user(request)
    is_super = bool(user and user.get("role") == "superadmin")

    # Leer cuerpo. Aceptamos 3 formas: JSON, formulario (campo payload), o
    # cuerpo crudo text/plain con un JSON dentro (captura cross-origin opaca).
    rt = at = None
    body_key = ""
    ctype = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in ctype or "multipart/form-data" in ctype:
        form = await request.form()
        body_key = (form.get("key") or "").strip()
        raw = (form.get("payload") or "").strip()
        try:
            obj = _json.loads(raw)
            rt = (obj.get("refresh_token") or "").strip() or None
            at = (obj.get("access_token") or "").strip() or None
        except Exception:
            if raw and "." in raw and " " not in raw:
                rt = raw
    else:
        # JSON o text/plain con JSON crudo
        try:
            raw_bytes = await request.body()
            obj = _json.loads(raw_bytes.decode("utf-8", "ignore"))
            rt = (obj.get("refresh_token") or "").strip() or None
            at = (obj.get("access_token") or "").strip() or None
            body_key = (obj.get("key") or "").strip()
        except Exception:
            pass

    voice_key = os.getenv("VOICE_API_KEY", "")
    key_ok = bool(voice_key) and (
        request.headers.get("X-Voice-Key", "") == voice_key or body_key == voice_key
    )
    if not (is_super or key_ok):
        return JSONResponse({"ok": False, "error": "no autorizado"}, status_code=403)

    if not rt:
        return HTMLResponse("<h3>❌ No encontré el token. Vuelve a copiar con el Paso 2.</h3>"
                            "<a href='/panel/playtomic'>← Reintentar</a>", status_code=400)
    _who = (user or {}).get("username") or "voice-key"
    store.save_tokens(refresh_token=rt, access_token=at, note=f"seed {_who}")
    # Probar de inmediato
    playtomic.token = None
    playtomic.tenant_token = None
    ok = await playtomic.login_via_refresh()
    if ok:
        claims = getattr(playtomic, "_tenant_token_claims", {})
        roles = claims.get("roles", [])
        return HTMLResponse(
            "<h3>✅ ¡Conectado! El bot ya puede usar Playtomic otra vez.</h3>"
            f"<p>Permisos del token: {', '.join(roles) or 'básicos'}</p>"
            "<p>Ya puedes reservar por WhatsApp y el panel. El espejo se sincroniza solo.</p>"
            "<a href='/panel'>← Volver al panel</a>")
    return HTMLResponse(
        "<h3>⚠️ Guardé el token pero la conexión de prueba falló.</h3>"
        "<p>Puede que el token ya estuviera vencido. Vuelve a hacer el Paso 2 "
        "(recién sacado de Playtomic) y pégalo de nuevo.</p>"
        "<a href='/panel/playtomic'>← Reintentar</a>", status_code=502)


@app.post("/api/panel/users")
async def panel_create_user(request: Request):
    """Crear/editar usuario del panel (solo superadmin).
    ?off=usuario desactiva · ?on=usuario reactiva."""
    from api import auth
    from fastapi.responses import RedirectResponse
    user = auth.current_user(request)
    if not user or user.get("role") != "superadmin":
        return HTMLResponse("<h3>❌ Solo el super admin puede administrar usuarios.</h3>"
                            "<a href='/panel'>← Volver</a>", status_code=403)
    off = request.query_params.get("off", "")
    on = request.query_params.get("on", "")
    if off:
        auth.set_active(off, False)
        return RedirectResponse("/panel/usuarios?ok=1&msg=Usuario desactivado", status_code=302)
    if on:
        auth.set_active(on, True)
        return RedirectResponse("/panel/usuarios?ok=1&msg=Usuario activado", status_code=302)
    form = await request.form()
    username = (form.get("username") or "").strip().lower()
    password = form.get("password") or ""
    name = (form.get("name") or "").strip()
    role = form.get("role") or "staff"
    if not username or not name:
        return RedirectResponse("/panel/usuarios?ok=0&msg=Falta usuario o nombre", status_code=302)
    exists = auth.user_exists(username)
    if exists:
        # Editar: la contraseña es opcional (vacía = no cambiar)
        if password and len(password) < 6:
            return RedirectResponse("/panel/usuarios?ok=0&msg=La contraseña debe tener 6+ caracteres",
                                    status_code=302)
        auth.update_user(username, name=name, role=role, password=(password or None))
        return RedirectResponse(f"/panel/usuarios?ok=1&msg=Usuario '{username}' actualizado",
                                status_code=302)
    # Nuevo: contraseña requerida
    if len(password) < 6:
        return RedirectResponse("/panel/usuarios?ok=0&msg=Contraseña de mínimo 6 caracteres",
                                status_code=302)
    auth.create_user(username, password, name, role)
    return RedirectResponse(f"/panel/usuarios?ok=1&msg=Usuario '{username}' creado", status_code=302)


@app.get("/reservas", response_class=HTMLResponse)
async def reservas_dashboard():
    """Dashboard de reservas: hoy y próximos días, desde Playtomic."""
    from datetime import timedelta as _td
    offset = int(os.getenv("CLUB_UTC_OFFSET", "-6"))
    now_local = datetime.utcnow() + _td(hours=offset)
    today_local = now_local.date()

    matches = await playtomic.list_matches()

    DAYS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    MONTHS = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

    # Parse + filter: from today (local) onwards, not cancelled
    upcoming = []
    for m in matches:
        try:
            start_utc = datetime.fromisoformat(str(m.get("start_date", ""))[:19])
        except ValueError:
            continue
        start_local = start_utc + _td(hours=offset)
        if start_local.date() < today_local:
            continue
        status = str(m.get("status", "")).upper()
        if "CANCEL" in status:
            continue
        players = []
        is_bot = False
        for t in m.get("teams", []):
            for p in t.get("players", []):
                nm = p.get("name") or ""
                if nm:
                    players.append(nm)
                mid = str(p.get("merchant_player_id") or "")
                # Bot bookings: guest id + phone digits in the name
                if mid.startswith("guest:") and "(" in nm and ")" in nm:
                    is_bot = True
        upcoming.append({
            "local": start_local,
            "court": m.get("resource_name", "?"),
            "players": ", ".join(players) or "—",
            "status": status,
            "bot": is_bot,
            "sport": m.get("sport_id", ""),
        })

    upcoming.sort(key=lambda x: x["local"])

    n_today = sum(1 for u in upcoming if u["local"].date() == today_local)
    n_tomorrow = sum(1 for u in upcoming if u["local"].date() == today_local + _td(days=1))
    n_week = sum(1 for u in upcoming if u["local"].date() <= today_local + _td(days=7))
    n_bot = sum(1 for u in upcoming if u["bot"])
    pct_bot = round(100 * n_bot / len(upcoming)) if upcoming else 0

    # Group by day
    groups = {}
    for u in upcoming:
        groups.setdefault(u["local"].date(), []).append(u)

    rows_html = ""
    for day in sorted(groups.keys()):
        if day == today_local:
            day_label = f"HOY · {DAYS[day.weekday()]} {day.day} {MONTHS[day.month]}"
        elif day == today_local + _td(days=1):
            day_label = f"MAÑANA · {DAYS[day.weekday()]} {day.day} {MONTHS[day.month]}"
        else:
            day_label = f"{DAYS[day.weekday()]} {day.day} {MONTHS[day.month]}"
        rows_html += f'<tr><td colspan="4" class="day-header">{day_label} <span class="day-count">({len(groups[day])} reservas)</span></td></tr>'
        for u in groups[day]:
            hora = u["local"].strftime("%I:%M %p").lstrip("0")
            badge = '<span class="badge bot">🤖 Bot</span>' if u["bot"] else '<span class="badge club">🏢 Club</span>'
            sport_icon = "⚽" if "FOOT" in u["sport"] else "🎾"
            rows_html += (
                f'<tr><td class="hora">{hora}</td>'
                f'<td>{sport_icon} {u["court"]}</td>'
                f'<td class="players">{u["players"]}</td>'
                f'<td>{badge}</td></tr>'
            )

    if not rows_html:
        rows_html = '<tr><td colspan="4" style="text-align:center;padding:2rem;color:#6b7280;">No hay reservas próximas</td></tr>'

    html = f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Reservas — MatchBot</title>
<style>
* {{ margin:0; padding:0; box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:#0f172a; color:#e2e8f0; padding:1.5rem; }}
h1 {{ font-size:1.3rem; margin-bottom:0.25rem; }}
.sub {{ color:#64748b; font-size:0.8rem; margin-bottom:1.5rem; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:0.75rem; margin-bottom:1.5rem; }}
.card {{ background:#1e293b; border:1px solid #334155; border-radius:12px; padding:1rem; }}
.card .num {{ font-size:1.8rem; font-weight:800; color:#10b981; }}
.card .lbl {{ font-size:0.7rem; color:#94a3b8; text-transform:uppercase; letter-spacing:0.05em; margin-top:0.25rem; }}
table {{ width:100%; border-collapse:collapse; background:#1e293b; border-radius:12px; overflow:hidden; }}
td {{ padding:0.6rem 0.9rem; font-size:0.85rem; border-bottom:1px solid #27354a; }}
.day-header {{ background:#0c4a37; color:#6ee7b7; font-weight:800; font-size:0.78rem; letter-spacing:0.04em; }}
.day-count {{ color:#94a3b8; font-weight:400; }}
.hora {{ font-weight:700; color:#f59e0b; white-space:nowrap; }}
.players {{ color:#cbd5e1; }}
.badge {{ font-size:0.68rem; font-weight:700; padding:2px 8px; border-radius:6px; }}
.badge.bot {{ background:#064e3b; color:#6ee7b7; }}
.badge.club {{ background:#1e3a8a; color:#93c5fd; }}
.links {{ margin-top:1.25rem; font-size:0.8rem; }}
.links a {{ color:#10b981; text-decoration:none; margin-right:1rem; }}
</style></head><body>
<h1>📅 Reservas — Club de Padel Victoria</h1>
<div class="sub">Actualizado: {now_local.strftime("%d/%m/%Y %I:%M %p").lstrip("0")} (hora local) · Recarga la página para actualizar</div>
<div class="cards">
  <div class="card"><div class="num">{n_today}</div><div class="lbl">Hoy</div></div>
  <div class="card"><div class="num">{n_tomorrow}</div><div class="lbl">Mañana</div></div>
  <div class="card"><div class="num">{n_week}</div><div class="lbl">Próximos 7 días</div></div>
  <div class="card"><div class="num">{pct_bot}%</div><div class="lbl">Hechas por el bot</div></div>
</div>
<table>{rows_html}</table>
<div class="links"><a href="/stats">📊 Uso del bot</a><a href="/reservas">🔄 Actualizar</a></div>
</body></html>"""
    return HTMLResponse(html)


@app.get("/stats", response_class=HTMLResponse)
async def bot_stats():
    """Bot usage dashboard — visual stats page."""
    # Total unique users
    total_users = execute(
        "SELECT COUNT(DISTINCT wa_phone) AS cnt FROM wa_booking_state",
        fetch_one=True,
    )
    # Active last 7 days
    active_7d = execute(
        "SELECT COUNT(DISTINCT wa_phone) AS cnt FROM wa_booking_state WHERE updated_at >= NOW() - INTERVAL '7 days'",
        fetch_one=True,
    )
    # Active today
    active_today = execute(
        "SELECT COUNT(DISTINCT wa_phone) AS cnt FROM wa_booking_state WHERE updated_at::date = CURRENT_DATE",
        fetch_one=True,
    )
    # Daily activity last 14 days
    daily_activity = execute(
        """SELECT updated_at::date AS dia, COUNT(DISTINCT wa_phone) AS usuarios
           FROM wa_booking_state
           WHERE updated_at >= NOW() - INTERVAL '14 days'
           GROUP BY dia ORDER BY dia""",
        fetch_all=True,
    )
    # Recent users (last 20)
    recent = execute(
        """SELECT wa_phone,
                  data->>'customer_name' AS nombre,
                  state,
                  updated_at
           FROM wa_booking_state
           ORDER BY updated_at DESC
           LIMIT 20""",
        fetch_all=True,
    )

    n_total = total_users["cnt"] if total_users else 0
    n_7d = active_7d["cnt"] if active_7d else 0
    n_today = active_today["cnt"] if active_today else 0

    # Build chart data
    chart_labels = []
    chart_values = []
    for row in (daily_activity or []):
        chart_labels.append(str(row["dia"])[5:])  # MM-DD
        chart_values.append(row["usuarios"])

    # Build table rows
    table_rows = ""
    state_labels = {
        "idle": ("Inactivo", "#6b7280"),
        "choosing_date": ("Eligiendo fecha", "#f59e0b"),
        "choosing_time": ("Eligiendo hora", "#f59e0b"),
        "choosing_court": ("Eligiendo cancha", "#f59e0b"),
        "confirming": ("Confirmando", "#3b82f6"),
        "choosing_payment": ("Pagando", "#8b5cf6"),
    }
    for r in (recent or []):
        phone = r["wa_phone"][-4:]
        name = r.get("nombre") or "—"
        st = r["state"]
        label, color = state_labels.get(st, (st, "#6b7280"))
        ts = str(r["updated_at"])[:16]
        table_rows += f"""
        <tr>
          <td>{name}</td>
          <td>***{phone}</td>
          <td><span class="badge" style="background:{color}">{label}</span></td>
          <td>{ts}</td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>MatchBot - Dashboard</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:#0f172a; color:#e2e8f0; min-height:100vh; }}
  .header {{ background:linear-gradient(135deg,#1e3a5f,#0f172a); padding:24px 32px; border-bottom:1px solid #1e293b; }}
  .header h1 {{ font-size:24px; color:#fff; }}
  .header p {{ color:#94a3b8; font-size:14px; margin-top:4px; }}
  .container {{ max-width:960px; margin:0 auto; padding:24px 16px; }}
  .cards {{ display:grid; grid-template-columns:repeat(3,1fr); gap:16px; margin-bottom:32px; }}
  .card {{ background:#1e293b; border-radius:12px; padding:24px; text-align:center; border:1px solid #334155; }}
  .card .number {{ font-size:42px; font-weight:700; }}
  .card .label {{ font-size:13px; color:#94a3b8; margin-top:6px; text-transform:uppercase; letter-spacing:1px; }}
  .card.green .number {{ color:#22c55e; }}
  .card.blue .number {{ color:#3b82f6; }}
  .card.yellow .number {{ color:#f59e0b; }}
  .section {{ background:#1e293b; border-radius:12px; padding:24px; margin-bottom:24px; border:1px solid #334155; }}
  .section h2 {{ font-size:16px; color:#fff; margin-bottom:16px; }}
  table {{ width:100%; border-collapse:collapse; }}
  th {{ text-align:left; font-size:12px; color:#64748b; text-transform:uppercase; letter-spacing:1px; padding:8px 12px; border-bottom:1px solid #334155; }}
  td {{ padding:10px 12px; border-bottom:1px solid #1e293b; font-size:14px; }}
  tr:hover {{ background:#334155; }}
  .badge {{ padding:3px 10px; border-radius:12px; font-size:11px; color:#fff; font-weight:500; }}
  canvas {{ max-height:220px; }}
  @media(max-width:600px) {{
    .cards {{ grid-template-columns:1fr; }}
    .card .number {{ font-size:32px; }}
  }}
</style>
</head>
<body>
  <div class="header">
    <h1>MatchBot Dashboard</h1>
    <p>Club de Padel Victoria</p>
  </div>
  <div class="container">
    <div class="cards">
      <div class="card green">
        <div class="number">{n_total}</div>
        <div class="label">Usuarios totales</div>
      </div>
      <div class="card blue">
        <div class="number">{n_7d}</div>
        <div class="label">Activos (7 dias)</div>
      </div>
      <div class="card yellow">
        <div class="number">{n_today}</div>
        <div class="label">Activos hoy</div>
      </div>
    </div>
    <div class="section">
      <h2>Actividad diaria (ultimos 14 dias)</h2>
      <canvas id="chart"></canvas>
    </div>
    <div class="section">
      <h2>Usuarios recientes</h2>
      <table>
        <thead><tr><th>Nombre</th><th>Tel</th><th>Estado</th><th>Ultima actividad</th></tr></thead>
        <tbody>{table_rows}</tbody>
      </table>
    </div>
  </div>
  <script>
    new Chart(document.getElementById('chart'), {{
      type: 'bar',
      data: {{
        labels: {json.dumps(chart_labels)},
        datasets: [{{
          label: 'Usuarios activos',
          data: {json.dumps(chart_values)},
          backgroundColor: 'rgba(34,197,94,0.6)',
          borderColor: '#22c55e',
          borderWidth: 1,
          borderRadius: 6,
        }}]
      }},
      options: {{
        responsive: true,
        plugins: {{ legend: {{ display: false }} }},
        scales: {{
          y: {{ beginAtZero: true, ticks: {{ stepSize: 1, color: '#64748b' }}, grid: {{ color: '#1e293b' }} }},
          x: {{ ticks: {{ color: '#64748b' }}, grid: {{ display: false }} }}
        }}
      }}
    }});
  </script>
</body>
</html>"""
    return HTMLResponse(content=html)


BUILD = "2026-12-31-rol-cajero"


@app.get("/health")
async def health():
    return {"status": "ok", "app": "MatchBot", "version": "1.0.0", "build": BUILD}
