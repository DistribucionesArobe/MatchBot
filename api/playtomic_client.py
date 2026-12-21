"""
Playtomic API Client for MatchBot
Handles: authentication, availability queries, booking creation.

Auth flow (reverse-engineered from manager.playtomic.io, updated 2026-12-04):
  1. POST /auth/login    → customer access_token + refresh_token (versionless)
  2. POST /auth/refresh  → tenant-scoped access_token (needed for bookings)
  3. POST /v1/matches    → creates booking with tenant token
  (Playtomic dropped the /v3 version prefix on auth in Dec 2026; the old
   /v3/auth/login now returns 400 LOGIN_NOT_COMPLETED. Legacy paths kept
   as fallbacks below.)

IMPORTANT: Playtomic API returns times in UTC.
  Cd. Victoria (Tamaulipas) = UTC-6 (CST).
  We convert UTC→local for display and extend query range to cover full local day.
"""

import httpx
import os
import re
import logging
import uuid
import time
import base64
import json as json_module
from datetime import datetime, date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# ─── Config ───
PLAYTOMIC_API = "https://manager.playtomic.io/api"  # Manager proxy (api.playtomic.io blocked by CloudFront)
MANAGER_API = "https://manager.playtomic.io/api"   # Same base — all calls go through Manager proxy
TENANT_ID = os.getenv("PLAYTOMIC_TENANT_ID", "9350708e-5320-4e4c-a264-0f6aedefaf8b")
PLAYTOMIC_EMAIL = os.getenv("PLAYTOMIC_EMAIL", "")
PLAYTOMIC_PASSWORD = os.getenv("PLAYTOMIC_PASSWORD", "")

# Club timezone offset from UTC (Cd. Victoria = -6)
CLUB_UTC_OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))

# Dic 2026: Playtomic blindó el login (reCAPTCHA). El bot/voz ya NO pueden
# reservar allá, así que operan 100% en el sistema local de MatchBot
# (local_availability + bookings_mirror + pricing). Pon "0" en la env
# MATCHBOT_LOCAL_ONLY para reactivar el modo Playtomic si algún día revive.
LOCAL_ONLY = os.getenv("MATCHBOT_LOCAL_ONLY", "1") != "0"


class PlaytomicClient:
    def __init__(self):
        self.token: Optional[str] = None          # customer token
        self.tenant_token: Optional[str] = None    # tenant-scoped token (for bookings)
        self.refresh_token: Optional[str] = None
        self.user_id: Optional[str] = None
        self._available_scopes: list = []  # scopes returned by versionless login
        self._last_refresh_debug: dict = {}  # diagnostics: last refresh-auth attempt
        self.client = httpx.AsyncClient(
            timeout=15.0,
            http2=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
                # Present as the Manager UI itself (same-origin) — the proxy
                # rejects write operations that look cross-origin
                "Origin": "https://manager.playtomic.io",
                "Referer": "https://manager.playtomic.io/",
                "sec-ch-ua": '"Chromium";v="126", "Google Chrome";v="126"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"macOS"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            },
        )
        self._resource_names: dict[str, str] = {}  # resource_id → display name cache
        self._resource_sports: dict[str, str] = {}  # resource_id → sport_id cache
        self._last_avail_debug: dict = {}  # diagnostics: last availability query statuses
        self._last_booking_debug: dict = {}  # diagnostics: last booking attempt result
        self._tenant_token_claims: dict = {}  # diagnostics: claims of current tenant token

    def _auth_headers(self, use_tenant: bool = False) -> dict:
        """Return Authorization headers for API requests.
        use_tenant=True → use tenant_token (for bookings/manager ops).
        use_tenant=False → use customer token (for availability, resources).
        """
        token = (self.tenant_token if use_tenant else None) or self.token
        if not token:
            return {}
        return {"Authorization": f"Bearer {token}"}

    # ─── AUTH ───
    async def login_via_refresh(self) -> bool:
        """Primary auth path (Dec 2026+): use a stored refresh_token to mint a
        tenant-scoped Manager token via POST /auth/refresh — NO password, so it
        sidesteps the reCAPTCHA that Playtomic added to /auth/login.

        The refresh token is captured once from a real browser session and kept
        in the DB (playtomic_tokens). Playtomic rotates it on each use, so we
        persist the new refresh_token (and the fresh access_token for the next
        bearer) after every successful refresh.
        """
        try:
            from api import playtomic_auth_store as store
        except Exception as e:
            logger.error(f"auth store import failed: {e}")
            return False

        toks = store.get_tokens()
        rt = (toks.get("refresh_token") or "").strip()
        at = (toks.get("access_token") or "").strip()
        if not rt:
            logger.info("No stored Playtomic refresh_token — cannot use refresh auth path")
            return False

        payload = {
            "refresh_token": rt,
            "requested_user_scopes": [
                {"scope_type": "TENANT", "scope_id": TENANT_ID, "role": "ROLE_ACTIVITY_MANAGER"},
                {"scope_type": "TENANT", "scope_id": TENANT_ID, "role": "ROLE_TENANT_MANAGER"},
            ],
        }
        exchange_headers = {
            "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
            "x-authorization-scope": f"tenant:{TENANT_ID}",
        }

        # Try without bearer first (standard OAuth), then with the stored
        # access token as bearer (the Manager UI sends Authorization on every
        # call). Whichever returns an access_token wins.
        attempts = [("no-bearer", dict(exchange_headers))]
        if at:
            h = dict(exchange_headers)
            h["Authorization"] = f"Bearer {at}"
            attempts.append(("bearer", h))

        self._last_refresh_debug = {"rt_len": len(rt), "at_len": len(at)}
        for label, headers in attempts:
            try:
                r = await self.client.post(f"{MANAGER_API}/auth/refresh",
                                           json=payload, headers=headers)
                self._last_refresh_debug[label] = {
                    "status": r.status_code, "body": r.text[:250],
                }
                if r.status_code != 200:
                    logger.warning(f"refresh auth ({label}) failed: {r.status_code} {r.text[:200]}")
                    continue
                data = r.json()
                token = data.get("access_token")
                new_rt = data.get("refresh_token")
                if not token:
                    self._last_refresh_debug[label]["note"] = "200 but no access_token"
                    logger.warning(f"refresh auth ({label}) returned no access_token")
                    continue
                claims = self._decode_token_claims(token)
                role_keys = [k for k in claims.keys() if k.startswith("role")]
                scopes = claims.get("scopes", []) or []
                has_write = any(str(s).startswith("UP_") for s in scopes)

                # This token is tenant-scoped → use it for BOTH customer and
                # tenant operations.
                self.token = token
                self.tenant_token = token
                self.refresh_token = new_rt or rt
                self.user_id = claims.get("user_id") or claims.get("sub")
                self._tenant_token_claims = {
                    "aud": claims.get("aud"), "scopes": scopes,
                    "roles": role_keys, "role_values": {k: claims.get(k) for k in role_keys},
                    "via": f"refresh auth ({label})",
                }
                # Persist rotated refresh token + fresh access token (next bearer)
                store.save_tokens(refresh_token=(new_rt or rt), access_token=token)
                logger.info(f"Playtomic auth via refresh OK ({label}) — roles={role_keys} write={has_write}")
                return True
            except Exception as e:
                self._last_refresh_debug[label] = {"error": str(e)[:200]}
                logger.warning(f"refresh auth ({label}) error: {e}")

        logger.error("Playtomic refresh auth failed on all attempts")
        return False

    async def login(self) -> bool:
        """Authenticate. Primary path = stored refresh token (no captcha).
        Fallback = legacy email/password login (now blocked by reCAPTCHA, kept
        only in case Playtomic reverts).
        """
        # Primary: refresh-token path (no password, no captcha)
        if await self.login_via_refresh():
            return True

        if not PLAYTOMIC_EMAIL or not PLAYTOMIC_PASSWORD:
            logger.error("PLAYTOMIC_EMAIL / PLAYTOMIC_PASSWORD not set and no refresh token")
            return False

        # Payload / endpoint formats, newest first.
        #
        # Dec 2026: Playtomic DROPPED the version prefix on auth. The live
        # Manager now authenticates at the VERSIONLESS /auth/login with just
        # {email, password} (no requested_user_scopes at login — the login
        # token is CUSTOMER-scoped; the tenant scope is obtained afterwards
        # via /auth/refresh). The old /v3/auth/login now returns
        # 400 LOGIN_NOT_COMPLETED. Confirmed from manager.playtomic.io on
        # 2026-12-04 (versionless /auth/login → 401 on bad creds = live;
        # /v3/auth/login → 400 Bad Request = dead).
        attempts = [
            ("versionless", f"{MANAGER_API}/auth/login", {
                "email": PLAYTOMIC_EMAIL,
                "password": PLAYTOMIC_PASSWORD,
            }),
            # ── Legacy fallbacks (pre-Dec 2026) ──
            ("v3 requested_user_scopes", f"{MANAGER_API}/v3/auth/login", {
                "email": PLAYTOMIC_EMAIL,
                "password": PLAYTOMIC_PASSWORD,
                "requested_user_scopes": [
                    {"role": "ROLE_ACTIVITY_MANAGER", "scope_id": TENANT_ID},
                    {"role": "ROLE_TENANT_MANAGER", "scope_id": TENANT_ID},
                ],
            }),
            ("v3 legacy audience", f"{MANAGER_API}/v3/auth/login", {
                "email": PLAYTOMIC_EMAIL,
                "password": PLAYTOMIC_PASSWORD,
                "audience": "com.playtomic.manager",
            }),
        ]

        for fmt_label, url, payload in attempts:
            try:
                logger.info(f"Attempting login ({fmt_label}) via {url}")
                r = await self.client.post(url, json=payload)
                if r.status_code == 200:
                    data = r.json()
                    self.token = data.get("access_token")
                    self.refresh_token = data.get("refresh_token")
                    self.user_id = data.get("user_id")
                    # New contract returns the available scopes so we know
                    # which tenants this login can be upgraded to.
                    self._available_scopes = data.get("available_scopes", []) or []
                    logger.info(f"Playtomic login OK ({fmt_label}) — user_id: {self.user_id}")

                    # If the login token already carries UP_* write scopes
                    # (new contract returns scoped tokens directly), use it
                    # as tenant token too — no separate exchange needed.
                    claims = self._decode_token_claims(self.token)
                    scopes = claims.get("scopes", []) or []
                    if any(str(s).startswith("UP_") for s in scopes):
                        self.tenant_token = self.token
                        self._tenant_token_claims = {
                            "aud": claims.get("aud"),
                            "scopes": scopes,
                            "roles": [k for k in claims.keys() if k.startswith("role")],
                            "via": f"login directo ({fmt_label})",
                        }
                        logger.info("Login token already has UP_* scopes — using as tenant token")
                    return True
                else:
                    logger.warning(f"Login ({fmt_label}) failed: {r.status_code} {r.text[:300]}")
            except Exception as e:
                logger.warning(f"Login ({fmt_label}) error: {e}")

        logger.error("Playtomic login failed via all payload formats")
        return False

    async def get_tenant_token(self) -> bool:
        """Step 2: Exchange refresh_token for a tenant-scoped access token.
        Uses Manager proxy endpoint so the returned token includes
        role_tenant_manager / role_activity_manager claims needed for
        Manager-proxy booking creation (price calculation, payment info).
        Falls back to public API if Manager proxy fails.
        """
        # If the refresh-auth path already produced a valid tenant token, use it
        # — don't rotate the refresh token again.
        if self.tenant_token and not self._token_expiring(self.tenant_token):
            return True

        if not self.refresh_token:
            logger.error("No refresh token available for tenant token exchange")
            return False

        # Try Manager proxy first, then public API.
        # IMPORTANT: keep trying combos until we get a token that actually
        # carries manager role claims (role_*). A 200 response alone is not
        # enough — the proxy can return a valid but ROLE-LESS token which
        # later causes 403 MISSING_PERMISSIONS when creating bookings.
        endpoints = [
            (MANAGER_API, "Manager proxy"),
            (PLAYTOMIC_API, "public API"),
        ]

        # Manager UI sends these headers with the token exchange
        exchange_headers = {
            "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
            "x-authorization-scope": f"tenant:{TENANT_ID}",
        }

        # ── Attempt NEW (Dec 2026): versionless /auth/refresh with scope objects ──
        # The live Manager mints the tenant-scoped token here. Login gives a
        # CUSTOMER token + refresh_token; this call upgrades it to a token that
        # carries ROLE_TENANT_MANAGER / ROLE_ACTIVITY_MANAGER for our tenant.
        # Confirmed endpoint from manager.playtomic.io network trace 2026-12-04.
        try:
            new_payload = {
                "refresh_token": self.refresh_token,
                "requested_user_scopes": [
                    {"scope_type": "TENANT", "scope_id": TENANT_ID, "role": "ROLE_ACTIVITY_MANAGER"},
                    {"scope_type": "TENANT", "scope_id": TENANT_ID, "role": "ROLE_TENANT_MANAGER"},
                ],
            }
            logger.info(f"Requesting tenant token via versionless {MANAGER_API}/auth/refresh")
            r = await self.client.post(
                f"{MANAGER_API}/auth/refresh",
                json=new_payload,
                headers=exchange_headers,
            )
            if r.status_code == 200:
                data = r.json()
                candidate = data.get("access_token")
                new_rt = data.get("refresh_token")
                if new_rt:
                    self.refresh_token = new_rt
                claims = self._decode_token_claims(candidate)
                scopes = claims.get("scopes", []) or []
                role_keys = [k for k in claims.keys() if k.startswith("role")]
                has_write = any(str(s).startswith("UP_") for s in scopes)
                logger.info(f"versionless /auth/refresh: roles={role_keys} write={has_write}")
                if candidate and (role_keys or has_write):
                    self.tenant_token = candidate
                    self._tenant_token_claims = {
                        "aud": claims.get("aud"),
                        "scopes": scopes,
                        "roles": role_keys,
                        "role_values": {k: claims.get(k) for k in role_keys},
                        "via": "versionless /auth/refresh",
                    }
                    logger.info("Tenant token obtained via versionless /auth/refresh")
                    return True
            else:
                logger.warning(f"versionless /auth/refresh failed: {r.status_code} {r.text[:300]}")
        except Exception as e:
            logger.warning(f"versionless /auth/refresh error: {e}")

        # ── Attempt 0: USER_PERMISSION mode (captured from Manager UI 2026-07-20) ──
        # This is THE exchange format the real Manager uses. It returns a
        # token with the full UP_*_RW permission scopes (UP_MATCHES_RW,
        # UP_SCHEDULE_RW, etc.) required to create bookings. The legacy
        # grant_type/scope format only returns bare roles → 403
        # MISSING_PERMISSIONS on any write.
        try:
            up_payload = {
                "refresh_token": self.refresh_token,
                "token_generation_mode": "USER_PERMISSION",
                "requested_user_scopes": [
                    {"role": "ROLE_ACTIVITY_MANAGER", "scope_id": TENANT_ID},
                    {"role": "ROLE_TENANT_MANAGER", "scope_id": TENANT_ID},
                ],
            }
            logger.info("Requesting tenant token via USER_PERMISSION mode")
            r = await self.client.post(
                f"{MANAGER_API}/v3/auth/token",
                json=up_payload,
                headers=exchange_headers,
            )
            if r.status_code == 200:
                data = r.json()
                candidate = data.get("access_token")
                new_rt = data.get("refresh_token")
                if new_rt:
                    self.refresh_token = new_rt
                claims = self._decode_token_claims(candidate)
                scopes = claims.get("scopes", []) or []
                has_write = any(str(s).startswith("UP_") for s in scopes)
                logger.info(f"USER_PERMISSION token: scopes={scopes[:6]}... has_write={has_write}")
                if has_write:
                    self.tenant_token = candidate
                    self._tenant_token_claims = {
                        "aud": claims.get("aud"),
                        "scopes": scopes,
                        "roles": [k for k in claims.keys() if k.startswith("role")],
                        "via": "USER_PERMISSION mode",
                    }
                    logger.info("Tenant token with UP_* write scopes obtained (USER_PERMISSION)")
                    return True
            else:
                logger.warning(f"USER_PERMISSION exchange failed: {r.status_code} {r.text[:300]}")
        except Exception as e:
            logger.warning(f"USER_PERMISSION exchange error: {e}")

        fallback_token = None
        fallback_label = ""

        for base, label in endpoints:
            for audience in ["com.playtomic.manager", None]:
                try:
                    payload = {
                        "grant_type": "refresh_token",
                        "refresh_token": self.refresh_token,
                        "scope": f"tenant:{TENANT_ID}",
                    }
                    if audience:
                        payload["audience"] = audience

                    aud_label = f"audience={audience}" if audience else "no audience"
                    logger.info(f"Requesting tenant token via {label} ({aud_label})")
                    r = await self.client.post(
                        f"{base}/v3/auth/token",
                        json=payload,
                        headers=exchange_headers,
                    )

                    if r.status_code == 200:
                        data = r.json()
                        candidate = data.get("access_token")
                        new_rt = data.get("refresh_token")
                        if new_rt:
                            # Exchange consumes the refresh token — keep the new one
                            self.refresh_token = new_rt

                        # Decode claims to check for manager roles
                        claims = self._decode_token_claims(candidate)
                        role_keys = [k for k in claims.keys() if k.startswith("role")]
                        logger.info(
                            f"Tenant token via {label} ({aud_label}): "
                            f"aud={claims.get('aud')}, scopes={claims.get('scopes')}, "
                            f"roles={role_keys}"
                        )

                        if role_keys:
                            # This token has manager permissions — use it
                            self.tenant_token = candidate
                            self._tenant_token_claims = {
                                "aud": claims.get("aud"),
                                "scopes": claims.get("scopes"),
                                "roles": role_keys,
                                # Show WHICH tenants each role applies to
                                "role_values": {k: claims.get(k) for k in role_keys},
                                "via": f"{label} ({aud_label})",
                            }
                            logger.info(f"Tenant token WITH roles obtained via {label} ({aud_label})")
                            return True
                        else:
                            # Valid but role-less — keep as fallback, try next combo
                            logger.warning(f"Token via {label} ({aud_label}) has NO role claims, trying next combo")
                            if fallback_token is None:
                                fallback_token = candidate
                                fallback_label = f"{label} ({aud_label})"
                    else:
                        logger.warning(
                            f"Tenant token via {label} ({aud_label}) failed: "
                            f"{r.status_code} {r.text[:300]}"
                        )
                except Exception as e:
                    logger.warning(f"Tenant token via {label} ({aud_label}) error: {e}")

        if fallback_token:
            # No role-bearing token found; use the role-less one as last resort
            self.tenant_token = fallback_token
            self._tenant_token_claims = {"roles": [], "via": fallback_label, "warning": "NO ROLE CLAIMS"}
            logger.warning(f"Using role-less tenant token from {fallback_label} — bookings may 403")
            return True

        logger.error("Could not obtain tenant token via any endpoint/audience")
        return False

    def _decode_token_claims(self, token: str) -> dict:
        """Decode JWT payload (claims) without verification."""
        try:
            part = token.split(".")[1]
            part += "=" * (-len(part) % 4)  # fix base64 padding
            return json_module.loads(base64.b64decode(part))
        except Exception:
            return {}

    async def ensure_auth(self):
        """Ensure we have a valid customer token."""
        if not self.token:
            await self.login()

    def _token_expiring(self, token: str, margin_s: int = 120) -> bool:
        """True if the JWT expires within margin_s seconds (or is invalid)."""
        try:
            claims = self._decode_token_claims(token)
            exp = int(claims.get("exp", 0))
            return exp <= int(time.time()) + margin_s
        except Exception:
            return True

    async def ensure_tenant_auth(self):
        """Ensure we have a valid, NON-EXPIRING tenant token for bookings.
        Renews proactively so the first booking attempt never hits a
        stale-token 403."""
        if not self.token or self._token_expiring(self.token):
            self.token = None
            self.tenant_token = None
            await self.login()
        if not self.tenant_token or self._token_expiring(self.tenant_token):
            self.tenant_token = None
            await self.get_tenant_token()

    # ─── RESOURCE NAMES (court names from tenant info) ───
    async def _ensure_resource_names(self):
        """Load court/resource names from Playtomic tenant info and cache them."""
        if self._resource_names:
            return  # already loaded

        # Ensure we're authenticated (Manager proxy requires auth)
        await self.ensure_auth()

        # Try multiple endpoints to find resource names
        # Method 1: /v1/tenants/{id} — tenant info with resources
        try:
            r = await self.client.get(f"{PLAYTOMIC_API}/v1/tenants/{TENANT_ID}", headers=self._auth_headers())
            if r.status_code == 200:
                info = r.json()
                logger.info(f"Tenant info keys: {list(info.keys())}")

                # Try different locations where resources might be
                resources = info.get("resources", [])
                if not resources:
                    resources = info.get("facilities", [])

                for res in resources:
                    rid = res.get("resource_id", res.get("id", ""))
                    name = res.get("name", res.get("resource_name", ""))
                    sport = res.get("sport_id", "PADEL")
                    if rid and name:
                        self._resource_names[rid] = name
                        self._resource_sports[rid] = sport

                logger.info(f"Method 1: loaded {len(self._resource_names)} names: {list(self._resource_names.values())}")
        except Exception as e:
            logger.warning(f"Tenant info error: {e}")

        # Method 2: if Method 1 didn't work, try /v1/tenants/{id}/resources
        if not self._resource_names:
            try:
                r = await self.client.get(f"{PLAYTOMIC_API}/v1/tenants/{TENANT_ID}/resources", headers=self._auth_headers())
                if r.status_code == 200:
                    resources = r.json()
                    if isinstance(resources, list):
                        for res in resources:
                            rid = res.get("resource_id", res.get("id", ""))
                            name = res.get("name", res.get("resource_name", ""))
                            sport = res.get("sport_id", "PADEL")
                            if rid and name:
                                self._resource_names[rid] = name
                                self._resource_sports[rid] = sport
                    logger.info(f"Method 2: loaded {len(self._resource_names)} names: {list(self._resource_names.values())}")
                else:
                    logger.warning(f"Resources endpoint: {r.status_code} {r.text[:200]}")
            except Exception as e:
                logger.warning(f"Resources endpoint error: {e}")

        if not self._resource_names:
            logger.warning("Could not load resource names from any endpoint")

    def _get_resource_name(self, resource_id: str, fallback_index: int) -> str:
        """Get display name for a resource, with fallback."""
        if resource_id in self._resource_names:
            return self._resource_names[resource_id]
        return f"Cancha {fallback_index + 1}"

    # ─── TIMEZONE HELPERS ───
    @staticmethod
    def _utc_to_local_hour(utc_hour: int, utc_minute: int = 0) -> tuple[int, int, int]:
        """Convert UTC hour:minute to local. Returns (local_hour, local_minute, day_offset).
        day_offset: -1 = previous day, 0 = same day, +1 = next day.
        """
        local_h = utc_hour + CLUB_UTC_OFFSET
        day_offset = 0
        if local_h < 0:
            local_h += 24
            day_offset = -1
        elif local_h >= 24:
            local_h -= 24
            day_offset = 1
        return local_h, utc_minute, day_offset

    @staticmethod
    def _local_time_str(utc_time_str: str) -> str:
        """Convert 'HH:MM' or 'HH:MM:SS' UTC to 'HH:MM' local."""
        parts = utc_time_str.split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        local_h, local_m, _ = PlaytomicClient._utc_to_local_hour(h, m)
        return f"{local_h:02d}:{local_m:02d}"

    @staticmethod
    def _local_date_for_utc(utc_date_str: str, utc_time_str: str) -> str:
        """Get the LOCAL date for a UTC datetime, accounting for day shift."""
        parts = utc_time_str.split(":")
        h = int(parts[0])
        _, _, day_offset = PlaytomicClient._utc_to_local_hour(h)
        d = date.fromisoformat(utc_date_str)
        if day_offset != 0:
            d = d + timedelta(days=day_offset)
        return d.isoformat()

    # ─── AVAILABILITY ───
    def _local_availability(self, date_str: str) -> list:
        """Disponibilidad desde el sistema local (sin Playtomic), en el formato
        que espera el bot: [{name, resource_id, slots:[{time, price, duration,
        resource_id, start(UTC iso)}]}]."""
        try:
            from api import local_availability as la, holidays
            closed, _ = holidays.is_closed(date_str)
            if closed:
                return []
            courts = la.availability(date_str)
        except Exception as e:
            logger.error(f"_local_availability failed: {e}")
            return []
        out = []
        for c in courts:
            slots = [{
                "time": s["time"],
                "price": float(s.get("price") or 0),
                "duration": s["duration"],
                "resource_id": c["name"],
                "start": s["start_utc"],
            } for s in c["slots"]]
            if slots:
                out.append({"name": c["name"], "resource_id": c["name"], "slots": slots})
        return out

    async def _create_booking_local(self, court, start_time, duration, name,
                                    phone, price, notes, payment_mode, source):
        """Crea la reserva en el espejo local (sin Playtomic). court = nombre."""
        import uuid as _uuid
        from api import local_availability as la, mirror, customers, pricing
        court = (court or "").strip()
        sport = next((c["sport"] for c in la.courts() if c["name"] == court), None)
        if sport is None:
            return {"error": f"Cancha '{court}' no existe"}
        if not la.is_slot_free(court, start_time, duration):
            return {"error": "slot_locked"}
        try:
            # Salón reservado por un maestro → cobra SU tarifa por hora
            if court == "Salón" and phone:
                from api import salon
                t = salon.teacher_by_phone(phone)
                if t:
                    price = float(t["rate"]) * (duration / 60.0)
                    source = "salon"
            if not price or float(price) <= 0:
                local_dt = datetime.fromisoformat(start_time[:19]) + timedelta(hours=CLUB_UTC_OFFSET)
                price = pricing.price_for(court, local_dt, duration)
        except Exception:
            pass
        mid = f"{source or 'bot'}-" + _uuid.uuid4().hex[:16]
        try:
            mirror.record(match_id=mid, court=court, sport=sport, start_utc=start_time,
                          duration=duration, name=name, phone=phone, price=float(price or 0),
                          payment_type=("SINGLE" if payment_mode == "single" else "SPLIT"),
                          source=(source or "bot"), notes=(notes or ""))
            start_dt = datetime.fromisoformat(start_time[:19])
            from db.database import execute as _ex
            _ex("UPDATE bookings_mirror SET end_utc=%s WHERE match_id=%s",
                [start_dt + timedelta(minutes=duration), mid])
            if phone:
                customers.touch_booking(phone, source=(source or "bot"))
        except Exception as e:
            logger.error(f"_create_booking_local failed: {e}")
            return {"error": str(e)[:150]}
        return {"success": True, "match_id": mid}

    async def get_availability(self, date_str: str) -> list:
        """
        Get court availability for a given date (local).
        date_str: 'YYYY-MM-DD' in LOCAL timezone.
        Returns list of available slots grouped by court, with LOCAL times.
        """
        if LOCAL_ONLY:
            return self._local_availability(date_str)
        # Ensure we're authenticated (Manager proxy requires auth for all endpoints)
        await self.ensure_auth()
        # Load court names first
        await self._ensure_resource_names()

        # Calculate UTC range to cover the full LOCAL day
        # For UTC-6: local midnight = 06:00 UTC, local 23:59 = next day 05:59 UTC
        offset_h = abs(CLUB_UTC_OFFSET)
        target_date = date.fromisoformat(date_str)
        next_day = (target_date + timedelta(days=1)).isoformat()

        utc_start = f"{date_str}T{offset_h:02d}:00:00"
        utc_end = f"{next_day}T{offset_h:02d}:00:00"

        async def _query_sport(sport: str):
            """Single availability GET for one sport. Returns (sport, response|None)."""
            params = {
                "user_id": "me",
                "sport_id": sport,
                "tenant_id": TENANT_ID,
                "local_start_min": f"{date_str}T00:00:00",
                "local_start_max": f"{date_str}T23:59:59",
                "start_min": utc_start,
                "start_max": utc_end,
            }
            try:
                r = await self.client.get(
                    f"{PLAYTOMIC_API}/v1/availability",
                    params=params,
                    headers=self._auth_headers(),
                )
                return (sport, r)
            except Exception as e:
                logger.warning(f"{sport} availability query failed: {e}")
                self._last_avail_debug[f"{sport}_exception"] = str(e)[:200]
                return (sport, None)

        try:
            # Query BOTH sports in PARALLEL (was sequential — 2x slower).
            # If any returns 401 (expired token), re-login once and retry
            # both in parallel again.
            all_data = []
            self._last_avail_debug = {"date": date_str}
            sports = ["PADEL", "FOOTBALL7"]

            logger.info(f"Querying availability (parallel): date={date_str}")
            import asyncio as _aio
            results = await _aio.gather(*[_query_sport(s) for s in sports])
            for sport, r in results:
                if r is not None:
                    self._last_avail_debug[f"{sport}_1_customer"] = r.status_code

            # Any 401? Re-login once, retry both in parallel
            if any(r is not None and r.status_code == 401 for _, r in results):
                logger.warning("Availability 401 — re-logging in and retrying")
                self.token = None
                self.tenant_token = None
                await self.login()
                results = await _aio.gather(*[_query_sport(s) for s in sports])
                for sport, r in results:
                    if r is not None:
                        self._last_avail_debug[f"{sport}_2_relogin"] = r.status_code

            endpoint_closed = False
            for sport, r in results:
                if r is None:
                    continue
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list):
                        logger.info(f"{sport} availability: {len(data)} items")
                        self._last_avail_debug[f"{sport}_items"] = len(data)
                        all_data.extend(data)
                else:
                    logger.warning(f"{sport} availability error: {r.status_code} {r.text[:200]}")
                    self._last_avail_debug[f"{sport}_final_error"] = f"{r.status_code}: {r.text[:150]}"
                    if r.status_code in (403, 404):
                        endpoint_closed = True

            # Nov 2026: Playtomic cerró /v1/availability en el proxy
            # (ENDPOINT_NOT_ALLOWED). Calculamos la disponibilidad
            # localmente: horario del club menos reservas existentes.
            if endpoint_closed and not all_data:
                self._last_avail_debug["fallback"] = "local_computation"
                return await self._compute_availability_locally(date_str)

            data = all_data
            logger.info(f"Total availability: {len(data)} items (all sports)")
            availability = self._parse_availability(data, date_str)

            # Cross-reference with existing bookings to remove
            # slots that are already reserved (the availability API
            # sometimes still returns booked slots).
            try:
                existing = await self.list_matches(date_str)
                if existing:
                    availability = self._filter_booked_slots(
                        availability, existing
                    )
            except Exception as e:
                logger.warning(f"Could not filter booked slots: {e}")

            return availability
        except Exception as e:
            logger.error(f"Availability error: {e}")
            return []

    def _filter_booked_slots(self, availability: list, bookings: list) -> list:
        """Remove slots that overlap with existing bookings.
        Each booking has resource_id, start_date, end_date (UTC ISO).
        Each slot has resource_id, start (UTC ISO), duration (minutes).
        """
        # Build a list of (resource_id, start_dt, end_dt) from bookings
        booked_ranges = []
        for b in bookings:
            rid = b.get("resource_id", "")
            sd = b.get("start_date", b.get("start", ""))
            ed = b.get("end_date", b.get("end", ""))
            status = b.get("status", "")
            # Skip cancelled bookings
            if status in ("CANCELLED", "REJECTED"):
                continue
            if rid and sd and ed:
                try:
                    s = datetime.fromisoformat(sd.replace("Z", ""))
                    e = datetime.fromisoformat(ed.replace("Z", ""))
                    booked_ranges.append((rid, s, e))
                except (ValueError, TypeError):
                    pass

        if not booked_ranges:
            return availability

        logger.info(f"Filtering availability against {len(booked_ranges)} existing bookings")

        filtered = []
        for court in availability:
            court_rid = court.get("resource_id", "")
            kept_slots = []
            for slot in court.get("slots", []):
                slot_start_str = slot.get("start", "")
                slot_dur = slot.get("duration", 90)
                try:
                    slot_start = datetime.fromisoformat(slot_start_str.replace("Z", ""))
                    slot_end = slot_start + timedelta(minutes=slot_dur)
                except (ValueError, TypeError):
                    kept_slots.append(slot)
                    continue

                # Check overlap with any booking on the same court
                is_booked = False
                for b_rid, b_start, b_end in booked_ranges:
                    if b_rid == court_rid:
                        # Overlap: slot_start < booking_end AND slot_end > booking_start
                        if slot_start < b_end and slot_end > b_start:
                            is_booked = True
                            break

                if not is_booked:
                    kept_slots.append(slot)

            if kept_slots:
                filtered.append({**court, "slots": kept_slots})

        removed = sum(len(c["slots"]) for c in availability) - sum(len(c["slots"]) for c in filtered)
        if removed:
            logger.info(f"Filtered out {removed} already-booked slots")
        return filtered

    async def calculate_price(self, resource_id: str, start_iso_utc: str,
                              duration: int = 90, players: int = 4) -> float | None:
        """Get the real price for a slot via the Manager's own pricing
        endpoint (POST /v1/matches/calculate_pricing). Returns MXN total."""
        if LOCAL_ONLY:
            try:
                from api import pricing
                local_dt = datetime.fromisoformat(start_iso_utc.rstrip("Z")[:19]) + timedelta(hours=CLUB_UTC_OFFSET)
                return pricing.price_for(resource_id, local_dt, duration)
            except Exception:
                return None
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return None
        try:
            start = start_iso_utc.rstrip("Z")[:16] + "Z"
            end_dt = datetime.fromisoformat(start_iso_utc.rstrip("Z")[:19]) + timedelta(minutes=duration)
            end = end_dt.strftime("%Y-%m-%dT%H:%M") + "Z"
            r = await self.client.post(
                f"{MANAGER_API}/v1/matches/calculate_pricing",
                headers={
                    "Authorization": f"Bearer {self.tenant_token}",
                    "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
                    "x-authorization-scope": f"tenant:{TENANT_ID}",
                },
                json={
                    "start_date": start,
                    "end_date": end,
                    "resource_id": resource_id,
                    "tenant_id": TENANT_ID,
                    "user_id": None,
                    "number_of_players": players,
                    "split_payment_parts": None,
                },
            )
            if r.status_code == 200:
                raw = str(r.json().get("price", ""))
                m = re.search(r"[\d.]+", raw)
                if m:
                    return float(m.group())
            else:
                logger.warning(f"calculate_pricing {r.status_code}: {r.text[:120]}")
        except Exception as e:
            logger.warning(f"calculate_price failed: {e}")
        return None

    async def _compute_availability_locally(self, date_str: str) -> list:
        """Compute availability WITHOUT Playtomic's availability endpoint
        (closed Nov 2026: ENDPOINT_NOT_ALLOWED). Free slot = club hours
        minus existing bookings. Prices resolved later via
        calculate_price when the user picks a time."""
        await self._ensure_resource_names()
        matches = await self.list_matches(date_str)

        # Busy intervals per court (UTC)
        busy: dict[str, list] = {}
        for m in matches:
            if "CANCEL" in str(m.get("status", "")).upper():
                continue
            rid = m.get("resource_id", "")
            try:
                s = datetime.fromisoformat(str(m.get("start_date", ""))[:19])
                e = datetime.fromisoformat(str(m.get("end_date", ""))[:19])
            except (ValueError, TypeError):
                continue
            busy.setdefault(rid, []).append((s, e))

        # Horario del club según el día (editable en /panel > Configuración)
        try:
            from api import settings as app_settings
            _wd = datetime.fromisoformat(date_str).weekday()
            OPEN_MIN, CLOSE_MIN = app_settings.club_hours(_wd)
        except Exception as e:
            logger.warning(f"settings club_hours failed ({e}); usando 6:30-23:30")
            OPEN_MIN = 6 * 60 + 30
            CLOSE_MIN = 23 * 60 + 30
        DUR = 90
        now_utc = datetime.utcnow()

        courts = []
        for rid, name in self._resource_names.items():
            slots = []
            t = OPEN_MIN
            while t + DUR <= CLOSE_MIN:
                hh, mm = divmod(t, 60)
                local_dt = datetime.fromisoformat(f"{date_str}T{hh:02d}:{mm:02d}:00")
                start_utc = local_dt - timedelta(hours=CLUB_UTC_OFFSET)
                end_utc = start_utc + timedelta(minutes=DUR)
                if start_utc > now_utc:
                    overlap = any(s < end_utc and e > start_utc
                                  for s, e in busy.get(rid, []))
                    if not overlap:
                        slots.append({
                            "start": start_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                            "time": f"{hh:02d}:{mm:02d}",
                            "duration": DUR,
                            "price": 0.0,  # se cotiza al elegir horario
                            "resource_id": rid,
                        })
                t += 30
            if slots:
                courts.append({"resource_id": rid, "name": name, "slots": slots})
        logger.info(f"Local availability {date_str}: {sum(len(c['slots']) for c in courts)} slots en {len(courts)} canchas")
        return courts

    def _parse_availability(self, data: list, target_local_date: str) -> list:
        """Parse raw Playtomic availability response.
        Converts UTC times to local and filters to target date.
        """
        if not data or not isinstance(data, list):
            return []

        sample = data[0] if data else {}

        # Detect format
        if "slots" in sample:
            return self._parse_format_slots(data, target_local_date)
        elif "start_time" in sample or "start" in sample:
            return self._parse_format_flat(data, target_local_date)
        else:
            logger.warning(f"Unknown format. Keys: {list(sample.keys())}")
            logger.warning(f"Sample: {str(sample)[:500]}")
            return self._parse_format_slots(data, target_local_date)

    def _parse_format_slots(self, data: list, target_local_date: str) -> list:
        """Parse Format A: each resource has a 'slots' array.
        Merges slots for the same resource_id (e.g. when query spans 2 UTC days).
        """
        by_resource: dict[str, dict] = {}  # resource_id → {name, slots}

        for i, resource in enumerate(data):
            resource_id = resource.get("resource_id", "")
            resource_name = (
                self._resource_names.get(resource_id)
                or resource.get("resource_name")
                or resource.get("name")
                or f"Cancha {i + 1}"
            )
            utc_date = resource.get("start_date", "")

            for slot in resource.get("slots", []):
                parsed = self._parse_slot(slot, resource_id, utc_date, target_local_date)
                if parsed:
                    if resource_id not in by_resource:
                        by_resource[resource_id] = {
                            "resource_id": resource_id,
                            "name": resource_name,
                            "slots": [],
                        }
                    by_resource[resource_id]["slots"].append(parsed)

        return list(by_resource.values())

    def _parse_format_flat(self, data: list, target_local_date: str) -> list:
        """Parse Format B: flat list where each item is one slot."""
        by_resource = {}
        for item in data:
            resource_id = item.get("resource_id", "")
            resource_name = (
                self._resource_names.get(resource_id)
                or item.get("resource_name")
                or item.get("name")
                or ""
            )
            utc_date = item.get("start_date", item.get("date", ""))

            parsed = self._parse_slot(item, resource_id, utc_date, target_local_date)
            if parsed:
                if resource_id not in by_resource:
                    by_resource[resource_id] = {
                        "resource_id": resource_id,
                        "name": resource_name or f"Cancha {len(by_resource) + 1}",
                        "slots": [],
                    }
                by_resource[resource_id]["slots"].append(parsed)

        return list(by_resource.values())

    def _parse_slot(self, slot: dict, resource_id: str, utc_date: str, target_local_date: str) -> dict | None:
        """Parse a single slot. Converts UTC→local. Filters by target local date."""
        raw_time = slot.get("start_time") or slot.get("start", "")
        if not raw_time:
            return None

        # If raw_time is a full ISO datetime, split date and time
        if "T" in raw_time:
            parts = raw_time.split("T")
            utc_date = parts[0]
            raw_time = parts[1]

        # Ensure we have a UTC date
        if not utc_date:
            return None

        # Duration → int
        try:
            duration = int(slot.get("duration", 90))
        except (ValueError, TypeError):
            duration = 90

        # Price
        raw_price = slot.get("price", 0)
        if isinstance(raw_price, dict):
            price = float(raw_price.get("amount", 0))
        elif isinstance(raw_price, str):
            match = re.search(r'[\d.]+', raw_price)
            price = float(match.group()) if match else 0.0
        else:
            try:
                price = float(raw_price)
            except (ValueError, TypeError):
                price = 0.0

        # UTC time for display
        utc_time_short = raw_time[:5] if len(raw_time) >= 5 else raw_time
        utc_time_full = raw_time[:8] if len(raw_time) >= 8 else raw_time

        # Convert UTC → local
        local_time = self._local_time_str(utc_time_short)
        local_date = self._local_date_for_utc(utc_date, utc_time_short)

        # Filter: only keep slots that fall on the requested LOCAL date
        if local_date != target_local_date:
            return None

        # Full ISO datetime in UTC — used for Playtomic booking API
        start_iso_utc = f"{utc_date}T{utc_time_full}"

        return {
            "start": start_iso_utc,       # UTC for Playtomic booking API
            "time": local_time,            # LOCAL for display to user
            "duration": duration,
            "price": price,
            "resource_id": resource_id,
        }

    def format_availability_whatsapp(self, availability: list, date_str: str) -> str:
        """Format availability data as a WhatsApp-friendly message."""
        if not availability:
            return f"No hay canchas disponibles para el {date_str}."

        # Separate padel and football courts
        padel_courts = []
        football_courts = []
        for court in availability:
            rid = court.get("resource_id", "")
            sport = self._resource_sports.get(rid, "PADEL")
            if sport == "FOOTBALL7":
                football_courts.append(court)
            else:
                padel_courts.append(court)

        lines = []
        if padel_courts:
            lines.append(f"🎾 *Canchas de Padel — {date_str}*\n")
            for court in padel_courts:
                lines.append(f"*{court['name']}*")
                slot_texts = []
                for slot in court["slots"]:
                    price_str = f"${slot['price']}" if slot['price'] else ""
                    slot_texts.append(f"  {slot['time']} ({slot['duration']}min) {price_str}")
                lines.append("\n".join(slot_texts))
                lines.append("")

        if football_courts:
            lines.append(f"⚽ *Canchas de Fútbol — {date_str}*\n")
            for court in football_courts:
                lines.append(f"*{court['name']}*")
                slot_texts = []
                for slot in court["slots"]:
                    price_str = f"${slot['price']}" if slot['price'] else ""
                    slot_texts.append(f"  {slot['time']} ({slot['duration']}min) {price_str}")
                lines.append("\n".join(slot_texts))
                lines.append("")

        lines.append("Responde con el número de cancha y la hora.")
        lines.append("Ejemplo: *Cancha 1 18:00*")

        return "\n".join(lines)

    # ─── BOOKING (requires tenant-scoped auth) ───
    def _mirror_record(self, match_id, resource_id, start_time, duration,
                       name, phone, price, payment_mode, source, notes):
        """Copia inmediata al espejo local (vida en ambos sistemas)."""
        try:
            from api import mirror
            court = self._resource_names.get(resource_id, resource_id)
            sport = self._resource_sports.get(resource_id, "PADEL")
            mirror.record(match_id, court, sport, start_time, duration,
                          name, phone, price,
                          "SINGLE_PAYER" if payment_mode == "single" else "SPLIT",
                          source, notes or "")
        except Exception as e:
            logger.error(f"mirror hook failed: {e}")

    async def create_booking(
        self,
        resource_id: str,
        start_time: str,
        duration: int = 90,
        customer_name: str = "",
        customer_phone: str = "",
        slot_price: float = 0.0,
        private_notes: str = None,
        players: int = None,
        payment_mode: str = "split",
        source: str = "bot",
    ) -> dict:
        """
        Create a booking on Playtomic as the club manager.
        Two-step process:
          1. POST /v1/matches — creates the match/booking
          2. POST /v1/matches/{id}/players — adds the player name
        The first call ignores teams/players data, so we add the player
        separately via the dedicated addPlayer endpoint.
        start_time should be in UTC ISO format (as returned by availability).
        """
        if LOCAL_ONLY:
            return await self._create_booking_local(
                resource_id, start_time, duration, customer_name,
                customer_phone, slot_price, private_notes, payment_mode, source)
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return {"error": "No se pudo obtener token de manager Playtomic"}

        headers = {
            "Authorization": f"Bearer {self.tenant_token}",
            "Content-Type": "application/json",
            # Manager proxy requires these headers (intercepted from Manager UI)
            "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
            "x-authorization-scope": f"tenant:{TENANT_ID}",
        }

        # Calculate end_time from start + duration
        try:
            start_dt = datetime.fromisoformat(start_time)
            end_dt = start_dt + timedelta(minutes=duration)
            end_time = end_dt.strftime("%Y-%m-%dT%H:%M:%S")
        except (ValueError, TypeError):
            end_time = start_time  # fallback

        MANAGER_API = "https://manager.playtomic.io/api"

        # Detect sport from resource_id
        sport_id = self._resource_sports.get(resource_id, "PADEL")
        is_football = sport_id == "FOOTBALL7"
        # Padel: 2 per team × 2 = 4 players; Football 7: 7 per team × 2 = 14
        max_per_team = 7 if is_football else 2
        num_players = max_per_team * 2

        # Build player info for registration.
        # ALWAYS register as GUEST — this is the exact format captured from
        # the Manager UI and verified to produce bookings whose detail
        # panel opens correctly. Linking a numeric user_id as
        # merchant_player_id corrupts the booking (detail crashes with
        # "Something went wrong" in Manager).
        player_display_name = customer_name or "WhatsApp"
        timestamp_ms = int(time.time() * 1000)
        random_hex = uuid.uuid4().hex[:8]
        # Guest id format as STORED by Manager-created bookings:
        # guest:<tenant_id>:<timestamp_ms>:<hex> (4 parts, includes tenant)
        player_merchant_id = f"guest:{TENANT_ID}:{timestamp_ms}:{random_hex}"
        if customer_phone:
            phone_clean = customer_phone.lstrip("+").strip()
            player_display_name = f"{player_display_name} ({phone_clean[-10:]})"

        # ── Attempt 1: Create via Manager proxy — EXACT mirror of what the
        # Manager UI sends (captured 2026-07-20 from a real booking):
        #   POST /api/v1/matches
        #   {"visibility":"HIDDEN","is_playtomic_managed":false,
        #    "max_players_per_team":2,"description":null,
        #    "end_date":"2026-07-21T05:00Z","private_notes":null,
        #    "registration_info":{"payment_type":"SINGLE_PAYER",
        #      "registrations":[{"merchant_player_id":"guest:...","name":"X"},{},{},{}]},
        #    "resource_id":"...","sport_id":"PADEL",
        #    "start_date":"2026-07-21T03:30Z","tenant_id":"..."}
        # KEY: registrations must NOT carry price/paid — setting payment
        # fields manually triggers 403 MISSING_PERMISSIONS. The server
        # auto-calculates the price. Dates use minutes precision + Z.
        def _fmt_manager_date(iso_str: str) -> str:
            # "2026-07-20T19:30:00(Z)" → "2026-07-20T19:30Z"
            return iso_str.rstrip("Z")[:16] + "Z"

        start_date_z = _fmt_manager_date(start_time)
        end_date_z = _fmt_manager_date(end_time)

        # Registrations for SPLIT payment: each slot carries its share of
        # the price (padel 300/4 = 75 MXN each; football price/14).
        # This mirrors staff-created Split bookings, which show each
        # player's share and open correctly in the Manager.
        # ¿Entre cuántos se divide el cobro? (default: todos los lugares)
        split_count = num_players
        if players and 1 <= int(players) <= num_players:
            split_count = int(players)

        first_registration = {
            "merchant_player_id": player_merchant_id,
            "name": player_display_name,
        }

        if payment_mode == "single":
            # Pago único: formato SINGLE_PAYER capturado del Manager
            # (sin precios; el servidor autocalcula).
            payment_type = "SINGLE_PAYER"
            registrations = [first_registration] + [{} for _ in range(num_players - 1)]
        else:
            payment_type = "SPLIT"
            per_person = (f"{int(slot_price / split_count)} MXN"
                          if slot_price > 0 else None)
            if per_person:
                first_registration["price"] = per_person
            paying = [dict({"price": per_person}) if per_person else {}
                      for _ in range(split_count - 1)]
            empty = [{} for _ in range(num_players - split_count)]
            registrations = [first_registration] + paying + empty

        manager_payload = {
            "sport_id": sport_id,
            "tenant_id": TENANT_ID,
            "resource_id": resource_id,
            "start_date": start_date_z,
            "end_date": end_date_z,
            "visibility": "HIDDEN",
            "is_playtomic_managed": False,
            "max_players_per_team": max_per_team,
            "description": None,
            "private_notes": private_notes,
            # owner_id: bot bookings were stored with owner_id null, which
            # historically breaks the Manager detail panel. Set explicitly.
            "owner_id": self.user_id,
            "registration_info": {
                # SPLIT con precios por persona (como las divididas del staff)
                # o SINGLE_PAYER sin precios (pago único, autocalculado).
                "payment_type": payment_type,
                "registrations": registrations,
            },
        }

        self._last_booking_debug = {
            "when": datetime.utcnow().isoformat(),
            "resource_id": resource_id,
            "start": start_time,
            "sport": sport_id,
        }

        try:
            logger.info(f"Creating {sport_id} booking via Manager proxy: {resource_id} at {start_time}")
            r = await self.client.post(
                f"{MANAGER_API}/v1/matches",
                headers=headers,
                json=manager_payload,
            )
            logger.info(f"Manager proxy create: {r.status_code} {r.text[:500]}")
            self._last_booking_debug["attempt1_manager"] = f"{r.status_code}: {r.text[:200]}"

            # 401/403 → token stale or role-less. Full re-auth and retry once.
            if r.status_code in (401, 403):
                logger.warning(f"Manager create got {r.status_code} — full re-auth and retry")
                self.token = None
                self.tenant_token = None
                await self.login()
                await self.get_tenant_token()
                if self.tenant_token:
                    headers["Authorization"] = f"Bearer {self.tenant_token}"
                    r = await self.client.post(
                        f"{MANAGER_API}/v1/matches",
                        headers=headers,
                        json=manager_payload,
                    )
                    logger.info(f"Manager proxy create (retry): {r.status_code} {r.text[:500]}")
                    self._last_booking_debug["attempt1_retry"] = f"{r.status_code}: {r.text[:200]}"

            if r.status_code in (200, 201):
                match_data = r.json()
                match_id = match_data.get("match_id", match_data.get("matchId", ""))
                logger.info(f"Booking OK via Manager — match_id: {match_id}")
                self._last_booking_debug["result"] = f"OK match_id={match_id}"
                self._mirror_record(match_id, resource_id, start_time, duration,
                                    customer_name, customer_phone, slot_price,
                                    payment_mode, source, private_notes)
                return {"success": True, "booking": match_data, "match_id": match_id}
            else:
                logger.warning(f"Manager proxy create failed ({r.status_code}), falling back to public API")
        except Exception as e:
            logger.warning(f"Manager proxy create exception: {e}, falling back to public API")
            self._last_booking_debug["attempt1_exception"] = str(e)[:200]

        # ── Attempt 2: same endpoint, SINGLE_PAYER without prices ──
        # (exact captured mirror — known to create clickable bookings)
        match_payload = dict(manager_payload)
        match_payload["registration_info"] = {
            "payment_type": "SINGLE_PAYER",
            "registrations": [
                {"merchant_player_id": player_merchant_id, "name": player_display_name}
            ] + [{} for _ in range(num_players - 1)],
        }

        try:
            logger.info(f"Creating {sport_id} booking (SINGLE_PAYER fallback): {resource_id} at {start_time} for '{customer_name}'")
            r = await self.client.post(
                f"{MANAGER_API}/v1/matches",
                headers=headers,
                json=match_payload,
            )

            if r.status_code == 401:
                logger.info("Tenant token expired, refreshing...")
                self.tenant_token = None
                await self.login()
                await self.get_tenant_token()
                if self.tenant_token:
                    headers["Authorization"] = f"Bearer {self.tenant_token}"
                    r = await self.client.post(
                        f"{MANAGER_API}/v1/matches",
                        headers=headers,
                        json=match_payload,
                    )
                else:
                    return {"error": "No se pudo renovar el token de manager"}

            logger.info(f"SINGLE_PAYER fallback create: {r.status_code} {r.text[:500]}")
            self._last_booking_debug["attempt2_single_payer"] = f"{r.status_code}: {r.text[:200]}"

            if r.status_code in (200, 201):
                match_data = r.json()
                match_id = match_data.get("match_id", "")
                logger.info(f"Booking OK via SINGLE_PAYER fallback — match_id: {match_id}")
                self._last_booking_debug["result"] = f"OK (fallback) match_id={match_id}"
                self._mirror_record(match_id, resource_id, start_time, duration,
                                    customer_name, customer_phone, slot_price,
                                    payment_mode, source, private_notes)
                return {"success": True, "booking": match_data, "match_id": match_id}
            else:
                logger.error(f"Booking failed: {r.status_code} {r.text[:300]}")
                self._last_booking_debug["result"] = "FAILED both attempts"
                if "ALREADY_LOCKED" in r.text or r.status_code == 409:
                    return {"error": "slot_locked"}
                return {"error": f"Error al crear reserva: {r.status_code} - {r.text[:200]}"}

        except Exception as e:
            logger.error(f"Booking exception: {e}")
            self._last_booking_debug["attempt2_exception"] = str(e)[:200]
            self._last_booking_debug["result"] = "EXCEPTION"
            return {"error": f"Error de conexión: {e}"}

    async def _add_registration_info(
        self, match_id: str, headers: dict,
        player_merchant_id: str = "", player_name: str = ""
    ) -> None:
        """
        Try to add registrationInfo to a match so the Manager shows the
        Payment section with prices. Tries Manager proxy PATCH with
        camelCase payload (the format the Manager UI uses).
        """
        MANAGER_API = "https://manager.playtomic.io/api"

        # camelCase payload — matches what the Manager JS sends
        reg_payload = {
            "registrationInfo": {
                "paymentType": "SINGLE_PAYER",
                "registrations": [
                    {
                        "merchantPlayerId": player_merchant_id,
                        "name": player_name,
                    },
                    {"name": None},
                    {"name": None},
                    {"name": None},
                ],
            },
        }

        # Try Manager proxy PATCH (camelCase)
        try:
            logger.info(f"PATCH registrationInfo on {match_id} via Manager proxy")
            r = await self.client.patch(
                f"{MANAGER_API}/v1/matches/{match_id}",
                headers=headers,
                json=reg_payload,
            )
            logger.info(f"registrationInfo PATCH (Manager): {r.status_code} {r.text[:300]}")
            if r.status_code in (200, 204):
                logger.info(f"registrationInfo added OK via Manager proxy")
                return
        except Exception as e:
            logger.warning(f"registrationInfo PATCH (Manager) exception: {e}")

        # Try public API PATCH (snake_case)
        try:
            logger.info(f"PATCH registration_info on {match_id} via public API")
            r = await self.client.patch(
                f"{PLAYTOMIC_API}/v1/matches/{match_id}",
                headers=headers,
                json={
                    "registration_info": {
                        "payment_type": "SINGLE_PAYER",
                        "registrations": [
                            {
                                "merchant_player_id": player_merchant_id,
                                "name": player_name,
                            },
                        ],
                    },
                },
            )
            logger.info(f"registration_info PATCH (Public): {r.status_code} {r.text[:300]}")
            if r.status_code in (200, 204):
                logger.info(f"registration_info added OK via public API")
                return
        except Exception as e:
            logger.warning(f"registration_info PATCH (Public) exception: {e}")

        logger.warning(f"Could not add registrationInfo to match {match_id}")

    async def _search_customer_by_phone(
        self, headers: dict, phone: str
    ) -> dict | None:
        """
        Search for an existing customer in Playtomic by phone number.
        Uses GET /api/v2/users/suggestions/players (Manager proxy).
        This is the same endpoint the Manager UI uses in the Owner/Player
        search fields — it searches across name, phone, and email.
        Returns {user_id, full_name, phone, email} if found, else None.
        """
        MANAGER_API = "https://manager.playtomic.io/api"

        # Normalize phone: strip + and spaces, try different formats
        phone_clean = phone.lstrip("+").replace(" ", "").strip()

        # Try: last 10 digits first (more likely to match), then full number
        search_variants = []
        if len(phone_clean) > 10:
            search_variants.append(phone_clean[-10:])  # without country code
        search_variants.append(phone_clean)

        for search_term in search_variants:
            try:
                logger.info(f"Searching player by phone: '{search_term}'")
                r = await self.client.get(
                    f"{MANAGER_API}/v2/users/suggestions/players",
                    headers=headers,
                    params={
                        "tenant_id": TENANT_ID,
                        "filter": search_term,
                        "size": "5",
                    },
                )
                logger.info(f"Player search status={r.status_code} body={r.text[:300]}")
                if r.status_code == 200:
                    results = r.json()
                    if isinstance(results, list) and len(results) > 0:
                        # Use the first result — the API already does fuzzy matching
                        player = results[0]
                        result = {
                            "user_id": str(player.get("user_id", "")),
                            "full_name": player.get("full_name", ""),
                            "phone": player.get("phone", ""),
                            "email": player.get("email", ""),
                        }
                        logger.info(
                            f"Player found: '{result['full_name']}' "
                            f"user_id={result['user_id']}"
                        )
                        return result
                    else:
                        logger.info(f"No players found for '{search_term}'")
                else:
                    logger.warning(f"Player search returned {r.status_code}")
            except Exception as e:
                logger.warning(f"Player search exception: {e}")

        return None

    async def _add_player_to_match(
        self,
        match_id: str,
        headers: dict,
        customer_name: str = "",
        customer_phone: str = "",
    ) -> None:
        """
        Add a player to an existing match via POST /v1/matches/{id}/players.
        This makes the player name appear in Playtomic Manager's booking list.

        Flow:
          1. Search for existing customer by phone in Playtomic DB
          2. If found → use their user_id and full_name (links to real profile)
          3. If not found → create as guest with WhatsApp name + phone

        IMPORTANT: Uses the Manager API proxy (manager.playtomic.io/api) instead
        of the public API (api.playtomic.io) because the public API doesn't
        properly persist player data on matches.
        """
        MANAGER_API = "https://manager.playtomic.io/api"

        # Step 1: Try to find existing customer by phone
        existing_customer = None
        if customer_phone:
            existing_customer = await self._search_customer_by_phone(
                headers, customer_phone
            )

        if existing_customer and existing_customer.get("user_id"):
            # Use the real customer profile
            display_name = existing_customer["full_name"] or customer_name or "WhatsApp"
            player_id = existing_customer["user_id"]
            logger.info(
                f"Linking booking to existing customer: '{display_name}' "
                f"(user_id={player_id[:8]}...)"
            )
        else:
            # Fallback: create as guest with WhatsApp name + phone
            timestamp_ms = int(time.time() * 1000)
            random_hex = uuid.uuid4().hex[:8]
            player_id = f"guest:{timestamp_ms}:{random_hex}"
            display_name = customer_name or "WhatsApp"
            if customer_phone:
                phone_clean = customer_phone.lstrip("+").strip()
                display_name = f"{display_name} ({phone_clean[-10:]})"
            logger.info(f"No existing customer found, using guest: '{display_name}'")

        player_payload = {
            "name": display_name,
            "merchant_player_id": player_id,
            "team_id": "0",
        }

        # Try Manager API first (what the UI uses), fall back to public API
        endpoints = [
            (f"{MANAGER_API}/v1/matches/{match_id}/players", "Manager API"),
            (f"{PLAYTOMIC_API}/v1/matches/{match_id}/players", "Public API"),
        ]

        for url, label in endpoints:
            try:
                logger.info(f"Adding player '{display_name}' to match {match_id} via {label}")
                r = await self.client.post(url, headers=headers, json=player_payload)
                logger.info(f"Add player via {label}: status={r.status_code} body={r.text[:300]}")
                if r.status_code == 200:
                    logger.info(f"Player added OK to match {match_id} via {label}")
                    return  # Success
                else:
                    logger.warning(f"Add player via {label} returned {r.status_code}, trying next...")
            except Exception as e:
                logger.warning(f"Add player via {label} exception: {e}, trying next...")

        logger.warning(f"Could not add player to match {match_id} via any endpoint")

    async def add_guest_player(self, match_id: str, name: str,
                               phone: str = "") -> bool:
        """Agrega un COMPAÑERO a una reserva existente para que aparezca en
        el Manager de Playtomic. Siempre como guest con id de 4 partes
        (guest:{tenant}:{ts}:{hex}) — NUNCA ligar user_id numérico aquí
        (eso corrompe el detalle del Manager). Elige el equipo con lugar."""
        if LOCAL_ONLY:
            try:
                from api import customers
                return customers.add_guest(match_id, name, phone or "", added_by="bot")
            except Exception as e:
                logger.error(f"add_guest_player local failed: {e}")
                return False
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return False
        headers = {
            "Authorization": f"Bearer {self.tenant_token}",
            "Content-Type": "application/json",
            "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
            "x-authorization-scope": f"tenant:{TENANT_ID}",
        }
        # Equipo con espacio libre
        team_id = "0"
        try:
            m = await self.get_match(match_id)
            if m:
                sport = str(m.get("sport_id", "PADEL")).upper()
                max_per = 7 if "FOOT" in sport else 2
                teams = m.get("teams", []) or []
                sizes = {str(t.get("team_id", i)): len(t.get("players", []) or [])
                         for i, t in enumerate(teams)}
                for tid_ in ("0", "1"):
                    if sizes.get(tid_, 0) < max_per:
                        team_id = tid_
                        break
        except Exception as e:
            logger.warning(f"add_guest_player team pick: {e}")

        display = (name or "Invitado").strip()[:60]
        digits = "".join(c for c in (phone or "") if c.isdigit())[-10:]
        if digits:
            display = f"{display} ({digits})"
        guest_id = f"guest:{TENANT_ID}:{int(time.time() * 1000)}:{uuid.uuid4().hex[:8]}"
        payload = {"name": display, "merchant_player_id": guest_id,
                   "team_id": team_id}
        try:
            r = await self.client.post(
                f"{MANAGER_API}/v1/matches/{match_id}/players",
                headers=headers, json=payload)
            logger.info(f"add_guest_player {match_id}: {r.status_code} {r.text[:200]}")
            if r.status_code in (401, 403):
                self.token = None
                self.tenant_token = None
                await self.login()
                await self.get_tenant_token()
                headers["Authorization"] = f"Bearer {self.tenant_token}"
                r = await self.client.post(
                    f"{MANAGER_API}/v1/matches/{match_id}/players",
                    headers=headers, json=payload)
                logger.info(f"add_guest_player retry: {r.status_code}")
            return r.status_code in (200, 201)
        except Exception as e:
            logger.error(f"add_guest_player failed: {e}")
            return False

    # ─── LIST MATCHES (for admin/cleanup) ───
    async def get_match(self, match_id: str) -> dict | None:
        """Fetch a single match by id (for status checks)."""
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return None
        headers = {
            "Authorization": f"Bearer {self.tenant_token}",
            "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
            "x-authorization-scope": f"tenant:{TENANT_ID}",
        }
        try:
            r = await self.client.get(
                f"{MANAGER_API}/v1/matches/{match_id}", headers=headers,
            )
            if r.status_code == 200:
                return r.json()
        except Exception as e:
            logger.warning(f"get_match {match_id} failed: {e}")
        return None

    async def find_customer_matches(self, customer_phone: str) -> list[dict]:
        """Find UPCOMING matches belonging to a customer, matched by the
        phone digits embedded in the guest player name
        (bot bookings register players as 'Nombre (1234567890)').
        Returns [{match_id, start (UTC iso), resource_name}] sorted by date.
        """
        digits = customer_phone.lstrip("+").strip()[-10:]
        if not digits:
            return []

        if LOCAL_ONLY:
            try:
                from api import local_availability as la
                out = []
                for b in la.my_bookings(customer_phone, include_past=False):
                    start_utc = b["start_local"] - timedelta(hours=CLUB_UTC_OFFSET)
                    out.append({
                        "match_id": b["match_id"],
                        "start": start_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                        "resource_name": b["court"],
                    })
                out.sort(key=lambda x: x["start"])
                return out[:10]
            except Exception as e:
                logger.error(f"find_customer_matches local failed: {e}")
                return []

        matches = await self.list_matches()
        now_utc_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")
        found = []
        for m in matches:
            status = str(m.get("status", "")).upper()
            if "CANCEL" in status:
                continue
            start = m.get("start_date", "")
            if not start or start[:19] <= now_utc_iso:
                continue  # past or in progress
            names = []
            for t in m.get("teams", []):
                for p in t.get("players", []):
                    names.append(p.get("name") or "")
            if any(digits in n for n in names):
                found.append({
                    "match_id": m.get("match_id", ""),
                    "start": start,
                    "resource_name": m.get("resource_name", ""),
                })
        found.sort(key=lambda x: x["start"])
        return found[:10]

    async def list_matches(self, date_str: str = None) -> list:
        """List matches/bookings. If date_str given, filter to that local date.

        CONTRATO NOV-2026 (descifrado del Manager): /v1/matches sin ids de
        match/usuario EXIGE from_start_date y to_start_date (máx 31 días),
        size máx 200 y disable_price_calculation=true para size>20.
        Ya NO exige sport_id (devuelve todos los deportes). La paginación
        con 'page' SÍ funciona cuando hay rango. Los precios por jugador
        siguen viniendo en registration_info.
        """
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return []

        try:
            import asyncio as _aio

            # Ventanas de consulta (cada una ≤ 31 días):
            #  - con date_str: el día pedido ±1 (cubre el desfase UTC)
            #  - sin date_str: 35 días atrás → 55 días adelante (3 ventanas)
            if date_str:
                try:
                    base = datetime.fromisoformat(date_str)
                except ValueError:
                    base = datetime.utcnow()
                windows = [(base - timedelta(days=1), base + timedelta(days=2))]
            else:
                now = datetime.utcnow()
                windows = [
                    (now - timedelta(days=35), now - timedelta(days=5)),
                    (now - timedelta(days=5), now + timedelta(days=25)),
                    (now + timedelta(days=25), now + timedelta(days=55)),
                ]

            def _fmt(dt):
                return dt.strftime("%Y-%m-%dT%H:%M:%S")

            def _page_items(r):
                if r is None or r.status_code != 200:
                    return None
                data = r.json()
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    return data.get("matches", data.get("results", []))
                return []

            async def _fetch_window(w_from, w_to):
                collected, info = [], []
                for page in range(10):
                    try:
                        r = await self.client.get(
                            f"{PLAYTOMIC_API}/v1/matches",
                            headers={
                                "Authorization": f"Bearer {self.tenant_token}",
                                "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
                                "x-authorization-scope": f"tenant:{TENANT_ID}",
                            },
                            params={
                                "tenant_id": TENANT_ID,
                                "from_start_date": _fmt(w_from),
                                "to_start_date": _fmt(w_to),
                                "size": 200,
                                "page": page,
                                "disable_price_calculation": "true",
                                "sort": "start_date:desc",
                            },
                        )
                    except Exception as e:
                        logger.warning(f"List window p{page} failed: {e}")
                        info.append(f"p{page}:exc")
                        break
                    if r.status_code != 200:
                        info.append(f"p{page}:{r.status_code}")
                        if page == 0:
                            logger.warning(f"List window {r.status_code}: {r.text[:200]}")
                        break
                    items = _page_items(r) or []
                    info.append(f"p{page}:{len(items)}")
                    collected.extend(items)
                    if len(items) < 200:
                        break
                return collected, info

            results = await _aio.gather(*[_fetch_window(a, b) for a, b in windows])
            all_matches = []
            self._last_list_debug = {}
            for i, (items, info) in enumerate(results):
                self._last_list_debug[f"ventana{i}"] = ",".join(info)
                all_matches.extend(items)
            logger.info(f"List matches: {len(all_matches)} items "
                        f"({self._last_list_debug})")

            # Deduplicate by match_id
            seen = set()
            unique = []
            for m in all_matches:
                mid = m.get("match_id", "")
                if mid and mid not in seen:
                    seen.add(mid)
                    unique.append(m)

            # Client-side date filter if requested
            if date_str:
                offset_h = abs(CLUB_UTC_OFFSET)
                target = date.fromisoformat(date_str)
                next_day = target + timedelta(days=1)
                utc_start = datetime(target.year, target.month, target.day, offset_h, 0, 0)
                utc_end = datetime(next_day.year, next_day.month, next_day.day, offset_h, 0, 0)
                filtered = []
                for m in unique:
                    sd = m.get("start_date", m.get("start", ""))
                    if sd:
                        try:
                            match_dt = datetime.fromisoformat(sd.replace("Z", ""))
                            if utc_start <= match_dt < utc_end:
                                filtered.append(m)
                        except (ValueError, TypeError):
                            pass
                logger.info(f"Date filter {date_str}: {len(filtered)} of {len(unique)} matches")
                return filtered

            return unique
        except Exception as e:
            logger.error(f"List matches error: {e}")
            return []
    async def list_all_matches_raw(self) -> list:
        """List ALL matches without any filter. For finding test bookings."""
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return []

        try:
            r = await self.client.get(
                f"{PLAYTOMIC_API}/v1/matches",
                headers={"Authorization": f"Bearer {self.tenant_token}"},
                params={
                    "tenant_id": TENANT_ID,
                    "size": 500,
                },
            )
            logger.info(f"List ALL matches: {r.status_code}")
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    return data
                elif isinstance(data, dict):
                    return data.get("matches", data.get("results", []))
            return []
        except Exception as e:
            logger.error(f"List all matches error: {e}")
            return []

    async def search_bookings(self, date_str: str) -> dict:
        """Search for bookings using multiple Playtomic API endpoints.
        Tries /v1/matches, /v1/reservations, and tenant-scoped queries.
        """
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return {"error": "No auth"}

        headers = {"Authorization": f"Bearer {self.tenant_token}"}
        results = {}

        offset_h = abs(CLUB_UTC_OFFSET)
        target = date.fromisoformat(date_str)
        next_day = (target + timedelta(days=1)).isoformat()
        utc_start = f"{date_str}T{offset_h:02d}:00:00"
        utc_end = f"{next_day}T{offset_h:02d}:00:00"

        # Try multiple endpoints and param combinations
        queries = [
            ("matches_by_date", f"/v1/matches", {
                "tenant_id": TENANT_ID,
                "start_min": utc_start, "start_max": utc_end,
            }),
            ("matches_by_start_date", f"/v1/matches", {
                "tenant_id": TENANT_ID,
                "start_date_gte": utc_start, "start_date_lte": utc_end,
            }),
            ("reservations", f"/v1/tenants/{TENANT_ID}/reservations", {
                "start_min": utc_start, "start_max": utc_end,
            }),
            ("bookings", f"/v1/tenants/{TENANT_ID}/bookings", {
                "date": date_str,
            }),
            ("matches_tenant", f"/v1/tenants/{TENANT_ID}/matches", {
                "start_min": utc_start, "start_max": utc_end,
            }),
            ("calendar", f"/v1/tenants/{TENANT_ID}/calendar", {
                "date": date_str,
            }),
        ]

        for name, endpoint, params in queries:
            try:
                r = await self.client.get(
                    f"{PLAYTOMIC_API}{endpoint}",
                    headers=headers,
                    params=params,
                )
                status = r.status_code
                if status == 200:
                    data = r.json()
                    if isinstance(data, list):
                        results[name] = {"status": status, "count": len(data), "sample": str(data[:2])[:500]}
                    elif isinstance(data, dict):
                        results[name] = {"status": status, "keys": list(data.keys()), "sample": str(data)[:500]}
                    else:
                        results[name] = {"status": status, "type": str(type(data))}
                else:
                    results[name] = {"status": status, "error": r.text[:200]}
            except Exception as e:
                results[name] = {"error": str(e)}

        return results

    async def cancel_match(self, match_id: str) -> dict:
        """Cancel/delete a match by ID. Requires tenant auth."""
        if LOCAL_ONLY:
            try:
                from api import mirror
                mirror.mark_cancelled(match_id)
                return {"success": True, "match_id": match_id}
            except Exception as e:
                logger.error(f"cancel_match local failed: {e}")
                return {"error": str(e)[:150]}
        await self.ensure_tenant_auth()
        if not self.tenant_token:
            return {"error": "No tenant token"}

        headers = {
            "Authorization": f"Bearer {self.tenant_token}",
            "x-requested-with": "com.playtomic.manager 1.299.0+build.5655",
            "x-authorization-scope": f"tenant:{TENANT_ID}",
        }

        try:
            # Try DELETE first
            r = await self.client.delete(
                f"{PLAYTOMIC_API}/v1/matches/{match_id}",
                headers=headers,
            )
            logger.info(f"Cancel match {match_id}: {r.status_code} {r.text[:300]}")

            if r.status_code in (200, 204):
                try:
                    from api import mirror
                    mirror.mark_cancelled(match_id)
                except Exception:
                    pass
                return {"success": True, "match_id": match_id}

            # If DELETE doesn't work, try PATCH with cancellation
            r2 = await self.client.patch(
                f"{PLAYTOMIC_API}/v1/matches/{match_id}",
                headers={**headers, "Content-Type": "application/json"},
                json={"status": "CANCELLED"},
            )
            logger.info(f"Cancel (PATCH) match {match_id}: {r2.status_code} {r2.text[:300]}")

            if r2.status_code in (200, 204):
                try:
                    from api import mirror
                    mirror.mark_cancelled(match_id)
                except Exception:
                    pass
                return {"success": True, "match_id": match_id}

            return {"error": f"Cancel failed: DELETE={r.status_code}, PATCH={r2.status_code}"}
        except Exception as e:
            logger.error(f"Cancel match error: {e}")
            return {"error": str(e)}

    # ─── TENANT INFO ───
    async def get_tenant_info(self) -> dict:
        """Get club info from Playtomic."""
        await self.ensure_auth()
        try:
            r = await self.client.get(
                f"{PLAYTOMIC_API}/v1/tenants/{TENANT_ID}",
                headers=self._auth_headers(),
            )
            if r.status_code == 200:
                return r.json()
            return {}
        except:
            return {}


# Singleton
playtomic = PlaytomicClient()
