"""Mantiene viva la sesión de Reuters para no repetir el login humano.

Reuters Connect exige login humano UNA vez (el slider de DataDome no se
automatiza). Para que esa sesión no caduque, este keep-alive carga
periódicamente la home logueada: eso renueva la cookie ``datadome`` y dispara
la renovación silenciosa del token auth0. Mientras la sesión siga viva, las
ejecuciones normales pasan el bot-wall sin re-login. Cargar la página NO es un
inicio de sesión: no teclea ninguna contraseña, solo navega.

Si la sesión ha caído, el keep-alive solo la rehace si ``reuters_autologin`` está
activo (apagado por defecto), con UN intento por caída confirmada y los frenos de
:mod:`.reuters_autologin`: un re-login automático sin frenos acabó con la cuenta
bloqueada por IP (08-2026), porque cada intento fallido contra el muro DataDome
cuenta como «unsuccessful sign-in attempt». Si no la rehace, se limita a avisar:
rehacerla es cosa de un humano, desde «ajustes → iniciar sesión en Reuters».

El intervalo lo fija ``reuters_keepalive_minutes`` (config). Se serializa con
las búsquedas mediante el lock del runner (una sola instancia de navegador
sobre el perfil a la vez).

**El keep-alive no escribe JAMÁS en el canal de avisos de la agencia**
(``record_run(settings, "reuters", ...)``): ese canal es solo de las ejecuciones
REALES del runner. Cuando el keep-alive lo tocaba, su tick horario anotaba un
run bueno y REARMABA el disparador de «reuters ha dejado de funcionar»: el
aviso, pensado para salir una vez por avería, salía uno por tramo — tres
correos idénticos la tarde del 27-08-2026 con la misma avería de fondo. Aquí se
usa un canal propio, ``reuters-sesion`` (:data:`CLAVE_SESION`), con la misma
máquina de estados por flanco de ``alerts``. Cada canal lo rearma quien le
corresponde: ``reuters-sesion``, cualquier prueba de que la sesión está viva —el
tick del keep-alive tras un login manual, o una búsqueda real que sale bien
(:func:`sesion_ejercitada`)—; ``reuters``, la primera búsqueda real que sale
bien. Una sesión muerta del todo puede producir DOS avisos (uno por canal), cada
uno una sola vez y ambos con los días que aguantó: precio honesto por que ningún
escenario pueda ni tormentar ni quedarse callado.

El canal de la sesión NO se filtra por ``alerts.agencies`` (``vigila`` no filtra,
a diferencia de ``record_run``), y es a propósito: lo que avisa no es que Reuters
falle —eso es el canal de la agencia, que sí se puede apagar—, sino que hace
falta un humano para rehacer una sesión que solo un humano puede rehacer.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import alerts
from .._vendor.webstalker import schedule
from ..config import get_settings
from . import cookies_auth, reuters_autologin, reuters_bloqueo
from .reuters_login import instrucciones_login
from .runner import _RUN_LOCK

log = logging.getLogger("keepalive")

WARM_URL = "https://www.reutersconnect.com/all"

#: Término neutro para la búsqueda de calentamiento. No importa qué devuelva: lo
#: que cuenta es que sea una petición AUTENTICADA de verdad, que es lo que obliga
#: a renovar el token (ver _keepalive_locked).
WARM_QUERY = "news"

#: Clave del vigilante en el fichero de avisos.
CLAVE_VIGILANCIA = "keepalive"

#: Canal de avisos de la SESIÓN, separado del de la agencia ("reuters", que solo
#: escriben las ejecuciones reales del runner). Ver el docstring del módulo: es
#: lo que impide que el tick horario rearme el aviso de la agencia y lo convierta
#: en una tormenta de correos.
CLAVE_SESION = "reuters-sesion"

#: Cuántos intervalos puede pasar sin dar señal antes de dar la voz de alarma.
#: Dos, para que un retraso puntual o un reinicio no disparen nada.
INTERVALOS_DE_GRACIA = 2

#: Cuántos intervalos del keep-alive vale una sospecha de sesión caída. Pasado
#: ese plazo es un resto viejo y se ignora; mientras la caída siga, cada aviso
#: la refresca para que no alterne entre «sospecha» y «aviso».
TICKS_VIGENCIA_SOSPECHA = 2


# --- señal de vida, y quién la vigila ---------------------------------------
#
# El keep-alive era la única pieza que no dejaba rastro en ninguna parte: las
# búsquedas escriben su fila en `run_logs`, él solo escribía una línea de
# registro. Sus FALLOS se ven (van a error, y disparan el aviso), pero su
# AUSENCIA no: si el trabajo dejara de programarse, el silencio sería idéntico
# al de un keep-alive impecable, y el primer síntoma llegaría días después, con
# la sesión de Reuters caducada. Que es exactamente la avería que ya pasó.
#
# Así que deja señal fechada al funcionar, y alguien la mira.


def _ruta_senal(settings) -> Path:
    return Path(settings.data_dir) / "keepalive_state.json"


def marca_senal(settings, motivo: str = "ok") -> None:
    """Anota que el keep-alive ha dado señal de vida ahora mismo."""
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        ruta = _ruta_senal(settings)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_text(json.dumps({"ultima_senal": ahora, "motivo": motivo}, indent=2))
    except OSError as exc:  # noqa: BLE001 - la señal es un extra, nunca tumba el run
        log.warning("no se pudo anotar la señal del keep-alive: %s", exc)


def ultima_senal(settings) -> datetime | None:
    """Cuándo dio señal por última vez, o None si nunca se ha anotado."""
    try:
        dato = json.loads(_ruta_senal(settings).read_text()).get("ultima_senal")
        return datetime.fromisoformat(dato) if dato else None
    except (OSError, ValueError, AttributeError):
        return None


# --- sospecha de sesión caída: un tick no basta ------------------------------
#
# El 24-10-2026 a las 07:00 UTC saltaron los dos correos de sesión caída y la
# sesión estaba viva: en un minuto, 3 de 7 aperturas vieron el login (o el
# servidor de auth) tras 3-4 s, y las demás iban bien. El adaptador ya confirma
# en la propia página; lo que falta es que el AVISO tampoco salga con un solo
# tick: una caída confirmada aquí es solo una sospecha hasta que el tick
# siguiente la vuelve a ver caída. El retraso máximo del aviso es un intervalo.


def _ruta_sospecha(settings) -> Path:
    return Path(settings.data_dir) / "reuters_sospecha.json"


def anota_sospecha(settings, url: str | None) -> bool:
    """Anota una caída SIN confirmar todavía, para que el tick siguiente decida.

    Devuelve False si no se pudo escribir: sin sitio donde anotar, esperar al
    próximo tick sería callar una caída real para siempre, y quien llama avisa
    ya.
    """
    desde = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        ruta = _ruta_sospecha(settings)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_text(json.dumps({"desde": desde, "url": url}, indent=2))
        return True
    except (OSError, AttributeError, TypeError) as exc:  # noqa: BLE001 - la sospecha es un extra
        log.warning("no se pudo anotar la sospecha de sesión caída: %s", exc)
        return False


def sospecha_pendiente(settings) -> dict | None:
    """La sospecha VIGENTE (``{"desde": ..., "url": ...}``), o None.

    Un fichero corrupto o sin fecha cuenta como sin sospecha: no hay que
    inventarse una caída a medias. Y una sospecha más vieja que dos intervalos
    del keep-alive también se ignora: si nadie la volvió a ver caída, es un
    resto de hace días y no puede hacer saltar el aviso de hoy.
    """
    try:
        dato = json.loads(_ruta_sospecha(settings).read_text())
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    if not isinstance(dato, dict) or not dato.get("desde"):
        return None
    try:
        desde = datetime.fromisoformat(dato["desde"])
    except (TypeError, ValueError):
        return None
    if desde.tzinfo is None:
        desde = desde.replace(tzinfo=timezone.utc)
    minutos = getattr(settings, "reuters_keepalive_minutes", None) or 60
    if datetime.now(timezone.utc) - desde > timedelta(
        minutes=minutos * TICKS_VIGENCIA_SOSPECHA
    ):
        return None
    return dato


def descarta_sospecha(settings, motivo: str) -> None:
    """Borra la sospecha: algo ha demostrado que la sesión sigue viva."""
    pendiente = sospecha_pendiente(settings)
    if pendiente is not None:
        log.info(
            "falsa caída descartada (%s): la sesión seguía viva (vista en %s a las %s)",
            motivo, pendiente.get("url"), pendiente.get("desde"),
        )
    olvida_sospecha(settings)


def olvida_sospecha(settings) -> None:
    """Borra la sospecha sin llamarla falsa: la caída era real y ya se rehízo la
    sesión (login automático o asistido)."""
    try:
        _ruta_sospecha(settings).unlink(missing_ok=True)
    except (OSError, AttributeError, TypeError) as exc:  # noqa: BLE001 - la sospecha es un extra
        log.warning("no se pudo borrar la sospecha de sesión caída: %s", exc)


def revisa_atraso(settings=None) -> bool:
    """Vigila al vigilante. Devuelve True si el keep-alive lleva demasiado callado.

    Se llama desde el refresco global —otro trabajo distinto del planificador—,
    así que detecta el caso realista: que el keep-alive haya dejado de
    programarse mientras el resto sigue funcionando. Si muriera el planificador
    ENTERO no saltaría, pero entonces tampoco correrían las búsquedas y eso sí
    se ve en el panel a simple vista.
    """
    settings = settings or get_settings()
    minutos = settings.reuters_keepalive_minutes
    if not minutos:
        return False  # desactivado a propósito: no hay nada que vigilar
    if not hay_sesion_guardada(settings):
        # Sin sesión que mantener, el keep-alive no corre A PROPÓSITO: avisar de
        # su silencio sería mandar a un recién instalado —que quizá ni usa
        # Reuters— a depurar un planificador que está perfectamente.
        return False

    ultima = ultima_senal(settings)
    if ultima is None:
        # Sin referencia todavía (instalación nueva, o el fichero se borró): se
        # toma este instante como punto de partida en vez de avisar a ciegas.
        marca_senal(settings, motivo="referencia inicial")
        return False

    ahora = datetime.now(timezone.utc)
    limite = timedelta(minutes=minutos * INTERVALOS_DE_GRACIA)
    if not schedule.is_stale(
        ultima, ahora, timedelta(minutes=minutos), grace_factor=INTERVALOS_DE_GRACIA
    ):
        alerts.vigila(settings, CLAVE_VIGILANCIA, True, "", "")
        return False

    horas = (ahora - ultima).total_seconds() / 3600
    log.error(
        "el keep-alive de Reuters no da señal desde %s (%.1f h, el límite son %s min)",
        ultima.isoformat(timespec="minutes"), horas, int(limite.total_seconds() // 60),
    )
    alerts.vigila(
        settings,
        CLAVE_VIGILANCIA,
        False,
        "[newsphotostalker] el keep-alive de Reuters no se está ejecutando",
        (
            f"El keep-alive lleva sin dar señal desde {ultima.isoformat(timespec='minutes')} "
            f"({horas:.1f} h), y debería hacerlo cada {minutos} min.\n\n"
            "No es que Reuters falle: es que lo que EVITA que falle no se está "
            "ejecutando. Si no se corrige, la sesión caducará por su cuenta y "
            "habrá que rehacer el login a mano.\n\n"
            "Mira el registro del programa por si el planificador no arrancó, y "
            "que reuters_keepalive_minutes siga puesto en la configuración."
        ),
    )
    return True


def hay_sesion_guardada(settings) -> bool:
    """¿Alguien ha hecho login aquí alguna vez? (= hay perfil de navegador).

    Es la condición para que el keep-alive trabaje —y para que su vigilante
    vigile—. Antes se exigía tener usuario y contraseña en la configuración,
    pero eso ya no tiene sentido: el programa no los usa para nada (el login es
    siempre manual), y obligaba a guardar la contraseña en un fichero solo para
    encender el keep-alive.
    """
    from .live_base import perfil_del_navegador

    perfil = perfil_del_navegador(settings)
    try:
        # No basta con que exista: el botón de login crea el directorio ANTES
        # de abrir el navegador, así que uno vacío solo dice que alguien pulsó.
        return perfil.is_dir() and any(perfil.iterdir())
    except OSError:
        return False


# --- cuánto vive una sesión: la medida que faltaba --------------------------
#
# Cada login humano deja fecha. Cuando la sesión muere, el aviso dice cuántos
# días aguantó: con dos o tres ciclos reales sabremos la vida REAL de la sesión
# de Reuters (que no es pública) y podremos avisar ANTES de que caduque en vez
# de después, con datos y no con supuestos.


def _ruta_login_humano(settings) -> Path:
    return Path(settings.data_dir) / "reuters_sesion.json"


def marca_login_humano(settings, via: str = "login manual") -> None:
    """Anota que un humano acaba de dejar una sesión de Reuters viva."""
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        ruta = _ruta_login_humano(settings)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_text(json.dumps({"ultimo_login_humano": ahora, "via": via}, indent=2))
    except OSError as exc:  # noqa: BLE001 - la medida es un extra, nunca rompe el login
        log.warning("no se pudo anotar el login humano: %s", exc)


def anota_caida(settings) -> None:
    """Anota la PRIMERA caída confirmada tras el último login; las siguientes no
    la mueven. Sin ella, una sesión caída días (bloqueo de IP del 01→13-11-2026)
    «aguantaba» también esos días. ``marca_login_humano`` la borra."""
    ruta = _ruta_login_humano(settings)
    try:
        dato = json.loads(ruta.read_text())
        if not isinstance(dato, dict) or dato.get("caida_confirmada"):
            return
        dato["caida_confirmada"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ruta.write_text(json.dumps(dato, indent=2))
    except FileNotFoundError:
        return  # sin login anotado no hay vida que medir
    except (OSError, ValueError, AttributeError, TypeError) as exc:  # noqa: BLE001 - la medida es un extra
        log.warning("no se pudo anotar la caída de la sesión: %s", exc)


def dias_desde_login_humano(settings) -> float | None:
    """Días que vivió la sesión: del último login humano a su primera caída
    confirmada (o a ahora, si sigue viva). None si nunca se anotó el login."""
    try:
        dato = json.loads(_ruta_login_humano(settings).read_text())
        login = dato.get("ultimo_login_humano")
        if not login:
            return None
        caida = dato.get("caida_confirmada")
        fin = datetime.fromisoformat(caida) if caida else datetime.now(timezone.utc)
        return (fin - datetime.fromisoformat(login)).total_seconds() / 86400
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def sesion_ejercitada(settings, agency: str, ok: bool) -> None:
    """La llama el runner tras cada ejecución: una búsqueda REAL de Reuters que
    termina bien es exactamente el trabajo del keep-alive (misma sesión, mismo
    navegador, petición autenticada), así que cuenta como su señal. El tick
    siguiente se la encuentra fresca y se ahorra lanzar un Chromium para nada.

    Por ese mismo argumento rearma el canal de la SESIÓN: si la búsqueda salió
    bien, la sesión está viva, y queda PROBADO sin lanzar un navegador. Rearmar
    solo en el tick no bastaba, justo por la línea de arriba: mientras el runner
    trabaja, la señal está siempre fresca y el tick se salta entero, así que tras
    el primer aviso de «sesión caducada» el canal se quedaba clavado en
    ``failing`` y el flanco se tragaba la SIGUIENTE caducidad. Un canal que solo
    puede callarse es la otra mitad del fallo que se quiso arreglar.
    """
    if agency == "reuters" and ok:
        marca_senal(settings, motivo="búsqueda real")
        alerts.vigila(settings, CLAVE_SESION, True, "", "")
        descarta_sospecha(settings, motivo="búsqueda real")


def keepalive_reuters() -> None:
    settings = get_settings()
    cred = settings.credentials_for("reuters")
    if not cred.enabled or not hay_sesion_guardada(settings):
        return

    # IP bloqueada por DataDome: ni se abre el navegador (cada visita puede
    # alargar el bloqueo) ni se avisa; la pausa ya avisó al abrirse. La señal
    # sí se marca: el keep-alive corrió, y el vigilante no debe acusarle.
    hasta = reuters_bloqueo.activo(settings)
    if hasta is not None:
        marca_senal(settings, motivo="pausa por bloqueo de IP")
        log.info("keepalive: %s", reuters_bloqueo.frase_pausa(hasta))
        return

    # Si la sesión acaba de ejercitarse (este mismo keep-alive, o una búsqueda
    # real vía sesion_ejercitada), lanzar otro navegador no aporta nada.
    minutos = settings.reuters_keepalive_minutes or 60
    ultima = ultima_senal(settings)
    if ultima is not None:
        frescura = (datetime.now(timezone.utc) - ultima).total_seconds() / 60
        if frescura < minutos / 2:
            log.info("keepalive: señal fresca (%.0f min); sin trabajo que hacer", frescura)
            return

    from .live_base import en_hilo_sin_bucle

    with _RUN_LOCK:
        # En un hilo recién creado, por lo mismo que el login y las búsquedas: la
        # API de bloqueo de Playwright no arranca si en el hilo actual hay un
        # bucle de asyncio, y este trabajo lo dispara el planificador, que
        # reutiliza sus hilos. Sin esto el keep-alive muere con «Sync API inside
        # the asyncio loop» — y muere callado, que es lo peor que puede pasarle:
        # es justo lo que evita que caduque la sesión de Reuters.
        en_hilo_sin_bucle(_keepalive_locked, settings, cred)


def _sale_por_bloqueo(settings) -> None:
    """El keep-alive ha visto el bloqueo de IP: abre la pausa y deja señal."""
    reuters_bloqueo.anota(settings, "keep-alive")
    marca_senal(settings, motivo="bloqueo de IP")
    log.warning("keepalive: Reuters ha bloqueado la IP; no se toca hasta que acabe la pausa")


def _keepalive_locked(settings, cred) -> None:
    """El trabajo del keep-alive. Se llama con el lock tomado y en hilo limpio."""
    from .reuters import ReutersAdapter

    adapter = ReutersAdapter(settings, cred)
    adapter.requires_login = False  # open() no debe forzar el login
    try:
        adapter.open()
        page = adapter.page
        page.goto(WARM_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        # El bloqueo de IP va ANTES de clasificar: no es sesión caída ni captcha,
        # y tratarlo como tal daría sospecha, aviso falso o login automático.
        if adapter.bloqueo_ip():
            _sale_por_bloqueo(settings)
            return

        # Quién decide es el CLASIFICADOR del adaptador, no la URL a secas:
        # DataDome sirve su challenge en la misma URL, así que mirar solo la URL
        # tomaba un muro transitorio por una sesión sana y anotaba éxito falso.
        estado = adapter.estado_sesion()
        # La búsqueda de calentamiento puede caer en el login; su
        # ``_sin_tarjetas`` ya confirmó la caída y no hay que repetirlo.
        ya_confirmada = False

        if estado == "viva":
            # Una BÚSQUEDA real (no un simple scroll) es lo que de verdad alarga
            # la sesión: obliga a la SPA a ejercitar la renovación silenciosa del
            # token de auth0 y a reiniciar la ventana de vida del refresh token.
            # Cargar la home y hacer scroll solo refrescaba la cookie de DataDome,
            # y dejaba morir el token a las pocas horas —de ahí que hubiera que
            # re-loguear tan seguido—.
            try:
                adapter.search(kind="text", query=WARM_QUERY, since=None, limit=1)
            except Exception as exc:  # noqa: BLE001
                from .live_base import BloqueoIpError, SinSesionError  # aquí dentro: evita el ciclo

                if isinstance(exc, BloqueoIpError):  # la búsqueda vio el bloqueo y lo anotó
                    marca_senal(settings, motivo="bloqueo de IP")
                    log.warning("keepalive: %s", exc)
                    return
                ya_confirmada = isinstance(exc, SinSesionError)
                # Que la búsqueda tropiece puede ser el muro apareciendo a mitad,
                # o la sesión cayéndose en la propia URL de búsqueda (search() ya
                # lo clasifica y lanza SinSesionError cuando Reuters la manda al
                # login). Quien reclasifica es el CLASIFICADOR entero, no la sonda
                # del captcha a secas: esa etiquetaba «challenge» una caída con el
                # captcha encima —así llega el login de Reuters, visto en vivo en
                # 08-2026— y, sin captcha, dejaba el estado en «viva» y rearmaba el
                # canal de la sesión justo después de que la búsqueda hubiera
                # demostrado que no lo está.
                try:
                    estado = adapter.estado_sesion()
                except Exception:  # noqa: BLE001 - el clasificador nunca manda el desenlace
                    estado = "viva"
                if estado == "viva":
                    log.info("keepalive: la búsqueda de calentamiento no rindió (%s)", exc)

        # La caída vista aquí es solo una SOSPECHA hasta que el adaptador la
        # confirma en la propia página: al renovar el token la web pasa un
        # momento por el login y vuelve sola, y un solo vistazo mandaba a un
        # humano a rehacer una sesión viva (24-10-2026). Si vuelve, se
        # reclasifica: puede haber vuelto a una página con el muro de DataDome,
        # que es su propia rama y no un «viva» falso.
        if estado == "caida" and not ya_confirmada:
            if not adapter.confirma_caida():
                try:
                    estado = adapter.estado_sesion()
                except Exception as exc:  # noqa: BLE001 - el clasificador nunca manda el desenlace
                    log.warning("keepalive: no se pudo reclasificar la caída (%s)", exc)
                    estado = "viva"

        # Rastro de las cookies de acceso de auth.thomsonreuters.com, ya con el
        # estado FINAL: cuando la sesión muera, el aviso podrá decir con datos
        # cuándo se vio la última renovación. Nunca tumba el keep-alive: la
        # lectura del contexto se protege aquí y anota ya se protege sola.
        try:
            cookies_context = adapter.page.context
        except Exception as exc:  # noqa: BLE001 - el rastro es un extra
            cookies_context = None
            log.warning("keepalive: sin contexto para el rastro de cookies: %s", exc)
        cookies_auth.anota(settings, cookies_context, estado)

        if estado == "viva":
            # Solo se rearma el canal de la SESIÓN. Antes se anotaba aquí un run
            # bueno de la agencia, y ese apunte horario rearmaba el aviso de
            # «reuters ha dejado de funcionar» entre avería y avería: el aviso
            # por flanco pasaba a salir una vez por tramo (tres correos en una
            # tarde). Que la agencia funciona lo dicen sus ejecuciones reales.
            #
            # La señal va PRIMERO, igual que en la rama de sesión caída: dice «el
            # keep-alive corrió», y no debe depender de que el aviso llegue a
            # escribirse — con el alert_state.json bloqueado o el disco lleno, el
            # keep-alive se quedaba sin señal habiendo trabajado, y el vigilante
            # acababa acusando al planificador de algo que no había pasado.
            marca_senal(settings)
            alerts.vigila(settings, CLAVE_SESION, True, "", "")
            descarta_sospecha(settings, motivo="keep-alive")
            log.info("keepalive: sesión Reuters viva")
            return

        if estado == "challenge":
            # Muro TRANSITORIO, no una sesión muerta: ni éxito ni aviso de
            # re-login; se reintenta al próximo ciclo. La señal SÍ se marca:
            # significa «el keep-alive corrió», que es lo que vigila el
            # vigilante — sin ella, un muro persistente haría saltar la alarma
            # de «el keep-alive no se está ejecutando», que es mentira.
            marca_senal(settings, motivo="challenge de DataDome")
            log.warning("keepalive: challenge transitorio de DataDome; reintento en el próximo ciclo")
            return

        # Sesión caída de verdad. El login automático (apagado por defecto, ver
        # reuters_autologin) solo se intenta desde aquí, una vez por caída: teclear
        # la contraseña contra el muro DataDome cuenta cada fallo y bloqueó la
        # cuenta por IP en 08-2026. Si no la rehace, rehacerla es cosa de un
        # humano, desde «ajustes → iniciar sesión en Reuters»; se avisa por el
        # canal de la SESIÓN y diciendo cuántos días aguantó, que es el dato que
        # calibra cuándo conviene avisar por adelantado.
        url_vista = getattr(adapter, "url_caida", None)
        sospecha = sospecha_pendiente(settings)
        if sospecha is None:
            # Primer tick caído: todavía es solo una SOSPECHA. Un vistazo no
            # basta —el 24-10-2026 se avisó dos veces con la sesión viva—, así
            # que el aviso espera a que el tick siguiente la vuelva a ver caída.
            if anota_sospecha(settings, url_vista):
                marca_senal(settings, motivo="sospecha de sesión caída")
                log.warning(
                    "keepalive: sospecha de sesión caída (vista en %s); se confirma en el próximo tick",
                    url_vista,
                )
                return
            # Sin sitio donde anotar la sospecha, esperar otro tick sería callar
            # una caída real para siempre: se avisa ya.
            log.warning(
                "keepalive: no se pudo anotar la sospecha de sesión caída; "
                "se avisa sin esperar al próximo tick"
            )

        # Los días que aguantó la sesión se miden ANTES de intentar el login
        # automático: si sale bien, anota un login nuevo y borraría el dato.
        anota_caida(settings)
        edad = dias_desde_login_humano(settings)
        duracion = f"La sesión aguantó {edad:.1f} días. " if edad is not None else ""

        # Caída confirmada: único sitio desde el que se intenta el login
        # automático (reuters_autologin lleva sus propios frenos).
        autologin = reuters_autologin.intenta_login(settings, adapter)
        if autologin.estado == reuters_autologin.OK:
            marca_senal(settings, motivo="login automático")
            alerts.vigila(settings, CLAVE_SESION, True, "", "")
            olvida_sospecha(settings)
            log.warning("keepalive: sesión de Reuters rehecha sola. %s", duracion)
            alerts.informa(
                settings,
                "[newsphotostalker] sesión de Reuters rehecha sola",
                f"La sesión aguantó {edad:.1f} días; el login automático la ha rehecho."
                if edad is not None
                else "El login automático ha rehecho la sesión de Reuters.",
            )
            return
        autologin_activo = autologin.estado != reuters_autologin.DESACTIVADO

        # Mientras la caída siga, cada aviso refresca la sospecha: si no, a los
        # dos intervalos caducaría y el tick siguiente volvería a decir
        # «sospecha» de una caída que ya se avisó.
        anota_sospecha(settings, url_vista)

        marca_senal(settings, motivo="sesión caída")  # el keep-alive corrió; otra cosa es lo que encontró
        # El rastro de cookies añade el DATO que falta para diagnosticar: cuándo
        # se vio la última renovación frente a la última comprobación.
        resumen = cookies_auth.resumen(settings)
        prueba = ""
        if sospecha is not None:
            prueba = (
                f"La sospecha venía de las {sospecha.get('desde')} "
                f"(vista en {sospecha.get('url')}); el tick siguiente la ha "
                f"confirmado (vista en {url_vista}). "
            )
        elif url_vista:
            prueba = f"Vista en {url_vista}. "
        log.warning(
            "keepalive: sesión de Reuters caída; hace falta login manual. %s%s%s",
            duracion, prueba, f" {resumen}" if resumen else "",
        )
        alerts.vigila(
            settings,
            CLAVE_SESION,
            False,
            "[newsphotostalker] la sesión de Reuters ha caducado",
            (
                f"El keep-alive ha encontrado la sesión de Reuters caída. {duracion}"
                + prueba
                + "Mientras no la rehagas, las búsquedas de Reuters no traerán nada.\n\n"
                + (f"{resumen}\n\n" if resumen else "")
                + f"{instrucciones_login()}\n\n"
                + (
                    f"Login automático: {autologin.estado} — {autologin.detalle}.\n\n"
                    if autologin_activo
                    else ""
                )
                + (
                    "El login automático solo se intenta una vez por caída y nunca "
                    "tras un fallo o con el captcha a la vista."
                    if autologin_activo
                    else "El login no se automatiza a propósito: Reuters cuenta cada "
                    "intento fallido contra su muro y bloquea la cuenta por IP."
                )
            ),
        )
    except Exception as exc:  # noqa: BLE001
        # Ni un canal de aviso se toca aquí: que el keep-alive REVIENTE (un
        # navegador que no arranca, el perfil bloqueado) no dice nada de la
        # agencia, y escribirlo en su canal era la otra vía de rearme/tormenta.
        # La cobertura la da el vigilante: sin señal marcada, revisa_atraso
        # avisará de que el keep-alive no da señal. Que esa red exista depende de
        # UNA cosa —que el vigilante mida ANTES del lote de búsquedas (ver
        # scheduler._run_all_job)—, porque cada búsqueda buena de Reuters marca la
        # señal: preguntando después, se medía siempre el instante más fresco y un
        # keep-alive que revienta en cada tick era invisible para siempre. Medido
        # antes, solo queda sin avisar el caso en que las búsquedas reales van tan
        # seguidas que ejercitan la sesión ellas solas — que es justo cuando la
        # ausencia del keep-alive no hace daño.
        log.error("keepalive Reuters falló: %s", exc)
    finally:
        try:
            adapter.close()
        except Exception:  # noqa: BLE001
            pass
