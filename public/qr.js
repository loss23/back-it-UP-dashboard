"use strict";
/** A QR code as a grid of true/false, for text up to 271 bytes (byte mode, level L, versions 1 to 10). */
function qrGrid(text) {
  const data = [...new TextEncoder().encode(text)];
  const TOTAL = [26, 44, 70, 100, 134, 172, 196, 242, 292, 346], CHECK = [7, 10, 15, 20, 26, 18, 20, 24, 30, 18], BLOCKS = [1, 1, 1, 1, 1, 2, 2, 2, 2, 4];
  const ALIGN = [[], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34], [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50]];
  const room = (v) => TOTAL[v] - CHECK[v] * BLOCKS[v], head = (v) => v === 9 ? 3 : 2;
  let v = 0;
  while (v < 10 && data.length + head(v) > room(v)) v++;
  if (v === 10) throw new Error("Too long for this QR code.");

  const bits = [];
  const put = (value, count) => { for (let i = count - 1; i >= 0; i--) bits.push(value >> i & 1); };
  put(4, 4); put(data.length, v === 9 ? 16 : 8); data.forEach((b) => put(b, 8));
  put(0, Math.min(4, room(v) * 8 - bits.length)); while (bits.length % 8) bits.push(0);
  const words = [];
  for (let i = 0; i < bits.length; i += 8) words.push(parseInt(bits.slice(i, i + 8).join(""), 2));
  for (let pad = 0xec; words.length < room(v); pad ^= 0xec ^ 0x11) words.push(pad);

  // Reed-Solomon check words
  const times = (a, b) => { let r = 0; for (; b; b >>= 1) { if (b & 1) r ^= a; a = a << 1 ^ (a & 128 ? 0x11d : 0); } return r; };
  let factors = [1];
  for (let i = 0, root = 1; i < CHECK[v]; i++, root = times(root, 2)) factors = [...factors, 0].map((x, k) => x ^ (k ? times(factors[k - 1], root) : 0));
  const checks = (block) => {
    const rest = Array(CHECK[v]).fill(0);
    for (const word of block) { const lead = word ^ rest.shift(); rest.push(0); factors.slice(1).forEach((f, i) => { rest[i] ^= times(f, lead); }); }
    return rest;
  };
  const short = Math.floor(room(v) / BLOCKS[v]), long = room(v) % BLOCKS[v], blocks = [];
  for (let i = 0, at = 0; i < BLOCKS[v]; i++) { const size = short + (i >= BLOCKS[v] - long ? 1 : 0); blocks.push(words.slice(at, at += size)); }
  const ends = blocks.map(checks), stream = [];
  for (let i = 0; i <= short; i++) for (const b of blocks) if (i < b.length) stream.push(b[i]);
  for (let i = 0; i < CHECK[v]; i++) for (const e of ends) stream.push(e[i]);

  const n = 21 + 4 * v, grid = Array.from({ length: n }, () => Array(n).fill(false)), fixed = Array.from({ length: n }, () => Array(n).fill(false));
  const set = (x, y, on) => { if (x >= 0 && y >= 0 && x < n && y < n) { grid[y][x] = Boolean(on); fixed[y][x] = true; } };
  for (let i = 0; i < n; i++) { set(6, i, i % 2 === 0); set(i, 6, i % 2 === 0); }
  for (const [cx, cy] of [[3, 3], [n - 4, 3], [3, n - 4]]) for (let y = -4; y <= 4; y++) for (let x = -4; x <= 4; x++) { const d = Math.max(Math.abs(x), Math.abs(y)); set(cx + x, cy + y, d !== 2 && d !== 4); }
  const last = ALIGN[v].length - 1;
  ALIGN[v].forEach((cx, i) => ALIGN[v].forEach((cy, j) => {
    if (i === 0 && j === 0 || i === 0 && j === last || i === last && j === 0) return;
    for (let y = -2; y <= 2; y++) for (let x = -2; x <= 2; x++) set(cx + x, cy + y, Math.max(Math.abs(x), Math.abs(y)) !== 1);
  }));
  const remainder = (value, divisor, size) => { let r = value; for (let i = 0; i < size; i++) r = r << 1 ^ (r >> size - 1) * divisor; return r; };
  const format = ((1 << 3) << 10 | remainder(1 << 3, 0x537, 10)) ^ 0x5412, bit = (value, i) => value >> i & 1; // level L, mask 0
  for (let i = 0; i < 6; i++) set(8, i, bit(format, i));
  set(8, 7, bit(format, 6)); set(8, 8, bit(format, 7)); set(7, 8, bit(format, 8));
  for (let i = 9; i < 15; i++) set(14 - i, 8, bit(format, i));
  for (let i = 0; i < 8; i++) set(n - 1 - i, 8, bit(format, i));
  for (let i = 8; i < 15; i++) set(8, n - 15 + i, bit(format, i));
  set(8, n - 8, true);
  if (v >= 6) { const version = (v + 1) << 12 | remainder(v + 1, 0x1f25, 12); for (let i = 0; i < 18; i++) { const a = n - 11 + i % 3, b = Math.floor(i / 3); set(a, b, bit(version, i)); set(b, a, bit(version, i)); } }

  let at = 0;
  for (let right = n - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let k = 0; k < n; k++) for (const x of [right, right - 1]) {
      const y = (right + 1 & 2) === 0 ? n - 1 - k : k;
      if (fixed[y][x]) continue;
      const on = at < stream.length * 8 ? bit(stream[at >> 3], 7 - (at & 7)) : 0; at++;
      grid[y][x] = Boolean(on ^ (x + y) % 2 === 0);
    }
  }
  return grid;
}
