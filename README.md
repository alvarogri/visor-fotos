# Visor de fotos

Visor local para colecciones grandes: navega por años y meses, agrupa las
versiones de cada foto (JPG editados y RAW) y lista los RAW que todavía no
tienen JPG, aunque los nombres de archivo no coincidan.

Se ejecuta en tu ordenador y se ve en el navegador. No sube nada a internet y
**no modifica tus fotos**.

Al abrir una foto puedes **enviar a la Papelera** la versión que no quieras,
de una en una y con confirmación. Si el disco no tiene Papelera (red o USB en
Windows), no se borra. En Linux necesita `gio`.

## Instalación

Necesitas [Python 3.9 o posterior](https://www.python.org/downloads/).
Descarga el repositorio (Code → Download ZIP, o `git clone`) y arranca:

| Sistema | Cómo arrancar |
|---|---|
| Windows | Doble clic en `INICIAR.bat` |
| macOS | Doble clic en `iniciar.command` |
| Linux | `bash iniciar.sh` |

La primera vez instala las dependencias (necesita internet) y pide la carpeta
de fotos.

- **macOS:** si bloquea el archivo por venir de internet, ejecuta en Terminal
  `bash iniciar.sh` desde la carpeta del proyecto.
- **Ubuntu/Debian:** puede hacer falta `sudo apt install python3-venv python3-tk`.
- **Añadir carpetas:** botón «Añadir carpeta», cuando no esté leyendo fotos.
- **Cambiar de carpetas:** añade `--elegir`, por ejemplo `bash iniciar.sh --elegir`.

## Cómo agrupa las versiones

1. Fecha y hora de disparo (EXIF) y modelo de cámara.
2. Parecido de la imagen, para separar ráfagas del mismo segundo.
3. Si un JPG perdió los metadatos, solo por parecido (aparece marcado). Un
   recorte o una edición fuerte puede no reconocerse.

## Dónde guarda sus datos

Miniaturas, índice y entorno de Python van fuera de tus carpetas de fotos.
Con decenas de miles de fotos pueden ocupar varios GB.

| Sistema | Carpeta |
|---|---|
| Windows | `%LOCALAPPDATA%\VisorFotos` |
| macOS | `~/Library/Application Support/VisorFotos` |
| Linux | `~/.local/share/VisorFotos` |

La variable de entorno `VISOR_DATA` permite elegir otra para el índice y las
miniaturas.

## Limitaciones

No muestra vídeos ni fotos HEIC.

## Pruebas

```
pip install -r requirements.txt
python -m unittest discover -s tests -v
```
