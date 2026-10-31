# Contrato: pausa de Reuters por bloqueo de IP

## Para qué
DataDome puede bloquear la IP del servidor con la página «El acceso está
restringido temporalmente» (visto el 31-10-2026 en ZOETROPE, IP 79.117.21.51).
No es un captcha: nadie puede pasarlo, ni a mano ni en automático, y cada visita
mientras dura puede alargarlo. Cuando se ve, la app deja de tocar Reuters
durante `reuters_bloqueo_pausa_horas` (por defecto 24) y avisa una sola vez.

## Detección: `ReutersAdapter.bloqueo_ip() -> bool` (app/ingest/reuters.py)
Verdadero si se cumple cualquiera de las dos:
- algún marco de la página tiene una URL de `captcha-delivery.com` con el
  parámetro `t=bv` (bloqueo; `t=fe` es el captcha resoluble y NO cuenta);
- el texto de algún marco contiene «restringido temporalmente» o «temporarily
  restricted» (sin distinguir mayúsculas).
Una excepción al mirar un marco no cuenta como bloqueo: se pasa al siguiente.
Los marcadores van en constantes con nombre y un comentario con la fecha en que
se vieron.

## Estado: `app/ingest/reuters_bloqueo.py`
- `anota(settings, donde: str) -> bool`: guarda `data/reuters_bloqueo.json`
  (`desde`, `hasta`, `donde`) con escritura atómica en UTF-8. Devuelve True si
  abre una pausa nueva, o False si ya había una activa (no la alarga). Al abrir
  una pausa nueva manda un aviso suelto (`alerts.informa`) con el asunto
  «[newsphotostalker] Reuters ha bloqueado la IP del servidor». El cuerpo dice
  que no es un captcha, que no hay que hacer nada, hasta cuándo dura la pausa y
  que al acabar el keep-alive vuelve a mirar solo.
- `activo(settings) -> datetime | None`: el `hasta` si la pausa sigue vigente,
  o None. Un fichero ilegible cuenta como pausa activa hasta 24 h después de su
  fecha de modificación (ante la duda, no se toca Reuters) y se anota en el log.
- Sin borrado manual: la pausa caduca sola.

## Dónde se mira
- **Keep-alive** (`keepalive.py`): si hay pausa activa, no abre el navegador,
  anota la señal con motivo «pausa por bloqueo de IP» y sale sin avisar. Si al
  mirar ve el bloqueo (antes de clasificar la sesión), `anota` y sale: ni
  sospecha, ni aviso de caducada, ni login automático.
- **Búsquedas de Reuters** (`runner` / adaptador): con pausa activa no abren el
  navegador; el run acaba con un error propio, `BloqueoIpError`, cuyo mensaje
  dice hasta cuándo dura la pausa. Ese error NO dispara el aviso de «reuters ha
  dejado de funcionar» (ya avisó `anota`). Si una búsqueda ve el bloqueo,
  `anota` y lanza `BloqueoIpError`.
- **Login asistido** (`reuters_asistido.py`): con pausa activa, `arranca` no
  lanza nada y el estado dice «Reuters ha bloqueado la IP; espera hasta <hora>».
  Si el flujo ve el bloqueo mientras sondea, `anota` y termina enseguida (sin
  esperar al límite) con ese mismo mensaje. El bloqueo NO se trata como captcha.
- **Login automático**: no hace falta tocarlo; solo lo llama el keep-alive, que
  ya sale antes.
- `login_novnc.sh` no cambia.

## Configuración
`reuters_bloqueo_pausa_horas: 24`: entero >= 1, validado como
`reuters_autologin_pausa_horas`. Va en `config.example.yaml`, MANUAL y README.

## Pruebas (sin red)
- `bloqueo_ip`: un marco con `t=bv` da True; con `t=fe`, False; el texto en un
  marco da True; un marco que lanza excepción no cuenta.
- `anota`/`activo`: abre una pausa y avisa una vez; una segunda llamada no alarga
  la pausa ni vuelve a avisar; la pausa caduca; un fichero ilegible cuenta como
  pausa activa.
- Keep-alive con pausa activa no abre el adaptador; con el bloqueo a la vista,
  anota sin avisar de caducada y sin llamar al login automático.
- Una búsqueda con pausa activa no abre el navegador, lanza `BloqueoIpError` y no
  dispara el aviso de agencia caída.
- Login asistido: con pausa activa no arranca; con el bloqueo visto a mitad,
  anota y acaba enseguida.
