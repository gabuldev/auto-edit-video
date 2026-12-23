// Publicar no Instagram — o card da tela Resultado, ao lado do YouTube. Reel
// normal ou Reel de teste (só quem não te segue vê; promove manual ou
// automático), com a legenda que o stage metadata gerou e progresso por SSE.

import * as api from "./api.js";
import { el, escapeHtml } from "./shell.js";
import { openInstagramSettings } from "./settings-ig.js";

const state = { id: null, data: null, stream: null, again: false, wired: false };

const fmt = (iso) => new Date(iso).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
const TRIAL_LABEL = { manual: "Reel de teste (você promove)", auto: "Reel de teste (promove sozinho)" };

function setError(msg) {
  el("ig-error").hidden = !msg;
  el("ig-error").textContent = msg || "";
}

function show({ connect = false, form = false, progress = false } = {}) {
  el("ig-connect").hidden = !connect;
  el("ig-form").hidden = !form;
  el("ig-progress").hidden = !progress;
}

function historyHTML(items) {
  return items.slice().reverse().map((p) => {
    const kind = p.trial && p.trial !== "off"
      ? `<span class="pub-tag trial">${escapeHtml(TRIAL_LABEL[p.trial] || "Reel de teste")}</span>`
      : `<span class="pub-tag published">Reel publicado</span>`;
    const sub = [p.published_at ? `Publicado em ${fmt(p.published_at)}` : "", p.username ? `@${escapeHtml(p.username)}` : ""]
      .filter(Boolean).join(" · ");
    const caption = (p.caption || "").split("\n")[0] || p.media_id;
    return `
    <div class="pub-item">
      <div class="pub-item-main">
        <div class="pub-item-title" title="${escapeHtml(p.caption || "")}">${escapeHtml(caption)}</div>
        <div class="pub-tags">${kind}</div>
        ${sub ? `<div class="pub-item-sub">${sub}</div>` : ""}
      </div>
      ${p.permalink ? `<div class="pub-item-acts"><button class="btn btn-primary" type="button" data-url="${escapeHtml(p.permalink)}">Ver no Instagram</button></div>` : ""}
    </div>`;
  }).join("");
}

const trialValue = () => document.querySelector('input[name="ig-trial"]:checked')?.value || "off";

function syncForm() {
  const ig = state.data?.instagram || {};
  const max = ig.limits?.caption || 2200;
  const text = el("ig-caption").value;
  const tags = (text.match(/#/g) || []).length;
  el("ig-caption-count").textContent = `${text.length}/${max}${tags ? ` · ${tags}/${ig.limits?.hashtags || 30} hashtags` : ""}`;
  const over = text.length > max || tags > (ig.limits?.hashtags || 30);
  el("ig-caption-count").classList.toggle("over", over);
  const trial = trialValue();
  el("ig-feed-row").hidden = trial !== "off";
  const notes = [];
  if (trial !== "off") notes.push("O Reel de teste não aparece no seu perfil nem pros seguidores até ser promovido.");
  if (ig.account?.method !== "facebook" || trial !== "off") {
    notes.push(ig.account?.cloudflared
      ? "O Instagram baixa o vídeo de um link temporário que fecha assim que ele termina."
      : "O Instagram baixa o vídeo de um link temporário (na primeira vez, o Auto-Edit baixa o cloudflared, ~30 MB).");
  }
  if (state.data?.type !== "short" && state.data?.thumbnail) notes.push("A thumbnail escolhida vai como capa.");
  el("ig-note").textContent = notes.join(" ");
  el("btn-ig-publish").disabled = over;
}

function render(d) {
  state.data = d;
  const ig = d.instagram;
  el("ig-card").hidden = !d.eligible || !ig;
  if (!d.eligible || !ig) return;
  const a = ig.account || {};
  el("ig-account").innerHTML = a.connected
    ? `Conectado como @${escapeHtml(a.username || "?")}`
    : a.needs_reconnect ? "O token venceu: conecte de novo em Configurações" : "Instagram não conectado";
  const published = ig.published || [];
  el("ig-history").hidden = published.length === 0;
  el("ig-history").innerHTML = historyHTML(published);

  if (ig.job?.status === "running") {
    show({ progress: true });
    el("ig-again").hidden = true;
    openStream();
    return;
  }
  if (!a.connected) {
    el("ig-again").hidden = true;
    show({ connect: true });
    return;
  }
  if (ig.problem) {
    el("ig-again").hidden = true;
    show();
    setError(ig.problem);
    return;
  }
  const showForm = published.length === 0 || state.again;
  el("ig-again").hidden = showForm;
  show({ form: showForm });
  el("btn-ig-cancel").hidden = published.length === 0;
  if (showForm && el("ig-caption").dataset.filledFor !== state.id) {
    el("ig-caption").value = ig.defaults?.caption || "";
    for (const r of document.querySelectorAll('input[name="ig-trial"]')) r.checked = r.value === "off";
    el("ig-feed").checked = ig.defaults?.share_to_feed !== false;
    el("ig-caption").dataset.filledFor = state.id;
  }
  syncForm();
}

async function load() {
  try { render(await api.publishState(state.id)); } catch { el("ig-card").hidden = true; }
}

function setProgress(pct) {
  el("ig-bar").style.transform = `scaleX(${pct / 100})`;
  el("ig-pct").textContent = `${pct}%`;
}

function openStream() {
  if (state.stream) return;
  let es;
  try { es = api.videoEvents(state.id); } catch { return; }
  state.stream = es;
  es.onmessage = (m) => {
    let ev; try { ev = JSON.parse(m.data); } catch { return; }
    if (ev.type === "progress") setProgress(ev.pct);
    else if (ev.type === "log") el("ig-step").textContent = ev.line;
    else if (ev.type === "done") { closeStream(); state.again = false; load(); }
    else if (ev.type === "error") {
      closeStream();
      setError(String(ev.message || "a publicação falhou").replace(/^PublishError: /, ""));
      load();
    }
  };
  es.onerror = () => { closeStream(); load(); };
}

function closeStream() {
  state.stream?.close();
  state.stream = null;
}

async function publish() {
  setError("");
  const trial = trialValue();
  const payload = {
    caption: el("ig-caption").value.trim(),
    trial,
    share_to_feed: trial === "off" && el("ig-feed").checked,
    force: (state.data?.instagram?.published || []).length > 0,
  };
  el("btn-ig-publish").disabled = true;
  try {
    await api.publishInstagram(state.id, payload);
    setProgress(0);
    el("ig-step").textContent = "";
    show({ progress: true });
    openStream();
  } catch (err) {
    setError(String(err.message || err));
    el("btn-ig-publish").disabled = false;
  }
}

function wire() {
  el("btn-ig-setup").addEventListener("click", openInstagramSettings);
  el("btn-ig-publish").addEventListener("click", publish);
  el("ig-caption").addEventListener("input", syncForm);
  el("ig-kind").addEventListener("change", syncForm);
  el("btn-ig-again").addEventListener("click", () => {
    state.again = true;
    el("ig-caption").dataset.filledFor = "";
    render(state.data);
  });
  el("btn-ig-cancel").addEventListener("click", () => {
    state.again = false;
    setError("");
    render(state.data);
  });
  el("ig-history").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-url]");
    if (b) api.openUrl(b.dataset.url).catch((err) => setError(String(err.message || err)));
  });
}

export function mountPublishInstagram(id) {
  if (!state.wired) { wire(); state.wired = true; }
  if (state.id !== id) { state.again = false; el("ig-caption").dataset.filledFor = ""; }
  state.id = id;
  el("ig-card").hidden = true;
  setError("");
  load();
}

export function unmountPublishInstagram() {
  closeStream();
}
