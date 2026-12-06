// Shared helpers and navigation for every page.
// Read-only mode (family members who only read the shared library): asked once, synchronously, so that every script
// below and the pages themselves already know it. The server refuses the changes anyway; this only hides the tools.
window.READ_ONLY = false;
try {
  const ask = new XMLHttpRequest();
  ask.open("GET", "/api/mode", false); ask.send();
  window.READ_ONLY = JSON.parse(ask.responseText).read_only === true;
} catch { /* the page then behaves as the editable one */ }
document.documentElement.classList.toggle("ro", window.READ_ONLY);
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const size = (b) => (b > 1e6 ? (b / 1e6).toFixed(1) + " Mo" : Math.max(1, Math.round(b / 1e3)) + " Ko");
const nf = new Intl.NumberFormat("fr-FR");

async function api(path, opts) {
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : r.statusText), { status: r.status });
  return data;
}
const post = (path, body) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) });

// One colour per top-level shelf: the "spine" of each book.
const SHELF_COLORS = {
  Romans: "#3b4ba8", Informatique: "#13766f", "Electronique-Electrotechnique": "#9a5f10", "Mecanique-Usinage": "#6b5b49",
  Sciences: "#7b3f8c", "Sante-Bien-etre": "#4d7a2c", Sport: "#b4431f", Revues: "#727720", Auto: "#4b5563",
  Bricolage: "#7a5f38", Pedagogie: "#236f98", Loisirs: "#b03a6e", Documentation: "#56676f", Articles: "#a3447a",
  "Mes-livres": "#7a3b2e", BD: "#c0392b",
};
const shelf = (category) => (category || "").split("/")[0];
const shelfColor = (category) => SHELF_COLORS[shelf(category)] || "#8a9494";
const LABELS = {
  "A-classer": "À classer", "Genre-a-definir": "Genre à définir", "Sante-Bien-etre": "Santé et bien-être",
  "Electronique-Electrotechnique": "Électronique et électrotechnique", "Mecanique-Usinage": "Mécanique et usinage",
  Pedagogie: "Pédagogie", "Techniques-ingenieur": "Techniques de l'ingénieur", Speleologie: "Spéléologie",
  "Bases-de-donnees": "Bases de données", "Linux-Systeme-Embarque": "Linux et embarqué", "IA-Data": "IA et données",
  Securite: "Sécurité", "Bandes-dessinees": "Bandes dessinées", "Litterature-generale": "Littérature générale",
  "Policier-Thriller": "Policier et thriller", "Fantastique-Horreur": "Fantastique et horreur", "Jeux-de-role": "Jeux de rôle",
  "fondations-avant-2020": "Fondations (avant 2020)", "lois-d-echelle-et-modeles-fondateurs": "Lois d'échelle et modèles fondateurs",
  "bloc-transformer-moderne": "Bloc Transformer moderne", "attention-et-contexte-long": "Attention et contexte long",
  "ssm-attention-lineaire-hybrides": "SSM, attention linéaire, hybrides", "melanges-d-experts": "Mélanges d'experts",
  "efficacite-quantification-inference": "Efficacité, quantification, inférence", "donnees-et-pre-entrainement": "Données et pré-entraînement",
  "optimisation-de-l-entrainement": "Optimisation de l'entraînement", "alignement-et-preferences": "Alignement et préférences",
  "raisonnement-et-calcul-au-test": "Raisonnement et calcul au test", "agents-outils-et-rag": "Agents, outils et RAG",
  "multimodal-et-modeles-du-monde": "Multimodal et modèles du monde", "evaluation-et-benchmarks": "Évaluation et benchmarks",
  "securite-et-interpretabilite": "Sécurité et interprétabilité", "rapports-techniques-des-modeles": "Rapports techniques des modèles",
  "vers-l-agi-et-auto-amelioration": "Vers l'AGI et auto-amélioration",
  "Manuels-constructeurs": "Manuels constructeurs", "Mes-livres": "Mes livres", Mecanique: "Mécanique", Electronique: "Électronique", IA: "Intelligence artificielle", Sante: "Santé",
};
const label = (seg) => LABELS[seg.replace(/^_/, "")] || seg.replace(/^_/, "").replace(/-/g, " ");
const crumb = (category) => (category || "").split("/").map(label).join(" › ");
const styleVar = (category) => `style="--c:${shelfColor(category)}"`;

// "papier" / "souhaité" chips, shown next to the format chips (pdf, epub...)
const reworkChip = (w) => (w.rework ? `<span class="fmt rework" title="Marqué à retravailler (réparation, orthographe)">à retravailler</span>` : "");
const diffChip = (w) => (w.meta_diff ? `<span class="fmt differ" title="Les métadonnées écrites dans l'EPUB ne sont pas identiques à celles de la bibliothèque : ouvrez la fiche pour voir lesquelles.">différent</span>` : "");
const paperChip = (w) => reworkChip(w) + diffChip(w) + (w.wish ? `<span class="fmt wish" title="Souhaité, pas encore acheté">souhaité</span>` : w.paper ? `<span class="fmt paper" title="Je l'ai en papier${w.paper_location ? " : " + esc(w.paper_location) : ""}">papier</span>` : "");

// A cover: the real image when there is one, a typographic cover in the shelf colour underneath otherwise.
// The URL carries a fingerprint of the file the cover comes from: work ids change when the database is
// rebuilt, and a browser must never show the cached cover of another book under a recycled id.
const coverKey = (w) => {
  const rank = { ".epub": 0, ".pdf": 1 };
  const f = [...(w.files || [])].sort((a, b) => (rank[a.ext] ?? 2) - (rank[b.ext] ?? 2))[0];
  return f && f.sha1 ? f.sha1.slice(0, 12) : "none";
};
const coverBox = (w) => `<div class="cover" ${styleVar(w.category)}>
  <div class="typo"><b>${esc(w.title)}</b><span>${esc(w.author || "")}</span></div>
  <img data-cover="/api/cover/${w.id}?k=${coverKey(w)}" alt="" decoding="async"></div>`;


// ---- Cover images: asked a few at a time, nearest to the screen first, abandoned when their card goes away ----
// A cover not prepared yet is made from the book file (slow on a cloud folder); asking for dozens at once would keep the
// next search waiting behind them, since the window opens only a few connections to its server.
const coverLoader = (() => {
  const MAX_AT_ONCE = 3, queue = [], loading = new Set();
  const finish = (img) => { loading.delete(img); pump(); };
  function pump() {
    while (loading.size < MAX_AT_ONCE && queue.length) {
      const img = queue.shift();
      if (!img.isConnected) continue;
      loading.add(img);
      img.addEventListener("load", () => { img.dataset.state = "done"; io.unobserve(img); finish(img); }, { once: true });
      img.addEventListener("error", () => { img.remove(); finish(img); }, { once: true });  // no cover: the typographic one stays
      img.src = img.dataset.cover;
    }
  }
  const abandon = (img) => {
    io.unobserve(img);
    const i = queue.indexOf(img); if (i >= 0) queue.splice(i, 1);
    if (loading.has(img)) { img.removeAttribute("src"); finish(img); }  // stops the transfer
  };
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      const img = e.target;
      if (img.dataset.state === "done") continue;
      if (e.isIntersecting) { if (!queue.includes(img) && !loading.has(img)) queue.push(img); }
      else { const i = queue.indexOf(img); if (i >= 0) queue.splice(i, 1); }  // scrolled past before its turn
    }
    pump();
  }, { rootMargin: "300px" });
  const watch = (root) => {
    const found = root.nodeType === 1 && root.matches("img[data-cover]") ? [root] : [...(root.querySelectorAll ? root.querySelectorAll("img[data-cover]") : [])];
    found.forEach((img) => { if (!img.dataset.watched) { img.dataset.watched = "1"; io.observe(img); } });
  };
  const unwatch = (root) => {
    const found = root.nodeType === 1 && root.matches("img[data-cover]") ? [root] : [...(root.querySelectorAll ? root.querySelectorAll("img[data-cover]") : [])];
    found.forEach(abandon);
  };
  new MutationObserver((muts) => muts.forEach((m) => { m.removedNodes.forEach(unwatch); m.addedNodes.forEach(watch); }))
    .observe(document.documentElement, { childList: true, subtree: true });
  document.addEventListener("DOMContentLoaded", () => watch(document.body));
  return { pending: () => queue.length + loading.size };
})();

// Several covers piled up: a series or an author. `covers` are works as the book grid knows them.
const stackBox = (covers, count, unit = "") => `<div class="stack">${covers.slice(0, 3).map(coverBox).join("")}<span class="count-badge num">${count}${unit ? " " + unit : ""}</span></div>`;
const gridObserver = (load) => {
  const io = new IntersectionObserver((es) => es.some((e) => e.isIntersecting) && load(), { rootMargin: "600px" });
  io.observe($("#sentinel"));
};

const NAV = [
  ["home", "/", "Rayons"],
  ["livres", "/livres", "Tous les livres"],
  ["series", "/series", "Séries"],
  ["auteurs", "/auteurs", "Auteurs"],
  ["classement", "/classement", "Classer", "classify"],
  ["chercher", "/chercher", "Chercher sur un disque"],
  ["web", "/web", "Chercher sur le web"],
  ["import", "/import", "Importer"],
  ["metadonnees", "/metadonnees", "Métadonnées des EPUB"],
  ["renommage", "/renommage", "Noms des fichiers"],
  ["formats", "/formats", "Formats de livres"],
  ["enrichissement", "/enrichissement", "Compléter", "enrich"],
  ["ia", "/ia", "Suggestions IA"],
  ["traduction", "/traduction", "Traduction"],
  ["articles", "/articles", "Articles"],
  ["lot", "/lot", "Modifier en masse"],
  ["tri", "/tri", "Tri des doublons"],
  ["doublons", "/doublons", "Doublons (listes)"],
  ["sources", "/sources", "Sources web"],
  ["reglages", "/reglages", "Réglages"],
];

const READ_ONLY_NAV = ["home", "livres", "series", "auteurs", "web", "reglages"];

async function renderNav() {
  const page = document.body.dataset.page;
  // The desktop window has no browser "back" button: this one returns to the page you came from.
  $("#nav").innerHTML =
    `<button type="button" class="navback" id="nav-back" title="Revenir à la page précédente (⌫ ou Alt + flèche gauche)">← Retour</button>` +
    `<div class="brand">Bibliothèque<small>de Cédric</small></div>` +
    NAV.filter(([id]) => !window.READ_ONLY || READ_ONLY_NAV.includes(id)).map(([id, href, label]) => `<a href="${href}" ${id === page ? 'aria-current="page"' : ""}><span>${label}</span><span class="count num" data-count="${id}"></span></a>`).join("") +
    `<div class="version" id="version" title="Version de l'application"></div>`;
  api("/api/version").then((v) => {
    $("#version").textContent = `Bibliothèque ${v.version}`;
    if (!/\d\.\d/.test(document.title)) document.title += ` · ${v.version}`;
  }).catch(() => {});
  if (window.READ_ONLY) { $("#nav").insertAdjacentHTML("beforeend", `<div class="small muted" style="padding:6px 14px">Lecture seule</div>`); syncBanner(); return; }
  try {
    const c = await api("/api/classify/summary");
    setCount("classement", c.genre_undefined + c.unsorted);
    const e = await api("/api/enrich/status");
    setCount("enrichissement", e.stored.proposed || 0);
  } catch { /* counters are optional */ }
  syncBanner();
}
async function syncBanner(tries = 12) {
  try {
    const s = await api("/api/backup/status");
    // the check runs in the background after the server opened: ask again until it has an answer
    if (s.status === "unknown" && tries > 0) return void setTimeout(() => syncBanner(tries - 1), 5000);
    if (!["conflict", "restored"].includes(s.status)) return;
    const bar = document.createElement("div");
    bar.style.cssText = "padding:10px 16px;background:#fff3cd;color:#533f03;border-bottom:1px solid #e0c36a;font-size:14px";
    if (s.status === "restored") {
      bar.innerHTML = `Base mise à jour depuis Dropbox (modifiée sur une autre machine). <button id="reload">Recharger la page</button>`;
      bar.querySelector("#reload").addEventListener("click", () => location.reload());
    } else {
      bar.innerHTML = `La base a été modifiée sur une autre machine (${s.host}) et ici aussi. Rien n'est écrasé. ` +
        `<button id="take">Reprendre l'autre</button> <button id="keep">Garder la mienne</button>`;
    }
    document.body.prepend(bar);
    $("#take")?.addEventListener("click", async () => {
      if (!confirm("Remplacer la base de cette machine par celle de l'autre ? La vôtre est gardée dans data/backup.")) return;
      const r = await api("/api/backup/take-remote", { method: "POST" });
      bar.textContent = r.message;
    });
    $("#keep")?.addEventListener("click", async () => { await api("/api/backup/keep-mine", { method: "POST" }); bar.remove(); });
  } catch { /* the banner is optional */ }
}
function setCount(id, n) {
  const el = $(`[data-count="${id}"]`);
  if (el) el.textContent = n ? nf.format(n) : "";
}

// Opens a book file with the macOS default reader.
async function openFile(id) {
  try { await post("/api/open/" + id); } catch (e) { alert(e.message); }
}

// A short message at the bottom of the window (the window has no usable alert()). Not called toast(): atelier.html has its own.
function flash(text) {
  let el = $("#flash");
  if (!el) { el = document.createElement("div"); el.id = "flash"; el.setAttribute("role", "status"); document.body.appendChild(el); }
  el.textContent = text; el.classList.add("show");
  clearTimeout(flash.t); flash.t = setTimeout(() => el.classList.remove("show"), 4500);
}
// Anything with data-reveal="<file id>" shows that file's place on the disk.
async function revealFile(id) {
  try { const r = await post("/api/reveal/" + id); if (!r.file) flash("Le fichier n'est pas là : son dossier est ouvert à la place."); }
  catch (e) { flash(e.message); }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-reveal]");
  if (b) { e.preventDefault(); e.stopPropagation(); revealFile(b.dataset.reveal); }
}, true);

document.addEventListener("DOMContentLoaded", renderNav);
// Coming back with "Retour" (or the browser's own back) may show a copy of the page kept in memory, built before the
// last edit: reload it, so a book removed from a series, a corrected author... are shown as they now are.
window.addEventListener("pageshow", (e) => { if (e.persisted) location.reload(); });
function appGoBack(fallback = "/livres") {
  let internal = false;
  try { internal = !!document.referrer && new URL(document.referrer).origin === location.origin; } catch { /* initial app screen */ }
  if (history.length > 1 && internal) history.back();
  else location.assign(fallback);
}
document.addEventListener("click", (e) => { if (e.target.closest("#nav-back")) appGoBack(); });
document.addEventListener("keydown", (e) => {
  if (e.defaultPrevented || e.target.closest("input, textarea, select, [contenteditable]")) return;
  if ((e.altKey && e.key === "ArrowLeft") || (e.key === "Backspace" && !location.pathname.startsWith("/tri"))) { e.preventDefault(); appGoBack(); }
});

// ---- Selection of books from any page (kept in the browser, shared by all pages) ----
const SEL_KEY = "bib-selection";
const selection = {
  ids() { try { return JSON.parse(localStorage.getItem(SEL_KEY) || "[]"); } catch { return []; } },
  save(ids) { try { localStorage.setItem(SEL_KEY, JSON.stringify(ids)); } catch { /* storage may be blocked */ } },
  has(id) { return this.ids().includes(+id); },
  toggle(id) {
    const ids = this.ids(), i = ids.indexOf(+id);
    if (i < 0) ids.push(+id); else ids.splice(i, 1);
    this.save(ids); return i < 0;
  },
  clear() { this.save([]); },
};
// A tick box to put inside a book card (a book is identified by its work id).
const tick = (w) => `<span class="tick ${selection.has(w.id) ? "on" : ""}" data-sel="${w.id}" role="checkbox" aria-checked="${selection.has(w.id)}" aria-label="Sélectionner ${esc(w.title)}" title="Sélectionner (fusionner des doublons, envoyer vers une liseuse)"></span>`;


// ---- AI assistant (Claude Haiku): the cost is worked out and shown before every request, nothing is applied unasked ----
const aiUsd = (v) => v.toLocaleString("fr-FR", { minimumFractionDigits: 4, maximumFractionDigits: 4 }) + " $";
const AI_ACTIONS = {
  names: ["Nettoyer titres et auteurs", "Sépare le titre, l'auteur, la série et le tome écrits dans le nom du fichier."],
  series: ["Trouver les séries et les tomes", "Repère les livres qui font partie d'une série et leur numéro."],
  classify: ["Ranger dans une catégorie", "Propose la catégorie de la bibliothèque la plus juste."],
  titlepage: ["Lire la page de titre", "Envoie les deux premières pages de chaque livre (en texte, ou en image pour un scan) sans l'ouvrir : trouve éditeur, année, ISBN, série. 40 livres au plus, un peu plus cher."],
};
const SCOPES = { unknown_authors: "les livres sans auteur", unsorted: "les livres non classés", no_series: "les livres sans série" };
function openAiDialog(opts = {}) {
  let dlg = $("#ai-batch");
  if (!dlg) { dlg = document.createElement("dialog"); dlg.id = "ai-batch"; dlg.className = "aid"; document.body.appendChild(dlg); }
  const st = { feature: opts.feature || "names", limit: opts.limit || 300, max: 0, busy: false, timer: null };
  const body = () => (opts.work_ids && opts.work_ids.length ? { work_ids: opts.work_ids.slice(0, 2000) } : { scope: opts.scope, limit: st.limit });
  const who = opts.work_ids && opts.work_ids.length
    ? `<b>${opts.work_ids.length}</b> livre${opts.work_ids.length > 1 ? "s" : ""} sélectionné${opts.work_ids.length > 1 ? "s" : ""}`
    : `${SCOPES[opts.scope] || "des livres"}, <select id="aid-limit" aria-label="Nombre maximum de livres">${[100, 300, 1000, 2000].map((n) => `<option ${n === st.limit ? "selected" : ""}>${n}</option>`).join("")}</select> au plus`;
  dlg.innerHTML = `<h2>Demander à l'IA</h2>
    <p class="small muted">Les titres, auteurs et noms de fichiers sont envoyés à Anthropic (modèle Haiku). Rien n'est modifié sans votre accord : les réponses arrivent dans « Suggestions IA ».</p>
    <p>${who}</p>
    <div class="aid-actions" role="radiogroup" aria-label="Action">${Object.entries(AI_ACTIONS).map(([k, [label, help]]) =>
      `<label class="aid-opt"><input type="radio" name="aid-f" value="${k}" ${k === st.feature ? "checked" : ""} ${k === "titlepage" && !(opts.work_ids && opts.work_ids.length) ? "disabled" : ""}><span><b>${label}</b><br><span class="small muted">${help}</span></span></label>`).join("")}</div>
    <div class="aid-cost" id="aid-cost" role="status">Calcul du coût…</div>
    <div class="aid-btns"><button class="btn" id="aid-stop" hidden>Arrêter</button><button class="btn primary" id="aid-go" disabled>Lancer</button><button class="btn" id="aid-close">Fermer</button></div>`;
  const cost = $("#aid-cost", dlg), go = $("#aid-go", dlg), stop = $("#aid-stop", dlg);
  stop.onclick = async () => { stop.disabled = true; stop.textContent = "Arrêt en cours…"; try { await post("/api/ai/cancel"); } catch { /* the loop below reports the end */ } };
  async function estimate() {
    go.disabled = true; cost.textContent = "Calcul du coût…";
    try {
      const r = await post(`/api/ai/batch/${st.feature}/estimate`, body());
      st.max = r.cost.usd;
      cost.innerHTML = `Coût estimé : <b>≈ ${aiUsd(r.cost.usd)}</b> <span class="small muted">(${r.books} livre${r.books > 1 ? "s" : ""}, ${r.requests} envoi${r.requests > 1 ? "s" : ""})</span>`
        + (r.skipped && r.skipped.length ? `<br><span class="small muted" title="${esc(r.skipped.join("\n"))}">${r.skipped.length} livre${r.skipped.length > 1 ? "s" : ""} ne peu${r.skipped.length > 1 ? "vent" : "t"} pas être lu${r.skipped.length > 1 ? "s" : ""} et ${r.skipped.length > 1 ? "sont" : "est"} laissé${r.skipped.length > 1 ? "s" : ""} de côté (survolez pour la liste).</span>` : "");
      go.textContent = `Lancer pour ≈ ${aiUsd(r.cost.usd)}`;
      go.disabled = !r.key_set;
      if (!r.key_set) cost.innerHTML += `<br><span class="warn">Aucune clé Anthropic : ajoutez-la dans <a href="/reglages">Réglages</a>.</span>`;
    } catch (e) { cost.innerHTML = `<span class="warn">${esc(e.message)}</span>`; go.textContent = "Lancer"; }
  }
  $$("input[name=aid-f]", dlg).forEach((r) => (r.onchange = () => { st.feature = r.value; estimate(); }));
  const limit = $("#aid-limit", dlg); if (limit) limit.onchange = () => { st.limit = +limit.value; estimate(); };
  $("#aid-close", dlg).onclick = () => dlg.close();
  go.onclick = async () => {
    st.busy = true; go.disabled = true; $$("input,select", dlg).forEach((x) => (x.disabled = true));
    try {
      await post(`/api/ai/batch/${st.feature}`, { ...body(), max_usd: st.max });
      stop.hidden = false;
      for (;;) {
        await new Promise((r) => setTimeout(r, 1000));
        const j = await api("/api/ai/job");
        if (j.running) { cost.innerHTML = `Envoi ${j.done} sur ${j.total}… coût réel ≈ <b>${aiUsd((j.cost && j.cost.usd) || 0)}</b>`; continue; }
        if (j.error) throw new Error(j.error);
        const r = j.result; stop.hidden = true;
        cost.innerHTML = `Terminé : <b>${r.suggestions}</b> suggestion${r.suggestions > 1 ? "s" : ""} sur ${r.books} livres. Coût réel : <b>${aiUsd(r.cost.usd)}</b>.${r.stopped ? `<br><span class="warn">${esc(r.stopped)}</span>` : ""}`;
        go.textContent = "Voir les suggestions"; go.disabled = false;
        go.onclick = () => { location.href = "/ia?feature=" + st.feature; };
        if (typeof window.onAiDone === "function") window.onAiDone(st.feature);
        break;
      }
    } catch (e) {
      cost.innerHTML = `<span class="warn">${esc(e.message)}</span>`;
      stop.hidden = true; $$("input,select", dlg).forEach((x) => (x.disabled = false)); go.disabled = false; go.textContent = "Réessayer"; go.onclick = () => estimate();
    }
  };
  dlg.showModal(); estimate();
}


// A one-question version of the assistant: announce the cost, run once confirmed, show the outcome.
//   estimate() -> { usd, detail, key_set }   run(max_usd) -> result   done(result) -> HTML
function aiConfirm({ title, intro, estimate, run, done, after }) {
  let dlg = $("#ai-confirm");
  if (!dlg) { dlg = document.createElement("dialog"); dlg.id = "ai-confirm"; dlg.className = "aid"; document.body.appendChild(dlg); }
  dlg.innerHTML = `<h2>${esc(title)}</h2><p class="small muted">${esc(intro)}</p>
    <div class="aid-cost" id="aic-cost" role="status">Calcul du coût…</div>
    <div class="aid-btns"><button class="btn primary" id="aic-go" disabled>Lancer</button><button class="btn" id="aic-close">Fermer</button></div>`;
  const cost = $("#aic-cost", dlg), go = $("#aic-go", dlg);
  let max = 0;
  $("#aic-close", dlg).onclick = () => dlg.close();
  go.onclick = async () => {
    go.disabled = true; cost.textContent = "Envoi à l'IA…";
    try {
      const r = await run(max);
      cost.innerHTML = done(r); go.hidden = true;
      if (after) after(r);
    } catch (e) { cost.innerHTML = `<span class="warn">${esc(e.message)}</span>`; go.disabled = false; go.textContent = "Réessayer"; }
  };
  dlg.showModal();
  estimate().then((r) => {
    max = r.usd;
    cost.innerHTML = `Coût estimé : <b>≈ ${aiUsd(r.usd)}</b> <span class="small muted">(${esc(r.detail)})</span>`;
    go.textContent = `Lancer pour ≈ ${aiUsd(r.usd)}`; go.disabled = !r.key_set;
    if (!r.key_set) cost.innerHTML += `<br><span class="warn">Aucune clé Anthropic : ajoutez-la dans <a href="/reglages">Réglages</a>.</span>`;
  }).catch((e) => { cost.innerHTML = `<span class="warn">${esc(e.message)}</span>`; });
}

// Look the chosen books up again in the public catalogues; the proposals are then reviewed on the enrichment page.
const consolidation = { running: false, text: "", link: "", label: "Recherche", done: 0, total: 0, current: "", ids: null, stopping: false };
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
let following = false;
// Follow the search running on the server (started here, from another page, or earlier): progress, book in hand, stop button.
async function followJob() {
  if (following) return;
  following = true;
  try {
    for (;;) {
      const st = await api("/api/enrich/status");
      if (!st.running) {
        const done = consolidation.running;
        consolidation.running = false; consolidation.current = "";
        if (st.error) consolidation.text = "Échec : " + st.error;
        else if (consolidation.stopping) { consolidation.text = `Recherche arrêtée après ${st.done} livre${st.done > 1 ? "s" : ""}.`; consolidation.link = "/enrichissement"; }
        else if (done && consolidation.ids) { location.href = "/enrichissement?ids=" + consolidation.ids.join(","); return; }
        else if (done) { consolidation.text = "Recherche terminée."; consolidation.link = "/enrichissement"; }
        consolidation.stopping = false; consolidation.ids = null;
        paintSelection();
        return;
      }
      Object.assign(consolidation, { running: true, done: st.done, total: st.total, current: st.current || "" });
      paintSelection();
      await pause(1200);
    }
  } catch (e) {
    consolidation.running = false; consolidation.text = "Suivi impossible : " + e.message; paintSelection();
  } finally { following = false; }
}
async function consolidate(endpoint = "/api/enrich/selection", label = "Recherche") {
  const ids = selection.ids();
  if (!ids.length || consolidation.running) return;
  Object.assign(consolidation, { running: true, text: "", link: "", label, done: 0, total: ids.length, current: "", ids: ids.slice(0, 500), stopping: false });
  paintSelection();
  try {
    await post(endpoint, { work_ids: consolidation.ids });
  } catch (e) {
    if (!/d[ée]j[aà] en cours/i.test(e.message)) { consolidation.running = false; consolidation.text = "Échec : " + e.message; paintSelection(); return; }
    // another search is already running (started earlier): follow that one instead of failing
    Object.assign(consolidation, { label: "Une recherche était déjà en cours", ids: null });
  }
  followJob();
}
async function stopJob() {
  consolidation.stopping = true; consolidation.current = "arrêt en cours…"; paintSelection();
  try { await post("/api/enrich/cancel"); } catch { /* the follow loop reports the outcome */ }
  followJob();
}
document.addEventListener("DOMContentLoaded", () => {  // a search left running (another page, an earlier click) is picked up again
  api("/api/enrich/status").then((st) => { if (st.running) { consolidation.label = "Recherche en cours"; followJob(); } }).catch(() => {});
});

function paintSelection() {
  if (document.documentElement.classList.contains("embed")) return;  // the reader shown inside a dialog has no tray
  const ids = selection.ids();
  $$("[data-sel]").forEach((el) => { const on = ids.includes(+el.dataset.sel); el.classList.toggle("on", on); el.setAttribute("aria-checked", on); });
  let tray = $("#sel-tray");
  if (!tray) { tray = document.createElement("div"); tray.id = "sel-tray"; document.body.appendChild(tray); }
  const ticks = $$("[data-sel]").length;  // book cards of this page that can be ticked
  tray.hidden = !ids.length && !ticks && !consolidation.running && !consolidation.text;
  const all = window.allResults, more = all && all.total > ticks ? ` Les ${nf.format(Math.min(all.total, 5000))} résultats` : "";
  const pick = ticks ? `<button class="btn" id="sel-shown" title="Coche tous les livres affichés sur cette page">Tout sélectionner (${ticks})</button>` +
    (more ? `<button class="btn" id="sel-results" title="Coche tous les livres de la recherche en cours, même ceux pas encore affichés">${more.trim()}</button>` : "") : "";
  const job = consolidation.running
    ? `<div class="jobbar" role="status"><span>${esc(consolidation.label)} : <b>${consolidation.done}</b> sur ${consolidation.total}${consolidation.current ? ` · <i>${esc(consolidation.current.slice(0, 70))}</i>` : ""}</span>
         <progress max="${consolidation.total || 1}" value="${consolidation.done}"></progress><button class="btn" id="sel-stop" ${consolidation.stopping ? "disabled" : ""}>Arrêter</button></div>`
    : consolidation.text
      ? `<div class="jobbar" role="status"><span class="small">${esc(consolidation.text)}${consolidation.link ? ` <a href="${esc(consolidation.link)}">Voir les propositions</a>` : ""}</span><button class="btn" id="sel-dismiss" aria-label="Masquer ce message">×</button></div>`
      : "";
  const html = job + (!ids.length
    ? pick
    : ids.length
    ? `<span><b>${ids.length}</b> livre${ids.length > 1 ? "s" : ""} sélectionné${ids.length > 1 ? "s" : ""}</span>
       <a class="btn primary" href="/envoyer" title="Envoyer ces livres vers une liseuse ou une reMarkable">Envoyer vers une liseuse…</a>
       ${window.READ_ONLY ? "" : `       <a class="btn" href="/lot?selection=1" title="Changer d'un coup l'auteur, la série, le rayon ou le titre de ces livres">Modifier en masse…</a>
       <a class="btn" href="/web?selection=1" title="Préparer une recherche Google (et d'autres sites) pour chacun de ces livres">Chercher sur le web…</a>
       <button class="btn" id="sel-ai" title="Nettoyer les titres et auteurs, trouver les séries, ranger : le coût est affiché avant l'envoi">IA…</button>
       <button class="btn" id="sel-consolidate" ${consolidation.running ? "disabled" : ""} title="Chercher les informations de ces livres (auteur, ISBN, année, résumé) dans les catalogues en ligne">Consolider les infos</button>
       <button class="btn" id="sel-identify" ${consolidation.running ? "disabled" : ""} title="Ouvre les livres, prend quelques passages du texte et cherche de quel livre ils viennent (EPUB et PDF)">Identifier par la lecture</button>
       <a class="btn" href="/fusion" ${ids.length < 2 ? 'aria-disabled="true" title="Choisissez au moins deux livres"' : ""}>Ce sont des doublons…</a>`}
       ${pick}<button class="btn" id="sel-clear">Tout désélectionner</button>` : "");
  // Nothing ticked and no job: only a small corner pill (the hint is in the tooltip) that fades after a few seconds.
  const idle = !ids.length && !job;
  tray.classList.toggle("empty", idle);
  if (!idle) { clearTimeout(tray.fade); tray.classList.remove("min"); }
  else if (!tray.fade || tray.dataset.idle !== "1") { clearTimeout(tray.fade); tray.classList.remove("min"); tray.fade = setTimeout(() => tray.classList.add("min"), 5000); }
  tray.dataset.idle = idle ? "1" : "";
  // Ticked books and no job: the full tray covers the page, so it slips away after a few seconds and comes back
  // when the pointer reaches the bottom edge of the window, on the little handle, or when the selection changes.
  let handle = $("#sel-handle");
  if (!handle) { handle = document.createElement("button"); handle.id = "sel-handle"; handle.className = "btn"; document.body.appendChild(handle); }
  const away = ids.length && !job;
  if (!away) { clearTimeout(tray.away); tray.classList.remove("away"); tray.dataset.n = ""; }
  else if (tray.dataset.n !== String(ids.length)) { tray.dataset.n = String(ids.length); showTray(tray); }
  const label = `${ids.length} sélectionné${ids.length > 1 ? "s" : ""} ▲`;
  if (handle.textContent !== label) handle.textContent = label;
  handle.title = "Réafficher les commandes (ou approchez la souris du bas de la fenêtre)";
  handle.hidden = !(away && tray.classList.contains("away"));
  tray.title = idle ? "Cochez des livres (case en haut à gauche) ; Maj + clic coche une plage." : "";
  if (tray.dataset.html !== html) { tray.dataset.html = html; tray.innerHTML = html; }  // untouched when unchanged: no observer loop
}
function showTray(tray) {
  clearTimeout(tray.away);
  tray.classList.remove("away");
  const handle = $("#sel-handle"); if (handle) handle.hidden = true;
  tray.away = setTimeout(() => { if (tray.dataset.n) { tray.classList.add("away"); if (handle) handle.hidden = false; } }, 7000);
}
document.addEventListener("mousemove", (e) => {
  const tray = $("#sel-tray"); if (!tray || !tray.dataset.n) return;
  const bottom = e.clientY > window.innerHeight - 40;
  if (tray.classList.contains("away")) { if (bottom) showTray(tray); }
  else if (e.target.closest && e.target.closest("#sel-tray")) showTray(tray);  // pointer on the tray: keep it
});
document.addEventListener("click", (e) => { if (e.target.id === "sel-handle") showTray($("#sel-tray")); });
let lastTick = null;  // the tick clicked last, start of a Shift + click range
// Every result of the current search (not only the cards loaded so far); the list page publishes window.allResults.
async function selectAllResults(button) {
  const all = window.allResults; if (!all) return;
  button.disabled = true; button.textContent = "Sélection en cours…";
  try {
    const r = await api("/api/search?ids_only=true&" + all.query());
    selection.save([...new Set([...selection.ids(), ...r.ids])]);
    consolidation.text = r.capped ? `Seuls les ${nf.format(r.ids.length)} premiers résultats sur ${nf.format(r.total)} ont été sélectionnés.` : "";
  } catch (e) { consolidation.text = "Sélection impossible : " + e.message; }
  paintSelection();
}
// capture phase: a tick inside a link or a card must not open it
document.addEventListener("click", (e) => {
  const t = e.target.closest("[data-sel]");
  if (t) {
    e.preventDefault(); e.stopPropagation();
    const ticks = $$("[data-sel]");
    if (e.shiftKey && lastTick && lastTick !== t && ticks.includes(lastTick)) {  // Shift + click: the whole range between two ticks
      const [from, to] = [ticks.indexOf(lastTick), ticks.indexOf(t)].sort((x, y) => x - y);
      const on = !selection.has(t.dataset.sel), ids = new Set(selection.ids());
      ticks.slice(from, to + 1).forEach((el) => (on ? ids.add(+el.dataset.sel) : ids.delete(+el.dataset.sel)));
      selection.save([...ids]);
    } else selection.toggle(t.dataset.sel);
    lastTick = t; paintSelection(); return;
  }
  if (e.target.id === "sel-shown") { selection.save([...new Set([...selection.ids(), ...$$("[data-sel]").map((el) => +el.dataset.sel)])]); paintSelection(); return; }
  if (e.target.id === "sel-results") { selectAllResults(e.target); return; }
  if (e.target.id === "sel-clear") { selection.clear(); consolidation.text = ""; paintSelection(); }
  if (e.target.id === "sel-ai") openAiDialog({ work_ids: selection.ids() });
  if (e.target.id === "sel-stop") stopJob();
  if (e.target.id === "sel-dismiss") { consolidation.text = ""; consolidation.link = ""; paintSelection(); }
  if (e.target.id === "sel-consolidate") consolidate();
  if (e.target.id === "sel-identify") consolidate("/api/enrich/identify", "Lecture des livres");
}, true);
document.addEventListener("DOMContentLoaded", paintSelection);
new MutationObserver(() => { clearTimeout(window._pt); window._pt = setTimeout(paintSelection, 50); }).observe(document.documentElement, { childList: true, subtree: true });
// External links: the desktop window opens nothing for target=_blank, so the local server opens them in the default browser
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[href]");
  if (!a || !/^https?:\/\//.test(a.getAttribute("href")) || a.origin === location.origin) return;
  e.preventDefault();
  fetch("/api/open-url?url=" + encodeURIComponent(a.href), { method: "POST" }).catch(() => window.open(a.href, "_blank"));
});

// A file or an image dropped where nothing takes it would replace the page (the desktop window then shows it full size,
// with no way back): it is ignored instead. Text dropped into a field still goes in.
["dragover", "drop"].forEach((type) => window.addEventListener(type, (e) => {
  if (e.defaultPrevented) return;
  const files = [...(e.dataTransfer?.types || [])].includes("Files");
  if (!files && e.target.closest?.("input, textarea, [contenteditable]")) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "none";
}));

// md:start
// a small Markdown reader for the reports (headings, lists, a table, bold, code)
function mdToHtml(md) {
  const inline = (t) => esc(t).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`(.+?)`/g, "<code>$1</code>").replace(/\*(.+?)\*/g, "<i>$1</i>");
  const out = []; let list = false, table = false;
  const close = () => { if (list) { out.push("</ul>"); list = false; } if (table) { out.push("</table>"); table = false; } };
  for (const line of md.split("\n")) {
    if (/^\|[-| ]+\|$/.test(line)) continue;
    if (line.startsWith("|")) { if (!table) { close(); out.push("<table>"); table = true; } out.push("<tr>" + line.split("|").slice(1, -1).map((c) => `<td>${inline(c.trim())}</td>`).join("") + "</tr>"); continue; }
    if (line.startsWith("- ")) { if (!list) { close(); out.push("<ul>"); list = true; } out.push(`<li>${inline(line.slice(2))}</li>`); continue; }
    close();
    const h = /^(#{1,3}) (.*)/.exec(line);
    out.push(h ? `<h${h[1].length}>${inline(h[2])}</h${h[1].length}>` : line.trim() ? `<p>${inline(line)}</p>` : "");
  }
  close();
  return out.join("\n");
}
// md:end

// The report shown under a page, with the ways to open the file itself and to read the earlier ones.
// Pages call reportView(target, markdown, path) where target is the element that holds the report.
async function reportView(target, markdown, path) {
  let others = [];
  try { others = (await api("/api/reports")).reports; } catch { /* the list is optional */ }
  target.innerHTML = `<div class="bar" style="margin:0 0 8px">
      <button class="btn" data-report-open="${esc(path)}" title="Ouvre le fichier .md dans l'éditeur de texte">Ouvrir le rapport (.md)</button>
      <button class="btn" data-report-open="${esc(path)}" data-reveal="1">Afficher dans le Finder</button>
      ${others.length > 1 ? `<select data-report-pick aria-label="Rapports précédents"><option value="">Rapports précédents…</option>${others.map((r) => `<option value="${esc(r.path)}">${esc(r.label)}</option>`).join("")}</select>` : ""}
      <span class="small muted" data-report-note></span></div>` + mdToHtml(markdown) + `<p class="small muted">Fichier : <code>${esc(path)}</code></p>`;
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-report-open]"); if (!b) return;
  const note = b.closest(".report, #report, #auto-report")?.querySelector("[data-report-note]");
  try { await post("/api/reports/open", { path: b.dataset.reportOpen, reveal: !!b.dataset.reveal }); if (note) note.textContent = ""; }
  catch (err) { if (note) note.textContent = err.message; }
});
document.addEventListener("change", async (e) => {
  const sel = e.target.closest("[data-report-pick]"); if (!sel || !sel.value) return;
  const box = sel.closest(".report, #report, #auto-report");
  try { const r = await api("/api/reports/read?path=" + encodeURIComponent(sel.value)); await reportView(box, r.markdown, r.path); } catch { /* keep what is shown */ }
});


// Cleanliness score of an EPUB (api: /api/compare/clean), as a small block: score, advice, the defects found.
function cleanHtml(r, fileId = null) {
  if (r.error) return `<div class="small warn">${esc(r.error)}</div>`;
  const tone = r.score >= 90 ? "var(--ok)" : r.score >= 65 ? "var(--warn)" : "var(--danger)";
  return `<div class="small" style="margin:6px 0"><b style="font-size:20px;color:${tone}">${r.score}</b><span class="muted"> / 100 de propreté</span> · ${esc(r.advice)}
    ${r.issues.length ? `<details ${r.issues.some((i) => i.id === "xml") ? "open" : ""}><summary>${r.issues.length} défaut${r.issues.length > 1 ? "s" : ""} (${Math.round(r.auto_share * 100)} % réparables automatiquement)</summary><ul style="margin:4px 0">` +
      r.issues.map((i) => `<li>${esc(i.label)}${i.count ? ` <span class="muted num">× ${nf.format(i.count)}</span>` : ""} <span class="muted">−${i.points} pt · ${i.kind === "auto" ? "nettoyage auto" : "à la main"}</span>${i.detail ? `<div class="muted">${esc(i.detail)}</div>` : ""}${(i.locations || []).map((at) => `<div style="margin:6px 0"><a href="/atelier?f=${encodeURIComponent(fileId || "")}&name=${encodeURIComponent(at.file)}&line=${at.line}&column=${at.column}" data-xml-file="${esc(at.file)}" data-line="${at.line}" data-column="${at.column}">${esc(at.file)} — ligne ${at.line}, colonne ${at.column + 1}</a><br><code style="overflow-wrap:anywhere">${esc(at.snippet)}</code></div>`).join("")}</li>`).join("") + `</ul></details>` : ""}</div>`;
}
