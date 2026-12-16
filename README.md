# ATEM Control Nube

**Fondos programados:** eliges imagen, mesas, fecha y hora de inicio y fin (o permanente). A la hora indicada el programa guarda el fondo actual (posición 1 del media pool), sube el nuevo y, al terminar, devuelve el original. En mesas con HyperDeck pone el still al aire (Media Player 1) y al final vuelve a la entrada del HyperDeck.

También controla los ATEM desde el navegador: Program/Preview, CUT, AUTO, T-bar, transiciones, DSK, FTB, macros, streaming y grabación. Soporta varios equipos y varios M/E.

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

## Importante
- Los cambios se hacen solo si el equipo con el programa está prendido y con el programa abierto. Si estaba cerrado a la hora del cambio, lo aplica al abrirlo; si estuvo cerrado todo el periodo, lo marca como omitido.
- Datos locales: `~/ATEM-Control/` (configuración, `programados.json`, `fondos/`, `respaldos/`).

## Windows
Instalar Python 3 (python.org, o la versión "embeddable" sin instalar). En **cmd** (no PowerShell):

    curl -fsSL https://raw.githubusercontent.com/jmbonilla82/atem-control-nube/main/atem_control.py | python -
