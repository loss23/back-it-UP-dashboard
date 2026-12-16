"use strict";
const DAY = 86400, $ = (id) => document.getElementById(id), client = decodeURIComponent(location.hash.slice(1));

/** Text is always set as text, never as HTML, because names come from other computers. */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) if (key === "class") node.className = value; else if (key in node) node[key] = value; else node.setAttribute(key, value);
  node.append(...children.filter((c) => c !== null && c !== ""));
  return node;
}
const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
function size(bytes) {
  for (const unit of ["bytes", "KB", "MB", "GB"]) { if (bytes < 1024) return `${bytes.toFixed(unit === "bytes" ? 0 : 1)} ${unit}`; bytes /= 1024; }
  return bytes.toFixed(2) + " TB";
}
const list = (names) => names.length < 2 ? names.join("") : names.slice(0, -1).join(", ") + " and " + names.at(-1);

// Four days lets a long weekend with the office closed pass.
const LONGEST_GAP = 4 * DAY;

function study(pc, jobs, tests, from, to, now) {
  const mine = jobs.filter((j) => j.d === pc.id), good = mine.filter((j) => j.s !== "failed").map((j) => j.f);
  const start = Math.max(from, pc.created), end = Math.min(to, now), marks = [start, ...good, end];
  return {
    ...pc, tests: tests.filter((t) => t.d === pc.id), jobs: mine, good: good.length, failed: mine.length - good.length, files: mine.reduce((n, j) => n + j.n, 0), bytes: mine.reduce((n, j) => n + j.b, 0),
    gap: Math.max(...marks.slice(1).map((t, i) => t - marks[i])), alarms: mine.filter((j) => j.a).length, start, end,
  };
}

function strip(pc, first) {
  const row = el("div", { class: "days", role: "img" });
  let covered = 0, counted = 0;
  for (const day = new Date(first); day.getMonth() === first.getMonth(); day.setDate(day.getDate() + 1)) {
    const from = day / 1000, next = new Date(day); next.setDate(next.getDate() + 1);
    const to = next / 1000, that = pc.jobs.filter((j) => j.f >= from && j.f < to).map((j) => j.s), outside = to <= pc.start || from >= pc.end;
    const kind = outside ? "off" : that.some((s) => s !== "failed") ? "good" : that.length ? "bad" : "";
    if (!outside) { counted++; if (kind === "good") covered++; }
    row.append(el("i", { class: kind, title: day.toLocaleDateString() }));
  }
  row.setAttribute("aria-label", `Backed up on ${covered} of ${counted} days`);
  return [row, covered, counted];
}

async function load() {
  const [year, month] = $("month").value.split("-").map(Number), first = new Date(year, month - 1, 1), after = new Date(year, month, 1);
  const from = first / 1000, to = after / 1000, name = first.toLocaleDateString([], { month: "long", year: "numeric" });
  const response = await fetch(`/api/report?client=${encodeURIComponent(client)}&from=${from}&to=${to}`).catch(() => null), data = await response?.json().catch(() => null);
  if (!response?.ok) {
    $("page").replaceChildren(el("h1", {}, response?.status === 401 ? "Sign in first" : "No report for this month"), el("p", {}, response?.status === 401 ? "Open the dashboard, sign in, then open the report again." : data?.error ?? "Cannot reach the dashboard. Check your connection."));
    return;
  }
  const now = data.now, soFar = to > now, pcs = data.devices.map((pc) => study(pc, data.jobs, data.tests, from, to, now));
  const fresh = (pc) => !pc.good && pc.end - pc.start < 2 * DAY, weak = pcs.filter((pc) => !fresh(pc) && (pc.gap > LONGEST_GAP || !pc.good)), alarmed = pcs.filter((pc) => pc.alarms);
  const total = (key) => pcs.reduce((n, pc) => n + pc[key], 0), during = soFar ? `so far in ${name}` : `in ${name}`;
  const newcomers = pcs.filter(fresh), counted = pcs.length - newcomers.length, fine = counted - weak.length;
  document.title = `${client} backup report, ${name}`;
  const notes = [];
  for (const pc of weak) notes.push(pc.good ? `${pc.name} went ${plural(Math.floor(pc.gap / DAY), "day")} without a good backup. It may have been switched off, or its backup drive may have been disconnected.` : `${pc.name} had no good backup ${during}.`);
  if (newcomers.length) notes.push(`${list(newcomers.map((pc) => pc.name))} ${newcomers.length === 1 ? "was" : "were"} connected only just before this report, so ${newcomers.length === 1 ? "it has" : "they have"} no backups to show yet.`);
  const tested = pcs.filter((pc) => pc.tests.at(-1)?.ok), broken = pcs.filter((pc) => pc.tests.length && !pc.tests.at(-1).ok), checked = pcs.flatMap((pc) => pc.tests.filter((t) => t.ok));
  for (const pc of broken) notes.push(`The last restore test on ${pc.name} did not pass, so its backup needs to be checked.`);
  for (const pc of alarmed) notes.push(`${pc.name} had an unusually large number of changed files at once, so older versions were kept as a precaution.`);

  $("page").replaceChildren(...[
    el("div", { class: "top" }, el("img", { src: "/fox.svg", alt: "", width: 44, height: 44 }), el("div", {}, el("strong", {}, "SmartFox Solutions"), el("span", {}, "Decatur, Alabama")), el("div", {}, el("strong", {}, client), el("span", {}, `Backup report, ${name}`))),
    el("h1", {}, !counted ? `Getting started ${during}` : !weak.length ? counted === 1 ? `${pcs.length === 1 ? "Your computer" : pcs.find((pc) => !fresh(pc)).name} was backed up ${during}` : `${counted === 2 ? "Both" : "All " + counted} computers were backed up ${during}` : `${fine} of ${plural(counted, "computer")} ${fine === 1 ? "was" : "were"} backed up regularly ${during}`),
    el("p", {}, `SmartFox Den completed ${plural(total("good"), "backup")} and copied ${plural(total("files"), "new or changed file")} (${size(total("bytes"))}).${total("failed") ? ` ${plural(total("failed"), "attempt")} did not finish.` : ""}`),
    checked.length ? el("p", {}, `To check that the backups really work, it restored ${plural(checked.reduce((n, t) => n + t.n, 0), "file")} as a test. The latest test passed on ${tested.length === pcs.length ? pcs.length === 1 ? "this computer" : pcs.length === 2 ? "both computers" : "every computer" : `${tested.length} of ${plural(pcs.length, "computer")}`}.`) : null,
    notes.length ? el("h2", {}, "Worth knowing") : null, notes.length ? el("ul", {}, ...notes.map((n) => el("li", {}, n))) : null,
    el("h2", {}, "Each computer"),
    ...pcs.map((pc) => {
      const [row, covered, counted] = strip(pc, first), bad = weak.includes(pc) || broken.includes(pc), test = pc.tests.at(-1);
      return el("section", { class: "pc" }, el("header", {}, el("b", {}, pc.name), el("span", { class: "status " + (bad ? "warn" : fresh(pc) ? "" : "ok") }, bad ? "Needs attention" : fresh(pc) ? "Just connected" : "Protected")), row,
        el("small", {}, `Backed up on ${covered} of ${plural(counted, "day")}. ${pc.last_good ? "Last good backup " + new Date(pc.last_good * 1000).toLocaleDateString([], { month: "long", day: "numeric", year: "numeric" }) : "No good backup yet"}. Copied ${size(pc.bytes)}.${test ? ` Restore test ${test.ok ? "passed" : "failed"} on ${new Date(test.f * 1000).toLocaleDateString([], { month: "long", day: "numeric" })}.` : ""}${pc.keep_days === 0 ? " Older versions are kept for good." : pc.keep_days ? ` Older versions are kept for ${plural(pc.keep_days, "day")}.` : ""}`));
    }),
    el("p", { class: "key" }, ...[["good", "Backed up"], ["bad", "Tried, did not finish"], ["", "No backup that day"]].map(([kind, label]) => el("span", {}, el("i", { class: kind }), label))),
    el("footer", {}, `Made on ${new Date(now * 1000).toLocaleDateString([], { month: "long", day: "numeric", year: "numeric" })} from the results each computer reported. Questions? Call 256-301-9993 or write to support@smartfox.us.`)].filter(Boolean));
}

for (let i = 0, day = new Date(); i < 13; i++) {
  const that = new Date(day.getFullYear(), day.getMonth() - i, 1);
  $("month").append(el("option", { value: `${that.getFullYear()}-${that.getMonth() + 1}` }, that.toLocaleDateString([], { month: "long", year: "numeric" }) + (i ? "" : " (so far)")));
}
$("month").onchange = load;
$("print").onclick = () => print();
load();
