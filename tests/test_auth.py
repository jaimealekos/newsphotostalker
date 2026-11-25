"""Autenticación: hash de contraseñas y tokens de sesión."""

from app import auth


def test_password_roundtrip():
    stored = auth.hash_password("secreto123")
    assert stored.startswith("pbkdf2$")
    assert "secreto123" not in stored
    assert auth.verify_password("secreto123", stored)
    assert not auth.verify_password("otra", stored)
    assert not auth.verify_password("secreto123", "basura")


HASH = "pbkdf2$1$sal$abc"


def test_token_roundtrip(monkeypatch):
    monkeypatch.setattr(auth, "_secret", lambda: b"test-secret")
    token = auth.make_token(42, HASH, seconds=60)
    assert auth.token_user_id(token) == 42
    assert auth.verify_token(token, HASH) == 42


def test_token_tampered_or_expired(monkeypatch):
    monkeypatch.setattr(auth, "_secret", lambda: b"test-secret")
    token = auth.make_token(42, HASH, seconds=60)
    assert auth.verify_token(token.replace("42", "43", 1), HASH) is None

    expired = auth.make_token(42, HASH, seconds=-10)
    assert auth.verify_token(expired, HASH) is None

    assert auth.verify_token("no.es.un.token", HASH) is None
    assert auth.verify_token("", HASH) is None
    assert auth.token_user_id("") is None


def test_el_token_muere_si_cambia_la_contrasena(monkeypatch):
    """La firma va ligada al hash de la contraseña: con otro hash no vale."""
    monkeypatch.setattr(auth, "_secret", lambda: b"test-secret")
    token = auth.make_token(42, HASH, seconds=60)
    assert auth.verify_token(token, "pbkdf2$1$otra$def") is None
