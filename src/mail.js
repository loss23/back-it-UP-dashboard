// Sends plain-text email, through Microsoft 365 (as an app, without anyone's password) or any mail server with TLS.
import { connect } from "cloudflare:sockets";

const utf8 = (s) => new TextEncoder().encode(s);
const toBase64 = (bytes) => { let s = ""; for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b); return btoa(s); };
const fromBase64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
export const ADDRESS = /^[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$/;

// ---------------------------------------------------------------- the saved password

/** Locked with the SETUP_KEY secret, so a copy of the database alone does not give it away. */
async function lock(env) {
  if ((env.SETUP_KEY ?? "").length < 12) throw new Error("the SETUP_KEY secret is missing");
  const key = await crypto.subtle.importKey("raw", utf8(env.SETUP_KEY), "HKDF", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt: utf8("SmartFox Den"), info: utf8("mail password") }, key, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
}
export async function seal(env, text) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  return toBase64(iv) + "." + toBase64(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, await lock(env), utf8(text)));
}
export async function unseal(env, sealed) {
  const [iv, body] = sealed.split(".");
  try { return new TextDecoder().decode(await crypto.subtle.decrypt({ name: "AES-GCM", iv: fromBase64(iv) }, await lock(env), fromBase64(body))); }
  catch { throw new Error("the saved password can no longer be read, because SETUP_KEY was changed. Type it in again"); }
}

// ---------------------------------------------------------------- Microsoft 365

async function sendMicrosoft(env, mail, { to, subject, body }) {
  // The two addresses can only be changed by whoever deploys the site, for tests.
  const login = env.MICROSOFT_LOGIN ?? "https://login.microsoftonline.com", graph = env.MICROSOFT_GRAPH ?? "https://graph.microsoft.com";
  const signal = AbortSignal.timeout(20_000);
  const signIn = await fetch(`${login}/${mail.tenant}/oauth2/v2.0/token`, {
    method: "POST", redirect: "manual", signal,
    body: new URLSearchParams({ client_id: mail.app, client_secret: mail.secret, scope: "https://graph.microsoft.com/.default", grant_type: "client_credentials" }),
  });
  const answer = await signIn.json().catch(() => ({}));
  if (!answer.access_token) throw new Error("Microsoft refused the sign-in: " + String(answer.error_description ?? answer.error ?? signIn.status).split(/[\r\n]/)[0].slice(0, 200));
  const sent = await fetch(`${graph}/v1.0/users/${encodeURIComponent(mail.from)}/sendMail`, {
    method: "POST", redirect: "manual", signal, headers: { Authorization: "Bearer " + answer.access_token, "Content-Type": "application/json" },
    body: JSON.stringify({ message: { subject, body: { contentType: "Text", content: body }, toRecipients: [{ emailAddress: { address: to } }] }, saveToSentItems: false }),
  });
  if (sent.status !== 202) {
    const problem = await sent.json().catch(() => ({}));
    throw new Error("Microsoft did not send it: " + String(problem.error?.message ?? sent.status).slice(0, 200));
  }
  await sent.body?.cancel();
}

// ---------------------------------------------------------------- any other mail server

const word = (text) => /^[\x20-\x7e]*$/.test(text) ? text : "=?UTF-8?B?" + toBase64(utf8(text)) + "?=";

export function message({ from, to, subject, body }) {
  const lines = ["From: SmartFox Den <" + from + ">", "To: " + to, "Subject: " + word(subject.slice(0, 150)), "Date: " + new Date().toUTCString().replace("GMT", "+0000"),
    `Message-ID: <${crypto.randomUUID()}@${from.split("@")[1]}>`, "MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "Content-Transfer-Encoding: base64", "",
    ...(toBase64(utf8(body.replace(/\r?\n/g, "\r\n"))).match(/.{1,76}/g) ?? [])];
  return lines.join("\r\n") + "\r\n"; // base64 lines never begin with a dot, so nothing needs escaping
}

async function sendSmtp(mail, letter) {
  const direct = mail.port === 465;
  let socket = connect({ hostname: mail.server, port: mail.port }, { secureTransport: direct ? "on" : "starttls", allowHalfOpen: false });
  let reader, writer, kept = "";
  const take = () => { reader = socket.readable.getReader(); writer = socket.writable.getWriter(); kept = ""; };
  const decoder = new TextDecoder();
  const hear = async (wanted, what) => {
    for (;;) {
      const done = /^(?:\d{3}-.*\r?\n)*(\d{3})(?: .*)?\r?\n/.exec(kept);
      if (done) {
        const reply = done[0];
        kept = kept.slice(reply.length);
        if (done[1][0] !== wanted) throw new Error(`the mail server refused ${what}: ${reply.trim().split(/\r?\n/).pop().slice(0, 200)}`);
        return reply;
      }
      const { value, done: ended } = await reader.read();
      if (ended || kept.length > 20_000) throw new Error("the mail server hung up");
      kept += decoder.decode(value, { stream: true });
    }
  };
  const say = async (line, wanted, what) => { await writer.write(utf8(line + "\r\n")); return hear(wanted, what); };
  const talk = async () => {
    await socket.opened.catch(() => { throw new Error(`cannot reach ${mail.server} on port ${mail.port}. Check the name and the port`); });
    take();
    await hear("2", "the connection");
    let offers = await say("EHLO smartfox-den", "2", "the greeting");
    if (!direct) {
      // The password is only ever sent after this has worked.
      if (!/STARTTLS/i.test(offers)) throw new Error("the mail server offers no encryption, so nothing was sent");
      await say("STARTTLS", "2", "encryption");
      if (kept) throw new Error("the mail server sent something unexpected before encryption");
      reader.releaseLock(); writer.releaseLock();
      socket = socket.startTls();
      take();
      offers = await say("EHLO smartfox-den", "2", "the greeting");
    }
    if (mail.user) {
      if (/AUTH[ =].*PLAIN/i.test(offers)) await say("AUTH PLAIN " + toBase64(utf8(`\0${mail.user}\0${mail.secret}`)), "2", "the sign-in");
      else {
        await say("AUTH LOGIN", "3", "the sign-in");
        await say(toBase64(utf8(mail.user)), "3", "the sign-in");
        await say(toBase64(utf8(mail.secret)), "2", "the sign-in");
      }
    }
    await say(`MAIL FROM:<${mail.from}>`, "2", "the sender");
    await say(`RCPT TO:<${letter.to}>`, "2", "the address " + letter.to);
    await say("DATA", "3", "the message");
    await say(message({ ...letter, from: mail.from }) + ".", "2", "the message");
    await writer.write(utf8("QUIT\r\n")).catch(() => {});
  };
  let timer;
  try {
    await Promise.race([talk(), new Promise((_, no) => { timer = setTimeout(() => no(new Error("the mail server took too long")), 25_000); })]);
  } finally {
    clearTimeout(timer);
    await socket.close().catch(() => {});
  }
}

/** mail: { kind, from, secret, and tenant + app or server + port + user }. letter: { to, subject, body }. */
export async function sendMail(env, mail, letter) {
  if (!ADDRESS.test(mail.from) || !ADDRESS.test(letter.to)) throw new Error("the email address is not valid");
  const clean = { ...letter, subject: letter.subject.replace(/[\u0000-\u001f\u007f]/g, " ") };
  return mail.kind === "microsoft" ? sendMicrosoft(env, mail, clean) : sendSmtp(mail, clean);
}
