# ATEM Control Nube

Controla los ATEM de la oficina desde el navegador: Program, Preview, CUT, AUTO, T-bar, tipo de transición, DSK, fundido a negro (FTB), macros, streaming y grabación. Soporta varios equipos y varios M/E (por ejemplo, un Constellation 4 M/E).

## Cómo funciona
El navegador no puede hablar directamente con un ATEM. Por eso este programa (el "puente") corre en un equipo de la red de la oficina: habla con los ATEM y le sirve la página al navegador.

    Navegador  ⇄  Puente (este programa, puerto 3000)  ⇄  ATEM (puerto UDP 9910)

## Requisitos
- Un equipo con Windows o Mac en la misma red que los ATEM.
- Node.js 18 o superior (https://nodejs.org, versión LTS).

## Instalación
1. Copia la carpeta `atem-control-nube` al equipo.
2. Edita `atem.config.json` con el nombre y la IP de cada ATEM. También puedes agregarlos desde la página, con el botón **Equipos**.
3. Doble clic en `INICIAR-Windows.bat` (o en `INICIAR-Mac.command` en Mac).
   La primera vez instala las dependencias.
4. Se abre http://localhost:3000. Desde otro equipo de la red, usa la dirección que muestra la ventana negra, por ejemplo `http://192.168.10.25:3000`.

## PIN (recomendado)
Cualquiera en la red que abra la página puede cambiar el aire. Para pedir un PIN, escríbelo en `"pin"` dentro de `atem.config.json` y reinicia el puente.

## Notas
- Los monitores muestran el nombre de la fuente, no el video: el ATEM no manda video por la red.
- No cierres la ventana negra mientras uses el panel.
- Si un ATEM aparece "sin conexión", revisa su IP en ATEM Setup y que el equipo pueda hacer ping a esa IP.
- Si abres el archivo `public/index.html` directamente, funciona en modo demo (simulado).

## Versión que se actualiza sola (Mac)
La carpeta `launcher/` es lo que se instala una sola vez en el Mac de la oficina, junto con Node.js portátil en `launcher/node/`. Al abrir `ABRIR-ATEM-CONTROL.command`, `updater.js` descarga de este repositorio la última versión en `app/` y la arranca. El botón **Actualizar** del panel reinicia y vuelve a buscar cambios. `atem.config.json` se queda en el Mac y nunca se sube.
