"""Vigila Abonoteatro, busca la nota de cada obra en Atrápalo, avisa por ntfy y genera la página docs/index.html."""
import difflib
import json
import os
import re
import sys
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://www.abonoteatro.com"
STATE = Path("data.json")
DEBUG = Path("debug")
DOCS = Path("docs")
TEMPLATE = Path("page_template.html")
IGNORE = re.compile(r"/(auth|faq|consultas|incidencias|comprar|regala|logout|perfil|cuenta)|^(mailto|tel):", re.I)
NOISE = {"el", "la", "los", "las", "de", "del", "y", "un", "una", "en", "madrid", "musical", "temporada", "show", "obra"}
NOW = datetime.now(timezone.utc)
PAGE = None


# ---------- utilidades ----------
def env(name, default=""):
    return os.environ.get(name) or default


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    toks = [t for t in re.sub(r"[^a-z0-9]+", " ", s).split() if t not in NOISE and not t.isdigit()]
    return " ".join(toks)


def notify(title, message, click=None, actions=None):
    body = {"topic": env("NTFY_TOPIC"), "title": title, "message": message, "tags": ["performing_arts"]}
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions
    req = urllib.request.Request(
        "https://ntfy.sh", data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=20).read()


def match_rating(item, atrapalo):
    """Devuelve la ficha de Atrápalo que corresponde a la oferta, o None si no hay coincidencia clara."""
    full, title = " " + norm(item["text"]) + " ", norm(item["title"])
    best, best_score = None, 0.0
    for a in atrapalo:
        na = a["n"]
        if len(na) >= 5 and f" {na} " in full:  # el título de Atrápalo aparece dentro del texto
            sc = 1 + len(na) / 1000
        elif title and na:
            r = difflib.SequenceMatcher(None, title, na).ratio()
            sc = r if r >= 0.88 else 0
        else:
            sc = 0
        if sc > best_score:
            best, best_score = a, sc
    return best


def rating_text(r):
    return f"⭐ {r['score']:g}/10 · {r['count']} opiniones (Atrápalo)" if r else "Sin nota en Atrápalo (aún)"


# ---------- scraping ----------
def vis(sel):
    return ", ".join(s.strip() + ":visible" for s in sel.split(","))


EMAIL_SEL = vis("input[type=email], input[name*=mail i], input[id*=mail i], input[placeholder*=mail i]")
PWD_SEL = vis("input[type=password]")
SUBMIT_SEL = "button[type=submit], button:has-text('Iniciar sesión'), button:has-text('Continuar'), button:has-text('Entrar'), button:has-text('Siguiente')"


def shot(page, name):
    DEBUG.mkdir(exist_ok=True)
    page.screenshot(path=str(DEBUG / name), full_page=True)


def submit(page, anchor):
    """Pulsa el botón de envío del formulario/ventana donde está el campo `anchor`."""
    for scope in (anchor.locator("xpath=ancestor::form[1]"), page.locator("[role=dialog]")):
        if scope.count():
            btn = scope.locator(SUBMIT_SEL)
            if btn.count():
                btn.last.click()
                return
    page.keyboard.press("Enter")


def login(page):
    page.goto(f"{BASE}/auth/login", wait_until="networkidle")
    if page.locator(EMAIL_SEL).count() == 0:  # el formulario sale al pulsar "Iniciar sesión"
        opener = page.get_by_role("button", name=re.compile(r"iniciar sesi", re.I)).all()
        opener += page.get_by_role("link", name=re.compile(r"iniciar sesi", re.I)).all()
        for b in opener:
            try:
                b.click(timeout=3000)
                page.locator(EMAIL_SEL).first.wait_for(timeout=4000)
                break
            except Exception:
                continue
    shot(page, "login1.png")
    email = page.locator(EMAIL_SEL).first
    email.wait_for(timeout=8000)
    email.fill(env("ABONO_EMAIL"))
    if page.locator(PWD_SEL).count() == 0:  # acceso en dos pasos: primero email
        submit(page, email)
        page.locator(PWD_SEL).first.wait_for(timeout=10000)
    shot(page, "login2.png")
    pwd = page.locator(PWD_SEL).first
    secret = env("ABONO_PASSWORD")
    if not secret:
        raise RuntimeError("El secreto de la contraseña llega VACÍO al robot: revisa su nombre en Secrets y en check.yml")
    print(f"Contraseña recibida: {len(secret)} caracteres")
    pwd.click()
    pwd.press_sequentially(secret, delay=40)
    print(f"Caracteres escritos en el campo: {len(pwd.input_value())}")
    shot(page, "login2b.png")
    submit(page, pwd)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(3000)
    shot(page, "login3.png")
    if page.locator(PWD_SEL).count() > 0:
        try:
            txt = page.inner_text("body").replace("\n", " | ")[:400]
        except Exception:
            txt = ""
        raise RuntimeError(f"El formulario sigue visible tras enviar: ¿credenciales incorrectas? URL={page.url}. Texto: {txt}")



SCRAPE_JS = r"""() => {
  // Las tarjetas de obra no son enlaces: cada una es un contenedor con UN cartel (img con alt = título),
  // el nombre de la sala y un botón con precio.
  const out = [];
  document.querySelectorAll('img[alt]').forEach(img => {
    const title = (img.alt || '').trim();
    if (title.length < 3 || img.closest('header, footer, nav, [role=dialog]')) return;
    let card = img, up = img.parentElement, n = 0;
    while (up && n < 7 && up.querySelectorAll('img[alt]').length === 1) { card = up; up = up.parentElement; n++; }
    const text = (card.innerText || '').trim();
    if (!/\d,\d\d\s*€/.test(text)) return;  // sin precio no es una oferta
    const venueEl = [...card.querySelectorAll('[title]')].find(e => e.getAttribute('title').trim() !== title && e.getAttribute('title').trim().length > 2);
    const chip = card.querySelector('span[class*="border-lime"], span[class*="rounded-md"]');
    out.push({title: title,
              venue: venueEl ? venueEl.getAttribute('title').trim() : '',
              category: (chip ? chip.innerText : '').trim(),
              text: text.replace(/\s+/g, ' ')});
  });
  return out;
}"""


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()).strip("-")


def scrape_abono(page, listing_url):
    page.goto(listing_url, wait_until="networkidle")
    print(f"Leyendo {listing_url} -> URL final: {page.url}")
    if "/auth/login" in page.url:
        raise RuntimeError(f"La sesión no se inició: la web redirige al login. URL={page.url}")
    for _ in range(30):  # recorre toda la página para que carguen todas las secciones
        page.mouse.wheel(0, 1500)
        page.wait_for_timeout(450)
    page.wait_for_timeout(1500)
    DEBUG.mkdir(exist_ok=True)
    (DEBUG / "page.html").write_text(page.content(), encoding="utf-8")
    page.screenshot(path=str(DEBUG / "page.png"), full_page=False)
    found = {}
    for it in page.evaluate(SCRAPE_JS):
        title = re.sub(r"\s+", " ", it["title"]).strip()[:120]
        venue = re.sub(r"\s+", " ", it["venue"]).strip()[:80]
        # Abonoteatro no da enlace propio a cada obra: usamos una clave estable y enlazamos a la programación
        key = f"{BASE}/programacion#{slug(title)}-{slug(venue)}"
        found.setdefault(key, {"title": title, "venue": venue, "category": it["category"][:60],
                               "text": f"{title} {venue} {it['category']}"[:300]})
    return found



def scrape_atrapalo(page, urls):
    out = {}
    for url in urls:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            for _ in range(8):  # hasta 8 páginas / cargas
                for _ in range(5):
                    page.mouse.wheel(0, 5000)
                    page.wait_for_timeout(500)
                rows = page.evaluate(
                    """() => {
                      const titles = {};
                      document.querySelectorAll('a[title]').forEach(a => {
                        if (!/^Reservar/i.test(a.title) && !a.href.includes('#') && !(a.href in titles)) titles[a.href] = a.title;
                      });
                      return [...document.querySelectorAll('a[href*="#user_rating"]')].flatMap(a => {
                        const t = a.textContent.trim();
                        if (!/^\\d+([.,]\\d)?$/.test(t)) return [];
                        const url = a.href.split('#')[0];
                        let c = a.parentElement, count = 0;
                        for (let i = 0; i < 4 && c; i++, c = c.parentElement) {
                          const m = (c.innerText || '').match(/([\\d.]+)\\s+opiniones/);
                          if (m) { count = parseInt(m[1].replace(/\\./g, '')); break; }
                        }
                        return [{title: titles[url] || '', score: parseFloat(t.replace(',', '.')), count, url}];
                      });
                    }"""
                )
                for r in rows:
                    if r["title"]:
                        out[r["url"]] = r
                nxt = page.locator("a[rel=next], a:has-text('Siguiente'), button:has-text('Ver más'), button:has-text('Mostrar más')")
                if nxt.count() == 0 or not nxt.first.is_visible():
                    break
                nxt.first.click()
                page.wait_for_timeout(2500)
        except Exception as e:  # una fuente caída no debe romper todo
            print(f"AVISO: no se pudo leer {url}: {e}", file=sys.stderr)
    return [{**r, "n": norm(r["title"])} for r in out.values()]


# ---------- salida ----------
def build_page(data, pages_url):
    items = sorted(
        data["items"].values(),
        key=lambda i: (-(i["rating"]["score"] if i.get("rating") else -1), i["title"].lower()),
    )
    payload = {"updated": NOW.isoformat(), "items": items}
    html = TEMPLATE.read_text(encoding="utf-8").replace("__DATA__", json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c"))
    DOCS.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(html, encoding="utf-8")


def main():
    from playwright.sync_api import sync_playwright

    listing = env("LISTING_URL", f"{BASE}/programacion").strip()
    atra_urls = [u.strip() for u in env("ATRAPALO_URLS", "https://www.atrapalo.com/entradas/madrid/").split(",") if u.strip()]
    pages_url = env("PAGES_URL")
    first_run = not STATE.exists()
    data = json.loads(STATE.read_text()) if not first_run else {"seen": [], "items": {}, "atrapalo": [], "atrapalo_at": None}

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        ctx = browser.new_context(locale="es-ES")
        page = ctx.new_page()
        global PAGE
        PAGE = page
        login(page)
        found = scrape_abono(page, listing)
        print(f"{len(found)} ofertas detectadas")
        if not found:
            raise RuntimeError("0 ofertas detectadas: revisa debug/page.html y ajusta LISTING_URL o el selector")

        seen = set(data["seen"])
        new = [h for h in found if h not in seen]
        stale = not data["atrapalo_at"] or NOW - datetime.fromisoformat(data["atrapalo_at"]) > timedelta(hours=12)
        if new or stale or first_run:
            atra = scrape_atrapalo(ctx.new_page(), atra_urls)
            print(f"{len(atra)} fichas leídas en Atrápalo")
            if atra:
                data["atrapalo"], data["atrapalo_at"] = atra, NOW.isoformat()
        browser.close()

    items = {}
    for href, it in found.items():
        old = data["items"].get(href, {})
        items[href] = {
            "href": href,
            "title": it["title"],
            "text": it["text"],
            "category": it.get("category", ""),
            "venue": it.get("venue", ""),
            "first_seen": old.get("first_seen", NOW.isoformat()),
            "rating": None,
        }
        r = match_rating(items[href], data["atrapalo"])
        if r:
            items[href]["rating"] = {"score": r["score"], "count": r["count"], "url": r["url"], "matched": r["title"]}
    data["items"] = items
    data["seen"] = sorted(seen | set(found))

    # avisos
    view = [{"action": "view", "label": "Ver lista con notas", "url": pages_url}] if pages_url else None
    if first_run:
        notify("Abonoteatro: avisos activados", f"Todo listo. Controlo {len(found)} ofertas y te aviso de las nuevas.", pages_url or listing)
    elif len(new) <= 5:
        for h in new:
            it = items[h]
            notify(f"Nuevo: {it['title']}", rating_text(it["rating"]), h, view)
    elif new:
        lines = [f"{items[h]['title']} — {rating_text(items[h]['rating'])}" for h in new[:8]]
        notify(f"{len(new)} novedades en Abonoteatro", "\n".join(lines), pages_url or listing)

    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    build_page(data, pages_url)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        try:  # captura de lo que veía el robot, para diagnosticar
            DEBUG.mkdir(exist_ok=True)
            if PAGE is not None:
                print(f"URL final: {PAGE.url}", file=sys.stderr)
                PAGE.screenshot(path=str(DEBUG / "error.png"), full_page=True)
                (DEBUG / "error.html").write_text(PAGE.content(), encoding="utf-8")
            (DEBUG / "error.txt").write_text(str(e), encoding="utf-8")
        except Exception:
            (DEBUG / "error.txt").write_text(str(e), encoding="utf-8")
        sys.exit(1)
