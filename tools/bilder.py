#!/usr/bin/env python3
"""Lädt die Kartenbilder (Größe "normal") für alle Karten aus den CSV-Dateien nach bilder/.

Liest alle *.csv im Hauptordner des Repositorys (oder die Dateien aus csv-dateien.json),
fragt die Karten bei Scryfall ab, lädt fehlende Bilder herunter, löscht Bilder von Karten,
die nicht mehr in den CSV-Dateien stehen, und schreibt bilder/index.json.

Aufruf im Hauptordner des Repositorys:  python3 tools/bilder.py
Es wird nur die Python-Standardbibliothek benötigt.
"""
import csv
import glob
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = os.environ.get("SCRYFALL_API", "https://api.scryfall.com").rstrip("/")
ROOT = os.environ.get("KARTEN_ROOT", ".")
WAIT_429 = float(os.environ.get("SCRYFALL_WAIT429", "31"))
HEADERS = {"User-Agent": "Kartenwand-Bilder/1.0", "Accept": "application/json;q=0.9,*/*;q=0.8"}
OUT = os.path.join(ROOT, "bilder")

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
IMG_RE = re.compile(r"/normal/(front|back)/[0-9a-f]/[0-9a-f]/([0-9a-f-]{36})\.jpg", re.I)
ALIASES = {
    "id": ["scryfall id", "scryfall_id", "scryfallid", "id"],
    "name": ["name", "card name", "card", "cardname"],
    "set": ["set code", "set_code", "set", "edition code", "edition"],
    "cn": ["collector number", "collector_number", "card number", "number", "cn"],
    "qty": ["quantity", "count", "qty", "amount"],
}


def log(msg):
    print(msg, flush=True)


def csv_files():
    manifest = os.path.join(ROOT, "csv-dateien.json")
    if os.path.exists(manifest):
        try:
            data = json.load(open(manifest, encoding="utf-8"))
            names = data if isinstance(data, list) else data.get("files", [])
            found = [os.path.join(ROOT, n) for n in names if os.path.exists(os.path.join(ROOT, n))]
            if found:
                return found
        except (OSError, ValueError):
            pass
    return sorted(glob.glob(os.path.join(ROOT, "*.csv")))


def norm_cn(s):
    s = (s or "").strip().lower()
    return re.sub(r"^0+(?=\d)", "", s)


def base_name(n):
    return re.sub(r"\s*\([^)]*\)", "", n or "").strip()


def read_identifiers(path):
    text = open(path, encoding="utf-8-sig", newline="").read()
    first = text.split("\n", 1)[0]
    delim = max([",", ";", "\t"], key=lambda d: first.count(d))
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    if not rows:
        return []
    head = [h.strip().lower() for h in rows[0]]
    col = {}
    for key, names in ALIASES.items():
        col[key] = next((head.index(a) for a in names if a in head), -1)
    if col["id"] < 0 and col["name"] < 0 and not (col["set"] >= 0 and col["cn"] >= 0):
        log("  übersprungen (keine Spalte mit Scryfall ID, Name oder Set und Nummer): " + os.path.basename(path))
        return []
    out = []
    for r in rows[1:]:
        def g(i):
            return r[i].strip() if 0 <= i < len(r) else ""
        try:
            qty = int(g(col["qty"])) if g(col["qty"]) else 1
        except ValueError:
            qty = 1
        if qty <= 0:
            continue
        cid = g(col["id"]).lower()
        if UUID.match(cid):
            out.append(("id:" + cid, {"id": cid}))
        elif g(col["set"]) and norm_cn(g(col["cn"])):
            s, n = g(col["set"]).lower(), norm_cn(g(col["cn"]))
            out.append((f"sc:{s}:{n}", {"set": s, "collector_number": n}))
        elif g(col["name"]):
            out.append(("n:" + base_name(g(col["name"])).lower(), {"name": base_name(g(col["name"]))}))
    return out


def post_collection(identifiers):
    body = json.dumps({"identifiers": identifiers}).encode("utf-8")
    for attempt in range(4):
        req = urllib.request.Request(API + "/cards/collection", data=body, method="POST",
                                     headers={**HEADERS, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                log(f"  Scryfall meldet das Abfrage-Limit, warte {WAIT_429:.0f} Sekunden …")
                time.sleep(WAIT_429)
            elif e.code >= 500:
                time.sleep(2 * (attempt + 1))
            else:
                raise
        except (urllib.error.URLError, TimeoutError):
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("Scryfall antwortet nicht")


def image_urls(card):
    urls = []
    if card.get("image_uris"):
        urls.append(card["image_uris"].get("normal"))
    else:
        for face in card.get("card_faces") or []:
            if face.get("image_uris"):
                urls.append(face["image_uris"].get("normal"))
    return [u for u in urls if u]


def file_name(url):
    m = IMG_RE.search(url)
    if not m:
        return ""
    return m.group(2).lower() + ("_back" if m.group(1).lower() == "back" else "") + ".jpg"


def download(item):
    name, url = item
    target = os.path.join(OUT, name)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"], "Accept": "image/jpeg,*/*"})
            with urllib.request.urlopen(req, timeout=60) as res:
                data = res.read()
            if len(data) < 500:
                raise ValueError("Antwort zu klein")
            with open(target + ".tmp", "wb") as f:
                f.write(data)
            os.replace(target + ".tmp", target)
            time.sleep(0.05)
            return name, True
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            time.sleep(1.5 * (attempt + 1))
    return name, False


def main():
    files = csv_files()
    if not files:
        log("Keine CSV-Dateien gefunden. Es wird nichts geändert.")
        return 0
    log("CSV-Dateien: " + ", ".join(os.path.basename(f) for f in files))
    ident = {}
    for f in files:
        for key, i in read_identifiers(f):
            ident.setdefault(key, i)
    if not ident:
        log("Keine Karten in den CSV-Dateien gefunden. Es wird nichts geändert.")
        return 0
    log(f"{len(ident)} verschiedene Karten")

    wanted = {}
    complete = True
    items = list(ident.values())
    batches = [items[i:i + 75] for i in range(0, len(items), 75)]
    for n, batch in enumerate(batches):
        try:
            data = post_collection(batch)
        except Exception as e:  # noqa: BLE001
            log(f"  Abfrage {n + 1} von {len(batches)} fehlgeschlagen: {e}")
            complete = False
            continue
        for card in data.get("data", []):
            for url in image_urls(card):
                name = file_name(url)
                if name:
                    wanted[name] = url
        for nf in data.get("not_found", []):
            log("  nicht bei Scryfall gefunden: " + json.dumps(nf, ensure_ascii=False))
        if n < len(batches) - 1:
            time.sleep(0.55)
    if not wanted:
        log("Keine Bilder zu laden. Es wird nichts geändert.")
        return 0

    os.makedirs(OUT, exist_ok=True)
    have = {f for f in os.listdir(OUT) if f.endswith(".jpg")}
    todo = [(n, u) for n, u in sorted(wanted.items()) if n not in have]
    log(f"{len(wanted)} Bilder gebraucht, {len(have & set(wanted))} schon vorhanden, {len(todo)} werden geladen")
    failed = []
    if todo:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for i, (name, ok) in enumerate(pool.map(download, todo), 1):
                if not ok:
                    failed.append(name)
                if i % 25 == 0 or i == len(todo):
                    log(f"  {i} von {len(todo)}")
    if failed:
        log(f"  {len(failed)} Bilder konnten nicht geladen werden und kommen beim nächsten Lauf dran.")

    if complete:
        removed = 0
        for f in os.listdir(OUT):
            if f.endswith(".jpg") and f not in wanted:
                os.remove(os.path.join(OUT, f))
                removed += 1
        if removed:
            log(f"{removed} Bilder von Karten entfernt, die nicht mehr in den CSV-Dateien stehen")
    else:
        log("Es wurden keine alten Bilder gelöscht, weil nicht alle Abfragen geklappt haben.")

    names = sorted(f for f in os.listdir(OUT) if f.endswith(".jpg"))
    index = os.path.join(OUT, "index.json")
    new = json.dumps(names, indent=0) + "\n"
    old = open(index, encoding="utf-8").read() if os.path.exists(index) else ""
    if new != old:
        with open(index, "w", encoding="utf-8") as f:
            f.write(new)
    log(f"Fertig: {len(names)} Bilder in bilder/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
