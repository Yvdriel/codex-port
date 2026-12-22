"use strict";
const byId = id => document.getElementById(id);
function tag(name, text, state) {
  const node = document.createElement(name);
  node.textContent = text;
  if (state) node.dataset.state = state;
  return node;
}
function render(data) {
  for (const id of ["game", "goal", "phase"]) byId(id).textContent = data[id];
  const tasks = data.tasks;
  // A supervisor started before an update keeps serving its older snapshot.
  const checks = data.checks || [];
  const phaseEvent = data.events.find(e => !e.task && e.status === data.phase);
  const reason = byId("reason");
  reason.hidden = !["blocked", "paused", "failed", "recovering"].includes(data.phase);
  reason.textContent = phaseEvent?.note || data.phase;
  if (data.phase === "blocked") {
    reason.textContent += " Open tasks marked evidence or blocked to see what is missing.";
  }
  const count = status => tasks.filter(t => t.status === status).length;
  const tokens = tasks.reduce((sum, task) => sum + task.tokens, 0);
  byId("progress").max = tasks.length;
  byId("progress").value = count("verified");
  const when = seconds => new Date(seconds * 1000).toLocaleString();
  byId("stats").textContent = [
    count("verified") + " / " + tasks.length + " verified",
    tasks.filter(t => t.implementation?.applied).length + " build-ahead changes applied",
    count("pending") + " pending", data.ready != null && data.ready + " prerequisites met",
    data.sessions != null && data.sessions + " Codex sessions", count("integrating") + " awaiting integration",
    count("planning") + " planning", count("reviewing") + " reviewing",
    count("working") + " implementing", checks.length + " check lanes occupied",
    Math.max(0, count("checking") - checks.length) + " awaiting checks",
    count("evidence") + " need evidence", count("blocked") + " blocked", count("retry") + " retrying",
    tokens.toLocaleString() + " reported tokens",
    data.last_verified && "Last verified " + when(data.last_verified),
    data.tokens_since_progress != null && data.tokens_since_progress.toLocaleString() + " tokens since last progress",
    data.heartbeat && "Scheduler heartbeat " + when(data.heartbeat)
  ].filter(Boolean).join("   ·   ");
  const expanded = new Set([...document.querySelectorAll("details[open]")].map(d => d.dataset.id));
  const groups = new Map();
  byId("tasks").replaceChildren();
  for (const task of tasks) {
    if (!groups.has(task.milestone)) {
      const group = document.createElement("section");
      group.append(tag("h3", task.milestone));
      groups.set(task.milestone, group);
      byId("tasks").append(group);
    }
    const card = document.createElement("details");
    card.dataset.id = task.id;
    card.open = expanded.has(task.id);
    const title = document.createElement("summary");
    title.append(tag("span", task.goal), tag("b", task.status, task.status));
    card.append(title, tag("p", task.accept), tag("code", task.id + " · attempt " + task.attempt +
      " · " + (task.model || "local") + " · " + task.tokens + " tokens"));
    if (task.needs.length) card.append(tag("p", "Requires " + task.needs.join(", ")));
    if (task.implementation) {
      card.append(tag("p", task.implementation.summary), tag("code", task.implementation.path));
    }
    if (task.verification) {
      const v = { credited: [], borrowed: [], captures: [], ...task.verification };
      card.append(tag("p", "Evidence plan " + v.round + (v.approved ? " · reviewed" : "") +
        (v.credited.length ? " · credited " + v.credited.join(", ") : "") +
        (v.borrowed.length ? " · lent " + v.borrowed.join(", ") : "") +
        (v.probed ? " · " + v.captures.length + " captures from " + v.probed + " probes" : "")));
      for (const step of [...v.steps, ...v.actions]) card.append(tag("p", step));
      card.append(tag("code", v.report));
    }
    for (const gap of task.gaps || []) {
      card.append(tag("p", "Needs " + gap.kind + (gap.fields.length ? " for " + gap.fields.join(", ") : "") +
        " · " + gap.detail));
    }
    card.append(tag("p", task.note), tag("code", task.evidence));
    groups.get(task.milestone).append(card);
  }
  byId("activity").replaceChildren(...data.events.slice(0, 20).map(e => {
    const row = document.createElement("li");
    row.append(tag("time", new Date(e.at * 1000).toLocaleTimeString()),
      tag("b", e.status, e.status), tag("p", e.task || e.note));
    if (e.task && ["evidence", "blocked", "retry"].includes(e.status)) {
      row.append(tag("p", e.note.slice(0, 180)));
    }
    return row;
  }));
}
let busy = false;
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const r = await fetch("/api/progress");
    if (!r.ok) throw Error();
    render(await r.json());
    byId("connection").textContent = "Local · " + new Date().toLocaleTimeString();
  } catch {
    byId("connection").textContent = "Disconnected · showing last snapshot";
  } finally { busy = false; }
}
const events = new EventSource("/events");
events.onmessage = refresh;
events.onerror = () => { byId("connection").textContent = "Reconnecting"; };
refresh();
setInterval(refresh, 15000);
