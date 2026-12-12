# Gesture Media Panel — Extensión Chrome / Edge (MV3)

Esta extensión conecta tu navegador directamente con **Gesture Media Panel** (`ws://127.0.0.1:8765/ws/v1`) para habilitar **scrubbing continuo y fluido frame a frame** al pellizcar y arrastrar horizontalmente sobre videos y audio web (YouTube, Twitch, Vimeo, Netflix, Spotify Web y Facebook), silenciando temporalmente el reproductor mientras arrastrás para evitar chasquidos y mostrando un HUD flotante con el tiempo exacto.

## Instalación en 3 pasos

### 1. Cargar la extensión descomprimida
- **Google Chrome**: abrí `chrome://extensions`
- **Microsoft Edge**: abrí `edge://extensions`
- Activá **Modo de desarrollador** (*Developer mode*).
- Hacé clic en **Cargar descomprimida** (*Load unpacked*) y seleccioná esta carpeta `browser-extension/`.

### 2. Copiar el ID de la extensión
- En la tarjeta de **Gesture Media Panel — Smooth Video Scrub**, copiá el **ID** de 32 caracteres (por ejemplo: `abcdefghijklmnopqrstuvwxyzabcdef`).

### 3. Autorizar el origen en Gesture Media Panel
Por seguridad anti-CSWSH, el servidor local solo acepta conexiones WebSocket desde orígenes autorizados explícitamente. Podés autorizar la extensión de cualquiera de estas dos formas:

- **Desde el Panel Web** (`http://127.0.0.1:8765`):
  1. Pegá `chrome-extension://<TU_ID>` (o directamente `<TU_ID>`) en el campo **Extensión Chrome/Edge autorizada**.
  2. Hacé clic en **Aplicar y Guardar**.
- **Editando `config.json`** (en `%LOCALAPPDATA%\gesture-media-panel\config.json` o vía `PUT /api/config`):
  ```json
  {
    "allowed_extension_origins": [
      "chrome-extension://<TU_ID>"
    ]
  }
  ```

Una vez autorizada, la extensión se reconecta automáticamente y el panel mostrará **Extensión Fase 2: conectada**.
