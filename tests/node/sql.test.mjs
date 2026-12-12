import { PGlite } from '@electric-sql/pglite';
import fs from 'fs';
const D = new URL('../../sql/', import.meta.url).pathname;
const schema = fs.readFileSync(D + 'schema.sql', 'utf8');
const checkSql = fs.readFileSync(D + 'check_key_and_quota.sql', 'utf8');
const createSql = fs.readFileSync(D + 'create_key.sql', 'utf8');
const scrubSql = fs.readFileSync(D + 'scrub_plaintext_keys.sql', 'utf8');
const KEY_RE = /^blb_[0-9a-f]{8}_[0-9a-f]{64}$/;
import { createHash } from 'crypto';
const sha = (s) => createHash('sha256').update(s, 'utf8').digest('hex');

let pass = 0, fail = 0;
const ok = (cond, name) => { cond ? (pass++, console.log('PASS', name)) : (fail++, console.log('FAIL', name)); };

const db = new PGlite();

// Simulate the EARLIER deployed table (no is_team / signup_ip_hash / label) then upgrade it.
await db.exec(`CREATE TABLE api_keys (
  id SERIAL PRIMARY KEY, api_key TEXT UNIQUE NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), daily_limit INTEGER NOT NULL DEFAULT 50,
  daily_request_count INTEGER NOT NULL DEFAULT 0, last_request_date DATE NOT NULL DEFAULT CURRENT_DATE,
  total_request_count INTEGER NOT NULL DEFAULT 0);
  INSERT INTO api_keys (api_key) VALUES ('legacy-key-from-before');`);
await db.exec(schema);
await db.exec(schema); // idempotent: second run must not fail
const cols = (await db.query(`SELECT column_name FROM information_schema.columns WHERE table_name='api_keys'`)).rows.map(r => r.column_name);
ok(['is_team','signup_ip_hash','label'].every(c => cols.includes(c)), 'schema upgrades an existing table and is idempotent');
ok((await db.query(`SELECT COUNT(*)::int n FROM api_keys WHERE api_key='legacy-key-from-before'`)).rows[0].n === 1, 'existing rows survive the upgrade');
const legacyRow = (await db.query(`SELECT api_key_hash, key_prefix FROM api_keys WHERE api_key='legacy-key-from-before'`)).rows[0];
ok(legacyRow.api_key_hash === sha('legacy-key-from-before') && legacyRow.key_prefix === 'legacy-k',
   'the upgrade backfills the hash (sha256 hex, same as Node) and display prefix of keys issued before hashing');
const hidx = (await db.query(`SELECT indexdef FROM pg_indexes WHERE tablename='api_keys' AND indexname='idx_api_keys_hash'`)).rows[0];
ok(hidx && /UNIQUE INDEX .*\(api_key_hash\)/.test(hidx.indexdef), 'unique index on api_key_hash');
const idx = (await db.query(`SELECT indexdef FROM pg_indexes WHERE tablename='api_keys' AND indexname='idx_api_keys_public_usage'`)).rows[0];
ok(idx && /\(last_request_date\) INCLUDE \(daily_request_count\) WHERE \(is_team = false\)/.test(idx.indexdef),
   'partial covering index for the global-cap aggregate exists');

// ---- create_key ----
const mint = async (ip, max='3') => (await db.query(createSql, [ip, max, 'salt'])).rows[0].api_key;
const k1 = await mint('1.2.3.4');
ok(KEY_RE.test(k1), 'minted key has the blb_<8 hex>_<64 hex> format');
const k1row = (await db.query(`SELECT api_key, api_key_hash, key_prefix FROM api_keys WHERE api_key_hash=$1`, [sha(k1)])).rows[0];
ok(k1row && k1row.api_key === null, 'a newly minted key is never stored in plaintext');
ok(k1row.key_prefix === k1.slice(0, 12), 'only the display prefix (blb_ + 8 hex) is kept alongside the hash');
const anyPlain = (await db.query(`SELECT COUNT(*)::int n FROM api_keys WHERE api_key = $1 OR api_key_hash = $1 OR key_prefix = $1`, [k1])).rows[0].n;
ok(anyPlain === 0, 'the full key appears in no column');
const k2 = await mint('1.2.3.4'); const k3 = await mint('1.2.3.4');
ok(new Set([k1,k2,k3]).size === 3, 'minted keys are unique');
ok((await mint('1.2.3.4')) === null, '4th signup from the same IP is refused (api_key NULL)');
ok(KEY_RE.test(await mint('9.9.9.9')), 'a different IP can still sign up');
const stored = (await db.query(`SELECT signup_ip_hash FROM api_keys WHERE api_key_hash=$1`, [sha(k1)])).rows[0].signup_ip_hash;
ok(/^[0-9a-f]{64}$/.test(stored) && !stored.includes('1.2.3.4'), 'only a salted hash of the IP is stored, never the raw IP');
// the 24h window: backdate the 3 keys, the IP can sign up again
await db.query(`UPDATE api_keys SET created_at = NOW() - INTERVAL '25 hours' WHERE signup_ip_hash IS NOT NULL AND api_key_hash IN ($1,$2,$3)`, [sha(k1),sha(k2),sha(k3)]);
ok(KEY_RE.test(await mint('1.2.3.4')), 'signup limit window rolls over after 24h');

// ---- check_key_and_quota ----
const check = async (key, cap='5000') => (await db.query(checkSql, [key, cap])).rows[0];
let r = await check('does-not-exist');
ok(r.allowed === 0 && r.known === false, 'unknown key -> allowed 0, known false (=> 401)');
r = await check("x' OR '1'='1");
ok(r.allowed === 0 && r.known === false, 'SQL injection string is treated as a plain (unknown) key');
r = await check('');
ok(r.allowed === 0 && r.known === false, 'empty key -> 401 path');

// ---- hashed lookup ----
ok((await check(k1)).allowed === 1, 'a minted key works: it is found by its hash');
ok((await check(sha(k1))).known === false, "presenting the stored hash itself is not accepted (it is hashed again)");
ok((await check(k1.slice(0, 12))).known === false, 'presenting the display prefix is not accepted');
ok((await check('legacy-key-from-before')).allowed === 1, 'an old plaintext key still works after the backfill');

await db.query(`INSERT INTO api_keys (api_key, daily_limit) VALUES ('quota-key', 2)`);
ok((await check('quota-key')).allowed === 1, 'request 1 allowed');
ok((await check('quota-key')).allowed === 1, 'request 2 allowed');
r = await check('quota-key');
ok(r.allowed === 0 && r.known === true, 'request 3 denied, key known (=> 429)');
const row = (await db.query(`SELECT daily_request_count d, total_request_count t FROM api_keys WHERE api_key='quota-key'`)).rows[0];
ok(row.d === 2 && row.t === 2, 'denied requests are not counted');

await db.query(`UPDATE api_keys SET last_request_date = CURRENT_DATE - 1 WHERE api_key='quota-key'`);
ok((await check('quota-key')).allowed === 1, 'quota resets on a new day');
const row2 = (await db.query(`SELECT daily_request_count d, total_request_count t FROM api_keys WHERE api_key='quota-key'`)).rows[0];
ok(row2.d === 1 && row2.t === 3, 'daily counter restarts at 1, lifetime total keeps growing');

// ---- global cap + team keys ----
await db.exec(`DELETE FROM api_keys; INSERT INTO api_keys (api_key, daily_limit) VALUES ('a',100),('b',100);
               INSERT INTO api_keys (api_key, daily_limit, is_team) VALUES ('team',1000000,TRUE);`);
let allowed = 0;
for (const k of ['a','b','a','b','a','b']) allowed += (await check(k, '3')).allowed;
ok(allowed === 3, 'global cap of 3 stops public traffic after 3 requests total');
r = await check('a','3');
ok(r.allowed === 0 && r.known === true, 'over the global cap -> 429, not 401');
ok((await check('team','3')).allowed === 1, 'team keys bypass the global cap');

// ---- scrub: removing the plaintext of keys issued before hashing ----
await db.exec(`DELETE FROM api_keys`);
await db.query(`INSERT INTO api_keys (api_key) VALUES ('old-plain-1'), ('old-plain-2')`);
const minted = await mint('5.5.5.5');
const scrubbed = await db.exec(scrubSql);
const report = scrubbed[scrubbed.length - 1].rows[0];   // the script ends with a report
ok(report.plaintext_remaining === 0 && report.unhashed_rows === 0, 'scrub reports no plaintext and no unhashed rows left');
ok((await db.query(`SELECT COUNT(*)::int n FROM api_keys WHERE api_key IS NOT NULL`)).rows[0].n === 0, 'scrub removes every plaintext key');
ok((await check('old-plain-1')).allowed === 1 && (await check(minted)).allowed === 1, 'old and new keys keep working after the scrub');
await db.query(`INSERT INTO api_keys (api_key, is_team, label) VALUES ('partner-plain', TRUE, 'partner')`);
const partner = (await db.query(`SELECT api_key, api_key_hash FROM api_keys WHERE label='partner'`)).rows[0];
ok(partner.api_key === null && partner.api_key_hash === sha('partner-plain'), 'after the scrub, an admin INSERT of a plaintext key stores only its hash');
ok((await check('partner-plain')).allowed === 1, 'and that key works');
const adminBlb = 'blb_0123abcd_' + 'f'.repeat(64);
await db.query(`INSERT INTO api_keys (api_key, label) VALUES ($1, 'admin-blb')`, [adminBlb]);
ok((await db.query(`SELECT key_prefix FROM api_keys WHERE label='admin-blb'`)).rows[0].key_prefix === 'blb_0123abcd',
   'an admin-issued blb_ key gets the same 12-character display prefix as a signup key');
await db.exec(schema);  // re-running the schema later must not bring plaintext storage back
await db.query(`INSERT INTO api_keys (api_key, label) VALUES ('after-rerun', 'rerun')`);
ok((await db.query(`SELECT api_key FROM api_keys WHERE label='rerun'`)).rows[0].api_key === null, 're-running schema.sql after the scrub keeps discarding plaintext');
await db.exec(scrubSql);
ok(true, 'the scrub is idempotent');

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
