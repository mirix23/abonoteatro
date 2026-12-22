"""Vigila Abonoteatro, busca la nota de cada obra en Atrápalo, avisa por ntfy y genera la página docs/index.html."""
import difflib
import json
import os
import re
import sys
import time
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


def rating_text(it):
    srcs = it.get("ratings") or []
    if not srcs:
        return "Sin nota todavía"
    r = it["rating"]
    detalle = " · ".join(f"{x['source']} {x['score']:g} ({x['count']})" for x in srcs)
    return f"⭐ {r['score']:g}/10 · {detalle}"


# ---------- Teatro Madrid (segunda fuente de notas) ----------
TM = "https://teatromadrid.com"
UA = "Mozilla/5.0 (compatible; MiAbonoteatro/1.0; consulta personal de baja frecuencia)"
TM_MAX_FETCH = 150  # fichas nuevas por ejecución, para ser amables con la web
TM_BUDGET_S = 120   # tiempo máximo (segundos) dedicado a Teatro Madrid en cada ejecución


def http_get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"})
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")


def tm_index():
    """slug -> url de las fichas de Teatro Madrid, a partir de los mapas del sitio que ellos publican."""
    idx = http_get(f"{TM}/sitemap_index.xml")
    out = {}
    for sm in [u for u in re.findall(r"<loc>([^<]+)</loc>", idx) if "/espectacle-sitemap" in u]:
        try:
            xml = http_get(sm)
        except Exception as e:
            print(f"AVISO: {sm}: {e}", file=sys.stderr)
            continue
        for url in re.findall(r"<loc>([^<]+)</loc>", xml):
            m = re.search(r"/espectaculo/([^/]+)/?$", url)
            if m:
                out[m.group(1)] = url
        time.sleep(0.3)
    return out


def tm_parse(html):
    """Devuelve (nota sobre 10, nº de valoraciones) o None."""
    m1 = re.search(r'"ratingValue"\s*:\s*"?([\d.,]+)"?', html)
    m2 = re.search(r'"(?:ratingCount|reviewCount)"\s*:\s*"?(\d+)', html)
    if m1 and m2:
        v = float(m1.group(1).replace(",", "."))
        return (round(v * 2 if v <= 5 else v, 1), int(m2.group(1)))
    text = re.sub(r"<[^>]+>", " ", html)
    m = re.search(r"(\d(?:[.,]\d)?)\s*/\s*5\s*·\s*(\d[\d.]*)\s*valoraciones", text)
    if m:
        return (round(float(m.group(1).replace(",", ".")) * 2, 1), int(m.group(2).replace(".", "")))
    return None


def tm_match(title, slugs_norm):
    nt = norm(title)
    best, best_sc = None, 0.0
    for slug, ns in slugs_norm.items():
        if not ns or not nt:
            continue
        if len(ns) >= 6 and f" {ns} " in f" {nt} ":
            sc = 1 + len(ns) / 1000
        else:
            r = difflib.SequenceMatcher(None, nt, ns).ratio()
            sc = r if r >= 0.86 else 0
        if sc > best_sc:
            best, best_sc = slug, sc
    return best


def update_tm(data, titles):
    """Busca en Teatro Madrid la ficha de cada título y guarda su nota (caché de 3 días)."""
    cache = data.setdefault("tm", {})
    slugs = tm_index()
    print(f"{len(slugs)} fichas en el mapa de Teatro Madrid")
    slugs_norm = {sl: norm(sl.replace("-", " ")) for sl in slugs}
    fetched = 0
    t0 = time.time()
    for title in titles:
        if time.time() - t0 > TM_BUDGET_S:
            print("Tiempo máximo de Teatro Madrid alcanzado: el resto se completa en la próxima ejecución")
            break
        slug = tm_match(title, slugs_norm)
        if not slug:
            continue
        c = cache.get(slug)
        if c and NOW - datetime.fromisoformat(c["at"]) < timedelta(days=3):
            continue
        if fetched >= TM_MAX_FETCH:
            break
        try:
            res = tm_parse(http_get(slugs[slug]))
        except Exception as e:
            print(f"AVISO: {slugs[slug]}: {e}", file=sys.stderr)
            res = None
        fetched += 1
        cache[slug] = {"score": res[0] if res else None, "count": res[1] if res else 0, "url": slugs[slug], "at": NOW.isoformat()}
        time.sleep(0.25)
    print(f"{fetched} fichas de Teatro Madrid consultadas")
    return slugs_norm


def combine(ratings):
    """Nota global = media de las fuentes ponderada por nº de opiniones."""
    tot = sum(max(r["count"], 1) for r in ratings)
    score = sum(r["score"] * max(r["count"], 1) for r in ratings) / tot
    return {"score": round(score, 1), "count": sum(r["count"] for r in ratings), "url": ratings[0]["url"]}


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



CATEGORIES = ["Teatro / Teatro Musical", "Música", "Circo / Cabaret", "Infantil / Familiar", "Danza",
              "Parque Temático / Exposición", "Conferencia", "Monólogo", "Magia", "Deporte",
              "Visitas Guiadas / Talleres", "Cine", "FOOD AND DRINKS"]

SCRAPE_JS = r"""(cats) => {
  // Las tarjetas de obra no son enlaces: cada una es un contenedor con UN cartel (img con alt = título),
  // el nombre de la sala y un botón con precio.
  const cards = [];
  document.querySelectorAll('img[alt]').forEach(img => {
    const title = (img.alt || '').trim();
    if (title.length < 3 || img.closest('header, footer, nav, [role=dialog]')) return;
    let card = img, up = img.parentElement, n = 0;
    while (up && n < 7 && up.querySelectorAll('img[alt]').length === 1) { card = up; up = up.parentElement; n++; }
    const text = (card.innerText || '').trim();
    if (!/\d,\d\d\s*€/.test(text)) return;  // sin precio no es una oferta
    cards.push({img, card, title, text});
  });
  // Encabezados de sección (nombres de categoría) que NO están dentro de una tarjeta
  const want = new Set(cats.map(c => c.toLowerCase()));
  const markers = [];
  document.querySelectorAll('body *').forEach(e => {
    if (e.children.length) return;
    const t = (e.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
    if (!want.has(t) || cards.some(c => c.card.contains(e))) return;
    markers.push({el: e, name: (e.textContent || '').replace(/\s+/g, ' ').trim()});
  });
  return cards.map(c => {
    let cat = '';
    for (const m of markers) { if (m.el.compareDocumentPosition(c.img) & Node.DOCUMENT_POSITION_FOLLOWING) cat = m.name; else break; }
    const venueEl = [...c.card.querySelectorAll('[title]')].find(e => e.getAttribute('title').trim() !== c.title && e.getAttribute('title').trim().length > 2);
    return {title: c.title,
            venue: venueEl ? venueEl.getAttribute('title').trim() : '',
            category: cat,
            image: c.img.currentSrc || c.img.src || '',
            text: c.text.replace(/\s+/g, ' ')};
  });
}"""


PROVINCES = {"05": "Ávila", "13": "Ciudad Real", "19": "Guadalajara", "28": "Madrid", "29": "Málaga", "40": "Segovia", "45": "Toledo"}


def plain(s):
    return re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()).strip()


def province_of(address):
    """Provincia a partir de la dirección de la sala: código postal y, si no, el nombre."""
    a = address or ""
    m = re.search(r"\b(\d{5})\b", a)
    if m and m.group(1)[:2] in PROVINCES:
        return PROVINCES[m.group(1)[:2]]
    pa = f" {plain(a)} "
    for p in PROVINCES.values():
        if f" {plain(p)} " in pa:
            return p
    return ""


def events_to_found(events):
    """Convierte las obras que devuelve la API de Abonoteatro en nuestro formato."""
    found = {}
    for ev in events:
        title = re.sub(r"\s+", " ", ev.get("name") or "").strip()[:120]
        if len(title) < 2:
            continue
        enc = ev.get("enclosure") or {}
        venue = re.sub(r"\s+", " ", enc.get("name") or "").strip()[:80]
        types = [t.get("name", "") for t in (ev.get("types") or []) if t.get("name")]
        listed = (ev.get("listedType") or {}).get("name") or (types[0] if types else "")
        if listed and listed not in types:
            types.insert(0, listed)
        if types and all(norm(t).startswith("infantil") for t in types):  # solo infantil: se descarta
            continue
        photos = ev.get("photos") or []
        image = ""
        if photos and photos[0].get("id"):
            image = (f"{BASE}/_next/image?url=%2Fapi%2Fimage-proxy%3Furl%3Dhttps%253A%252F%252Fapi.abonoteatro.com"
                     f"%252Fapi%252Ffiles%252F{photos[0]['id']}%252Fraw&w=384&q=75")
        key = f"{BASE}/programacion#{slug(title)}-{slug(venue)}"
        if key in found:  # misma obra repetida: unimos categorías
            found[key]["categories"] = sorted(set(found[key]["categories"]) | set(types))
            if ev.get("id"):
                found[key]["ids"].append(ev["id"])
            continue
        found[key] = {"id": ev.get("id", ""), "ids": [ev["id"]] if ev.get("id") else [], "title": title, "venue": venue, "category": listed, "categories": types,
                      "province": province_of(enc.get("address", "")),
                      "start": (ev.get("startAt") or "")[:10], "end": (ev.get("endAt") or "")[:10],
                      "image": image, "text": f"{title} {venue} {listed}"[:300]}
    return found


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()).strip("-")


EVENTS_REQ = {}  # url y cabeceras de la petición de obras que hace la propia web


def fetch_days(ctx, total_ids, horizon=60, budget=150):
    """Pregunta a la API de Abonoteatro (con el filtro de fecha de su propia web) qué obras
    tienen función cada día de los próximos días. Devuelve ({id: [fechas]}, última_fecha_cubierta)."""
    if not EVENTS_REQ:
        return None, None
    base = EVENTS_REQ["url"].split("?")[0]
    hdr = {k: v for k, v in EVENTS_REQ["headers"].items()
           if k.lower() not in ("host", "content-length", "connection", "accept-encoding", "cookie")}
    log = []

    def collect(extra):
        ids = set()
        for pg in range(1, 15):
            r = ctx.request.get(base, params={"page": pg, "itemsPerPage": 36, **extra}, headers=hdr, timeout=15000)
            if not r.ok:
                raise RuntimeError(f"HTTP {r.status}")
            items = r.json().get("items") or []
            ids |= {e.get("id") for e in items if e.get("id")}
            if len(items) < 36:
                break
        return ids

    variants = [lambda d: {"sessionDate": d}, lambda d: {"search[sessionDate]": d},
                lambda d: {"sessionDate": d + "T00:00:00+00:00"},
                lambda d: {"search[sessionDate][after]": d, "search[sessionDate][before]": d}]
    test = (NOW + timedelta(days=3)).strftime("%Y-%m-%d")
    mk = None
    for i, v in enumerate(variants):
        try:
            got = collect(v(test))
            log.append(f"variante {i}: {len(got)} obras el {test} (de {len(total_ids)} en total)")
            if 0 < len(got) < 0.9 * len(total_ids):
                mk = v
                break
        except Exception as e:
            log.append(f"variante {i}: error {str(e)[:100]}")
    DEBUG.mkdir(exist_ok=True)
    if not mk:
        (DEBUG / "days.txt").write_text("\n".join(log + ["NO se encontró cómo filtrar por fecha"]), encoding="utf-8")
        print("AVISO: no pude consultar las funciones por día (ver debug/days.txt)", file=sys.stderr)
        return None, None
    days, last, t0 = {}, None, time.time()
    for n in range(horizon):
        if time.time() - t0 > budget:
            log.append(f"presupuesto de tiempo agotado tras {n} días")
            break
        d = (NOW + timedelta(days=n)).strftime("%Y-%m-%d")
        try:
            for i in collect(mk(d)):
                days.setdefault(i, []).append(d)
            last = d
        except Exception as e:
            log.append(f"{d}: error {str(e)[:100]}")
            break
        time.sleep(0.1)
    log.append(f"cubiertos hasta {last}; obras con función en ese periodo: {len(days)}")
    (DEBUG / "days.txt").write_text("\n".join(log), encoding="utf-8")
    print("\n".join(log[-2:]))
    return days, last


EVENT_TPL = ""  # plantilla de la ficha de una obra, p. ej. https://…/algo/{id}


def discover_event_url(page, events, listing_url):
    """Pulsa la tarjeta de una obra y mira a qué dirección navega la web. Si esa dirección
    contiene el id de la obra, la guardamos como plantilla para enlazar todas las fichas."""
    global EVENT_TPL
    cands = [e for e in events if e.get("id") and (e.get("name") or "").strip()]
    log = []
    for ev in cands[:3]:
        title = re.sub(r"\s+", " ", ev["name"]).strip()
        try:
            page.goto(listing_url, wait_until="networkidle")
            loc = page.get_by_alt_text(title, exact=True).first
            loc.scroll_into_view_if_needed(timeout=6000)
            loc.click(timeout=8000)
            page.wait_for_timeout(3500)
        except Exception as e:
            log.append(f"{title}: no se pudo pulsar ({str(e)[:120]})")
            continue
        url = page.url
        pages = page.context.pages
        if len(pages) > 1:  # la ficha se abrió en otra pestaña
            url = pages[-1].url
        log.append(f"{title} (id {ev['id']}) -> {url}")
        DEBUG.mkdir(exist_ok=True)
        try:
            page.screenshot(path=str(DEBUG / "event.png"), full_page=False)
            (DEBUG / "event.html").write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        if ev["id"] in url:
            EVENT_TPL = url.replace(ev["id"], "{id}")
            log.append(f"PLANTILLA: {EVENT_TPL}")
            break
    DEBUG.mkdir(exist_ok=True)
    (DEBUG / "event_url.txt").write_text("\n".join(log), encoding="utf-8")
    print("\n".join(log))


def scrape_abono(page, listing_url):
    api = []

    events = {}

    def on_resp(resp):
        try:
            if "json" in (resp.headers.get("content-type") or "") and "abonoteatro" in resp.url:
                if "/api/web/events?" in resp.url and "page=" in resp.url:
                    if not EVENTS_REQ:  # guardamos cómo pide la web los datos (cabeceras incluidas)
                        EVENTS_REQ.update({"url": resp.url, "headers": dict(resp.request.headers)})
                    for ev in (resp.json().get("items") or []):
                        events[ev.get("id") or len(events)] = ev
                elif len(api) < 60:
                    api.append({"url": resp.url, "status": resp.status, "body": resp.text()[:4000]})
        except Exception:
            pass

    page.on("response", on_resp)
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
    (DEBUG / "api.json").write_text(json.dumps(api, ensure_ascii=False, indent=1), encoding="utf-8")
    if len(events) >= 20:  # camino preferido: los datos estructurados que usa la propia web
        print(f"{len(events)} obras leídas de la API de Abonoteatro")
        evs = list(events.values())
        try:  # aprende la dirección de la ficha de cada obra pulsando una tarjeta
            discover_event_url(page, evs, listing_url)
        except Exception as e:
            print(f"AVISO: no pude averiguar la dirección de las fichas: {e}", file=sys.stderr)
        return events_to_found(evs)
    print("AVISO: no se recibieron datos de la API; leo las tarjetas de la pantalla", file=sys.stderr)
    found = {}
    for it in page.evaluate(SCRAPE_JS, CATEGORIES):
        title = re.sub(r"\s+", " ", it["title"]).strip()[:120]
        venue = re.sub(r"\s+", " ", it["venue"]).strip()[:80]
        if norm(it.get("category", "")).startswith("infantil"):
            continue
        # Abonoteatro no da enlace propio a cada obra: usamos una clave estable y enlazamos a la programación
        key = f"{BASE}/programacion#{slug(title)}-{slug(venue)}"
        image = re.sub(r"([?&]w=)\d+", r"\g<1>384", it.get("image", ""))
        cur = found.get(key)
        if cur:  # la misma obra sale en "Destacados" y en su categoría: nos quedamos con la categoría
            if not cur["category"] and it["category"]:
                cur["category"] = it["category"]
            continue
        found[key] = {"title": title, "venue": venue, "category": it["category"], "image": image,
                      "text": f"{title} {venue} {it['category']}"[:300]}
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
    payload = {"updated": NOW.isoformat(), "items": items, "horizon": data.get("horizon") or ""}
    html = TEMPLATE.read_text(encoding="utf-8").replace("__DATA__", json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c"))
    DOCS.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(html, encoding="utf-8")


def main():
    from playwright.sync_api import sync_playwright

    listing = env("LISTING_URL", f"{BASE}/programacion").strip()
    atra_urls = [u.strip() for u in env("ATRAPALO_URLS", "https://www.atrapalo.com/entradas/madrid/").split(",") if u.strip()]
    pages_url = env("PAGES_URL")
    first_run = not STATE.exists()
    data = json.loads(STATE.read_text()) if not first_run else {"seen": [], "items": {}, "atrapalo": [], "atrapalo_at": None, "tm": {}}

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
        days_stale = not data.get("days_at") or NOW - datetime.fromisoformat(data["days_at"]) > timedelta(hours=6)
        if new or days_stale or first_run:
            try:
                all_ids = {i for it in found.values() for i in it.get("ids", [])}
                days, last = fetch_days(ctx, all_ids)
                if days is not None:
                    data["days"], data["horizon"], data["days_at"] = days, last, NOW.isoformat()
            except Exception as e:  # sin este dato el filtro de fecha usa el periodo en cartel
                print(f"AVISO: funciones por día no disponibles: {e}", file=sys.stderr)
        browser.close()

    slugs_norm = {}
    if new or stale or first_run:
        try:
            slugs_norm = update_tm(data, sorted({it["title"] for it in found.values()}))
        except Exception as e:  # una fuente caída no debe romper todo
            print(f"AVISO: Teatro Madrid no disponible: {e}", file=sys.stderr)
    if not slugs_norm and data.get("tm"):
        slugs_norm = {sl: norm(sl.replace("-", " ")) for sl in data["tm"]}

    if EVENT_TPL:
        data["event_tpl"] = EVENT_TPL
    tpl = EVENT_TPL or data.get("event_tpl", "")
    # Una sola vez: las obras que ya existían antes de este cambio dejan de contar como "nuevas"
    baseline = not data.get("baseline_done")
    old_known = set(data["seen"])
    day_map, has_days = data.get("days") or {}, bool(data.get("days_at"))
    items = {}
    for href, it in found.items():
        old = data["items"].get(href, {})
        first_seen = old.get("first_seen", NOW.isoformat())
        if baseline and href in old_known:
            first_seen = "2026-01-01T00:00:00+00:00"
        dd = sorted({d for i in it.get("ids", []) for d in day_map.get(i, [])}) if has_days else None
        items[href] = {
            "days": dd,
            "href": href,
            "url": tpl.replace("{id}", it["id"]) if tpl and it.get("id") else "",
            "title": it["title"],
            "text": it["text"],
            "category": it.get("category", ""),
            "categories": it.get("categories") or ([it["category"]] if it.get("category") else []),
            "province": it.get("province", ""),
            "start": it.get("start", ""),
            "end": it.get("end", ""),
            "venue": it.get("venue", ""),
            "image": it.get("image", ""),
            "first_seen": first_seen,
            "rating": None,
        }
        srcs = []
        r = match_rating(items[href], data["atrapalo"])
        if r:
            srcs.append({"source": "Atrápalo", "score": r["score"], "count": r["count"], "url": r["url"]})
        slug = tm_match(it["title"], slugs_norm) if slugs_norm else None
        c = data.get("tm", {}).get(slug) if slug else None
        if c and c.get("score") is not None:
            srcs.append({"source": "Teatro Madrid", "score": c["score"], "count": c["count"], "url": c["url"]})
        items[href]["ratings"] = srcs
        items[href]["rating"] = combine(srcs) if srcs else None
    data["items"] = items
    data["baseline_done"] = True
    data["seen"] = sorted(seen | set(found))

    # avisos
    abono_btn = [{"action": "view", "label": "Abrir Abonoteatro", "url": f"{BASE}/programacion"}]
    if first_run:
        notify("Abonoteatro: avisos activados", f"Todo listo. Controlo {len(found)} ofertas y te aviso de las nuevas.", pages_url or listing)
    elif len(new) <= 5:
        for h in new:
            it = items[h]
            btn = [{"action": "view", "label": "Abrir Abonoteatro", "url": it.get("url") or f"{BASE}/programacion"}]
            notify(f"Nuevo: {it['title']}", rating_text(it), pages_url or h, btn)
    elif new:
        lines = [f"{items[h]['title']} — {rating_text(items[h])}" for h in new[:8]]
        notify(f"{len(new)} novedades en Abonoteatro", "\n".join(lines), pages_url or listing, abono_btn)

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
