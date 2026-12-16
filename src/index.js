// SmartFox Den dashboard: agents report here and pick up a small, fixed set of commands.
// There is deliberately no command to read files, restore, change what or where a PC backs up,
// or run anything else. An update can only be one that SmartFox signed. So a stolen dashboard account cannot be used to take over a computer.

import { ADDRESS, seal, sendMail, unseal } from "./mail.js";
import { newSecret, stepOf } from "./totp.js";
import { fromUrl64, isPushService, sendPush, senderKeys } from "./push.js";

const MIN = 60, HOUR = 3600, DAY = 86400;
const SESSION_SECONDS = 12 * HOUR, LONG_SESSION = 30 * DAY; // the long one only after a second step
const KINDS = ["run", "stop", "schedule", "keep_days", "update", "clear_alarm", "test", "browse", "restore"];
const POINT = /^\d{4}-\d\d-\d\d_\d{6}$/; // when a backup was made, in the PC's own time
const RELEASES = "https://github.com/loss23/back-it-UP-dashboard/releases/latest";
const VERSION = /^\d{1,4}\.\d{1,4}\.\d{1,4}$/;
const DEFAULTS = { overdue_hours: "48", webhook: "", alert_failed: "1", alert_overdue: "1", alert_early: "1", latest_version: "", require_totp: "0" };

class HttpError extends Error {
  constructor(status, message, extra = {}) { super(message); this.status = status; this.extra = extra; }
}
const now = () => Math.floor(Date.now() / 1000);
const text = (value, max) => String(value ?? "").replace(/[\u0000-\u001f\u007f]/g, " ").trim().slice(0, max);
const count = (value, max = Number.MAX_SAFE_INTEGER) => {
  const n = Math.floor(Number(value));
  return Number.isFinite(n) ? Math.min(Math.max(n, 0), max) : 0;
};

function json(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", ...headers },
  });
}

async function readJson(request, limit = 64 * 1024) {
  if (!(request.headers.get("Content-Type") ?? "").startsWith("application/json")) throw new HttpError(415, "Send JSON.");
  const parts = [];
  let size = 0;
  for await (const chunk of request.body ?? []) {
    size += chunk.byteLength;
    if (size > limit) throw new HttpError(413, "That is too much data.");
    parts.push(chunk);
  }
  try {
    const data = JSON.parse(await new Blob(parts).text());
    if (data && typeof data === "object" && !Array.isArray(data)) return data;
  } catch { /* handled below */ }
  throw new HttpError(400, "That was not valid JSON.");
}

async function sha256(value) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function secretToken() {
  return btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32))))
    .replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

async function sameSecret(a, b) {
  const encode = new TextEncoder();
  const [x, y] = await Promise.all([a, b].map((v) => crypto.subtle.digest("SHA-256", encode.encode(v))));
  return crypto.subtle.timingSafeEqual(x, y);
}

// ---------------------------------------------------------------- guessing limits

async function checkGuesses(env, who, allowed) {
  const row = await env.DB.prepare("SELECT COUNT(*) AS n FROM attempts WHERE who = ? AND at > ?")
    .bind(who, now() - 15 * MIN).first();
  if (row.n >= allowed) throw new HttpError(429, "Too many tries. Wait 15 minutes and try again.");
}
const noteGuess = (env, who) => env.DB.prepare("INSERT INTO attempts (who, at) VALUES (?, ?)").bind(who, now()).run();
const caller = (request) => request.headers.get("CF-Connecting-IP") ?? "unknown";

// ---------------------------------------------------------------- settings and alerts

async function getSettings(env) {
  const { results } = await env.DB.prepare("SELECT key, value FROM settings").all();
  return { ...DEFAULTS, ...Object.fromEntries(results.map((r) => [r.key, r.value])) };
}

async function notify(settings, level, title, facts) {
  if (!settings.webhook) return;
  const host = new URL(settings.webhook).hostname;
  const at = (...domains) => domains.some((d) => host === d || host.endsWith("." + d));
  const lines = facts.map(([k, v]) => `${k}: ${v}`);
  let body;
  if (at("discord.com", "discordapp.com")) {
    body = { content: [`**${title}**`, ...lines].join("\n").slice(0, 1900), allowed_mentions: { parse: [] } };
  } else if (at("office.com", "logic.azure.com", "powerplatform.com", "powerautomate.com")) {
    body = { type: "message", attachments: [{ contentType: "application/vnd.microsoft.card.adaptive", contentUrl: null, content: {
      $schema: "http://adaptivecards.io/schemas/adaptive-card.json", type: "AdaptiveCard", version: "1.2", body: [
        { type: "TextBlock", text: title, weight: "Bolder", size: "Medium", color: level, wrap: true },
        { type: "FactSet", facts: facts.map(([k, v]) => ({ title: k, value: String(v) })) }] } }] };
  } else {
    const safe = [title, ...lines].join("\n");
    body = { text: at("slack.com") ? safe.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;") : safe };
  }
  const response = await fetch(settings.webhook, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), redirect: "manual",
    signal: AbortSignal.timeout(10_000),
  });
  await response.body?.cancel();
  if (!response.ok) throw new Error(`the chat link answered ${response.status}`);
}

/** The phones that should hear about a client's PC. An account tied to one client never hears about another. */
async function phonesFor(env, client, adminsOnly = false) {
  const { results } = await env.DB.prepare(`SELECT p.endpoint, p.p256dh, p.auth, u.client FROM push_subs p JOIN users u ON u.id = p.user_id
      WHERE u.disabled = 0 AND (?1 IS NULL OR u.client = '' OR u.client = ?1) AND (?2 = 0 OR u.role = 'admin')`).bind(client, adminsOnly ? 1 : 0).all();
  return results;
}

async function pushRoute(request, env, user, action) {
  if (request.method === "GET") return json({ key: (await senderKeys(env)).public });
  if (request.method === "POST" && action === "test") {
    const { results } = await env.DB.prepare("SELECT endpoint, p256dh, auth FROM push_subs WHERE user_id = ?").bind(user.id).all();
    if (!(await sendPush(env, results, { title: "SmartFox Den", body: "Notifications are working on this device.", tag: "test" }))) throw new HttpError(502, "The test could not be delivered. Turn notifications off and on again.");
    return json({ ok: true });
  }
  const body = await readJson(request, 4096), endpoint = String(body.endpoint ?? "");
  if (request.method === "DELETE") {
    await env.DB.prepare("DELETE FROM push_subs WHERE endpoint = ? AND user_id = ?").bind(endpoint, user.id).run();
    return json({ ok: true });
  }
  if (request.method !== "POST" || action) throw new HttpError(405, "Not allowed.");
  const p256dh = String(body.keys?.p256dh ?? ""), auth = String(body.keys?.auth ?? "");
  let valid = isPushService(endpoint);
  try { valid &&= fromUrl64(p256dh).length === 65 && fromUrl64(auth).length === 16; } catch { valid = false; }
  if (!valid) throw new HttpError(400, "This browser's notifications are not supported.");
  await env.DB.batch([
    env.DB.prepare(`INSERT INTO push_subs (endpoint, user_id, p256dh, auth, created) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (endpoint) DO UPDATE SET user_id = excluded.user_id, p256dh = excluded.p256dh, auth = excluded.auth`).bind(endpoint, user.id, p256dh, auth, now()),
    env.DB.prepare("DELETE FROM push_subs WHERE user_id = ?1 AND endpoint NOT IN (SELECT endpoint FROM push_subs WHERE user_id = ?1 ORDER BY created DESC LIMIT 10)").bind(user.id),
  ]);
  return json({ ok: true });
}

async function quietly(work, what) {
  try { await work; } catch (error) {
    console.error(JSON.stringify({ message: what + " failed", error: String(error?.message ?? error) }));
  }
}

// ---------------------------------------------------------------- agents

async function enroll(request, env) {
  const who = "enroll:" + caller(request);
  await checkGuesses(env, who, 20);
  const body = await readJson(request);
  const code = text(body.code, 40).toUpperCase().replace(/[^A-Z0-9]/g, "");
  const row = await env.DB.prepare("SELECT id, client FROM codes WHERE code_hash = ? AND expires > ?")
    .bind(await sha256(code), now()).first();
  if (!row) {
    await noteGuess(env, who);
    throw new HttpError(403, "That code is wrong or has expired. Make a new one in the dashboard.");
  }
  const id = crypto.randomUUID(), token = secretToken(), t = now();
  await env.DB.batch([
    env.DB.prepare("INSERT INTO devices (id, token_hash, name, client, os, version, created, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
      .bind(id, await sha256(token), text(body.name, 80) || "Unnamed PC", row.client, text(body.os, 80), text(body.version, 20), t, t),
    env.DB.prepare("UPDATE codes SET uses = uses + 1 WHERE id = ?").bind(row.id),
  ]);
  return json({ device_id: id, token, client: row.client });
}

function cleanInfo(info, t) {
  if (!info || typeof info !== "object") return null;
  const r = info.restore;
  return JSON.stringify({
    sources: (Array.isArray(info.sources) ? info.sources : []).slice(0, 30).map((s) => text(s, 260)),
    dest: text(info.dest, 260), keep_days: count(info.keep_days, 3650), schedule: text(info.schedule, 10),
    excludes: count(info.excludes, 10000), free: info.free == null ? null : count(info.free), admin: Boolean(info.admin),
    service: Boolean(info.service), update_error: text(info.update_error, 300),
    size: info.size == null ? null : count(info.size), single: info.single === true, file: info.file == null ? null : count(info.file), doing: ["test", "restore"].includes(info.doing) ? info.doing : "backup",
    disks: (Array.isArray(info.disks) ? info.disks : []).slice(0, 8).map((d) => ({ name: text(d?.name, 80) || "A drive", why: text(d?.why, 80) })),
    restore: r && typeof r === "object" ? { finished: t - count(r.age, 400 * DAY), status: ["ok", "skipped", "cancelled"].includes(r.status) ? r.status : "failed",
      to: text(r.to, 260), files: count(r.files), skipped: count(r.skipped), reason: text(r.reason, 300) } : null,
    hold: info.hold && typeof info.hold === "object" ? { since: count(info.hold.since), why: text(info.hold.why, 300) } : null,
  });
}

/** The names in one folder of a backup. They come from the PC, so only the expected shape is kept. */
function cleanListing(data) {
  if (!data || typeof data !== "object") return "";
  const string = (v, max) => typeof v === "string" ? v.slice(0, max) : "";
  return JSON.stringify({
    path: string(data.path, 1000), when: POINT.test(data.when) ? data.when : "", more: data.more === true,
    points: (Array.isArray(data.points) ? data.points : []).filter((p) => POINT.test(p)).slice(0, 60),
    items: (Array.isArray(data.items) ? data.items : []).slice(0, 500).filter((i) => Array.isArray(i) && typeof i[0] === "string")
      .map(([name, bytes, changed]) => [name.slice(0, 260), bytes === null ? null : count(bytes), count(changed)]),
  });
}

async function sync(request, env, ctx) {
  const token = (request.headers.get("Authorization") ?? "").replace(/^Bearer /, "");
  const device = token && await env.DB.prepare("SELECT id, name, client FROM devices WHERE token_hash = ?").bind(await sha256(token)).first();
  if (!device) throw new HttpError(401, "This computer is not connected to the dashboard any more.");
  const body = await readJson(request, 256 * 1024), t = now(), work = [];

  const info = cleanInfo(body.info, t), test = body.info?.test;
  const running = body.state === "running", known = running || body.state === "idle";
  work.push(env.DB.prepare(`UPDATE devices SET last_seen = ?, version = ?, os = ?, info = COALESCE(?, info),
      state = COALESCE(?, state), progress = COALESCE(?, progress) WHERE id = ?`)
    .bind(t, text(body.version, 20), text(body.os, 80), info, known ? body.state : null, known ? count(running ? body.progress : 0, 100) : null, device.id));

  const jobs = (Array.isArray(body.jobs) ? body.jobs : []).slice(0, 50).filter((j) => j && /^[0-9a-f-]{36}$/.test(j.id) && ["ok", "skipped", "failed"].includes(j.status));
  const firstJob = work.length;
  for (const j of jobs) {
    // Agents send how long ago a backup ended, so a PC with a wrong clock cannot confuse the history.
    work.push(env.DB.prepare(`INSERT OR IGNORE INTO jobs (id, device_id, finished, status, reason, copied, bytes, skipped, online_only, seconds, alarm)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`)
      .bind(j.id, device.id, t - count(j.age, 60 * DAY), j.status, text(j.reason, 300), count(j.copied), count(j.bytes), count(j.skipped), count(j.online_only), count(j.seconds), text(j.alarm, 300)));
  }
  for (const r of (Array.isArray(body.results) ? body.results : []).slice(0, 20)) {
    work.push(env.DB.prepare("UPDATE commands SET status = ?, message = ?, data = CASE kind WHEN 'browse' THEN ? ELSE '' END WHERE id = ? AND device_id = ? AND status = 'sent'")
      .bind(r?.ok ? "done" : "failed", text(r?.message, 200), cleanListing(r?.data), text(r?.id, 40), device.id));
  }
  // The PC repeats its last restore test until the next one. The id makes it count once.
  if (test && /^[0-9a-f-]{36}$/.test(test.id)) {
    work.push(env.DB.prepare("INSERT OR IGNORE INTO restore_tests (id, device_id, finished, ok, files, compared, reason) VALUES (?, ?, ?, ?, ?, ?, ?)")
      .bind(test.id, device.id, t - count(test.age, 400 * DAY), test.ok === true ? 1 : 0, count(test.files), count(test.compared), text(test.reason, 300)));
  }
  if (jobs.some((j) => j.status !== "failed")) work.push(env.DB.prepare("UPDATE devices SET overdue_alerted = 0 WHERE id = ?").bind(device.id));
  const outcome = await env.DB.batch(work);

  const fresh = jobs.filter((j, i) => outcome[firstJob + i].meta.changes && (j.status === "failed" || j.alarm));
  if (fresh.length) {
    const settings = await getSettings(env);
    if (settings.alert_failed === "1") {
      const last = fresh.findLast((j) => j.alarm) ?? fresh.at(-1), alarm = text(last.alarm, 300);
      const what = alarm ? "Possible ransomware" : "Backup FAILED", why = alarm || text(last.reason, 300) || "Not given";
      ctx.waitUntil(quietly(notify(settings, "Attention", `${what}: ${device.name}`,
        [["Client", device.client], ["Computer", device.name], [alarm ? "What changed" : "Reason", why]]), "failure alert"));
      ctx.waitUntil(quietly((async () => sendPush(env, await phonesFor(env, device.client),
        { title: `${alarm ? "Possible ransomware" : "Backup failed"}: ${device.name}`, body: `${device.client}. ${why.slice(0, 220)}`, tag: "pc-" + device.id, pc: device.id }))(), "failure push"));
    }
  }

  const can = (Array.isArray(body.can) ? body.can : []).filter((k) => KINDS.includes(k));
  let commands = [];
  if (can.length) {
    const { results } = await env.DB.prepare(`UPDATE commands SET status = 'sent' WHERE device_id = ? AND status = 'pending'
        AND created > CASE kind WHEN 'stop' THEN ? WHEN 'update' THEN ? ELSE ? END AND kind IN (${can.map(() => "?").join(",")}) RETURNING id, kind, args, created`)
      .bind(device.id, t - 10 * MIN, t - 7 * DAY, t - DAY, ...can).all();
    commands = results.sort((a, b) => a.created - b.created).map((c) => ({ id: c.id, kind: c.kind, args: JSON.parse(c.args) }));
  }
  return json({ commands, client: device.client, name: device.name });
}

// ---------------------------------------------------------------- people

const sessionToken = (request) => /(?:^|;\s*)session=([\w-]{20,100})/.exec(request.headers.get("Cookie") ?? "")?.[1];
const cookie = (request, value, age) =>
  `session=${value}; Path=/api; HttpOnly; SameSite=Strict; Max-Age=${age}${new URL(request.url).protocol === "https:" ? "; Secure" : ""}`;

// Passwords are stored as salted PBKDF2. 100,000 rounds is the most Workers allows.
const ROUNDS = 100_000;
const hex = (bytes) => [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, "0")).join("");
async function hashPassword(password, salt = hex(crypto.getRandomValues(new Uint8Array(16))), rounds = ROUNDS) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(password.normalize("NFKC")), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", hash: "SHA-256", salt: new TextEncoder().encode(salt), iterations: rounds }, key, 256);
  return `${rounds}$${salt}$${hex(bits)}`;
}
async function passwordMatches(password, stored) {
  const [rounds, salt] = (stored || `${ROUNDS}$no-such-account$`).split("$");
  const same = await sameSecret(await hashPassword(password, salt, Number(rounds)), stored || "");
  return same && Boolean(stored);
}
function newPassword(value) {
  const password = typeof value === "string" ? value : "";
  if (password.length < 12) throw new HttpError(400, "Use at least 12 characters. A few unrelated words work well.");
  if (password.length > 200) throw new HttpError(400, "That password is too long.");
  return password;
}
function emailAddress(value) {
  const email = text(value, 200).toLowerCase();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) throw new HttpError(400, "Check the email address.");
  return email;
}

async function startSession(request, env, userId, seconds = SESSION_SECONDS) {
  const token = secretToken();
  await env.DB.batch([
    env.DB.prepare("INSERT INTO sessions (token_hash, user_id, expires) VALUES (?, ?, ?)").bind(await sha256(token), userId, now() + seconds),
    env.DB.prepare("UPDATE users SET last_login = ?, reset_asked = NULL WHERE id = ?").bind(now(), userId),
  ]);
  return json({ ok: true }, 200, { "Set-Cookie": cookie(request, token, seconds) });
}

const needsSetup = async (env) => !(await env.DB.prepare("SELECT 1 FROM users LIMIT 1").first());

/** The first administrator. Later the SETUP_KEY secret can only reset an administrator's password. */
async function setup(request, env) {
  if (!(await needsSetup(env))) throw new HttpError(403, "The dashboard is already set up. Ask an administrator for an account.");
  if ((env.SETUP_KEY ?? "").length < 12) throw new HttpError(503, "Set the SETUP_KEY secret to at least 12 characters first. See the README.");
  const who = "setup:" + caller(request);
  await checkGuesses(env, who, 8);
  const body = await readJson(request, 4096);
  if (!(await sameSecret(String(body.key ?? ""), env.SETUP_KEY))) {
    await noteGuess(env, who);
    throw new HttpError(403, "That setup key is wrong.");
  }
  const id = crypto.randomUUID(), email = emailAddress(body.email), name = text(body.name, 80) || email;
  const made = await env.DB.prepare(`INSERT INTO users (id, email, name, role, password, created)
      SELECT ?, ?, ?, 'admin', ?, ? WHERE NOT EXISTS (SELECT 1 FROM users)`)
    .bind(id, email, name, await hashPassword(newPassword(body.password)), now()).run();
  if (!made.meta.changes) throw new HttpError(403, "The dashboard is already set up.");
  return startSession(request, env, id);
}

async function login(request, env) {
  const body = await readJson(request, 4096);
  const email = text(body.email, 200).toLowerCase();
  const buckets = [["login:" + caller(request), 20], ["login:" + await sha256(email), 8]];
  for (const [who, allowed] of buckets) await checkGuesses(env, who, allowed);
  const user = await env.DB.prepare("SELECT id, password, disabled, totp, totp_last, recovery FROM users WHERE email = ?").bind(email).first();
  // The same work and the same answer whether or not the account exists.
  if (!(await passwordMatches(String(body.password ?? "").slice(0, 200), user?.password)) || user.disabled) {
    for (const [who] of buckets) await noteGuess(env, who);
    throw new HttpError(403, "Wrong email or password.");
  }
  if (!user.totp) return startSession(request, env, user.id);
  const code = String(body.code ?? "");
  if (!code) return json({ need_code: true }); // the password was right; nothing is opened yet
  if (!(await secondStep(env, user, code))) {
    for (const [who] of buckets) await noteGuess(env, who);
    throw new HttpError(403, "That code is wrong or was already used. Wait for the next one.");
  }
  return startSession(request, env, user.id, body.stay === true ? LONG_SESSION : SESSION_SECONDS);
}

// ---------------------------------------------------------------- two-step sign-in

const tidyRecovery = (code) => code.toUpperCase().replace(/[^A-Z0-9]/g, "");

/** Accepts each authenticator code and each recovery code once only, also when two arrive together. */
async function secondStep(env, user, given) {
  const code = given.replace(/\s/g, "").slice(0, 40);
  if (/^\d{6}$/.test(code)) {
    const step = await stepOf(user.totp, code, now());
    if (!step) return false;
    return (await env.DB.prepare("UPDATE users SET totp_last = ?1 WHERE id = ?2 AND totp_last < ?1").bind(step, user.id).run()).meta.changes === 1;
  }
  const hash = await sha256(user.id + tidyRecovery(code)), left = JSON.parse(user.recovery);
  if (!left.includes(hash)) return false;
  return (await env.DB.prepare("UPDATE users SET recovery = ? WHERE id = ? AND recovery = ?")
    .bind(JSON.stringify(left.filter((h) => h !== hash)), user.id, user.recovery).run()).meta.changes === 1;
}

async function askPassword(env, user, password) {
  const who = "password:" + user.id;
  await checkGuesses(env, who, 8);
  const row = await env.DB.prepare("SELECT id, password, totp, totp_new, totp_last, recovery FROM users WHERE id = ?").bind(user.id).first();
  if (!(await passwordMatches(String(password ?? "").slice(0, 200), row.password))) {
    await noteGuess(env, who);
    throw new HttpError(403, "That password is wrong.");
  }
  return row;
}

async function totpRoute(request, env, user, action) {
  if (request.method !== "POST") throw new HttpError(405, "Not allowed.");
  const body = await readJson(request, 4096), who = "password:" + user.id;
  if (action === "start") {
    await askPassword(env, user, body.password);
    const secret = newSecret();
    await env.DB.prepare("UPDATE users SET totp_new = ? WHERE id = ?").bind(secret, user.id).run();
    return json({ secret, link: `otpauth://totp/${encodeURIComponent("SmartFox Den:" + user.email)}?secret=${secret}&issuer=${encodeURIComponent("SmartFox Den")}` });
  }
  if (action === "confirm") {
    await checkGuesses(env, who, 8);
    const { totp_new: secret } = await env.DB.prepare("SELECT totp_new FROM users WHERE id = ?").bind(user.id).first();
    const step = secret && await stepOf(secret, String(body.code ?? "").replace(/\s/g, ""), now());
    if (!step) {
      await noteGuess(env, who);
      throw new HttpError(403, "That code is not right. Check that your phone's clock is set automatically, and try the newest code.");
    }
    const letters = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    const codes = Array.from({ length: 8 }, () => [...crypto.getRandomValues(new Uint8Array(12))].map((b) => letters[b & 31]).join(""));
    const hashes = await Promise.all(codes.map((c) => sha256(user.id + c)));
    await env.DB.batch([
      env.DB.prepare("UPDATE users SET totp = totp_new, totp_new = '', totp_last = ?, recovery = ? WHERE id = ? AND totp_new = ?").bind(step, JSON.stringify(hashes), user.id, secret),
      env.DB.prepare("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?").bind(user.id, await sha256(sessionToken(request))),
    ]);
    return json({ codes: codes.map((c) => c.match(/.{4}/g).join("-")) });
  }
  if (action === "off") {
    if ((await getSettings(env)).require_totp === "1") throw new HttpError(403, "Everyone has to use two-step sign-in, so it cannot be turned off.");
    const row = await askPassword(env, user, body.password);
    if (row.totp && !(await secondStep(env, row, String(body.code ?? "")))) {
      await noteGuess(env, who);
      throw new HttpError(403, "That code is wrong or was already used. Wait for the next one.");
    }
    await env.DB.prepare(TOTP_OFF).bind(user.id).run();
    return json({ ok: true });
  }
  throw new HttpError(404, "Not found.");
}
const TOTP_OFF = "UPDATE users SET totp = '', totp_new = '', recovery = '[]' WHERE id = ?";

/** Someone opening their invite or reset link chooses a password. Each link works once. */
async function acceptInvite(request, env) {
  const who = "invite:" + caller(request);
  await checkGuesses(env, who, 20);
  const body = await readJson(request, 4096), password = newPassword(body.password);
  const row = await env.DB.prepare(`DELETE FROM invites WHERE token_hash = ? AND expires > ?
      AND user_id IN (SELECT id FROM users WHERE disabled = 0) RETURNING user_id`).bind(await sha256(String(body.token ?? "")), now()).first();
  if (!row) {
    await noteGuess(env, who);
    throw new HttpError(403, "This link has expired or was already used. Ask an administrator for a new one.");
  }
  await setPassword(env, row.user_id, password);
  // A reset link replaces the password only. The second step is still asked for.
  if ((await env.DB.prepare("SELECT totp FROM users WHERE id = ?").bind(row.user_id).first()).totp) return json({ sign_in: true });
  return startSession(request, env, row.user_id);
}

/** An administrator who forgot their password proves who they are with the SETUP_KEY secret. */
async function recover(request, env) {
  const who = "setup:" + caller(request);
  await checkGuesses(env, who, 8);
  await checkGuesses(env, "recover:all", 200);
  const body = await readJson(request, 4096);
  if ((env.SETUP_KEY ?? "").length < 12) throw new HttpError(503, "Set the SETUP_KEY secret in Cloudflare to at least 12 characters first. See the README.");
  if (!(await sameSecret(String(body.key ?? ""), env.SETUP_KEY))) {
    await Promise.all([noteGuess(env, who), noteGuess(env, "recover:all")]);
    throw new HttpError(403, "That setup key is wrong. You can replace it in Cloudflare, under the site's Variables and Secrets.");
  }
  const password = newPassword(body.password);
  const user = await env.DB.prepare("SELECT id, name FROM users WHERE email = ? AND role = 'admin' AND disabled = 0").bind(emailAddress(body.email)).first();
  if (!user) throw new HttpError(404, "No working administrator account uses that email.");
  await setPassword(env, user.id, password);
  await env.DB.prepare(TOTP_OFF).bind(user.id).run(); // the setup key is also the way back in after losing a phone
  console.warn(JSON.stringify({ message: "administrator password reset with the setup key", user: user.id }));
  return startSession(request, env, user.id);
}

/** Anyone else asks here, and an administrator sends them a link. The answer never says whether the account exists. */
async function forgot(request, env, ctx) {
  const who = "forgot:" + caller(request);
  await checkGuesses(env, who, 5);
  await noteGuess(env, who);
  const email = emailAddress((await readJson(request, 4096)).email);
  ctx.waitUntil(quietly((async () => {
    // Asking again within an hour does not send the administrators another message.
    const user = await env.DB.prepare(`UPDATE users SET reset_asked = ?1 WHERE email = ?2 AND disabled = 0 AND (reset_asked IS NULL OR reset_asked < ?1 - 3600)
        RETURNING name, email`).bind(now(), email).first();
    if (user) await quietly((async () => sendPush(env, await phonesFor(env, null, true), { title: "Someone forgot their password", body: `${user.name} (${user.email}) is asking for a reset link.`, tag: "password" }))(), "password push");
    if (user) await notify(await getSettings(env), "Warning", "Someone forgot their dashboard password", [["Name", user.name], ["Email", user.email], ["To do", "If it was really them, open Accounts and press Reset password"]]);
  })(), "password request"));
  return json({ ok: true });
}

/** Also signs the account out everywhere and cancels any open invite or reset link. */
async function setPassword(env, userId, password, keepSession = "") {
  await env.DB.batch([
    env.DB.prepare("UPDATE users SET password = ?, reset_asked = NULL WHERE id = ?").bind(await hashPassword(password), userId),
    env.DB.prepare("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?").bind(userId, keepSession),
    env.DB.prepare("DELETE FROM invites WHERE user_id = ?").bind(userId),
    // After a reset, phones stop getting notifications until someone signs in on them again.
    ...(keepSession ? [] : [env.DB.prepare("DELETE FROM push_subs WHERE user_id = ?").bind(userId)]),
  ]);
}

async function requirePerson(request, env) {
  const token = sessionToken(request);
  const user = token && await env.DB.prepare(`SELECT u.id, u.email, u.name, u.role, u.client, u.totp != '' AS two_step FROM sessions s JOIN users u ON u.id = s.user_id
      WHERE s.token_hash = ? AND s.expires > ? AND u.disabled = 0`).bind(await sha256(token), now()).first();
  if (!user) throw new HttpError(401, "Sign in first.");
  return user;
}

// What each kind of account may do. An account tied to one client never sees the others.
const may = {
  control: (user) => user.role !== "viewer",
  organise: (user) => user.role === "admin" || user.role === "tech" && !user.client, // codes, names, clients
  administer: (user) => user.role === "admin",
};
function need(user, what) {
  if (!may[what](user)) throw new HttpError(403, "Your account is not allowed to do that.");
}

async function changePassword(request, env, user) {
  const who = "password:" + user.id;
  await checkGuesses(env, who, 8);
  const body = await readJson(request, 4096), next = newPassword(body.next);
  const { password } = await env.DB.prepare("SELECT password FROM users WHERE id = ?").bind(user.id).first();
  if (!(await passwordMatches(String(body.current ?? "").slice(0, 200), password))) {
    await noteGuess(env, who);
    throw new HttpError(403, "Your current password is wrong.");
  }
  await setPassword(env, user.id, next, await sha256(sessionToken(request)));
  return json({ ok: true });
}

function accountFields(body) {
  const role = body.role, client = text(body.client, 80), name = text(body.name, 80);
  if (!["admin", "tech", "viewer"].includes(role)) throw new HttpError(400, "Choose what the account may do.");
  if (!name) throw new HttpError(400, "Give the account a name.");
  if (role === "admin" && client) throw new HttpError(400, "Administrators always see every client. Choose another role, or leave the client empty.");
  return { role, client, name };
}

async function makeLink(env, userId) {
  const token = secretToken();
  await env.DB.batch([
    env.DB.prepare("DELETE FROM invites WHERE user_id = ?").bind(userId),
    env.DB.prepare("INSERT INTO invites (token_hash, user_id, expires) VALUES (?, ?, ?)").bind(await sha256(token), userId, now() + 3 * DAY),
    env.DB.prepare("UPDATE users SET reset_asked = NULL WHERE id = ?").bind(userId),
  ]);
  return token;
}

async function usersRoute(request, env, me, id, action) {
  if (request.method === "GET" && !id) {
    const { results } = await env.DB.prepare(`SELECT id, email, name, role, client, disabled, last_login, reset_asked, totp != '' AS two_step, password != '' AS ready
        FROM users ORDER BY name COLLATE NOCASE`).all();
    return json({ now: now(), users: results });
  }
  if (request.method === "POST" && !id) {
    const body = await readJson(request), email = emailAddress(body.email), { role, client, name } = accountFields(body);
    const made = await env.DB.prepare("INSERT INTO users (id, email, name, role, client, created) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (email) DO NOTHING RETURNING id")
      .bind(crypto.randomUUID(), email, name, role, client, now()).first();
    if (!made) throw new HttpError(409, "There is already an account with that email.");
    return json({ token: await makeLink(env, made.id), name });
  }
  const user = id && await env.DB.prepare("SELECT id, name, disabled FROM users WHERE id = ?").bind(id).first();
  if (!user) throw new HttpError(404, "That account no longer exists.");
  if (request.method === "POST" && action === "link") {
    if (user.disabled) throw new HttpError(400, "Turn the account back on first.");
    return json({ token: await makeLink(env, id), name: user.name });
  }
  // Nobody can lock themselves out, so there is always at least one working administrator.
  if (id === me.id) throw new HttpError(400, "You cannot change your own role or remove yourself. Ask another administrator.");
  if (request.method === "POST" && action === "totp-off") { // someone lost their phone
    await env.DB.batch([env.DB.prepare(TOTP_OFF).bind(id), env.DB.prepare("DELETE FROM sessions WHERE user_id = ?").bind(id)]);
    return json({ ok: true });
  }
  if (request.method === "PATCH" && !action) {
    const body = await readJson(request), { role, client, name } = accountFields(body), off = body.disabled ? 1 : 0;
    await env.DB.batch([
      env.DB.prepare("UPDATE users SET role = ?, client = ?, name = ?, disabled = ? WHERE id = ?").bind(role, client, name, off, id),
      ...(off ? ["DELETE FROM sessions WHERE user_id = ?", "DELETE FROM invites WHERE user_id = ?"].map((sql) => env.DB.prepare(sql).bind(id)) : []),
    ]);
    return json({ ok: true });
  }
  if (request.method === "DELETE" && !action) {
    await env.DB.batch(["DELETE FROM sessions WHERE user_id = ?", "DELETE FROM invites WHERE user_id = ?", "DELETE FROM push_subs WHERE user_id = ?", "DELETE FROM users WHERE id = ?"]
      .map((sql) => env.DB.prepare(sql).bind(id)));
    return json({ ok: true });
  }
  throw new HttpError(405, "Not allowed.");
}

async function overview(env, user) {
  const t = now();
  const [settings, devices, recent, asking] = await Promise.all([
    getSettings(env),
    env.DB.prepare(`SELECT d.id, d.name, d.client, d.os, d.version, d.info, d.state, d.progress, d.created, d.last_seen,
        (SELECT MAX(finished) FROM jobs WHERE device_id = d.id AND status != 'failed') AS last_good,
        (SELECT json_object('status', status, 'reason', reason, 'finished', finished, 'skipped', skipped, 'alarm', alarm)
           FROM jobs WHERE device_id = d.id ORDER BY finished DESC, rowid DESC LIMIT 1) AS last_job,
        d.warned, (SELECT json_object('finished', finished, 'ok', ok, 'files', files, 'compared', compared, 'reason', reason)
           FROM restore_tests WHERE device_id = d.id ORDER BY finished DESC, rowid DESC LIMIT 1) AS last_test,
        (SELECT COUNT(*) FROM commands WHERE device_id = d.id AND status = 'pending' AND kind = 'run' AND created > ?1) AS waiting,
        (SELECT COUNT(*) FROM commands WHERE device_id = d.id AND kind = 'update' AND (status = 'pending' AND created > ?1 - 518400 OR status IN ('sent', 'done') AND created > ?1 + 85800)) AS updating
      FROM devices d WHERE ?2 = '' OR d.client = ?2 ORDER BY d.client COLLATE NOCASE, d.name COLLATE NOCASE`).bind(t - DAY, user.client).all(),
    env.DB.prepare(`SELECT device_id AS d, finished AS f, status AS s FROM jobs WHERE finished > ?1
      AND (?2 = '' OR device_id IN (SELECT id FROM devices WHERE client = ?2)) ORDER BY finished LIMIT 50000`).bind(t - 15 * DAY, user.client).all(),
    may.administer(user) ? env.DB.prepare("SELECT COUNT(*) AS n FROM users WHERE reset_asked IS NOT NULL AND disabled = 0").first() : { n: 0 },
  ]);
  return json({
    me: { two_step: Boolean(user.two_step), must_two_step: settings.require_totp === "1", name: user.name, email: user.email, role: user.role, client: user.client, control: may.control(user), organise: may.organise(user), administer: may.administer(user) },
    asking: asking.n, latest: settings.latest_version,
    now: t, overdue_hours: Number(settings.overdue_hours), recent: recent.results,
    devices: devices.results.map(({ warned, ...d }) => {
      const info = JSON.parse(d.info), last_test = d.last_test && JSON.parse(d.last_test);
      return { ...d, info, last_test, last_job: d.last_job && JSON.parse(d.last_job), early: earlyOf(info, last_test, warned) };
    }),
  });
}

async function deviceRoute(request, env, user, id, action, url) {
  const device = await env.DB.prepare("SELECT id FROM devices WHERE id = ?1 AND (?2 = '' OR client = ?2)").bind(id, user.client).first();
  if (!device) throw new HttpError(404, "That computer is no longer in the dashboard.");
  if (request.method === "GET" && !action) {
    const [jobs, commands] = await env.DB.batch([
      env.DB.prepare("SELECT finished, status, reason, copied, bytes, skipped, online_only, seconds, alarm FROM jobs WHERE device_id = ? ORDER BY finished DESC, rowid DESC LIMIT 30").bind(id),
      env.DB.prepare("SELECT id, kind, args, created, status, message, who FROM commands WHERE device_id = ? AND kind != 'browse' ORDER BY created DESC LIMIT 8").bind(id),
    ]);
    return json({ now: now(), jobs: jobs.results, commands: commands.results.map((c) => ({ ...c, args: JSON.parse(c.args) })) });
  }
  if (request.method === "DELETE" && !action) {
    need(user, "administer");
    await env.DB.batch(["DELETE FROM jobs WHERE device_id = ?", "DELETE FROM commands WHERE device_id = ?", "DELETE FROM restore_tests WHERE device_id = ?", "DELETE FROM devices WHERE id = ?"]
      .map((sql) => env.DB.prepare(sql).bind(id)));
    return json({ ok: true });
  }
  if (request.method === "PATCH" && !action) {
    need(user, "organise");
    const body = await readJson(request), name = text(body.name, 80), client = text(body.client, 80);
    if (!name || !client) throw new HttpError(400, "Give the computer a name and a client.");
    await env.DB.prepare("UPDATE devices SET name = ?, client = ? WHERE id = ?").bind(name, client, id).run();
    return json({ ok: true });
  }
  if (request.method === "GET" && action === "browse") {
    need(user, "control");
    const asked = await env.DB.prepare("SELECT status, message, data FROM commands WHERE id = ? AND device_id = ? AND kind = 'browse'").bind(text(url.searchParams.get("id"), 40), id).first();
    if (!asked) throw new HttpError(404, "That list has expired. Open the folder again.");
    return json({ status: asked.status, message: asked.message, data: asked.data ? JSON.parse(asked.data) : null });
  }
  if (request.method === "POST" && action === "command") {
    need(user, "control");
    const body = await readJson(request), made = crypto.randomUUID();
    let args = {};
    if (!KINDS.includes(body.kind)) throw new HttpError(400, "Unknown command.");
    if (body.kind === "browse" || body.kind === "restore") {
      const { path = "", when = "" } = body;
      if (typeof path !== "string" || path.length > 1000 || /[\u0000-\u001f]/.test(path) || path.split(/[\\/]/).includes("..") || body.kind === "restore" && !path) throw new HttpError(400, "Choose a folder or file.");
      if (when !== "" && !POINT.test(when)) throw new HttpError(400, "Choose one of the listed backups.");
      args = { path, when };
    }
    if (body.kind === "schedule") {
      if (body.time !== "off" && !/^([01]\d|2[0-3]):[0-5]\d$/.test(body.time)) throw new HttpError(400, "Give the time as HH:MM.");
      args = { time: body.time };
    }
    if (body.kind === "keep_days") {
      const days = Number(body.days);
      if (!Number.isInteger(days) || days !== 0 && days < 7 || days > 3650) throw new HttpError(400, "Keep old versions for at least 7 days, or 0 for ever.");
      args = { days };
    }
    if (body.kind === "update" || body.kind === "clear_alarm") need(user, "organise");
    if (body.kind === "update") {
      const { latest_version: latest } = await getSettings(env);
      if (!latest || body.version !== latest) throw new HttpError(400, "Only the newest version can be installed. Refresh the page and try again.");
      args = { version: latest };
    }
    await env.DB.batch([
      env.DB.prepare("DELETE FROM commands WHERE device_id = ? AND kind = ? AND status = 'pending'").bind(id, body.kind),
      env.DB.prepare("INSERT INTO commands (id, device_id, kind, args, created, who) VALUES (?, ?, ?, ?, ?, ?)")
        .bind(made, id, body.kind, JSON.stringify(args), now(), user.name),
    ]);
    return json({ ok: true, id: made });
  }
  throw new HttpError(405, "Not allowed.");
}

async function codesRoute(request, env, id) {
  if (request.method === "GET") {
    const { results } = await env.DB.prepare("SELECT id, client, expires, uses FROM codes WHERE expires > ? ORDER BY created DESC").bind(now()).all();
    return json({ now: now(), codes: results });
  }
  if (request.method === "DELETE" && id) {
    await env.DB.prepare("DELETE FROM codes WHERE id = ?").bind(id).run();
    return json({ ok: true });
  }
  if (request.method === "POST") {
    const client = text((await readJson(request)).client, 80);
    if (!client) throw new HttpError(400, "Say which client these computers belong to.");
    const letters = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"; // 32 letters, none easily confused
    const raw = [...crypto.getRandomValues(new Uint8Array(16))].map((b) => letters[b & 31]).join("");
    await env.DB.prepare("INSERT INTO codes (id, code_hash, client, created, expires) VALUES (?, ?, ?, ?, ?)")
      .bind(crypto.randomUUID(), await sha256(raw), client, now(), now() + 7 * DAY).run();
    return json({ code: raw.match(/.{4}/g).join("-"), client });
  }
  throw new HttpError(405, "Not allowed.");
}

async function settingsRoute(request, env, user) {
  if (request.method === "GET") {
    const s = await getSettings(env);
    return json({ overdue_hours: Number(s.overdue_hours), alert_failed: s.alert_failed === "1", alert_overdue: s.alert_overdue === "1", alert_early: s.alert_early === "1",
      require_totp: s.require_totp === "1", webhook_host: s.webhook ? new URL(s.webhook).hostname : "" }); // never send the link itself back
  }
  if (request.method !== "PUT") throw new HttpError(405, "Not allowed.");
  const body = await readJson(request), hours = Number(body.overdue_hours);
  if (!Number.isInteger(hours) || hours < 6 || hours > 24 * 60) throw new HttpError(400, "Choose between 6 hours and 60 days.");
  const values = { overdue_hours: String(hours), alert_failed: body.alert_failed ? "1" : "0", alert_overdue: body.alert_overdue ? "1" : "0" };
  if (typeof body.alert_early === "boolean") values.alert_early = body.alert_early ? "1" : "0";
  if (typeof body.require_totp === "boolean") {
    if (body.require_totp && !user.two_step) throw new HttpError(400, "Turn on two-step sign-in for yourself first, under your name.");
    values.require_totp = body.require_totp ? "1" : "0";
  }
  if (typeof body.webhook === "string") {
    const link = body.webhook.trim();
    if (link && !(URL.canParse(link) && new URL(link).protocol === "https:")) throw new HttpError(400, "The chat link should start with https://");
    values.webhook = link;
  }
  if (body.test) {
    try {
      await notify({ ...(await getSettings(env)), ...values }, "Good", "SmartFox Den dashboard: test alert", [["Result", "Alerts are working."]]);
    } catch (error) { throw new HttpError(502, "The test was not delivered: " + error.message); }
  }
  await saveSettings(env, values);
  return json({ ok: true });
}

// ---------------------------------------------------------------- tickets by email

const saveSettings = (env, values) => env.DB.batch(Object.entries(values).map(([k, v]) =>
  env.DB.prepare("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value").bind(k, v)));

async function mailFrom(env, saved) {
  return { ...saved.mail, secret: saved.mail.sealed ? await unseal(env, saved.mail.sealed) : "" };
}
const ticketSettings = (settings) => { const t = JSON.parse(settings.tickets || "{}"); return t.mail ? t : null; };

async function ticketsRoute(request, env, url) {
  const saved = ticketSettings(await getSettings(env));
  if (request.method === "GET") {
    if (!saved) return json({ on: false });
    const { sealed, ...mail } = saved.mail; // never send the password back
    return json({ on: saved.on, to: saved.to, mail, has_secret: Boolean(sealed), last: saved.last ?? null, error: saved.error ?? "", now: now() });
  }
  if (request.method !== "PUT") throw new HttpError(405, "Not allowed.");
  const body = await readJson(request, 8192), given = body.mail ?? {}, secret = typeof given.secret === "string" ? given.secret.slice(0, 500) : "";
  const mail = { kind: given.kind === "microsoft" ? "microsoft" : "smtp", from: text(given.from, 200) }, to = text(body.to, 200);
  if (!ADDRESS.test(to)) throw new HttpError(400, "Check the address that tickets go to.");
  if (!ADDRESS.test(mail.from)) throw new HttpError(400, "Check the address that tickets come from.");
  if (mail.kind === "microsoft") {
    Object.assign(mail, { tenant: text(given.tenant, 100), app: text(given.app, 100) });
    if (!/^[A-Za-z0-9.-]{3,100}$/.test(mail.tenant) || !/^[0-9a-fA-F-]{36}$/.test(mail.app)) throw new HttpError(400, "Copy the tenant ID and application ID from the app's overview page in Microsoft Entra.");
  } else {
    Object.assign(mail, { server: text(given.server, 200).toLowerCase(), port: Number(given.port), user: text(given.user, 200) });
    if (!/^[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}$/.test(mail.server)) throw new HttpError(400, "Check the mail server's name, for example smtp.gmail.com.");
    if (![465, 587, 2525].includes(mail.port)) throw new HttpError(400, "Use port 587 or 465.");
  }
  // A saved password only ever goes back to the place it was entered for.
  const place = (m) => JSON.stringify([m.kind, m.tenant, m.app, m.server, m.user]);
  if (secret) mail.sealed = await seal(env, secret);
  else if (saved?.mail.sealed && place(saved.mail) === place(mail)) mail.sealed = saved.mail.sealed;
  else throw new HttpError(400, mail.kind === "microsoft" ? "Enter the client secret." : "Enter the password.");
  const next = { on: Boolean(body.on), to, mail, site: url.origin, last: saved?.last, error: "" };
  if (body.test) {
    try {
      await sendMail(env, await mailFrom(env, next), { to, subject: "Test from SmartFox Den", body: "This is a test ticket from the SmartFox Den backup dashboard. Nothing is wrong, so you can close it.\n\n" + url.origin });
    } catch (error) { throw new HttpError(502, "The test was not sent: " + String(error?.message ?? error).slice(0, 300)); }
  }
  await saveSettings(env, { tickets: JSON.stringify(next) });
  return json({ ok: true });
}

const PROBLEMS = {
  alarm: { title: "Possible ransomware", todo: "Disconnect the PC from the network and check it before doing anything else. Older versions of its files are being kept, so the good copies are safe." },
  failed: { title: "Backup failed", todo: "Check that the backup drive or network share is connected and has room, then press Back up now in the dashboard." },
  overdue: { title: "Backup overdue", todo: "Check that the PC is switched on and online, and that SmartFox Den is installed and running." },
};

// Things that go wrong before a backup does.
Object.assign(PROBLEMS, {
  untested: { title: "Restore test failed", todo: "Press Back up now, so damaged copies are made again, and then Test a restore. If it fails again, replace the backup drive." },
  drive: { title: "A drive may be failing", todo: "Check that the newest backup is good, then replace the drive soon." },
  full: { title: "Backup drive nearly full", todo: "Make room on it, keep old versions for fewer days, or move to a bigger drive. Backups stop when it is full." },
});
const gigabytes = (n) => (n / 1024 ** 3).toFixed(n < 10 * 1024 ** 3 ? 1 : 0) + " GB";

/** `before` lists what was already wrong, so a drive that hovers around the limit is mentioned once. */
function earlyOf(info, test, before = "") {
  const found = [], known = before.split(" "), limit = Math.min(info.size * 0.1, 50 * 1024 ** 3);
  if (test && !test.ok) found.push({ kind: "untested", why: test.reason || "Not given" });
  if (info.disks?.length) found.push({ kind: "drive", why: info.disks.map((d) => `${d.name}: ${d.why}`).join(". ") });
  if (info.size && info.free != null && info.free < limit * (known.includes("full") ? 1.5 : 1)) found.push({ kind: "full", why: `${gigabytes(info.free)} of ${gigabytes(info.size)} is free` });
  return found;
}

/** Chat and phones hear about each early warning once. Tickets keep their own list. */
async function warnEarly(env, settings, t) {
  if (settings.alert_early !== "1") return;
  const phones = await phonesFor(env, null);
  if (!settings.webhook && !phones.length) return;
  const { results } = await env.DB.prepare(`SELECT d.id, d.name, d.client, d.info, d.warned, (SELECT json_object('ok', ok, 'reason', reason)
      FROM restore_tests WHERE device_id = d.id ORDER BY finished DESC, rowid DESC LIMIT 1) AS test FROM devices d ORDER BY d.client, d.name`).all();
  let told = 0;
  for (const d of results) {
    const active = earlyOf(JSON.parse(d.info), d.test && JSON.parse(d.test), d.warned), before = d.warned.split(" ").filter(Boolean);
    const open = before.filter((k) => active.some((p) => p.kind === k));
    for (const { kind, why } of active) {
      if (open.includes(kind) || told >= 8) continue; // the rest follow in 15 minutes
      let reached = 0;
      await quietly((async () => { reached += await sendPush(env, phones.filter((p) => !p.client || p.client === d.client), { title: `${PROBLEMS[kind].title}: ${d.name}`, body: `${d.client}. ${why.slice(0, 220)}`, tag: kind + "-" + d.id, pc: d.id }); })(), "early warning push");
      if (settings.webhook) await quietly((async () => { await notify(settings, "Warning", `${PROBLEMS[kind].title}: ${d.name}`, [["Client", d.client], ["Computer", d.name], ["What", why], ["To do", PROBLEMS[kind].todo]]); reached++; })(), "early warning chat");
      if (reached) { open.push(kind); told++; }
    }
    if (open.join(" ") !== before.join(" ")) await env.DB.prepare("UPDATE devices SET warned = ? WHERE id = ?").bind(open.join(" "), d.id).run();
  }
}

/** What is wrong with a computer now. Failed already covers overdue, so one fault makes one ticket. */
function problemsOf(d, settings, t) {
  const found = [];
  if (d.hold) found.push("alarm");
  if (d.status === "failed") found.push("failed");
  else if ((d.last_good ?? d.created) < t - Number(settings.overdue_hours) * HOUR) found.push("overdue");
  return [...found, ...d.early.map((e) => e.kind)];
}

/** One ticket for each problem, and no more about it until it is over. Runs every 15 minutes, so a failed send is tried again. */
async function openTickets(env, settings, t) {
  const saved = ticketSettings(settings);
  if (!saved?.on) return;
  const { results } = await env.DB.prepare(`SELECT d.id, d.name, d.client, d.created, d.last_seen, d.version, d.tickets, d.info, json_extract(d.info, '$.hold.why') AS hold, json_extract(d.info, '$.dest') AS dest,
      (SELECT MAX(finished) FROM jobs WHERE device_id = d.id AND status != 'failed') AS last_good, j.status, j.reason, j.finished,
      (SELECT json_object('ok', ok, 'reason', reason) FROM restore_tests WHERE device_id = d.id ORDER BY finished DESC, rowid DESC LIMIT 1) AS test
    FROM devices d LEFT JOIN jobs j ON j.rowid = (SELECT rowid FROM jobs WHERE device_id = d.id ORDER BY finished DESC, rowid DESC LIMIT 1) ORDER BY d.client, d.name`).all();
  let mail = null, sent = 0, error = "";
  const ago = (time) => { const h = Math.floor((t - time) / HOUR); return h < 1 ? "less than an hour ago" : h < 48 ? `${h} hour${h === 1 ? "" : "s"} ago` : `${Math.floor(h / 24)} days ago`; };
  for (const d of results) {
    d.early = earlyOf(JSON.parse(d.info), d.test && JSON.parse(d.test), d.tickets);
    const active = problemsOf(d, settings, t), before = d.tickets.split(" ").filter(Boolean), open = before.filter((p) => active.includes(p));
    for (const kind of active) {
      if (open.includes(kind) || error || sent >= 8) continue; // the rest follow in 15 minutes
      const why = d.early.find((e) => e.kind === kind)?.why ?? (kind === "alarm" ? d.hold : kind === "failed" ? d.reason || "Not given" : d.last_good ? `No good backup for more than ${settings.overdue_hours} hours` : "It has never finished a backup");
      try {
        mail ??= await mailFrom(env, saved);
        await sendMail(env, mail, { to: saved.to, subject: `${PROBLEMS[kind].title}: ${d.name} (${d.client})`, body: [
          `${PROBLEMS[kind].title} on ${d.name}.`, "", `Client: ${d.client}`, `Computer: ${d.name}`, `Problem: ${why}`,
          `Last good backup: ${d.last_good ? ago(d.last_good) : "none yet"}`, `Last seen: ${ago(d.last_seen)}`, `Backs up to: ${d.dest || "not set up yet"}`, "",
          `What to do: ${PROBLEMS[kind].todo}`, "", `Open it in the dashboard: ${saved.site}/#pc=${d.id}`, "", "Sent by SmartFox Den. You get one ticket for each problem, and no reminders while it lasts.",
        ].join("\n") });
        open.push(kind); sent++;
      } catch (e) { error = String(e?.message ?? e).slice(0, 300); }
    }
    // Saved after each computer, so a crash cannot send the same ticket again for the others.
    if (open.join(" ") !== before.join(" ")) await env.DB.prepare("UPDATE devices SET tickets = ? WHERE id = ?").bind(open.join(" "), d.id).run();
  }
  if (error) console.error(JSON.stringify({ message: "ticket not sent", error }));
  if (sent || error !== (saved.error ?? "")) {
    // Only these two, in case an administrator is saving new settings at this moment.
    await env.DB.prepare("UPDATE settings SET value = json_set(value, '$.error', ?, '$.last', ?) WHERE key = 'tickets'").bind(error, sent ? t : saved.last ?? null).run();
  }
}

// ---------------------------------------------------------------- monthly reports

/** One client's month. The browser says when the month begins and ends, so days match the reader's clock. */
async function report(url, env, user) {
  const client = text(url.searchParams.get("client"), 80), from = count(url.searchParams.get("from")), to = count(url.searchParams.get("to"));
  if (!client || user.client && user.client !== client) throw new HttpError(404, "There is no such client.");
  if (to <= from || to - from > 32 * DAY) throw new HttpError(400, "Choose one month.");
  const [devices, jobs, tests] = await env.DB.batch([
    env.DB.prepare(`SELECT d.id, d.name, d.os, d.created, json_extract(d.info, '$.dest') AS dest, json_extract(d.info, '$.keep_days') AS keep_days,
        (SELECT MAX(finished) FROM jobs WHERE device_id = d.id AND status != 'failed' AND finished < ?2) AS last_good
      FROM devices d WHERE d.client = ?1 AND d.created < ?2 ORDER BY d.name COLLATE NOCASE`).bind(client, to),
    env.DB.prepare(`SELECT j.device_id AS d, j.finished AS f, j.status AS s, j.copied AS n, j.bytes AS b, j.alarm != '' AS a FROM jobs j JOIN devices d ON d.id = j.device_id
      WHERE d.client = ?1 AND j.finished >= ?2 AND j.finished < ?3 ORDER BY j.finished LIMIT 50000`).bind(client, from, to),
    env.DB.prepare(`SELECT r.device_id AS d, r.finished AS f, r.ok, r.files AS n, r.compared AS c FROM restore_tests r JOIN devices d ON d.id = r.device_id
      WHERE d.client = ?1 AND r.finished >= ?2 AND r.finished < ?3 ORDER BY r.finished LIMIT 5000`).bind(client, from, to),
  ]);
  if (!devices.results.length) throw new HttpError(404, "This client had no computers connected that month.");
  return json({ now: now(), client, devices: devices.results, jobs: jobs.results, tests: tests.results });
}

// ---------------------------------------------------------------- every 15 minutes

/** GitHub answers with a redirect to the newest release, which names its version. */
async function findNewestVersion(env) {
  const response = await fetch(RELEASES, { redirect: "manual", headers: { "User-Agent": "SmartFox-Den-dashboard" }, signal: AbortSignal.timeout(10_000) });
  await response.body?.cancel();
  const version = /\/releases\/tag\/v([\d.]+)$/.exec(response.headers.get("Location") ?? "")?.[1] ?? "";
  if (VERSION.test(version)) {
    await env.DB.prepare("INSERT INTO settings (key, value) VALUES ('latest_version', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value").bind(version).run();
  }
}

async function housekeeping(env) {
  const t = now(), settings = await getSettings(env);
  await quietly(findNewestVersion(env), "looking for a new version");
  await quietly(openTickets(env, settings, t), "opening tickets");
  await quietly(warnEarly(env, settings, t), "early warnings");
  await env.DB.batch([
    env.DB.prepare("DELETE FROM sessions WHERE expires < ?").bind(t),
    env.DB.prepare("DELETE FROM invites WHERE expires < ?").bind(t),
    env.DB.prepare("DELETE FROM attempts WHERE at < ?").bind(t - HOUR),
    env.DB.prepare("DELETE FROM codes WHERE expires < ?").bind(t),
    env.DB.prepare("DELETE FROM jobs WHERE finished < ?").bind(t - 400 * DAY),
    env.DB.prepare("UPDATE commands SET status = 'expired' WHERE status = 'pending' AND created < CASE kind WHEN 'stop' THEN ? WHEN 'update' THEN ? ELSE ? END").bind(t - 10 * MIN, t - 7 * DAY, t - DAY),
    env.DB.prepare("DELETE FROM commands WHERE created < ? OR kind = 'browse' AND created < ?").bind(t - 90 * DAY, t - HOUR), // file names go within the hour
    env.DB.prepare("DELETE FROM restore_tests WHERE finished < ?").bind(t - 400 * DAY),
  ]);
  const phones = settings.alert_overdue === "1" ? await phonesFor(env, null) : [];
  if (settings.alert_overdue !== "1" || !settings.webhook && !phones.length) return;
  const { results } = await env.DB.prepare(`SELECT id, name, client, good FROM (SELECT d.id, d.name, d.client, d.created, d.overdue_alerted,
      (SELECT MAX(finished) FROM jobs WHERE device_id = d.id AND status != 'failed') AS good FROM devices d)
      WHERE overdue_alerted = 0 AND COALESCE(good, created) < ? ORDER BY client, name LIMIT 100`)
    .bind(t - Number(settings.overdue_hours) * HOUR).all();
  if (!results.length) return;
  // Each phone hears only about the clients its owner may see.
  let reached = 0;
  for (const client of new Set(phones.map((p) => p.client))) {
    const theirs = results.filter((d) => !client || d.client === client);
    if (theirs.length) reached += await sendPush(env, phones.filter((p) => p.client === client), {
      title: theirs.length === 1 ? `Overdue: ${theirs[0].name}` : `${theirs.length} computers are overdue`,
      body: theirs.length === 1 ? `${theirs[0].client}. No good backup in ${settings.overdue_hours} hours.` : theirs.slice(0, 6).map((d) => d.name).join(", ") + (theirs.length > 6 ? " and more" : ""),
      tag: "overdue", pc: theirs.length === 1 ? theirs[0].id : undefined });
  }
  const facts = results.slice(0, 20).map((d) => [`${d.client} / ${d.name}`, d.good ? `last good backup ${Math.floor((t - d.good) / HOUR)} hours ago` : "never backed up"]);
  if (results.length > 20) facts.push(["And", `${results.length - 20} more`]);
  try {
    await notify(settings, "Warning", `${results.length} computer${results.length === 1 ? " is" : "s are"} overdue for a backup`, facts);
  } catch (error) {
    if (!reached) throw error; // nobody heard, so try again in 15 minutes
    console.error(JSON.stringify({ message: "overdue chat alert failed", error: String(error?.message ?? error) }));
  }
  // Marked only after someone was told, so a failed delivery is tried again.
  await env.DB.batch(results.map((d) => env.DB.prepare("UPDATE devices SET overdue_alerted = 1 WHERE id = ?").bind(d.id)));
}

async function route(request, env, ctx) {
  const url = new URL(request.url), [, , area, id, action] = url.pathname.split("/");
  const is = (method, path) => request.method === method && url.pathname === path;
  if (is("POST", "/api/enroll")) return enroll(request, env);
  if (is("POST", "/api/sync")) return sync(request, env, ctx);

  // Everything below is for people in a browser.
  if (request.method !== "GET" && request.headers.get("Origin") !== url.origin) throw new HttpError(403, "Wrong origin.");
  if (is("GET", "/api/start")) return json({ setup: await needsSetup(env) });
  if (is("POST", "/api/setup")) return setup(request, env);
  if (is("POST", "/api/recover")) return recover(request, env);
  if (is("POST", "/api/forgot")) return forgot(request, env, ctx);
  if (is("POST", "/api/login")) return login(request, env);
  if (is("POST", "/api/invite")) return acceptInvite(request, env);
  const user = await requirePerson(request, env);
  if (area === "totp") return totpRoute(request, env, user, id);
  if (is("POST", "/api/logout")) {
    await env.DB.prepare("DELETE FROM sessions WHERE token_hash = ?").bind(await sha256(sessionToken(request))).run();
    return json({ ok: true }, 200, { "Set-Cookie": cookie(request, "", 0) });
  }
  if (!user.two_step && (await getSettings(env)).require_totp === "1") throw new HttpError(403, "Set up two-step sign-in to carry on.", { need_two_step: true, name: user.name });
  if (is("GET", "/api/report")) return report(url, env, user);
  if (is("GET", "/api/overview")) return overview(env, user);
  if (area === "devices" && id) return deviceRoute(request, env, user, id, action, url);
  if (area === "push") return pushRoute(request, env, user, id);
  if (is("POST", "/api/password")) return changePassword(request, env, user);
  if (area === "codes") { need(user, "organise"); return codesRoute(request, env, id); }
  if (url.pathname === "/api/settings") { need(user, "administer"); return settingsRoute(request, env, user); }
  if (url.pathname === "/api/tickets") { need(user, "administer"); return ticketsRoute(request, env, url); }
  if (area === "users") { need(user, "administer"); return usersRoute(request, env, user, id, action); }
  throw new HttpError(404, "Not found.");
}

export default {
  async fetch(request, env, ctx) {
    try {
      return await route(request, env, ctx);
    } catch (error) {
      if (error instanceof HttpError) return json({ error: error.message, ...error.extra }, error.status);
      console.error(JSON.stringify({ message: "request failed", path: new URL(request.url).pathname, error: String(error?.stack ?? error) }));
      return json({ error: "Something went wrong on the server." }, 500);
    }
  },
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(quietly(housekeeping(env), "housekeeping"));
  },
};
