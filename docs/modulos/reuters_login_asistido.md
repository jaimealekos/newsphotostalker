# Contrato: login asistido de Reuters (un enlace)

## Para qué
Cuando la sesión de Reuters cae y el login automático se encuentra el captcha de
DataDome, el humano solo tiene que abrir un enlace y resolver el captcha. Nada de
terminal, `ssh`, `login_novnc.sh` ni «pulsa Intro». Lo demás lo hace la app:
rellena usuario y contraseña, detecta que ha entrado, guarda la sesión y avisa.

El captcha lo resuelve siempre el humano. La app no lo salta, no lo esquiva y no
teclea nada mientras está a la vista.

## Flujo
1. El keep-alive confirma la caída y llama a `reuters_autologin.intenta_login`,
   como ahora. Si sale `captcha`, el aviso de caducada lleva el **enlace del
   panel** `GET /reuters/asistido`, no las instrucciones de `login_novnc.sh`.
   `instrucciones_login()` en Docker devuelve ese enlace.
2. El humano abre el enlace cuando quiera, sea a la hora que sea. La página
   arranca el flujo (con POST desde la propia página, que no se dispara dos veces
   si ya hay uno en marcha) y muestra un botón grande que abre noVNC, más el
   estado en vivo (consulta periódica a un endpoint JSON de estado).
3. El flujo, en un hilo, con `runner._RUN_LOCK` durante toda su vida:
   - arranca x11vnc sobre el display `:99` del contenedor, con contraseña
     aleatoria nueva y solo en localhost, y websockify en 6080 hacia él. Los dos
     se paran al acabar el flujo, pase lo que pase (`finally`);
   - abre el `ReutersAdapter` con la ventana **visible** en pantalla
     (`show_window = True` en la instancia), en `/login`;
   - espera a que no haya captcha a la vista (consulta cada pocos segundos);
   - con el captcha resuelto, teclea usuario y luego contraseña, con los pasos
     de `reuters_autologin`. Si vuelve a salir captcha, espera de nuevo;
   - el humano puede teclear él también: vale cualquier camino que acabe de
     vuelta en reutersconnect.com fuera de `/login` con sesión válida;
   - con éxito llama a `marca_login_humano(settings, via="login asistido")`,
     rearma el canal `reuters-sesion` como hace el keep-alive tras un login
     automático correcto, borra la sospecha y manda `alerts.informa` con «sesión
     de Reuters rehecha» y los días que aguantó la anterior;
   - límite total: `reuters_asistido_minutos` (por defecto 15). Al pasarlo,
     cierra todo y deja el estado en «caducado; vuelve a abrir el enlace».
4. Con el flujo acabado, el perfil queda libre y las búsquedas siguen.

## Frenos (los de `reuters_autologin` siguen valiendo)
- Nunca se teclea con el captcha a la vista.
- La contraseña se envía como mucho una vez por flujo. Si no entra (fallo),
  no se reintenta: el humano la teclea a mano en el noVNC.
- Si el estado de `reuters_autologin` está bloqueado (un `fallo` previo, o
  `en_curso`/`clave_enviada` sin desenlace), no se autorrellena la contraseña.
  Se rellena solo el usuario y el humano teclea el resto. El éxito del flujo
  cuenta como login humano y desbloquea, como ya hace `marca_login_humano`.
- El flujo asistido no depende de la pausa de 24 h: lo lanza un humano que está
  delante.
- Un solo flujo a la vez; un segundo POST devuelve el estado del que corre.
- La contraseña de x11vnc es aleatoria por flujo y nunca sale en logs. Va en el
  enlace a noVNC que muestra la página del panel (autenticada), no en el correo.

## Configuración (`config.py`, `config.example.yaml`)
- `reuters_asistido_minutos: 15`: entero >= 1, validado como los de autologin.
- `novnc_url`: URL base pública del noVNC tal como se abre desde el navegador
  del humano, por defecto `http://<host del panel>:6080/vnc.html` deducido de la
  petición. Opcional.
- `panel_url`: URL base del panel para los enlaces de los avisos, por ejemplo
  `http://servidor.ejemplo:8000`. Sin él, el aviso dice la ruta `/reuters/asistido` sin
  host.

## Imagen y despliegue
- `deploy/docker/Dockerfile`: añadir x11vnc, novnc, websockify y openbox (los
  paquetes de `Dockerfile.vnc`). `with-xvfb.sh` arranca también openbox sobre
  `:99`, esperando a que gobierne igual que `with-novnc.sh`. x11vnc y websockify
  **no** se arrancan aquí: los lanza el flujo.
- `docker-compose.yml`: publicar `6080:6080`.
- `login_novnc.sh` se queda como vía de reserva, sin cambios de comportamiento.

## Pruebas (sin red, sin Chrome real, sin x11vnc real)
- Flujo con página y adaptador de pega: espera mientras hay captcha y no teclea
  nada; resuelto el captcha teclea usuario y contraseña; con éxito marca login
  humano y avisa; con el límite agotado acaba en caducado y para los procesos.
- Con el estado bloqueado no se rellena la contraseña.
- Un segundo arranque con uno en marcha no lanza otro.
- Los procesos de VNC se paran también si el flujo lanza.
- La contraseña de Reuters y la de VNC no salen en logs ni en el estado.
- `instrucciones_login()` en Docker da el enlace del panel.
- Endpoints: GET de la página exige usuario del panel; POST arranca; GET JSON de
  estado.
