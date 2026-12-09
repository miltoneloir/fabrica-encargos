#!/usr/bin/env bash
# Descarga las fuentes DejaVu que usa image_gen.py.
# Los .ttf no se suben al repo como binarios: este script los baja del
# release oficial de DejaVu (2.37) y deja aquí solo los tres que usa el
# compositor. En el despliegue de Railway las fuentes ya van incluidas
# (se suben con `railway up` desde build/backend/).
set -euo pipefail
cd "$(dirname "$0")"
URL="https://github.com/dejavu-fonts/dejavu-fonts/releases/download/version_2_37/dejavu-fonts-ttf-2.37.tar.bz2"
TMP="$(mktemp -d)"
curl -sL "$URL" -o "$TMP/dj.tar.bz2"
tar -xjf "$TMP/dj.tar.bz2" -C "$TMP"
cp "$TMP/dejavu-fonts-ttf-2.37/ttf/DejaVuSans.ttf" \
   "$TMP/dejavu-fonts-ttf-2.37/ttf/DejaVuSans-Bold.ttf" \
   "$TMP/dejavu-fonts-ttf-2.37/ttf/DejaVuSerif-Bold.ttf" .
rm -rf "$TMP"
ls -la *.ttf
