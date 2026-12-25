// Twiggy Genie web client: vanilla JS, no build step.
const $ = (s, el = document) => el.querySelector(s);
const state = { token: localStorage.getItem("twg_token"), conv: null, meta: null, profile: null, busy: false, orders: new Map() };
const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];

// ---------------------------------------------------------------- helpers
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function md(text) {
  // tiny, safe markdown: escape first, then **bold**, numbered lists, paragraphs
  const lines = esc(text).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").split("\n");
  let html = "", list = false, para = [];
  const flush = () => { if (para.length) { html += `<p>${para.join("<br>")}</p>`; para = []; } };
  for (const l of lines) {
    const m = l.match(/^\s*\d+\.\s+(.*)$/);
    if (m) { flush(); if (!list) { html += "<ol>"; list = true; } html += `<li>${m[1]}</li>`; continue; }
    if (list) { html += "</ol>"; list = false; }
    if (!l.trim()) flush(); else para.push(l);
  }
  if (list) html += "</ol>";
  flush();
  return html;
}
const rupee = n => "₹" + Number(n).toLocaleString("en-IN");
async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (state.token) headers.Authorization = "Bearer " + state.token;
  const res = await fetch(path, { ...opts, headers });
  if (res.status === 401 && state.token) { logout(); throw new Error("Session expired"); }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : (body.detail?.message || JSON.stringify(body.detail || body)));
  return body;
}
async function* sse(path, body) {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: { "Content-Type": "application/json", Authorization: "Bearer " + state.token },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  const reader = res.body.getReader(); const dec = new TextDecoder(); let buf = "";
  for (;;) {
    const { value, done } = await reader.read(); if (done) return;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
      const data = chunk.split("\n").filter(l => l.startsWith("data: ")).map(l => l.slice(6)).join("\n");
      if (data) { try { yield JSON.parse(data); } catch { /* ignore */ } }
    }
  }
}

// ---------------------------------------------------------------- auth
function fillSelects() {
  document.querySelectorAll(".city-select").forEach(sel => { sel.innerHTML = state.meta.cities.map(c => `<option>${esc(c)}</option>`).join(""); });
  document.querySelectorAll(".allergen-boxes").forEach(box => {
    box.innerHTML = state.meta.allergens.map(a => `<label><input type="checkbox" name="allergens" value="${a}"> ${a.replace("_", " ")}</label>`).join("");
  });
}
function formData(form) {
  const fd = new FormData(form), out = {};
  for (const [k, v] of fd.entries()) { if (k === "allergens") (out.allergens ||= []).push(v); else out[k] = v; }
  out.allergens ||= [];
  if (out.default_budget === "") out.default_budget = null; else if (out.default_budget) out.default_budget = Number(out.default_budget);
  return out;
}
document.querySelectorAll(".tab").forEach(t => t.onclick = () => {
  document.querySelectorAll(".tab").forEach(x => x.classList.toggle("active", x === t));
  $("#login-form").classList.toggle("hidden", t.dataset.tab !== "login");
  $("#signup-form").classList.toggle("hidden", t.dataset.tab !== "signup");
  $("#auth-error").textContent = "";
});
$("#login-form").onsubmit = async e => {
  e.preventDefault();
  try { const r = await api("/api/auth/login", { method: "POST", body: JSON.stringify(formData(e.target)) }); onAuthed(r); }
  catch (err) { $("#auth-error").textContent = err.message; }
};
$("#signup-form").onsubmit = async e => {
  e.preventDefault();
  try { const r = await api("/api/auth/signup", { method: "POST", body: JSON.stringify(formData(e.target)) }); onAuthed(r); }
  catch (err) { $("#auth-error").textContent = err.message; }
};
function onAuthed(r) { state.token = r.token; localStorage.setItem("twg_token", r.token); boot(); }
function logout() {
  if (state.token) fetch("/api/auth/logout", { method: "POST", headers: { Authorization: "Bearer " + state.token } });
  state.token = null; localStorage.removeItem("twg_token"); location.reload();
}
$("#logout-btn").onclick = logout;

// ---------------------------------------------------------------- profile
function renderProfileChip() {
  const p = state.profile;
  const diet = { veg: "Veg", jain: "Jain", eggetarian: "Egg", nonveg: "Non-veg" }[p.diet];
  $("#profile-chip").textContent = `${p.name || "Profile"} · ${p.city} · ${diet}${p.allergens.length ? " · no " + p.allergens.join(", ") : ""}`;
}
$("#profile-btn").onclick = () => {
  const f = $("#profile-form"), p = state.profile;
  f.name.value = p.name; f.city.value = p.city; f.address.value = p.address; f.diet.value = p.diet;
  f.default_budget.value = p.default_budget ?? "";
  f.querySelectorAll("input[name=allergens]").forEach(cb => cb.checked = p.allergens.includes(cb.value));
  $("#profile-dialog").showModal();
};
$("#profile-form").addEventListener("submit", async e => {
  if (e.submitter?.value !== "save") return;
  const body = formData(e.target);
  try { state.profile = await api("/api/profile", { method: "PUT", body: JSON.stringify(body) }); renderProfileChip(); refreshCart(); }
  catch (err) { alert(err.message); }
});

// ---------------------------------------------------------------- connect dialog
$("#connect-btn").onclick = () => {
  const url = location.origin + "/mcp";
  $("#mcp-url").value = url;
  renderConfig(url, $("#mcp-token").value || "<YOUR_TOKEN>");
  $("#connect-dialog").showModal();
};
$("#make-token").onclick = async () => {
  const { token } = await api("/api/auth/mcp-token", { method: "POST" });
  $("#mcp-token").value = token; renderConfig($("#mcp-url").value, token);
};
function renderConfig(url, token) {
  $("#mcp-config").textContent = JSON.stringify({ mcpServers: { twiggy: {
    command: "npx", args: ["-y", "mcp-remote", url, "--header", "Authorization:Bearer ${TWIGGY_TOKEN}"],
    env: { TWIGGY_TOKEN: token } } } }, null, 2);
}

// ---------------------------------------------------------------- cart & orders
function vegMark(t) { return `<span class="veg ${t}" title="${t}"></span>`; }
function renderCart(c) {
  const el = $("#cart");
  if (!c || !c.items?.length) { el.innerHTML = '<p class="muted">Your cart is empty.</p>'; return; }
  el.innerHTML = `<div class="cart-rest">${esc(c.restaurant?.name)}${c.restaurant && !c.restaurant.is_open ? " (closed)" : ""}</div>` +
    c.items.map(l => `<div class="cart-line"><span>${vegMark(l.veg_type)}${esc(l.name)} × ${l.quantity}</span><span>${rupee(l.line_total)}</span>
      <span class="tags">spice ${l.spice_level}/5${l.allergens.length ? " · contains " + esc(l.allergens.join(", ")) : ""}</span></div>`).join("") +
    `<div class="cart-total"><span>Total${c.eta_minutes ? ` · ~${c.eta_minutes} min` : ""}</span><span>${rupee(c.total)}</span></div>` +
    c.warnings.map(w => `<div class="warn">${esc(w)}</div>`).join("");
}
async function refreshCart() { try { renderCart(await api("/api/cart")); } catch { /* ignore */ } }
$("#clear-cart").onclick = async () => renderCart(await api("/api/cart", { method: "DELETE" }));

function renderOrders() {
  const el = $("#orders");
  const list = [...state.orders.values()].sort((a, b) => b.placed_at.localeCompare(a.placed_at)).slice(0, 6);
  if (!list.length) { el.innerHTML = '<p class="muted">No orders yet.</p>'; return; }
  el.innerHTML = list.map(o => {
    const idx = STEPS.indexOf(o.status);
    const steps = STEPS.map((s, i) => `<div class="step ${o.status !== "CANCELLED" && i <= idx ? "done" : ""}" title="${s}"></div>`).join("");
    const label = o.status.replace(/_/g, " ").toLowerCase();
    return `<div class="order ${o.status === "CANCELLED" ? "cancelled" : ""}">
      <div class="order-head"><b>${esc(o.order_id)}</b><span>${rupee(o.total)}</span></div>
      <div class="muted small">${esc(o.restaurant_name)} · ${o.items.map(i => esc(i.name) + " × " + i.quantity).join(", ")}</div>
      <div class="steps">${steps}</div>
      <div class="status">${label}${o.eta_minutes_remaining ? ` · ~${o.eta_minutes_remaining} min` : ""}
        ${o.can_cancel ? `<button class="link" data-cancel="${esc(o.order_id)}">cancel</button>` : ""}</div>
    </div>`;
  }).join("");
  el.querySelectorAll("[data-cancel]").forEach(b => b.onclick = async () => {
    if (!confirm("Cancel this order?")) return;
    try { upsertOrder(await api(`/api/orders/${b.dataset.cancel}/cancel`, { method: "POST" })); } catch (e) { alert(e.message); }
  });
}
function upsertOrder(o, announce = false) {
  const prev = state.orders.get(o.order_id);
  state.orders.set(o.order_id, o); renderOrders();
  if (announce && prev && prev.status !== o.status) {
    addSystem(`${o.order_id}: ${o.status.replace(/_/g, " ").toLowerCase()}${o.status === "DELIVERED" ? " 🎉" : ""}`);
  }
}
async function listenOrders() {
  for (;;) {
    try { for await (const ev of sse("/api/events")) if (ev.type === "order_update") upsertOrder(ev.order, true); }
    catch { /* reconnect */ }
    await new Promise(r => setTimeout(r, 2000));
    if (!state.token) return;
  }
}

// ---------------------------------------------------------------- chat
const messages = $("#messages");
function scrollDown() { messages.scrollTop = messages.scrollHeight; }
function addUser(text) { $(".welcome")?.remove(); const d = document.createElement("div"); d.className = "msg user"; d.textContent = text; messages.append(d); scrollDown(); }
function addSystem(text) { const d = document.createElement("div"); d.className = "msg system"; d.textContent = text; messages.append(d); scrollDown(); }
function addBot() {
  const d = document.createElement("div"); d.className = "msg bot";
  d.innerHTML = '<div class="trace"></div><div class="bubble"></div>';
  messages.append(d); scrollDown(); return d;
}
function previewCard(p) {
  const c = p.cart;
  return `<div class="preview"><h3>Order preview · ${esc(c.restaurant.name)}</h3>
    ${c.items.map(l => `<div class="line"><span>${vegMark(l.veg_type)}${esc(l.name)} × ${l.quantity}</span><span>${rupee(l.line_total)}</span></div>`).join("")}
    ${c.delivery_fee ? `<div class="line"><span>Delivery</span><span>${rupee(c.delivery_fee)}</span></div>` : ""}
    <div class="line total"><span>Total</span><span>${rupee(c.total)}</span></div>
    <div class="meta">Arrives in ~${p.eta_minutes} min · to ${esc(p.deliver_to)}</div>
    <div class="actions"><button class="btn primary" data-say="yes">Yes, place order</button><button class="btn ghost" data-say="no">Not yet</button></div></div>`;
}
async function send(text) {
  if (state.busy || !text.trim()) return;
  state.busy = true; $("#send").disabled = true;
  document.querySelectorAll("[data-say]").forEach(x => x.disabled = true); // older previews are void
  addUser(text);
  const bot = addBot(), trace = $(".trace", bot), bubble = $(".bubble", bot);
  let raw = "", tools = {};
  try {
    for await (const ev of sse("/api/chat", { message: text, conversation_id: state.conv })) {
      if (ev.type === "start") { state.conv = ev.conversation_id; $("#agent-badge").textContent = "agent: " + ev.agent; }
      else if (ev.type === "token") { raw += ev.text; bubble.innerHTML = md(raw); }
      else if (ev.type === "tool_call") {
        const det = document.createElement("details"); det.className = "tool";
        det.innerHTML = `<summary><span class="dot"></span><span class="name">${esc(ev.name)}</span><span class="sum">running…</span></summary><pre>${esc(JSON.stringify(ev.args, null, 1))}</pre>`;
        trace.append(det); tools[ev.id || ev.name + trace.children.length] = det; tools.__last = det;
      } else if (ev.type === "tool_result") {
        const det = tools[ev.id] || tools.__last;
        if (det) { det.classList.add(ev.ok ? "ok" : "err"); $(".sum", det).textContent = `${ev.summary} · ${ev.ms}ms`; }
      } else if (ev.type === "cart") renderCart(ev.cart);
      else if (ev.type === "preview") { bot.insertAdjacentHTML("beforeend", previewCard(ev.preview)); }
      else if (ev.type === "order") upsertOrder(ev.order);
      else if (ev.type === "error") { raw += "\n\n" + ev.message; bubble.innerHTML = md(raw); }
      scrollDown();
    }
  } catch (err) { bubble.innerHTML = md("Sorry, something went wrong: " + err.message); }
  finally {
    state.busy = false; $("#send").disabled = false; $("#input").focus();
    bot.querySelectorAll("[data-say]").forEach(b => b.onclick = () => { bot.querySelectorAll("[data-say]").forEach(x => x.disabled = true); send(b.dataset.say); });
    if (raw.trim()) speakReply(raw);
  }
}
$("#composer").onsubmit = e => { e.preventDefault(); const v = $("#input").value; $("#input").value = ""; send(v); };
document.querySelectorAll(".chip-btn").forEach(b => b.onclick = () => send(b.textContent));

// ---------------------------------------------------------------- voice (speech in & out)
const TTS_KEY = "twg_tts_on";
let ttsOn = false;
try { ttsOn = localStorage.getItem(TTS_KEY) === "1"; } catch {}

function stripMd(s) {
  return String(s || "")
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/\*([^*]+)\*/g, "$1")
    .replace(/^#+\s+/gm, "")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

function speakReply(text) {
  if (!ttsOn || !("speechSynthesis" in window)) return;
  const clean = stripMd(text);
  if (!clean) return;
  try {
    window.speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(clean);
    u.lang = "en-IN";
    const voices = window.speechSynthesis.getVoices ? window.speechSynthesis.getVoices() : [];
    const inVoice = voices.find(v => v.lang && v.lang.toLowerCase().startsWith("en-in"));
    if (inVoice) u.voice = inVoice;
    window.speechSynthesis.speak(u);
  } catch {}
}

function initVoice() {
  const micBtn = $("#mic-btn");
  const ttsBtn = $("#tts-btn");
  if (ttsBtn) {
    if (!("speechSynthesis" in window)) {
      ttsBtn.classList.add("hidden");
    } else {
      const syncTts = () => {
        ttsBtn.classList.toggle("on", ttsOn);
        ttsBtn.setAttribute("aria-pressed", ttsOn ? "true" : "false");
        ttsBtn.textContent = ttsOn ? "🔊" : "🔇";
        ttsBtn.title = ttsOn ? "Voice replies on (click to mute)" : "Read replies aloud";
      };
      syncTts();
      ttsBtn.onclick = () => {
        ttsOn = !ttsOn;
        try { localStorage.setItem(TTS_KEY, ttsOn ? "1" : "0"); } catch {}
        if (!ttsOn) { try { window.speechSynthesis.cancel(); } catch {} }
        syncTts();
      };
    }
  }
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!micBtn) return;
  if (!SR) {
    micBtn.classList.add("hidden");
    return;
  }
  let rec = null, listening = false;
  const setListening = (on) => {
    listening = on;
    micBtn.classList.toggle("listening", on);
    micBtn.setAttribute("aria-pressed", on ? "true" : "false");
    micBtn.title = on ? "Listening… click to stop" : "Speak your order";
  };
  micBtn.onclick = () => {
    if (state.busy) return;
    if (listening && rec) { rec.stop(); return; }
    rec = new SR();
    rec.lang = "en-IN";
    rec.interimResults = true;
    rec.maxAlternatives = 1;
    let finalText = "";
    rec.onstart = () => setListening(true);
    rec.onresult = (e) => {
      let interim = "";
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const t = e.results[i][0]?.transcript || "";
        if (e.results[i].isFinal) finalText += t;
        else interim += t;
      }
      $("#input").value = (finalText + interim).trim();
    };
    rec.onerror = () => setListening(false);
    rec.onend = () => {
      setListening(false);
      const q = finalText.trim();
      if (q) { $("#input").value = ""; send(q); }
    };
    try { rec.start(); } catch { setListening(false); }
  };
}
initVoice();

// ---------------------------------------------------------------- boot
async function boot() {
  state.meta = state.meta || await api("/api/meta");
  fillSelects();
  if (!state.token) { $("#auth").classList.remove("hidden"); $("#app").classList.add("hidden"); return; }
  try { state.profile = await api("/api/profile"); } catch { return; }
  $("#auth").classList.add("hidden"); $("#app").classList.remove("hidden");
  renderProfileChip(); refreshCart();
  const h = await fetch("/healthz").then(r => r.json()); $("#agent-badge").textContent = "agent: " + h.agent;
  (await api("/api/orders")).orders.forEach(o => state.orders.set(o.order_id, o)); renderOrders();
  listenOrders();
  $("#input").focus();
}
boot();
