/* Housekeeping on the import page: check the whole library, and the originals parked by older versions. */
const AU = { timer: null };

function auDraw(st) {
  const box = $("#au-progress"), run = st.running;
  box.hidden = !run && !st.error;
  $("#au-lib-go").disabled = run; $("#au-leg-go").disabled = run;
  $("#au-stop").hidden = !run;
  if (st.error) { box.innerHTML = `<p class="err">${esc(st.error)}</p>`; return; }
  if (run) {
    const what = st.kind === "library" ? "Bibliothèque" : "Anciens originaux";
    box.innerHTML = `<div><strong>${what}</strong> · ${st.done} / ${st.total || "…"} · ${st.found} à regarder${st.skipped ? ` · ${st.skipped} déjà vus (inchangés)` : ""}</div>
      <progress max="${st.total || 1}" value="${st.done}" style="width:100%"></progress><div class="small muted">${esc(st.current)}</div>`;
  }
}

async function auPoll() {
  const st = await api("/api/audit/status");
  auDraw(st);
  if (st.running) return;
  clearInterval(AU.timer); AU.timer = null;
  if (st.kind === "library" || st.library_found) auLibrary();
  if (st.kind === "legacy" || st.legacy_safe || st.legacy_unknown) auLegacy(st);
}
const auWatch = () => { if (!AU.timer) { AU.timer = setInterval(() => auPoll().catch(() => {}), 800); auPoll().catch(() => {}); } };

async function auLibrary() {
  const r = await api("/api/audit/results?kind=library");
  $("#au-lib-out").innerHTML = r.count
    ? `<p><b>${r.count}</b> fichier(s) à regarder${r.count > r.items.length ? ` (les ${r.items.length} premiers)` : ""} :</p>` + r.items.map((i) => `<div class="prow">
        <div><strong>${esc(i.title)}</strong> — ${esc(i.author || "auteur inconnu")} <span class="muted small num">${esc(i.ext.slice(1))} ${size(i.size)}</span>
        <div class="small">${i.problems.map(esc).join("<br>")}</div><div class="small muted"><code>${esc(i.path)}</code></div></div>
        <div class="bar"><a class="btn" href="/lire?f=${i.id}" target="_blank">Lire</a><button class="btn" data-reveal="${i.id}">Finder</button></div></div>`).join("")
    : `<p class="ok">Aucun défaut trouvé.</p>`;
  $$("[data-reveal]", $("#au-lib-out")).forEach((b) => (b.onclick = () => post(`/api/reveal/${b.dataset.reveal}`)));
}

function auLegacy(st) {
  $("#au-leg-out").innerHTML = `<p>${st.legacy_safe} original(aux) <b>retrouvé(s) dans la bibliothèque</b> (sans risque) · ${st.legacy_unknown} sans équivalent connu.</p>
    <div class="bar"><button class="btn danger" id="au-trash" ${st.legacy_safe ? "" : "disabled"}>Mettre les ${st.legacy_safe} retrouvés à la corbeille</button>
      <button class="btn" id="au-back" ${st.legacy_unknown ? "" : "disabled"}>Remettre les ${st.legacy_unknown} autres dans le dossier d'import</button></div><div id="au-leg-msg" class="small" role="status"></div>`;
  $("#au-trash").onclick = async () => {
    if (!confirm(`Mettre ${st.legacy_safe} fichiers à la corbeille du Mac ?`)) return;
    try { const r = await post("/api/audit/legacy/trash"); $("#au-leg-msg").innerHTML = r.error ? `<span class="err">${esc(r.error)} (${r.moved} déjà déplacés)</span>` : `<span class="ok">${r.moved} fichiers mis à la corbeille.</span>`; }
    catch (e) { $("#au-leg-msg").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  };
  $("#au-back").onclick = async () => {
    try { const r = await post("/api/audit/legacy/back"); $("#au-leg-msg").innerHTML = `<span class="ok">${r.moved} fichiers remis dans le dossier « a_reanalyser » : lancez l'analyse.</span>`; }
    catch (e) { $("#au-leg-msg").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  };
}

$("#au-lib-go").onclick = async () => {
  $("#au-lib-out").innerHTML = "";
  try { await post("/api/audit/library/start", { deep: $("#au-deep").checked }); auWatch(); } catch (e) { $("#au-lib-out").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
};
$("#au-leg-go").onclick = async () => {
  $("#au-leg-out").innerHTML = "";
  try { await post("/api/audit/legacy/start"); auWatch(); } catch (e) { $("#au-leg-out").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
};
$("#au-stop").onclick = () => post("/api/audit/cancel");
api("/api/audit/status").then((st) => { if (st.running) auWatch(); }).catch(() => {});
