# Módulo de descarga propio para Getty

Guía para escribir e instalar el módulo que usa newsphotostalker para pedir páginas y
fotos de Getty. Datos comprobados en ZOETROPE el 02-11-2026.

**Qué no cubre:** cómo pasar el reto de Cloudflare ni cómo hacer que las peticiones
parezcan de un navegador. Esa parte del módulo la decide y la escribe el dueño, y
Claude no la escribe, no la aconseja y no la prueba contra Getty. Esta guía cubre todo
lo demás.

## Contexto

- **Situación:** desde el 30-10-2026 a las 22:44 UTC, Getty responde 403 a todas las
  peticiones de la app. `www.gettyimages.com` ha pasado de CloudFront a Cloudflare, que
  pone un reto con JavaScript («Just a moment…») que curl no puede pasar.
- **No es la IP:** desde la misma IP, un navegador normal entra sin reto.
- **API oficial:** solo para clientes de pago, a través de su comercial.
- **Estado de producción:**
  - Las 4 búsquedas de Getty están desactivadas: Pablo Blázquez, Manu Brabo, Alejandro
    Martínez Vélez y Fernando Sánchez.
  - No hay ninguna búsqueda de AFP.
  - `fetcher` no está configurado.
  - AP (12 búsquedas) y Reuters (6) no pasan por este módulo.
- **Frecuencia:** el lote corre una vez cada 24 horas desde las 07:00, con un adelanto
  aleatorio de hasta 20 minutos. El programa no admite menos de 24 horas.

## Rutas

Todo está en ZOETROPE (`ssh zoe` desde BESTIA), en Docker Compose.

| Qué | En ZOETROPE | Dentro del contenedor |
|---|---|---|
| Carpeta del programa | `~/newsphotostalker` | `/srv/app` |
| Datos | `~/newsphotostalker/data` | `/srv/app/data` |
| **Tu módulo** | `~/newsphotostalker/data/getty_fetch.py` | `/srv/app/data/getty_fetch.py` |
| Configuración | `~/newsphotostalker/config.local.yaml` | `/srv/app/config.local.yaml` (solo lectura) |
| Estado del retroceso | `~/newsphotostalker/data/agency_backoff.json` | `/srv/app/data/agency_backoff.json` |

- **Servicio de Compose:** `newsphotostalker`. **Python del contenedor:** 3.12.3.
- **Panel:** <http://<ip-tailnet>:8000> (IP de la tailnet).
- **Código de desarrollo:** `F:\code\github\newsphotostalker`.

`data/` es un volumen: el módulo sobrevive a las reconstrucciones de la imagen y no
entra en git.

Código que lo usa:

- `app/ingest/fetch_externo.py`: carga el módulo y lo llama.
- `app/ingest/http_base.py`: `get_html` y `_fetch_bytes` lo usan en lugar de curl.
- `app/config.py`: lee `agencies.<agencia>.fetcher`.
- `tests/test_fetch_externo.py`: pruebas.

## Lo que tiene que cumplir

```python
def fetch(url: str, timeout: int) -> tuple[int, bytes]:
    """Devuelve (código HTTP, cuerpo)."""
```

- **`url`:** puede ser una página de búsqueda o una foto. La misma función sirve para
  las dos.
- **`timeout`:** segundos; la app pasa 40.
- **Cuerpo:** siempre `bytes`, también en las páginas. La app las decodifica como UTF-8.
- **Errores HTTP:** devuelve el código real (403, 429…), sin lanzar una excepción.
- **Redirecciones:** las sigue tu función. La app solo mira el resultado final.
- **Reintentos:** no hacen falta. Si los pones, que no insistan ante un 403 o un 429.
- **Variables globales del módulo:** se conservan entre llamadas, porque se carga una
  sola vez por proceso. Sirven para reutilizar una sesión.
- **Concurrencia:** no he comprobado si la app puede llamar a `fetch` desde varios hilos.
  Si guardas una sesión global, evita que dependa de eso.

## Esqueleto

Cumple el contrato con la librería estándar. **Tal cual, Cloudflare lo seguirá cortando**:
el interior de `fetch` es lo que tienes que cambiar.

```python
"""data/getty_fetch.py"""
import urllib.error
import urllib.request


def fetch(url: str, timeout: int) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
```

## Instalación

### 1. Crear el fichero

En `~/newsphotostalker/data/getty_fetch.py`, en ZOETROPE.

### 2. Si importa librerías externas

La imagen solo trae lo de `requirements.txt`. Añade la librería con su versión fijada y
reconstruye. Lo que instales a mano dentro del contenedor se pierde al reconstruir.

```bash
cd ~/newsphotostalker && docker compose up -d --build
```

Ojo: `requirements.txt` está en git. Sube ese cambio también al repositorio de BESTIA, o
chocará con el siguiente despliegue (`git push zoe main`).

### 3. Comprobar que carga

Contra una web neutra, sin tocar Getty. Debe imprimir `200` y un tamaño:

```bash
cd ~/newsphotostalker && docker compose exec newsphotostalker python -c "import sys; sys.path.insert(0,'data'); import getty_fetch as g; s,b=g.fetch('https://example.com',40); print(s,len(b))"
```

### 4. Configurarlo

En `config.local.yaml`, añade la línea `fetcher` a la sección `getty`, sin tocar lo demás:

```yaml
agencies:
  getty:
    enabled: true
    fetcher: getty_fetch.py
```

La ruta es relativa a `data/`. Un valor que no acabe en `.py` impide arrancar la app, con
un error que nombra la clave.

### 5. Reiniciar

```bash
cd ~/newsphotostalker && docker compose restart
```

Hay que reiniciar también cada vez que edites el módulo.

### 6. Reactivar las búsquedas

En el panel, marca como **activas** las 4 búsquedas de Getty. Con el botón ↻ de una de
ellas puedes probarla sin esperar al lote. Empieza por una sola.

## Comportamiento

| Lo que hace tu `fetch` | Lo que hace la app |
|---|---|
| Devuelve un código menor de 400 | Usa el cuerpo |
| Devuelve 403 o 429 | Pone a la agencia en retroceso y salta sus búsquedas hasta que acabe |
| Devuelve otro código de 400 o más | Falla la búsqueda con ese código |
| Lanza una excepción | Falla la búsqueda: `el módulo … falló: Tipo: mensaje` |
| El fichero no existe | Falla la búsqueda: `no existe el módulo de descarga …` |
| No define `fetch` | Falla la búsqueda: `… no define fetch(url, timeout)…` |

Con un 200 cuya página no traiga fotos (por ejemplo, un reto servido con 200), la app no
encontrará tarjetas. No he comprobado cómo clasifica ese caso. Si salen «0 result
cards», mira primero qué ha devuelto tu módulo.

## Si algo falla

**Retroceso.** Va de 30 minutos a 24 horas, sube un escalón con cada bloqueo y vuelve a
cero tras una búsqueda buena. Getty se bloqueó varias veces antes de desactivarse, así
que puede seguir en retroceso. Mira su estado en `data/agency_backoff.json`. Mientras
dure, el lote la salta y el módulo no llega a llamarse. No borres el fichero para saltarte
la espera sin parar antes el contenedor.

**Logs:**

```bash
cd ~/newsphotostalker && docker compose logs --since 1h newsphotostalker 2>&1 | grep -iE "getty|fetch" | tail -20
```

**Avisos.** Getty está en `alerts.agencies`, así que si falla te llegará «getty ha dejado
de funcionar», una sola vez hasta que se recupere.

**Volver atrás:**

1. Desactiva las 4 búsquedas en el panel.
2. Quita la línea `fetcher` de `config.local.yaml`.
3. Reinicia.

Sin ese ajuste, Getty vuelve a curl de serie.

## Riesgos

- Los términos de uso de Getty y lo que pueda hacer con la IP o con una cuenta quedan bajo
  tu responsabilidad.
- Esa IP (79.117.21.51) la comparte toda la casa y Reuters la bloqueó el 31-10. Si Getty
  o Cloudflare toman represalias, pueden afectar al resto de lo que sale por ella.
- Cuanto menos pidas, mejor: empieza por una búsqueda y mantén el lote cada 24 horas.
