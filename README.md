# OctoPrint-MKSAssetsUpload (MKS Assets Upload)

OctoPrint plugin that updates the images (icons, logos, preview) and the font
of the **MKS LVGL touch screen UI** (Marlin `TFT_LVGL_UI`, e.g., MKS Robin
Nano V2 + TS35) over USB, without taking the SD card out of the board.

It is a companion of [SD Binary Upload](https://github.com/lincolncoutinho/LCoutinho-OctoPrint-SDBinaryUpload)
and uses the same binary transfer, but it needs a **modified Marlin** (see
[Requirements](#requirements)).

## How it works

The plugin adds an images icon to the top bar. It opens a dialog with two
modes:

| Mode | Files | SD folder | At boot, the firmware... |
| :-- | :-- | :-- | :-- |
| **Icons (partial)** | Some `bmp_*.bin` icons | `/icontmp`, renamed to `/icons` only when every file arrived | adds them to the SPI flash without erasing the others, then renames the folder to `_icons` |
| **Full** | The whole assets folder | `/assettmp`, renamed to `/assets` only when every file arrived | erases and rewrites all images and the font (several minutes), then renames the folder to `_assets` |

Then:

1. The chosen files go from the browser to OctoPrint (OctoPrint's own file
   storage doesn't take `.bin` files).
2. The plugin disconnects OctoPrint from the printer, prepares the folder
   (`M470`, `M471`, `M472`), sends the files in binary mode (`M28 B1`,
   heatshrink compressed) and reboots the board (`M997`).
3. It waits for the board to load the files (see the touch screen) and
   reconnects OctoPrint as soon as the printer answers again (Marlin only
   answers G-code once it has loaded them), or when you click "reconnect
   now" in the dialog.

The files go to a temporary folder (`/icontmp` or `/assettmp`), which the
firmware never loads. It is renamed to `/icons` or `/assets` only after every
file arrived, replacing an older one that wasn't loaded yet. So a failed or
cancelled upload, or even a power cut in the middle, never leaves anything
incomplete for the next boot. A failed or cancelled upload doesn't reboot the
board and deletes the temporary folder. The files staged on the OctoPrint
host are deleted after every transfer.

**Images are converted on the OctoPrint host**: choose `.png` (or BMP, JPEG)
files instead of `.bin`, with the name of the icon they replace (e.g.,
`bmp_xAdd.png`). They become the MKS format (LVGL header + RGB565; `_logo`
480x320 and `_preview` 200x200 without header, size checked); transparency
is dropped. Every icon (converted or `.bin`) is also checked against its SPI
flash slot: the firmware stores icons RLE compressed in 9 KB slots, and an
icon with many shades, gradients or noise would overflow it and corrupt the
next icon. The plugin runs the firmware's compression and refuses those.

Logos (`_logo`, `_titlelogo`) and the preview (`_preview`) need the full mode.
The partial mode has room for a limited number of updates (the SPI flash has
about 255 image slots); when they run out, the screen says "Full: use assets
folder" and a full update frees them again.

## Requirements

- **OctoPrint 2.0** or newer, connected through its serial connector. Tested on
  OctoPrint 2.0.2 (OctoPi, Python 3.11) with an MKS Robin Nano V2 + TS35.
- **Marlin** with the MKS LVGL UI (`TFT_LVGL_UI`) and:

  | Option | | |
  | :-- | :-- | :-- |
  | `BINARY_FILE_TRANSFER` | Required | The binary protocol |
  | `LONG_FILENAME_WRITE_SUPPORT` | Required | The icon names are longer than 8.3 |
  | `MEDIA_FOLDER_COMMANDS` | Required, modified Marlin | `M470` create, `M471` rename, `M472` delete a folder |
  | MKS UI `icons` folder | Required for the partial mode, modified Marlin | `pic_manager.cpp`: `UpdateIcons()` at boot |
  | `MAX_CMD_SIZE` | Optional | The packet size. 512 is much faster than the default 96 |

  `MEDIA_FOLDER_COMMANDS` and the `icons` folder are not in stock Marlin: they
  come from a Marlin modified by the author. The full mode only needs the
  folder commands (stock MKS UI already reads the `assets` folder).
- **Python package** `marlin-binary-protocol` (module `binproto2`) in
  OctoPrint's environment. On Python 3.11 its `heatshrink` dependency doesn't
  build, so install it without dependencies:

  ```bash
  /opt/octopi/oprint/bin/pip install --no-deps marlin-binary-protocol
  /opt/octopi/oprint/bin/pip install heatshrink2
  ```

## Install

In OctoPrint: **Settings > Plugin Manager > Get More... > ...from URL**, with

```
https://github.com/lincolncoutinho/LCoutinho-OctoPrint-MKSAssetsUpload/archive/main.zip
```

To try the work in progress, use `archive/develop.zip` instead.

Updates: OctoPrint's Software Update offers the new GitHub releases with a
one-click update. The plugin's settings choose the **update channel**:
**Stable** (the releases of `main`, e.g., `0.4.0`) or **Development** (also
the pre-releases built from `develop`, e.g., `0.4.0rc1`). After changing it,
use "Check for updates" in Settings > Software Update.

## Settings

| Setting | Default | |
| :-- | :-- | :-- |
| Update channel | Stable | Development also gets the pre-releases built from `develop` |
| Reboot the board at the end | on | Also a checkbox in the dialog |
| Max wait for the reboot | 90 s (icons), 300 s (full) | OctoPrint reconnects earlier when the printer answers |
| Icon slot in the SPI flash | 9216 bytes | Icons that need more are refused. 0: no check |
| Compress the transfer | on | heatshrink, when the firmware reports it |
| Block size | 512 bytes | Max binary packet payload; the printer may ask for less (`MAX_CMD_SIZE`) |
| Response timeout | 1000 ms | |
| Port when the connection is AUTO | `/dev/ttyUSB0`, 250000 | |
