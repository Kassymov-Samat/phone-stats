"""
Мой телефон — приём данных с телефона и публикация статистики на GitHub Pages.

  POST /ingest   (заголовок X-Token) — приложение на телефоне раз в 15 мин присылает
                 сеансы приложений, разблокировки и точки местоположения → state/phone.db
  GET  /status   — что пришло последним (только с сервера)
  POST /publish  — опубликовать сейчас

Раз в час (если пришло новое) считает статистику по дням, месяцам и местам, шифрует
(AES-256-GCM, ключ из пароля сайта, PBKDF2) и выкладывает сайт + данные в ветку gh-pages.
В репозитории и на сайте лежат только зашифрованные данные — без пароля их не прочитать.

Настройки: state/config.json  {"token", "password", "salt", "repo", "gh_user"}
"""
import base64
import json
import math
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import defaultdict
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

PORT = 8804
ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
DB = STATE / "phone.db"
CONFIG = STATE / "config.json"
SITE = ROOT / "site"
lock = threading.Lock()
info = {"last_ingest": None, "last_publish": None, "publish_error": "", "dirty": False}

MAX_SESSION = 4 * 3600 * 1000   # один сеанс приложения не длиннее 4 ч (защита от сбоев статистики)


def cfg():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def db():
    STATE.mkdir(exist_ok=True)
    con = sqlite3.connect(DB, timeout=30)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (pkg TEXT, label TEXT, s INTEGER, e INTEGER, PRIMARY KEY (pkg, s));
        CREATE TABLE IF NOT EXISTS unlocks (t INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS locations (t INTEGER PRIMARY KEY, lat REAL, lon REAL, acc REAL);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    """)
    return con


def ingest(body):
    with lock, db() as con:
        for x in body.get("sessions") or []:
            s, e = int(x["s"]), int(x["e"])
            if e <= s:
                continue
            con.execute("""INSERT INTO sessions VALUES (?,?,?,?)
                           ON CONFLICT(pkg, s) DO UPDATE SET e = MAX(e, excluded.e), label = excluded.label""",
                        (x["p"], x.get("l") or x["p"], s, min(e, s + MAX_SESSION)))
        con.executemany("INSERT OR IGNORE INTO unlocks VALUES (?)", [(int(t),) for t in body.get("unlocks") or []])
        con.executemany("INSERT OR IGNORE INTO locations VALUES (?,?,?,?)",
                        [(int(p["t"]), float(p["lat"]), float(p["lon"]), float(p.get("acc", -1)))
                         for p in body.get("locations") or []])
        for k in ("device", "tz"):
            if body.get(k):
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(body[k])))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('last_ingest', ?)", (datetime.now().isoformat(timespec="seconds"),))
    info["last_ingest"] = datetime.now().isoformat(timespec="seconds")
    info["dirty"] = True
    return {"ok": True, "sessions": len(body.get("sessions") or []), "locations": len(body.get("locations") or [])}


# ── подсчёт ──
def union(iv):
    """Объединение пересекающихся отрезков [(s, e)]."""
    out = []
    for s, e in sorted(iv):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def split_days(s, e, tz):
    """Отрезок времени (мс) → куски по дням и часам: [(день, час, секунд)]."""
    out = []
    t = s
    while t < e:
        d = datetime.fromtimestamp(t / 1000, tz)
        nxt = (d.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).timestamp() * 1000
        end = min(e, nxt)
        out.append((d.strftime("%Y-%m-%d"), d.hour, (end - t) / 1000))
        t = end
    return out


def dist(a, b):
    """Расстояние в метрах между (lat, lon)."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def stays(points, radius=150, min_ms=15 * 60000, max_gap=6 * 3600000):
    """Остановки: подряд идущие точки в пределах radius метров дольше min_ms."""
    out, i = [], 0
    while i < len(points):
        j = i
        lat, lon = points[i][1], points[i][2]
        while j + 1 < len(points) and dist((lat, lon), points[j + 1][1:3]) < radius and points[j + 1][0] - points[j][0] < max_gap:
            j += 1
            n = j - i + 1
            lat = lat + (points[j][1] - lat) / n
            lon = lon + (points[j][2] - lon) / n
        if points[j][0] - points[i][0] >= min_ms:
            out.append({"s": points[i][0], "e": points[j][0], "lat": lat, "lon": lon})
            i = j + 1
        else:
            i += 1
    return out


def build():
    con = db()
    meta = dict(con.execute("SELECT k, v FROM meta"))
    tz = ZoneInfo(meta.get("tz") or "Asia/Almaty")
    rows = con.execute("SELECT pkg, label, s, e FROM sessions").fetchall()
    unl = [r[0] for r in con.execute("SELECT t FROM unlocks")]
    pts = [r for r in con.execute("SELECT t, lat, lon, acc FROM locations ORDER BY t") if r[3] < 0 or r[3] <= 200]
    con.close()

    labels, per_pkg = {}, defaultdict(list)
    for pkg, label, s, e in rows:
        labels[pkg] = label
        per_pkg[pkg].append((s, e))
    days = defaultdict(lambda: {"total": 0, "unlocks": 0, "hours": [0] * 24, "apps": defaultdict(float),
                                "first": None, "last": None, "km": 0, "stays": []})
    for pkg, iv in per_pkg.items():
        for s, e in union(iv):
            for d, h, sec in split_days(s, e, tz):
                days[d]["apps"][labels[pkg]] += sec
    for s, e in union([iv for lst in per_pkg.values() for iv in lst]):
        for d, h, sec in split_days(s, e, tz):
            days[d]["total"] += sec
            days[d]["hours"][h] += sec
        for t in (s, e):
            dt = datetime.fromtimestamp(t / 1000, tz)
            day, hm = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
            if days[day]["first"] is None or hm < days[day]["first"]:
                days[day]["first"] = hm
            if days[day]["last"] is None or hm > days[day]["last"]:
                days[day]["last"] = hm
    for t in unl:
        days[datetime.fromtimestamp(t / 1000, tz).strftime("%Y-%m-%d")]["unlocks"] += 1

    # места: остановки → места (в радиусе 200 м — одно место)
    st = stays([(t, la, lo) for t, la, lo, _ in pts])
    places = []
    for x in st:
        p = next((p for p in places if dist((p["lat"], p["lon"]), (x["lat"], x["lon"])) < 200), None)
        if not p:
            p = {"lat": x["lat"], "lon": x["lon"], "w": 0, "night": 0, "work": 0, "ms": 0, "days": set()}
            places.append(p)
        w = (x["e"] - x["s"]) or 1
        p["lat"] = (p["lat"] * p["w"] + x["lat"] * w) / (p["w"] + w)
        p["lon"] = (p["lon"] * p["w"] + x["lon"] * w) / (p["w"] + w)
        p["w"] += w
        x["place"] = p
        # для подписи «дом» / «работа»: сколько времени здесь ночью и в будни днём
        t = x["s"]
        while t < x["e"]:
            dt = datetime.fromtimestamp(t / 1000, tz)
            step = min(x["e"], t + 1800000) - t
            if dt.hour >= 23 or dt.hour < 6:
                p["night"] += step
            elif dt.weekday() < 5 and 9 <= dt.hour < 18:
                p["work"] += step
            t += step
    places.sort(key=lambda p: -p["w"])
    for n, p in enumerate(places):
        p["id"] = n
    names = {}
    if places:
        home = max(places, key=lambda p: p["night"])
        if home["night"] > 3 * 3600000:
            names[home["id"]] = "Дом (вероятно)"
        rest = [p for p in places if p["id"] not in names]
        if rest:
            work = max(rest, key=lambda p: p["work"])
            if work["work"] > 5 * 3600000:
                names[work["id"]] = "Работа (вероятно)"
    custom = cfg().get("place_names") or {}   # {"lat,lon": "название"} — свои названия мест
    for p in places:
        for k, v in custom.items():
            la, lo = map(float, k.split(","))
            if dist((la, lo), (p["lat"], p["lon"])) < 200:
                names[p["id"]] = v
        p["name"] = names.get(p["id"], f"Место {p['id'] + 1}")
    for x in st:
        for d, h, sec in split_days(x["s"], x["e"], tz):
            x["place"]["ms"] += sec * 1000
            x["place"]["days"].add(d)
        d0 = datetime.fromtimestamp(x["s"] / 1000, tz)
        d1 = datetime.fromtimestamp(x["e"] / 1000, tz)
        # остановка через полночь показывается в обоих днях
        day = d0.date()
        while day <= d1.date():
            ds = day.strftime("%Y-%m-%d")
            s = d0 if day == d0.date() else datetime.combine(day, datetime.min.time(), tz)
            e = d1 if day == d1.date() else datetime.combine(day, datetime.max.time(), tz)
            days[ds]["stays"].append({"p": x["place"]["id"], "s": s.strftime("%H:%M"), "e": e.strftime("%H:%M"),
                                      "min": round((e - s).total_seconds() / 60)})
            day += timedelta(days=1)

    # треки по месяцам (точки, прореженные до 30 м)
    months = defaultdict(lambda: defaultdict(list))
    prev = None
    for t, la, lo, _ in pts:
        dt = datetime.fromtimestamp(t / 1000, tz)
        d = dt.strftime("%Y-%m-%d")
        if prev and prev[0] == d:
            km = dist(prev[1:], (la, lo)) / 1000
            if 0.1 < km < 200:   # < 100 м — дрожание GPS на месте; > 200 км за 15 мин — сбой
                days[d]["km"] += km
        tr = months[d[:7]][d]
        if not tr or dist(tr[-1][1:], (la, lo)) > 30:
            tr.append([dt.hour * 60 + dt.minute, round(la, 5), round(lo, 5)])
        prev = (d, la, lo)

    out_days = {}
    for d, v in sorted(days.items()):
        out_days[d] = {"total": round(v["total"]), "unlocks": v["unlocks"], "hours": [round(x) for x in v["hours"]],
                       "apps": {k: round(s) for k, s in sorted(v["apps"].items(), key=lambda kv: -kv[1]) if s >= 30},
                       "first": v["first"], "last": v["last"], "km": round(v["km"], 1),
                       "stays": sorted(v["stays"], key=lambda x: x["s"])}
    summary = {"updated": datetime.now(tz).strftime("%Y-%m-%d %H:%M"), "tz": str(tz), "device": meta.get("device", ""),
               "last_ingest": meta.get("last_ingest"), "days": out_days,
               "months": sorted(months),
               "places": [{"id": p["id"], "name": p["name"], "lat": round(p["lat"], 5), "lon": round(p["lon"], 5),
                           "min": round(p["ms"] / 60000), "days": sorted(p["days"])} for p in places]}
    return summary, {m: dict(v) for m, v in months.items()}


# ── шифрование и публикация ──
def encrypt(obj, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(), None)
    return json.dumps({"v": 1, "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()})


def derive(c):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=base64.b64decode(c["salt"]),
                      iterations=c.get("iterations", 300000)).derive(c["password"].encode())


def publish():
    c = cfg()
    summary, months = build()
    key = derive(c)
    tmp = Path(tempfile.mkdtemp(prefix="phone-pages-"))
    try:
        shutil.copytree(SITE, tmp, dirs_exist_ok=True)
        (tmp / ".nojekyll").write_text("")
        (tmp / "data").mkdir(exist_ok=True)
        (tmp / "data" / "kdf.json").write_text(json.dumps({"salt": c["salt"], "iterations": c.get("iterations", 300000)}))
        (tmp / "data" / "summary.enc").write_text(encrypt(summary, key))
        for m, v in months.items():
            (tmp / "data" / f"track-{m}.enc").write_text(encrypt(v, key))
        token = subprocess.run(["gh", "auth", "token", "--user", c["gh_user"]], capture_output=True, text=True, check=True).stdout.strip()
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        git = lambda *a: subprocess.run(["git", "-c", "user.name=phone-stats", "-c", "user.email=phone-stats@localhost",
                                         "-c", f"http.extraHeader=Authorization: Basic {auth}", *a],
                                        cwd=tmp, capture_output=True, text=True, check=True, timeout=180)
        git("init", "-q", "-b", "gh-pages")
        git("add", "-A")
        git("commit", "-q", "-m", f"Статистика на {summary['updated']}")
        git("push", "-q", "-f", f"https://github.com/{c['repo']}.git", "gh-pages")
        info.update(last_publish=datetime.now().isoformat(timespec="seconds"), publish_error="", dirty=False)
        return {"ok": True, "days": len(summary["days"]), "places": len(summary["places"])}
    except subprocess.CalledProcessError as e:
        info["publish_error"] = (e.stderr or str(e))[-500:]
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def publisher():
    """Раз в час — если пришли новые данные."""
    last = 0
    while True:
        if info["dirty"] and time.time() - last > 3600:
            try:
                publish()
            except Exception:
                traceback.print_exc()
            last = time.time()
        time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            con = db()
            cnt = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("sessions", "unlocks", "locations")}
            con.close()
            return self._json(200, {**info, **cnt})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        if self.path == "/ingest":
            if self.headers.get("X-Token") != cfg()["token"]:
                return self._json(403, {"error": "bad token"})
            try:
                return self._json(200, ingest(json.loads(raw)))
            except Exception as e:
                traceback.print_exc()
                return self._json(400, {"error": str(e)[:200]})
        if self.path == "/publish" and self.client_address[0] == "127.0.0.1" and not self.headers.get("X-Forwarded-For"):
            try:
                return self._json(200, publish())
            except Exception as e:
                return self._json(500, {"error": str(e)[:300], "detail": info["publish_error"]})
        return self._json(404, {"error": "not found"})


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    srv = Server(("127.0.0.1", PORT), Handler)
    threading.Thread(target=publisher, daemon=True).start()
    print(f"Мой телефон: приём на http://127.0.0.1:{PORT}/ingest", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
