"""Every page shares the scope of app.js: a top-level name declared in both makes the whole page script fail
(SyntaxError: identifier already declared), and the page then looks empty. This guards against it."""

import re
from pathlib import Path

STATIC = Path(__file__).parent.parent / "src" / "biblio" / "web" / "static"
DECLARATION = re.compile(r"^(?:const|let|var|function|async function|class)\s+([A-Za-z_$][\w$]*)", re.MULTILINE)


def declared(js: str) -> set[str]:
    return set(DECLARATION.findall(js))


def test_no_page_redeclares_a_name_of_app_js():
    shared = declared((STATIC / "app.js").read_text(encoding="utf-8"))
    clashes = {}
    for page in sorted(STATIC.glob("*.html")):
        for script in re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.DOTALL):
            both = declared(script) & shared
            if both:
                clashes[page.name] = sorted(both)
    assert not clashes, f"names declared in app.js and in a page: {clashes}"


def test_a_page_does_not_declare_the_same_top_level_name_twice():
    for page in sorted(STATIC.glob("*.html")):
        for script in re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.DOTALL):
            names = DECLARATION.findall(script)
            twice = {
                n for n in names if names.count(n) > 1 and not re.search(rf"^function {n}\b", script, re.MULTILINE)
            }
            assert not twice, f"{page.name} declares twice: {sorted(twice)}"


def test_every_api_key_has_a_label_on_the_settings_page():
    """A key known to the server but missing from the page's label table blanks the whole list of keys."""
    from biblio import settings

    page = (Path(__file__).resolve().parents[1] / "src/biblio/web/static/reglages.html").read_text(encoding="utf-8")
    table = page.split("const KEY_LABELS = {")[1].split("};")[0]
    missing = [name for name in settings.KEYS if f"{name}:" not in table]
    assert not missing, f"no label in reglages.html for: {missing}"


def test_every_menu_entry_leads_to_a_page_the_server_serves():
    """The menu of app.js lists pages by address; each one needs a route and a file (a typo gives a blank page)."""
    from fastapi.testclient import TestClient

    from biblio.web import app as webapp

    menu = re.findall(r'^\s*\["(\w+)", "(/[\w-]*)", "', (STATIC / "app.js").read_text(encoding="utf-8"), re.MULTILINE)
    assert ("web", "/web") in [(n, h) for n, h in menu] and len(menu) > 10
    client = TestClient(webapp.app)
    for _name, href in menu:
        res = client.get(href)
        assert res.status_code == 200, f"{href} is not served"
        assert "text/html" in res.headers["content-type"], href


def test_the_web_search_page_builds_its_queries_like_the_library_writes_names():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        import pytest

        pytest.skip("node is not installed")
    page = (STATIC / "web.html").read_text(encoding="utf-8")
    script = page.split("<script>")[-1].split("</script>")[0]
    functions = re.search(r"const readable = .*?const searchUrl = [^\n]*\n", script, re.DOTALL).group(0)
    code = (
        functions
        + 'const b = {title: "La Boussole d\'or", author: "Pullman, Philip", isbn: "9782070612", file_name: "Pullman_La_Boussole"};'
        + 'console.log(JSON.stringify([queryFor(b,"both"), queryFor(b,"title"), queryFor(b,"isbn"), queryFor(b,"filename"),'
        + 'queryFor({...b, isbn: ""},"isbn"), searchUrl({url: "https://x/?q="}, "dune & co")]));'
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == (
        '["La Boussole d\'or Philip Pullman","La Boussole d\'or","9782070612","Pullman La Boussole",'
        '"La Boussole d\'or Philip Pullman","https://x/?q=dune%20%26%20co"]'
    )


def test_a_page_restored_by_the_back_button_is_reloaded_so_it_never_shows_stale_data():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert re.search(r'addEventListener\("pageshow",.*e\.persisted.*location\.reload\(\)', js)


def test_the_markdown_reader_of_the_reports_renders_headings_lists_and_tables():
    import shutil
    import subprocess

    if not shutil.which("node"):
        import pytest

        pytest.skip("node is not installed")
    page = (STATIC / "app.js").read_text(encoding="utf-8")
    start = page.index("// md:start")
    end = page.index("// md:end")
    script = (
        'const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;");\n'
        + page[start:end]
        + r"""
const html = mdToHtml("# Titre\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n- **Dune** · `a.epub` : <b>x</b>\n- deux\n\nfin");
if (!html.includes("<h1>Titre</h1>") || !html.includes("<table>") || !html.includes("<td>1</td>")) { console.error(html); process.exit(1); }
if (!html.includes("<li><b>Dune</b>") || !html.includes("<code>a.epub</code>") || html.includes("<b>x</b>")) { console.error(html); process.exit(1); }
if (!html.includes("</table>") || !html.includes("</ul>") || !html.includes("<p>fin</p>")) { console.error(html); process.exit(1); }
"""
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr


def test_return_navigation_avoids_the_native_startup_screen():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    js = (STATIC / "app.js").read_text()
    start = js.index("function appGoBack(")
    end = js.index('\ndocument.addEventListener("click"', start)
    script = (
        'let back=0, assigned=""; const history={length:3,back(){back++}}; const location={origin:"http://127.0.0.1:1234",assign(p){assigned=p}}; const document={referrer:"tauri://localhost/"};\n'
        + js[start:end]
        + """
appGoBack();
if(back!==0||assigned!=="/livres") throw new Error("must avoid native splash history");
document.referrer=location.origin+"/serie?k=s"; assigned="";
appGoBack(); if(back!==1||assigned) throw new Error("must return to previous internal page");
"""
    )
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_workshop_switches_to_the_saved_books_new_id_before_refreshing():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    page = (STATIC / "atelier.html").read_text()
    code = page.split("// ---------------------------------------------------------------- saving")[1].split(
        "\n(async () =>"
    )[0]
    script = (
        """let fileId="1",BASE="/api/atelier/1", callback, fetched, replaced;
const button={}; const elements={"#save":{addEventListener(_,fn){callback=fn}},"#read":{}};
const $=(s)=>elements[s];const guard=(fn)=>fn(); const shop={forceSave:false};
const post=async()=>({file_id:2});const history={replaceState(_,__,path){replaced=path}};
const api=async(path)=>{fetched=path;return {}};const setState=()=>{};const toast=()=>{};
"""
        + code
        + """
(async()=>{await callback();if(fileId!=="2"||BASE!=="/api/atelier/2"||fetched!==BASE||replaced!=="/atelier?f=2")throw new Error("stale file id after saving");})().catch(e=>{console.error(e);process.exitCode=1});
"""
    )
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_dealing_with_a_problem_moves_on_to_the_next_one():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    page = (STATIC / "traduction.html").read_text(encoding="utf-8")
    code = page[page.index("async function goProblem(") : page.index("\nasync function goTodo(")]
    script = (
        """let flagged = [], other = 0, focused = [], shown = [], flashed = "";
const state = { part: 2, cur: 0 };
const flaggedKs = () => flagged.slice();
const nextToCheck = () => other, prevToCheck = () => other;
const focusPara = (k) => { state.cur = k; focused.push(k); };
const refreshPart = async (k) => { if (k) focusPara(k); };
const showPart = async (n) => { state.part = n; state.cur = 0; shown.push(n); flagged = [4]; };
const flash = (m) => (flashed = m);
"""
        + code
        + """
const check = (ok, what) => { if (!ok) { console.error(what, JSON.stringify({ focused, shown, flashed })); process.exit(1); } };
(async () => {
  flagged = [3, 7, 9];
  await afterFix(5, true);  // the problem of 5 is gone: on to 7, the next one, not back up to the bar
  check(focused.at(-1) === 7, "next problem in the part");
  flagged = [5, 9]; focused = [];
  await afterFix(5, true);  // 5 still has a point to check: stay there
  check(focused.at(-1) === 5, "stays on a paragraph still flagged");
  flagged = [2]; other = 6; focused = [];
  await afterFix(8, true);  // no problem after it in this part: the next part to check
  check(shown.at(-1) === 6 && focused.at(-1) === 4, "next part to check");
  flagged = []; other = 0; state.part = 2; focused = []; shown = [];
  await afterFix(8, true);
  check(flashed && !shown.length && focused.at(-1) === 8, "nothing left: says so");
  flagged = [9]; focused = [];
  await afterFix(3, false);  // a paragraph without a problem: no jump
  check(focused.join() === "3", "no jump from a paragraph without a problem");
})();
"""
    )
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
