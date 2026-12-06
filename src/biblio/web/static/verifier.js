/* Books to check: a dialog on the import page to read them, understand what is wrong, compare, repair and decide. */
const RV = { items: [], cur: null, info: null, tab: "lire", book: null, page: 0, pages: 0, marked: new Set() };
const rvq = (p) => encodeURIComponent(p);
const rvUrl = (route, path, extra = "") => `/api/review/${route}?path=${rvq(path)}${extra}`;

async function rvCount() {
  try {
    const r = await api("/api/review/list");
    RV.items = r.items;
    $("#rv-open").textContent = `Livres à vérifier (${r.items.length})`;
    $("#rv-open").classList.toggle("primary", r.items.length > 0);
  } catch { /* the import page works without it */ }
}

function rvList() {
  const box = $("#rv-list");
  box.innerHTML = RV.items.length
    ? RV.items.map((i, n) => `<button class="rv-item ${RV.cur === i.path ? "on" : ""}" data-n="${n}">
        <strong>${esc(i.name)}</strong>
        <span class="small muted num">${esc(i.ext.slice(1))} · ${size(i.size)}${i.where === "dossier" ? " · dans le dossier" : ""}</span>
        <span class="small">${esc(i.reason || "")}</span></button>`).join("")
    : `<p class="muted small" style="padding:12px">Rien à vérifier.</p>`;
  $("#rv-folder").textContent = RV.folder || "";
}

async function rvOpenDialog() {
  $("#rv").showModal();
  const r = await api("/api/review/list");
  RV.items = r.items; RV.folder = r.folder;
  rvList();
  if (RV.items.length && !RV.items.some((i) => i.path === RV.cur)) rvPick(RV.items[0].path);
  else if (!RV.items.length) { RV.cur = null; $("#rv-detail").innerHTML = `<p class="empty">Aucun livre à vérifier.</p>`; }
}

async function rvPick(path) {
  RV.cur = path; RV.tab = "lire"; rvList();
  $("#rv-detail").innerHTML = `<p class="muted" style="padding:16px">Analyse du fichier…</p>`;
  try { RV.info = await api(rvUrl("info", path)); } catch (e) { $("#rv-detail").innerHTML = `<p class="err" style="padding:16px">${esc(e.message)}</p>`; return; }
  rvDraw();
}

function rvDraw() {
  const i = RV.info, d = i.diagnosis;
  const probs = d.problems.length
    ? `<div class="rv-box bad"><b>Ce qui ne va pas</b><ul>${d.problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul></div>`
    : `<div class="rv-box ok"><b>Le fichier semble intact.</b> ${i.reason ? `Mis de côté parce que : ${esc(i.reason)}` : ""}</div>`;
  const facts = d.facts.length ? `<p class="small muted">${d.facts.map(esc).join(" · ")}</p>` : "";
  const same = i.identical ? `<div class="rv-box warn">Ce fichier est <b>identique</b> à « ${esc(i.identical.title)} » déjà dans la bibliothèque : le mettre à la corbeille ne perd rien.</div>` : "";
  $("#rv-detail").innerHTML = `
    <div class="rv-head"><div><h3>${esc(i.title)}</h3><div class="small muted">${esc(i.author || "auteur inconnu")} · <span class="num">${esc(i.ext.slice(1))} ${size(i.size)}</span> · <code>${esc(i.name)}</code></div></div>
      <div class="bar"><button class="btn" id="rv-mac">Ouvrir avec le Mac</button><button class="btn" id="rv-find">Afficher dans le Finder</button></div></div>
    ${probs}${facts}${same}
    <div class="rv-tabs" role="tablist">${[["lire", "Lire"], ["comparer", "Comparer"], ["outils", "Outils"]].map(([k, l]) => `<button role="tab" class="chip" aria-pressed="${RV.tab === k}" data-tab="${k}">${l}</button>`).join(" ")}</div>
    <div id="rv-pane" class="rv-pane"></div>
    <div class="rv-actions bar">
      <button class="btn primary" data-act="import" title="Copie le livre dans la bibliothèque et envoie l'original à la corbeille">Importer dans la bibliothèque</button>
      <button class="btn" data-act="back" ${i.where === "a_verifier" ? "" : "hidden"}>Remettre dans le dossier d'import</button>
      <button class="btn" data-act="shelve" ${i.where === "dossier" ? "" : "hidden"}>Ranger dans « à vérifier »</button>
      <button class="btn danger" data-act="trash">Mettre à la corbeille</button>
      <span class="small muted" id="rv-msg" role="status"></span>
    </div>`;
  $("#rv-mac").onclick = () => post("/api/review/open", { path: i.path });
  $("#rv-find").onclick = () => post("/api/review/reveal", { path: i.path });
  $$("[data-tab]", $("#rv-detail")).forEach((b) => (b.onclick = () => { RV.tab = b.dataset.tab; rvDraw(); }));
  $$("[data-act]", $("#rv-detail")).forEach((b) => (b.onclick = () => rvAct(b.dataset.act)));
  ({ lire: rvRead, comparer: rvCompare, outils: rvTools })[RV.tab](i);
}

async function rvAct(action) {
  const i = RV.info, msg = $("#rv-msg");
  if (action === "trash" && !confirm(`Mettre « ${i.name} » à la corbeille du Mac ?`)) return;
  msg.textContent = "…";
  try {
    const r = await post("/api/review/action", { path: i.path, action });
    const next = RV.items.findIndex((x) => x.path === RV.cur);
    const list = await api("/api/review/list");
    RV.items = list.items; rvList(); rvCount();
    if (RV.items.length) rvPick(RV.items[Math.min(next, RV.items.length - 1)].path);
    else $("#rv-detail").innerHTML = `<p class="ok" style="padding:16px">${esc(r.message)}. Il ne reste plus rien à vérifier.</p>`;
  } catch (e) { msg.innerHTML = `<span class="err">${esc(e.message)}</span>`; }
}

/* ---- reading ---- */
async function rvRead(i) {
  const pane = $("#rv-pane");
  if (RV.book) { try { RV.book.destroy(); } catch { /* already gone */ } RV.book = null; }
  if (i.diagnosis.problems.length && i.read_as !== "comic" && i.read_as !== "pdf") {
    pane.innerHTML = `<p class="muted">Lecture tentée quand même… <button class="btn" id="rv-try">Essayer d'ouvrir</button></p>`;
    $("#rv-try").onclick = () => rvReadNow(i);
    return;
  }
  rvReadNow(i);
}

async function rvReadNow(i) {
  const pane = $("#rv-pane");
  try {
    if (i.read_as === "pdf") pane.innerHTML = `<iframe class="rv-frame" src="${rvUrl("file", i.path)}" title="PDF"></iframe>`;
    else if (i.read_as === "epub") await rvEpub(i);
    else if (i.read_as === "comic") await rvComic(i);
    else pane.innerHTML = `<p class="muted">Ce format (${esc(i.ext.slice(1))}) ne se lit pas ici : utilisez « Ouvrir avec le Mac ».</p>`;
  } catch (e) { pane.innerHTML = `<div class="rv-box bad">Impossible de lire ce livre : ${esc(e.message)}</div>`; }
}

async function rvEpub(i) {
  const pane = $("#rv-pane");
  pane.innerHTML = `<div class="bar"><button class="btn" id="rv-prev">‹ Précédent</button><button class="btn" id="rv-next">Suivant ›</button></div><div id="rv-epub" class="rv-frame"></div>`;
  const res = await fetch(rvUrl("file", i.path));
  if (!res.ok) throw new Error(res.statusText);
  const book = ePub(await res.arrayBuffer());
  RV.book = book;
  const rendition = book.renderTo("rv-epub", { width: "100%", height: "100%", flow: "paginated", spread: "none" });
  await Promise.race([rendition.display(), new Promise((_, rej) => setTimeout(() => rej(new Error("le livre ne s'ouvre pas (contenu illisible)")), 15000))]);
  $("#rv-next").onclick = () => rendition.next(); $("#rv-prev").onclick = () => rendition.prev();
}

async function rvComic(i) {
  const pane = $("#rv-pane"), r = await api(rvUrl("pages", i.path));
  RV.pages = r.count; RV.page = 0;
  pane.innerHTML = `<div class="bar"><button class="btn" id="rv-pp">‹</button><span class="num" id="rv-pn"></span><button class="btn" id="rv-np">›</button>
      <button class="btn" id="rv-mark">Marquer pour retrait</button><span class="small muted" id="rv-marked"></span></div>
    <div class="rv-comic"><img id="rv-img" alt=""></div>`;
  RV.marked = new Set();
  const show = () => {
    $("#rv-img").src = rvUrl("page", i.path, `&n=${RV.page}`);
    $("#rv-pn").textContent = `${RV.page + 1} / ${RV.pages}`;
    $("#rv-mark").textContent = RV.marked.has(RV.page) ? "Ne plus marquer" : "Marquer pour retrait";
    $("#rv-marked").textContent = RV.marked.size ? `${RV.marked.size} page(s) marquée(s) : voir « Outils »` : "";
  };
  const go = (d) => { RV.page = Math.min(RV.pages - 1, Math.max(0, RV.page + d)); show(); };
  $("#rv-pp").onclick = () => go(-1); $("#rv-np").onclick = () => go(1);
  $("#rv-mark").onclick = () => { RV.marked.has(RV.page) ? RV.marked.delete(RV.page) : RV.marked.add(RV.page); show(); };
  show();
}

/* ---- comparison with the library ---- */
const rvPack = (p) => (p ? [p.pages ? `${p.pages} pages` : "", p.chars ? `${nf.format(p.chars)} signes` : "", p.cover ? "couverture" : ""].filter(Boolean).join(", ") : "");
function rvCompare(i) {
  const pane = $("#rv-pane");
  const hasCover = i.read_as && i.diagnosis.problems.length === 0;
  const me = `<div class="rv-col"><h4>Ce fichier</h4>${hasCover ? `<img class="rv-cover" src="${rvUrl("cover", i.path)}" alt="" onerror="this.remove()">` : ""}
      <div><b>${esc(i.title)}</b></div><div class="small muted">${esc(i.author || "auteur inconnu")}</div>
      <div class="small num">${esc(i.ext.slice(1))} · ${size(i.size)}</div><div class="small muted">${esc(rvPack(i.pack))}</div>
      ${i.meta ? `<div class="small muted">Métadonnées de l'EPUB : ${esc([i.meta.title, i.meta.author, i.meta.year, i.meta.language].filter(Boolean).join(" · "))}</div>` : ""}</div>`;
  const others = i.library.length ? i.library.map((m) => `<div class="rv-col"><h4>Dans la bibliothèque</h4>
      <img class="rv-cover" src="/api/cover/${m.id}" alt="" onerror="this.remove()">
      <div><b>${esc(m.title)}</b></div><div class="small muted">${esc(m.author || "auteur inconnu")} · ${m.kind === "same" ? "même titre et auteur" : "même titre seulement"}</div>
      ${m.files.map((f) => `<div class="small num">${esc(f.ext.slice(1))} · ${size(f.size)} ${f.present ? `<a href="/lire?f=${f.id}" target="_blank">lire</a>` : `<span class="warn">fichier absent</span>`}
        <div class="muted">${esc(rvPack(f.pack))}</div></div>`).join("")}
      <div class="small muted">${esc(crumb(m.category))}</div></div>`).join("")
    : `<div class="rv-col"><p class="muted">Aucun livre de ce titre dans la bibliothèque : ce serait un nouveau livre.</p></div>`;
  pane.innerHTML = `<div class="rv-cmp">${me}${others}</div>`;
}

/* ---- tools ---- */
function rvTools(i) {
  const pane = $("#rv-pane"), tools = [];
  const bad = i.diagnosis.problems.length > 0;
  if (i.ext === ".epub") {
    tools.push(`<fieldset><legend>Métadonnées de l'EPUB</legend>
      <div class="rv-form"><label>Titre <input id="rv-t" value="${esc(i.meta?.title || i.title)}"></label>
      <label>Auteur <input id="rv-a" value="${esc(i.meta?.author || i.author || "")}"></label>
      <label>Langue <input id="rv-l" size="3" value="${esc(i.meta?.language || "")}" placeholder="fr"></label></div>
      <button class="btn" id="rv-save">Écrire dans l'EPUB</button> <span class="small muted">L'état d'origine est gardé dans <code>_originaux</code>.</span></fieldset>`);
  }
  if ([".epub", ".cbz", ".cbr"].includes(i.ext)) {
    tools.push(`<fieldset><legend>Réparer</legend><p class="small muted">Garde tout ce qui est encore lisible dans l'archive et l'écrit dans une nouvelle copie « (réparé) ». Un livre coupé restera incomplet.</p>
      <button class="btn ${bad ? "primary" : ""}" id="rv-fix">Réparer l'archive</button></fieldset>`);
  }
  if ([".cbz", ".cbr"].includes(i.ext)) {
    tools.push(`<fieldset><legend>BD</legend>
      <button class="btn" id="rv-cbz">${i.ext === ".cbr" || i.diagnosis.kind === "rar" ? "Convertir en CBZ" : "Reconstruire le CBZ (pages renumérotées)"}</button>
      <button class="btn" id="rv-drop" ${i.ext === ".cbz" && i.diagnosis.kind === "zip" ? "" : "disabled"}>Retirer les pages marquées (${RV.marked.size})</button>
      <p class="small muted">Marquez des pages dans l'onglet « Lire » (publicité, doublons) puis retirez-les : une copie « (allégé) » est créée.</p></fieldset>`);
  }
  if (!tools.length) tools.push(`<p class="muted">Pas d'outil de modification pour ce format ; vous pouvez l'ouvrir avec le Mac.</p>`);
  pane.innerHTML = tools.join("") + `<div id="rv-out" class="small" role="status"></div>`;
  const run = async (btn, route, body) => {
    btn.disabled = true; $("#rv-out").textContent = "En cours…";
    try {
      const r = await post(`/api/review/${route}`, body);
      $("#rv-out").innerHTML = `<span class="ok">${esc(r.message)}</span>`;
      await rvCount(); const list = await api("/api/review/list"); RV.items = list.items; rvList();
      if (r.path && r.path !== i.path) rvPick(r.path); else rvPick(i.path);
    } catch (e) { $("#rv-out").innerHTML = `<span class="err">${esc(e.message)}</span>`; btn.disabled = false; }
  };
  const on = (id, fn) => { const b = $(id); if (b) b.onclick = () => fn(b); };
  on("#rv-save", (b) => run(b, "meta", { path: i.path, title: $("#rv-t").value, author: $("#rv-a").value, language: $("#rv-l").value }));
  on("#rv-fix", (b) => run(b, "repair", { path: i.path }));
  on("#rv-cbz", (b) => run(b, "to-cbz", { path: i.path }));
  on("#rv-drop", (b) => run(b, "drop-pages", { path: i.path, pages: [...RV.marked] }));
}

$("#rv-open").onclick = () => rvOpenDialog();
$("#rv-close").onclick = () => { if (RV.book) { try { RV.book.destroy(); } catch { /* gone */ } } $("#rv").close(); rvCount(); };
$("#rv-list").onclick = (e) => { const b = e.target.closest("[data-n]"); if (b) rvPick(RV.items[+b.dataset.n].path); };
rvCount();
