// Configurações → Instagram: connect each person's own Meta app, by the
// Instagram token (no Facebook Page) or by Facebook Login (Page token). The
// engine never sends a token back; the secret is used once and not kept.

import * as api from "./api.js";
import { el, escapeHtml } from "./shell.js";

const state = { wired: false, method: "instagram", pages: null };

function setError(msg) {
  el("cfg-ig-error").hidden = !msg;
  el("cfg-ig-error").textContent = msg || "";
}

const fmtDate = (iso) => new Date(iso).toLocaleDateString("pt-BR", { dateStyle: "medium" });

function render(a) {
  const on = Boolean(a.connected);
  el("cfg-ig-dot").className = `yt-dot${on ? " ok" : a.needs_reconnect ? " warn" : ""}`;
  let line = "Não conectado";
  if (a.needs_reconnect) line = "O token venceu: gere outro no painel da Meta e conecte de novo";
  else if (on) {
    const who = a.username ? `@${escapeHtml(a.username)}` : "conta conectada";
    line = a.method === "facebook"
      ? `Conectado como ${who}${a.page ? ` (Página ${escapeHtml(a.page)})` : ""}`
      : `Conectado como ${who}${a.expires_at ? ` · token renovado sozinho, vale até ${fmtDate(a.expires_at)}` : ""}`;
  }
  el("cfg-ig-status").innerHTML = line;
  el("btn-cfg-ig-off").hidden = !on && !a.needs_reconnect;
  el("cfg-ig-connect").hidden = on;
}

function pickMethod(method) {
  state.method = method;
  for (const b of document.querySelectorAll("[data-ig-method]")) b.classList.toggle("on", b.dataset.igMethod === method);
  for (const p of document.querySelectorAll("[data-ig-panel]")) p.hidden = p.dataset.igPanel !== method;
  setError("");
}

async function load() {
  try { render(await api.instagramAccount()); } catch (err) { setError(String(err.message || err)); }
}

async function connectToken() {
  setError("");
  const token = el("cfg-ig-token").value.trim();
  el("btn-cfg-ig-token").disabled = true;
  try {
    render(await api.connectInstagram(token));
    el("cfg-ig-token").value = "";
  } catch (err) { setError(String(err.message || err)); }
  el("btn-cfg-ig-token").disabled = false;
}

async function connectFacebook() {
  setError("");
  const body = {
    app_id: el("cfg-ig-app").value.trim(),
    app_secret: el("cfg-ig-secret").value.trim(),
    user_token: el("cfg-ig-user-token").value.trim(),
    page_id: state.pages ? el("cfg-ig-page").value : null,
  };
  el("btn-cfg-ig-fb").disabled = true;
  try {
    const res = await api.connectInstagramFacebook(body);
    if (res.pages) {
      // More than one Page has an Instagram: pick one and connect again.
      state.pages = res.pages;
      el("cfg-ig-page").innerHTML = res.pages
        .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name || p.id)} · @${escapeHtml(p.username || "?")}</option>`)
        .join("");
      el("cfg-ig-pages").hidden = false;
      setError("Mais de uma Página tem Instagram: escolha qual e clique em Conectar de novo.");
    } else {
      state.pages = null;
      el("cfg-ig-pages").hidden = true;
      for (const id of ["cfg-ig-secret", "cfg-ig-user-token"]) el(id).value = "";
      render(res);
    }
  } catch (err) { setError(String(err.message || err)); }
  el("btn-cfg-ig-fb").disabled = false;
}

function wire() {
  el("cfg-ig-method").addEventListener("click", (e) => {
    const b = e.target.closest("[data-ig-method]");
    if (b) pickMethod(b.dataset.igMethod);
  });
  el("btn-cfg-ig-token").addEventListener("click", connectToken);
  el("cfg-ig-token").addEventListener("keydown", (e) => { if (e.key === "Enter") connectToken(); });
  el("btn-cfg-ig-fb").addEventListener("click", connectFacebook);
  el("btn-cfg-ig-off").addEventListener("click", async () => {
    setError("");
    try { render(await api.disconnectInstagram()); } catch (err) { setError(String(err.message || err)); }
  });
  // The guide's links open in the browser (the webview won't).
  el("cfg-ig-card").addEventListener("click", (e) => {
    const a = e.target.closest("[data-docs]");
    if (!a) return;
    e.preventDefault();
    api.openUrl(a.dataset.docs).catch((err) => setError(String(err.message || err)));
  });
}

export function mountInstagramSettings() {
  if (!state.wired) { wire(); state.wired = true; }
  setError("");
  load();
}

/** "Abrir Configurações" from the Publicar card: lands on the Instagram card. */
export function openInstagramSettings() {
  location.hash = "#/config";
  setTimeout(() => el("cfg-ig-card")?.scrollIntoView({ behavior: "smooth", block: "start" }), 300);
}
