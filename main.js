// Fantasy Ticker: frameless, see-through, always-on-top window, plus the setup / settings window.
//
// Two ways this file runs:
//   * installed app (Windows installer / Mac disk image): it starts the bundled background program itself,
//     keeps your teams and settings in the app's own data folder, and updates itself.
//   * from the folder (ticker.py starts it and sets TICKER_URL): the way it ran before.
//
// Keys (work from anywhere, even while a game is full screen). On a Mac, "Alt" is the Option key.
//   Ctrl+Alt+M or N move to the next monitor      Ctrl+Alt+1 / 2 / 3  jump to monitor 1 / 2 / 3
//   Ctrl+Alt+T      move between the bottom and the top of the screen
//   Ctrl+Alt+Up     make the ticker bigger        Ctrl+Alt+Down   make it smaller
//   Ctrl+Alt+PageUp / PageDown   background more solid / more see-through
//   Ctrl+Alt+Right  stream delay +5 seconds       Ctrl+Alt+Left   stream delay -5 seconds
//   Ctrl+Alt+S      mute / unmute the injury sounds
//   Ctrl+Alt+P      show / hide the lineups of all matchups (like ESPN's phone app)
//   Ctrl+Alt+L      league view: every matchup in league 1, 2, 3 ... then closed (playoffs: winners + losers brackets)
//   Ctrl+Alt+,      settings (add or remove teams, ESPN codes, look)
//   Ctrl+Alt+Q      quit
const { app, BrowserWindow, screen, globalShortcut, ipcMain, Tray, Menu, Notification, nativeImage, shell, session } = require('electron');
const fs = require('fs');
const path = require('path');
const http = require('http');
const https = require('https');
const net = require('net');
const { spawn } = require('child_process');

const PACKAGED = app.isPackaged && !process.env.TICKER_URL;   // the installed app
const IS_MAC = process.platform === 'darwin';
let BASE = process.env.TICKER_URL || 'http://127.0.0.1:8765/';
const DATA_DIR = PACKAGED ? app.getPath('userData') : (process.env.TICKER_DATA || __dirname);
const STATE_FILE = path.join(DATA_DIR, 'window.json');

let st = { display: 0, pos: 'bottom', scale: 0.8, edge: IS_MAC };   // Mac: sits on the very edge by default
try { Object.assign(st, JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'))); } catch (e) {}
let win = null;          // the ticker bar
let setupWin = null;     // the setup / settings window
let tray = null;
let server = null;       // the bundled background program (installed app only)
let quitting = false;
let updateReady = false;

function save() { try { fs.mkdirSync(DATA_DIR, { recursive: true }); fs.writeFileSync(STATE_FILE, JSON.stringify(st)); } catch (e) {} }
function logLine(s) { try { fs.appendFileSync(path.join(DATA_DIR, 'app.log'), new Date().toISOString() + ' ' + s + '\n'); } catch (e) {} }

function currentDisplay() {
  const all = screen.getAllDisplays();
  return all[Math.min(Math.max(st.display, 0), all.length - 1)] || screen.getPrimaryDisplay();
}

let peek = false;         // the lineup view is open (the window is taller while it is)
const PEEK_CSS = 602;     // how much taller, in page pixels (room for 12 lineup rows: super flex, extra flex spots; the window is see-through and click-through, so unused room is invisible)
let fullscreen = false;   // a video is full screen on the monitor the ticker is on
let anim = null;
let dodge = 0;   // how far the ticker has stepped aside so you can reach the menu bar / Dock / taskbar
const dockGaps = {};   // Mac: the biggest Dock gap seen on each side of each monitor

function target() {
  const d = currentDisplay();
  const a = (fullscreen || st.edge) ? d.bounds : d.workArea;   // full screen (or the 'always at the edge' option): use the very edge, ignore the taskbar / menu bar / Dock
  const h = Math.max(60, Math.round((168 + (peek ? PEEK_CSS : 0)) * st.scale));
  let y = st.pos === 'top' ? a.y : a.y + a.height - h;
  if (dodge) y += st.pos === 'top' ? dodge : -dodge;
  return { x: a.x, y: y, width: a.width, height: h };
}

function place(slide) {
  if (!win) return;
  if (anim) { clearInterval(anim); anim = null; }
  const t = target();
  win.webContents.setZoomFactor(st.scale);
  const from = win.getBounds();
  if (!slide || from.x !== t.x || from.width !== t.width || from.height !== t.height) {
    win.setBounds(t);
    return;
  }
  // slide smoothly up or down to the new height
  let i = 0; const n = 12;
  anim = setInterval(function () {
    i += 1;
    const k = 1 - Math.pow(1 - i / n, 3);
    win.setBounds({ x: t.x, y: Math.round(from.y + (t.y - from.y) * k), width: t.width, height: t.height });
    if (i >= n) { clearInterval(anim); anim = null; }
  }, 16);
}

// is the window you are using covering a whole monitor?
function checkFullscreen() {
  if (!win) return;
  if (IS_MAC) {
    // a full-screen app hides the menu bar and the Dock. macOS keeps reporting the menu bar as taken,
    // so watch the Dock instead: if the side where the Dock normally sits suddenly has no gap, it is full screen
    const d = currentDisplay(), b = d.bounds, wa = d.workArea;
    const gaps = [wa.x - b.x, (b.x + b.width) - (wa.x + wa.width), (b.y + b.height) - (wa.y + wa.height)];
    const seen = dockGaps[d.id] || (dockGaps[d.id] = [0, 0, 0]);
    gaps.forEach(function (g, i) { if (g > seen[i]) seen[i] = g; });
    const fs = wa.height >= b.height - 4 || gaps.some(function (g, i) { return seen[i] > 20 && g < 2; });
    if (fs !== fullscreen) { fullscreen = fs; place(true); }
    return;
  }
  if (process.platform !== 'win32') return;
  let id = '';
  try { id = String(win.getNativeWindowHandle().readBigUInt64LE(0)); } catch (e) {}
  http.get(BASE.replace(/\/$/, '') + '/fullscreen' + (id ? '?hwnd=' + id : ''), function (r) {
    let buf = '';
    r.on('data', function (c) { buf += c; });
    r.on('end', function () {
      let fs = false;
      try { fs = !!JSON.parse(buf).full; } catch (e) {}
      if (fs !== fullscreen) { fullscreen = fs; place(true); }
    });
  }).on('error', function () {});
}

// Sitting on the very edge covers the menu bar / Dock / taskbar. When the mouse goes there, step aside;
// when the mouse leaves, slide back to the edge.
function checkDodge() {
  if (!win) return;
  const d = currentDisplay(), b = d.bounds, wa = d.workArea;
  const gaps = [wa.x - b.x, (b.x + b.width) - (wa.x + wa.width), (b.y + b.height) - (wa.y + wa.height)];
  const seen = dockGaps[d.id] || (dockGaps[d.id] = [0, 0, 0]);
  gaps.forEach(function (g, i) { if (g > seen[i]) seen[i] = g; });
  let want = 0;
  const p = screen.getCursorScreenPoint();
  const onScreen = p.x >= b.x && p.x < b.x + b.width && p.y >= b.y && p.y < b.y + b.height;
  if ((IS_MAC ? (fullscreen || st.edge) : st.edge) && onScreen) {
    const h = Math.round((168 + (peek ? PEEK_CSS : 0)) * st.scale);
    if (st.pos === 'top') {
      const bar = IS_MAC ? Math.max(wa.y - b.y, 24) + 4 : (wa.y - b.y);   // menu bar (Mac) or a taskbar at the top (Windows)
      const zone = dodge ? bar + h : bar;      // once moved, stay moved while the mouse is in the menu bar or its menus
      if (bar > 0 && p.y - b.y < zone) want = bar;
    } else {
      const dockH = seen[2] > 20 ? seen[2] + 4 : (IS_MAC ? 84 : 0);   // Dock / taskbar height, as seen on the normal desktop
      const fromBottom = b.y + b.height - p.y;
      const zone = dodge ? dockH + h : (fullscreen ? 6 : dockH);       // full screen: touching the bottom edge brings up the Dock
      if (dockH > 0 && fromBottom <= zone) want = dockH;
    }
  }
  if (want !== dodge) { dodge = want; place(true); }
}

let leagueIdx = -1;   // which league the league view shows (-1 = closed)

// Ctrl+Alt+L: league view of league 1, then 2, 3 ..., then closed
function cycleLeague() {
  if (!win) return;
  win.webContents.executeJavaScript('window.leagueCount ? window.leagueCount() : 0').then(function (n) {
    n = n || 0;
    leagueIdx = leagueIdx + 1 < n ? leagueIdx + 1 : -1;
    if (leagueIdx >= 0) {
      if (!peek) { peek = true; place(false); }   // same taller window as the lineup view
      setTimeout(function () { win.webContents.executeJavaScript('window.setLeague(' + leagueIdx + ')').catch(function () {}); }, 80);
    } else {
      win.webContents.executeJavaScript('window.setLeague(-1)').catch(function () {});
      setTimeout(function () { peek = false; place(false); }, 320);
    }
  }).catch(function () {});
}

function togglePeek() {
  if (!win) return;
  if (leagueIdx >= 0) {   // the league view is open: switch straight to the lineup view (same window size)
    leagueIdx = -1;
    win.webContents.executeJavaScript('window.setPeek && window.setPeek(true)').catch(function () {});
    return;
  }
  if (!peek) {
    peek = true; place(false);
    setTimeout(function () { win.webContents.executeJavaScript('window.setPeek && window.setPeek(true)').catch(function () {}); }, 80);
  } else {
    win.webContents.executeJavaScript('window.setPeek && window.setPeek(false)').catch(function () {});
    setTimeout(function () { peek = false; place(false); }, 320);   // shrink the window after the panel has faded out
  }
}

function load() { if (win) win.loadURL(BASE + '?t=1&pos=' + st.pos); }

function call(p) {
  http.get(BASE.replace(/\/$/, '') + p, function (r) { r.resume(); }).on('error', function () {});
}

function getJson(p) {
  return new Promise(function (resolve, reject) {
    http.get(BASE.replace(/\/$/, '') + p, function (r) {
      let buf = '';
      r.on('data', function (c) { buf += c; });
      r.on('end', function () { try { resolve(JSON.parse(buf)); } catch (e) { reject(e); } });
    }).on('error', reject);
  });
}

function goMonitor(i) {
  const n = screen.getAllDisplays().length;
  if (i < 0 || i >= n) return;
  st.display = i; save(); place(true);
}

function nextMonitor() {
  goMonitor((st.display + 1) % screen.getAllDisplays().length);
}

// ---------------------------------------------------------------- the ticker bar
function createTicker() {
  if (win) return;
  win = new BrowserWindow({
    x: 0, y: 0, width: 800, height: 120,
    frame: false, transparent: true, backgroundColor: '#00000000',
    resizable: false, hasShadow: false, skipTaskbar: true,
    focusable: false,           // never steals the keyboard from your video player
    alwaysOnTop: true,
    enableLargerThanScreen: true,   // Mac: lets the window sit up in the menu bar area (otherwise macOS pushes it down below the menu bar)
    webPreferences: { backgroundThrottling: false, autoplayPolicy: 'no-user-gesture-required' }
  });
  win.setAlwaysOnTop(true, 'screen-saver');   // stay above full-screen video too
  if (IS_MAC) win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });   // also above full-screen apps and on every desktop
  win.setIgnoreMouseEvents(true);              // clicks go straight through to the game
  win.on('closed', function () { win = null; });
  win.webContents.on('did-finish-load', function () {
    win.webContents.setZoomFactor(st.scale);
    if (peek) win.webContents.executeJavaScript('window.setPeek && window.setPeek(true)').catch(function () {});
  });
  place();
  load();
  registerKeys();
  console.log('Monitors found: ' + screen.getAllDisplays().length);
  setInterval(checkFullscreen, 700);
  setInterval(checkDodge, 120);

  // if the background program has stopped, close this window too (from the folder), or restart it (installed app)
  let misses = 0;
  setInterval(function () {
    http.get(BASE.replace(/\/$/, '') + '/state?since=0', function (r) { r.resume(); misses = 0; })
      .on('error', function () {
        misses += 1;
        if (misses >= 5) {
          if (PACKAGED && !quitting) { misses = 0; logLine('server stopped, restarting it'); startServer().catch(function () {}); }
          else app.quit();
        }
      });
  }, 3000);
}

let keysDone = false;
function registerKeys() {
  if (keysDone) return; keysDone = true;
  const keys = {
    'Control+Alt+Q': function () { app.quit(); },
    'Control+Alt+M': nextMonitor,
    'Control+Alt+N': nextMonitor,
    'Control+Alt+1': function () { goMonitor(0); },
    'Control+Alt+2': function () { goMonitor(1); },
    'Control+Alt+3': function () { goMonitor(2); },
    'Control+Alt+T': function () { st.pos = st.pos === 'top' ? 'bottom' : 'top'; save(); place(); load(); },
    'Control+Alt+Up': function () { st.scale = Math.min(1.2, Math.round((st.scale + 0.05) * 100) / 100); save(); place(); },
    'Control+Alt+Down': function () { st.scale = Math.max(0.5, Math.round((st.scale - 0.05) * 100) / 100); save(); place(); },
    'Control+Alt+PageUp': function () { call('/opacity?delta=0.05'); },
    'Control+Alt+PageDown': function () { call('/opacity?delta=-0.05'); },
    'Control+Alt+S': function () { call('/mute'); },
    'Control+Alt+P': togglePeek,
    'Control+Alt+L': cycleLeague,
    'Control+Alt+,': function () { openSetup(); },
    'Control+Alt+Right': function () { call('/delay?delta=5'); },
    'Control+Alt+Left': function () { call('/delay?delta=-5'); }
  };
  Object.keys(keys).forEach(function (k) {
    let ok = false;
    try { ok = globalShortcut.register(k, keys[k]); } catch (e) {}
    if (!ok) console.log('Hotkey ' + k + ' is already used by another program, so it is turned off.');
  });
}

// ---------------------------------------------------------------- the setup / settings window
function openSetup(wizard) {
  if (setupWin) { setupWin.show(); setupWin.focus(); return; }
  setupWin = new BrowserWindow({
    width: 1080, height: 720, minWidth: 900, minHeight: 600,
    title: 'Fantasy Ticker', backgroundColor: '#0f1217', autoHideMenuBar: true,
    center: true, show: false,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false }
  });
  setupWin.removeMenu();
  setupWin.once('ready-to-show', function () { setupWin.show(); setupWin.focus(); });
  setupWin.on('closed', function () {
    setupWin = null;
    if (!win && !quitting) app.quit();    // closed the first-run wizard without finishing: nothing to show, so quit
  });
  setupWin.webContents.setWindowOpenHandler(function (d) { shell.openExternal(d.url); return { action: 'deny' }; });
  setupWin.loadURL(BASE + 'setup' + (wizard ? '?wizard=1' : ''));
}

ipcMain.handle('app:getDisplays', function () {
  const primary = screen.getPrimaryDisplay().id;
  return screen.getAllDisplays().map(function (d, i) {
    return { id: i, label: 'Monitor ' + (i + 1) + (d.id === primary ? ' (main)' : '') };
  });
});
ipcMain.handle('app:getWindow', function () { return { display: st.display, pos: st.pos, edge: !!st.edge }; });
ipcMain.handle('app:setWindow', function (e, o) {
  o = o || {};
  const n = screen.getAllDisplays().length;
  if (typeof o.display === 'number' && o.display >= 0 && o.display < n) st.display = o.display;
  const posChanged = (o.pos === 'top' || o.pos === 'bottom') && o.pos !== st.pos;
  if (o.pos === 'top' || o.pos === 'bottom') st.pos = o.pos;
  if (typeof o.edge === 'boolean') st.edge = o.edge;
  save(); place(); if (posChanged) load();
  return true;
});
ipcMain.handle('app:finish', function () {
  createTicker();
  if (setupWin) setupWin.close();
  return true;
});
ipcMain.handle('app:closeSettings', function () { if (setupWin) setupWin.close(); return true; });
ipcMain.handle('app:settingsSaved', function () { return true; });

// Sign in to ESPN in a normal window and pick up the two codes (SWID and espn_s2) from the cookies it sets.
ipcMain.handle('app:signInEspn', function () {
  return new Promise(function (resolve) {
    const ses = session.fromPartition('persist:espn-login');
    const w = new BrowserWindow({ width: 520, height: 760, title: 'Sign in to ESPN', parent: setupWin || undefined, autoHideMenuBar: true,
      webPreferences: { partition: 'persist:espn-login', contextIsolation: true, nodeIntegration: false } });
    let done = false;
    const finish = function (r) { if (done) return; done = true; clearInterval(iv); clearTimeout(to); try { if (!w.isDestroyed()) w.close(); } catch (e) {} resolve(r); };
    const iv = setInterval(function () {
      ses.cookies.get({}).then(function (list) {
        const ok = function (n) { const c = list.filter(function (x) { return x.name === n && /espn\.com$/.test(x.domain || ''); })[0]; return c ? c.value : ''; };
        const swid = ok('SWID'), s2 = ok('espn_s2');
        if (swid && s2) finish({ swid: decodeURIComponent(swid), espn_s2: decodeURIComponent(s2) });
      }).catch(function () {});
    }, 1000);
    const to = setTimeout(function () { finish({ error: 'That took too long. Try again, or copy the codes by hand.' }); }, 10 * 60 * 1000);
    w.on('closed', function () { finish({ error: 'The sign-in window was closed before ESPN gave the codes.' }); });
    // a short note at the top of ESPN's page, so it is clear what to do
    const NOTE = "document.getElementById('ft-note')||document.body.insertAdjacentHTML('afterbegin','<div id=\"ft-note\" style=\"position:sticky;top:0;z-index:2147483647;background:#1fbf6b;color:#04210f;font:600 14px -apple-system,Segoe UI,Arial,sans-serif;padding:10px 14px;text-align:center\">Log in with the person icon at the top right (or the Log In button). This window closes by itself once you are signed in.</div>')";
    w.webContents.on('did-finish-load', function () { w.webContents.executeJavaScript(NOTE).catch(function () {}); });
    w.on('page-title-updated', function (e) { e.preventDefault(); });
    w.setTitle('Sign in to ESPN: use the person icon at the top right');
    w.loadURL('https://www.espn.com/fantasy/football/');
  });
});

// ---------------------------------------------------------------- the bundled background program (installed app)
function freePort() {
  return new Promise(function (resolve, reject) {
    const s = net.createServer();
    s.on('error', reject);
    s.listen(0, '127.0.0.1', function () { const p = s.address().port; s.close(function () { resolve(p); }); });
  });
}

function startServer() {
  return new Promise(function (resolve, reject) {
    const exe = path.join(process.resourcesPath, 'server', process.platform === 'win32' ? 'fantasy-server.exe' : 'fantasy-server');
    freePort().then(function (port) {
      BASE = 'http://127.0.0.1:' + port + '/';
      try { fs.mkdirSync(DATA_DIR, { recursive: true }); } catch (e) {}
      const out = fs.openSync(path.join(DATA_DIR, 'server.log'), 'a');
      const env = Object.assign({}, process.env, { TICKER_DATA: DATA_DIR, TICKER_EXIT_WHEN_IDLE: '1', PYTHONUTF8: '1' });
      delete env.ELECTRON_RUN_AS_NODE;
      server = spawn(exe, ['--no-open', '--port=' + port], { env: env, windowsHide: true, stdio: ['ignore', out, out] });
      server.on('error', function (e) { logLine('could not start server: ' + e); reject(e); });
      server.on('exit', function (c) { logLine('server exited ' + c); server = null; });
      const t0 = Date.now();
      (function wait() {
        http.get(BASE + 'api/config', function (r) { r.resume(); resolve(); })
          .on('error', function () {
            if (Date.now() - t0 > 45000) reject(new Error('the background program did not start'));
            else setTimeout(wait, 400);
          });
      })();
    }).catch(reject);
  });
}

// ---------------------------------------------------------------- updates
// Windows: downloads quietly and installs the next time you quit (or press "Restart to update" in the tray menu).
// Mac: self-update needs a paid Apple signature, so the app only tells you a new version exists and opens the download page.
function notify(title, body) { try { new Notification({ title: title, body: body }).show(); } catch (e) {} }

function repoFromUpdateConfig() {
  try {
    const t = fs.readFileSync(path.join(process.resourcesPath, 'app-update.yml'), 'utf8');
    const o = /owner:\s*(\S+)/.exec(t), r = /repo:\s*(\S+)/.exec(t);
    if (o && r) return o[1] + '/' + r[1];
  } catch (e) {}
  return null;
}

function macUpdateCheck() {
  const repo = repoFromUpdateConfig(); if (!repo) return;
  https.get({ host: 'api.github.com', path: '/repos/' + repo + '/releases/latest', headers: { 'User-Agent': 'fantasy-ticker' } }, function (r) {
    let buf = ''; r.on('data', function (c) { buf += c; });
    r.on('end', function () {
      try {
        const j = JSON.parse(buf); const tag = String(j.tag_name || '').replace(/^v/, '');
        const a = tag.split('.').map(Number), b = app.getVersion().split('.').map(Number);
        let newer = false; for (let i = 0; i < 3; i++) { if ((a[i] || 0) !== (b[i] || 0)) { newer = (a[i] || 0) > (b[i] || 0); break; } }
        if (newer) { updateReady = j.html_url; buildTray(); notify('Fantasy Ticker ' + tag + ' is available', 'Open the tray menu and choose "Download the update".'); }
      } catch (e) {}
    });
  }).on('error', function () {});
}

function setupUpdates() {
  if (!PACKAGED) return;
  if (IS_MAC) { macUpdateCheck(); setInterval(macUpdateCheck, 6 * 3600 * 1000); return; }
  let au = null;
  try { au = require('electron-updater').autoUpdater; } catch (e) { logLine('no updater: ' + e); return; }
  au.autoDownload = true; au.autoInstallOnAppQuit = true;
  au.on('error', function (e) { logLine('update error: ' + e); });
  au.on('update-downloaded', function (info) {
    updateReady = true; buildTray();
    notify('Fantasy Ticker ' + info.version + ' is ready', 'It installs the next time you quit, or choose "Restart to update" in the tray menu.');
  });
  ipcMain.on('app:installUpdate', function () { quitting = true; au.quitAndInstall(); });
  const check = function () { au.checkForUpdates().catch(function (e) { logLine('update check failed: ' + e); }); };
  setTimeout(check, 15000); setInterval(check, 4 * 3600 * 1000);
}

// ---------------------------------------------------------------- tray menu
function buildTray() {
  const items = [
    { label: 'Settings…  (Ctrl+Alt+,)', click: function () { openSetup(); } },
    { label: 'Lineup view  (Ctrl+Alt+P)', click: togglePeek },
    { label: 'League view  (Ctrl+Alt+L)', click: cycleLeague },
    { type: 'separator' }
  ];
  if (typeof updateReady === 'string') items.push({ label: 'Download the update', click: function () { shell.openExternal(updateReady); } });
  else if (updateReady) items.push({ label: 'Restart to update', click: function () { quitting = true; try { require('electron-updater').autoUpdater.quitAndInstall(); } catch (e) { app.quit(); } } });
  items.push({ label: 'Quit  (Ctrl+Alt+Q)', click: function () { app.quit(); } });
  const menu = Menu.buildFromTemplate(items);
  if (!tray) {
    let img = nativeImage.createEmpty();
    try { img = nativeImage.createFromPath(path.join(__dirname, 'assets', 'tray.png')); } catch (e) {}
    tray = new Tray(img);
    tray.setToolTip('Fantasy Ticker');
    tray.on('click', function () { if (!IS_MAC) openSetup(); });
  }
  tray.setContextMenu(menu);
}

// ---------------------------------------------------------------- start
function start() {
  if (IS_MAC && app.dock) app.dock.hide();     // lives in the menu bar, no dock icon
  buildTray();
  const begin = function (needsSetup) {
    if (needsSetup) openSetup(true); else createTicker();
    setupUpdates();
  };
  if (PACKAGED) {
    setInterval(function () { call('/state?since=0'); }, 5000);   // keeps the background program alive even while only the setup window is open
    startServer().then(function () {
      return getJson('/api/config').then(function (c) { begin(!!c.needs_setup); }, function () { begin(false); });
    }).catch(function (e) {
      logLine('start failed: ' + e);
      require('electron').dialog.showErrorBox('Fantasy Ticker could not start', 'The background program did not start.\nDetails are in ' + path.join(DATA_DIR, 'server.log'));
      app.quit();
    });
  } else {
    begin(process.env.TICKER_HAS_TEAMS === '0');
  }
}

if (!app.requestSingleInstanceLock()) { app.quit(); }
else {
  app.on('second-instance', function () { openSetup(); });   // starting it again opens the settings
  app.whenReady().then(start);
  app.on('window-all-closed', function () { /* stays in the tray; Quit is in the tray menu or Ctrl+Alt+Q */ });
  app.on('before-quit', function () { quitting = true; });
  app.on('will-quit', function () {
    globalShortcut.unregisterAll();
    if (server) { try { server.kill(); } catch (e) {} }
  });
}
