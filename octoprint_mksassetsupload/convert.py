"""
MKS LVGL UI image files (Marlin TFT_LVGL_UI assets).

Formats (from Marlin's mks_ui and the MKS assets):
  Icons     4-byte LVGL header (cf=4 TRUE_COLOR, width, height) + RGB565
            little-endian pixels.
  _logo     raw RGB565 little-endian, 480x320, no header.
  _preview  raw RGB565 little-endian, 200x200, no header.
  (_titlelogo is an icon: it has the header.)

Icons are stored RLE compressed in 9 KB slots of the SPI flash
(pic_manager.cpp, SPIFlashStorage.cpp). An icon that compresses worse (many
shades, gradients, noise) overflows its slot and corrupts the next icon, so
icon_flash_size() runs the firmware's own compression to check it first.
"""

import io

RAW_SIZES = {'_logo': (480, 320), '_preview': (200, 200)}
IMAGE_EXTS = ('.png', '.bmp', '.jpg', '.jpeg')
SLOT_SIZE = 9 * 1024          # PER_PIC_MAX_SPACE_TFT35 with HAS_SPI_FLASH_COMPRESSION
PAGE = 256                    # SPI_FLASH_PageSize


def raw_size(name):
  """(width, height) of a headerless image, from its name; None for icons."""
  stem = name.lower().rsplit('.', 1)[0]
  if 'titlelogo' in stem:
    return None
  return next((wh for key, wh in RAW_SIZES.items() if key in stem), None)


def is_icon(name):
  """An image loaded into an icon slot (not a logo, preview or the font)."""
  n = name.lower()
  return n.startswith('bmp_') and n.endswith('.bin') and raw_size(n) is None


def image_to_bin(data, bin_name):
  """Convert an image (PNG, BMP, JPEG bytes) to the MKS .bin format for
  'bin_name'. Returns (bin_bytes, description). Raises ValueError."""
  from PIL import Image                                 # Pillow ships with OctoPrint
  img = Image.open(io.BytesIO(data))
  note = ', transparency dropped' if img.mode in ('RGBA', 'LA', 'P') else ''
  img = img.convert('RGB')
  w, h = img.size
  out = bytearray()
  raw = raw_size(bin_name)
  if raw:
    if (w, h) != raw:
      raise ValueError(f'must be {raw[0]}x{raw[1]} (it is {w}x{h})')
    note += ', no header'
  else:
    if w > 0x7FF or h > 0x7FF:
      raise ValueError(f'too big ({w}x{h})')
    out += (4 | w << 10 | h << 21).to_bytes(4, 'little')
  px = img.tobytes()
  for i in range(0, len(px), 3):
    r, g, b = px[i], px[i + 1], px[i + 2]
    v = ((r * 31 + 127) // 255) << 11 | ((g * 63 + 127) // 255) << 5 | (b * 31 + 127) // 255
    out += v.to_bytes(2, 'little')
  return bytes(out), f'{w}x{h}{note}'


def icon_dimensions(data):
  """(width, height) from an icon's LVGL header, or None."""
  if len(data) < 4:
    return None
  hdr = int.from_bytes(data[:4], 'little')
  w, h = (hdr >> 10) & 0x7FF, (hdr >> 21) & 0x7FF
  return (w, h) if hdr & 0x1F == 4 and len(data) - 4 in (w * h * 2, w * h * 2 + 1) else None


def _rle_compress(inp, start, length, out_len):
  """Port of SPIFlashStorage.cpp rle_compress<uint16_t>(): returns
  (words written, input words processed). Only the counts matter here."""
  count = out = 0
  mx = 32767
  while count < length and out < out_len:
    index = count
    pixel = inp[start + index]
    index += 1
    while index < length and index - count < mx and inp[start + index] == pixel:
      index += 1
    if index - count == 1:
      while index < length and index - count < mx and (
          inp[start + index] != inp[start + index - 1]
          or (index > 1 and inp[start + index] != inp[start + index - 2])):
        index += 1
      while index < length and inp[start + index] == inp[start + index - 1]:
        index -= 1
      index = min(index, count + out_len - out - 1)
      out += 1 + (index - count)
    else:
      if out > ((out_len - 2) & 0xFFFFFFFF):
        break
      out += 2
    count = index
  if out == out_len - 1:
    out += 1                                            # Padding
  return out, count


def icon_flash_size(data):
  """Bytes the firmware uses in the SPI flash for this icon file: replays
  loadAsset() (256-byte reads, the last one padded with stale buffer bytes)
  through SPIFlashStorage (page buffer, RLE into 256-byte compressed pages)."""
  page_data = bytearray()
  compressed_used = 0
  current_page = 0

  def flush():
    nonlocal page_data, compressed_used, current_page
    words = [page_data[i] | page_data[i + 1] << 8 for i in range(0, len(page_data) - 1, 2)]
    out, processed = _rle_compress(words, 0, len(words), (PAGE - compressed_used) // 2)
    compressed_used += out * 2
    if PAGE - compressed_used > 0:
      page_data = bytearray()
      return
    page_data = page_data[processed * 2:]
    compressed_used = 0
    current_page += 1

  def write(chunk):
    nonlocal page_data
    if len(page_data) == PAGE:
      flush()
    while chunk:
      take = PAGE - len(page_data)
      page_data += chunk[:take]
      chunk = chunk[take:]
      if chunk:
        flush()

  buf = bytearray(PAGE)                                 # public_buf, reused between reads
  pos = 0
  while True:
    piece = data[pos:pos + PAGE]
    pos += len(piece)
    buf[:len(piece)] = piece
    write(bytes(buf))
    if len(piece) < PAGE:
      break
  if compressed_used > 0:                               # endWrite()
    flush()
  return (current_page + 1) * PAGE
