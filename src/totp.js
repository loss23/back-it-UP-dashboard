// Two-step sign-in with an authenticator app: RFC 6238, six digits, 30 seconds.

const LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

export function newSecret() {
  return [...crypto.getRandomValues(new Uint8Array(32))].map((b) => LETTERS[b & 31]).join(""); // 160 bits
}

function fromBase32(text) {
  const out = [];
  let bits = 0, value = 0;
  for (const letter of text) {
    value = (value << 5 | LETTERS.indexOf(letter)) & 0xffff;
    bits += 5;
    if (bits >= 8) { bits -= 8; out.push(value >> bits & 255); }
  }
  return new Uint8Array(out);
}

export async function codeAt(secret, step) {
  const key = await crypto.subtle.importKey("raw", fromBase32(secret), { name: "HMAC", hash: "SHA-1" }, false, ["sign"]);
  const time = new DataView(new ArrayBuffer(8));
  time.setUint32(0, Math.floor(step / 2 ** 32));
  time.setUint32(4, step >>> 0);
  const mac = new DataView(await crypto.subtle.sign("HMAC", key, time.buffer));
  return String((mac.getUint32(mac.getUint8(19) & 15) & 0x7fffffff) % 1_000_000).padStart(6, "0");
}

/** The 30-second step a code belongs to, or 0. One step either side allows for a phone clock that is a little off. */
export async function stepOf(secret, code, seconds) {
  if (!/^\d{6}$/.test(code)) return 0;
  const now = Math.floor(seconds / 30);
  let found = 0;
  for (const step of [now - 1, now, now + 1]) if (await codeAt(secret, step) === code) found = step;
  return found;
}
