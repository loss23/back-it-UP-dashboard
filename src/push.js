// Phone notifications (Web Push): RFC 8291 encryption and RFC 8292 sender identity, with the platform's own crypto.
// Only the phone can read a message. The push services in between (Google, Apple, Mozilla, Microsoft) cannot.

const utf8 = (s) => new TextEncoder().encode(s);
const toUrl64 = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
export const fromUrl64 = (s) => Uint8Array.from(atob(s.replaceAll("-", "+").replaceAll("_", "/")), (c) => c.charCodeAt(0));
const join = (...parts) => {
  const all = new Uint8Array(parts.reduce((n, p) => n + p.byteLength, 0));
  let at = 0;
  for (const part of parts) { all.set(new Uint8Array(part.buffer ?? part, part.byteOffset ?? 0, part.byteLength), at); at += part.byteLength; }
  return all;
};
const CURVE = { name: "ECDH", namedCurve: "P-256" }, SIGN = { name: "ECDSA", namedCurve: "P-256" };

/** Only real push services, so a made-up address cannot make the server call anything else. */
export function isPushService(endpoint) {
  if (!URL.canParse(endpoint) || endpoint.length > 1000) return false;
  const { protocol, hostname, port, username } = new URL(endpoint);
  return protocol === "https:" && !port && !username && (hostname === "fcm.googleapis.com"
    || [".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com"].some((end) => hostname.endsWith(end)));
}

/** This dashboard's sender keys, made the first time they are needed. */
export async function senderKeys(env) {
  const read = async () => (await env.DB.prepare("SELECT value FROM settings WHERE key = 'push_keys'").first())?.value;
  let saved = await read();
  if (!saved) {
    const pair = await crypto.subtle.generateKey(SIGN, true, ["sign", "verify"]);
    const value = JSON.stringify({ public: toUrl64(await crypto.subtle.exportKey("raw", pair.publicKey)), private: await crypto.subtle.exportKey("jwk", pair.privateKey) });
    await env.DB.prepare("INSERT INTO settings (key, value) VALUES ('push_keys', ?) ON CONFLICT (key) DO NOTHING").bind(value).run();
    saved = await read(); // two requests at once still end up with the same keys
  }
  return JSON.parse(saved);
}

async function hkdf(salt, secret, info, length) {
  const key = await crypto.subtle.importKey("raw", secret, "HKDF", false, ["deriveBits"]);
  return new Uint8Array(await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt, info }, key, length * 8));
}

async function encrypt(sub, text) {
  const theirs = fromUrl64(sub.p256dh), auth = fromUrl64(sub.auth), salt = crypto.getRandomValues(new Uint8Array(16));
  const pair = await crypto.subtle.generateKey(CURVE, true, ["deriveBits"]);
  const ours = new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey));
  const shared = await crypto.subtle.deriveBits({ name: "ECDH", public: await crypto.subtle.importKey("raw", theirs, CURVE, false, []) }, pair.privateKey, 256);
  const secret = await hkdf(auth, shared, join(utf8("WebPush: info\0"), theirs, ours), 32);
  const key = await crypto.subtle.importKey("raw", await hkdf(salt, secret, utf8("Content-Encoding: aes128gcm\0"), 16), "AES-GCM", false, ["encrypt"]);
  const iv = await hkdf(salt, secret, utf8("Content-Encoding: nonce\0"), 12);
  const sealed = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, join(utf8(text), new Uint8Array([2])));
  return join(salt, new Uint8Array([0, 0, 16, 0, ours.length]), ours, new Uint8Array(sealed));
}

async function identity(keys, endpoint) {
  const part = (data) => toUrl64(utf8(JSON.stringify(data)));
  const claim = `${part({ typ: "JWT", alg: "ES256" })}.${part({ aud: new URL(endpoint).origin, exp: Math.floor(Date.now() / 1000) + 12 * 3600, sub: "https://smartfox.us" })}`;
  const key = await crypto.subtle.importKey("jwk", keys.private, SIGN, false, ["sign"]);
  return `vapid t=${claim}.${toUrl64(await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, utf8(claim)))}, k=${keys.public}`;
}

/** message: { title, body, tag, pc }. Returns how many phones took it. Phones that are gone are forgotten. */
export async function sendPush(env, subs, message) {
  if (!subs.length) return 0;
  const keys = await senderKeys(env), text = JSON.stringify(message);
  const results = await Promise.allSettled(subs.slice(0, 40).map(async (sub) => { // 40 stays inside the free plan's limit for one request
    const response = await fetch(sub.endpoint, {
      method: "POST", body: await encrypt(sub, text), redirect: "manual", signal: AbortSignal.timeout(10_000),
      headers: { Authorization: await identity(keys, sub.endpoint), "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", TTL: "86400", Urgency: "high" },
    });
    await response.body?.cancel();
    if (response.status === 404 || response.status === 410) await env.DB.prepare("DELETE FROM push_subs WHERE endpoint = ?").bind(sub.endpoint).run();
    if (!response.ok) throw new Error(`${new URL(sub.endpoint).hostname} answered ${response.status}`);
  }));
  const failed = results.filter((r) => r.status === "rejected");
  if (failed.length) console.error(JSON.stringify({ message: "push failed", count: failed.length, error: String(failed[0].reason?.message ?? failed[0].reason) }));
  return results.length - failed.length;
}
