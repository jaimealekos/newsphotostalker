#!/bin/sh
# Abre un SOCKS5 en :1080 hacia TUNNEL_HOST. Si la conexión cae, ssh sale y Docker reinicia el contenedor.
set -eu
: "${TUNNEL_HOST:?falta TUNNEL_HOST (usuario@host del otro extremo)}"
: "${TUNNEL_PORT:=22}"
if [ ! -f /tunnel/id_ed25519 ] || [ ! -f /tunnel/known_hosts ]; then
    echo "Faltan /tunnel/id_ed25519 o /tunnel/known_hosts: créalos en ./tunnel del host (ver deploy/README.md)" >&2
    exit 1
fi
mkdir -p /root/.ssh
install -m 600 /tunnel/id_ed25519 /root/.ssh/id_ed25519
install -m 644 /tunnel/known_hosts /root/.ssh/known_hosts
exec ssh -N -D 0.0.0.0:1080 -p "$TUNNEL_PORT" \
    -o BatchMode=yes -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    "$TUNNEL_HOST"
