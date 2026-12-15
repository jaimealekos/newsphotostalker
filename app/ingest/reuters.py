"""Reuters Connect adapter (browser-driven).

VERIFIED AGAINST THE LIVE SERVICE (2026-10) with a manually established session.
Reuters Connect requires a real login and is protected by a DataDome bot-wall,
so this adapter drives a headed, logged-in Chromium profile (see
:mod:`.live_base`). The verified contract:

* Login: la búsqueda NO lo intenta, a propósito. El perfil persistente guarda la
  sesión, que un humano establece a mano (scripts/login_reuters.py abre un
  navegador normal para pasar DataDome). Teclear la contraseña contra
  auth.thomsonreuters.com hace que Reuters contabilice intentos fallidos y
  bloquee la cuenta por IP (pasó en 08-2026). Solo el keep-alive, si
  ``reuters_autologin`` está activo, lo intenta una vez por caída (ver
  reuters_autologin.py). Si no hay sesión viva, login() falla limpiamente y pide
  el login manual.
* Web nueva de Next.js (estrenada el 01-10-2026). Búsqueda solo de fotos:
  https://www.reutersconnect.com/app/feed/pictures?query=<q>, más reciente
  primero. Es texto libre: ``search-scope`` se ignora y MEZCLA otros fotógrafos,
  así que el filtro por autor se aplica después (solo para kind="photographer").
* Tarjetas: ``[data-testid="feed-asset-card"]`` (60 por tanda), y el botón para
  paginar es el texto exacto «Load more». Las tandas se AÑADEN: ya no hay lista
  virtualizada.
* Los datos de cada foto no están en el DOM de la tarjeta sino en el payload RSC
  de Next. La primera tanda va en el HTML, en scripts
  ``self.__next_f.push([1,"<trozo>"])``; las siguientes llegan como cuerpo RSC
  (``text/x-component``) de un POST a la propia URL que dispara «Load more». En
  ese texto cada foto es un objeto JSON que empieza por ``{"uri":"tag:reuters``:
  ``versionedUri`` es el external_id (mismo formato que ya se guardaba),
  ``headline`` el título, ``byline`` el fotógrafo, ``createdDateTime`` la fecha
  UTC y ``thumbnailUrlLarge`` la miniatura de 640; ``previewUrl`` lleva marca de
  agua y NO se usa.
* Preview images live on cdn1.agency.thomsonreuters.com and require a
  reutersconnect.com Referer to download (handled by the base download()).

Resolución (verificado 08-2026): **640 es el máximo**, y no hay forma de subir.
La URL de la tarjeta lleva el tamaño en la RUTA
(``/preview/<newsml>/<binary>/640x640?...``) y la firma de CloudFront cubre ese
tramo, así que pedirle 1024 o 2048 devuelve 403. La ficha del ítem publica una
ruta ``/watermark/…/800x800``, pero va SIN firmar y responde 403 incluso desde
dentro de la propia página con la sesión iniciada; las de 800 firmadas no
existen, y la ficha misma solo llega a mostrar imágenes de 640. Por eso el
adaptador no abre la ficha: sería tiempo perdido.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote_plus, urlsplit, urlunsplit

from dateutil import parser as dateparser

from .base import RawAsset
from . import reuters_bloqueo
from .live_base import BloqueoIpError, LiveAdapter, LiveAdapterError, SinSesionError

log = logging.getLogger("reuters")

AGENCY = "reuters"

#: Página de inicio con sesión; es a donde se recarga para confirmar una caída.
ALL_URL = "https://www.reutersconnect.com/all"

# Web nueva (Next.js, 01-10-2026): búsqueda solo de fotos, texto libre y orden
# más reciente primero. La query va con quote_plus, no con quote.
SEARCH_URL = "https://www.reutersconnect.com/app/feed/pictures?query={q}"

#: Cuánto se espera a que una redirección por el login o el servidor de auth
#: vuelva sola a Reuters Connect. Pasado ese plazo se recarga a mano.
ESPERA_REDIRECCION_MS = 15000

#: La misma espera que usa :meth:`ReutersAdapter.login` tras cargar la página.
ESPERA_TRAS_RECARGA_MS = 4000

#: Grano del bucle que vigila la redirección: cada cuánto se vuelve a mirar la
#: URL mientras el login/auth devuelve la página sola.
PASO_ESPERA_REDIRECCION_MS = 250

#: Marcador del CAPTCHA de DataDome: el iframe que una página normal no incrusta.
MARCADOR_CAPTCHA = "geo.captcha-delivery.com"

# Bloqueo de IP de DataDome (visto el 31-10-2026). A diferencia del
# captcha, nadie puede pasarlo. Dos huellas, cualquiera basta: el iframe de
# captcha-delivery.com con ``t=bv`` en la query (``t=fe`` es el captcha
# resoluble y NO cuenta), y el texto de la página, que sale en español o inglés
# según el idioma del navegador.
DOMINIO_DATADOME = "captcha-delivery.com"
PARAMETRO_TIPO = "t"
TIPO_BLOQUEO = "bv"
TEXTOS_BLOQUEO = ("restringido temporalmente", "temporarily restricted")
# Caracteres como mucho del cuerpo de un marco para fiarse de su texto. La
# página de bloqueo del 31-10-2026 tenía unos 400 (contados en la captura).
MAX_TEXTO_BLOQUEO = 3000
# Caracteres a partir de los cuales la página principal trae contenido propio
# (un formulario, una rejilla) y no es el muro. La del muro solo envuelve el
# marco de DataDome (casi vacía); el login de Reuters tenía 1221 el 15-12-2026.
MIN_TEXTO_PAGINA_PROPIA = 200
#: Plazo para leer el texto de un marco: el diagnóstico no debe colgar la búsqueda.
ESPERA_TEXTO_MARCO_MS = 2000

CARD = '[data-testid="feed-asset-card"]'
# Botón de paginar: texto visible exacto «Load more». Las tandas se AÑADEN (la
# lista ya no está virtualizada), así que basta con ir leyendo lo nuevo.
LOAD_MORE = "Load more"
# Prefijo de la URL a la que Next manda el POST de «Load more» (cuerpo RSC).
FEED_URL_PREFIX = "https://www.reutersconnect.com/app/feed"
# Tope de pulsaciones de "Load more" (evita bucles en consultas muy prolíficas).
# ~60 resultados por tanda: 60 tandas ≈ 3600 resultados.
MAX_LOAD_MORE_CLICKS = 60


class ReutersAdapter(LiveAdapter):
    agency = AGENCY
    requires_login = True

    def __init__(self, settings, credentials):
        super().__init__(settings, credentials)
        #: Última URL de login/auth vista al confirmar una caída, sin query. La
        #: lleva el aviso para poder distinguir la caída real del paso fugaz por
        #: el servidor de auth (24-10-2026: dos avisos con la sesión viva).
        self.url_caida: str | None = None

    def login(self) -> None:
        page = self.page
        page.goto(ALL_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(ESPERA_TRAS_RECARGA_MS)
        # ¿Ya hay sesión en el perfil persistente? Es el caso normal.
        if self._looks_logged_in():
            return

        # La web pasa un momento por el login o por auth.thomsonreuters.com al
        # renovar el token. Antes de dar la sesión por muerta se le da tiempo a
        # volver sola, y si no vuelve se recarga la home: un solo vistazo no
        # basta para mandar a un humano a rehacer el login (24-10-2026).
        if not self.confirma_caida():
            return

        # A partir de aquí la búsqueda NO intenta el login, nunca. Reuters
        # contabiliza cada intento fallido de inicio de sesión y bloquea la cuenta
        # por IP: pasó en 08-2026 cuando el re-login automático —teclear
        # email+contraseña contra el muro DataDome— se repetía desde cada búsqueda.
        # El único que lo intenta es el keep-alive (reuters_autologin, si está
        # activo), una vez por caída. Si no, la sesión se establece a mano desde
        # «ajustes → iniciar sesión en Reuters» (login_reuters.bat /
        # python -m scripts.login_reuters). Sin sesión viva, la búsqueda falla
        # limpiamente.
        from .reuters_login import instrucciones_login  # aquí dentro: ciclo de imports

        raise SinSesionError(
            f"no hay sesión de Reuters viva{self._coletilla_duracion()}. "
            f"Vista en {self.url_caida}. "
            f"{instrucciones_login()} {self._frase_login()}"
        )

    def _frase_login(self) -> str:
        """Última frase del error de sesión: qué pasa con el login automático."""
        if self.settings.reuters_autologin:
            return "El keep-alive intentará rehacerla una vez."
        return "El login no se automatiza: Reuters bloquea la cuenta si se intenta."

    def _coletilla_duracion(self) -> str:
        """« (la sesión aguantó 8.7 días)», o nada si no se sabe.

        Cuánto vive una sesión de Reuters no es público, y solo se aprende
        midiéndolo: cada aviso de sesión muerta que lleva el dato acerca el día
        en que podamos avisar ANTES de que caduque. El camino del keep-alive ya
        lo decía; este —el login y la búsqueda, por donde sale el aviso que
        acaba leyendo un humano— salía sin él, justo el dato que su propia
        postdata pide.
        """
        from .keepalive import dias_desde_login_humano  # aquí dentro: evita el ciclo

        dias = dias_desde_login_humano(self.settings)
        return f" (la sesión aguantó {dias:.1f} días)" if dias is not None else ""

    def open(self) -> None:
        """Abre el navegador, salvo con la pausa por bloqueo de IP activa.

        Es la puerta de las búsquedas: con la IP bloqueada, cada visita puede
        alargar el bloqueo, así que ni se lanza el navegador.
        """
        hasta = reuters_bloqueo.activo(self.settings)
        if hasta is not None:
            raise BloqueoIpError(reuters_bloqueo.frase_pausa(hasta))
        super().open()

    def bloqueo_ip(self) -> bool:
        """True si la página actual es el bloqueo de IP de DataDome (no un captcha).

        Huellas por marco: la URL ``captcha-delivery.com`` con ``t=bv`` o el
        texto «restringido temporalmente» / «temporarily restricted». Un marco
        que falla al leerse no cuenta como bloqueo; se pasa al siguiente.

        Solo cuenta si la página PRINCIPAL es el muro: o ella misma lleva la
        huella, o no trae contenido propio. El login de Reuters incrusta un marco
        ``t=bv`` con ese texto encima de su formulario, servido con normalidad,
        incluso desde una IP limpia que nunca había visitado Reuters (comprobado
        el 15-12-2026 desde otra IP): eso es sesión caída con DataDome sobre el
        formulario, no la IP del servidor bloqueada.
        """
        try:
            marcos = list(self.page.frames)
            principal = self.page.main_frame
        except Exception as exc:  # noqa: BLE001 - sin marcos legibles no se inventa un bloqueo
            log.warning("Reuters: no se pudieron leer los marcos de la página: %s", exc)
            return False
        if _marco_bloqueado(principal):
            log.warning("Reuters: bloqueo de IP en la página principal (%s)", _url_sin_query(self.page.url))
            return True
        if _tiene_contenido_propio(principal):
            return False
        for marco in marcos:
            if marco is not principal and _marco_bloqueado(marco):
                log.warning(
                    "Reuters: bloqueo de IP en un marco (%s) de una página sin contenido propio (%s)",
                    _url_sin_query(marco.url), _url_sin_query(self.page.url),
                )
                return True
        return False

    def _looks_logged_in(self) -> bool:
        return "/login" not in self.page.url and "auth.thomsonreuters.com" not in self.page.url

    def confirma_caida(self) -> bool:
        """Confirma en la propia página que la sesión está caída de verdad.

        Se llama SOLO cuando :meth:`estado_sesion` acaba de dar ``"caida"``.
        Reuters pasa un momento por el login o por el servidor de auth al
        renovar el token, y un solo vistazo tomaba ese tránsito por una sesión
        muerta: el 24-10-2026 saltaron dos avisos con la sesión viva. Aquí se
        espera a que vuelva sola; si no vuelve, se recarga la home y se vuelve a
        clasificar.

        True = caída confirmada; False = la sesión seguía viva. Sirve igual para
        ``login()`` (¿lanzo el error o vuelvo?) y para ``_sin_tarjetas()``.
        """
        page = self.page
        try:
            self.url_caida = _url_sin_query(page.url)
            if self._espera_redireccion():
                return False
            page.goto(ALL_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(ESPERA_TRAS_RECARGA_MS)
            if self.estado_sesion() != "caida":
                return False
            # Sigue en el login: la URL que se lleva el aviso es esta última.
            self.url_caida = _url_sin_query(page.url)
            return True
        except Exception as exc:  # noqa: BLE001 - sin diagnóstico no se inventa vida
            log.warning("Reuters: no se pudo confirmar la caída de la sesión: %s", exc)
            return True

    def _espera_redireccion(self) -> bool:
        """True si la página vuelve sola a una URL con sesión dentro del plazo."""
        vueltas = max(1, ESPERA_REDIRECCION_MS // PASO_ESPERA_REDIRECCION_MS)
        for _ in range(vueltas):
            if self._looks_logged_in():
                return True
            self.page.wait_for_timeout(PASO_ESPERA_REDIRECCION_MS)
        return self._looks_logged_in()

    def _datadome_challenge(self) -> bool:
        """True si la página actual lleva el CAPTCHA de DataDome.

        El marcador es el iframe del captcha (geo.captcha-delivery.com), que
        una página normal no incrusta jamás. No vale buscar «captcha-delivery»
        a secas: el tag de vigilancia de DataDome puede venir del mismo dominio
        en páginas perfectamente sanas, y daría challenge donde no lo hay.
        """
        try:
            return MARCADOR_CAPTCHA in (self.page.content() or "").lower()
        except Exception:  # noqa: BLE001
            return False

    def estado_sesion(self) -> str:
        """Clasifica la página actual: "viva", "challenge" o "caida".

        El orden lo dictaron dos sorpresas comprobadas en vivo:

        * Estar en el login MANDA. La propia página de login puede venir con el
          captcha de DataDome encima (visto en 08-2026: /login con el iframe de
          geo.captcha-delivery), y eso no la convierte en un muro transitorio:
          si Reuters te ha mandado al login, la sesión no está, y hay que
          decirlo — «challenge» aquí taparía la única avería que exige humano.
        * Con URL de logueado, el contenido decide. DataDome sirve su
          interstitial EN LA MISMA URL (un 401 deja page.url intacta), así que
          fiarse de la URL tomaría el muro por una sesión sana y anotaría
          éxitos falsos.
        """
        if not self._looks_logged_in():
            return "caida"
        if self._datadome_challenge():
            return "challenge"
        return "viva"

    def search(self, *, kind, query, since, limit=100):
        url = SEARCH_URL.format(q=quote_plus(query))
        self.page.goto(url, wait_until="domcontentloaded")
        try:
            self.page.wait_for_selector(CARD, timeout=self.settings.playwright.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise self._sin_tarjetas(url, exc) from exc
        self.page.wait_for_timeout(1200)

        since_aware = _aware(since) if since is not None else None
        # TODOS los ítems leídos: el cursor lo marca el feed entero, no solo las
        # fotos que pasan el filtro de autor.
        collected: dict[str, RawAsset] = {}
        pendiente: list[str] = []  # tandas RSC recibidas y aún sin leer
        primera = True
        dry = 0
        # Orden newest-first: paramos al rebasar el cursor (since) o al reunir
        # 'limit' resultados nuevos del autor buscado.
        for step in range(MAX_LOAD_MORE_CLICKS + 1):
            textos = pendiente
            pendiente = []
            if primera:
                textos = [_rsc_del_html(self.page.content()), *textos]
                primera = False

            agregados = 0
            for texto in textos:
                for item in _items_del_rsc(texto):
                    asset = _item_a_asset(item, kind, query)
                    if asset is None or asset.external_id in collected:
                        continue
                    collected[asset.external_id] = asset
                    agregados += 1

            if since_aware is not None and self._reaches_cursor(collected, since_aware):
                break
            if len(self._nuevas(collected, since_aware, kind, query)) >= limit:
                break
            if step > 0 and agregados == 0:
                dry += 1
                if dry >= 2:  # dos tandas sin novedades: fin de resultados
                    break
            else:
                dry = 0

            if step >= MAX_LOAD_MORE_CLICKS:  # no habrá otra vuelta: no pulsar
                break
            try:
                btn = self.page.get_by_text(LOAD_MORE, exact=True)
                btn.wait_for(timeout=6000)
            except Exception:  # noqa: BLE001 - no hay más botón: fin de resultados
                break
            try:
                # La tanda llega como POST a la propia URL; se espera la
                # respuesta en vez de dormir un tiempo fijo.
                with self.page.expect_response(_es_respuesta_feed, timeout=6000) as espera:
                    btn.scroll_into_view_if_needed()
                    btn.click()
            except Exception:  # noqa: BLE001 - no llegó tanda: cuenta como sin novedades
                continue
            try:
                pendiente.append(espera.value.text())
            except Exception as exc:  # noqa: BLE001 - cuerpo RSC ilegible
                raise LiveAdapterError(
                    f"Reuters: no se pudo leer la tanda RSC de {espera.value.url}: {exc}"
                ) from exc

        assets = self._nuevas(collected, since_aware, kind, query)
        assets.sort(
            key=lambda a: a.captured_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        return assets[:limit]

    def _sin_tarjetas(self, url: str, exc: Exception) -> LiveAdapterError:
        """Construye el error de «no hay tarjetas» DICIENDO cuál de los tres es.

        Los tres avisos idénticos del 27-08-2026 («no result cards at … Timeout
        45000ms») no permitían distinguir la única avería que exige un humano —la
        sesión caducada— del muro de DataDome servido en la propia URL de
        búsqueda, ni de una página logueada que sencillamente no pinta nada. Aquí
        se clasifica ANTES de reventar: cada caso sale con su nombre, con su
        reintentable y, cuando toca, con los días que aguantó la sesión.
        """
        if self.bloqueo_ip():
            # Antes que nada: ni confirmar caída ni diagnóstico, que son más visitas.
            return reuters_bloqueo.error_por_bloqueo(self.settings, "búsqueda")

        try:
            estado = self.estado_sesion()
        except Exception:  # noqa: BLE001 - el clasificador nunca manda el desenlace
            estado = "viva"  # sin diagnóstico fiable, el caso genérico

        if estado == "caida":
            # Lo mismo que ve login() al abrir, pero visto desde la búsqueda:
            # Reuters redirige EN SERVIDOR al login. Antes de darla por muerta se
            # confirma en la página: al renovar el token la web pasa un momento
            # por el login y vuelve sola (24-10-2026).
            if not self.confirma_caida():
                return LiveAdapterError(
                    f"Reuters pasó un momento por el login y volvió, pero la "
                    f"búsqueda ({url}) no llegó a pintar tarjetas. "
                    f"Vista en {self.url_caida}. El reintento puede pasarlo."
                )

            from .reuters_login import instrucciones_login  # aquí dentro: ciclo de imports

            return SinSesionError(
                "Reuters mandó la búsqueda al login: la sesión ha caducado"
                f"{self._coletilla_duracion()}. Vista en {self.url_caida}. "
                f"{instrucciones_login()} {self._frase_login()}"
            )

        if estado == "challenge":
            # Muro transitorio: la sesión está, pero DataDome se ha puesto delante
            # de esta URL. Reintentable a propósito — los 15 s del runner suelen
            # bastar para pasarlo.
            return LiveAdapterError(
                "Reuters: muro/challenge de DataDome servido en la URL de búsqueda "
                f"({url}); no hay resultados que leer. El reintento puede pasarlo."
            )

        # Sesión viva y aun así ni una tarjeta. Cuando se escribió esto no
        # sabíamos cuál de tres cosas era; el diagnóstico que se lleva puesto lo
        # contó, y son dos episodios con la MISMA huella: 27-08-2026 (~4 h) y
        # 31-08-2026 (~8 h, 09:01→17:05). En los dos, la maqueta entra entera
        # —cabecera, filtros, el avatar de tu cuenta— y la rejilla se queda con
        # CERO tarjetas feed-asset-card en TODAS las búsquedas a la vez, con el
        # keep-alive viendo la sesión viva cada hora; luego se arregla solo. Eso
        # es un corte del lado de Reuters, no una avería de aquí, y el mensaje lo
        # dice para que nadie salga corriendo a rehacer una sesión que está
        # perfectamente. El diagnóstico sigue detrás a propósito: es lo que
        # permitirá DESMENTIR esta lectura si algún día la huella cambia —una
        # maqueta nueva daría otro recuento de tarjetas, y cero resultados de
        # verdad traería su texto de «sin resultados»—.
        return LiveAdapterError(
            f"Reuters: la página carga con la sesión viva, pero no pinta ni una "
            f"tarjeta en {url}. Suele ser un corte de Reuters (visto el 27 y el "
            f"31-08-2026, horas seguidas y en todas las búsquedas a la vez) que "
            f"se recupera solo: la sesión no se toca. Si dura más de unas horas, "
            f"puede ser otra maqueta nueva (pasó el 01-10-2026). ({exc}); "
            f"{self._diagnostico_pagina()}"
        )

    def _diagnostico_pagina(self) -> str:
        """Una línea con lo que se ve en la página, para que el aviso se explique solo.

        Cada sonda va por separado y a prueba de fallos: una página a medio morir
        —que es justo la que provoca este camino— no debe convertir el
        diagnóstico en una segunda excepción que tape la primera. Y las que
        admiten plazo lo llevan CORTO: esto corre con el lock del runner tomado y
        después de haber quemado los 45 s del wait_for_selector, así que heredar
        ese mismo plazo por defecto sería pagar otro minuto de espera —dos, con el
        reintento— por una línea informativa. El try/except protege de la
        excepción; del plantón, solo el plazo.

        La línea sale ENTERA con las marcas del runner citadas (_cita_marcas):
        el <title> y la URL también los escribe la página, y la red por cadenas
        del runner coteja el mensaje completo — neutralizar solo el texto del
        body dejaba al título el poder de vetar un reintento en silencio.
        """
        sondas = (
            ("url", lambda: self.page.url),
            ("título", lambda: self.page.title()),
            ("tarjetas feed-asset-card", lambda: len(self.page.query_selector_all(CARD))),
            ("texto", lambda: _recorte(self.page.inner_text("body", timeout=2000))),
        )
        partes = []
        for etiqueta, sonda in sondas:
            try:
                partes.append(f"{etiqueta}={sonda()!r}")
            except Exception:  # noqa: BLE001
                partes.append(f"{etiqueta}=?")
        return _cita_marcas("diagnóstico: " + ", ".join(partes))

    def _nuevas(self, collected: dict, since_aware: datetime | None, kind: str, query: str) -> list[RawAsset]:
        """Ítems nuevos tras el cursor que además superan el filtro de autor.

        El filtro se aplica AQUÍ, antes de contar para 'limit' y antes de
        devolver; 'collected' conserva todos los leídos para que el cursor lo
        marque el feed entero (que mezcla fotógrafos).
        """
        return [
            a for a in self._newer_than(collected, since_aware)
            if _es_del_autor(a, kind, query)
        ]

    def _newer_than(self, collected: dict, since_aware: datetime | None) -> list[RawAsset]:
        assets = list(collected.values())
        if since_aware is None:
            return assets
        return [
            a for a in assets
            if a.captured_at is None or _aware(a.captured_at) > since_aware
        ]

    def _reaches_cursor(self, collected: dict, since_aware: datetime) -> bool:
        """True si ya hemos cosechado alguna foto anterior o igual al cursor:
        con orden newest-first, significa que ya tenemos todas las más nuevas."""
        return any(
            a.captured_at is not None and _aware(a.captured_at) <= since_aware
            for a in collected.values()
        )


def _url_es_bloqueo(url: str | None) -> bool:
    """¿Es una URL de captcha-delivery.com con ``t=bv``? (``t=fe`` no lo es)."""
    partes = urlsplit(url or "")
    host = partes.hostname or ""
    if host != DOMINIO_DATADOME and not host.endswith("." + DOMINIO_DATADOME):
        return False
    return TIPO_BLOQUEO in parse_qs(partes.query).get(PARAMETRO_TIPO, [])


def _marco_bloqueado(marco) -> bool:
    """¿Este marco delata el bloqueo, por su URL o por su texto? Si falla, no."""
    try:
        if _url_es_bloqueo(marco.url):
            return True
    except Exception as exc:  # noqa: BLE001 - un marco ilegible no cuenta
        log.warning("Reuters: no se pudo leer la URL de un marco: %s", exc)
    try:
        texto = (marco.inner_text("body", timeout=ESPERA_TEXTO_MARCO_MS) or "").lower()
    except Exception as exc:  # noqa: BLE001 - un marco ilegible no cuenta
        log.warning("Reuters: no se pudo leer el texto de un marco: %s", exc)
        return False
    # La página de bloqueo es corta; en una página normal larga (una rejilla
    # de fotos, un pie con esas palabras) el texto no basta para pausar 24 h.
    if len(texto) > MAX_TEXTO_BLOQUEO:
        return False
    return any(marca in texto for marca in TEXTOS_BLOQUEO)


def _tiene_contenido_propio(marco) -> bool:
    """¿La página principal trae texto suyo de sobra? Si no se puede leer, no."""
    try:
        texto = marco.inner_text("body", timeout=ESPERA_TEXTO_MARCO_MS) or ""
    except Exception as exc:  # noqa: BLE001 - ilegible: se miran los demás marcos
        log.warning("Reuters: no se pudo leer el texto de la página principal: %s", exc)
        return False
    return len(texto.strip()) >= MIN_TEXTO_PAGINA_PROPIA


def _url_sin_query(url: str | None) -> str | None:
    """``esquema://host/ruta``: la query del servidor de auth lleva estado y no
    se guarda en el aviso."""
    partes = urlsplit(url or "")
    if not partes.scheme or not partes.netloc:
        return url
    return urlunsplit((partes.scheme, partes.netloc, partes.path, "", ""))


def _recorte(texto: str | None, limite: int = 150) -> str:
    """Texto visible con los espacios colapsados y recortado: lo justo para
    reconocer de un vistazo qué página era, sin inundar el correo del aviso."""
    return re.sub(r"\s+", " ", texto or "").strip()[:limite]


def _cita_marcas(texto: str) -> str:
    """Neutraliza en ``texto`` las marcas de NO_REINTENTABLES, citándolas.

    El runner decide si reintentar preguntando primero a la excepción y, como
    red, cotejando el mensaje ENTERO con NO_REINTENTABLES; desde que el
    diagnóstico incrusta lo que se lee en la página —body, <title> y URL, que
    los tres los escribe la página— bastaría con que Reuters pusiera «no hay
    sesión» en cualquiera de ellos —el navegador va en es-ES— para que un fallo
    perfectamente reintentable dejara de reintentarse en silencio. Lo que dice
    la página es una prueba, no una orden: las marcas se neutralizan al entrar,
    y sobre la línea completa del diagnóstico, no sonda a sonda — citar solo el
    body dejaba al título ese poder de veto (lo cazó la revisión de 08-2026).
    """
    from .runner import NO_REINTENTABLES  # aquí dentro: evita el ciclo de imports

    def _cita(m: re.Match) -> str:
        # Punto medio en vez del espacio ("no·hay·sesión"): se lee igual y ya no
        # casa. Si algún día la marca fuera de una sola palabra, se parte igual.
        trozo = m.group(0)
        return trozo.replace(" ", "·") if " " in trozo else trozo[:1] + "·" + trozo[1:]

    marcas = "|".join(re.escape(marca) for marca in NO_REINTENTABLES)
    return re.sub(marcas, _cita, texto, flags=re.IGNORECASE) if marcas else texto


def _es_respuesta_feed(respuesta) -> bool:
    """¿Es la respuesta del POST de «Load more»? (filtro para expect_response)."""
    try:
        peticion = respuesta.request
        return peticion.method == "POST" and peticion.url.startswith(FEED_URL_PREFIX)
    except Exception:  # noqa: BLE001 - un objeto raro no debe casar
        return False


def _rsc_del_html(html: str | None) -> str:
    """Trozo RSC que Next incrusta en el HTML de la primera tanda.

    Primera tanda: los datos van en scripts ``self.__next_f.push([1,"…"])``. Se
    decodifica cada push (es una lista JSON) y se concatenan los elementos [1]
    que sean cadena. ``self.__next_f`` evaluado en la página viene vacío tras
    hidratar, así que la fuente es el HTML, no la variable.
    """
    trozos = re.findall(r'self\.__next_f\.push\((\[.*?\])\)</script>', html or "", re.S)
    partes = []
    for trozo in trozos:
        try:
            dato = json.loads(trozo)
        except ValueError:
            continue
        if isinstance(dato, list) and len(dato) > 1 and isinstance(dato[1], str):
            partes.append(dato[1])
    return "".join(partes)


def _items_del_rsc(texto: str | None) -> list[dict]:
    """Objetos de foto que hay en un texto RSC, en orden de aparición.

    Cada foto empieza por ``{"uri":"tag:reuters``; se decodifica desde ahí con
    ``raw_decode`` y se salta lo que ocupe, porque el texto trae mucho más que
    fotos. Las coincidencias que no decodifican se ignoran.
    """
    items: list[dict] = []
    decoder = json.JSONDecoder()
    for match in re.finditer(r'\{"uri":"tag:reuters', texto or ""):
        try:
            obj, _ = decoder.raw_decode(texto, match.start())
        except ValueError:
            continue
        if isinstance(obj, dict):
            items.append(obj)
    return items


def _texto_rsc(valor) -> str | None:
    """Campo de texto del RSC: ``"$undefined"`` y los vacíos cuentan como None."""
    if not isinstance(valor, str):
        return None
    valor = valor.strip()
    if not valor or valor == "$undefined":
        return None
    return valor


def _parse_iso_utc(valor) -> datetime | None:
    """``createdDateTime`` ISO UTC (con «Z») como datetime aware, o None."""
    texto = _texto_rsc(valor)
    if not texto:
        return None
    try:
        dt = dateparser.parse(texto)
    except (ValueError, OverflowError):
        return None
    return _aware(dt) if dt is not None else None


def _item_a_asset(item: dict, kind: str, query: str) -> RawAsset | None:
    """Convierte un objeto RSC de foto en RawAsset; None si no es aprovechable."""
    external_id = _texto_rsc(item.get("versionedUri"))
    if not external_id:
        return None
    fuente = item.get("source")
    distribuidor = _texto_rsc(fuente.get("name")) if isinstance(fuente, dict) else None
    headline = _texto_rsc(item.get("headline"))
    caption = _texto_rsc(item.get("caption")) or headline
    byline = _texto_rsc(item.get("byline"))
    credit = _texto_rsc(item.get("credit"))
    thumb = _texto_rsc(item.get("thumbnailUrlLarge"))
    return RawAsset(
        external_id=external_id,
        agency=AGENCY,
        title=headline,
        caption=caption,
        photographer=byline or query,
        credit=credit,
        captured_at=_parse_iso_utc(item.get("createdDateTime")),
        keywords=[query] + ([credit] if credit else []),
        detail_url=None,
        thumbnail_url=thumb,
        preview_url=thumb,
        raw_metadata={
            "source": "reutersconnect.com",
            "distributor": distribuidor,
            "search_kind": kind,
            "search_query": query,
            "byline": byline,
            "city": _texto_rsc(item.get("city")),
            "country": _texto_rsc(item.get("country")),
            "slug": _texto_rsc(item.get("slug")),
        },
    )


def _plegado(texto: str | None) -> str:
    """Texto comparable: sin tildes (NFKD), en minúsculas y sin espacios de más."""
    if not texto:
        return ""
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c)
    )
    return re.sub(r"\s+", " ", sin_tildes).strip().lower()


def _es_del_autor(asset: RawAsset, kind: str, query: str) -> bool:
    """¿La foto es del fotógrafo buscado? Con kind "text" no se filtra nada.

    Se compara el BYLINE real (``raw_metadata["byline"]``), no
    ``asset.photographer``: este último cae a la query cuando falta, y una foto
    sin byline no es del autor. La búsqueda de texto libre MEZCLA otros
    fotógrafos, así que la coincidencia se decide plegando ambos lados (Reuters
    da los nombres sin tildes). Solo se aplica a kind="photographer".
    """
    if kind != "photographer":
        return True
    return _plegado(asset.raw_metadata.get("byline")) == _plegado(query)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
