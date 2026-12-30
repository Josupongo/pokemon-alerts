#!/usr/bin/env python3
"""Avisos de Pokémon TCG (España) por Telegram."""
import argparse
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

HERE = Path(__file__).parent
STATE_FILE = HERE / "state.json"
UA = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
]
RENEW_AFTER_H = 24  # no repetir el mismo aviso (mismo producto y precio) en 24 h


def load_config(path):
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- scraping
def fetch_requests(url):
    r = requests.get(
        url,
        headers={"User-Agent": random.choice(UA), "Accept-Language": "es-ES,es;q=0.9"},
        timeout=25,
    )
    r.raise_for_status()
    return r.text


_tl = threading.local()  # un navegador por hilo (Playwright no es thread-safe)


def fetch_playwright(url):
    from playwright.sync_api import sync_playwright

    if not hasattr(_tl, "p"):
        _tl.p = sync_playwright().start()
        _tl.b = _tl.p.chromium.launch(headless=True)
    ctx = _tl.b.new_context(user_agent=UA[0], locale="es-ES")
    page = ctx.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)
        return page.content()
    finally:
        ctx.close()


def close_playwright():
    if hasattr(_tl, "b"):
        _tl.b.close()
        _tl.p.stop()
        del _tl.b, _tl.p


def parse_price(text):
    """'1.234,56 €' / '54,99€' / '54.99' -> float"""
    if not text:
        return None
    m = re.search(r"(\d{1,3}(?:\.\d{3})*,\d{1,2}|\d+[.,]\d{1,2}|\d+)", text.replace("\xa0", " "))
    if not m:
        return None
    s = m.group(1)
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def clean_url(u):
    """Amazon: /dp/ASIN sin parámetros (evita duplicados por ref=sr_1_N)."""
    m = re.search(r"(https?://[^/]*amazon\.[a-z.]+)/(?:.*?/)?dp/([A-Z0-9]{10})", u)
    return f"{m.group(1)}/dp/{m.group(2)}" if m else u


def scrape_store(store, query):
    url = store["search_url"].format(q=quote_plus(query)) + store.get("extra_url_params", "")
    html = fetch_playwright(url) if store.get("render") == "playwright" else fetch_requests(url)
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for node in soup.select(store["item"]):
        t = node.select_one(store["title"])
        p = node.select_one(store["price"])
        a = node.select_one(store["link"]) or node.find("a")
        if not t or not p:
            continue
        price = parse_price(p.get_text(" ", strip=True))
        href = a.get("href") if a else None
        if price is None or not href:
            continue
        items.append(
            {
                "store": store["name"],
                "title": " ".join(t.get_text(" ", strip=True).split()),
                "price": price,
                "url": clean_url(urljoin(store.get("base_url", url), href)),
            }
        )
    return items


# ---------------------------------------------------------------- matching
def has_word(text, kw):
    return re.search(r"(?<![\wáéíóúñ])" + re.escape(kw.lower()) + r"(?![\wáéíóúñ])", text) is not None


def detect_lang(t, cfg):
    for code, hints in cfg["languages"].items():
        if any(h in t for h in hints):
            return code
    return "es"


def apply_filters(c, f):
    """Filtros de línea de comandos. Devuelve False si no pasa; puede ajustar el límite."""
    if not c:
        return False
    t = c["title"].lower()
    if f.get("only") and not all(w in t for w in f["only"].lower().split()):
        return False
    if f.get("types") and not any(x in c["ptype"].lower() for x in f["types"]):
        return False
    if f.get("sets") and not any(x in (c["set"] + " " + t).lower() for x in f["sets"]):
        return False
    if f.get("lang") and c["lang"] != f["lang"]:
        return False
    if f.get("max_price"):
        c["limit"] = f["max_price"]
    return True


def classify(item, cfg):
    c = _classify(item, cfg)
    return c if apply_filters(c, cfg.get("_filters", {})) else None


def _classify(item, cfg):
    t = " " + item["title"].lower() + " "
    if any(has_word(t, k) for k in cfg["exclude_keywords"]):
        return None
    lang = detect_lang(t, cfg)
    if lang not in cfg["allowed_languages"]:
        return None
    # 1) Búsqueda puntual (--query): todas las palabras deben aparecer
    toks = cfg.get("_adhoc")
    if toks:
        if all(w in t for w in toks):
            return {**item, "ptype": "Búsqueda", "set": "-", "lang": lang,
                    "limit": cfg.get("_filters", {}).get("max_price") or 9999, "old_set": False}
        return None
    # 2) Catálogo de productos concretos (products.yaml): tiene prioridad
    for p in cfg.get("_catalog", []):
        musts = [m.lower().split("|") for m in p.get("must", [])]
        if all(any(alt in t for alt in alts) for alts in musts) and \
           not any(e.lower() in t for e in p.get("exclude", [])):
            if p.get("langs") and lang not in p["langs"]:
                continue
            return {**item, "ptype": p["name"], "set": "-", "lang": lang,
                    "limit": p["max_price"], "old_set": False, "catalog": True}
    # 3) Reglas generales por tipo y set
    if "pokémon" not in t and "pokemon" not in t:
        return None
    ptype = next(
        (key for key, v in cfg["product_types"].items() if any(has_word(t, k) for k in v["keywords"])),
        None,
    )
    if not ptype:
        return None
    set_ = next((x for x in cfg["sets"] if any(has_word(t, al) for al in x["aliases"])), None)
    mult = set_["multiplier"] if set_ else cfg.get("default_multiplier", 1.0)
    limit = round(cfg["product_types"][ptype]["max_price"] * mult, 2)
    return {
        **item,
        "ptype": cfg["product_types"][ptype]["label"],
        "set": set_["name"] if set_ else "?",
        "lang": lang,
        "limit": limit,
        "old_set": bool(set_ and set_["multiplier"] > 1.0),
    }


# ---------------------------------------------------------------- notify/state
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=1))


def key_of(it):
    return hashlib.sha1(f"{it['store']}|{it['url']}|{it['price']}".encode()).hexdigest()


def telegram(text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[!] Falta TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID", file=sys.stderr)
        return False
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat, "text": text, "disable_web_page_preview": "false"},
        timeout=20,
    )
    return r.ok


def fmt(it):
    flag = {"es": "🇪🇸", "en": "🇬🇧", "jp": "🇯🇵"}.get(it["lang"], "")
    tag = " 🔥 set antiguo" if it["old_set"] else ""
    return (
        f"🎴 {it['ptype']} · {it['set']} {flag}{tag}\n"
        f"{it['title'][:110]}\n"
        f"💶 {it['price']:.2f} € (máx {it['limit']:.0f} €) · {it['store']}\n"
        f"{it['url']}"
    )


# ---------------------------------------------------------------- URLs concretas
def check_watch_url(w):
    """Vigila una página de producto: precio y disponibilidad vía JSON-LD / meta."""
    html = fetch_playwright(w["url"]) if w.get("render") == "playwright" else fetch_requests(w["url"])
    soup = BeautifulSoup(html, "html.parser")
    price, in_stock, title = None, None, w.get("name")
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except Exception:
            continue
        for d in (data if isinstance(data, list) else [data]):
            for node in (d.get("@graph", [d]) if isinstance(d, dict) else []):
                if node.get("@type") != "Product":
                    continue
                title = title or node.get("name")
                offers = node.get("offers")
                for o in (offers if isinstance(offers, list) else [offers or {}]):
                    p = parse_price(str(o.get("price", "")))
                    if p and (price is None or p < price):
                        price = p
                    if "InStock" in str(o.get("availability", "")):
                        in_stock = True
    if price is None:
        m = soup.find("meta", property="product:price:amount")
        price = parse_price(m["content"]) if m else None
    if not title:
        title = (soup.title.string or w["url"]).strip() if soup.title else w["url"]
    if in_stock is None:
        in_stock = price is not None
    return {"store": w.get("store", "Web"), "title": title, "price": price, "url": w["url"],
            "in_stock": in_stock, "limit": w.get("max_price")}


# ---------------------------------------------------------------- búsqueda profunda
SKIP_DOMAINS = ("wikipedia.", "youtube.", "reddit.", "pinterest.", "facebook.", "instagram.",
                "tiktok.", "twitter.", "x.com", "pokemon.com", "bulbapedia", "pokecardex",
                "cardmarket.com/es/Pokemon/Products/Singles")


def ddg_urls(query, limit=15):
    """Candidatos de todo internet vía DuckDuckGo (HTML, sin API key)."""
    url = "https://html.duckduckgo.com/html/?kl=es-es&q=" + quote_plus(query + " comprar precio")
    soup = BeautifulSoup(fetch_requests(url), "html.parser")
    out = []
    for a in soup.select("a.result__a"):
        href = a.get("href", "")
        if "uddg=" in href:
            href = parse_qs(urlparse(href).query).get("uddg", [""])[0]
        if href.startswith("http") and not any(d in href for d in SKIP_DOMAINS) and href not in out:
            out.append(href)
        if len(out) >= limit:
            break
    return out


def run_deep(cfg, queries, found):
    for q in queries:
        try:
            urls = ddg_urls(q)
        except Exception as e:
            print(f"[deep] error buscando '{q}': {e}", file=sys.stderr)
            continue
        print(f"[deep] '{q}': {len(urls)} páginas candidatas")
        for u in urls:
            try:
                r = check_watch_url({"url": u, "store": urlparse(u).netloc.replace("www.", "")})
            except Exception:
                continue
            time.sleep(random.uniform(2, 4))
            if not (r["in_stock"] and r["price"]):
                continue
            c = classify({k: r[k] for k in ("store", "title", "price", "url")}, cfg)
            if c and c["price"] <= c["limit"]:
                found.append(c)


# ---------------------------------------------------------------- ciclo
def run_stores(cfg, stores, found):
    for store in stores:
        for q in cfg["search_queries"]:
            try:
                raw = scrape_store(store, q)
            except Exception as e:  # una tienda caída no debe parar el resto
                print(f"[{store['name']}] error con '{q}': {e}", file=sys.stderr)
                continue
            print(f"[{store['name']}] '{q}': {len(raw)} resultados")
            for it in raw:
                c = classify(it, cfg)
                if c and c["price"] <= c["limit"]:
                    found.append(c)
            time.sleep(random.uniform(2, 5))


def run_watch(cfg, watches, found):
    for w in watches:
        try:
            r = check_watch_url(w)
        except Exception as e:
            print(f"[watch] error {w['url']}: {e}", file=sys.stderr)
            continue
        if r["in_stock"] and r["price"] and (not r["limit"] or r["price"] <= r["limit"]):
            found.append({**r, "ptype": "Vigilado", "set": "-", "lang": w.get("lang", "es"),
                          "limit": r["limit"] or r["price"], "old_set": False})


_lock = threading.Lock()


def notify(found, state, dry):
  with _lock:
    now = time.time()
    uniq = {key_of(i): i for i in found}
    new = [i for k, i in uniq.items() if now - state.get(k, 0) > RENEW_AFTER_H * 3600]
    print(f"{len(uniq)} ofertas válidas, {len(new)} nuevas")
    for it in sorted(new, key=lambda x: x["price"]):
        msg = fmt(it)
        if dry:
            print("---\n" + msg)
        elif telegram(msg):
            state[key_of(it)] = now
    if not dry:
        for k in [k for k, v in state.items() if now - v > 7 * 86400]:
            del state[k]
        save_state(state)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--store", help="solo esta tienda (nombre exacto)")
    ap.add_argument("--query", help="búsqueda puntual: sustituye a search_queries (todas las palabras deben salir en el título)")
    ap.add_argument("--only", help="filtro: palabras que debe contener el título")
    ap.add_argument("--type", dest="types", help="filtro: tipos separados por coma (etb,upc,bundle,display...)")
    ap.add_argument("--set", dest="sets", help="filtro: sets separados por coma (151,ascended heroes...)")
    ap.add_argument("--lang", choices=["es", "en", "jp"], help="filtro: idioma")
    ap.add_argument("--max-price", type=float, help="filtro: precio máximo (sustituye al de config)")
    ap.add_argument("--deep", action="store_true", help="búsqueda profunda en todo internet (catálogo o --query)")
    ap.add_argument("--loop", action="store_true", help="repetir sin parar")
    ap.add_argument("--max-hours", type=float, default=0, help="con --loop: salir tras N horas (0 = nunca)")
    args = ap.parse_args()

    if args.test_telegram:
        print("OK" if telegram("✅ Alertas Pokémon TCG: conexión correcta") else "FALLO")
        return

    cfg = load_config(args.config)
    cat_path = HERE / cfg.get("catalog_file", "products.yaml")
    catalog = (yaml.safe_load(cat_path.read_text(encoding="utf-8")) or {}).get("products", []) if cat_path.exists() else []
    cfg["_catalog"] = catalog
    cfg["_filters"] = {
        "only": args.only, "lang": args.lang, "max_price": args.max_price,
        "types": [x.strip().lower() for x in args.types.split(",")] if args.types else None,
        "sets": [x.strip().lower() for x in args.sets.split(",")] if args.sets else None,
    }
    if args.query:
        cfg["search_queries"] = [args.query]
        cfg["_adhoc"] = [w for w in args.query.lower().split() if len(w) > 1]
    state = load_state()
    stores = [s for s in cfg["stores"] if s.get("enabled", True) and (not args.store or s["name"] == args.store)]
    watches = cfg.get("watch_urls") or []
    started = time.time()
    stop = threading.Event()

    def expired():
        return args.max_hours and time.time() - started > args.max_hours * 3600

    def worker(name, every, job):
        """Bucle independiente: ejecuta job() y espera hasta completar 'every' segundos desde el inicio."""
        try:
            while not stop.is_set():
                t0 = time.time()
                found = []
                job(found)
                if found:
                    notify(found, state, args.dry_run)
                if not args.loop or expired():
                    break
                stop.wait(max(1, every - (time.time() - t0)))
        finally:
            close_playwright()

    threads = []
    for s in stores:
        threads.append(threading.Thread(
            target=worker, name=s["name"],
            args=(s["name"], s.get("interval", 300), lambda f, s=s: run_stores(cfg, [s], f))))
    if watches:
        threads.append(threading.Thread(
            target=worker, name="watch",
            args=("watch", cfg.get("watch_interval", 60), lambda f: run_watch(cfg, watches, f))))
    deep_queries = [args.query] if (args.deep and args.query) else \
        [p.get("query", p["name"]) for p in catalog if p.get("deep")] if not args.query else []
    if deep_queries:
        threads.append(threading.Thread(
            target=worker, name="deep",
            args=("deep", cfg.get("deep_interval", 1800), lambda f: run_deep(cfg, deep_queries, f))))
    for t in threads:
        t.start()
    try:
        for t in threads:
            while t.is_alive():
                t.join(1)
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
