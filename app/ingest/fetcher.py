"""Low-level page/image fetcher built on the system ``curl`` binary.

Why curl and not httpx/requests: gettyimages.com sits behind CloudFront bot
protection that consistently walls Python HTTP clients (tested: httpx with
HTTP/1.1 and HTTP/2 and exact browser headers, curl_cffi) while the system
curl binary is consistently allowed. curl also picks up the standard proxy
environment (HTTPS_PROXY) and the system CA store with zero configuration,
which keeps this working in managed/proxied environments.

El User-Agent ya no es una constante congelada: ``current_user_agent`` consulta
como mucho una vez por semana la API de versiones de Google y, sin red, estima
la versión por calendario. Solo se reintentan los fallos SIN respuesta (timeout)
y los 5xx: un 429/403 no se repite aquí —eso es cosa de la escalera de retroceso
por agencia del runner—.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .._vendor.webstalker import classify, headers as ua
from ..config import get_settings

log = logging.getLogger("fetcher")

#: Caché de la versión de Chrome resuelta, dentro de ``data_dir``.
CHROME_CACHE_FILE = "chrome_version.json"

#: Sin red, el User-Agent estimado se recuerda en proceso durante esta ventana:
#: así no se golpea la API de Google (ni se repite el aviso) en cada fetch.
ESTIMATED_UA_TTL_S = 3600
_estimated_ua: str | None = None
_estimated_ua_until: datetime | None = None


class FetchError(RuntimeError):
    def __init__(
        self,
        url: str,
        status: int | None,
        detail: str = "",
        retry_after: str | None = None,
    ):
        self.url = url
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"fetch failed ({status}) for {url} {detail}".strip())


def current_user_agent() -> str:
    """User-Agent de Chrome al día: caché semanal, API de Google o estimado.

    Sin caché fresca hace UNA consulta a la API de versiones (la petición la
    pone el propio curl, con el UA estimado para no recursar); si falla, cae al
    calendario. Ese estimado se memoiza en proceso una hora: sin red no tiene
    sentido volver a pedir a Google en cada fetch ni repetir el aviso.
    """
    global _estimated_ua, _estimated_ua_until
    ahora = datetime.now(timezone.utc)
    if (
        _estimated_ua is not None
        and _estimated_ua_until is not None
        and ahora < _estimated_ua_until
    ):
        return _estimated_ua

    cache = Path(get_settings().data_dir) / CHROME_CACHE_FILE
    resolucion = ua.resolve_chrome_major(cache, _fetch_chrome_versions, ahora)
    if resolucion.error:
        log.warning(
            "no se pudo consultar la versión de Chrome (%s); se usa la estimada %s",
            resolucion.error,
            resolucion.major,
        )
        _estimated_ua = ua.chrome_user_agent(resolucion.major)
        _estimated_ua_until = ahora + timedelta(seconds=ESTIMATED_UA_TTL_S)
        return _estimated_ua

    # Resolución buena: se olvida el estimado para que un fallo futuro consulte.
    _estimated_ua = None
    _estimated_ua_until = None
    return ua.chrome_user_agent(resolucion.major)


def _fetch_chrome_versions(url: str) -> str:
    """Pide la API de Google con el UA estimado; sin reintentos ni recursión."""
    estimado = ua.chrome_user_agent(
        ua.estimate_chrome_major(datetime.now(timezone.utc).date())
    )
    return fetch(url, timeout=15, retries=0, user_agent=estimado).decode(
        "utf-8", errors="replace"
    )


def fetch(
    url: str,
    *,
    timeout: int = 40,
    retries: int = 2,
    headers: dict | None = None,
    method: str = "GET",
    data: str | None = None,
    user_agent: str | None = None,
    proxy: str | None = None,
) -> bytes:
    """Fetch a URL, returning the body bytes. Raises FetchError on failure.

    ``proxy``: URL http(s) de un proxy por el que sale la petición; None usa la
    conexión directa (o el HTTPS_PROXY del entorno, como siempre en curl).
    """
    cmd = [
        "curl",
        "--silent",
        "--show-error",
        "--location",
        "--max-time", str(timeout),
        "--user-agent", user_agent or current_user_agent(),
        "--write-out", "\n%{http_code}\n%header{retry-after}",
    ]
    if proxy:
        cmd += ["--proxy", proxy]
    if method != "GET":
        cmd += ["--request", method]
    if data is not None:
        cmd += ["--data", data]
    for key, value in (headers or {}).items():
        cmd += ["--header", f"{key}: {value}"]
    cmd.append(url)

    last_exc: Exception | None = None
    for _ in range(retries + 1):
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
        except subprocess.TimeoutExpired:
            last_exc = FetchError(url, None, "timeout")
            continue
        # Sin stdout no hay write-out: el motivo está en el stderr de curl.
        detalle = (
            proc.stderr[:200].decode("utf-8", errors="replace").strip()
            if not proc.stdout
            else ""
        )
        body, status, retry_after = _split_response(proc.stdout)
        if status == 200 and body:
            return body
        last_exc = FetchError(url, status, detail=detalle, retry_after=retry_after)
        # Un 429/403/404 es una respuesta clara y repetirla hace daño. Lo
        # transitorio (sin respuesta, 5xx), un 200 con el cuerpo vacío y un 3xx
        # que curl no pudo seguir sí merecen otro golpe.
        if not _reintentable(status, body):
            break
    raise last_exc if last_exc else FetchError(url, None)


def _reintentable(status: int, body: bytes) -> bool:
    """¿Merece otro intento interno el fetcher?

    Solo lo que puede arreglarse solo: fallo transitorio (sin respuesta, 408,
    5xx), un 3xx final que curl no siguió, y un 200 con el cuerpo vacío.
    """
    if status == 200 and not body:
        return True
    return classify.classify_status(status) in (
        classify.Outcome.TRANSIENT,
        classify.Outcome.REDIRECT,
    )


def _split_response(out: bytes) -> tuple[bytes, int, str | None]:
    """Separa cuerpo, código y ``Retry-After`` del ``--write-out`` final.

    El formato pedido a curl termina en dos líneas: ``<código>`` y la cabecera
    ``Retry-After`` (vacía si no vino). Se tolera que falte esa segunda línea
    —formato anterior o curl que no la pedía— y que un curl sin soporte para
    ``%header{...}`` imprima el marcador tal cual: en ambos casos queda ``None``.
    """
    partes = out.rsplit(b"\n", 2)
    retry: str | None = None
    if len(partes) == 3:
        body, codigo, cola = partes
        retry = cola.decode(errors="replace").strip() or None
    elif len(partes) == 2:
        body, codigo = partes
    else:
        # Sin el write-out esperado no se puede saber qué pasó: se trata como
        # fallo transitorio para que la política decida.
        return out, 0, None
    if retry and retry.startswith("%header{"):
        # curl viejo que no soporta %header{...} e imprime el marcador literal.
        retry = None
    try:
        status = int(codigo.decode(errors="replace").strip() or 0)
    except ValueError:
        status = 0
    return body, status, retry


def fetch_text(url: str, **kwargs) -> str:
    return fetch(url, **kwargs).decode("utf-8", errors="replace")
