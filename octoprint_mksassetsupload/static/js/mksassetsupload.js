/*
 * OctoPrint-MKSAssetsUpload: top bar icon and dialog. The chosen files go
 * from the browser to OctoPrint (one request each), then the plugin sends
 * them to the printer's SD card and reboots the board.
 */
$(function () {
  var NAME_RE = /^[A-Za-z0-9._-]{1,26}$/;
  var FULL_ONLY = /(_logo|_titlelogo|_preview)\.bin$/i;
  var IMAGE_EXT = /\.(png|bmp|jpe?g)$/i;

  function MksAssetsUploadViewModel(parameters) {
    var self = this;

    self.mode = ko.observable('icons');
    self.picked = ko.observableArray([]);       // File objects to send
    self.warnings = ko.observableArray([]);
    self.results = ko.observableArray([]);      // "bmp_xAdd.bin: converted from PNG, 117x140, 5.0 of 9 KB in flash"
    self.reboot = ko.observable(true);
    self.binproto2 = ko.observable(true);
    self.busy = ko.observable(false);
    self.uploading = ko.observable(false);      // Browser -> OctoPrint phase
    self.cancelling = ko.observable(false);
    self.state = ko.observable('');
    self.status = ko.observable('');
    self.percent = ko.observable(0);
    self.waiting = ko.observable(false);        // Waiting for the board after the reboot
    self.session = null;

    self.reconnectNow = function () {
      self.waiting(false);
      OctoPrint.simpleApiCommand('mksassetsupload', 'reconnect', {});
    };

    self.navText = ko.pureComputed(function () {
      return self.cancelling() ? '...' : Math.round(self.percent()) + '%';
    });

    self.summary = ko.pureComputed(function () {
      var total = self.picked().reduce(function (s, f) { return s + f.size; }, 0);
      return self.picked().length + ' file(s), ' + Math.round(total / 1024) + ' KB';
    });

    self.canSend = ko.pureComputed(function () {
      return self.picked().length > 0 && !self.busy() && self.binproto2();
    });

    // Changing the mode forgets the choice: the two inputs pick different things
    self.mode.subscribe(function () {
      self.picked([]);
      self.warnings([]);
      $('#mksassetsupload_dialog input[type=file]').val('');
    });

    // Images are converted to .bin by the plugin: this is the name on the SD card
    function binName(name) {
      return name.replace(IMAGE_EXT, '.bin');
    }

    self.pick = function (data, event) {
      var files = Array.prototype.slice.call(event.target.files || []);
      var warnings = [];
      var byTarget = {};
      files.forEach(function (f) {
        var rel = f.webkitRelativePath || f.name;
        if (rel.split('/').length > 2) return;          // Only the folder's own files, not subfolders
        if (f.name.charAt(0) === '.') return;
        var target = binName(f.name);
        if (!NAME_RE.test(target)) {
          warnings.push(f.name + ': name not accepted (letters, digits, . _ -, up to 26 characters)');
          return;
        }
        if (self.mode() === 'icons') {
          if (!/^bmp_.*\.bin$/i.test(target)) { warnings.push(f.name + ': not an icon (bmp_*.bin or bmp_*.png)'); return; }
          if (FULL_ONLY.test(target)) { warnings.push(f.name + ': logos and preview need the full mode'); return; }
        }
        // The same image as .png and .bin: the picture wins (it is the newer edit)
        var other = byTarget[target.toLowerCase()];
        if (other) {
          var keepThis = IMAGE_EXT.test(f.name) && !IMAGE_EXT.test(other.name);
          warnings.push((keepThis ? other.name : f.name) + ' skipped: ' + (keepThis ? f.name : other.name) + ' gives the same file');
          if (!keepThis) return;
        }
        byTarget[target.toLowerCase()] = f;
      });
      var keep = Object.keys(byTarget).sort().map(function (k) { return byTarget[k]; });
      if (self.mode() === 'full' && keep.length) {
        ['fontunigbk.bin', 'bmp_logo.bin'].forEach(function (n) {
          if (!byTarget[n]) warnings.push(n + ' is missing: the full update erases the old one.');
        });
      }
      self.picked(keep);
      self.warnings(warnings);
      self.results([]);
    };

    self.refresh = function () {
      return OctoPrint.simpleApiGet('mksassetsupload').done(function (data) {
        self.binproto2(data.binproto2);
        self.busy(data.busy);
        if (!self.busy()) self.reboot(data.reboot);
      });
    };

    self.open = function () {
      self.refresh();
      $('#mksassetsupload_dialog').modal('show');
    };

    function fail(text) {
      self.busy(false);
      self.uploading(false);
      self.cancelling(false);
      self.state('failed');
      self.status(text);
    }

    self.send = function () {
      var files = self.picked().slice();
      var total = files.reduce(function (s, f) { return s + f.size; }, 0) || 1;
      var url = OctoPrint.getBlueprintUrl('mksassetsupload') + 'upload';
      self.busy(true);
      self.uploading(true);
      self.state('progress');
      self.percent(0);
      self.status('Preparing...');

      OctoPrint.simpleApiCommand('mksassetsupload', 'session', {}).done(function (data) {
        self.session = data.session;
        var done = 0;

        function next(i) {
          if (self.cancelling()) {
            OctoPrint.simpleApiCommand('mksassetsupload', 'cancel', { session: self.session });
            fail('Cancelled before sending to the printer. Nothing changed.');
            self.state('cancelled');
            return;
          }
          if (i >= files.length) return start();
          var f = files[i];
          self.status('Uploading to OctoPrint [' + (i + 1) + '/' + files.length + '] ' + f.name);
          OctoPrint.upload(url, f, f.name, { session: self.session })
            .progress(function (p) {
              self.percent(Math.round(100 * (done + (p.loaded || 0)) / total));
            })
            .done(function (r) {
              var json = r && r[0];                       // OctoPrint.upload resolves with [json, status, xhr]
              if (json && json.info) self.results.push(json.name + ': ' + json.info);
              done += f.size;
              next(i + 1);
            })
            .fail(function (r) {
              var xhr = r && r[0];
              fail('Upload of ' + f.name + ' failed: ' + ((xhr && (xhr.responseText || xhr.statusText)) || 'error'));
            });
        }

        function start() {
          self.uploading(false);
          self.percent(0);
          self.status('Starting the transfer to the printer...');
          OctoPrint.simpleApiCommand('mksassetsupload', 'start', {
            session: self.session, mode: self.mode(), reboot: self.reboot()
          }).fail(function (xhr) {
            fail('Not started: ' + (xhr.responseText || xhr.statusText));
          });
        }

        next(0);
      }).fail(function (xhr) {
        fail('Not started: ' + (xhr.responseText || xhr.statusText));
      });
    };

    self.cancel = function () {
      self.cancelling(true);
      if (self.uploading()) return;                    // The upload loop stops before the next file
      OctoPrint.simpleApiCommand('mksassetsupload', 'cancel', { session: self.session }).fail(function (xhr) {
        self.cancelling(false);
        self.status('Cancel failed: ' + (xhr.responseText || xhr.statusText));
      });
    };

    self.onDataUpdaterPluginMessage = function (plugin, data) {
      if (plugin !== 'mksassetsupload') return;
      self.state(data.state);
      self.waiting(!!data.waiting);
      if (data.text) self.status(data.text);
      if (data.percent !== undefined) self.percent(data.percent);
      self.busy(data.state === 'progress');
      if (data.state !== 'progress') {
        self.cancelling(false);
        self.picked([]);
        $('#mksassetsupload_dialog input[type=file]').val('');
      }
      if (data.state === 'done') {
        new PNotify({ title: 'MKS Assets Upload', text: data.text, type: 'success' });
      } else if (data.state === 'cancelled') {
        new PNotify({ title: 'MKS Assets Upload', text: data.text, type: 'info' });
      } else if (data.state === 'failed') {
        new PNotify({ title: 'MKS Assets Upload', text: data.text, type: 'error', hide: false });
      }
    };

    self.onStartupComplete = function () {
      self.refresh();
    };
  }

  OCTOPRINT_VIEWMODELS.push({
    construct: MksAssetsUploadViewModel,
    dependencies: [],
    elements: ['#navbar_plugin_mksassetsupload', '#mksassetsupload_dialog']
  });
});
