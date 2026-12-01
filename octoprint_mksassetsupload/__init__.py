"""
OctoPrint-MKSAssetsUpload: update the images (and font) of the MKS LVGL
touch screen UI (Marlin TFT_LVGL_UI, e.g., MKS Robin Nano + TS35) over USB,
without taking the SD card out.

The files come from the browser (OctoPrint's own storage doesn't take .bin
files), are staged on the OctoPrint host and then sent to the printer's SD
card with Marlin's binary file transfer. The board is then rebooted (M997)
and the firmware loads them into its SPI flash during boot:

  Icons (partial)  bmp_*.bin into /icontmp, renamed to /icons only when all
                   of them arrived. The firmware adds them to the SPI flash
                   without erasing the others, then renames the folder to
                   _icons.
  Full             every file into /assettmp, renamed to /assets only when
                   all of them arrived. The firmware erases and rewrites all
                   images and the font, then renames the folder to _assets.

Needs a modified Marlin: folder commands M470/M471/M472
(MEDIA_FOLDER_COMMANDS) and, for the partial mode, the "icons" folder
support in the MKS UI (pic_manager.cpp UpdateIcons). The binary transfer
part is the same as in the SD Binary Upload plugin.
"""

import collections
import math
import os
import re
import shutil
import threading
import time
import uuid

import octoprint.plugin

from . import convert

try:
  import binproto2 as mbp
  HAS_BINPROTO2 = True
except ImportError:
  mbp = None
  HAS_BINPROTO2 = False

try:
  import heatshrink2 as heatshrink
except ImportError:
  try:
    import heatshrink
  except ImportError:
    heatshrink = None

# Marlin leaves binary mode by itself after this many seconds without a valid
# packet (modified Marlin). Stock Marlin never does.
BINARY_MODE_TIMEOUT = 15

ICONS_DIR = 'icons'          # Partial update folder (firmware: iconsPath)
ICONS_TEMP_DIR = 'icontmp'   # Partial upload goes here first
ASSETS_DIR = 'assets'        # Full update folder (firmware: assetsPath)
TEMP_DIR = 'assettmp'        # Full upload goes here first

# Images the partial mode can't update: logos, preview (full mode only)
FULL_ONLY = ('_logo.bin', '_titlelogo.bin', '_preview.bin')

# Replies of M470/M471/M472 (printed without "echo:")
FOLDER_REPLIES = ['Folder ', 'Renamed', 'Not ', 'Busy', 'Parent', 'Usage']

SESSION_RE = re.compile(r'^[0-9a-f]{32}$')
NAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,26}$')   # Plain 8.3 / long names the MKS UI uses


class TransferError(Exception):
  pass


class TransferCancelled(TransferError):
  pass


class MksAssetsUploadPlugin(octoprint.plugin.SettingsPlugin,
                            octoprint.plugin.TemplatePlugin,
                            octoprint.plugin.AssetPlugin,
                            octoprint.plugin.SimpleApiPlugin,
                            octoprint.plugin.BlueprintPlugin):

  def __init__(self):
    super().__init__()
    self._busy = False
    self._lock = threading.Lock()
    self._cancel = threading.Event()
    self._skip = threading.Event()      # "Reconnect now": end the wait after the reboot
    self._lines = collections.deque()   # Folder command replies of the current command

  ## SettingsPlugin

  def get_settings_defaults(self):
    return dict(
      update_channel='stable',   # Software Update: 'stable' (main releases) or 'develop' (pre-releases too)
      reboot=True,               # M997 after the upload, so the firmware loads the files
      icon_slot_size=9216,       # Bytes of SPI flash per icon (9 KB, compressed). 0: no check
      wait_icons=90,             # Seconds to wait for the reboot before reconnecting OctoPrint
      wait_full=300,             # The full update rewrites the whole SPI flash: much longer
      block_size=512,            # Max binary packet payload. The printer may ask for less (MAX_CMD_SIZE)
      timeout=1000,              # Protocol response timeout (ms)
      compression=True,          # heatshrink, when the firmware reports it
      fallback_port='/dev/ttyUSB0',   # Used when the connection port is AUTO
      fallback_baudrate=250000,
      reconnect_delay=2,         # Without reboot: seconds before reconnecting OctoPrint
    )

  ## TemplatePlugin

  def get_template_configs(self):
    return [
      dict(type='navbar', custom_bindings=True),        # Icon (and progress) in the top bar
      dict(type='generic', custom_bindings=True),       # The dialog it opens
      dict(type='settings', custom_bindings=False),
    ]

  def is_template_autoescaped(self):
    return True

  ## AssetPlugin

  def get_assets(self):
    return dict(js=['js/mksassetsupload.js'])

  ## BlueprintPlugin: file uploads from the browser

  def is_blueprint_protected(self):
    return True

  def is_blueprint_csrf_protected(self):
    return True

  @octoprint.plugin.BlueprintPlugin.route('/upload', methods=['POST'])
  def upload(self):
    """One file per request. OctoPrint stores the upload in a temporary file
    and passes its path as 'file.path' (and the browser's name as 'file.name')."""
    import flask
    session = flask.request.values.get('session', '')
    name = os.path.basename(flask.request.values.get('file.name', ''))
    tmp = flask.request.values.get('file.path', '')
    if not SESSION_RE.match(session):
      return flask.make_response('Invalid session', 400)
    if not tmp or not os.path.isfile(tmp):
      return flask.make_response('No file', 400)
    if self._busy:
      return flask.make_response('A transfer is running', 409)

    # Images (PNG, BMP, JPEG) are converted to the MKS .bin format here
    stem, ext = os.path.splitext(name)
    image = ext.lower() in convert.IMAGE_EXTS
    target = stem + '.bin' if image else name
    try:
      if not NAME_RE.match(target):
        return flask.make_response(f'Invalid file name: {name}', 400)
      with open(tmp, 'rb') as f:
        data = f.read()
      info = []
      if image:
        data, desc = convert.image_to_bin(data, target)
        info.append(f'converted from {ext[1:].upper()}, {desc}')
      elif convert.icon_dimensions(data):
        info.append('{}x{}'.format(*convert.icon_dimensions(data)))

      # An icon must fit in its compressed SPI flash slot, or it corrupts the next one
      slot = self._settings.get_int(['icon_slot_size'])
      if slot and convert.is_icon(target):
        used = convert.icon_flash_size(data)
        if used > slot:
          return flask.make_response(
            f'{target}: needs {used / 1024:.1f} KB of SPI flash, the icon slot has {slot / 1024:.0f} KB. '
            'Use fewer colors (no gradients or noise) so it compresses better.', 400)
        info.append(f'{used / 1024:.1f} of {slot / 1024:.0f} KB in flash')
    except ValueError as e:
      return flask.make_response(f'{name}: {e}', 400)
    except Exception as e:
      self._logger.exception(f'MKS Assets Upload: could not read {name}')
      return flask.make_response(f'{name}: not a valid image ({e})', 400)
    finally:
      try:
        os.remove(tmp)
      except OSError:
        pass

    folder = self._staging(session)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, target), 'wb') as f:
      f.write(data)
    return flask.jsonify(name=target, size=len(data), info=', '.join(info))

  ## SimpleApiPlugin: start, cancel, state

  def is_api_protected(self):
    return True

  def get_api_commands(self):
    return dict(session=[], start=['session', 'mode'], cancel=[], reconnect=[])

  def on_api_get(self, request):
    import flask
    return flask.jsonify(busy=self._busy, binproto2=HAS_BINPROTO2,
                         reboot=self._settings.get_boolean(['reboot']))

  def on_api_command(self, command, data):
    import flask
    if command == 'session':
      # A new upload: forget old staged files
      self._clear_staging()
      return flask.jsonify(session=uuid.uuid4().hex)

    if command == 'reconnect':
      self._skip.set()                                  # Ends the wait after the reboot
      return flask.jsonify(reconnecting=True)

    if command == 'cancel':
      session = data.get('session', '')
      if self._busy:
        self._cancel.set()
        self._skip.set()                                # After the reboot, Cancel just reconnects now
        self._message(state='progress', text='Cancelling...')
      elif SESSION_RE.match(session):
        shutil.rmtree(self._staging(session), ignore_errors=True)   # Cancelled during the browser upload
      return flask.jsonify(cancelling=True)

    # start
    if not HAS_BINPROTO2:
      return flask.make_response("Python package 'marlin-binary-protocol' (binproto2) is not installed", 409)
    if self._printer.is_printing() or self._printer.is_paused():
      return flask.make_response('The printer is printing', 409)
    session, mode = data.get('session', ''), data.get('mode')
    if not SESSION_RE.match(session) or mode not in ('icons', 'full'):
      return flask.make_response('Invalid request', 400)
    folder = self._staging(session)
    files = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
    if not files:
      return flask.make_response('No files uploaded', 400)
    if mode == 'icons':
      bad = [f for f in files if not (f.lower().startswith('bmp_') and f.lower().endswith('.bin'))
             or f.lower().endswith(FULL_ONLY)]
      if bad:
        return flask.make_response('Not icons, or need the full mode: ' + ', '.join(bad), 400)
    reboot = bool(data.get('reboot', self._settings.get_boolean(['reboot'])))

    with self._lock:
      if self._busy:
        return flask.make_response('A transfer is already running', 409)
      self._busy = True
      self._cancel.clear()
      self._skip.clear()

    threading.Thread(target=self._run, args=(session, mode, files, reboot), daemon=True).start()
    return flask.jsonify(started=True, files=len(files))

  ## Hooks

  def get_bodysize(self, current_max_body_sizes, *args, **kwargs):
    return [('POST', r'/upload', 16 * 1024 * 1024)]   # The font file is the biggest asset

  ## Helpers

  def _staging(self, session=None):
    base = os.path.join(self.get_plugin_data_folder(), 'staging')
    return os.path.join(base, session) if session else base

  def _clear_staging(self):
    shutil.rmtree(self._staging(), ignore_errors=True)

  def _message(self, **kwargs):
    self._plugin_manager.send_plugin_message(self._identifier, kwargs)

  def _check_cancel(self):
    if self._cancel.is_set():
      raise TransferCancelled('Cancelled')

  def _wait(self, seconds):
    if self._cancel.wait(seconds):
      raise TransferCancelled('Cancelled')

  def _connection_params(self):
    _, port, baud, profile = self._printer.get_current_connection()
    if not port or str(port).upper() == 'AUTO':
      port = self._settings.get(['fallback_port'])
    if not baud or str(baud).upper() == 'AUTO':
      baud = self._settings.get_int(['fallback_baudrate'])
    return port, int(baud), profile

  def _ascii(self, protocol, command, timeout=5.0):
    """Send one G-code line once and wait for its 'ok' (binproto2's send_ascii
    resends it, and the late 'ok's break the binary sync). Returns the reply
    lines before the 'ok', or None without an answer."""
    protocol.responses.clear()
    self._lines.clear()
    protocol.send_ascii_no_wait(command)
    self._logger.info(f'MKS Assets Upload: > {command}')
    end = time.time() + timeout
    while time.time() < end:
      while protocol.responses:
        token, _ = protocol.responses.popleft()
        if token == 'ok':
          lines = list(self._lines)
          for line in lines:
            self._logger.info(f'MKS Assets Upload: < {line}')
          return lines
      time.sleep(0.01)
    return None

  def _folder_cmd(self, protocol, command, expect=None):
    """A folder command (M470/M471/M472). With 'expect', one reply line must
    start with it."""
    lines = self._ascii(protocol, command)
    if lines is None:
      raise TransferError(f'No answer to {command}')
    if any(l.startswith('Busy') for l in lines):
      raise TransferError('The printer is busy (a file is open or printing)')
    if expect and not any(l.startswith(expect) for l in lines):
      raise TransferError(f'{command}: ' + ('; '.join(lines) or 'no reply (firmware without MEDIA_FOLDER_COMMANDS?)'))
    return lines

  ## The transfer

  def _run(self, session, mode, files, reboot):
    staged = self._staging(session)
    # The files go to a temporary folder, renamed to the one the firmware reads
    # at boot only when all of them arrived (even after a power cut mid-upload,
    # nothing incomplete is loaded)
    folder, target_dir = (ICONS_TEMP_DIR, ICONS_DIR) if mode == 'icons' else (TEMP_DIR, ASSETS_DIR)
    reconnect = None
    protocol = None
    clean = True          # Printer left in G-code mode
    answering = True      # False while the printer may be stuck in an old binary session
    rebooted = False
    ok = False
    final = None
    start = time.time()
    try:
      port, baud, profile = self._connection_params()
      if self._printer.is_operational():
        reconnect = (port, baud, profile)
        self._message(state='progress', text='Disconnecting OctoPrint...', percent=0)
        self._printer.disconnect()
        self._wait(1)

      self._check_cancel()
      self._message(state='progress', text=f'Opening {port} at {baud}...', percent=0)
      protocol = mbp.Protocol(port, baud, self._settings.get_int(['block_size']),
                              self._settings.get_int(['timeout']), self._logger)
      self._lines.clear()
      # Folder command replies: binproto2 only passes on the tokens registered
      protocol.register(FOLDER_REPLIES, lambda tok_data: self._lines.append(tok_data[0] + tok_data[1]))

      if self._ascii(protocol, 'M155 S0') is None:
        self._message(state='progress', percent=0,
                      text=f'No answer: the printer may still be in binary mode. Waiting {BINARY_MODE_TIMEOUT + 2}s...')
        clean = answering = False
        self._wait(BINARY_MODE_TIMEOUT + 2)
        if self._ascii(protocol, 'M155 S0') is None:
          raise TransferError('The printer does not answer G-code')
        clean = answering = True

      # Prepare the folder
      self._ascii(protocol, 'M21')                      # Make sure the card is mounted
      self._folder_cmd(protocol, f'M472 /{folder}')                      # Leftover of a failed upload
      self._folder_cmd(protocol, f'M470 /{folder}', expect='Folder created')

      time.sleep(0.2)
      protocol.responses.clear()
      self._check_cancel()
      clean = False
      self._send_files(protocol, staged, files, folder)
      clean = True

      # Finish: the binary transfer released the card
      self._ascii(protocol, 'M21')
      # An older folder not loaded yet (e.g., sent without reboot) is replaced
      self._folder_cmd(protocol, f'M472 /{target_dir}')
      self._folder_cmd(protocol, f'M471 /{folder} {target_dir}', expect='Renamed')
      self._check_cancel()

      if reboot:
        self._message(state='progress', percent=100, text='Rebooting the board (M997)...')
        protocol.send_ascii_no_wait('M997')
        time.sleep(0.5)                                 # Let it leave the port before closing
        rebooted = True
      ok = True
    except TransferCancelled:
      self._logger.info('MKS Assets Upload: cancelled')
      if protocol is not None and not clean and answering:
        self._message(state='progress', text='Cancelling: removing the partial file...')
        clean = self._cleanup(protocol)
      removed = clean and self._remove_upload_folder(protocol, folder)
      final = dict(state='cancelled',
                   text='Cancelled. The board was not rebooted: nothing will be loaded.'
                        + ('' if removed or protocol is None
                           else f' Delete /{folder} with M472 /{folder} before the next reboot.'))
    except Exception as e:
      self._logger.exception('MKS Assets Upload: transfer failed')
      reason = str(e) or type(e).__name__
      if reason == 'Cannot open file on client':
        reason = 'The printer could not create the file (SD card, folder or name)'
      if protocol is not None and not clean and answering:
        clean = self._cleanup(protocol)
      removed = clean and self._remove_upload_folder(protocol, folder)
      final = dict(state='failed',
                   text=f'Failed: {reason}. The board was not rebooted: nothing will be loaded.'
                        + ('' if removed or protocol is None
                           else f' Delete /{folder} with M472 /{folder} before the next reboot.'))
    finally:
      if protocol is not None:
        try:
          protocol.shutdown()
        except Exception:
          self._logger.exception('Error closing the binary protocol')
      shutil.rmtree(staged, ignore_errors=True)

      if reconnect:
        if rebooted:
          self._wait_for_boot(reconnect[0], reconnect[1], mode)
        elif not clean:
          self._message(state='progress', text=f'Waiting {BINARY_MODE_TIMEOUT + 2}s for the printer to leave binary mode...')
          time.sleep(BINARY_MODE_TIMEOUT + 2)
        else:
          time.sleep(self._settings.get_int(['reconnect_delay']))
        self._message(state='progress', text='Reconnecting OctoPrint...')
        try:
          port, baud, profile = reconnect
          self._printer.connect(port=port, baudrate=baud, profile=profile)
        except Exception:
          self._logger.exception('Could not reconnect OctoPrint')

      if ok:
        elapsed = time.time() - start
        what = f'{len(files)} icon(s)' if mode == 'icons' else f'Assets ({len(files)} files)'
        final = dict(state='done', percent=100,
                     text=f'{what} sent in {elapsed:.0f}s.'
                          + (' The board rebooted and loaded them.' if rebooted
                             else ' Reboot the board to load them.'))
        self._logger.info(f'MKS Assets Upload: {what} in {elapsed:.0f}s')
      self._busy = False
      if final:
        self._message(**final)

  def _wait_for_boot(self, port, baud, mode):
    """After M997: Marlin only answers G-code once setup() is over, and the
    MKS UI loads the new files during setup. So poll with M105 until the
    printer answers, up to the configured maximum wait. The "Reconnect now"
    button (or Cancel) ends the wait at once."""
    import serial
    what = 'assets' if mode == 'full' else 'icons'
    limit = self._settings.get_int(['wait_full' if mode == 'full' else 'wait_icons'])
    start = time.time()
    if self._skip.wait(3):                              # Let the board actually reset
      return
    while True:
      left = limit - (time.time() - start)
      if left <= 0:
        self._logger.info('MKS Assets Upload: no answer after the reboot, reconnecting anyway')
        return
      self._message(state='progress', percent=100, waiting=True,
                    text=f'The board is loading the {what} (see the screen). '
                         f'Reconnecting OctoPrint as soon as it answers (at most {left:.0f}s)...')
      try:
        with serial.Serial(port, baudrate=baud, timeout=0.3, write_timeout=1) as s:
          s.reset_input_buffer()
          s.write(b'M105\n')
          end = time.time() + 1.5
          while time.time() < end:
            line = s.readline().decode('utf8', errors='replace').strip()
            if line.startswith('ok') or 'T:' in line:
              self._logger.info(f'MKS Assets Upload: the board answers again after {time.time() - start:.0f}s')
              return
      except Exception as e:                            # Port busy or gone while the board resets
        self._logger.debug(f'MKS Assets Upload: waiting for the board: {e}')
      if self._skip.wait(2):
        return

  def _remove_upload_folder(self, protocol, folder):
    """After a failed or cancelled upload: delete the folder it was filling.
    The temporary folders are never loaded, so this only tidies up the card
    (the next upload would delete them anyway). Returns True when it's gone."""
    if protocol is None:
      return False
    try:
      self._ascii(protocol, 'M21')                      # A binary transfer releases the card
      lines = self._ascii(protocol, f'M472 /{folder}')
      gone = lines is not None and any(l.startswith(('Folder deleted', 'Not found')) for l in lines)
      self._logger.info(f'MKS Assets Upload: /{folder} ' + ('removed' if gone else 'NOT removed'))
      return gone
    except Exception:
      self._logger.exception(f'MKS Assets Upload: could not remove /{folder}')
      return False

  def _cleanup(self, protocol):
    """After a failure in binary mode: abort the open file (Marlin deletes it)
    and go back to G-code mode. Returns True when the printer confirmed it."""
    try:
      protocol.responses.clear()
      ft = getattr(protocol, 'mksau_transfer', None) or mbp.FileTransferProtocol(protocol, timeout=2000, logger=self._logger)
      ft.responses.clear()
      protocol._send(mbp.FileTransferProtocol.protocol_id, mbp.FileTransferProtocol.Packet.ABORT)
      try:
        ft._await_response(2000)
      except Exception:
        pass
      protocol.disconnect()
      time.sleep(0.2)
      self._logger.info('MKS Assets Upload: transfer aborted, printer back in G-code mode')
      return True
    except Exception:
      self._logger.exception('MKS Assets Upload: could not abort the transfer cleanly')
      return False

  def _send_files(self, protocol, staged, files, folder):
    """All files in one binary session, with overall progress."""
    ft = mbp.FileTransferProtocol(protocol, logger=self._logger)
    protocol.mksau_transfer = ft

    self._message(state='progress', text='Switching to binary mode...', percent=0)
    protocol.connect()                                  # M28 B1 + sync
    if ft.connect() is False:
      raise TransferError('The printer did not answer the file transfer query (BINARY_FILE_TRANSFER enabled?)')

    compress = (self._settings.get_boolean(['compression']) and heatshrink is not None
                and ft.compression.get('algorithm') == 'heatshrink')
    sizes = [os.path.getsize(os.path.join(staged, f)) for f in files]
    total = max(sum(sizes), 1)
    done_before = 0
    started = time.time()
    last = 0
    block = protocol.block_size

    for n, name in enumerate(files, 1):
      self._check_cancel()
      with open(os.path.join(staged, name), 'rb') as f:
        data = f.read()
      size = len(data)
      if compress:
        data = heatshrink.encode(data, window_sz2=ft.compression['window'],
                                 lookahead_sz2=ft.compression['lookahead'])
      ratio = size / max(len(data), 1)
      target = f'/{folder}/{name}'

      ft.open(target, compress, False)
      ft.responses.clear()
      blocks = max(1, math.ceil(len(data) / block))
      for i in range(blocks):
        self._check_cancel()
        ft.write(data[i * block:(i + 1) * block])
        while ft.responses:
          token, _ = ft.responses.popleft()
          if token in ('PFT:ioerror', 'PFT:invalid'):
            raise TransferError(f'SD card write error on {name} ({token})')
        now = time.time()
        if now - last >= 0.5 or i == blocks - 1:
          last = now
          sent = done_before + min((i + 1) * block, len(data)) * ratio
          speed = sent / 1024 / max(now - started, 0.001)
          self._message(state='progress', percent=round(100 * sent / total, 1),
                        text=f'[{n}/{len(files)}] {name}: {sent / 1024:.0f} / {total / 1024:.0f} KB, {speed:.1f} KB/s')

      protocol._send(mbp.FileTransferProtocol.protocol_id, mbp.FileTransferProtocol.Packet.CLOSE)
      token, _ = ft._await_response(5000)
      if token != 'PFT:success':
        raise TransferError(f'The printer did not close {name} ({token})')
      done_before += size

    protocol.disconnect()                               # Back to G-code mode


__plugin_name__ = 'MKS Assets Upload'
__plugin_pythoncompat__ = '>=3.7,<4'
__plugin_implementation__ = MksAssetsUploadPlugin()

GITHUB_USER = 'lincolncoutinho'
GITHUB_REPO = 'LCoutinho-OctoPrint-MKSAssetsUpload'


def _get_update_information(*args, **kwargs):
  """Software Update: new versions are the GitHub releases (tag = version).

  Two channels, chosen in the plugin's settings:
    stable   releases of main (e.g., 0.3.0)
    develop  also the pre-releases built from develop (e.g., 0.4.0rc1)
  """
  plugin = __plugin_implementation__
  version = plugin._plugin_version
  develop = plugin._settings.get(['update_channel']) == 'develop'
  return dict(mksassetsupload=dict(
    displayName='MKS Assets Upload',
    displayVersion=version,
    type='github_release',
    user=GITHUB_USER,
    repo=GITHUB_REPO,
    current=version,
    prerelease=develop,
    prerelease_channel='develop' if develop else None,
    stable_branch=dict(branch='main', name='Stable', commitish=['main']),
    prerelease_branches=[dict(branch='develop', name='Development', commitish=['develop', 'main'])],
    pip=f'https://github.com/{GITHUB_USER}/{GITHUB_REPO}/archive/{{target_version}}.zip',
  ))


__plugin_hooks__ = {
  'octoprint.plugin.softwareupdate.check_config': _get_update_information,
  'octoprint.server.http.bodysize': __plugin_implementation__.get_bodysize,
}
