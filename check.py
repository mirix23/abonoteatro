"""Vigila Abonoteatro, busca la nota de cada obra en Atrápalo, avisa por ntfy y genera la página docs/index.html."""
import difflib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from html.parser import HTMLParser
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


def notify(title, message, click=None, actions=None, priority=None):
    body = {"topic": env("NTFY_TOPIC"), "title": title, "message": message, "tags": ["performing_arts"]}
    if priority:
        body["priority"] = priority
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions
    req = urllib.request.Request(
        "https://ntfy.sh", data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=20).read()


def same_title(a, b):
    """Mismas palabras (ya normalizadas), en cualquier orden. Un título de una sola palabra genérica no identifica nada."""
    ta, tb = a.split(), b.split()
    if len(ta) == 1 and ta[0] in {"tour", "concierto", "espectaculo", "visita", "taller", "cine", "teatro", "entradas"}:
        return False
    return bool(ta) and sorted(ta) == sorted(tb)


# palabras demasiado comunes para dar por buena una coincidencia
GENERIC_TITLE = {"tour", "concierto", "show", "espectaculo", "visita", "taller", "entradas", "teatro", "noche", "gran", "nuevo",
                 "nueva", "vivo", "directo", "experience", "experiencia", "festival", "cine", "fiesta", "tarde", "mejor"}
GENERIC_VENUE = {"teatro", "teatros", "sala", "espacio", "gran", "club", "centro", "auditorio", "cultural"}


def venue_ok(v1, v2):
    """True / False si las dos salas se conocen y comparten (o no) alguna palabra distintiva; None si falta alguna."""
    a, b = set((v1 or "").split()) - GENERIC_VENUE, set((v2 or "").split()) - GENERIC_VENUE
    if not a or not b:
        return None
    return bool(a & b)


def title_kind(a, b, vok):
    """'exact' (mismas palabras), 'approx' (todas las palabras del título más corto están en el otro, o se escriben casi igual)
    o None. Con la sala confirmada (vok) se exige menos al título; sin sala conocida, más."""
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return None
    if same_title(a, b):
        return "exact"
    sa, sb = set(ta), set(tb)
    small, big = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if len(small) >= (2 if vok else 3) and small <= big and (small - GENERIC_TITLE):
        return "approx"
    if min(len(a), len(b)) >= 8 and difflib.SequenceMatcher(None, a, b).ratio() >= (0.9 if vok else 0.93):
        return "approx"
    return None


def best_match(title, venue, entries, venue_key=None):
    """Busca en otra web el mismo evento. Prefiere la coincidencia exacta; si no hay, una aproximada siempre que la sala
    no la contradiga. Si hay varias candidatas igual de buenas, no se asigna ninguna (mejor sin nota que una equivocada).
    Devuelve (entrada, 'exact'|'approx') o (None, None)."""
    nt, nv = norm(title), norm(venue or "")
    exact, approx = [], []
    for e in entries:
        vok = venue_ok(nv, e.get(venue_key, "")) if venue_key else None
        if vok is False:
            continue  # mismo nombre pero otra sala: probablemente otra producción
        k = title_kind(nt, e["n"], vok)
        if k == "exact":
            exact.append((vok, e))
        elif k == "approx":
            approx.append((difflib.SequenceMatcher(None, nt, e["n"]).ratio(), e))
    if exact:
        same_room = [e for vok, e in exact if vok]
        pool = same_room or [e for _, e in exact]
        if venue_key is None:
            return max(pool, key=lambda e: e.get("count", 0)), "exact"  # sin sala: la ficha con más opiniones
        return (pool[0], "exact") if len(pool) == 1 else (None, None)
    if approx:
        approx.sort(key=lambda x: -x[0])
        if len(approx) == 1 or approx[0][0] - approx[1][0] >= 0.05:
            return approx[0][1], "approx"
    return None, None


def match_rating(item, atrapalo):
    return best_match(item["title"], item.get("venue", ""), atrapalo)


def match_fever(item, fever):
    return best_match(item["title"], item.get("venue", ""), fever, venue_key="nv")


def primary_sources(item, data, href):
    """Atrápalo y Fever: las webs con más opiniones. Devuelve {'Atrápalo': (entrada, tipo), 'Fever': (entrada, tipo)} con las que haya."""
    out = {}
    r, kind = match_rating(item, data.get("atrapalo") or [])
    if not r:  # no sale en los listados: ficha individual verificada por título, sala y fechas
        ev = (data.get("atra_ev") or {}).get(href) or {}
        if ev.get("entry"):
            r, kind = ev["entry"], ("approx" if ev["entry"].get("approx") else "exact")
    if r:
        out["Atrápalo"] = (r, kind)
    fv, kind = match_fever(item, data.get("fever") or [])
    if fv:
        out["Fever"] = (fv, kind)
    return out


def covered(prim):
    """Con Atrápalo y Fever, ambas con opiniones, no hace falta consultar más fuentes."""
    return len(prim) == 2 and all(e["count"] > 0 for e, _ in prim.values())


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


def tm_match2(title, slugs_norm):
    e, kind = best_match(title, "", [{"n": ns, "slug": sl} for sl, ns in slugs_norm.items() if ns])
    return (e["slug"], kind) if e else (None, None)


def tm_match(title, slugs_norm):
    return tm_match2(title, slugs_norm)[0]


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


def combine(ratings, equal=False):
    """Nota global = media de las fuentes ponderada por nº de opiniones (teatro), o media simple de todas
    las webs (cine, donde muchas fuentes no dan el número de votos)."""
    if equal:
        score = sum(r["score"] for r in ratings) / len(ratings)
    else:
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


FEVER_URLS = ",".join(f"https://feverup.com/es/madrid/{s}" for s in (
    "teatro-comedia-espectaculos", "teatro", "monologos", "musicales", "magia-mentalismo", "shows-improvisacion"))


def scrape_fever(page, urls):
    """Fever muestra en sus listados la nota de usuarios sobre 5 y el nº de valoraciones: '4.0 (495)'."""
    out = {}
    for url in urls:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            for _ in range(10):  # carga el resto de tarjetas del listado
                page.mouse.wheel(0, 4000)
                page.wait_for_timeout(450)
            rows = page.evaluate(
                """() => [...document.querySelectorAll('a[href*="/m/"]')].flatMap(a => {
                      const t = (a.innerText || '').replace(/\\s+/g, ' ').trim();
                      const m = t.match(/(?:^|\\s)(\\d\\.\\d)\\s*\\(([\\d.]+)\\)/);
                      const ttl = a.getAttribute('title') || '';
                      if (!m || !ttl) return [];
                      return [{title: ttl, text: t, score: parseFloat(m[1]), count: parseInt(m[2].replace(/\\./g, '')), url: a.href.split('?')[0]}];
                    })"""
            )
            for r in rows:
                title, venue = r["title"], ""
                parts = title.rsplit(" - ", 1)
                if len(parts) == 2 and r["text"].startswith(parts[1]):  # el título acaba en " - <sala>"
                    title, venue = parts
                title = re.sub(r"\s+-\s+[^-]*\bde Madrid$", "", title).strip()
                if r["score"] > 0 and r["count"] > 0:
                    out[r["url"]] = {"title": title, "score": round(r["score"] * 2, 1), "count": r["count"],
                                     "url": r["url"], "n": norm(title), "nv": norm(venue)}
        except Exception as e:  # una fuente caída no debe romper todo
            print(f"AVISO: no se pudo leer {url}: {e}", file=sys.stderr)
    return list(out.values())


# ---------- Atrápalo: fichas individuales (catálogo completo vía sitemap) ----------
ATRA_SITEMAP = "https://www.atrapalo.com/sitemaps/esp_events.xml.gz"
ES_MONTHS = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
             "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}


def atra_catalog():
    """Todas las fichas de espectáculos de Atrápalo (su sitemap público), como [{'n': título del enlace normalizado, 'url', 'slug'}]."""
    import gzip
    req = urllib.request.Request(ATRA_SITEMAP, headers={"User-Agent": UA})
    xml = gzip.decompress(urllib.request.urlopen(req, timeout=60).read()).decode("utf-8", "replace")
    out = []
    for url in re.findall(r"<loc>\s*(https://www\.atrapalo\.com/entradas/[^<\s]+_e\d+/?)\s*</loc>", xml):
        slug = re.sub(r"_e\d+/?$", "", url.rstrip("/").split("/entradas/", 1)[1])
        out.append({"n": norm(slug.replace("-", " ")), "url": url.rstrip("/") + "/", "slug": slug})
    return out


def title_variants(title):
    """El título completo y, además, su parte principal: lo que va antes de ' - ', ': ' o ', ' (quitando paréntesis).
    Abonoteatro añade subtítulos ('PEGADOS - UN MUSICAL DIFERENTE') que otras webs no llevan ('Pegados')."""
    t = re.sub(r"\([^)]*\)", " ", title)
    base = re.split(r"\s+[-–—]\s+|:\s+|,\s+", t, maxsplit=1)[0].strip()
    out = [(title, False)]
    if base and norm(base) != norm(title) and len(norm(base)) >= 5:
        out.append((base, True))
    return out


def atra_candidates(title, catalog_index, k=4):
    """Fichas del catálogo cuyo enlace encaja con el título: primero las de mismas palabras, luego las parecidas.
    Devuelve [(ficha, texto_variante o None)]: si el encaje es con la parte principal del título (variante), hay
    que confirmarlo luego con la sala."""
    out, seen_urls = [], set()
    for text, is_var in title_variants(title):
        nt = norm(text)
        toks = set(nt.split()) - GENERIC_TITLE
        pool = {}
        for t in toks:
            for e in catalog_index.get(t, []):
                pool[e["url"]] = e
        exact, approx = [], []
        for e in pool.values():
            kind = title_kind(nt, e["n"], None)
            if kind == "exact":
                exact.append(e)
            elif kind == "approx" and not is_var:
                approx.append((difflib.SequenceMatcher(None, nt, e["n"]).ratio(), e))
        approx.sort(key=lambda x: -x[0])
        for e in exact[:k] + [e for _, e in approx[: max(0, k - len(exact))]]:
            if e["url"] not in seen_urls:
                seen_urls.add(e["url"])
                out.append((e, text if is_var else None))
    return out[:k + 2]


def parse_atra_dates(text):
    """'Del 27 dic. (diciembre) 2026 al 7 feb. (febrero) 2027' -> ('2026-12-27', '2027-02-07'); una sola fecha -> la misma dos veces."""
    i = text.find("Fechas")
    seg = text[i:i + 300] if i >= 0 else text[:2000]
    ds = []
    for d, mon, y in re.findall(r"(\d{1,2})\s+\S+\s*\((\w+)\)\s*(\d{4})", seg):
        if mon.lower() in ES_MONTHS:
            ds.append(f"{int(y):04d}-{ES_MONTHS[mon.lower()]:02d}-{int(d):02d}")
    return (min(ds), max(ds)) if ds else ("", "")


def parse_atra_page(h1, venue, text):
    m = re.search(r"(\d{1,2}[.,]\d{1,2})\s*Opiniones", text)
    if not m:
        return None
    c = re.search(r"Ver las (\d[\d.]*) opiniones", text) or re.search(r"(\d[\d.]*)\s+opiniones", text)
    start, end = parse_atra_dates(text)
    return {"h1": h1.strip(), "venue": venue.strip(), "start": start, "end": end,
            "score": round(float(m.group(1).replace(",", ".")), 1),
            "count": int(re.sub(r"\D", "", c.group(1))) if c else 0}


def atra_verify(item, pg, variant=None):
    """¿La ficha de Atrápalo es el mismo evento? Título + sala + fechas (si la ficha las da).
    Si el encaje es solo con la parte principal del título (variante), la sala tiene que coincidir sí o sí."""
    vok = venue_ok(norm(item.get("venue", "")), norm(pg.get("venue", "")))
    if vok is False:
        return None
    if variant:
        if vok is not True:
            return None
        s, e = item.get("start", ""), item.get("end", "")
        if pg.get("start") and s and e and (pg["start"] > e or pg["end"] < s):
            return None
        return "approx" if title_kind(norm(variant), norm(pg.get("h1", "")), vok) == "exact" else None
    s, e = item.get("start", ""), item.get("end", "")
    if pg.get("start") and s and e and (pg["start"] > e or pg["end"] < s):
        return None  # otras fechas: otra producción
    tk = title_kind(norm(item["title"]), norm(pg.get("h1", "")), vok)
    if tk is None:
        return None
    if vok is None and tk != "exact":
        return None  # sin sala que confirme, el título tiene que ser idéntico
    return "approx" if (tk == "approx" or vok is None) else "exact"


def update_atrapalo_events(page, data, found, listing):
    """Para los eventos que no salen en los listados de Atrápalo, busca su ficha en el catálogo y la verifica."""
    ev_cache = data.setdefault("atra_ev", {})
    pg_cache = data.setdefault("atra_pages", {})
    todo = []
    for href, it in found.items():
        if any(norm(c).startswith("cine") for c in (it.get("categories") or [it.get("category", "")])):
            continue
        if best_match(it["title"], it.get("venue", ""), listing)[0]:
            continue
        c = ev_cache.get(href)
        if c and NOW - datetime.fromisoformat(c["at"]) < timedelta(days=7 if c.get("entry") else 2):
            continue
        todo.append((href, it))
    if not todo:
        return
    catalog = atra_catalog()
    index = {}
    for e in catalog:
        for t in set(e["n"].split()) - GENERIC_TITLE:
            index.setdefault(t, []).append(e)
    print(f"{len(catalog)} fichas en el catálogo de Atrápalo; buscando {len(todo)} eventos sin nota")
    t0, fetched = time.time(), 0
    for href, it in todo:
        entry = None
        for cand, variant in atra_candidates(it["title"], index):
            pg = pg_cache.get(cand["url"])
            if not pg or NOW - datetime.fromisoformat(pg["at"]) > timedelta(days=7):
                if time.time() - t0 > ATRA_BUDGET_S:
                    break
                try:
                    page.goto(cand["url"], wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(700)
                    raw = page.evaluate("""() => {
                        const h = document.querySelector('h1');
                        const l = document.querySelector('a[href*="/entradas/"][href*="_l"]');
                        return {h1: h ? h.textContent : '', venue: l ? l.textContent : '', text: document.body.innerText};
                    }""")
                    parsed = parse_atra_page(raw["h1"], raw["venue"], raw["text"])
                    pg = {"at": NOW.isoformat(), "ok": bool(parsed), **(parsed or {})}
                except Exception as e:
                    print(f"AVISO: no se pudo leer {cand['url']}: {str(e)[:80]}", file=sys.stderr)
                    continue
                pg_cache[cand["url"]] = pg
                fetched += 1
                time.sleep(0.6)
            if pg.get("ok"):
                kind = atra_verify(it, pg, variant)
                if kind:
                    entry = {"title": pg["h1"], "score": pg["score"], "count": pg["count"], "url": cand["url"], "approx": kind == "approx"}
                    break
        if time.time() - t0 > ATRA_BUDGET_S and not entry:
            continue  # sin tiempo: se reintenta en la próxima ejecución
        ev_cache[href] = {"at": NOW.isoformat(), "entry": entry}
    print(f"{fetched} fichas de Atrápalo leídas; {sum(1 for h, _ in todo if (ev_cache.get(h) or {}).get('entry'))} eventos enlazados")


ATRA_BUDGET_S = 180


# ---------- Revista Godot (media de críticos, sobre 5) ----------
GODOT_URL = "https://revistagodot.com/valoraciones-obras-de-teatro/"


class _Rows(HTMLParser):
    """Recoge las filas de las tablas de una página como listas de textos de celda."""

    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


def godot_parse(html):
    p = _Rows()
    p.feed(html)
    out = []
    for row in p.rows:
        if len(row) < 3:
            continue
        try:
            media = float(row[1].replace(",", "."))
        except ValueError:
            continue  # cabecera, o obra con menos de 3 valoraciones (sin media)
        votes = sum(1 for c in row[2:] if re.fullmatch(r"\d+([.,]\d+)?", c))
        title = re.sub(r"\([^)]*\)", " ", row[0]).strip()  # "La Verbena de la Paloma (T. Zarzuela)" -> sin la sala
        if title and media > 0 and votes:
            out.append({"title": title, "score": round(media * 2 if media <= 5 else media, 1), "count": votes,
                        "url": GODOT_URL, "n": norm(title)})
    return out


def scrape_godot():
    req = urllib.request.Request(GODOT_URL, headers={"User-Agent": UA})
    return godot_parse(urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace"))


def match_godot(item, godot):
    return best_match(item["title"], item.get("venue", ""), godot)


# ---------- Cine: FilmAffinity e IMDb (media simple, sin ponderar por votos) ----------
# IMDb se lee de sus conjuntos de datos oficiales (datasets.imdbws.com, uso personal no comercial),
# no de sus páginas, cuyo robots.txt prohíbe a los robots.
FILM_BUDGET_S = 150  # tiempo máximo por ejecución; lo que falte se completa en las siguientes


def ascii_slug(s, sep):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", sep, s).strip(sep)


def _clean_year(t):
    return re.sub(r"\s*\(\d{4}\)\s*$", "", t).strip()


def film_sources(page, title):
    """Nota de FilmAffinity (sobre 10) y, si la encuentra, el título original y el año de la película.
    El título de Abonoteatro puede estar en español o en inglés: se acepta la ficha si el título en
    español O el título original tienen exactamente las mismas palabras; si hay duda, no cuenta."""
    nt = norm(title)
    srcs, orig, year = [], "", None
    try:
        page.goto("https://www.filmaffinity.com/es/search.php?stext=" + urllib.parse.quote(title) + "&stype=title",
                  wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(800)
        if re.search(r"/film\d+\.html", page.url):  # un único resultado: FilmAffinity redirige a la ficha
            links = [page.url]
        else:
            cands = page.eval_on_selector_all('a[href*="/film"][href$=".html"]',
                                              "els => els.map(e => ({t: (e.title || e.textContent || '').trim(), h: e.href}))")
            exact = [c["h"] for c in cands if c["t"] and same_title(norm(_clean_year(c["t"])), nt)]
            # título en español idéntico, o (título en inglés) los primeros resultados, que se verifican por el título original
            links = exact[:1] or list(dict.fromkeys(c["h"] for c in cands))[:3]
        for link in links:
            if page.url != link:
                page.goto(link, wait_until="domcontentloaded", timeout=30000)
            txt = page.evaluate("""() => {
                const r = document.querySelector('#movie-rat-avg');
                const dd = [...document.querySelectorAll('dt')].find(d => /original/i.test(d.textContent));
                const y = document.querySelector('[itemprop="datePublished"]');
                const rc = document.querySelector('[itemprop="ratingCount"]');
                return {r: r ? (r.getAttribute('content') || r.textContent) : '', o: dd && dd.nextElementSibling ? dd.nextElementSibling.textContent : '',
                        h1: (document.querySelector('h1') || {}).textContent || '', y: y ? y.textContent : '',
                        c: rc ? (rc.getAttribute('content') || rc.textContent) : ''};
            }""")
            o = re.sub(r"\s+", " ", txt.get("o") or "").strip()
            o = re.sub(r"\s*aka.*$", "", o, flags=re.I)
            m = re.search(r"\d+([.,]\d+)?", txt.get("r") or "")
            if m and (same_title(norm(_clean_year(txt.get("h1", ""))), nt) or (o and same_title(norm(o), nt))):
                fc = re.sub(r"\D", "", txt.get("c") or "")
                srcs.append({"source": "FilmAffinity", "score": round(float(m.group(0).replace(",", ".")), 1),
                             "count": int(fc) if fc else 0, "url": link})
                orig = o
                ym = re.search(r"(19|20)\d\d", txt.get("y") or "") or re.search(r"\(((?:19|20)\d\d)\)", txt.get("h1") or "")
                year = int(ym.group(0).strip("()")) if ym else None
                break
    except Exception as e:
        print(f"AVISO: FilmAffinity no disponible para {title!r}: {str(e)[:100]}", file=sys.stderr)
    return srcs, orig, year


def update_films(page, data, titles):
    """Con caché: 7 días si hubo resultado, 2 días si no. Se detiene al agotar el tiempo."""
    cache = data.setdefault("films", {})
    t0, done = time.time(), 0
    for title in titles:
        nt = norm(title)
        c = cache.get(nt)
        if c and "title" in c and NOW - datetime.fromisoformat(c["at"]) < timedelta(days=7 if c["srcs"] else 2):
            continue
        if time.time() - t0 > FILM_BUDGET_S:
            print("Tiempo máximo de notas de cine alcanzado: el resto se completa en la próxima ejecución")
            break
        srcs, orig, year = film_sources(page, title)
        cache[nt] = {"at": NOW.isoformat(), "srcs": srcs, "orig": orig, "year": year, "title": title}
        done += 1
        time.sleep(1)
    print(f"{done} películas consultadas")


IMDB_BASICS = "https://datasets.imdbws.com/title.basics.tsv.gz"
IMDB_RATINGS = "https://datasets.imdbws.com/title.ratings.tsv.gz"


def imdb_lookup(basics, ratings, wants):
    """basics / ratings: líneas (bytes) de los TSV oficiales de IMDb. wants: {clave: {"names": {títulos normalizados}, "year": año o None}}.
    Devuelve {clave: (tconst, nota, votos)}. Solo se acepta una ficha si el título (original o local) tiene
    exactamente las mismas palabras y el año coincide (±1); si hay duda, no se asigna nada."""
    names = set().union(*(w["names"] for w in wants.values())) if wants else set()
    index = {}
    for raw in basics:
        if b"\tmovie\t" not in raw:
            continue
        f = raw.decode("utf-8", "replace").rstrip("\n").split("\t")
        if len(f) < 6 or f[1] != "movie":
            continue
        for nm in {norm(f[2]), norm(f[3])}:
            if nm and nm in names:
                index.setdefault(nm, []).append((f[0], int(f[5]) if f[5].isdigit() else None))
    wanted = {t for v in index.values() for t, _ in v}
    rates = {}
    for raw in ratings:
        f = raw.decode("utf-8", "replace").rstrip("\n").split("\t")
        if len(f) >= 3 and f[0] in wanted:
            try:
                rates[f[0]] = (float(f[1]), int(f[2]))
            except ValueError:
                pass
    out = {}
    for key, w in wants.items():
        cands = {}
        for nm in w["names"]:
            for t, y in index.get(nm, []):
                if t in rates and (w["year"] is None or y is None or abs(y - w["year"]) <= 1):
                    cands[t] = rates[t]
        if len(cands) == 1 or (cands and w["year"] is not None):  # varias películas con ese título y sin año: no se arriesga
            t = max(cands, key=lambda k: cands[k][1])
            out[key] = (t, cands[t][0], cands[t][1])
    return out


def _gz_lines(url):
    import gzip
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return gzip.GzipFile(fileobj=urllib.request.urlopen(req, timeout=90))


def update_imdb(data):
    """Añade la nota de IMDb a cada película (caché: 7 días si hubo nota, 2 si no)."""
    cache = data.get("films", {})
    wants = {}
    for key, c in cache.items():
        if not c.get("title"):
            continue
        has = any(x["source"] == "IMDb" for x in c["srcs"])
        if c.get("imdb_at") and NOW - datetime.fromisoformat(c["imdb_at"]) < timedelta(days=7 if has else 2):
            continue
        names = {n for n in (norm(c.get("orig", "")), norm(c["title"])) if n}
        if names:
            wants[key] = {"names": names, "year": c.get("year")}
    if not wants:
        return
    print(f"Leyendo los datos oficiales de IMDb para {len(wants)} películas…")
    res = imdb_lookup(_gz_lines(IMDB_BASICS), _gz_lines(IMDB_RATINGS), wants)
    for key in wants:
        c = cache[key]
        c["srcs"] = [x for x in c["srcs"] if x["source"] != "IMDb"]
        if key in res:
            t, sc, votes = res[key]
            c["srcs"].append({"source": "IMDb", "score": round(sc, 1), "count": votes, "url": f"https://www.imdb.com/title/{t}/"})
        c["imdb_at"] = NOW.isoformat()
    print(f"{len(res)} películas con nota de IMDb")


# ---------- salida ----------
def build_page(data, pages_url):
    items = sorted(
        data["items"].values(),
        key=lambda i: (-(i["rating"]["score"] if i.get("rating") else -1), i["title"].lower()),
    )
    # m = votos de referencia de la media bayesiana. Por defecto manda page_template.html (20 teatro, 500 cine);
    # si defines las variables RATING_M_TEATRO / RATING_M_CINE en el workflow, mandan ellas.
    m = {}
    for k, name in (("teatro", "RATING_M_TEATRO"), ("cine", "RATING_M_CINE")):
        if env(name).strip().isdigit() and int(env(name)) > 0:
            m[k] = int(env(name))
    payload = {"updated": NOW.isoformat(), "items": items, "horizon": data.get("horizon") or "", "config": {"m": m}}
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
            try:
                update_atrapalo_events(ctx.new_page(), data, found, data.get("atrapalo") or [])
            except Exception as e:
                print(f"AVISO: catálogo de Atrápalo no disponible: {e}", file=sys.stderr)
            fever = scrape_fever(ctx.new_page(), [u.strip() for u in env("FEVER_URLS", FEVER_URLS).split(",") if u.strip()])
            print(f"{len(fever)} fichas con nota leídas en Fever")
            if fever:
                data["fever"] = fever
            try:
                godot = scrape_godot()
                print(f"{len(godot)} obras con media en Revista Godot")
                if godot:
                    data["godot"] = godot
            except Exception as e:
                print(f"AVISO: Revista Godot no disponible: {e}", file=sys.stderr)
        days_stale = not data.get("days_at") or NOW - datetime.fromisoformat(data["days_at"]) > timedelta(hours=6)
        if new or days_stale or first_run:
            try:
                all_ids = {i for it in found.values() for i in it.get("ids", [])}
                days, last = fetch_days(ctx, all_ids)
                if days is not None:
                    data["days"], data["horizon"], data["days_at"] = days, last, NOW.isoformat()
            except Exception as e:  # sin este dato el filtro de fecha usa el periodo en cartel
                print(f"AVISO: funciones por día no disponibles: {e}", file=sys.stderr)
        film_titles = sorted({it["title"] for it in found.values()
                              if any(norm(c).startswith("cine") for c in (it.get("categories") or [it.get("category", "")]))})
        if film_titles:
            try:
                update_films(ctx.new_page(), data, film_titles)
            except Exception as e:
                print(f"AVISO: notas de cine no disponibles: {e}", file=sys.stderr)
            try:
                update_imdb(data)
            except Exception as e:
                print(f"AVISO: IMDb no disponible: {e}", file=sys.stderr)
        browser.close()

    slugs_norm = {}
    if new or stale or first_run:
        try:
            pending = sorted({it["title"] for h, it in found.items()
                              if not covered(primary_sources({"title": it["title"], "venue": it.get("venue", ""), "text": it["text"]}, data, h))})
            print(f"{len(found) - len(pending)} obras ya cubiertas por Atrápalo y Fever; Teatro Madrid se consulta para el resto")
            slugs_norm = update_tm(data, pending) if pending else {}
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
    approx_log = []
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

        def add(name, entry, kind, score=None, count=None, url=None):
            srcs.append({"source": name, "score": entry["score"] if score is None else score,
                         "count": entry["count"] if count is None else count, "url": entry["url"] if url is None else url,
                         **({"approx": True} if kind == "approx" else {})})
            if kind == "approx":
                approx_log.append(f"{name}: «{it['title']}» [{it.get('venue', '')}]  ≈  «{entry.get('title', '')}»")

        prim = primary_sources(items[href], data, href)
        for name in ("Atrápalo", "Fever"):
            if name in prim:
                add(name, *prim[name])
        if not covered(prim):  # el resto de fuentes solo complementan lo que falte de Atrápalo / Fever
            slug, kind = tm_match2(it["title"], slugs_norm) if slugs_norm else (None, None)
            c = data.get("tm", {}).get(slug) if slug else None
            if c and c.get("score") is not None:
                add("Teatro Madrid", {**c, "title": slug.replace("-", " ")}, kind)
            gd, kind = match_godot(items[href], data.get("godot") or [])
            if gd:
                add("Revista Godot", gd, kind)
        is_film = any(norm(c).startswith("cine") for c in items[href]["categories"])
        if is_film:
            srcs += (data.get("films", {}).get(norm(it["title"])) or {}).get("srcs", [])
        items[href]["ratings"] = srcs
        items[href]["rating"] = combine(srcs, equal=is_film) if srcs else None
    try:  # para revisar a mano qué se ha enlazado de forma aproximada y qué eventos siguen sin nota
        DEBUG.mkdir(exist_ok=True)
        sin = [f"{i['title']} [{i.get('venue', '')}]" for i in items.values() if not i["rating"]]
        (DEBUG / "matches.txt").write_text(
            f"COINCIDENCIAS APROXIMADAS ({len(approx_log)})\n" + "\n".join(approx_log) +
            f"\n\nEVENTOS SIN NOTA ({len(sin)})\n" + "\n".join(sorted(sin)), encoding="utf-8")
    except Exception:
        pass
    data["items"] = items
    data["baseline_done"] = True
    data["seen"] = sorted(seen | set(found))

    # avisos (el vigilante rápido, watch.py, ya avisó de las obras nuevas que vio: no se repiten)
    try:
        fast_seen = set(json.loads(Path("fast.json").read_text()).get("seen", [])) if Path("fast.json").exists() else set()
    except Exception:
        fast_seen = set()
    new_all = new
    new = [h for h in new if h not in fast_seen]
    abono_btn = [{"action": "view", "label": "Abrir Abonoteatro", "url": f"{BASE}/programacion"}]
    if first_run:
        notify("Abonoteatro: avisos activados", f"Todo listo. Controlo {len(found)} ofertas y te aviso de las nuevas.", pages_url or listing)
    elif len(new) <= 5:
        for h in new:
            it = items[h]
            btn = [{"action": "view", "label": "Abrir Abonoteatro", "url": it.get("url") or f"{BASE}/programacion"}]
            notify(f"Nuevo: {it['title']}", rating_text(it), pages_url or h, btn, priority=5)
    elif new:
        lines = [f"{items[h]['title']} — {rating_text(items[h])}" for h in new[:8]]
        notify(f"{len(new)} novedades en Abonoteatro", "\n".join(lines), pages_url or listing, abono_btn, priority=5)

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
