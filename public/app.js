"use strict";
const $ = (id) => document.getElementById(id);
const HOUR = 3600, DAY = 86400;
let data = null, filter = "all", openId = null, timer = null;

/** Needs a second press, because it touches every computer. */
let allArmed = "";
function updateAll(list) {
  const button = el("button", { onclick: async () => {
    if (allArmed !== data.latest) { allArmed = data.latest; draw(); setTimeout(() => { allArmed = ""; if (data) draw(); }, 8000); return; }
    allArmed = ""; button.disabled = true;
    const done = await Promise.allSettled(list.map((d) => api(`devices/${d.id}/command`, "POST", { kind: "update", version: data.latest })));
    const bad = done.find((r) => r.status === "rejected");
    await refresh();
    if (bad) $("stale").textContent = bad.reason.message;
  } }, allArmed === data.latest ? `Press again to update ${plural(list.length, "computer")}` : "Update all");
  return button;
}

/** Build an element. Text is always set as text, never as HTML, because it comes from other computers. */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== ""));
  return node;
}

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch("/api/" + path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) });
  } catch { throw new Error("Cannot reach the dashboard server. Check your connection."); }
  const answer = await response.json().catch(() => ({}));
  if (response.status === 401) await showLogin();
  if (answer.need_two_step) twoStep("start", true);
  if (!response.ok) throw new Error(answer.error || "Something went wrong.");
  return answer;
}

const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
function ago(time, now) {
  const s = Math.max(0, now - time);
  if (s < 90) return "just now";
  if (s < HOUR) return plural(Math.round(s / 60), "minute") + " ago";
  if (s < 36 * HOUR) return plural(Math.round(s / HOUR), "hour") + " ago";
  return plural(Math.round(s / DAY), "day") + " ago";
}
function size(bytes) {
  for (const unit of ["B", "KB", "MB", "GB"]) { if (bytes < 1024) return `${bytes.toFixed(unit === "B" ? 0 : 1)} ${unit}`; bytes /= 1024; }
  return bytes.toFixed(2) + " TB";
}
const when = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

/** One plain answer to "is this computer all right?" */
function health(d) {
  const { now, overdue_hours } = data, online = now - d.last_seen < 200;
  // Says something until a person has looked, whatever happened since.
  if (d.info.hold) return { key: "alarm", text: "Possible ransomware", note: d.info.hold.why, online };
  if (d.state === "running" && online) return { key: "running", text: `${{ test: "Testing a restore", restore: "Restoring files" }[d.info.doing] ?? "Backing up"}, ${d.progress}%`, online };
  if (d.last_job?.status === "failed") return { key: "failed", text: "Last backup failed", note: d.last_job.reason, online };
  if (now - (d.last_good ?? d.created) > overdue_hours * HOUR) return { key: "overdue", text: "Overdue", online };
  if (d.early.length) return { key: "early", text: early[d.early[0].kind], note: d.early[0].why, online };
  if (!d.last_good) return { key: "new", text: "Waiting for first backup", online };
  return { key: "ok", text: "Protected", note: d.last_job.skipped ? plural(d.last_job.skipped, "file") + " skipped" : "", online };
}
const early = { untested: "Restore test failed", drive: "A drive may be failing", full: "Backup drive nearly full" };
const older = (a, b) => { const [x, y] = [a, b].map((v) => v.split(".").map(Number)); for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] < y[i]; return false; };
const canUpdate = (d) => Boolean(data.latest && d.version && older(d.version, data.latest));
const groups = { all: "All", alarm: "Possible ransomware", failed: "Failed", overdue: "Overdue", early: "Early warnings", running: "Working", new: "Waiting", ok: "Protected", offline: "Offline" };
const matches = (d, key) => key === "all" || (key === "offline" ? !d.health.online : d.health.key === key);

function days(d) {
  const strip = el("div", { class: "days", role: "img" }), start = new Date(data.now * 1000);
  start.setHours(0, 0, 0, 0);
  const jobs = data.recent.filter((j) => j.d === d.id);
  let good = 0;
  for (let i = 13; i >= 0; i--) {
    const from = new Date(start); from.setDate(from.getDate() - i);
    const to = new Date(from); to.setDate(to.getDate() + 1);
    const that = jobs.filter((j) => j.f >= from / 1000 && j.f < to / 1000).map((j) => j.s);
    // A day counts as covered if any backup that day worked.
    const status = that.includes("ok") ? "ok" : that.includes("skipped") ? "skipped" : that.includes("failed") ? "failed" : "";
    if (status === "ok" || status === "skipped") good++;
    strip.append(el("i", { class: status, title: `${from.toLocaleDateString()}: ${{ ok: "backed up", skipped: "backed up, some files skipped", failed: "failed" }[status] ?? "no backup"}` }));
  }
  strip.setAttribute("aria-label", `Backed up on ${good} of the last 14 days`);
  return strip;
}

async function command(d, body, button) {
  button.disabled = true;
  try { await api(`devices/${d.id}/command`, "POST", body); await refresh(); } catch (error) { alertIn(button, error); } finally { button.disabled = false; }
}
function alertIn(node, error) {
  const box = node.closest(".body")?.querySelector(".error") ?? $("stale");
  box.textContent = error.message;
}

function row(d) {
  const h = d.health, busy = h.key === "running";
  const meter = busy ? el("div", { class: "meter" }, el("i")) : null;
  if (meter) meter.firstChild.style.width = d.progress + "%";
  return el("div", { class: "pc" },
    el("div", {}, el("button", { class: "name", onclick: () => openDevice(d.id) }, d.name), el("small", {}, h.online ? "Online" : "Offline, last seen " + ago(d.last_seen, data.now))),
    el("div", {}, el("span", { class: "status " + h.key }, h.text), meter,
      el("small", {}, h.note || "", h.note && d.last_good ? " · " : "", d.last_good && !busy ? "Last good " + ago(d.last_good, data.now) : "")),
    days(d),
    el("div", { class: "free" }, d.info.free != null ? size(d.info.free) + " free" : "", el("small", {}, d.info.schedule && d.info.schedule !== "off" ? "Daily at " + d.info.schedule : "No daily time set")),
    !data.me.control ? el("span") : busy ? el("button", { onclick: (e) => command(d, { kind: "stop" }, e.target) }, "Stop")
      : el("button", { disabled: Boolean(d.waiting), title: d.waiting && !h.online ? "Starts when the computer is back online" : "", onclick: (e) => command(d, { kind: "run" }, e.target) }, d.waiting ? "Waiting for PC" : "Back up now"));
}

function draw() {
  for (const d of data.devices) d.health = health(d);
  const all = data.devices, bad = all.filter((d) => ["alarm", "failed", "overdue", "early"].includes(d.health.key)).length;
  $("headline").textContent = !all.length ? "No computers connected yet" : bad ? `${bad} of ${plural(all.length, "computer")} need${bad === 1 ? "s" : ""} attention`
    : all.some((d) => d.health.key === "new") ? "No problems. Some computers are waiting for their first backup" : all.length === 1 ? "Your computer is protected" : `All ${all.length} computers are protected`;
  document.title = (bad ? `(${bad}) ` : "") + "SmartFox Den dashboard";
  if (filter !== "all" && !all.some((d) => matches(d, filter))) filter = "all";
  $("filters").replaceChildren(...Object.entries(groups).map(([key, label]) => [key, label, all.filter((d) => matches(d, key)).length])
    .filter(([key, , n]) => n || key === "all").map(([key, label, n]) => el("button", { "aria-pressed": String(filter === key), onclick: () => { filter = key; draw(); } }, `${label} ${n}`)));
  const behind = data.me.organise ? all.filter((d) => canUpdate(d) && d.info.service && !d.updating) : [];
  $("updates").hidden = !behind.length;
  $("updates").replaceChildren(el("p", {}, `SmartFox Den ${data.latest} is ready for ${plural(behind.length, "computer")}. Try one first: open it and press Update.`), updateAll(behind));
  const order = ["alarm", "failed", "overdue", "early", "running", "new", "ok"], find = $("search").value.trim().toLowerCase();
  const shown = all.filter((d) => matches(d, filter) && (d.name + " " + d.client).toLowerCase().includes(find));
  const byClient = Map.groupBy ? Map.groupBy(shown, (d) => d.client) : shown.reduce((m, d) => m.set(d.client, [...(m.get(d.client) ?? []), d]), new Map());
  const worst = (list) => Math.min(...list.map((d) => order.indexOf(d.health.key)), 4); // clients with problems first
  const fleet = [...byClient].sort((a, b) => worst(a[1]) - worst(b[1]) || a[0].localeCompare(b[0])).map(([client, list]) => el("section", {}, el("h2", { class: "client" }, client, el("a", { href: "/report.html#" + encodeURIComponent(client), target: "_blank", rel: "noopener" }, "Monthly report")),
    ...list.sort((a, b) => order.indexOf(a.health.key) - order.indexOf(b.health.key) || a.name.localeCompare(b.name)).map(row)));
  if (!all.length) fleet.push(el("p", { class: "empty" }, data.me.organise ? "Press Add computers to make a code, then enter it in SmartFox Den on each PC. They show up here within a minute." : "Computers show up here once an administrator connects them."));
  else if (!shown.length) fleet.push(el("p", { class: "empty" }, "No computer matches that search."));
  $("fleet").replaceChildren(...fleet);
  $("clients").replaceChildren(...[...new Set(all.map((d) => d.client))].map((value) => el("option", { value })));
}

async function refresh() {
  clearTimeout(timer);
  try {
    data = await api("overview");
    $("open-users").hidden = $("open-settings").hidden = !data.me.administer; $("open-add").hidden = !data.me.organise; $("open-users").textContent = data.asking ? `Accounts (${data.asking})` : "Accounts"; $("open-me").replaceChildren(el("span", {}, data.me.name), el("em", {}, "Me"));
    $("login").hidden = true; $("app").hidden = false; $("stale").textContent = "";
    if (!$("fleet").querySelector(":focus-visible")) draw(); // keep the place of someone using the keyboard
    else for (const d of data.devices) d.health = health(d);
    if (wantedPc) { const id = wantedPc; wantedPc = null; if (data.devices.some((d) => d.id === id) && !document.querySelector("dialog[open]")) openDevice(id); }
    if (!pushChecked) { pushChecked = true; keepPush(); }
    if (openId && !$("device").contains(document.activeElement?.closest("input"))) await drawDevice();
    $("offline").hidden = true;
  } catch (error) {
    if (forced) return; // setting up two-step sign-in comes first
    if ($("app").hidden && $("login").hidden) { $("offline").hidden = false; return; }
    if (!$("app").hidden) $("stale").textContent = error.message + " What you see may be out of date."; }
  if (!$("app").hidden) timer = setTimeout(refresh, document.hidden ? 60000 : 10000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && !$("app").hidden) refresh(); });

// ---------------------------------------------------------------- one computer

function openDevice(id) { openId = id; $("device").firstElementChild.replaceChildren(el("p", {}, "Loading...")); $("device").showModal(); drawDevice(); }
$("device").addEventListener("close", () => { openId = null; });

async function drawDevice() {
  const id = openId, d = data.devices.find((x) => x.id === id), body = $("device").firstElementChild;
  if (!d) { $("device").close(); return; }
  let detail;
  try { detail = await api("devices/" + id); } catch (error) { body.replaceChildren(el("p", { class: "error" }, error.message)); return; }
  if (openId !== id) return;
  const h = d.health, info = d.info, error = el("p", { class: "error", role: "alert" });
  const time = el("input", { type: "time", value: /^\d/.test(info.schedule) ? info.schedule : "20:00", "aria-label": "Daily time" });
  const keep = el("input", { type: "number", min: 0, max: 3650, value: info.keep_days ?? 30, "aria-label": "Days to keep old versions" });
  const name = el("input", { value: d.name, maxLength: 80 }), client = el("input", { value: d.client, maxLength: 80 });
  const names = { run: "Back up now", stop: "Stop", schedule: "Change daily time", keep_days: "Change how long old versions are kept", update: "Update SmartFox Den", clear_alarm: "Mark the changes as expected", test: "Test a restore", restore: "Restore" };
  const manage = data.me.control, own = data.me.organise;
  const states = { pending: h.online ? "Waiting" : "Waiting for the PC to come online", sent: "Sent", done: "Done", failed: "Did not work", expired: "Expired" };
  const results = { ok: "Backed up", skipped: "Backed up, files skipped", failed: "Failed" };
  const expected = el("button", { onclick: () => {
    if (expected.dataset.sure !== "1") { expected.dataset.sure = "1"; expected.textContent = "Press again if you are sure the PC is clean"; return; }
    command(d, { kind: "clear_alarm" }, expected);
  } }, "These changes were expected");
  const remove = el("button", { class: "danger", onclick: async () => {
    if (remove.dataset.sure !== "1") { remove.dataset.sure = "1"; remove.textContent = "Press again to remove it and its history"; return; }
    try { await api("devices/" + id, "DELETE"); $("device").close(); refresh(); } catch (e) { error.textContent = e.message; }
  } }, "Remove from dashboard");
  body.replaceChildren(...[
    el("button", { class: "shut", "aria-label": "Close", onclick: () => $("device").close() }, "\u2715"),
    el("h2", {}, d.name),
    el("p", {}, el("span", { class: "status " + h.key }, h.text), h.note ? `. ${h.note}` : ""), days(d), error,
    el("dl", {}, ...[["Client", d.client], ["Seen", h.online ? "Online now" : ago(d.last_seen, data.now)], ["Last good backup", d.last_good ? when(d.last_good) : "None yet"],
      ["Backs up", (info.sources ?? []).join(", ") || "Not set up on the PC yet"], ["To", info.dest || "Not set up on the PC yet"],
      ["Free space there", info.free != null ? size(info.free) + (info.size ? " of " + size(info.size) : "") : "Unknown"],
      ...(info.service && info.size ? [["Kept as", info.single ? `One encrypted file${info.file ? ", " + size(info.file) : ""}. Restoring on another PC needs its password` : "A folder of plain files"]] : []),
      ["Restore test", !d.last_test ? info.size ? "Runs by itself after the next good backup" : "Needs SmartFox Den 1.4.0" : d.last_test.ok ? `Passed ${ago(d.last_test.finished, data.now)}. ${plural(d.last_test.files, "file")} restored, ${d.last_test.compared.toLocaleString()} compared with the originals` : `Failed ${ago(d.last_test.finished, data.now)}`], ["Left out", info.excludes ? plural(info.excludes, "pattern") : "Nothing extra"],
      ["Runs as", info.service ? "Windows service, also when nobody is signed in" : info.admin ? "Administrator, while someone is signed in" : "Standard user, so other users' files are skipped"], ["System", d.os + ", SmartFox Den " + d.version]]
      .flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])),
    info.hold ? el("div", { class: "warn" }, el("p", {}, el("b", {}, "Check this PC before doing anything else. "), `${info.hold.why}. Noticed ${when(info.hold.since)}. Older versions are being kept, so the good copies are safe in the backup's history folder.`),
      own ? expected : "") : null,
    ...d.early.map((p) => el("p", { class: "overdue" }, el("b", {}, early[p.kind] + ". "), p.why + ".")),
    info.restore ? el("p", { class: info.restore.status === "failed" ? "overdue" : "" }, el("b", {}, `Last restore, ${ago(info.restore.finished, data.now)}. `),
      info.restore.status === "failed" && !info.restore.files ? info.restore.reason : `${plural(info.restore.files, "file")} in ${info.restore.to || "no folder"} on the PC${info.restore.skipped ? `, ${info.restore.skipped.toLocaleString()} could not be restored` : ""}.${info.restore.status === "cancelled" ? " It was stopped early." : info.restore.status === "failed" ? " It did not finish: " + info.restore.reason : ""}`) : null,
    info.update_error ? el("p", { class: "overdue" }, info.update_error) : null,
    manage ? el("h3", {}, "Manage") : null,
    own && canUpdate(d) ? el("div", { class: "row" }, info.service ? el("button", { disabled: Boolean(d.updating), onclick: (e) => command(d, { kind: "update", version: data.latest }, e.target) }, d.updating ? `Updating to ${data.latest}` : `Update to ${data.latest}`)
      : el("span", { class: "dim" }, `Version ${data.latest} is out. This PC still runs the app without its setup program, so install the new one there by hand once.`)) : null,
    manage ? el("div", { class: "stack" },
      el("div", { class: "row" }, h.key === "running" ? el("button", { onclick: (e) => command(d, { kind: "stop" }, e.target) }, "Stop")
        : el("button", { class: "go", disabled: Boolean(d.waiting), onclick: (e) => command(d, { kind: "run" }, e.target) }, d.waiting ? "Waiting for PC" : "Back up now"),
        info.size && info.service && h.key !== "running" ? el("button", { onclick: () => openRestore(d) }, "Restore files") : "",
        info.size && info.service && h.key !== "running" ? el("button", { onclick: (e) => command(d, { kind: "test" }, e.target) }, "Test a restore") : ""),
      el("div", { class: "row" }, el("label", {}, "Every day at", time), el("button", { onclick: (e) => command(d, { kind: "schedule", time: time.value }, e.target) }, "Set time"),
        el("button", { onclick: (e) => command(d, { kind: "schedule", time: "off" }, e.target) }, "Turn off")),
      el("div", { class: "row" }, el("label", {}, "Keep old versions for", keep, "days"), el("button", { onclick: (e) => command(d, { kind: "keep_days", days: Number(keep.value) }, e.target) }, "Set")),
      el("p", { class: "dim" }, "At least 7 days, or 0 for ever. What gets backed up, and where to, can only be changed on the PC itself.")) : null,
    el("h3", {}, "Backups"),
    detail.jobs.length ? el("div", { class: "list" }, ...detail.jobs.map((j) => el("div", {},
      el("span", {}, el("span", { class: "status " + j.status }, results[j.status]), j.alarm ? el("small", { class: "sub alarm" }, j.alarm) : "", el("small", { class: "sub" }, j.reason || `${plural(j.copied, "file")} copied (${size(j.bytes)})${j.skipped ? `, ${j.skipped.toLocaleString()} skipped` : ""}${j.online_only ? `, ${j.online_only.toLocaleString()} online-only not included` : ""}`)),
      el("span", {}, when(j.finished))))) : el("p", { class: "dim" }, "No backups reported yet."),
    detail.commands.length ? el("h3", {}, "Sent from here") : null,
    detail.commands.length ? el("div", { class: "list" }, ...detail.commands.map((c) => el("div", {},
      el("span", {}, names[c.kind] + (c.args.time ? `: ${c.args.time}` : c.args.version ? ` to ${c.args.version}` : c.args.path ? ` ${windowsPath(c.args.path)}${c.args.when ? ", as of " + pointText(c.args.when) : ""}` : c.args.days !== undefined ? `: ${c.args.days || "for ever"}` : "")),
      el("span", {}, states[c.status] + (c.message ? ". " + c.message : ""), el("small", { class: "sub" }, `${c.who ? c.who + ", " : ""}${when(c.created)}`))))) : null,
    own ? el("h3", {}, "Details") : null,
    own ? el("form", { onsubmit: async (e) => { e.preventDefault(); try { await api("devices/" + id, "PATCH", { name: name.value, client: client.value }); document.activeElement.blur(); await refresh(); } catch (x) { error.textContent = x.message; } } },
      el("label", {}, "Name", name), el("label", {}, "Client", client), el("div", { class: "row" }, el("button", {}, "Save details"))) : null,
    el("div", { class: "row sub" }, data.me.administer ? remove : null, el("button", { onclick: () => $("device").close() }, "Close")),
    data.me.administer ? el("p", { class: "dim" }, "Removing only disconnects the PC. Its backups are not touched.") : null].filter(Boolean));
}

// ---------------------------------------------------------------- restoring

const windowsPath = (path) => path.replace(/^UNC\//, "//").replace(/^([A-Z])(?=\/|$)/, "$1:").replaceAll("/", "\\");
function pointText(point) {
  const [, y, mo, d, h, mi] = /^(\d+)-(\d+)-(\d+)_(\d\d)(\d\d)/.exec(point).map(Number);
  return new Date(y, mo - 1, d, h, mi).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}
let rs = null; // what is being looked at; replaced on every step, so late answers are dropped

function openRestore(d) {
  $("device").close();
  $("rs-title").textContent = "Restore files on " + d.name;
  $("rs-when").replaceChildren(el("option", { value: "" }, "Newest backup"));
  $("restore").showModal();
  look(d, "", "");
}
$("restore").addEventListener("close", () => { rs = null; });
$("rs-when").onchange = () => look(rs.d, rs.path, $("rs-when").value);

async function look(d, path, when) {
  const mine = rs = { d, path, when }, state = $("rs-state"), error = $("restore").querySelector(".error"), parts = path ? path.split("/") : [];
  error.textContent = ""; $("rs-list").replaceChildren();
  $("rs-path").replaceChildren(el("button", { onclick: () => look(d, "", when) }, "Backup"),
    ...parts.flatMap((part, i) => [" \u203a ", el("button", { onclick: () => look(d, parts.slice(0, i + 1).join("/"), when) }, i || part.length > 1 ? part : part + ":")]));
  $("rs-all").hidden = !path; askFirst($("rs-all"), "Restore this whole folder", path);
  state.textContent = d.health.online ? "Asking the PC. The first answer can take a minute." : "The PC is offline. This opens when it comes back online.";
  try {
    const { id } = await api(`devices/${d.id}/command`, "POST", { kind: "browse", path, when });
    for (const started = Date.now(); rs === mine;) {
      await new Promise((go) => setTimeout(go, 1500));
      if (rs !== mine) return;
      const answer = await api(`devices/${d.id}/browse?id=${id}`);
      if (rs !== mine) return;
      if (answer.status === "failed") throw new Error(answer.message || "The PC could not open that folder.");
      if (answer.status === "done" && answer.data) { paintFolder(answer.data); return; }
      if (Date.now() - started > 180_000) throw new Error("The PC is not answering. Check that it is switched on and online, then try again.");
    }
  } catch (problem) { if (rs === mine) { state.textContent = ""; error.textContent = problem.message; } }
}

function paintFolder({ items, more, points }) {
  const { d, path, when } = rs;
  $("rs-when").replaceChildren(el("option", { value: "" }, "Newest backup"), ...points.slice(1).map((p) => el("option", { value: p }, "After the backup of " + pointText(p))));
  $("rs-when").value = when;
  $("rs-state").textContent = (items.length ? "" : "This folder is empty. ") + (more ? `Only the first ${items.length.toLocaleString()} are listed. Restore the whole folder to get the others. ` : "")
    + (when ? "Times are the PC's own." + (d.info.single ? "" : " Files added after that backup may be included too.") : "");
  $("rs-list").replaceChildren(...items.map(([name, bytes, changed]) => {
    const full = path ? path + "/" + name : name, folder = bytes === null, take = el("button", {});
    askFirst(take, "Restore", full);
    return el("div", {}, el("span", {}, folder ? el("button", { class: "name", onclick: () => look(d, full, when) }, path || name.length > 1 ? name : name + ":") : name,
      el("small", { class: "sub" }, folder ? "Folder" : `${size(bytes)}, ${new Date(changed * 1000).toLocaleDateString()}`)), take);
  }));
}

/** The second press sends it. */
function askFirst(button, label, path) {
  button.textContent = label; button.disabled = false;
  button.onclick = async () => {
    if (button.textContent === label) { button.textContent = "Press again to restore"; setTimeout(() => { if (button.textContent === "Press again to restore") button.textContent = label; }, 6000); return; }
    button.disabled = true;
    const { d, when } = rs;
    try { await api(`devices/${d.id}/command`, "POST", { kind: "restore", path, when }); $("restore").close(); openDevice(d.id); refresh(); }
    catch (error) { fail("restore")(error); button.disabled = false; button.textContent = label; }
  };
}

// ---------------------------------------------------------------- codes, settings, signing in

async function drawCodes() {
  const { codes, now } = await api("codes");
  $("codes").replaceChildren(codes.length ? el("div", { class: "list" }, ...codes.map((c) => el("div", {},
    el("span", {}, c.client, el("small", { class: "sub" }, `${plural(c.uses, "computer")} added, ${plural(Math.ceil((c.expires - now) / DAY), "day")} left`)),
    el("button", { class: "danger", onclick: async () => { await api("codes/" + c.id, "DELETE"); drawCodes(); } }, "Cancel code")))) : el("p", { class: "dim" }, "None."));
}
const fail = (dialog) => (error) => { $(dialog).querySelector(".error").textContent = error.message; };
$("open-add").onclick = () => { $("new-code").hidden = true; $("add").querySelector(".error").textContent = ""; $("add").showModal(); drawCodes().catch(fail("add")); };
$("code-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const { code } = await api("codes", "POST", { client: $("code-client").value });
    $("code-address").textContent = location.origin; $("code-value").textContent = code; $("new-code").hidden = false;
    await drawCodes();
  } catch (error) { fail("add")(error); }
};
$("copy-code").onclick = async () => {
  try { await navigator.clipboard.writeText(`Address: ${location.origin}\nCode: ${$("code-value").textContent}`); $("copy-code").textContent = "Copied"; setTimeout(() => { $("copy-code").textContent = "Copy both"; }, 1500); }
  catch { fail("add")(new Error("Copying was blocked by the browser. Select the text instead.")); }
};
$("open-settings").onclick = async () => {
  try {
    const s = await api("settings");
    $("webhook").value = ""; $("overdue").value = s.overdue_hours; $("alert-failed").checked = s.alert_failed; $("alert-overdue").checked = s.alert_overdue; $("alert-early").checked = s.alert_early; $("require-totp").checked = s.require_totp;
    $("webhook-now").textContent = s.webhook_host ? `Now sending to ${s.webhook_host}. Leave empty to keep it.` : "No chat link yet.";
    $("settings").querySelector(".error").textContent = ""; $("settings").showModal();
    const t = await api("tickets"); $("tickets-now").textContent = !t.on ? "Off" : t.error ? "Not working" : "On, to " + t.to;
  } catch (error) { $("stale").textContent = error.message; }
};
$("settings-form").onsubmit = async (e) => {
  e.preventDefault();
  const body = { overdue_hours: Number($("overdue").value), alert_failed: $("alert-failed").checked, alert_overdue: $("alert-overdue").checked, alert_early: $("alert-early").checked, require_totp: $("require-totp").checked, test: e.submitter?.value === "test" };
  if ($("webhook").value.trim()) body.webhook = $("webhook").value;
  try { await api("settings", "PUT", body); $("settings").close(); refresh(); } catch (error) { fail("settings")(error); }
};
function paintMail() {
  for (const part of document.querySelectorAll("[data-mail]")) { part.hidden = part.dataset.mail !== $("tk-kind").value; }
}
$("tk-kind").onchange = paintMail;
$("open-tickets").onclick = async () => {
  try {
    const t = await api("tickets"), m = t.mail ?? { kind: "microsoft" };
    $("tk-form").reset();
    $("tk-on").checked = t.mail ? t.on : true; $("tk-to").value = t.to ?? "IT@smartfox.us"; $("tk-from").value = m.from ?? ""; $("tk-kind").value = m.kind;
    $("tk-tenant").value = m.tenant ?? ""; $("tk-app").value = m.app ?? ""; $("tk-server").value = m.server ?? ""; $("tk-port").value = m.port ?? 587; $("tk-user").value = m.user ?? "";
    for (const id of ["tk-client-secret", "tk-password"]) $(id).placeholder = t.has_secret ? "Saved. Leave empty to keep it" : "";
    $("tk-state").className = t.error ? "error" : "dim"; $("tk-state").textContent = t.error ? "The last ticket was not sent, and will be tried again: " + t.error : t.last ? "Last ticket sent " + ago(t.last, t.now) + "." : "";
    $("tickets").querySelector(".error[role]").textContent = ""; paintMail(); $("settings").close(); $("tickets").showModal();
  } catch (error) { fail("settings")(error); }
};
$("tk-form").onsubmit = async (e) => {
  e.preventDefault();
  const kind = $("tk-kind").value, test = e.submitter?.value === "test", note = $("tickets").querySelector(".error[role]");
  const mail = kind === "microsoft" ? { tenant: $("tk-tenant").value, app: $("tk-app").value, secret: $("tk-client-secret").value } : { server: $("tk-server").value, port: Number($("tk-port").value), user: $("tk-user").value, secret: $("tk-password").value };
  note.textContent = ""; if (e.submitter) e.submitter.disabled = true;
  try {
    await api("tickets", "PUT", { on: $("tk-on").checked, to: $("tk-to").value, test, mail: { kind, from: $("tk-from").value, ...mail } });
    if (test) { $("tk-state").className = "ok"; $("tk-state").textContent = `Saved, and a test was sent to ${$("tk-to").value}. Check that it became a ticket.`; } else $("tickets").close();
  } catch (error) { note.textContent = error.message; }
  if (e.submitter) e.submitter.disabled = false;
};
for (const button of document.querySelectorAll("dialog .close")) button.onclick = () => button.closest("dialog").close();
$("search").oninput = () => data && draw();
$("sign-out").onclick = async () => { await stopPush().catch(() => {}); pushChecked = false; await api("logout", "POST").catch(() => {}); showLogin(); };

const roles = { admin: "Administrator", tech: "Technician", viewer: "Viewer" };
const reach = (u) => roles[u.role] + (u.client ? `, only ${u.client}` : ", every client");
$("open-me").onclick = () => {
  $("me-name").textContent = data.me.name; $("me-role").textContent = `${data.me.email}. ${reach(data.me)}.`;
  $("password-form").reset(); $("me").querySelector(".error").textContent = ""; $("push-said").textContent = "";
  $("two-step-text").textContent = data.me.two_step ? "On. Signing in needs a code from your phone." : "Off. Turn it on so a stolen password is not enough to get in.";
  $("open-two-step").textContent = data.me.two_step ? "Turn off" : "Set up two-step sign-in"; $("open-two-step").className = data.me.two_step ? "" : "go"; $("open-two-step").hidden = data.me.two_step && data.me.must_two_step;
  $("me").showModal(); paintPush();
};
$("password-form").onsubmit = async (e) => {
  e.preventDefault();
  try { await api("password", "POST", { current: $("old-password").value, next: $("next-password").value }); $("me").close(); } catch (error) { fail("me")(error); }
};

let editing = null;
function editUser(u) {
  editing = u;
  $("user-form").reset(); $("users").querySelector(".error").textContent = "";
  $("user-title").textContent = u ? "Change " + u.name : "Add an account"; $("user-save").textContent = u ? "Save" : "Make invite link";
  $("user-email").disabled = Boolean(u); $("user-cancel").hidden = $("user-off-row").hidden = !u; $("user-totp").hidden = !u?.two_step;
  if (u) { $("user-name").value = u.name; $("user-email").value = u.email; $("user-role").value = u.role; $("user-client").value = u.client; $("user-off").checked = Boolean(u.disabled); $("user-name").focus(); }
}
function showLink({ token, name }) { $("link-name").textContent = name; $("link-value").value = `${location.origin}/#invite=${token}`; $("user-link").hidden = false; $("link-value").focus(); drawUsers().catch(fail("users")); }
async function drawUsers() {
  const { users, now } = await api("users");
  $("user-list").replaceChildren(el("div", { class: "list" }, ...users.map((u) => {
    const remove = el("button", { class: "danger", onclick: async () => {
      if (remove.dataset.sure !== "1") { remove.dataset.sure = "1"; remove.textContent = "Press again"; return; }
      try { await api("users/" + u.id, "DELETE"); editUser(null); await drawUsers(); } catch (error) { fail("users")(error); }
    } }, "Remove");
    const mine = u.email === data.me.email;
    return el("div", {}, el("span", {}, u.name, u.disabled ? el("span", { class: "overdue" }, " (off)") : "",
      u.reset_asked && !u.disabled ? el("small", { class: "sub overdue" }, `Forgot their password, asked ${ago(u.reset_asked, now)}. Check it was really them, then send a reset link.`) : "",
      el("small", { class: "sub" }, `${u.email}. ${reach(u)}. ${u.two_step ? "Two-step on. " : u.ready ? "Two-step off. " : ""}${u.ready ? u.last_login ? "Signed in " + ago(u.last_login, now) : "" : "Has not used the invite yet"}`)),
      el("span", {}, mine ? "You" : el("span", { class: "row" },
        u.disabled ? null : el("button", { onclick: async () => { try { showLink(await api(`users/${u.id}/link`, "POST")); } catch (error) { fail("users")(error); } } }, u.ready ? "Reset password" : "New link"),
        el("button", { onclick: () => editUser(u) }, "Change"), remove)));
  })));
}
$("open-users").onclick = () => { $("user-link").hidden = true; editUser(null); $("users").showModal(); drawUsers().catch(fail("users")); };
$("user-totp").onclick = async () => {
  try { await api(`users/${editing.id}/totp-off`, "POST", {}); editUser(null); await drawUsers(); } catch (error) { fail("users")(error); }
};
$("user-cancel").onclick = () => editUser(null);
$("user-form").onsubmit = async (e) => {
  e.preventDefault();
  const body = { name: $("user-name").value, role: $("user-role").value, client: $("user-client").value };
  try {
    if (editing) await api("users/" + editing.id, "PATCH", { ...body, disabled: $("user-off").checked });
    else showLink(await api("users", "POST", { ...body, email: $("user-email").value }));
    editUser(null); await drawUsers();
  } catch (error) { fail("users")(error); }
};
$("copy-link").onclick = async () => {
  $("link-value").select();
  try { await navigator.clipboard.writeText($("link-value").value); $("copy-link").textContent = "Copied"; setTimeout(() => { $("copy-link").textContent = "Copy link"; }, 1500); } catch { /* it is selected, ready to copy by hand */ }
};

// ---------------------------------------------------------------- two-step sign-in

let step = "", forced = false, recoveryCodes = [];
function twoStep(next, must = forced) {
  step = next; forced = must;
  const words = { start: ["Set up two-step sign-in", "Continue"], scan: ["Connect your phone", "Turn on"], codes: ["Save your recovery codes", "I saved them"], off: ["Turn off two-step sign-in", "Turn off"] }[next];
  $("ts-title").textContent = words[0]; $("ts-go").textContent = words[1];
  $("ts-why").textContent = next === "start" ? (must ? "An administrator asks everyone to use it. " : "") + "After your password, you type a code from an app on your phone." : "";
  for (const item of document.querySelectorAll("[data-step]")) { item.hidden = !item.dataset.step.split(" ").includes(next); const input = item.matches("label") && item.querySelector("input"); if (input) { input.required = !item.hidden; input.value = ""; } }
  $("ts-close").hidden = next === "codes"; $("ts-close").textContent = forced ? "Sign out" : "Cancel";
  $("two-step").querySelector(".error").textContent = "";
  if (!$("two-step").open) {
    if (forced) { clearTimeout(timer); for (const d of document.querySelectorAll("dialog[open]")) d.close(); $("app").hidden = $("login").hidden = $("offline").hidden = true; }
    $("two-step").showModal();
  }
  $("two-step").querySelector("label:not([hidden]) input")?.focus();
}
/** Dark squares on white with a margin, because that is what phones can read. */
function drawQr(text) {
  const grid = qrGrid(text), make = (tag, props) => { const node = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [k, v] of Object.entries(props)) node.setAttribute(k, v); return node; };
  const size = grid.length + 8, svg = make("svg", { viewBox: `0 0 ${size} ${size}`, role: "img", "aria-label": "QR code for your authenticator app", "shape-rendering": "crispEdges" });
  svg.append(make("rect", { width: size, height: size, fill: "#fff" }), make("path", { fill: "#000", d: grid.flatMap((row, y) => row.map((on, x) => on ? `M${x + 4} ${y + 4}h1v1h-1z` : "")).join("") }));
  $("ts-qr").replaceChildren(svg);
}
$("open-two-step").onclick = () => { const on = data.me.two_step; $("me").close(); twoStep(on ? "off" : "start", false); };
$("ts-form").onsubmit = async (e) => {
  e.preventDefault();
  $("ts-go").disabled = true;
  try {
    if (step === "start") {
      const { secret, link } = await api("totp/start", "POST", { password: $("ts-password").value });
      twoStep("scan"); drawQr(link); $("ts-link").href = link; $("ts-key").textContent = secret.match(/.{4}/g).join(" ");
    } else if (step === "scan") {
      recoveryCodes = (await api("totp/confirm", "POST", { code: $("ts-code").value })).codes;
      twoStep("codes"); $("ts-qr").replaceChildren(); $("ts-key").textContent = ""; $("ts-codes").replaceChildren(...recoveryCodes.map((c) => el("li", {}, c)));
    } else {
      if (step === "off") await api("totp/off", "POST", { password: $("ts-password").value, code: $("ts-code").value });
      recoveryCodes = []; $("ts-codes").replaceChildren(); forced = false; $("two-step").close(); refresh();
    }
  } catch (error) { $("two-step").querySelector(".error").textContent = error.message; }
  $("ts-go").disabled = false;
};
$("ts-copy").onclick = async () => {
  try { await navigator.clipboard.writeText("SmartFox Den recovery codes\n" + recoveryCodes.join("\n")); $("ts-copy").textContent = "Copied"; setTimeout(() => { $("ts-copy").textContent = "Copy codes"; }, 1500); }
  catch { $("two-step").querySelector(".error").textContent = "Copying was blocked. Select the codes instead."; }
};
$("ts-close").onclick = async () => { const out = forced; forced = false; $("two-step").close(); if (out) { await api("logout", "POST").catch(() => {}); showLogin(); } };
$("two-step").addEventListener("cancel", (e) => { if (forced || step === "codes") e.preventDefault(); });

// The invite is after the # so it never reaches a server log, and it leaves the address bar at once.
let wantedPc = /^#pc=([\w-]+)$/.exec(location.hash)?.[1] ?? null, pushChecked = false;
let invite = /^#invite=([\w-]+)$/.exec(location.hash)?.[1], mode = "login", waiting = null;
if (location.hash) history.replaceState(null, "", location.pathname);
async function showLogin() {
  clearTimeout(timer);
  for (const d of document.querySelectorAll("dialog[open]")) d.close();
  let setup = false;
  if (!invite) try { setup = (await (await fetch("/api/start")).json()).setup; } catch { /* the sign-in form will say what is wrong */ }
  showForm(invite ? "invite" : setup ? "setup" : "login");
  $("app").hidden = $("offline").hidden = true; $("login").hidden = false; data = null;
  firstField();
}
const firstField = () => document.querySelector("#login label:not([hidden]) input").focus();
function showForm(next) {
  mode = next;
  $("login-done").hidden = true; $("login-go").hidden = false; $("password").value = "";
  const words = { login: ["SmartFox Solutions backup dashboard", "Password", "Sign in"], invite: ["Choose a password to finish your account.", "New password (12 characters or more)", "Save and sign in"],
    setup: ["Make the first administrator. The setup key is the SETUP_KEY you set when putting this site online.", "Password (12 characters or more)", "Create account"],
    forgot: ["Enter your email. An administrator will check it was you and send you a link to choose a new password.", "", "Ask for a link"],
    recover: ["Only for administrators. The setup key is the SETUP_KEY secret in Cloudflare. If you lost it, replace it there first.", "New password (12 characters or more)", "Save and sign in"],
    code: ["One more step.", "", "Sign in"] }[mode];
  [$("login-text").textContent, $("password-label").textContent, $("login-go").textContent] = words;
  for (const item of document.querySelectorAll("[data-for]")) { item.hidden = !item.dataset.for.split(" ").includes(mode); const input = item.querySelector("input"); if (input) input.required = !item.hidden && !("optional" in input.dataset); }
  $("code").value = ""; $("stay").checked = false; if (next !== "code") waiting = null;
  $("password").autocomplete = mode === "login" ? "current-password" : "new-password";
  $("login").querySelector(".error").textContent = "";
}
for (const button of document.querySelectorAll("[data-to]")) button.onclick = () => { showForm(button.dataset.to); firstField(); };
$("login-form").onsubmit = async (e) => {
  e.preventDefault();
  const error = $("login").querySelector(".error"), password = $("password").value; error.textContent = "";
  try {
    if (mode === "forgot") {
      await api("forgot", "POST", { email: $("email").value });
      $("login-done").textContent = "Done. If that email has an account, the administrators can now see you asked. Watch for a link from them.";
      $("login-done").hidden = false; $("login-go").hidden = true;
      return;
    }
    if (mode === "recover") await api("recover", "POST", { key: $("setup-key").value, email: $("email").value, password });
    else if (mode === "code") await api("login", "POST", { ...waiting, code: $("code").value, stay: $("stay").checked });
    else if (mode === "invite") {
      if ((await api("invite", "POST", { token: invite, password })).sign_in) {
        invite = null; showForm("login"); $("login-done").textContent = "Password saved. Now sign in with it."; $("login-done").hidden = false;
        return;
      }
    }
    else if (mode === "setup") await api("setup", "POST", { key: $("setup-key").value, name: $("setup-name").value, email: $("email").value, password });
    else {
      const sent = { email: $("email").value, password };
      if ((await api("login", "POST", sent)).need_code) { showForm("code"); waiting = sent; firstField(); return; }
    }
    invite = waiting = null; $("login-form").reset(); await refresh();
  } catch (x) { error.textContent = x.message; if (mode === "invite" && /link/.test(x.message)) { invite = null; } }
};
$("retry").onclick = refresh;
addEventListener("online", () => { if (!$("offline").hidden || !$("app").hidden) refresh(); });

// ---------------------------------------------------------------- notifications

const canPush = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const ready = () => Promise.race([navigator.serviceWorker.ready, new Promise((_, no) => setTimeout(() => no(new Error("The app is still loading. Try again in a moment.")), 5000))]);
const subscription = async () => canPush() ? (await ready()).pushManager.getSubscription() : null;
const bytes = (s) => Uint8Array.from(atob(s.replaceAll("-", "+").replaceAll("_", "/")), (c) => c.charCodeAt(0));

async function startPush() {
  if (await Notification.requestPermission() !== "granted") throw new Error("Notifications are blocked. Allow them for this app in your phone or browser settings, then try again.");
  const { key } = await api("push"), { pushManager } = await ready();
  const made = await pushManager.getSubscription() ?? await pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes(key) });
  await api("push", "POST", made.toJSON());
}
async function stopPush() {
  const made = await subscription();
  if (!made) return;
  await api("push", "DELETE", { endpoint: made.endpoint }).catch(() => {});
  await made.unsubscribe();
}
/** Once per visit: tie this device to whoever is signed in, or offer to turn notifications on. */
async function keepPush() {
  try {
    const made = await subscription();
    if (made && Notification.permission === "granted") await api("push", "POST", made.toJSON());
    let later = false;
    try { later = localStorage.getItem("no-push") === "1"; } catch { /* private browsing */ }
    $("ask-push").hidden = Boolean(made) || later || !canPush() || Notification.permission !== "default";
  } catch { /* tried again next time */ }
}
async function paintPush() {
  const made = await subscription().catch(() => null), blocked = canPush() && Notification.permission === "denied", on = Boolean(made) && !blocked;
  $("push-text").textContent = !canPush() ? (iPhone && !installed() ? "On an iPhone, add this to your home screen first (Share, then Add to Home Screen). Then open it from there and turn them on here." : "This browser cannot show notifications.")
    : blocked ? "Blocked. Allow notifications for this app in your phone or browser settings." : on ? "On. You hear when a backup fails or a computer is overdue." : "Off. Turn them on to hear when a backup fails or a computer is overdue.";
  $("push-buttons").hidden = !canPush() || blocked; $("push-on").hidden = on; $("push-off").hidden = $("push-test").hidden = !on;
}
async function pushButton(button, work, said) {
  button.disabled = true; $("push-said").textContent = ""; $("push-said").className = "ok";
  try { await work(); $("push-said").textContent = said; } catch (error) { $("push-said").className = "failed"; $("push-said").textContent = error.message; }
  button.disabled = false; $("ask-push").hidden = true; await paintPush();
}
$("push-on").onclick = (e) => pushButton(e.target, startPush, "Notifications are on.");
$("push-off").onclick = (e) => pushButton(e.target, stopPush, "Notifications are off on this device.");
$("push-test").onclick = (e) => pushButton(e.target, () => api("push/test", "POST", {}), "Sent. It should appear in a few seconds.");
$("ask-push-on").onclick = async () => {
  try { await startPush(); } catch (error) { $("stale").textContent = error.message; }
  $("ask-push").hidden = true;
};
$("ask-push-off").onclick = () => { $("ask-push").hidden = true; try { localStorage.setItem("no-push", "1"); } catch { /* asked again next visit */ } };
navigator.serviceWorker?.addEventListener("message", (e) => { if (e.data?.pc) { wantedPc = e.data.pc; if (!$("app").hidden) refresh(); } });

// ---------------------------------------------------------------- saved to a phone or computer like an app

let offer = null;
const installed = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const iPhone = /iphone|ipad|ipod/i.test(navigator.userAgent) || navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1;
function paintInstall() { for (const button of document.querySelectorAll(".install")) button.hidden = installed() || !offer && !iPhone; }
addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); offer = e; paintInstall(); });
addEventListener("appinstalled", () => { offer = null; paintInstall(); });
for (const button of document.querySelectorAll(".install")) button.onclick = async () => {
  if (!offer) { $("install").showModal(); return; } // iPhones have no install prompt, so show the steps
  offer.prompt(); await offer.userChoice; offer = null; paintInstall();
};
paintInstall();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => { /* the site works without it */ });

if (invite) showLogin(); else refresh();
