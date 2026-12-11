#!/usr/bin/env python3
"""
collect_real.py - reportes REALES etiquetados usando TU loader de Nyrox (sin servidor aparte).

Un navegador que abre la URL del loader recibe la pagina de bloqueo con guard.js, que manda sus 32 rasgos
a /api/guard/report y tu servidor los guarda en data/guard-reports.jsonl. Aqui solo ponemos la ETIQUETA
mediante el gid (cookie rol_gid):   bots -> "b-xxxxxxxxxxxxxx"   humanos -> "h-<dispositivo>"

  1) BOTS (Playwright):  pip install playwright && playwright install chromium
       python collect_real.py bots --loader https://nyrox.localhost.cc/scripts/2413246.loader.lua --n 600
  2) HUMANOS (por cada dispositivo/navegador real):
       python collect_real.py human --dev pixel8     # imprime la linea que pones en la consola / marcador
       -> abres la URL del loader, ejecutas esa linea (fija tu gid), y recargas la URL muchas veces
          moviendo el raton / tocando la pantalla durante el primer segundo.
  3) Bajar reportes:  python collect_real.py fetch --site https://nyrox.localhost.cc --token TU_LOADER_ACCESS_TOKEN
     (o copia data/guard-reports.jsonl del VPS)
  4) Etiquetar:       python collect_real.py label --reports guard-reports.jsonl --out real-labeled.jsonl
  5) python train.py --real real-labeled.jsonl

Los reportes de otras personas (sin prefijo b-/h-) se descartan: solo se entrena con lo que tu etiquetaste.
OJO: el guard marca las IP/gid de los bots y las bloquea en memoria (por defecto 6 h) tambien para ejecutores.
Lanza los bots desde una IP que no uses para probar ejecutores, o reinicia el servidor al terminar.
Usalo solo contra tu propio servidor.
"""
import argparse
import asyncio
import json
import os
import random
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from urllib.parse import urlparse

CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
JS_WEBDRIVER = "Object.defineProperty(Navigator.prototype,'webdriver',{get:()=>undefined});"
JS_STEALTH = (JS_WEBDRIVER + "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
              "Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});window.chrome=window.chrome||{runtime:{}};")
# kind -> (cambiar UA, script inicial, mover raton)
PROFILES = {
    "default": (False, "", False),
    "ua_spoof": (True, "", False),
    "webdriver_patched": (True, JS_WEBDRIVER, False),
    "stealth_basic": (True, JS_STEALTH, True),
}
VIEWPORTS = [(800, 600), (1280, 720), (1366, 768), (1920, 1080), (1536, 864)]
LOADER_RE = re.compile(r"/scripts/\d{7}\.loader\.lua$")


def clean_dev(name):
    return "".join(c for c in name.lower() if c.isalnum())[:14] or "dev"


async def run_bots(a):
    from playwright.async_api import async_playwright
    if not LOADER_RE.search(urlparse(a.loader).path):
        print("AVISO: la URL no parece un loader (/scripts/NNNNNNN.loader.lua)")
    host = urlparse(a.loader).hostname
    kinds = list(PROFILES)
    sem = asyncio.Semaphore(a.concurrency)
    stats = {"ok": 0, "fail": 0, "blocked_429": 0, "consec_fail": 0}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=not a.headed)

        async def one(i):
            if stats["consec_fail"] >= 8:
                return
            kind = kinds[i % len(kinds)]
            change_ua, script, move = PROFILES[kind]
            w, h = random.choice(VIEWPORTS)
            gid = "b-%014x" % random.getrandbits(56)      # 16 caracteres: el servidor guarda gid.slice(0, 16)
            async with sem:
                await asyncio.sleep(random.uniform(0, a.delay))
                ctx = None
                try:
                    ctx = await browser.new_context(viewport={"width": w, "height": h}, user_agent=CHROME_UA if change_ua else None,
                                                    locale=random.choice(["en-US", "es-ES", "en-GB"]))
                    await ctx.add_cookies([{"name": "rol_gid", "value": gid, "domain": host, "path": "/"}])
                    if script:
                        await ctx.add_init_script(script)
                    page = await ctx.new_page()
                    resp = await page.goto(a.loader, wait_until="domcontentloaded")
                    status = resp.status if resp else 0
                    if status == 429:
                        stats["blocked_429"] += 1
                        raise RuntimeError("429 (limite de peticiones): bajo el ritmo")
                    if status >= 500:
                        raise RuntimeError("HTTP %d" % status)
                    if move:
                        for _ in range(random.randint(3, 8)):
                            await page.mouse.move(random.randint(0, w), random.randint(0, h), steps=random.randint(5, 25))
                            await asyncio.sleep(random.uniform(0.02, 0.1))
                    await asyncio.sleep(2.4)   # observeMs 1000 + audio + envio del reporte
                    stats["ok"] += 1
                    stats["consec_fail"] = 0
                except Exception as exc:  # noqa: BLE001
                    stats["fail"] += 1
                    stats["consec_fail"] += 1
                    print("muestra %d (%s) fallo: %s" % (i, kind, exc), flush=True)
                    if "429" in str(exc):
                        await asyncio.sleep(10)
                finally:
                    if ctx:
                        await ctx.close()
                if (stats["ok"] + stats["fail"]) % 50 == 0:
                    print("  %d/%d (ok=%d fallos=%d)" % (stats["ok"] + stats["fail"], a.n, stats["ok"], stats["fail"]), flush=True)

        await asyncio.gather(*[one(i) for i in range(a.n)])
        await browser.close()
    print("listo: %d bots enviados (%s), %d fallos. gid de bots: b-..." % (stats["ok"], ", ".join(kinds), stats["fail"]))
    if stats["consec_fail"] >= 8:
        print("PARADO por 8 fallos seguidos: revisa la URL, tu IP puede estar limitada")


def human(a):
    dev = clean_dev(a.dev)
    js = "document.cookie='rol_gid=h-%s; path=/; max-age=86400; SameSite=Lax';location.reload()" % dev
    print("Dispositivo: %s   (gid fijo: h-%s, dura 24 h)\n" % (dev, dev))
    print("1) Abre la URL de tu loader en ESE navegador (veras la pagina 'Protected loader').")
    print("2) Escritorio: F12 -> Consola -> pega y Enter:\n\n   %s\n" % js)
    print("   Movil: guarda un marcador con esta URL, abrelo estando en la pagina del loader:\n\n   javascript:%s\n" % js)
    print("3) Recarga la pagina muchas veces (200-500) moviendo el raton / tocando la pantalla en el primer segundo.")
    print("   Repite en otros dispositivos/navegadores con otro --dev (cuantos mas distintos, mejor).")
    print("   Usa SIEMPRE una persona real; si lo automatizas ya no es 'humano'.")


def fetch(a):
    req = urllib.request.Request(a.site.rstrip("/") + "/api/guard/export", headers={"X-Loader-Token": a.token, "User-Agent": "collect_real/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(a.out, "wb") as fh:
            n = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                n += len(chunk)
        print("guardado %s (%.1f MB)" % (a.out, n / 1e6))
    except urllib.error.HTTPError as exc:
        sys.exit("HTTP %d: %s" % (exc.code, exc.read()[:200].decode("utf-8", "ignore")))


def label(a):
    c = Counter()
    devs = Counter()
    other = 0
    with open(a.reports, encoding="utf-8", errors="ignore") as src, open(a.out, "w", encoding="utf-8") as dst:
        for line in src:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            gid = str(r.get("gid", ""))
            f = r.get("features")
            if not isinstance(f, list) or len(f) != 32:
                continue
            if gid.startswith("b-"):
                lab, kind = 1, "bot"
            elif gid.startswith("h-"):
                lab, kind = 0, "human"
                devs[gid] += 1
            else:
                other += 1
                continue
            c[kind] += 1
            dst.write(json.dumps({"ts": r.get("ts"), "gid": gid, "dev": gid, "label": lab, "kind": kind, "ua": r.get("ua", ""),
                                  "features": f, "source": "nyrox-loader"}, separators=(",", ":")) + "\n")
    print("etiquetados: bots=%d humanos=%d | descartados sin etiqueta (trafico ajeno): %d -> %s" % (c["bot"], c["human"], other, a.out))
    print("dispositivos humanos:", dict(devs) or "NINGUNO")
    if len(devs) < 3:
        print("AVISO: menos de 3 dispositivos humanos; la validacion no sera fiable. Anade mas con 'human --dev ...'")
    if c["human"] < 300 or c["bot"] < 300:
        print("AVISO: pocas muestras (recomendado >=300 de cada clase)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bots")
    b.add_argument("--loader", required=True, help="URL de tu loader, p. ej. https://nyrox.localhost.cc/scripts/2413246.loader.lua")
    b.add_argument("--n", type=int, default=600)
    b.add_argument("--concurrency", type=int, default=2)
    b.add_argument("--delay", type=float, default=0.7, help="espera aleatoria 0..delay s antes de cada muestra")
    b.add_argument("--headed", action="store_true")
    h = sub.add_parser("human")
    h.add_argument("--dev", required=True, help="nombre del dispositivo/navegador, p. ej. pixel8-chrome")
    f = sub.add_parser("fetch")
    f.add_argument("--site", default="https://nyrox.localhost.cc")
    f.add_argument("--token", default=os.environ.get("LOADER_ACCESS_TOKEN", ""))
    f.add_argument("--out", default="guard-reports.jsonl")
    lb = sub.add_parser("label")
    lb.add_argument("--reports", default="guard-reports.jsonl")
    lb.add_argument("--out", default="real-labeled.jsonl")
    a = ap.parse_args()
    if a.cmd == "bots":
        asyncio.run(run_bots(a))
    elif a.cmd == "human":
        human(a)
    elif a.cmd == "fetch":
        fetch(a)
    else:
        label(a)


if __name__ == "__main__":
    main()
