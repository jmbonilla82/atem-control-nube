// Actualizador de ATEM Control Nube.
// Revisa GitHub y, si hay una versión nueva, la descarga en la carpeta "app".
// Si no hay internet, sigue con la versión que ya está descargada.
const fs = require('fs');
const path = require('path');
const os = require('os');
const { execFileSync } = require('child_process');

const DIR = __dirname;
const APP = path.join(DIR, 'app');
const CONFIG = process.env.ATEM_CONFIG || path.join(DIR, 'atem.config.json');
let cfg = {};
try { cfg = JSON.parse(fs.readFileSync(CONFIG, 'utf8')); } catch {}
const REPO = cfg.repo || 'jmbonilla82/atem-control-nube';
const BRANCH = cfg.branch || 'main';
const headers = { 'User-Agent': 'atem-control-nube-updater' };
if (cfg.githubToken) headers.Authorization = `Bearer ${cfg.githubToken}`;

const current = () => { try { return fs.readFileSync(path.join(APP, '.version'), 'utf8').trim(); } catch { return ''; } };
const has = () => fs.existsSync(path.join(APP, 'server.js'));

(async () => {
  console.log('Buscando actualizaciones…');
  let sha;
  try {
    const r = await fetch(`https://api.github.com/repos/${REPO}/commits/${BRANCH}`, { headers: { ...headers, Accept: 'application/vnd.github.sha' }, signal: AbortSignal.timeout(10000) });
    if (r.status === 404 || r.status === 401) throw new Error('No se encontró el repositorio (¿es privado y falta "githubToken" en atem.config.json?)');
    if (!r.ok) throw new Error(`GitHub respondió ${r.status}`);
    sha = (await r.text()).trim().slice(0, 7);
  } catch (e) {
    console.log(`No se pudo revisar: ${e.message}`);
    console.log(has() ? 'Sigo con la versión actual.' : 'Todavía no hay ninguna versión descargada.');
    return;
  }
  if (sha === current() && has()) { console.log(`Ya tienes la última versión (${sha}).`); return; }

  console.log(`Descargando versión ${sha}…`);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atem-'));
  const tgz = path.join(tmp, 'app.tar.gz');
  try {
    const r = await fetch(`https://api.github.com/repos/${REPO}/tarball/${BRANCH}`, { headers, signal: AbortSignal.timeout(300000) });
    if (!r.ok) throw new Error(`GitHub respondió ${r.status}`);
    fs.writeFileSync(tgz, Buffer.from(await r.arrayBuffer()));
    const NEW = APP + '.new', OLD = APP + '.old';
    fs.rmSync(NEW, { recursive: true, force: true });
    fs.mkdirSync(NEW);
    execFileSync('tar', ['-xzf', tgz, '-C', NEW, '--strip-components=1']);
    if (!fs.existsSync(path.join(NEW, 'server.js'))) throw new Error('La descarga no trae server.js');
    fs.writeFileSync(path.join(NEW, '.version'), sha);
    fs.rmSync(OLD, { recursive: true, force: true });
    if (fs.existsSync(APP)) fs.renameSync(APP, OLD);
    fs.renameSync(NEW, APP);
    fs.rmSync(OLD, { recursive: true, force: true });
    console.log(`Actualizado a la versión ${sha}.`);
  } catch (e) {
    console.log(`Falló la descarga: ${e.message}`);
    console.log(has() ? 'Sigo con la versión actual.' : '');
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
})();
