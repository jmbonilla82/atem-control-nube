#!/bin/bash
# ATEM Control Nube (Mac). No cierres esta ventana mientras uses el panel.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
xattr -dr com.apple.quarantine "$DIR" 2>/dev/null
if [ "$(uname -m)" = "arm64" ]; then NODE="$DIR/node/node-arm64"; else NODE="$DIR/node/node-x64"; fi
chmod +x "$NODE"
export ATEM_CONFIG="$DIR/atem.config.json" ATEM_LAUNCHER=1
FIRST=1
while true; do
  "$NODE" "$DIR/updater.js"
  if [ ! -f "$DIR/app/server.js" ]; then echo "No se pudo descargar el programa. Revisa la conexion a internet."; break; fi
  if [ $FIRST = 1 ]; then (sleep 2; open "http://localhost:3000") & FIRST=0; fi
  "$NODE" "$DIR/app/server.js"
  [ $? -eq 42 ] || break
  echo; echo "Reiniciando para actualizar..."
done
echo
read -n 1 -s -r -p "El panel se detuvo. Presiona una tecla para cerrar..."
