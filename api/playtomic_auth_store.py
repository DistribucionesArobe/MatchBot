"""
MatchBot — Playtomic token store.

Playtomic añadió reCAPTCHA al login (dic 2026), así que el bot YA NO puede
iniciar sesión server-side con correo/contraseña. En su lugar guardamos un
par de tokens capturados UNA vez desde una sesión real del navegador:

  - refresh_token  (dura ~2 meses, Playtomic lo rota en cada uso)
  - access_token   (token de cliente, corto; sirve de "bearer" para el primer refresh)

El bot usa POST /auth/refresh para convertir esos tokens en un token con
permisos de Manager (tenant) y persiste aquí el refresh_token rotado para
que sobreviva a reinicios del servicio. Mientras el bot refresque antes de
que caduque, la cadena se mantiene viva sin volver a pedir contraseña.

Fila única (id=1) en la tabla playtomic_tokens.
"""
import logging
from datetime import datetime

from db.database import execute

logger = logging.getLogger("matchbot.playtomic_auth")


def ensure_table():
    execute("""
        CREATE TABLE IF NOT EXISTS playtomic_tokens (
            id INT PRIMARY KEY DEFAULT 1,
            refresh_token TEXT,
            access_token TEXT,
            updated_at TIMESTAMP DEFAULT NOW(),
            note TEXT
        )
    """)


def get_tokens() -> dict:
    """Devuelve {refresh_token, access_token, updated_at} o {} si no hay."""
    try:
        ensure_table()
        row = execute("SELECT refresh_token, access_token, updated_at FROM playtomic_tokens WHERE id=1",
                      fetch_one=True)
        return dict(row) if row else {}
    except Exception as e:
        logger.error(f"get_tokens failed: {e}")
        return {}


def save_tokens(refresh_token: str = None, access_token: str = None, note: str = None):
    """Guarda/actualiza los tokens (solo los que se pasen)."""
    try:
        ensure_table()
        cur = get_tokens()
        rt = refresh_token if refresh_token is not None else cur.get("refresh_token")
        at = access_token if access_token is not None else cur.get("access_token")
        execute("""
            INSERT INTO playtomic_tokens (id, refresh_token, access_token, updated_at, note)
            VALUES (1, %s, %s, NOW(), %s)
            ON CONFLICT (id) DO UPDATE
            SET refresh_token = EXCLUDED.refresh_token,
                access_token  = EXCLUDED.access_token,
                updated_at    = NOW(),
                note          = COALESCE(EXCLUDED.note, playtomic_tokens.note)
        """, [rt, at, note])
    except Exception as e:
        logger.error(f"save_tokens failed: {e}")
