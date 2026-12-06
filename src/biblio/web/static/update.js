/*
 * Mise à jour de l'application (commun à bibliotheque et garage) : dans un élément
 * <section id="maj" data-app="Nom affiché">, un bouton « Rechercher une mise à jour »
 * interroge /api/update/check ; si une version plus récente est publiée sur GitHub, ses notes
 * sont affichées avec un bouton d'installation (/api/update/install), après quoi l'application
 * se ferme et redémarre.
 */
(() => {
  const box = document.getElementById("maj");
  if (!box) return;
  const app = box.dataset.app || "L'application";
  const KIND = {
    macos: "application macOS", rpm: "paquet rpm (dnf)", deb: "paquet deb (apt)", appimage: "AppImage",
    source: "lancé depuis les sources", unknown: "installation non reconnue",
  };
  const escape = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  async function call(path, method = "GET") {
    const r = await fetch(path, { method, headers: { "Content-Type": "application/json" } });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : r.statusText);
    return data;
  }
  box.insertAdjacentHTML("beforeend", `
    <p><button class="btn primary" type="button" data-maj="check">Rechercher une mise à jour</button>
       <span class="small muted" data-maj="installed"></span></p>
    <div data-maj="result"></div>`);
  const result = box.querySelector('[data-maj="result"]');
  const checkBtn = box.querySelector('[data-maj="check"]');

  async function check() {
    checkBtn.disabled = true; checkBtn.textContent = "Recherche…"; result.innerHTML = "";
    try {
      const s = await call("/api/update/check");
      box.querySelector('[data-maj="installed"]').textContent = `Version installée : ${s.current} (${KIND[s.kind] || s.kind})`;
      if (s.error) { result.innerHTML = `<p class="err">${escape(s.error)}</p>`; return; }
      if (!s.newer) {
        result.innerHTML = `<p class="ok">✓ ${escape(app)} est à jour${s.latest ? ` (dernière version publiée : ${escape(s.latest)})` : ""}.${s.reason ? " " + escape(s.reason) + "." : ""}</p>`;
        return;
      }
      const notes = s.notes ? `<pre style="white-space:pre-wrap;max-height:14em;overflow:auto;font-size:12px">${escape(s.notes)}</pre>` : "";
      const link = s.html_url ? ` <a href="${escape(s.html_url)}" target="_blank" rel="noreferrer">Notes de version</a>` : "";
      const action = s.can_install
        ? `<p><button class="btn primary" type="button" data-maj="install">Installer la version ${escape(s.latest)}</button>
             <span class="small muted">${s.kind === "rpm" || s.kind === "deb" ? `Le mot de passe administrateur sera demandé, puis ${escape(app)} redémarrera.` : `${escape(app)} se fermera, sera remplacé puis redémarrera.`}</span></p>`
        : `<p class="muted">Installation automatique impossible : ${escape(s.reason)}.</p>`;
      result.innerHTML = `<p>Version <strong>${escape(s.latest)}</strong> disponible.${link}</p>${notes}${action}<p class="small" data-maj="status"></p>`;
      const install = result.querySelector('[data-maj="install"]');
      if (install) install.onclick = async () => {
        const st = result.querySelector('[data-maj="status"]');
        install.disabled = true; install.textContent = "Téléchargement et installation…"; st.textContent = "";
        try { st.className = "small ok"; st.textContent = "✓ " + (await call("/api/update/install", "POST")).message; }
        catch (e) { st.className = "small err"; st.textContent = e.message; install.disabled = false; install.textContent = `Installer la version ${s.latest}`; }
      };
    } catch (e) {
      result.innerHTML = `<p class="err">${escape(e.message)}</p>`;
    } finally {
      checkBtn.disabled = false; checkBtn.textContent = "Rechercher une mise à jour";
    }
  }
  checkBtn.onclick = check;
})();
