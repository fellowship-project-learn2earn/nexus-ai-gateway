// Works out the caller's IP for signup rate limiting.
// Order: Cloudflare's header (if the domain is proxied) -> x-real-ip ->
// last x-forwarded-for entry (the one appended by the trusted proxy) ->
// one shared 'unknown' bucket. Behind the Cloudflare Tunnel every real request
// carries cf-connecting-ip, so only traffic that reached the origin some other
// way lands in the shared bucket, and it is throttled as a group. A per-request
// random value here would hand every such caller a fresh bucket and bypass the
// SIGNUPS_PER_IP_PER_DAY limit entirely.
const h = $input.first().json.headers || {};
const first = (v) => (v || '').toString().split(',')[0].trim();
const last = (v) => (v || '').toString().split(',').pop().trim();
const ip = first(h['cf-connecting-ip']) || first(h['x-real-ip']) || last(h['x-forwarded-for']) || 'unknown';
return [{ json: { ip } }];
