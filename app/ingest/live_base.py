"""Shared Playwright machinery for browser-driven live adapters.

Only Reuters Connect needs this: it sits behind a DataDome bot-wall that
blocks headless automation and plain HTTP clients, so it requires a real
(headed) browser with a persisted, logged-in profile. AP and Getty are served
over plain HTTP and do NOT use this base.

Key facts verified against the live service (2026-07):
  * DataDome triggers on headless Chromium. Running headed under a virtual
    display (Xvfb) with a normal fingerprint passes. On a server, launch the
    app under ``xvfb-run`` (see README) or set ``playwright.headless: false``
    with a real/virtual display.
  * Searches never attempt the login: a human signs in with a normal browser
    (scripts/login_reuters.py). Typing the password against
    auth.thomsonreuters.com makes Reuters count failed sign-ins and block the
    account by IP (it happened, 2026-08). Only the keep-alive may retry it, once
    per confirmed drop and only if ``reuters_autologin`` is on. See reuters.py
    and reuters_autologin.py.
  * A persistent user-data-dir keeps the session, so login happens rarely.
"""

from __future__ import annotations

import logging
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .base import BaseAdapter, DownloadedFiles, RawAsset


def en_hilo_sin_bucle(funcion, *args, timeout_s: float | None = None, **kwargs):
    """Ejecuta algo en un hilo recién creado y devuelve su resultado.

    Playwright tiene dos API, una de bloqueo y otra asíncrona, y la de bloqueo
    se niega a funcionar —«Sync API inside the asyncio loop»— si en el hilo
    actual hay un bucle de asyncio corriendo. Quién llama y desde dónde es fácil
    de cambiar sin darse cuenta (una ruta que pasa a ``async``, un ejecutor
    distinto en el planificador), y el fallo solo aparece en tiempo de ejecución.

    Un hilo nuevo nunca tiene bucle, así que envolviendo aquí el trabajo la
    situación deja de poder darse, venga la llamada de donde venga. Las
    excepciones se reenvían al hilo que llamó, para no tragarse ningún error.

    ``timeout_s`` es una red de seguridad: si el trabajo no termina en ese tiempo
    se lanza ``TimeoutError`` en vez de esperar para siempre. El hilo es *daemon*,
    así que un cuelgue no impide cerrar el programa, y el navegador que quede
    colgado lo cierra el siguiente arranque (``matar_navegadores_del_perfil``).
    """
    buzon: queue.Queue = queue.Queue(maxsize=1)

    def _corre():
        try:
            buzon.put(("ok", funcion(*args, **kwargs)))
        except BaseException as exc:  # noqa: BLE001 - se relanza tal cual abajo
            buzon.put(("error", exc))

    hilo = threading.Thread(target=_corre, name="playwright", daemon=True)
    hilo.start()
    hilo.join(timeout_s)
    if hilo.is_alive():
        raise TimeoutError("la operación del navegador no terminó a tiempo")
    estado, valor = buzon.get()
    if estado == "error":
        raise valor
    return valor

log = logging.getLogger("live_base")

#: Plazo para que el Chrome arrancado con subprocess abra su puerto CDP.
ESPERA_CDP_S = 20
#: Tiempo máximo de cada sondeo HTTP a /json/version.
_CDP_HTTP_TIMEOUT_S = 1.0
#: Pausa entre sondeos del puerto CDP.
_CDP_SONDEO_S = 0.2
#: Lo que se espera tras terminate() antes de matar a Chrome: holgado, para
#: que vuelque las cookies de la sesión recién hecha al perfil.
ESPERA_CIERRE_CDP_S = 15

_BG_URL_RE = re.compile(r'url\(["\']?([^"\')]+)')

# Navegadores del sistema que sirven, por orden de preferencia.
#
# Por qué no se usa el Chromium que empaqueta Playwright: en bastantes máquinas
# Windows no arranca en modo headed —falla por SxS ("la configuración en paralelo
# no es correcta") y Playwright lo enmascara como un escueto ``spawn UNKNOWN``—
# y el login de Reuters necesita ventana. Además, un navegador instalado de
# verdad da una huella más creíble para DataDome.
#
# Chrome primero por esa huella; Edge después porque VIENE DE SERIE en todo
# Windows 10 y 11, así que el programa funciona sin instalar nada. Verificado en
# agosto de 2026: Edge arranca con ventana y sin ella, y llega al formulario de
# login de Reuters.
_BROWSERS: dict[str, tuple[tuple[str, str], ...]] = {
    "win32": (
        ("Google Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ("Google Chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ("Google Chrome", r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
        ("Microsoft Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("Microsoft Edge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ("Microsoft Edge", r"~\AppData\Local\Microsoft\Edge\Application\msedge.exe"),
    ),
    # macOS: Safari no vale (no es Chromium). Se buscan los habituales, también
    # en ~/Applications, donde acaban los que instala el usuario sin permisos.
    "darwin": (
        ("Google Chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ("Google Chrome", "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ("Microsoft Edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ("Brave", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        ("Chromium", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
    ),
    "linux": (
        ("Google Chrome", "/usr/bin/google-chrome"),
        ("Google Chrome", "/usr/bin/google-chrome-stable"),
        ("Google Chrome", "/opt/google/chrome/chrome"),
        ("Chromium", "/usr/bin/chromium"),
        ("Chromium", "/usr/bin/chromium-browser"),
        ("Chromium", "/snap/bin/chromium"),
        ("Microsoft Edge", "/usr/bin/microsoft-edge"),
    ),
}


def perfil_del_navegador(settings, agency: str = "reuters") -> Path:
    """Ruta del perfil persistente de una agencia, SIN crearla.

    Única fuente de verdad de esta resolución: la usaban cuatro sitios con
    copias que ya habían divergido (main.py ignoraba ``user_data_dir`` y el
    panel decía «falta» con un perfil configurado en ruta absoluta).
    """
    base = Path(settings.playwright.user_data_dir)
    if not base.is_absolute():
        base = (Path(settings.data_dir) / "browser").resolve()
    return base / agency


def system_browser() -> tuple[str, str] | None:
    """(nombre, ruta) del navegador instalado que se usará, o None si no hay.

    Devolver None NO es fatal fuera de Windows: Playwright tira entonces de su
    propio Chromium, que en macOS y Linux sí arranca con ventana (el fallo SxS
    es exclusivo de Windows). Por eso en Windows se busca con más empeño: allí
    tiene que haber un navegador de verdad, y siempre lo hay porque Edge viene
    de serie.
    """
    for nombre, raw in _BROWSERS.get(_familia(), ()):
        path = Path(raw).expanduser()
        if path.exists():
            return nombre, str(path)
    return None


def _familia() -> str:
    if sys.platform.startswith("win"):
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def browser_summary() -> str:
    """Qué navegador se usará, en una línea, para contarlo en el panel."""
    encontrado = system_browser()
    if encontrado:
        return encontrado[0]
    if _familia() == "win32":
        return ""  # en Windows, sin navegador no hay nada que hacer
    return "Chromium (incluido)"


def _launch_hint(exc: Exception, executable: str | None) -> str:
    """Traduce el fallo de arranque a algo accionable en el panel."""
    detail = str(exc).splitlines()[0]
    if not executable and _familia() == "win32":
        return (
            f"{detail} — no se ha encontrado ningún navegador utilizable. Instala "
            "Google Chrome (o Microsoft Edge) y vuelve a intentarlo."
        )
    if not executable:
        return (
            f"{detail} — no hay navegador del sistema y el Chromium incluido no ha "
            "arrancado. En un servidor sin pantalla, arráncalo bajo xvfb-run, o "
            "trae la sesión ya iniciada desde otro equipo (ajustes → importar sesión)."
        )
    return detail


def _limpia_locks(profile_dir: Path) -> None:
    """Borra los locks de instancia única que deja un Chromium mal cerrado.

    Un crash o un cierre a medias deja ``SingletonLock`` y compañía en el perfil,
    y el siguiente arranque aborta con «Failed to create a ProcessSingleton».
    Aquí, con los runs serializados, solo pueden ser huérfanos.
    """
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (profile_dir / name).unlink()
        except OSError:
            pass


def matar_navegadores_del_perfil(profile_dir: Path) -> int:
    """Cierra CUALQUIER navegador que tenga tomado este perfil, y devuelve cuántos.

    El login abre un Chrome/Edge NORMAL sobre el perfil, y ese Chrome suele
    seguir vivo tras cerrar la ventana (se relanza a sí mismo, o queda en la
    bandeja del sistema), reteniendo el perfil. Cerrar por el identificador del
    proceso que lanzamos no basta. Aquí se cierran todos los procesos cuya línea
    de órdenes apunta a ESTE perfil —solo este, nunca el Chrome de siempre del
    usuario, que usa otro ``user-data-dir``—.

    Debe llamarse con el perfil en exclusiva (bajo runner._RUN_LOCK): si no,
    mataría el navegador de una búsqueda legítima en curso.
    """
    try:
        import psutil
    except ImportError:
        return 0
    marca = str(profile_dir.resolve()).lower()
    matados = 0
    for proc in psutil.process_iter(["cmdline"]):
        try:
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if "--user-data-dir" in cmdline and marca in cmdline:
                proc.kill()
                matados += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):  # noqa: BLE001
            continue
    if matados:
        time.sleep(1.5)  # que el SO suelte el perfil antes de reabrirlo
    return matados


def _perfil_ocupado(exc: Exception) -> bool:
    """¿El fallo de arranque es por el perfil aún tomado (no por falta de navegador)?"""
    m = str(exc).lower()
    return any(
        s in m
        for s in (
            "has been closed",
            "target page",
            "processsingleton",
            "failed to create",
            "singletonlock",
            "profiledir",
        )
    )


def _puerto_libre() -> int:
    """Devuelve un puerto TCP libre en 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _espera_cdp(port: int, proceso) -> None:
    """Espera a que el Chrome recién arrancado publique /json/version."""
    url = f"http://127.0.0.1:{port}/json/version"
    limite = time.monotonic() + ESPERA_CDP_S
    while True:
        try:
            with urllib.request.urlopen(url, timeout=_CDP_HTTP_TIMEOUT_S) as respuesta:
                if respuesta.status == 200:
                    return
        except Exception:  # noqa: BLE001 - el puerto aún no está listo; se reintenta
            pass
        if proceso.poll() is not None:
            raise LiveAdapterError(
                f"Chrome se cerró al arrancar (código {proceso.returncode}) antes de "
                f"abrir el puerto de depuración {port}; si no hay pantalla, revisa "
                f"que DISPLAY apunte al Xvfb del login asistido"
            )
        if time.monotonic() >= limite:
            raise LiveAdapterError(
                f"Chrome no abrió el puerto de depuración {port} en {ESPERA_CDP_S:g} s"
            )
        time.sleep(_CDP_SONDEO_S)


class LiveAdapterError(RuntimeError):
    #: ¿Puede un reintento arreglar este fallo? El filtro de reintentos del
    #: runner pregunta a la excepción antes que a su texto: casar cadenas es
    #: frágil (cambiar una palabra del mensaje reactivó un reintento dañino).
    reintentable = True


class SinSesionError(LiveAdapterError):
    """No hay sesión de Reuters viva: hace falta que un humano entre a mano.

    Reintentar no puede arreglarlo —la sesión no va a aparecer sola— y sí hacer
    daño: cada golpe extra contra el muro empeora la reputación del navegador.
    """

    reintentable = False


class BloqueoIpError(LiveAdapterError):
    """Reuters tiene bloqueada la IP del servidor: no se toca hasta que acabe la pausa.

    No es un captcha ni lo arregla nadie: reintentar solo alarga el bloqueo. El
    aviso ya salió al abrirse la pausa (reuters_bloqueo.anota), así que el
    runner no lo repite como «agencia caída».
    """

    reintentable = False


class LiveAdapter(BaseAdapter):
    """Playwright-backed base (perfil persistente, sin ventanas por defecto)."""

    #: Ventana visible. Solo la pide el login manual (scripts/login_reuters.py),
    #: donde el humano tiene que ver el formulario y el CAPTCHA. Con False manda
    #: ``playwright.headless`` de la configuración, y si aun así toca correr
    #: headed (Linux bajo Xvfb), la ventana se abre fuera de la pantalla para no
    #: aparecer encima de lo que estés haciendo.
    show_window = False

    #: Arranca Chrome tal cual (subprocess) y se conecta por CDP en vez de usar
    #: launch_persistent_context. Lo pide el login asistido de Reuters: DataDome
    #: bloquea en el login al Chrome lanzado por Playwright.
    via_cdp: bool = False

    def __init__(self, settings, credentials):
        super().__init__(settings, credentials)
        self._pw = None
        self._context = None
        self._page = None
        self._cdp_proc = None
        self._logged_in = False

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> None:
        from playwright.sync_api import sync_playwright

        pw_conf = self.settings.playwright
        profile_dir = perfil_del_navegador(self.settings, self.agency)
        profile_dir.mkdir(parents=True, exist_ok=True)
        executable = pw_conf.executable_path
        if not executable:
            encontrado = system_browser()
            executable = encontrado[1] if encontrado else None

        try:
            if self.via_cdp:
                self._abrir_cdp(sync_playwright, pw_conf, profile_dir, executable)
            else:
                self._abrir_playwright(sync_playwright, pw_conf, profile_dir, executable)

            if self.requires_login:
                self._ensure_login()
        except BaseException:
            # Si open() fracasa a medias (el navegador no arranca, el login
            # lanza), hay que recoger lo ya arrancado AQUÍ: quien nos llamó
            # nunca tendrá el adaptador, así que nadie más puede cerrarlo. La
            # fuga no era teórica: el sync de Playwright deja su bucle de
            # asyncio CORRIENDO en el hilo (greenlets), y el reintento de la
            # ingesta —mismo hilo— moría con «Sync API inside the asyncio
            # loop», tapando el error de verdad con uno indescifrable. Además
            # quedaban vivos el driver y el navegador.
            try:
                self.close()
            except Exception:  # noqa: BLE001 - no puede tapar el error original
                pass
            raise

    def _abrir_playwright(self, sync_playwright, pw_conf, profile_dir: Path, executable: str | None) -> None:
        """Abre el contexto persistente con Playwright (comportamiento de siempre)."""
        # Huella: NADA de user-agent falso ni parches JS "stealth". DataDome
        # coteja UA vs navigator.platform vs client hints: un UA de Windows
        # sobre un Chromium Linux (o plugins inventados) delata más que el
        # navegador real. Lo único que se toca es el flag AutomationControlled
        # (navigator.webdriver=false) y se quita --enable-automation que
        # Playwright añade por defecto (infobar de "controlado por software").
        # Solo en Linux sin GPU (NAS headless bajo Xvfb) forzamos ANGLE/EGL para
        # que el WebGL salga como "Mesa llvmpipe" en vez de "SwiftShader" (señal
        # de bot típica de headless). En Windows/macOS con Chrome real y GPU se
        # deja el backend NATIVO (ANGLE D3D11/Metal): es la huella normal del
        # navegador del usuario, la que mejor pasa DataDome.
        args = ["--no-sandbox", "--disable-blink-features=AutomationControlled"]
        if sys.platform.startswith("linux"):
            args += ["--ignore-gpu-blocklist", "--use-gl=angle", "--use-angle=gl-egl"]

        # Verificado 08-2026 con Chrome real y la sesión ya guardada en el
        # perfil: DataDome deja pasar el headless nuevo de Chrome igual que el
        # headed (lo que bloqueaba era el headless del Chromium empaquetado).
        # Así que por defecto no se abre ninguna ventana. Si aun así se corre
        # headed y nadie ha pedido ver la ventana, se manda fuera de pantalla.
        headless = pw_conf.headless and not self.show_window
        if not headless and not self.show_window:
            args.append("--window-position=-32000,-32000")

        launch = dict(
            user_data_dir=str(profile_dir),
            headless=headless,
            args=args,
            ignore_default_args=["--enable-automation"],
            locale="es-ES",
            timezone_id="Europe/Madrid",
            viewport={"width": 1440, "height": 900},
        )
        if executable:
            launch["executable_path"] = executable

        self._pw = sync_playwright().start()
        self._context = self._lanzar(launch, profile_dir, executable)
        self._context.set_default_timeout(pw_conf.timeout_ms)
        self._page = self._context.new_page()

    def _abrir_cdp(self, sync_playwright, pw_conf, profile_dir: Path, executable: str | None) -> None:
        """Arranca Chrome tal cual y se conecta a él por CDP.

        DataDome sirvió en el login de Reuters el marco «Access is temporarily
        restricted» al Chrome lanzado por Playwright (15-12-2026); el mismo
        Chrome arrancado como subprocess y conectado por CDP pasó limpio. Sin
        flags de automatización ni de GPU: solo los de un arranque normal con
        perfil y depuración local.
        """
        if not executable:
            raise LiveAdapterError(
                "no se ha encontrado ningún navegador para el login asistido de Reuters; "
                "instala Google Chrome (o Microsoft Edge) o configura playwright.executable_path"
            )
        locks = any(
            (profile_dir / name).exists()
            for name in ("SingletonLock", "SingletonSocket", "SingletonCookie")
        )
        _limpia_locks(profile_dir)
        if locks:
            matar_navegadores_del_perfil(profile_dir)

        port = _puerto_libre()
        orden = [
            executable,
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if sys.platform.startswith("linux"):
            orden.append("--no-sandbox")
        orden += ["--lang=es-ES", "--window-size=1440,900", "about:blank"]

        try:
            proceso = subprocess.Popen(orden, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise LiveAdapterError(_launch_hint(exc, executable)) from exc
        self._cdp_proc = proceso

        _espera_cdp(port, proceso)
        self._pw = sync_playwright().start()
        browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        self._context = browser.contexts[0]
        self._context.set_default_timeout(pw_conf.timeout_ms)
        paginas = getattr(self._context, "pages", None) or []
        self._page = paginas[0] if paginas else self._context.new_page()

    def _lanzar(self, launch: dict, profile_dir: Path, executable: str | None):
        """Abre el contexto persistente, reintentando ante una carrera de perfil.

        Chromium solo admite UN proceso por ``user-data-dir``. Aunque los runs
        van serializados (runner._RUN_LOCK), el Chromium del run anterior tarda
        un poco en morir tras ``close()``, y si el siguiente arranca antes de que
        suelte el perfil, un Chrome/Edge real reenvía al que agoniza y se cierra
        —«Target page, context or browser has been closed»— en vez de arrancar.
        Se reintenta dándole ese margen. Un fallo que NO es de perfil (no hay
        navegador, binario que no arranca) se relanza al momento, sin esperas.
        """
        ultimo: Exception | None = None
        for intento in range(4):
            _limpia_locks(profile_dir)
            try:
                return self._pw.chromium.launch_persistent_context(**launch)
            except Exception as exc:  # noqa: BLE001 - se clasifica justo abajo
                ultimo = exc
                if not _perfil_ocupado(exc) or intento == 3:
                    raise LiveAdapterError(_launch_hint(exc, executable)) from exc
                # El perfil está tomado por otro navegador (típico: el Chrome del
                # login, que sigue vivo). Se corre bajo el lock, así que ese otro
                # navegador es ilegítimo: se cierra y se reintenta.
                matar_navegadores_del_perfil(profile_dir)
                time.sleep(2)
        raise LiveAdapterError(_launch_hint(ultimo, executable))  # inalcanzable

    def _termina_cdp(self) -> None:
        """Termina el Chrome arrancado por subprocess. Idempotente y sin lanzar."""
        proceso = self._cdp_proc
        self._cdp_proc = None
        if proceso is None:
            return
        try:
            if proceso.poll() is not None:
                return
            proceso.terminate()
        except Exception as exc:  # noqa: BLE001 - el cierre no puede fallar
            log.warning("no se pudo terminar el Chrome del perfil: %s", type(exc).__name__)
            return
        try:
            proceso.wait(timeout=ESPERA_CIERRE_CDP_S)
        except Exception:  # noqa: BLE001 - si no acaba a tiempo, se mata
            try:
                proceso.kill()
            except Exception as exc:  # noqa: BLE001 - el cierre no puede fallar
                log.warning("no se pudo matar el Chrome del perfil: %s", type(exc).__name__)

    def close(self) -> None:
        try:
            if self._context:
                try:
                    self._context.close()
                except Exception as exc:  # noqa: BLE001 - cerrar nunca lanza
                    log.warning("no se pudo cerrar el contexto del navegador: %s", type(exc).__name__)
        finally:
            try:
                if self._pw:
                    try:
                        self._pw.stop()
                    except Exception as exc:  # noqa: BLE001 - cerrar nunca lanza
                        log.warning("no se pudo parar Playwright: %s", type(exc).__name__)
            finally:
                self._pw = self._context = self._page = None
                self._termina_cdp()

    # -- helpers -----------------------------------------------------------
    @property
    def page(self):
        if self._page is None:
            raise LiveAdapterError("browser not opened; call open() first")
        return self._page

    def _ensure_login(self) -> None:
        """Deja el adaptador con sesión, o falla explicando qué falta.

        NO se exigen credenciales aquí: lo normal es que la sesión ya viva en el
        perfil persistente porque el usuario entró a mano una vez, y en ese caso
        no hace falta tener el usuario y la contraseña en ningún fichero. Cada
        adaptador decide en su ``login()`` si le hacen falta.
        """
        if self._logged_in:
            return
        self.login()
        self._logged_in = True

    def login(self) -> None:  # pragma: no cover - overridden
        pass

    def bg_image_url(self, selector: str) -> str | None:
        """Read the CSS background-image URL of an element (lazy previews)."""
        try:
            css = self.page.eval_on_selector(selector, "el => getComputedStyle(el).backgroundImage")
        except Exception:
            return None
        m = _BG_URL_RE.search(css or "")
        return m.group(1) if m else None

    def autoscroll(self, rounds: int = 6, pause: float = 1.4) -> None:
        last = 0
        for _ in range(rounds):
            self.page.mouse.wheel(0, 3000)
            time.sleep(pause)
            h = self.page.evaluate("document.body.scrollHeight")
            if h == last:
                break
            last = h

    # -- download ----------------------------------------------------------
    def download(self, asset: RawAsset, dest_dir) -> DownloadedFiles:
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        headers = {
            "Referer": f"https://www.{self.agency}connect.com/",
            "Origin": f"https://www.{self.agency}connect.com",
        }
        preview_path = thumb_path = None
        total = 0
        if asset.preview_url:
            body = self._fetch(asset.preview_url, headers)
            preview_path = dest / "preview.jpg"
            preview_path.write_bytes(body)
            total += len(body)
        if asset.thumbnail_url and asset.thumbnail_url != asset.preview_url:
            tb = self._fetch(asset.thumbnail_url, headers)
            thumb_path = dest / "thumb.jpg"
            thumb_path.write_bytes(tb)
            total += len(tb)
        elif preview_path:
            thumb_path = preview_path

        if total == 0:
            raise LiveAdapterError(f"{self.agency}: no image for {asset.external_id}")
        return DownloadedFiles(
            preview_path=str(preview_path) if preview_path else None,
            thumbnail_path=str(thumb_path) if thumb_path else None,
            file_bytes=total,
        )

    def _fetch(self, url: str, headers: dict) -> bytes:
        resp = self._context.request.get(url, headers=headers)
        if not resp.ok:
            raise LiveAdapterError(f"download {resp.status} for {url}")
        return resp.body()
