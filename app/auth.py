"""Autenticación de newsphotostalker.

Usuarios con login/contraseña ("sin más seguridad" por diseño: nada de 2FA,
ni límites de intentos) y sesión mediante cookie firmada con HMAC.

- Las contraseñas se guardan como PBKDF2-SHA256 (nunca en claro).
- La cookie lleva ``user_id.expira.firma``; la firma usa un secreto que se
  autogenera la primera vez en ``data_dir/secret.key`` y, además, el hash de
  la contraseña del usuario. Así, cambiar la contraseña invalida de golpe
  todas las cookies emitidas antes (todas las sesiones, en cualquier
  navegador), sin guardar ninguna lista de sesiones en la base.
- "Recordar sesión": cookie persistente de larga duración. Sin marcar, la
  cookie muere al cerrar el navegador (y el token caduca en horas).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from .config import get_settings

COOKIE_NAME = "ps_session"
PBKDF2_ITERATIONS = 200_000
REMEMBER_DAYS = 365          # con "recordar sesión"
SESSION_HOURS = 24           # sin "recordar sesión" (la cookie además es de sesión)


# --- contraseñas -----------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _scheme, iters, salt, hexhash = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iters))
        return hmac.compare_digest(dk.hex(), hexhash)
    except Exception:
        return False


# --- tokens de sesión ------------------------------------------------------
def _secret() -> bytes:
    path = get_settings().data_dir / "secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32))
    return path.read_text().strip().encode()


def _firma(payload: str, password_hash: str) -> str:
    # El hash de la contraseña entra en la clave: si cambia, ninguna firma
    # antigua vuelve a cuadrar.
    clave = _secret() + b"|" + password_hash.encode()
    return hmac.new(clave, payload.encode(), hashlib.sha256).hexdigest()


def make_token(user_id: int, password_hash: str, *, seconds: int) -> str:
    expires = int(time.time()) + seconds
    payload = f"{user_id}.{expires}"
    return f"{payload}.{_firma(payload, password_hash)}"


def token_user_id(token: str) -> int | None:
    """El user_id que DICE llevar el token, sin comprobar nada.

    Solo sirve para saber qué usuario cargar; la validez la decide
    :func:`verify_token` con el hash de contraseña de ese usuario.
    """
    try:
        uid, _expires, _sig = token.split(".")
        return int(uid)
    except Exception:
        return None


def verify_token(token: str, password_hash: str) -> int | None:
    """Devuelve el user_id si el token es válido, no ha caducado y se emitió
    con la contraseña actual (``password_hash``)."""
    try:
        uid, expires, sig = token.split(".")
        good = _firma(f"{uid}.{expires}", password_hash)
        if not hmac.compare_digest(sig, good):
            return None
        if int(expires) < time.time():
            return None
        return int(uid)
    except Exception:
        return None
