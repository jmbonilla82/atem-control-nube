# ATEM Control Nube

Controla los ATEM desde el navegador: Program/Preview, CUT, AUTO, T-bar, transiciones, DSK, FTB, macros, streaming y grabación. Soporta varios equipos y varios M/E.

## Abrir (Mac de la oficina)
En Terminal, pega:

    curl -fsSL https://raw.githubusercontent.com/jmbonilla82/atem-control-nube/main/atem_control.py | python3 -

Se abre http://localhost:3000. Cada vez que lo abres descarga la última versión. El botón **Actualizar** del panel hace lo mismo sin cerrar nada.

## Configuración
`~/ATEM-Control/atem.config.json` (se queda en el Mac, nunca se sube):
- `devices`: nombre e IP de cada ATEM (también desde el botón **Equipos**).
- `host`: `127.0.0.1` solo este Mac; `0.0.0.0` toda la red (pon un `pin`).
- `pin`: clave para entrar al panel.

Solo usa Python 3 de serie, sin instalar nada. Si abres `public/index.html` directamente, funciona en modo demo.
