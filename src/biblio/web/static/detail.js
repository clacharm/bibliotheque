// The book sheet shown in the side panel (<aside id="detail">): used by the list of books, the series and the authors.
// A page may set detailHooks.refresh(work) (a work was saved) and detailHooks.removed() (a paper book was removed).
const detailHooks = {};
let targets = [], current = null;
const READABLE = [".pdf", ".epub", ".cbz", ".cbr", ".mobi", ".azw3", ".djvu", ".chm", ".manuel.zip"];
const MANUAL = ".manuel.zip";  // a manual kept as one archive of PDF sections: read section by section, sent as one PDF

/* ---------- editable detail panel ---------- */
const categoryOptions = (sel) => [...new Set([...targets, sel])].sort()
  .map((t) => `<option value="${esc(t)}" ${t === sel ? "selected" : ""}>${esc(crumb(t))}</option>`).join("");

async function showDetail(id) {
  if (!targets.length) targets = await api("/api/classify/targets");
  const w = await api("/api/works/" + id);
  current = w;
  const subjects = w.subjects ? JSON.parse(w.subjects) : [];
  const isBd = shelf(w.category) === "BD";
  const series = isBd ? (w.category.split("/")[1] || "") : "";
  const bdtQuery = [series, w.title.replace(/\bT\s*\d+\b/i, "")].filter(Boolean).join(" ").trim();
  const paperOnly = !w.files.length && String(w.key || "").startsWith("paper|");
  const input = (k, label) => `<label>${label}<input type="text" data-f="${k}" value="${esc(w[k])}"></label>`;
  $("#detail").innerHTML = `
    <button class="btn close" id="close">Fermer</button>
    <div class="top">
      ${coverBox(w)}
      <div><div class="crumb">${esc(crumb(w.category))}</div>
        <h2>${esc(w.title)}</h2><div class="muted">${esc(w.author || "Auteur inconnu")}${w.year ? ", " + w.year : ""}</div>
        <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">${w.files.filter((f) => !f.part).map((f) => `${READABLE.includes(f.ext) ? `<a class="btn primary" href="/lire?f=${f.id}" style="text-decoration:none">${f.ext === MANUAL ? "Lire le manuel" : `Lire en ${esc(f.ext.slice(1))}`}</a>` : ""}<a class="btn" href="/web?ids=${w.id}" style="text-decoration:none" title="Chercher ce livre sur Google, Babelio, Wikipédia…">Chercher sur le web</a><button type="button" class="btn" data-reveal="${f.id}" title="Ouvrir le dossier de ce fichier (${esc(f.path)})">Ouvrir l'emplacement (${esc(f.ext.slice(1))})</button>${f.ext === ".epub" ? `<button type="button" class="btn" data-cover="${f.id}" title="Chercher la couverture sur le web (Open Library, Google Books) et l'enregistrer dans l'EPUB">Couverture…</button><a class="btn" href="/editer?f=${f.id}" style="text-decoration:none" title="Repérer et corriger les mots mal reconnus par l'OCR (une copie corrigée est créée)">Corriger le texte</a><a class="btn" href="/atelier?f=${f.id}" style="text-decoration:none" title="Nettoyer cet EPUB, corriger ou réunir des paragraphes, modifier le HTML et le style">Atelier EPUB</a>` : ""}<button class="btn" data-open="${f.id}" title="Ouvrir avec l'application du Mac">Ouvrir ${esc(f.ext.slice(1))} <span class="muted num">${size(f.size)}</span></button>`).join("")}</div></div>
    </div>
    <form class="form" id="form" autocomplete="off">
      <label>Titre<input type="text" class="title-input" data-f="title" value="${esc(w.title)}" required></label>
      ${input("author", "Auteur")}
      <div class="pair"><label>Série (facultatif)<input type="text" data-f="series" value="${esc(w.series)}" placeholder="si le livre fait partie d'une série"></label>
        <label>N° dans la série<input type="number" min="0" step="any" title="Un tome intermédiaire s'écrit avec une décimale : 2,5" data-f="series_index" value="${esc(w.series_index)}"></label></div>
      ${paperOnly
        ? `<div class="pair"><label>Emplacement papier<input type="text" data-f="paper_location" value="${esc(w.paper_location)}" placeholder="salon, cave, prêté à…"></label>
            <label style="align-self:end;display:flex;gap:8px;align-items:center"><input type="checkbox" style="width:auto" data-f="wish" ${w.wish ? "checked" : ""}> Souhaité, pas encore acheté</label></div>`
        : `<div class="pair"><label style="align-self:end;display:flex;gap:8px;align-items:center"><input type="checkbox" style="width:auto" data-f="paper" ${w.paper ? "checked" : ""}> Je l'ai aussi en papier</label>
            <label>Emplacement papier<input type="text" data-f="paper_location" value="${esc(w.paper_location)}" placeholder="salon, cave, prêté à…"></label></div>`}
      <label>Catégorie<select data-f="category">${categoryOptions(w.category)}</select></label>
      <div class="pair">${input("year", "Année")}${input("publisher", "Éditeur")}</div>
      <div class="pair">${input("language", "Langue")}${input("isbn", "ISBN")}</div>
      <div class="pair">${input("doi", "DOI")}${input("arxiv_id", "Identifiant arXiv")}</div>
      <label>Sujets, séparés par des virgules<input type="text" data-f="subjects" value="${esc(subjects.join(", "))}"></label>
      <label>Résumé<textarea data-f="summary">${esc(w.summary)}</textarea></label>
      ${w.files.some((f) => f.ext === ".epub") ? `<label style="display:flex;gap:8px;align-items:center;margin:6px 0"><input type="checkbox" id="rework-box" style="width:auto" ${w.rework ? "checked" : ""}> Cet EPUB est à retravailler (réparation, orthographe)</label>` : ""}
      <div class="sticky-actions"><button class="btn primary" id="save">Enregistrer</button>${paperOnly ? `<button type="button" class="btn" id="del-paper" title="Retirer ce livre papier de la bibliothèque">Retirer</button>` : ""}<span class="small" id="save-status" role="status"></span></div>
    </form>

    ${w.files.some((f) => f.ext === ".epub") ? `<div id="epub-meta" class="small" style="margin:18px 0"><h3 class="section-title">Métadonnées de l'EPUB</h3><div class="muted">Lecture de l'EPUB…</div></div>` : ""}

    ${w.files.some((f) => f.part) ? `<h3 class="section-title">Chapitres</h3><p class="small muted">Ce manuel est encore en chapitres séparés. Ils sont fusionnés en un seul PDF quand tous sont copiés.</p>
      <div style="display:flex;gap:6px;flex-wrap:wrap">${w.files.filter((f) => f.part).map((f) => `<a class="fmt" href="/lire?f=${f.id}" style="text-decoration:none" title="Lire ce chapitre">${esc(f.part)}</a>`).join("")}</div>` : ""}

    ${w.files.filter((f) => f.ext === MANUAL).map((f) => `<h3 class="section-title">Sections</h3><p class="small muted">Ce manuel est rangé en un seul fichier (${esc(f.ext)}) qui garde ses sections PDF. Il part vers une liseuse en un seul PDF, avec un signet par section.</p>
      <div style="display:flex;gap:6px;flex-wrap:wrap" data-sections="${f.id}"><span class="small muted">Lecture de la liste…</span></div>`).join("")}

    <details class="send" id="send" style="margin-top:22px">
      <summary class="section-title" style="cursor:pointer;margin:0">Envoyer vers une liseuse</summary>
      <div id="devices" class="small muted" style="margin-top:10px">Recherche des appareils…</div>
    </details>

    <div id="online-section">
    <h3 class="section-title">Compléter avec des sources en ligne</h3>
    <p class="small muted">La recherche utilise les valeurs du formulaire ; corrigez le titre ou l'ISBN pour l'affiner. Livres : Open Library et BnF. Articles : arXiv, HAL et Crossref. BD : BnF, Open Library et ComicVine (clé dans les <a href="/reglages">Réglages</a>). Manga : AniList et BnF.</p>
    ${isBd ? `<p class="small"><a href="https://www.bedetheque.com/search/tout?RechTexte=${encodeURIComponent(bdtQuery)}&RechWhere=0" target="_blank" rel="noopener noreferrer">Chercher « ${esc(bdtQuery)} » sur Bédéthèque</a> <span class="muted">(le site n'a pas d'API : la recherche s'ouvre dans votre navigateur, à faire à la main)</span></p>` : ""}
    <div class="bar" style="margin-top:6px"><div class="tabs" id="kind" role="group" aria-label="Type"><button type="button" aria-pressed="${isBd ? "false" : "true"}" data-k="book">Livre</button><button type="button" aria-pressed="false" data-k="article">Article</button><button type="button" aria-pressed="${isBd ? "true" : "false"}" data-k="comic">BD</button><button type="button" aria-pressed="false" data-k="manga">Manga</button></div>
      <button type="button" class="btn" id="lookup">Chercher</button><span class="small muted" id="lookup-status" role="status"></span></div>
    <div id="cands"></div>
    </div>

    ${w.files.map((f) => `<details><summary>Emplacements d'origine, ${esc(f.ext.slice(1))} (${f.origins.length})</summary>${f.origins.map((o) => `<div>${esc(o)}</div>`).join("")}</details>`).join("")}`;
  if (window.READ_ONLY) readOnlySheet(); else loadEpubMeta(w);
  loadSections();
  $("#detail").hidden = false;
  $("#close").focus();
}

// The EPUB's own metadata against the library's record: the « différent » badge, field by field, and the way to settle it.
async function loadEpubMeta(w) {
  const box = $("#epub-meta"); if (!box) return;
  const epub = w.files.find((f) => f.ext === ".epub");
  try {
    const r = await api(`/api/meta/file/${epub.id}`);
    const empty = (v) => v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length);
    const show = (v) => (empty(v) ? "<i>rien</i>" : esc(Array.isArray(v) ? v.join(", ") : v));
    // every field either side knows, the ones that differ in bold (the title was missing when it was the same)
    const rows = Object.keys(r.labels).filter((k) => k !== "summary" && (r.differences.includes(k) || !empty(r.base[k]) || !empty(r.epub[k]))).map((k) => {
      const diff = r.differences.includes(k);
      return `<tr${diff ? ' style="font-weight:600"' : ""}><td>${esc(r.labels[k] || k)}</td><td>${show(r.base[k])}</td><td>${show(r.epub[k])}</td></tr>`;
    }).join("");
    box.innerHTML = `<h3 class="section-title">Métadonnées de l'EPUB</h3>
      <p>${r.differences.length ? `<span class="fmt differ">différent</span> L'EPUB ne dit pas la même chose que la bibliothèque.` : "Identiques à la bibliothèque."}
        ${r.validated ? `<span class="badge ok">validées</span>` : `<span class="badge warn">pas encore validées</span>`}
        ${r.written_at ? `<span class="muted">Écrites dans l'EPUB le ${esc(r.written_at)}.</span>` : ""}</p>
      ${rows ? `<table class="report" style="border-collapse:collapse"><tr><th>Champ</th><th>Bibliothèque</th><th>Dans l'EPUB</th></tr>${rows}</table>` : ""}
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
        <button type="button" class="btn primary" id="meta-validate" title="Accepte les valeurs du formulaire comme correctes, les enregistre et les écrit dans l'EPUB (une copie de l'original est gardée)">Valider et écrire dans l'EPUB</button>
        ${r.differences.length ? `<button type="button" class="btn" id="meta-take" title="Remplit le formulaire avec ce que dit l'EPUB (à vérifier puis enregistrer)">Reprendre les valeurs de l'EPUB</button>` : ""}
      </div><div class="small" id="meta-status" role="status"></div>`;
    $("#meta-validate").onclick = () => validateMeta(w);
    const take = $("#meta-take");
    if (take) take.onclick = () => {
      for (const k of r.differences) {
        const el = $(`#form [data-f="${k}"]`), v = r.epub[k];
        if (el && v !== null && v !== undefined && v !== "") { el.value = v; el.classList.add("dirty"); }
      }
      $("#meta-status").textContent = "Valeurs de l'EPUB reprises dans le formulaire : vérifiez, puis « Valider et écrire » ou « Enregistrer ».";
    };
  } catch (err) { box.innerHTML = `<h3 class="section-title">Métadonnées de l'EPUB</h3><div class="muted">${esc(err.message)}</div>`; }
}

async function validateMeta(w) {
  const st = $("#meta-status"), button = $("#meta-validate"); button.disabled = true; st.textContent = "Enregistrement…";
  try {
    if ($$("#form .dirty").length) {  // what is typed in the form is saved first: that is what gets validated
      await api("/api/works/" + w.id, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(formValues()) });
    }
    const r = await post(`/api/meta/work/${w.id}/validate`);
    st.textContent = r.problems.length ? "Validé, mais : " + r.problems.join(" ; ") : `Validé et écrit dans ${r.epubs} EPUB (${r.changed} champ(s) modifié(s)).`;
    current = await api("/api/works/" + w.id);
    if (detailHooks.refresh) detailHooks.refresh(current);
    setTimeout(() => loadEpubMeta(current), 600);
  } catch (err) { st.textContent = "Échec : " + err.message; }
  button.disabled = false;
}

// Read-only mode: the sheet shows the book and its files but offers no way to change them.
function readOnlySheet() {
  $$("#form input, #form select, #form textarea").forEach((el) => { el.disabled = true; });
  ["#detail .sticky-actions", "#detail [data-cover]", "#detail a[href^='/editer']", "#detail a[href^='/atelier']", "#rework-box", "#online-section", "#epub-meta"]
    .forEach((sel) => $$(sel).forEach((el) => (el.closest("label") && el.id === "rework-box" ? el.closest("label") : el).remove()));
}

// The sections of a manual in one archive, as the chapters of a manual in separate files: one chip each, opening the reader.
async function loadSections() {
  for (const box of $$("[data-sections]")) {
    try {
      const { sections } = await api(`/api/manual/${box.dataset.sections}/sections`);
      box.innerHTML = sections.map((s) => `<a class="fmt" href="/lire?f=${box.dataset.sections}&s=${s.index}" style="text-decoration:none" title="Lire cette section (${esc(size(s.size))})">${esc(s.label)}</a>`).join("")
        || `<span class="small muted">Aucune section.</span>`;
    } catch (e) { box.innerHTML = `<span class="small warn">${esc(e.message)}</span>`; }
  }
}

async function loadDevices() {
  const box = $("#devices"); box.textContent = "Recherche des appareils…";
  try {
    const { devices } = await api("/api/devices");
    if (!devices.length) { box.innerHTML = "Aucun appareil détecté. Branchez une Kobo en USB, ou la reMarkable avec l'interface web USB activée, puis rouvrez ce bloc."; return; }
    box.innerHTML = devices.map((d) => {
      // a manual in sections is sent as one PDF (converted on the server) to a device that reads PDF
      const files = current.files.filter((f) => d.formats.includes(f.ext) || (f.ext === MANUAL && d.formats.includes(".pdf")));
      return `<div style="margin:10px 0"><strong>${esc(d.label)}</strong>${d.free ? ` <span class="muted num">${size(d.free)} libres</span>` : ""}
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:6px">${files.length
          ? files.map((f) => `<button class="btn" data-send="${esc(d.id)}" data-file="${f.id}">Envoyer ${f.ext === MANUAL ? "le manuel en PDF" : esc(f.part || f.ext.slice(1))}</button>`).join("")
          : `<span class="muted">Aucun format de ce livre n'est lu par cet appareil.</span>`}
          ${d.kind === "kobo" ? `<button class="btn" data-eject="${esc(d.id)}">Éjecter (la Kobo importe les livres)</button>` : ""}</div>
        <div class="small" data-status="${esc(d.id)}"></div></div>`;
    }).join("");
  } catch (e) { box.textContent = "Erreur : " + e.message; }
}

async function sendBook(deviceId, fileId) {
  const st = $(`[data-status="${CSS.escape(deviceId)}"]`); st.className = "small muted"; st.textContent = "Envoi en cours…";
  try {
    const r = await post("/api/send", { device_id: deviceId, file_ids: [+fileId] });
    const x = r.results[0];
    st.className = "small " + (x.status === "error" ? "err" : "muted");
    st.textContent = x.status === "sent" ? `Envoyé : ${x.detail}` : x.status === "skipped" ? x.detail : x.detail;
  } catch (e) { st.className = "small err"; st.textContent = e.message; }
}

async function ejectDevice(deviceId) {
  const st = $(`[data-status="${CSS.escape(deviceId)}"]`);
  try { const r = await post(`/api/devices/${encodeURIComponent(deviceId)}/eject`); st.className = "small muted"; st.textContent = r.message; }
  catch (e) { st.className = "small err"; st.textContent = e.message; }
}

function formValues() {
  const v = {};
  $$("#form [data-f]").forEach((el) => {
    const k = el.dataset.f, raw = el.value.trim();
    if (el.type === "checkbox") { v[k] = el.checked; return; }
    v[k] = k === "year" ? (raw ? parseInt(raw, 10) || null : null)
      : k === "series_index" ? (raw ? Math.round(parseFloat(raw.replace(",", ".")) * 100) / 100 || null : null)  // 2,5 is an intermediate volume
      : k === "subjects" ? raw.split(",").map((x) => x.trim()).filter(Boolean)
      : raw;
  });
  return v;
}

async function saveForm(e) {
  e.preventDefault();
  const st = $("#save-status"); st.className = "small"; st.textContent = "Enregistrement…";
  try {
    await api("/api/works/" + current.id, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(formValues()) });
    st.textContent = "Enregistré."; $$("#form .dirty").forEach((x) => x.classList.remove("dirty"));
    current = await api("/api/works/" + current.id);
    if (detailHooks.refresh) detailHooks.refresh(current);
  } catch (err) { st.className = "small err"; st.textContent = err.message; }
}

const SOURCE_NAMES = { openlibrary: "Open Library", bnf: "BnF", arxiv: "arXiv", hal: "HAL", crossref: "Crossref", googlebooks: "Google Books", comicvine: "ComicVine", anilist: "AniList" };
async function lookup() {
  const st = $("#lookup-status"); st.className = "small muted"; st.textContent = "Recherche en cours, quelques secondes…"; $("#cands").innerHTML = "";
  const v = formValues();
  const kind = $("#kind [aria-pressed=true]").dataset.k;
  try {
    const r = await post(`/api/works/${current.id}/lookup`, { title: v.title, author: v.author || null, isbn: v.isbn || null, doi: v.doi || null, arxiv_id: v.arxiv_id || null, kind });
    window._cands = r.candidates;
    st.textContent = r.candidates.length ? `${r.candidates.length} proposition(s)` : r.failed ? "Une source est injoignable, réessayez dans un instant." : "Rien de convaincant. Essayez un titre plus court, ou l'ISBN.";
    $("#cands").innerHTML = r.candidates.map((c, i) => `<div class="cand"><div><b>${esc(c.title)}</b>
      <div class="small muted">${esc((c.authors || []).slice(0, 3).join(", "))}${c.year ? ", " + c.year : ""}${c.publisher ? ", " + esc(c.publisher) : ""}${c.isbn ? ", ISBN " + esc(c.isbn) : ""}</div>
      <div class="small muted">${esc(SOURCE_NAMES[c.source] || c.source)}, confiance ${Math.round(c.confidence * 100)} %</div></div>
      <button type="button" class="btn" data-use="${i}">Utiliser</button></div>`).join("");
  } catch (err) { st.className = "small err"; st.textContent = err.message; }
}

function useCandidate(c) {
  const set = (k, val) => {
    const el = $(`#form [data-f="${k}"]`);
    if (!el || val === null || val === undefined || val === "") return;
    el.value = Array.isArray(val) ? val.join(", ") : val; el.classList.add("dirty");
  };
  set("title", c.title); set("author", (c.authors || [])[0]); set("year", c.year); set("publisher", c.publisher);
  set("isbn", c.isbn); set("language", c.language); set("doi", c.doi); set("arxiv_id", c.arxiv_id);
  set("summary", c.summary); set("subjects", c.subjects);
  $("#save-status").className = "small muted"; $("#save-status").textContent = "Valeurs reprises : vérifiez puis enregistrez.";
}


/* ---------- events ---------- */
$("#detail").addEventListener("click", (e) => {
  if (e.target.id === "close") $("#detail").hidden = true;
  const open = e.target.closest("[data-open]"); if (open) openFile(open.dataset.open);
  const cov = e.target.closest("[data-cover]"); if (cov) openCoverDialog(cov.dataset.cover);
  const use = e.target.closest("[data-use]"); if (use) useCandidate(window._cands[+use.dataset.use]);
  const kind = e.target.closest("#kind button");
  if (kind) $$("#kind button").forEach((x) => x.setAttribute("aria-pressed", x === kind));
  if (e.target.id === "lookup") lookup();
  const snd = e.target.closest("[data-send]"); if (snd) sendBook(snd.dataset.send, snd.dataset.file);
  const ej = e.target.closest("[data-eject]"); if (ej) ejectDevice(ej.dataset.eject);
});
$("#detail").addEventListener("toggle", (e) => { if (e.target.id === "send" && e.target.open) loadDevices(); }, true);
$("#detail").addEventListener("submit", saveForm);
$("#detail").addEventListener("change", async (e) => {
  if (e.target.id !== "rework-box") return;
  const epub = current.files.find((f) => f.ext === ".epub");
  try { await post("/api/works/rework", { file_id: epub.id, on: e.target.checked }); current.rework = e.target.checked ? 1 : 0;
    if (detailHooks.refresh) detailHooks.refresh(current); }
  catch (err) { e.target.checked = !e.target.checked; $("#save-status").textContent = err.message; }
});
$("#detail").addEventListener("input", (e) => { if (e.target.dataset.f) e.target.classList.add("dirty"); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#detail").hidden = true; });
$("#detail").addEventListener("click", async (e) => {
  if (e.target.id !== "del-paper") return;
  try { await api("/api/paper/" + current.id, { method: "DELETE" }); $("#detail").hidden = true; if (detailHooks.removed) detailHooks.removed(); } catch (err) { $("#save-status").textContent = err.message; }
});

/* ---------- cover found on the web (or given by the user), saved inside the EPUB ---------- */
async function openCoverDialog(fileId) {
  let dlg = $("#cover-dlg");
  if (!dlg) { dlg = document.createElement("dialog"); dlg.id = "cover-dlg"; dlg.className = "aid"; document.body.appendChild(dlg); }
  dlg.innerHTML = `<h2>Couverture de l'EPUB</h2><p class="small muted" id="cv-status" role="status">Recherche sur Open Library et Google Books…</p>
    <div id="cv-list" style="display:flex;gap:14px;flex-wrap:wrap"></div>
    <div id="cv-drop" style="margin:14px 0;padding:16px;border:2px dashed var(--line);border-radius:var(--radius);text-align:center" class="small muted">
      Pour en proposer d'autres, glissez une image dans cette fenêtre (ou son adresse) depuis une recherche d'images.</div>
    <div class="aid-btns"><input type="file" id="cv-file" accept="image/*" style="display:none"><button type="button" class="btn" id="cv-pick">Choisir un fichier…</button><button class="btn" id="cv-close">Fermer</button></div>`;
  $("#cv-close", dlg).onclick = () => dlg.close();
  dlg.showModal();
  const status = $("#cv-status", dlg), list = $("#cv-list", dlg), drop = $("#cv-drop", dlg);
  const add = (c, first = false) => list.insertAdjacentHTML(first ? "afterbegin" : "beforeend",
    `<div style="width:150px"><img src="/api/cover-web/preview/${c.token}" alt="Couverture proposée" style="width:150px;display:block;border:1px solid var(--line)">
      <div class="small muted">${esc(c.source)}<br>${c.width}×${c.height} px · ${size(c.bytes)}</div><button class="btn primary" data-token="${c.token}">Utiliser</button></div>`);
  const offer = async (promise) => {
    status.textContent = "Lecture de l'image…";
    try { add(await promise, true); status.textContent = "Image ajoutée : choisissez la bonne couverture."; }
    catch (err) { status.textContent = "Image refusée : " + err.message; }
  };
  const sendFile = (file) => offer(api(`/api/cover-web/${fileId}/upload`, { method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, body: file }));
  $("#cv-pick", dlg).onclick = () => $("#cv-file", dlg).click();
  $("#cv-file", dlg).onchange = (e) => { if (e.target.files[0]) sendFile(e.target.files[0]); e.target.value = ""; };
  // the whole window takes the image (not only the dashed frame): dropped beside it, it would replace the page
  dlg.ondragenter = dlg.ondragover = (e) => { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; drop.style.borderColor = "var(--accent, currentColor)"; };
  dlg.ondragleave = (e) => { if (!dlg.contains(e.relatedTarget)) drop.style.borderColor = ""; };
  dlg.ondrop = (e) => {
    e.preventDefault(); drop.style.borderColor = "";
    const file = [...(e.dataTransfer.files || [])].find((f) => f.type.startsWith("image/"));
    if (file) return sendFile(file);
    const text = e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain") || "";
    const html = e.dataTransfer.getData("text/html").match(/<img[^>]+src="([^"]+)"/i);
    const url = (html ? html[1] : text.split("\n").find((l) => /^https?:\/\//.test(l.trim())) || "").trim();
    if (/^https?:\/\//.test(url)) offer(post(`/api/cover-web/${fileId}/fetch`, { url }));
    else status.textContent = "Rien d'utilisable dans ce qui a été déposé : essayez d'enregistrer l'image puis de la déposer comme fichier.";
  };
  list.onclick = async (e) => {
    const b = e.target.closest("[data-token]"); if (!b) return;
    $$("#cv-list button", dlg).forEach((x) => (x.disabled = true)); status.textContent = "Enregistrement dans l'EPUB…";
    try {
      await post(`/api/cover-web/${fileId}/apply`, { token: b.dataset.token });
      status.textContent = "Couverture enregistrée."; list.innerHTML = "";
      if (current) { await showDetail(current.id); if (detailHooks.refresh) detailHooks.refresh(current); }
      setTimeout(() => dlg.close(), 900);
    } catch (err) { status.textContent = "Échec : " + err.message; $$("#cv-list button", dlg).forEach((x) => (x.disabled = false)); }
  };
  try {
    const r = await api(`/api/cover-web/${fileId}/search`);
    r.covers.forEach((c) => add(c));
    status.innerHTML = r.covers.length
      ? `Choisissez la bonne couverture pour <b>${esc(r.title)}</b>. Le livre est enregistré en une nouvelle copie (corrigée) ; le fichier d'origine est conservé, masqué dans « Doublons ».`
      : "Aucune couverture trouvée en ligne" + (r.isbn ? "" : " (le livre n'a pas d'ISBN : ajoutez-le sur la fiche pour une recherche plus sûre)") + " : proposez-en une ci-dessous.";
  } catch (err) { status.textContent = "Recherche en ligne impossible : " + err.message + ". Vous pouvez quand même déposer une image."; }
}
