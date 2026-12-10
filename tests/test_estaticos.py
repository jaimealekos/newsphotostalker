"""Estáticos: sello de versión en la URL y revalidación en vez de caché.

El fallo que cubren estas pruebas: tras desplegar el calendario de resultados,
el panel se seguía viendo con el CSS y el JS viejos (un botón sin icono y sin
clic). La página es dinámica y llegaba nueva, pero `/static/app.js` y
`/static/styles.css`, sin `Cache-Control`, los servía el navegador de su propia
caché sin preguntar.
"""

from __future__ import annotations

from app import main
from app.config import BUNDLE_DIR


def test_el_sello_de_un_estatico_es_su_fecha_de_modificacion():
    fichero = BUNDLE_DIR / "app" / "static" / "app.js"

    assert main._static_version("app.js") == str(int(fichero.stat().st_mtime))


def test_un_estatico_que_no_existe_no_rompe_la_plantilla():
    assert main._static_version("no-existe.js") == "0"


def test_las_plantillas_piden_css_y_js_con_sello():
    base = (BUNDLE_DIR / "app" / "templates" / "base.html").read_text(encoding="utf-8")

    assert "styles.css?v={{ static_version('styles.css') }}" in base
    assert "app.js?v={{ static_version('app.js') }}" in base


def test_el_montaje_de_estaticos_obliga_a_revalidar():
    montaje = next(
        ruta for ruta in main.app.routes if getattr(ruta, "path", "") == "/static"
    )

    assert isinstance(montaje.app, main._EstaticosSinCache)
