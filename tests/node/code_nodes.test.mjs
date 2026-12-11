// Small n8n Code nodes, run the same way n8n runs them: as an async function body with $input / $env / require.
import fs from 'fs';
import { createRequire } from 'module';
const require = createRequire(import.meta.url);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const load = (name) => {
  const src = fs.readFileSync(new URL(`../../n8n/${name}`, import.meta.url).pathname, 'utf8');
  const fn = new AsyncFunction('$input', '$env', 'require', src);
  return async (json, env = {}) => (await fn({ first: () => ({ json }) }, env, require))[0].json;
};

let pass = 0, fail = 0;
const ok = (c, n) => { c ? (pass++, console.log('PASS', n)) : (fail++, console.log('FAIL', n)); };

// ---- client_ip.js ----
const clientIp = load('client_ip.js');
ok((await clientIp({ headers: { 'cf-connecting-ip': '1.1.1.1', 'x-real-ip': '2.2.2.2' } })).ip === '1.1.1.1', 'client_ip: Cloudflare header wins');
ok((await clientIp({ headers: { 'x-real-ip': '2.2.2.2', 'x-forwarded-for': '9.9.9.9' } })).ip === '2.2.2.2', 'client_ip: x-real-ip before x-forwarded-for');
ok((await clientIp({ headers: { 'x-forwarded-for': 'spoofed, 3.3.3.3' } })).ip === '3.3.3.3', 'client_ip: last x-forwarded-for entry (the trusted proxy\'s)');
const a = (await clientIp({ headers: {} })).ip, b = (await clientIp({})).ip;
ok(a === 'unknown' && b === 'unknown', 'client_ip: requests without proxy headers share one bucket (no per-request bypass)');

// ---- master_key.js ----
const masterKey = load('master_key.js');
const req = (key) => ({ headers: key === undefined ? {} : { 'x-api-key': key }, body: { message: 'hi' } });
const ENV = { GATEWAY_API_KEY: 'the-master-key' };
ok((await masterKey(req('the-master-key'), ENV)).isMaster === true, 'master_key: correct key matches');
ok((await masterKey(req('the-master-kez'), ENV)).isMaster === false, 'master_key: wrong key of equal length does not match');
ok((await masterKey(req('the-master-key-and-more'), ENV)).isMaster === false, 'master_key: longer key does not match');
ok((await masterKey(req('the-master'), ENV)).isMaster === false, 'master_key: prefix does not match');
ok((await masterKey(req(''), ENV)).isMaster === false, 'master_key: empty header does not match');
ok((await masterKey(req(undefined), ENV)).isMaster === false, 'master_key: missing header does not match');
ok((await masterKey(req(''), {})).isMaster === false, 'master_key: unset GATEWAY_API_KEY + empty header does not match');
ok((await masterKey(req('anything'), { GATEWAY_API_KEY: '' })).isMaster === false, 'master_key: empty GATEWAY_API_KEY never matches');
const passed = await masterKey(req('x'), ENV);
ok(passed.body.message === 'hi' && passed.headers['x-api-key'] === 'x', 'master_key: request body and headers pass through for downstream nodes');

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
