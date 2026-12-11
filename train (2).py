#!/usr/bin/env python3
"""
train.py - UN solo comando para entrenar el guard de Nyrox (Kaggle o local).

    python train.py                       # 12 h exactas, todo automatico
    python train.py --hours 12 --reports 6000000

Que hace, en orden:
  1. GENERA miles de miles de reportes sinteticos (mismo esquema que guard.js /
     data/guard-reports.jsonl) y los guarda en ficheros JSONL + .npy.
  2. Carga reportes REALES etiquetados (--real) y hasta 10 datasets tabulares
     (/kaggle/input, --data, --kaggle-datasets) como tareas auxiliares.
  3. Entrena en float32 puro (sin AMP, sin TF32) usando todas las GPUs
     (o todos los cores de CPU) hasta la hora limite: busqueda de
     hiperparametros por tiempo, datos residentes en GPU, lotes grandes.
  4. Exporta guard-model.json (mismo formato int8 que lee guard.js) cada vez
     que aparece un modelo mejor, asi que nunca se pierde nada si Kaggle corta.

Salida (en /kaggle/working o ./train_out): guard-model.json, reports*.jsonl,
trials.jsonl, summary.json, train.log
"""
import argparse
import base64
import glob
import hashlib
import json
import math
import multiprocessing as mp
import os
import queue
import random
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

import numpy as np

NF = 32
FEATURES = [
    "webdriver", "plugins", "languages", "hardwareConcurrency", "deviceMemory",
    "maxTouchPoints", "screenWidth", "screenHeight", "colorDepth", "pixelRatio",
    "timezoneOffset", "hasChrome", "hasUserAgentData", "webglKnown", "webglSoftware",
    "canvasEntropy", "audioEntropy", "mouseMoves", "mouseEntropy", "keyEvents",
    "touchEvents", "rafJitter", "timerPrecision", "headlessUa", "automationProps",
    "nativeTampering", "cookieEnabled", "storageAvailable", "connectionRtt",
    "doNotTrack", "permissionsState", "visibilityHidden",
]
# Grupos de rasgos que un bot "evasivo" puede imitar de un humano a la vez.
GROUPS = [
    [0, 23, 24, 25],
    [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
    [13, 14, 15, 16, 22],
    [17, 18, 19, 20, 21],
    [26, 27, 28, 29, 30, 31],
]
LOG_PATH = None


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# --------------------------------------------------------------------------
# 1. Generador de reportes (mismo esquema que recordGuardSample de server.js)
# --------------------------------------------------------------------------
def _c(a, lo=0.0, hi=1.0):
    return np.clip(a, lo, hi)


def gen_humans(rng, n):
    kind = rng.choice(5, size=n, p=[0.50, 0.11, 0.08, 0.17, 0.14])  # chrome, firefox, safari, android, ios
    mobile = kind >= 3
    chromium = (kind == 0) | (kind == 3)
    X = np.zeros((n, NF), np.float32)
    plug = np.where(chromium | (kind == 1), 5, np.where(kind == 2, 3, 0))
    plug = np.where(rng.random(n) < 0.04, 0, plug)
    X[:, 1] = plug / 5
    X[:, 2] = rng.choice([1, 2, 3, 4], size=n, p=[0.35, 0.35, 0.2, 0.1]) / 5
    hw_d = rng.choice([4, 6, 8, 12, 16, 20, 24], size=n, p=[0.1, 0.1, 0.3, 0.2, 0.2, 0.05, 0.05])
    hw_m = rng.choice([4, 6, 8], size=n)
    X[:, 3] = _c(np.where(mobile, hw_m, hw_d) / 16)
    X[:, 4] = np.where(chromium, rng.choice([4, 8], size=n, p=[0.3, 0.7]) / 16, 0)
    touch_lap = rng.random(n) < 0.08
    X[:, 5] = np.where(mobile, 0.5, np.where(touch_lap, 1.0, 0.0))
    sd = np.array([(1920, 1080), (2560, 1440), (1366, 768), (1536, 864), (1440, 900), (3840, 2160), (1680, 1050), (2560, 1600)])
    sm = np.array([(412, 915), (390, 844), (393, 852), (360, 800), (414, 896), (428, 926)])
    pick_d = sd[rng.choice(len(sd), size=n, p=[0.35, 0.12, 0.15, 0.12, 0.08, 0.06, 0.06, 0.06])]
    pick_m = sm[rng.choice(len(sm), size=n)]
    scr = np.where(mobile[:, None], pick_m, pick_d)
    X[:, 6] = _c(scr[:, 0] / 3840)
    X[:, 7] = _c(scr[:, 1] / 2160)
    X[:, 8] = np.where(rng.random(n) < 0.1, 30, 24) / 48
    dpr_d = rng.choice([1, 1.25, 1.5, 2, 2.5, 3], size=n, p=[0.4, 0.15, 0.15, 0.2, 0.05, 0.05])
    dpr_m = rng.choice([2, 2.625, 3, 3.5], size=n)
    X[:, 9] = _c(np.where(mobile, dpr_m, dpr_d) / 4)
    X[:, 10] = rng.choice([0, 60, 120, 180, 240, 300, 360, 420, 480, 540, 600, 330], size=n) / 840
    X[:, 11] = chromium
    X[:, 12] = chromium
    X[:, 13] = rng.random(n) < 0.99
    X[:, 14] = rng.random(n) < 0.03
    X[:, 15] = _c(rng.normal(0.46 + 0.01 * kind, 0.03))
    X[:, 16] = _c(rng.normal(0.30 + 0.03 * kind, 0.03))
    moved = (rng.random(n) < 0.55) & ~mobile
    moves = rng.poisson(30, size=n) * moved
    X[:, 17] = _c(moves / 20)
    X[:, 18] = np.where(moves >= 2, rng.beta(2.0, 5.0, size=n), 0)
    X[:, 19] = _c(np.where(rng.random(n) < 0.06, rng.integers(1, 6, size=n), 0) / 10)
    X[:, 20] = np.where(mobile & (rng.random(n) < 0.4), rng.integers(1, 5, size=n) / 5, 0)
    X[:, 21] = _c(np.exp(rng.normal(math.log(0.08) + 0.15 * mobile, 0.6)))
    X[:, 22] = np.where(rng.random(n) < 0.85, 1.0, 0.5)
    X[:, 25] = rng.random(n) < 0.01
    X[:, 26] = rng.random(n) < 0.995
    X[:, 27] = rng.random(n) < 0.99
    X[:, 28] = np.where(chromium, rng.choice([25, 50, 75, 100, 150, 200, 300], size=n) / 1000, 0)
    X[:, 29] = rng.random(n) < 0.08
    notif = rng.choice([0.5, 0.0, 1.0], size=n, p=[0.8, 0.07, 0.13])
    X[:, 30] = np.where(kind == 4, 0.0, notif)
    X[:, 31] = rng.random(n) < 0.03
    return X


def gen_bots(rng, n):
    kind = rng.choice(3, size=n, p=[0.40, 0.35, 0.25])  # headless por defecto, stealth, headful en VM
    k0, k1, k2 = kind == 0, kind == 1, kind == 2
    X = np.zeros((n, NF), np.float32)
    p = lambda a, b, c: np.where(k0, a, np.where(k1, b, c))
    r = rng.random
    X[:, 0] = r(n) < p(0.92, 0.02, 0.05)
    X[:, 23] = r(n) < p(0.55, 0.03, 0.0)
    X[:, 24] = r(n) < p(0.60, 0.12, 0.25)
    X[:, 25] = r(n) < p(0.08, 0.35, 0.10)
    X[:, 1] = np.where(r(n) < p(0.5, 0.0, 0.2), 0, 1.0)
    X[:, 2] = np.where(k0, rng.choice([1, 2], size=n, p=[0.6, 0.4]), rng.choice([1, 2, 3], size=n)) / 5
    X[:, 3] = _c(rng.choice([2, 4, 8, 16, 32, 64], size=n, p=[0.2, 0.3, 0.25, 0.15, 0.07, 0.03]) / 16)
    X[:, 4] = rng.choice([4, 8], size=n) / 16
    sc = np.array([(800, 600), (1280, 720), (1920, 1080), (1366, 768), (1280, 1024), (1600, 900)])
    pr0 = np.array([0.3, 0.3, 0.4, 0, 0, 0])
    pr1 = np.array([0, 0.2, 0.5, 0.3, 0, 0])
    pr2 = np.array([0, 0, 0.5, 0, 0.25, 0.25])
    cum = np.where(k0[:, None], pr0, np.where(k1[:, None], pr1, pr2)).cumsum(axis=1)
    idx = np.minimum((r((n, 1)) > cum).sum(axis=1), len(sc) - 1)
    X[:, 6] = sc[idx, 0] / 3840
    X[:, 7] = sc[idx, 1] / 2160
    X[:, 8] = 0.5
    X[:, 9] = np.where(r(n) < 0.9, 0.25, 0.5)
    X[:, 10] = np.where(r(n) < 0.6, 0.0, rng.choice([60, 120, 180, 480, 540], size=n) / 840)
    X[:, 11] = r(n) < 0.95
    X[:, 12] = r(n) < 0.9
    X[:, 13] = r(n) < p(0.9, 0.97, 0.99)
    X[:, 14] = r(n) < p(0.85, 0.6, 0.75)
    blocked = k0 & (r(n) < 0.15)
    X[:, 15] = np.where(blocked, 0.0, _c(rng.normal(0.45, 0.03)))
    X[:, 16] = _c(rng.normal(0.32, 0.05))
    moved = r(n) < p(0.03, 0.5, 0.8)
    moves = np.where(k1, rng.poisson(12, size=n), rng.poisson(40, size=n)) * moved
    X[:, 17] = _c(moves / 20)
    X[:, 18] = np.where(moves >= 2, np.where(k1, rng.beta(1.0, 8.0, size=n), rng.beta(1.2, 9.0, size=n)), 0)
    X[:, 19] = _c(np.where(r(n) < 0.03, rng.integers(1, 4, size=n), 0) / 10)
    tiny = np.abs(rng.normal(0.01, 0.01, size=n))
    wide = np.exp(rng.normal(math.log(0.05), 0.5, size=n))
    X[:, 21] = _c(np.where(k0 & (r(n) < 0.6), tiny, wide))
    X[:, 22] = np.where(k0 & (r(n) < 0.6), 0.5, 1.0)
    X[:, 26] = 1
    X[:, 27] = r(n) < 0.97
    X[:, 28] = np.where(r(n) < 0.6, 0.0, 0.05)
    X[:, 30] = np.where(k0 & (r(n) < 0.7), 1.0, 0.5)
    X[:, 31] = r(n) < p(0.25, 0.05, 0.05)
    return X


def heuristic(X):
    s = (0.45 * (X[:, 0] > .5) + 0.35 * (X[:, 23] > .5) + 0.35 * (X[:, 24] > .5)
         + 0.2 * (X[:, 25] > .5) + 0.15 * (X[:, 17] < .05) + 0.1 * (X[:, 19] < .05)
         + 0.1 * (X[:, 1] < .05))
    return np.minimum(1.0, s)


def gen_reports(rng, n, bot_frac, evade, hard):
    """evade/hard = (a, b) de una Beta por fila: cuanto del perfil contrario se imita."""
    y = (rng.random(n) < bot_frac).astype(np.uint8)
    H = gen_humans(rng, n)
    B = gen_bots(rng, n)
    X = np.where(y[:, None] == 1, B, H).astype(np.float32)
    e = rng.beta(evade[0], evade[1], size=n)
    h = rng.beta(hard[0], hard[1], size=n)
    for g in GROUPS:
        m = (y == 1) & (rng.random(n) < e)       # bot que copia a un humano
        i = np.flatnonzero(m)
        X[i[:, None], g] = H[i[:, None], g]
        m = (y == 0) & (rng.random(n) < h)       # humano con pinta de bot (VM, privacidad)
        i = np.flatnonzero(m)
        X[i[:, None], g] = B[i[:, None], g]
    return np.round(X, 4).astype(np.float32), y


UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
]
HEADLESS_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/126.0.0.0 Safari/537.36"

SPLITS = {
    # nombre: (bot_frac, evasion Beta, humanos-duros Beta)
    "train": (0.50, (1.0, 4.0), (1.0, 12.0)),
    "val": (0.50, (1.0, 4.0), (1.0, 12.0)),
    "val_shift": (0.35, (3.0, 2.0), (1.0, 6.0)),  # distribucion distinta: bots mucho mas evasivos
}


def gen_chunk(job):
    out_dir, split, cid, n, seed, ts0 = job
    rng = np.random.default_rng(np.random.SeedSequence([seed, sorted(SPLITS).index(split), cid]))
    bf, ev, hd = SPLITS[split]
    X, y = gen_reports(rng, n, bf, ev, hd)
    score = heuristic(X)
    gid = rng.integers(0, 2 ** 62, size=n)
    ipx = rng.integers(0, 2 ** 62, size=n)
    uas = rng.integers(0, len(UAS), size=n)
    path = os.path.join(out_dir, "part_%s_%06d.jsonl" % (split, cid))
    with open(path, "w", encoding="utf-8") as fh:
        for i in range(n):
            ua = HEADLESS_UA if X[i, 23] > 0.5 else UAS[uas[i]]
            rec = {
                "ts": datetime.fromtimestamp(ts0 + cid * 60 + i * 0.001, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "ip": "%016x" % ipx[i], "gid": "%016x" % gid[i],
                "score": round(float(score[i]), 4), "ua": ua,
                "webdriver": bool(X[i, 0] > .5), "automation": bool(X[i, 24] > .5),
                "features": X[i].tolist(), "label": int(y[i]), "source": "synthetic",
            }
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return cid, X, y, path


def generate_reports(cfg):
    out = cfg["out"]
    cache = cfg["cache"]
    meta_path = os.path.join(cache, "meta.json")
    want = {"reports": cfg["reports"], "seed": cfg["seed"], "gen_version": 1}
    try:
        old = json.load(open(meta_path))
        if old.get("gen") == want and all(os.path.exists(os.path.join(cache, f)) for f in ("train_X.npy", "val_shift_X.npy", "val_X.npy")):
            log("reportes ya generados en cache (%s filas), reutilizo" % cfg["reports"])
            return want
    except (OSError, ValueError):
        pass
    sizes = {"train": cfg["reports"],
             "val": min(200_000, max(2_000, cfg["reports"] // 10)),
             "val_shift": min(300_000, max(2_000, cfg["reports"] // 10))}
    chunk = 25_000
    ts0 = time.time() - 30 * 86400
    tmp = os.path.join(cache, "parts")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    workers = max(1, cfg["cpus"])
    jobs = []
    for split, total in sizes.items():
        cid = 0
        left = total
        while left > 0:
            m = min(chunk, left)
            jobs.append((tmp, split, cid, m, cfg["seed"], ts0))
            cid += 1
            left -= m
    log("generando %s reportes (train) + validacion con %d procesos..." % (format(sizes["train"], ","), workers))
    res = {s: {} for s in sizes}
    t0 = time.time()
    with mp.get_context("spawn").Pool(workers) as pool:
        done = 0
        for cid, X, y, path in pool.imap_unordered(gen_chunk, jobs, chunksize=1):
            split = os.path.basename(path).split("_", 1)[1].rsplit("_", 1)[0]
            res[split][cid] = (X, y, path)
            done += 1
            if done % 20 == 0:
                log("  %d/%d trozos (%.0fs)" % (done, len(jobs), time.time() - t0))
    names = {"train": "reports.jsonl", "val": "reports_val.jsonl", "val_shift": "reports_val_shift.jsonl"}
    for split in sizes:
        order = sorted(res[split])
        X = np.concatenate([res[split][c][0] for c in order])
        y = np.concatenate([res[split][c][1] for c in order])
        np.save(os.path.join(cache, split + "_X.npy"), X)
        np.save(os.path.join(cache, split + "_y.npy"), y)
        with open(os.path.join(out, names[split]), "wb") as dst:
            for c in order:
                with open(res[split][c][2], "rb") as src:
                    shutil.copyfileobj(src, dst, 1 << 20)
        log("  %s: %s filas -> %s (bots %.1f%%)" % (split, format(len(y), ","), names[split], 100 * y.mean()))
    shutil.rmtree(tmp, ignore_errors=True)
    json.dump({"gen": want}, open(meta_path, "w"))
    return want


# --------------------------------------------------------------------------
# 2. Datos reales etiquetados + hasta 10 datasets externos
# --------------------------------------------------------------------------
def load_real(path, cache):
    for stale in glob.glob(os.path.join(cache, "real_*.npy")):
        os.remove(stale)
    if not path or not os.path.exists(path):
        return 0
    X, y, g = [], [], []
    unl = 0
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            f = r.get("features")
            if not isinstance(f, list) or len(f) != NF:
                continue
            lab = r.get("label")
            if lab in (0, 1, True, False):
                X.append([min(1.0, max(0.0, float(v))) for v in f])
                y.append(int(lab))
                g.append(str(r.get("dev") or r.get("gid") or len(y)))  # 'dev' = dispositivo (collect_real.py)
            else:
                unl += 1
    if unl:
        log("real: %d reportes sin 'label' ignorados (etiquetarlos con un campo label 0/1; usar el score del propio guard seria circular)" % unl)
    if not y:
        return 0
    X = np.asarray(X, np.float32)
    y = np.asarray(y, np.uint8)
    # Validacion por dispositivo/fuente y estratificada por clase (evita que el mismo dispositivo caiga en train y val).
    keys = np.array(g)
    val = np.zeros(len(y), bool)
    rs = np.random.default_rng(0)
    for lab in (0, 1):
        idx = np.flatnonzero(y == lab)
        ks = sorted(set(keys[idx].tolist()), key=lambda s: hashlib.md5(s.encode()).hexdigest())
        if len(ks) >= 3:
            vk = set(ks[:max(1, round(0.2 * len(ks)))])
            val[idx[np.isin(keys[idx], list(vk))]] = True
        elif len(idx) >= 5:
            val[rs.choice(idx, max(1, len(idx) // 5), replace=False)] = True
            log("AVISO real: clase %d con solo %d dispositivos/fuentes; validacion al azar (puede filtrar info del mismo dispositivo)" % (lab, len(ks)))
    if len(set(y.tolist())) < 2:
        log("AVISO real: solo hay una clase en los reportes reales; los IGNORO (entrenar con una sola clase real sesga el modelo)")
        return 0
    if not (val.any() and len(set(y[val].tolist())) == 2):
        val[:] = False
        log("AVISO real: sin validacion real con las dos clases; todo va a entrenamiento (la seleccion usara solo val_shift)")
    np.save(os.path.join(cache, "real_train_X.npy"), X[~val])
    np.save(os.path.join(cache, "real_train_y.npy"), y[~val])
    if val.any():
        np.save(os.path.join(cache, "real_val_X.npy"), X[val])
        np.save(os.path.join(cache, "real_val_y.npy"), y[val])
    log("real etiquetados: %d train / %d val (bots %d, humanos %d)" % ((~val).sum(), val.sum(), int(y.sum()), int((y == 0).sum())))
    return int(len(y))


LABEL_NAMES = ["is_bot", "isbot", "bot", "label", "labels", "target", "class", "y", "is_malicious", "malicious",
               "attack", "is_attack", "anomaly", "is_fraud", "fraud", "robot", "is_robot", "is_automated"]
NEG_WORDS = {"benign", "normal", "human", "legit", "legitimate", "clean", "ham", "0", "0.0", "false", "no", "real", "good"}


def read_table(path, cap):
    import pandas as pd
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".tsv", ".txt"):
        return pd.read_csv(path, nrows=cap, sep="\t" if ext == ".tsv" else ",", low_memory=False, on_bad_lines="skip")
    if ext == ".parquet":
        return pd.read_parquet(path).head(cap)
    if ext in (".jsonl", ".ndjson"):
        return pd.read_json(path, lines=True, nrows=cap)
    return None


def find_label(df):
    cols = {str(c).lower().strip(): c for c in df.columns}
    for name in LABEL_NAMES:
        if name in cols:
            col = cols[name]
            s = df[col]
            if s.dtype == bool:
                y = s.astype(np.uint8).to_numpy()
            elif np.issubdtype(s.dtype, np.number):
                u = np.unique(s.dropna())
                if len(u) != 2:
                    continue
                y = (s == u.max()).astype(np.uint8).to_numpy()
            else:
                y = (~s.astype(str).str.lower().str.strip().isin(NEG_WORDS)).astype(np.uint8).to_numpy()
            rate = y.mean()
            if 0.05 <= rate <= 0.95:
                return col, y
    return None, None


def load_external(cfg, cache, ext_bytes):
    if cfg["no_ext"]:
        return []
    try:
        import pandas  # noqa: F401
    except ImportError:
        log("pandas no disponible: sin datasets externos")
        return []
    roots = list(cfg["data"])
    if os.path.isdir("/kaggle/input"):
        roots.append("/kaggle/input")
    for slug in [s for s in cfg["kaggle_datasets"].split(",") if s.strip()]:
        dest = os.path.join(cache, "kaggle_dl", slug.strip().replace("/", "__"))
        try:
            subprocess.run(["kaggle", "datasets", "download", "-d", slug.strip(), "-p", dest, "--unzip"],
                           check=True, timeout=1800, capture_output=True)
            roots.append(dest)
        except Exception as exc:  # noqa: BLE001
            log("no pude bajar %s (%s); adjuntalo como Input del notebook" % (slug, exc))
    files = []
    for root in roots:
        for ext in ("csv", "tsv", "parquet", "jsonl", "ndjson"):
            files += glob.glob(os.path.join(root, "**", "*." + ext), recursive=True)
    files = sorted(set(files), key=lambda p: -os.path.getsize(p))
    per = ext_bytes / max(1, cfg["max_sources"])
    out = []
    for path in files:
        if len(out) >= cfg["max_sources"]:
            break
        if os.path.basename(path).lower().startswith(("sample_submission", "submission")):
            continue
        try:
            df = read_table(path, 3_000_000)
            if df is None or len(df) < 1000:
                continue
            col, y = find_label(df)
            if col is None:
                continue
            num = df.drop(columns=[col]).select_dtypes(include=[np.number])
            num = num.loc[:, [c for c in num.columns if str(c).lower().strip() not in ("id", "index", "unnamed: 0")]]
            num = num.loc[:, num.isna().mean() < 0.5]
            num = num.replace([np.inf, -np.inf], np.nan)
            num = num.loc[:, num.nunique() > 1].iloc[:, :256]
            if num.shape[1] < 2:
                continue
            X = num.fillna(num.median()).to_numpy(np.float32)
            mu, sd = X.mean(0), X.std(0) + 1e-6
            X = np.clip((X - mu) / sd, -5, 5).astype(np.float32)
            rows = int(max(10_000, per // (4 * X.shape[1])))
            if len(X) > rows:
                sel = np.random.default_rng(len(out)).choice(len(X), rows, replace=False)
                X, y = X[sel], y[sel]
            i = len(out)
            np.save(os.path.join(cache, "ext_%d_X.npy" % i), X)
            np.save(os.path.join(cache, "ext_%d_y.npy" % i), y.astype(np.uint8))
            out.append({"name": os.path.relpath(path, "/") if path.startswith("/") else path, "dim": int(X.shape[1]), "rows": int(len(X)), "label": str(col), "pos": float(y.mean())})
            log("ext[%d] %s  filas=%d dim=%d label='%s' positivos=%.1f%%" % (i, path, len(X), X.shape[1], col, 100 * y.mean()))
        except Exception as exc:  # noqa: BLE001
            log("ignoro %s: %s" % (path, exc))
    if len(out) < cfg["max_sources"]:
        log("solo %d datasets externos utiles (pedidos %d). Adjunta mas como Input en Kaggle o usa --data / --kaggle-datasets" % (len(out), cfg["max_sources"]))
    return out


def host_resources():
    try:
        import psutil
        ram = psutil.virtual_memory().available
    except Exception:  # noqa: BLE001
        ram = 8 << 30
    gpus = []
    try:
        import torch
        for i in range(torch.cuda.device_count()):
            gpus.append(torch.cuda.get_device_properties(i).total_memory)
    except Exception:  # noqa: BLE001
        pass
    return ram, gpus


def prepare(cfg):
    ram, gpus = host_resources()
    log("RAM libre %.1f GB | GPUs: %s | CPUs: %d" % (ram / 2 ** 30, [round(g / 2 ** 30, 1) for g in gpus] or "ninguna", cfg["cpus"]))
    gen = generate_reports(cfg)
    n_real = load_real(cfg["real"], cfg["cache"])
    vram = min(gpus) if gpus else ram / max(1, cfg["workers"])
    guard_bytes = cfg["reports"] * (NF * 4 + 1)
    ext_bytes = max(0.0, min(0.5 * cfg["vram_frac"] * vram - guard_bytes, cfg["vram_frac"] * 0.5 * ram))
    ext = load_external(cfg, cfg["cache"], ext_bytes)
    meta = {"gen": gen, "n_real": n_real, "ext": ext, "reports": cfg["reports"]}
    json.dump(meta, open(os.path.join(cfg["cache"], "meta.json"), "w"), indent=1)
    return meta


# --------------------------------------------------------------------------
# 3. Metricas, cuantizado y exportacion (numpy; replica exactamente guard.js)
# --------------------------------------------------------------------------
def clf_metrics(p, y, thr):
    pred = p >= thr
    pos = y == 1
    tp = int(np.sum(pred & pos)); fp = int(np.sum(pred & ~pos))
    tn = int(np.sum(~pred & ~pos)); fn = int(np.sum(~pred & pos))
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {"accuracy": round((tp + tn) / max(1, len(y)), 4), "precision": round(prec, 4), "recall": round(rec, 4),
            "f1": round(f1, 4), "truePositive": tp, "falsePositive": fp, "trueNegative": tn, "falseNegative": fn}


def tpr_at_fpr(p, y, fpr=0.01):
    neg = p[y == 0]
    pos = p[y == 1]
    if len(neg) == 0 or len(pos) == 0:
        return 0.0
    thr = np.quantile(neg, 1 - fpr)
    return float(np.mean(pos > thr))


def auc(p, y):
    npos = int((y == 1).sum()); nneg = len(y) - npos
    if npos == 0 or nneg == 0:
        return float("nan")
    order = np.argsort(p, kind="mergesort")
    ranks = np.empty(len(p)); ranks[order] = np.arange(1, len(p) + 1)
    return float((ranks[y == 1].sum() - npos * (npos + 1) / 2) / (npos * nneg))


def bce(p, y):
    p = np.clip(p, 1e-7, 1 - 1e-7)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def summarize(p, y):
    return {"auc": round(auc(p, y), 5), "tpr_at_fpr1": round(tpr_at_fpr(p, y), 4), "loss": round(bce(p, y), 5),
            "at_0.5": clf_metrics(p, y, 0.5), "at_0.85": clf_metrics(p, y, 0.85)}


def selection_score(sets):
    """sets: lista de (p, y) -> mayor es mejor (TPR con FPR<=1% + un poco de AUC)."""
    t = np.mean([tpr_at_fpr(p, y) for p, y in sets])
    a = np.nanmean([auc(p, y) for p, y in sets])
    return float(t + 0.01 * a)


def quantize(w):
    w = np.asarray(w, np.float32).ravel()
    m = float(np.max(np.abs(w))) if w.size else 0.0
    scale = m / 127.0 if m > 0 else 1.0
    q = np.clip(np.round(w / scale), -127, 127).astype(np.int8)
    return {"scale": scale, "data": base64.b64encode(q.tobytes()).decode("ascii")}


def dequantize(t):
    return np.frombuffer(base64.b64decode(t["data"]), dtype=np.int8).astype(np.float32) * np.float32(t["scale"])


def predict_quant(model, X):
    """Misma maquina que infer() de guard.js: relu(x @ w1.T + b1) @ w2 + b2 -> sigmoide."""
    hidden = model["arch"][1]
    w1 = dequantize(model["quant"]["w1"]).reshape(hidden, NF)
    b1 = dequantize(model["quant"]["b1"])
    w2 = dequantize(model["quant"]["w2"])
    b2 = dequantize(model["quant"]["b2"])[0]
    out = np.empty(len(X), np.float32)
    for s in range(0, len(X), 200_000):
        h = np.maximum(X[s:s + 200_000] @ w1.T + b1, 0)
        out[s:s + 200_000] = 1 / (1 + np.exp(-(h @ w2 + b2)))
    return out


def build_model_json(w, meta):
    hidden = int(w["b1"].shape[0])
    return {
        "version": 2, "arch": [NF, hidden, 1], "features": FEATURES,
        "trainedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "source": meta.get("source", "train.py"), "samples": meta.get("samples", 0), "epochs": meta.get("epochs", 0),
        "metrics": meta.get("metrics", {}), "validationAccuracy": meta.get("validationAccuracy", 0),
        "validationLoss": meta.get("validationLoss", 0), "parameters": NF * hidden + hidden + hidden + 1,
        "quant": {"w1": quantize(w["w1"]), "b1": quantize(w["b1"]), "w2": quantize(w["w2"]), "b2": quantize(w["b2"])},
        "trainer": meta.get("trainer", {}),
    }


def atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# 4. Worker de entrenamiento (float32 estricto; 1 proceso por GPU, o CPU)
# --------------------------------------------------------------------------
def sample_hp(rng, cfg, has_real, n_ext, n_rows):
    hidden = rng.choice([h for h in (128, 192, 256, 384, 512, 640, 768, 882, 1024, 1536, 2048) if h <= cfg["hidden_max"]])
    return {
        "hidden": hidden,
        "lr": 10 ** rng.uniform(-3.5, -1.8),
        "wd": 10 ** rng.uniform(-6, -2),
        "dropout": rng.choice([0.0, 0.0, 0.05, 0.1, 0.2]),
        "ls": rng.choice([0.0, 0.0, 0.01, 0.03]),
        "batch": rng.choice([8192, 16384, 32768, 65536, 131072, 262144]),
        "ext_w": rng.choice([0.0, 0.0, 0.1, 0.3, 1.0]) if n_ext else 0.0,
        "real_w": rng.choice([0.1, 0.3, 1.0] if has_real < 20000 else [1.0, 3.0, 10.0]) if has_real else 0.0,
        "seconds": cfg["trial_seconds"] * rng.uniform(0.6, 1.4),
        "seed": rng.randrange(1 << 30),
        "qat": rng.random() < 0.75,
    }


def worker_main(rank, gpu, cfg, q):
    global LOG_PATH
    LOG_PATH = cfg["log_path"]
    import torch
    import torch.nn as nn
    torch.set_default_dtype(torch.float32)
    torch.backends.cuda.matmul.allow_tf32 = False   # 32 bits reales
    torch.backends.cudnn.allow_tf32 = False
    if gpu is None:
        dev = torch.device("cpu")
        torch.set_num_threads(max(1, cfg["cpus"] // max(1, cfg["workers"])))
    else:
        dev = torch.device("cuda:%d" % gpu)
        torch.cuda.set_device(dev)
    cache = cfg["cache"]
    meta = json.load(open(os.path.join(cache, "meta.json")))

    def ld(name):
        return np.load(os.path.join(cache, name))

    def tg(a):
        return torch.from_numpy(a).to(dev)

    gX, gy = tg(ld("train_X.npy")), tg(ld("train_y.npy").astype(np.float32))
    val_np = {k: (ld(k + "_X.npy"), ld(k + "_y.npy")) for k in ("val", "val_shift")}
    has_real = os.path.exists(os.path.join(cache, "real_train_X.npy")) and meta.get("n_real", 0) > 0
    if has_real:
        rX, ry = tg(ld("real_train_X.npy")), tg(ld("real_train_y.npy").astype(np.float32))
        if os.path.exists(os.path.join(cache, "real_val_X.npy")):
            val_np["real_val"] = (ld("real_val_X.npy"), ld("real_val_y.npy"))
    ext = [(tg(ld("ext_%d_X.npy" % i)), tg(ld("ext_%d_y.npy" % i).astype(np.float32))) for i in range(len(meta["ext"]))]
    ext_dims = [e[0].shape[1] for e in ext]
    val_t = {k: torch.from_numpy(v[0]).to(dev) for k, v in val_np.items()}
    if dev.type == "cuda":
        free, total = torch.cuda.mem_get_info(dev)
    else:
        free = total = 8 << 30
    act_budget = free * cfg["vram_frac"] * 0.5 / 0.80 if dev.type == "cuda" else 2 << 30
    log("worker %d en %s: datos cargados (libre %.1f GB, ext=%d, real=%s)" % (rank, dev, free / 2 ** 30, len(ext), has_real))

    def fq(w):
        """Cuantizacion int8 simulada (misma escala por tensor que el export) con gradiente directo (STE)."""
        s = w.detach().abs().max().clamp_min(1e-8) / 127.0
        return w + ((torch.round(w / s).clamp(-127, 127) * s) - w).detach()

    class Net(nn.Module):
        def __init__(self, hidden, dropout, qat):
            super().__init__()
            self.qat = qat
            self.l1 = nn.Linear(NF, hidden)
            self.l2 = nn.Linear(hidden, 1)
            nn.init.zeros_(self.l2.bias)
            self.drop = nn.Dropout(dropout)
            self.adapters = nn.ModuleList([nn.Linear(d, NF) for d in ext_dims])

        def core(self, x):
            w1, b1, w2, b2 = self.l1.weight, self.l1.bias, self.l2.weight, self.l2.bias
            if self.qat:  # entrena ya viendo los pesos int8 que ejecutara guard.js
                w1, b1, w2, b2 = fq(w1), fq(b1), fq(w2), fq(b2)
            h = self.drop(torch.relu(torch.nn.functional.linear(x, w1, b1)))
            return torch.nn.functional.linear(h, w2, b2).squeeze(1)

        def ext_forward(self, i, x):
            return self.core(torch.sigmoid(self.adapters[i](x)))

    def predict(net, X):
        net.eval()
        outs = []
        with torch.no_grad():
            for s in range(0, X.shape[0], 1 << 19):
                outs.append(torch.sigmoid(net.core(X[s:s + (1 << 19)])).float().cpu())
        net.train()
        return torch.cat(outs).numpy()

    def evaluate(net):
        ps = {k: predict(net, v) for k, v in val_t.items()}
        sets = [(ps["val_shift"], val_np["val_shift"][1])]
        if "real_val" in ps and len(ps["real_val"]):
            sets.append((ps["real_val"], val_np["real_val"][1]))
        vloss = bce(ps["val"], val_np["val"][1])
        return selection_score(sets), vloss, ps

    rng = random.Random(cfg["seed"] * 7919 + rank)
    batch_cap = 1 << 30
    trial = 0
    while time.time() < cfg["deadline"] - 10:
        trial += 1
        hp = sample_hp(rng, cfg, int(rX.shape[0]) if has_real else 0, len(ext), int(gX.shape[0]))
        hp["batch"] = int(min(hp["batch"], batch_cap, max(1024, int(act_budget / (hp["hidden"] * 4 * 5))), gX.shape[0] // 2))
        try:
            torch.manual_seed(hp["seed"])
            net = Net(hp["hidden"], hp["dropout"], hp["qat"]).to(dev)
            params = list(net.parameters())
            try:
                opt = torch.optim.AdamW(params, lr=hp["lr"], weight_decay=hp["wd"], fused=(dev.type == "cuda"))
            except (TypeError, RuntimeError):
                opt = torch.optim.AdamW(params, lr=hp["lr"], weight_decay=hp["wd"])
            lossf = nn.BCEWithLogitsLoss()
            n = gX.shape[0]
            bs = hp["batch"]
            perm = torch.randperm(n, device=dev)
            pos = 0
            t0 = time.time()
            end = min(t0 + hp["seconds"], cfg["deadline"] - 8)
            next_eval = t0 + cfg["eval_every"]
            best = {"J": -1.0}
            steps = 0
            ls = hp["ls"]
            while True:
                now = time.time()
                if now >= end:
                    break
                prog = (now - t0) / max(1e-6, end - t0)
                scale = prog / 0.03 if prog < 0.03 else 0.5 * (1 + math.cos(math.pi * (prog - 0.03) / 0.97))
                lr = hp["lr"] * max(0.01, scale)
                for g in opt.param_groups:
                    g["lr"] = lr
                if pos + bs > n:
                    perm = torch.randperm(n, device=dev)
                    pos = 0
                idx = perm[pos:pos + bs]
                pos += bs
                yb = gy[idx] * (1 - ls) + 0.5 * ls
                loss = lossf(net.core(gX[idx]), yb)
                if has_real:
                    ridx = torch.randint(0, rX.shape[0], (max(256, bs // 8),), device=dev)
                    loss = loss + hp["real_w"] * lossf(net.core(rX[ridx]), ry[ridx] * (1 - ls) + 0.5 * ls)
                if hp["ext_w"] > 0:
                    eb = max(1024, bs // 4)
                    for i, (eX, ey) in enumerate(ext):
                        eidx = torch.randint(0, eX.shape[0], (min(eb, eX.shape[0]),), device=dev)
                        loss = loss + (hp["ext_w"] / len(ext)) * lossf(net.ext_forward(i, eX[eidx]), ey[eidx])
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(params, 5.0)
                opt.step()
                steps += 1
                if now >= next_eval:
                    next_eval = now + cfg["eval_every"]
                    if not math.isfinite(loss.detach().item()):
                        log("worker %d trial %d: loss no finita, abandono" % (rank, trial))
                        break
                    J, vloss, _ = evaluate(net)
                    if J > best["J"]:
                        best = {"J": J, "vloss": vloss, "steps": steps, "w": _snap(net)}
            J, vloss, _ = evaluate(net)
            if J > best["J"]:
                best = {"J": J, "vloss": vloss, "steps": steps, "w": _snap(net)}
            hp_out = dict(hp)
            hp_out["lr"] = float("%.3g" % hp["lr"]); hp_out["wd"] = float("%.3g" % hp["wd"])
            log("worker %d trial %d H=%d B=%d lr=%.1e qat=%s ext=%.1f real=%.0f steps=%d  J=%.4f" % (
                rank, trial, hp["hidden"], bs, hp["lr"], hp["qat"], hp["ext_w"], hp["real_w"], steps, best["J"]))
            if "w" in best:
                q.put({"rank": rank, "trial": trial, "hp": hp_out, "J": best["J"], "vloss": best["vloss"],
                       "steps": best["steps"], "total_steps": steps, "w": best["w"]})
            del net, opt
        except torch.cuda.OutOfMemoryError:
            batch_cap = max(1024, hp["batch"] // 2)
            log("worker %d: OOM con B=%d, bajo el tope a %d" % (rank, hp["batch"], batch_cap))
            if dev.type == "cuda":
                torch.cuda.empty_cache()
    q.put({"done": rank})


def _snap(net):
    return {"w1": net.l1.weight.detach().cpu().numpy().copy(), "b1": net.l1.bias.detach().cpu().numpy().copy(),
            "w2": net.l2.weight.detach().cpu().numpy().reshape(-1).copy(), "b2": net.l2.bias.detach().cpu().numpy().copy()}


# --------------------------------------------------------------------------
# 5. Maestro: lanza workers, exporta el mejor modelo en cuanto aparece
# --------------------------------------------------------------------------
def gpu_status():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=10).stdout.strip().replace("\n", " | ")
        return out
    except Exception:  # noqa: BLE001
        return "sin nvidia-smi"


def train(cfg, meta):
    cache = cfg["cache"]
    val = {k: (np.load(os.path.join(cache, k + "_X.npy")), np.load(os.path.join(cache, k + "_y.npy"))) for k in ("val", "val_shift")}
    real_val = None
    if os.path.exists(os.path.join(cache, "real_val_X.npy")) and meta.get("n_real", 0):
        real_val = (np.load(os.path.join(cache, "real_val_X.npy")), np.load(os.path.join(cache, "real_val_y.npy")))
    base = heuristic(val["val_shift"][0])
    baseline = {"heuristic_val_shift": {"tpr_at_fpr1": round(tpr_at_fpr(base, val["val_shift"][1]), 4),
                                         "at_0.85": clf_metrics(base, val["val_shift"][1], 0.85)}}
    log("referencia (heuristica actual del guard) en val_shift: %s" % baseline["heuristic_val_shift"])

    ngpu = 0
    try:
        import torch
        ngpu = torch.cuda.device_count()
    except Exception:  # noqa: BLE001
        pass
    assigns = [i % ngpu for i in range(ngpu * cfg["procs_per_gpu"])] if ngpu else [None] * cfg["workers"]
    cfg["workers"] = len(assigns)
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=worker_main, args=(r, g, cfg, q), daemon=True) for r, g in enumerate(assigns)]
    for p in procs:
        p.start()
    log("lanzados %d workers (%s). Deadline en %.2f h" % (len(procs), "GPU" if ngpu else "CPU", (cfg["deadline"] - time.time()) / 3600))

    best = {"J": -1}
    n_trials = 0
    finished = 0
    last_report = time.time()
    n_train = len(np.load(os.path.join(cache, "train_y.npy"), mmap_mode="r")) + meta.get("n_real", 0)
    trials_f = open(os.path.join(cfg["out"], "trials.jsonl"), "a", encoding="utf-8")
    while finished < len(procs):
        try:
            msg = q.get(timeout=5)
        except queue.Empty:
            msg = None
            if not any(p.is_alive() for p in procs):
                break
            if time.time() > cfg["deadline"] + 180:
                log("pasado el deadline + 180 s: termino workers")
                break
        if time.time() - last_report > 300:
            last_report = time.time()
            log("quedan %.2f h | trials=%d | mejor J=%.4f | GPU: %s" % (max(0, cfg["deadline"] - time.time()) / 3600, n_trials, best["J"], gpu_status()))
        if msg is None:
            continue
        if "done" in msg:
            finished += 1
            continue
        n_trials += 1
        trials_f.write(json.dumps({"rank": msg["rank"], "trial": msg["trial"], "hp": msg["hp"], "J": round(msg["J"], 5), "vloss": round(msg["vloss"], 5), "steps": msg["total_steps"]}) + "\n")
        trials_f.flush()
        if msg["J"] <= best["J"]:
            continue
        w = msg["w"]
        model = build_model_json(w, {"source": "train.py synthetic+real+ext", "samples": n_train})
        pq = {k: predict_quant(model, v[0]) for k, v in val.items()}
        if real_val is not None:
            pq["real_val"] = predict_quant(model, real_val[0])
        sets = [(pq["val_shift"], val["val_shift"][1])] + ([(pq["real_val"], real_val[1])] if real_val is not None else [])
        Jq = selection_score(sets)  # puntuacion tras cuantizar a int8 (lo que de verdad correra en el navegador)
        if Jq <= best["J"]:
            continue
        rep = {"val": summarize(pq["val"], val["val"][1]), "val_shift": summarize(pq["val_shift"], val["val_shift"][1])}
        if real_val is not None:
            rep["real_val"] = summarize(pq["real_val"], real_val[1])
        m5 = rep["val"]["at_0.5"]
        model.update({"metrics": m5, "validationAccuracy": m5["accuracy"], "validationLoss": rep["val"]["loss"],
                      "epochs": round(msg["steps"] * msg["hp"]["batch"] / max(1, n_train), 2),
                      "trainer": {"hp": msg["hp"], "J_quantized": round(Jq, 5), "realLabeledSamples": meta.get("n_real", 0),
                                  "externalDatasets": len(meta.get("ext", [])), "report": rep, "baseline": baseline}})
        atomic_write(os.path.join(cfg["out"], "guard-model.json"), json.dumps(model, separators=(",", ":")))
        best = {"J": Jq, "model": model, "report": rep}
        log("NUEVO MEJOR (trial %d/w%d) H=%d  J_int8=%.4f | val_shift TPR@FPR1%%=%.3f AUC=%.4f | val acc=%.4f -> guard-model.json" % (
            msg["trial"], msg["rank"], msg["hp"]["hidden"], Jq, rep["val_shift"]["tpr_at_fpr1"], rep["val_shift"]["auc"], m5["accuracy"]))
    for p in procs:
        p.join(timeout=30)
        if p.is_alive():
            p.terminate()
    trials_f.close()
    rv = (best.get("report") or {}).get("real_val")
    if rv is None:
        verdict = "NO DESPLEGAR: sin validacion real (solo datos sinteticos)"
    else:
        c85 = rv["at_0.85"]
        fpr85 = c85["falsePositive"] / max(1, c85["falsePositive"] + c85["trueNegative"])
        verdict = ("OK para probar: falsos positivos en humanos reales %.1f%% al umbral 0.85" % (100 * fpr85)) if fpr85 <= 0.02 \
            else ("NO DESPLEGAR: bloquearia %.1f%% de los humanos reales al umbral 0.85" % (100 * fpr85))
    summary = {"finished": datetime.now(timezone.utc).isoformat(), "trials": n_trials, "best_J_int8": best["J"], "deploy_verdict": verdict,
               "report": best.get("report"), "baseline": baseline, "real_labeled": meta.get("n_real", 0),
               "external_datasets": meta.get("ext", []), "synthetic_reports": cfg["reports"]}
    atomic_write(os.path.join(cfg["out"], "summary.json"), json.dumps(summary, indent=1))
    atomic_write(os.path.join(cfg["out"], "DONE.txt"), "entrenamiento terminado %s\n" % summary["finished"])
    log("FIN. trials=%d  mejor J(int8)=%.4f  -> %s" % (n_trials, best["J"], os.path.join(cfg["out"], "guard-model.json")))
    log("VEREDICTO: %s" % verdict)
    if not meta.get("n_real"):
        log("AVISO: 0 reportes reales etiquetados. Las metricas son sobre datos sinteticos; valida con trafico real antes de desplegar.")


# --------------------------------------------------------------------------
def main():
    global LOG_PATH
    ap = argparse.ArgumentParser(description="Entrena el guard de Nyrox (todo en un comando).")
    ap.add_argument("--hours", type=float, default=12.0, help="horas totales desde que lanzas el comando (default 12)")
    ap.add_argument("--reports", type=int, default=6_000_000, help="reportes sinteticos de entrenamiento")
    ap.add_argument("--out", default=None)
    ap.add_argument("--real", default=None, help="JSONL de reportes reales CON campo label 0/1")
    ap.add_argument("--data", nargs="*", default=[], help="carpetas extra con datasets tabulares")
    ap.add_argument("--kaggle-datasets", default="", help="owner/slug,owner/slug (requiere internet + kaggle CLI)")
    ap.add_argument("--max-sources", type=int, default=10)
    ap.add_argument("--no-ext", action="store_true")
    ap.add_argument("--hidden-max", type=int, default=1024, help="tope de neuronas ocultas (el tamano del JSON crece con esto)")
    ap.add_argument("--trial-minutes", type=float, default=12.0)
    ap.add_argument("--eval-every", type=float, default=20.0, help="segundos entre evaluaciones")
    ap.add_argument("--vram-frac", type=float, default=0.80, help="fraccion de VRAM a usar (1.0 arriesga OOM)")
    ap.add_argument("--procs-per-gpu", type=int, default=1)
    ap.add_argument("--workers", type=int, default=1, help="workers en CPU si no hay GPU")
    ap.add_argument("--seed", type=int, default=1234)
    ap.add_argument("--stage", choices=["all", "prepare", "train"], default="all")
    ap.add_argument("--smoke", action="store_true", help="prueba de 2 minutos")
    a = ap.parse_args()
    t_start = time.time()
    if a.smoke:
        a.hours, a.reports, a.trial_minutes, a.eval_every = 0.04, 60_000, 0.5, 5.0
    out = a.out or ("/kaggle/working" if os.path.isdir("/kaggle/working") else os.path.abspath("train_out"))
    out = os.path.join(out, "smoke") if a.smoke else out
    os.makedirs(out, exist_ok=True)
    cache = os.path.join(out, "cache")
    os.makedirs(cache, exist_ok=True)
    LOG_PATH = os.path.join(out, "train.log")
    real = a.real
    if real is None:
        for c in (["real-labeled.jsonl"] + glob.glob("/kaggle/input/*/real-labeled*.jsonl")
                  + ["guard-reports.jsonl", "data/guard-reports.jsonl"] + glob.glob("/kaggle/input/*/guard-reports*.jsonl")):
            if os.path.exists(c):
                real = c
                break
    cfg = {
        "out": out, "cache": cache, "log_path": LOG_PATH, "reports": a.reports, "seed": a.seed, "real": real,
        "data": a.data, "kaggle_datasets": a.kaggle_datasets, "max_sources": a.max_sources, "no_ext": a.no_ext,
        "hidden_max": a.hidden_max, "trial_seconds": a.trial_minutes * 60, "eval_every": a.eval_every,
        "vram_frac": a.vram_frac, "procs_per_gpu": a.procs_per_gpu, "workers": a.workers,
        "cpus": os.cpu_count() or 1, "deadline": t_start + a.hours * 3600,
    }
    log("train.py | salida: %s | fin previsto: %s" % (out, datetime.fromtimestamp(cfg["deadline"]).strftime("%Y-%m-%d %H:%M:%S")))
    if a.stage in ("all", "prepare"):
        meta = prepare(cfg)
    else:
        meta = json.load(open(os.path.join(cache, "meta.json")))
    if a.stage in ("all", "train"):
        train(cfg, meta)


if __name__ == "__main__":
    main()
