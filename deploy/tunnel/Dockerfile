# Túnel SOCKS de salida por ruavillalobos (otra IP y otro proveedor) para comprobaciones cruzadas (no para el trabajo de la app).
FROM alpine:3.22
RUN apk add --no-cache openssh-client
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
HEALTHCHECK --interval=60s --timeout=5s --start-period=15s CMD nc -z 127.0.0.1 1080
ENTRYPOINT ["/entrypoint.sh"]
