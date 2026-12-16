// ATEM Control Nube — puente entre el navegador y los ATEM de la red local.
// Ejecutar en un equipo de la red de la oficina:  node server.js
// Luego abrir en el navegador:  http://localhost:3000  (o http://IP-del-equipo:3000)

const http = require('http');
const fs = require('fs');
const path = require('path');
const { WebSocketServer } = require('ws');
const { Atem, Enums } = require('atem-connection');

const CONFIG_FILE = process.env.ATEM_CONFIG || path.join(__dirname, 'atem.config.json');
const VERSION = (() => { try { return fs.readFileSync(path.join(__dirname, '.version'), 'utf8').trim(); } catch { return 'dev'; } })();
const RESTART_CODE = 42; // el lanzador busca actualizaciones y vuelve a arrancar
const PUBLIC = path.join(__dirname, 'public');

const loadConfig = () => {
  try { return JSON.parse(fs.readFileSync(CONFIG_FILE, 'utf8')); }
  catch { return { port: 3000, pin: '', devices: [] }; }
};
const saveConfig = () => fs.writeFileSync(CONFIG_FILE, JSON.stringify(config, null, 2));
const config = loadConfig();
const PORT = Number(process.env.PORT || config.port || 3000);
const HOST = config.host || '0.0.0.0';

// ---------- Conexiones a los ATEM ----------
const devices = new Map(); // id -> { cfg, atem, connected }

function addDevice(cfg) {
  const atem = new Atem();
  const d = { cfg, atem, connected: false };
  devices.set(cfg.id, d);
  atem.on('connected', () => { d.connected = true; log(`Conectado a ${cfg.name} (${cfg.ip})`); pushDevices(); pushState(cfg.id); });
  atem.on('disconnected', () => { d.connected = false; log(`Desconectado de ${cfg.name}`); pushDevices(); });
  atem.on('stateChanged', () => scheduleState(cfg.id));
  atem.on('error', e => log(`Error ${cfg.name}: ${e}`));
  atem.connect(cfg.ip).catch(e => log(`No se pudo conectar a ${cfg.name}: ${e.message}`));
  return d;
}
config.devices.forEach(addDevice);

function snapshot(id) {
  const d = devices.get(id);
  if (!d || !d.connected || !d.atem.state) return null;
  const s = d.atem.state;
  const meCount = s.info?.capabilities?.mixEffects || 1;
  const mes = [];
  for (let m = 0; m < meCount; m++) {
    const me = s.video.mixEffects[m];
    if (!me) continue;
    mes.push({
      pg: me.programInput,
      pv: me.previewInput,
      style: me.transitionProperties?.style ?? 0,
      inTr: me.transitionPosition?.inTransition || false,
      pos: me.transitionPosition?.handlePosition || 0,
      ftb: me.fadeToBlack?.isFullyBlack || false,
      ftbTr: me.fadeToBlack?.inTransition || false,
    });
  }
  const inputs = Object.values(s.inputs || {})
    .filter(Boolean)
    .map(i => ({ id: i.inputId, short: i.shortName, long: i.longName, me: i.meAvailability }));
  const macros = (s.macro?.macroProperties || [])
    .map((m, i) => (m && m.isUsed ? { i, name: m.name || `Macro ${i + 1}` } : null))
    .filter(Boolean);
  const dsks = (s.video.downstreamKeyers || []).map(k => !!k?.onAir);
  return {
    model: s.info?.productIdentifier || '',
    mes, inputs, macros, dsks,
    streaming: s.streaming?.status?.state === Enums.StreamingStatus.Streaming,
    recording: s.recording?.status?.state === Enums.RecordingStatus.Recording,
  };
}

// ---------- Servidor web ----------
const MIME = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png', '.svg': 'image/svg+xml' };
const server = http.createServer((req, res) => {
  let p = decodeURIComponent(new URL(req.url, 'http://x').pathname);
  if (p === '/') p = '/index.html';
  const file = path.normalize(path.join(PUBLIC, p));
  if (!file.startsWith(PUBLIC)) { res.writeHead(403); return res.end(); }
  fs.readFile(file, (err, data) => {
    if (err) { res.writeHead(404); return res.end('No encontrado'); }
    res.writeHead(200, { 'Content-Type': MIME[path.extname(file)] || 'application/octet-stream' });
    res.end(data);
  });
});

const wss = new WebSocketServer({ server, path: '/ws' });
const send = (ws, msg) => ws.readyState === 1 && ws.send(JSON.stringify(msg));
const broadcast = msg => wss.clients.forEach(ws => ws.authed && send(ws, msg));
const deviceList = () => [...devices.values()].map(d => ({ id: d.cfg.id, name: d.cfg.name, ip: d.cfg.ip, connected: d.connected }));
const pushDevices = () => broadcast({ type: 'devices', list: deviceList() });
const pushState = id => broadcast({ type: 'state', id, state: snapshot(id) });
const log = t => { console.log(new Date().toLocaleTimeString(), t); broadcast({ type: 'log', text: t }); };

const timers = new Map();
function scheduleState(id) { // agrupa cambios: máx. ~30 envíos por segundo
  if (timers.has(id)) return;
  timers.set(id, setTimeout(() => { timers.delete(id); pushState(id); }, 33));
}

wss.on('connection', (ws, req) => {
  const pin = new URL(req.url, 'http://x').searchParams.get('pin') || '';
  ws.authed = !config.pin || pin === config.pin;
  if (!ws.authed) { send(ws, { type: 'auth', ok: false }); return ws.close(); }
  send(ws, { type: 'auth', ok: true });
  send(ws, { type: 'hello', version: VERSION, updatable: !!process.env.ATEM_LAUNCHER });
  send(ws, { type: 'devices', list: deviceList() });
  devices.forEach((d, id) => send(ws, { type: 'state', id, state: snapshot(id) }));

  ws.on('message', async raw => {
    let m; try { m = JSON.parse(raw); } catch { return; }
    if (m.cmd === 'update') {
      if (!process.env.ATEM_LAUNCHER) return send(ws, { type: 'log', text: 'Actualizar solo funciona al abrirlo con el lanzador' });
      log('Buscando actualización y reiniciando…');
      setTimeout(() => process.exit(RESTART_CODE), 300);
      return;
    }
    if (m.cmd === 'addDevice') {
      const ip = String(m.ip || '').trim(), name = String(m.name || ip).trim();
      if (!/^[\d.]+$|^[\w.-]+$/.test(ip)) return send(ws, { type: 'log', text: 'IP no válida' });
      const id = 'd' + Date.now();
      config.devices.push({ id, name, ip }); saveConfig(); addDevice({ id, name, ip }); pushDevices();
      return;
    }
    if (m.cmd === 'removeDevice') {
      const d = devices.get(m.dev); if (!d) return;
      d.atem.disconnect().catch(() => {}); devices.delete(m.dev);
      config.devices = config.devices.filter(x => x.id !== m.dev); saveConfig(); pushDevices();
      return;
    }
    const d = devices.get(m.dev);
    if (!d || !d.connected) return send(ws, { type: 'log', text: 'El equipo no está conectado' });
    const a = d.atem, me = Number(m.me) || 0, v = m.value;
    try {
      switch (m.cmd) {
        case 'pg': await a.changeProgramInput(Number(v), me); break;
        case 'pv': await a.changePreviewInput(Number(v), me); break;
        case 'cut': await a.cut(me); break;
        case 'auto': await a.autoTransition(me); break;
        case 'style': await a.setTransitionStyle({ nextStyle: Number(v) }, me); break;
        case 'tbar': await a.setTransitionPosition(Math.round(Number(v) * 10000), me); break;
        case 'ftb': await a.fadeToBlack(me); break;
        case 'dsk': await a.setDownstreamKeyOnAir(!!m.on, Number(v) || 0); break;
        case 'dskAuto': await a.autoDownstreamKey(Number(v) || 0); break;
        case 'macro': await a.macroRun(Number(v)); break;
        case 'stream': await (v ? a.startStreaming() : a.stopStreaming()); break;
        case 'record': await (v ? a.startRecording() : a.stopRecording()); break;
        default: return;
      }
      console.log(new Date().toLocaleTimeString(), d.cfg.name, m.cmd, v ?? '');
    } catch (e) {
      send(ws, { type: 'log', text: `Error en ${m.cmd}: ${e.message}` });
    }
  });
});

server.listen(PORT, HOST, () => {
  const nets = Object.values(require('os').networkInterfaces()).flat().filter(n => n && n.family === 'IPv4' && !n.internal);
  console.log(`\nATEM Control Nube listo (versión ${VERSION}).`);
  console.log(`  En este equipo:     http://localhost:${PORT}`);
  if (HOST === '0.0.0.0') nets.forEach(n => console.log(`  Desde la red local: http://${n.address}:${PORT}`));
  else console.log('  (Solo accesible desde este equipo. Pon "host": "0.0.0.0" en atem.config.json para abrirlo desde otros equipos.)');
  console.log('  No cierres esta ventana mientras uses el panel.');
  console.log(`  Equipos configurados: ${config.devices.length} (edita atem.config.json o agrégalos desde la página)\n`);
});
