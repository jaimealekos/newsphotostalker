"""Cambiar la contraseña desde el panel cierra todas las sesiones.

Antes, la cookie solo se firmaba con el secreto del servidor: cambiar la
contraseña dejaba vivas las sesiones abiertas en otros navegadores (y la propia).
Ahora la firma incluye el hash de la contraseña, y cambiarla las mata todas.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import auth, services
from app.database import Base
from app.main import change_password, current_user, login
from app.models import User


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(auth, "_secret", lambda: b"test-secret")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sesion = sessionmaker(bind=engine, expire_on_commit=False)()
    sesion.add(User(username="ana", password_hash=auth.hash_password("vieja")))
    sesion.commit()
    yield sesion
    sesion.close()


def _usuario(db) -> User:
    return db.query(User).one()


def _cookie_de_login(db, clave: str) -> str:
    """Hace login de verdad (la ruta) y devuelve el valor de la cookie."""
    respuesta = login(db=db, username="ana", password=clave, remember="on")
    cabecera = respuesta.headers["set-cookie"]
    assert cabecera.startswith(auth.COOKIE_NAME + "="), cabecera
    return cabecera.split(";", 1)[0].split("=", 1)[1]


def _peticion(cookie: str):
    return SimpleNamespace(cookies={auth.COOKIE_NAME: cookie})


def test_cambiar_la_contrasena_cierra_todas_las_sesiones(db):
    # Dos navegadores con sesión abierta.
    portatil = _cookie_de_login(db, "vieja")
    movil = _cookie_de_login(db, "vieja")
    assert current_user(_peticion(portatil), db) is not None
    assert current_user(_peticion(movil), db) is not None

    respuesta = change_password(
        db=db, user=_usuario(db), actual="vieja", nueva="nueva", repetida="nueva"
    )

    # A entrar de nuevo, con la cookie de este navegador borrada...
    assert respuesta.status_code == 303
    assert respuesta.headers["location"] == "/login?cambiada=1"
    borrado = respuesta.headers["set-cookie"].lower()
    assert auth.COOKIE_NAME in borrado and "max-age=0" in borrado
    # ...y ninguna de las cookies anteriores vale ya, en ningún navegador.
    assert current_user(_peticion(portatil), db) is None
    assert current_user(_peticion(movil), db) is None

    # Con la nueva se entra; con la vieja, no.
    assert current_user(_peticion(_cookie_de_login(db, "nueva")), db) is not None
    fallo = login(db=db, username="ana", password="vieja", remember="on")
    assert fallo.headers["location"] == "/login?error=1"


@pytest.mark.parametrize(
    "actual, nueva, repetida, motivo",
    [
        ("mala", "nueva", "nueva", "actual"),
        ("vieja", "", "", "vacía"),
        ("vieja", "nueva", "otra", "coinciden"),
    ],
)
def test_si_no_se_puede_cambiar_no_cambia_nada(db, actual, nueva, repetida, motivo):
    cookie = _cookie_de_login(db, "vieja")
    antes = _usuario(db).password_hash

    respuesta = change_password(
        db=db, user=_usuario(db), actual=actual, nueva=nueva, repetida=repetida
    )

    assert respuesta.headers["location"].startswith("/settings?clave=")
    assert "set-cookie" not in respuesta.headers
    assert _usuario(db).password_hash == antes
    assert current_user(_peticion(cookie), db) is not None   # la sesión sigue


def test_cambiar_el_nombre_no_toca_la_contrasena(db):
    cookie = _cookie_de_login(db, "vieja")
    services.update_user(db, _usuario(db), "ana2")
    assert _usuario(db).username == "ana2"
    assert current_user(_peticion(cookie), db) is not None
