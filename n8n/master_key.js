// Decides whether the request carries the master key (GATEWAY_API_KEY).
// Both values are hashed to a fixed length first, then compared with
// crypto.timingSafeEqual, so the comparison time doesn't depend on how many
// leading characters of a guess are right. An unset GATEWAY_API_KEY or an
// empty header is never a match, so a misconfigured instance can't be opened
// with an empty key. Passes the request item through with `isMaster` added.
const crypto = require('crypto');
const item = $input.first().json;
const presented = ((item.headers || {})['x-api-key'] || '').toString();
const master = ($env.GATEWAY_API_KEY || '').toString();
const digest = (v) => crypto.createHash('sha256').update(v, 'utf8').digest();
const isMaster = presented.length > 0 && master.length > 0
  && crypto.timingSafeEqual(digest(presented), digest(master));
return [{ json: { ...item, isMaster } }];
