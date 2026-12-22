# Abonoteatro: avisos + página con notas

Cada 30 min (7:00–22:30) un robot entra en tu cuenta, detecta ofertas nuevas, busca su nota en Atrápalo y:
- te manda una notificación push: "Nuevo: *Título* · ⭐ 8.9/10 · 2502 opiniones (Atrápalo)"
- actualiza una página con **todas** las obras de Abonoteatro ordenadas por nota (buscador, filtro "Nuevas" y "≥ 8.5").

## Puesta en marcha (≈15 min)

1. **Móvil**: instala **ntfy** (gratis) → "+" → suscríbete a un tema con nombre largo e imposible de adivinar, p. ej. `abono-miriam-7f3k9x2q`.
2. **GitHub**: crea un repositorio y sube todo el contenido de esta carpeta (incluida `.github/workflows/check.yml`).
   - GitHub Pages solo es gratis en repos **públicos**. En uno público, la página y `data.json` serán visibles para quien conozca la dirección (contienen títulos de obras y enlaces, no tus datos). Tu contraseña va en Secrets y nunca se publica.
3. *Settings → Secrets and variables → Actions → Secrets*: `ABONO_EMAIL`, `ABONO_PASSWORD`, `NTFY_TOPIC`.
4. *Settings → Pages* → Source: *Deploy from a branch* → rama `main`, carpeta `/docs`. Tu página será `https://TU-USUARIO.github.io/NOMBRE-REPO/`.
5. *Settings → Secrets and variables → Actions → Variables*: crea `PAGES_URL` con esa dirección (para el botón "Ver lista con notas" de cada aviso).
6. *Actions → Abonoteatro → Run workflow*. Te llegará "avisos activados" y la página se rellenará.

## Widget en Android

En Chrome abre tu página → menú ⋮ → **Añadir a pantalla de inicio**. Un toque abre la lista con notas.
(Opcional, widget con texto en vivo: app KWGT leyendo `data.json`.)

## Si algo no sale bien

- **0 ofertas / login**: descarga el artefacto `debug` de la ejecución (`page.html`, `page.png`) y pásamelo; la lectura de la zona privada no la he podido probar. Si la programación no está en `/dashboard`, pon la dirección correcta en la variable `LISTING_URL`.
- **Muchas obras "sin nota"**: la nota sale de las carteleras de Atrápalo. Por defecto lee Madrid (`https://www.atrapalo.com/entradas/madrid/`); para otras ciudades o categorías, pon varias direcciones separadas por comas en la variable `ATRAPALO_URLS`. Si el título no coincide con claridad, prefiere no poner nota antes que ponerte una equivocada.
- Teatro Madrid no muestra notas visibles en su cartelera, así que de momento solo usamos Atrápalo.

## Notas

- Horario y frecuencia: línea `cron` de `check.yml`. En repos públicos las ejecuciones son ilimitadas; en privados, 2.000 min/mes.
- Revisa que los términos de Abonoteatro permitan consultar tu cuenta de forma automática; mantén un ritmo moderado.
