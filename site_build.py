#!/usr/bin/env python3
"""
site_build.py - rakentaa selattavan hintasivun (staattinen HTML + JSON) kannasta.

  python site_build.py --out _site            # Turso, jos TURSO_*-muuttujat on asetettu
  python site_build.py --db flights.db --out _site
  python -m http.server -d _site 8000          # katselu paikallisesti: http://localhost:8000

Rakennus tiivistää jokaisen keruukerran halvimmat hinnat tauluihin fare_min ja dest_min,
joten joka yö luetaan kannasta vain uusin keruu ja tiivistetty historia, ei koko fares-taulua.
Sivu itse on web/index.html; data kirjoitetaan kansioon <out>/data/.
"""
import argparse
import bisect
import datetime as dt
import json
import math
import os
import shutil
import sys
from collections import defaultdict

from flightwatch import init_db, load_config

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_RUNS = 110  # montako viimeisintä keruuta näytetään lähtöpäiväkohtaisessa historiassa
#                    (lähtöpäivää seurataan enintään ~106 päivää, joten koko seuranta mahtuu)
ANALYSIS_DAYS = 365  # analyysit lasketaan näin monen päivän keruista
WAIT_HORIZON = 14    # "ostaa vai odottaa": tarkastellaan seuraavia näin monta päivää
WAIT_DROP = 0.05     # ... ja lasketaan, laskiko hinta vähintään näin paljon (5 %)
LEAD_WINDOW = 10     # "onko hinta hyvä": verrataan hintoihin, joissa lähtöön oli ±10 pv yhtä paljon
# Seuranta päättyy 15 pv ennen lähtöä, joten 14 pv odotusta voi arvioida vasta 29 pv:stä alkaen
LEAD_BUCKETS = [(29, 44), (45, 59), (60, 89), (90, 365)]
MIN_PCT_N = 30       # vertailuhintoja vähintään näin monta, jotta prosenttipiste näytetään


def trip_key(n):
    return "ow" if n is None else str(int(n))


def ret_date(out, n):
    return None if n is None else (dt.date.fromisoformat(out) + dt.timedelta(days=int(n))).isoformat()


def gf_tfs(o, d, out, ret):
    """Google Flightsin täsmähaun tfs-parametri (sama haku kuin keruussa). Sivu tekee siitä linkin
    https://www.google.com/travel/flights?tfs=...&hl=fi&curr=EUR. None, jos kirjastoa ei ole."""
    try:
        from fast_flights import FlightQuery, Passengers, create_query
    except ImportError:
        return None
    flights = [FlightQuery(date=out, from_airport=o, to_airport=d)]
    if ret:
        flights.append(FlightQuery(date=ret, from_airport=d, to_airport=o))
    q = create_query(flights=flights, trip="round-trip" if ret else "one-way", seat="economy",
                     passengers=Passengers(adults=1), language="fi", currency="EUR")
    return q.params()["tfs"]


DUR_FILTER = "(duration_min IS NULL OR duration_min <= ?)"


def aggregate(conn, max_min):
    """Täyttää fare_min/dest_min uusille keruille. Uusin keruu lasketaan aina uudelleen,
    koska se on voinut olla kesken edellisellä rakennuskerralla. Jos kestoraja (max_min,
    minuutteina) on muuttunut, kaikki keruut lasketaan uudelleen."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'agg_max_duration_min'").fetchone()
    if (row[0] if row else None) != str(max_min):
        conn.execute("UPDATE runs SET aggregated = 0")
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('agg_max_duration_min', ?)",
                     (str(max_min),))
        conn.commit()
    if conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0:
        # Kerran: keruut, jotka tehtiin ennen runs-taulua
        conn.execute("INSERT OR IGNORE INTO runs(collected_at) SELECT DISTINCT collected_at FROM fares")
        conn.commit()
    latest = conn.execute("SELECT MAX(collected_at) FROM runs").fetchone()[0]
    if not latest:
        return None
    todo = [r[0] for r in conn.execute(
        "SELECT collected_at FROM runs WHERE aggregated = 0 OR collected_at = ? ORDER BY collected_at",
        (latest,))]
    for run in todo:
        conn.execute("DELETE FROM fare_min WHERE collected_at = ?", (run,))
        conn.execute("DELETE FROM dest_min WHERE collected_at = ?", (run,))
        # SQLite: MIN()-koosteessa muut sarakkeet tulevat halvimmalta riviltä
        conn.execute(
            "INSERT INTO fare_min(collected_at,origin,destination,outbound_date,return_date,"
            "trip_len,price,airlines,stops) "
            "SELECT collected_at, origin, destination, outbound_date, return_date, "
            "CAST(ROUND(julianday(return_date) - julianday(outbound_date)) AS INTEGER), "
            "MIN(price), airlines, stops FROM fares WHERE collected_at = ? AND " + DUR_FILTER +
            " GROUP BY origin, destination, outbound_date, return_date",
            (run, max_min))
        conn.execute(
            "INSERT INTO dest_min(collected_at,origin,destination,trip_len,price,outbound_date,airlines) "
            "SELECT collected_at, origin, destination, trip_len, MIN(price), outbound_date, airlines "
            "FROM fare_min WHERE collected_at = ? GROUP BY origin, destination, trip_len",
            (run,))
        conn.execute("UPDATE runs SET aggregated = 1 WHERE collected_at = ?", (run,))
        conn.commit()
        print(f"Tiivistetty keruu {run}")
    return latest


FULL_RUN_SHARE = 0.15  # keruu on täysi, jos siinä on vähintään 15 % lähiaikojen suurimmasta (rotaatiopäivä on ~1/3 kohteista)
#                        (kohteet kerätään vuorotellen kolmessa osassa, joten yksi päivä on ~1/3)
FULL_RUN_WINDOW = 7   # verrataan näin moneen viimeisimpään keruuseen (sen omaan mukaan lukien)


def full_runs(conn):
    """Keruut aikajärjestyksessä ilman vajaita (koekeruut, pahasti kesken jääneet), jotta
    ne eivät korvaa etusivun hintoja eivätkä näy hintakehityksessä hyppyinä. Vertailu tehdään
    lähiaikojen keruisiin, joten kohteiden lisääminen ei hylkää vanhoja keruita."""
    counts = conn.execute(
        "SELECT r.collected_at, COUNT(f.collected_at) FROM runs r "
        "LEFT JOIN fare_min f ON f.collected_at = r.collected_at "
        "GROUP BY r.collected_at ORDER BY r.collected_at").fetchall()
    full = []
    for i, (run, n) in enumerate(counts):
        window = [c for _, c in counts[max(0, i - FULL_RUN_WINDOW + 1):i + 1]]
        if n and n >= FULL_RUN_SHARE * max(window):
            full.append(run)
        else:
            print(f"Vajaa keruu ohitetaan: {run} ({n} hakua, lähiaikojen suurin {max(window)})")
    return full


def lead_bucket(lead):
    for lo, hi in LEAD_BUCKETS:
        if lo <= lead <= hi:
            return lo
    return None


class Acc:
    """Kerää yhden reitin (tai kaikkien reittien yhteiset) analyysit yhdelle matkan pituudelle."""

    def __init__(self):
        self.ch_sum = defaultdict(float)  # päivittäinen hinnan muutos (log) per päivää ennen lähtöä
        self.ch_n = defaultdict(int)
        self.wait = defaultdict(lambda: [0, 0, 0.0])  # bucket -> [havaintoja, laskuja, muutos-summa]

    def add_series(self, seq, latest_day):
        """seq: yhden lähtöpäivän havainnot aikajärjestyksessä [(keruupäivä, pv ennen lähtöä, hinta)].
        Hintakäyrä lasketaan saman lähtöpäivän peräkkäisten havaintojen muutoksista, joten
        kalliit ja halvat lähtöpäivät eivät vinouta sitä."""
        for (_, l1, p1), (_, l2, p2) in zip(seq, seq[1:]):
            gap = l1 - l2
            if 0 < gap <= 7 and p1 > 0 and p2 > 0:
                daily = (math.log(p2) - math.log(p1)) / gap
                for lead in range(l2, l1):
                    self.ch_sum[lead] += daily
                    self.ch_n[lead] += 1
        for k, (rd, lead, p) in enumerate(seq):
            # Vain havainnot, joiden jälkeen koko horisontti on ehditty seurata (muuten tulos vinoutuu)
            if (latest_day - rd).days < WAIT_HORIZON or lead - WAIT_HORIZON < seq[-1][1]:
                continue
            fut = []
            for rd2, _, q in seq[k + 1:]:
                if (rd2 - rd).days > WAIT_HORIZON:
                    break
                fut.append(q)
            b = lead_bucket(lead)
            if not fut or b is None:
                continue
            w = self.wait[b]
            w[0] += 1
            w[1] += min(fut) <= p * (1 - WAIT_DROP)
            w[2] += fut[-1] / p - 1

    def result(self):
        curve = []
        if self.ch_n:
            idx = 0.0
            curve.append([max(self.ch_n) + 1, 0.0])
            for lead in range(max(self.ch_n), min(self.ch_n) - 1, -1):
                if self.ch_n.get(lead, 0) >= 5:
                    idx += self.ch_sum[lead] / self.ch_n[lead]
                curve.append([lead, round(100 * (math.exp(idx) - 1), 1)])
        wait = [{"from": lo, "to": hi, "n": self.wait[lo][0],
                 "drop": round(self.wait[lo][1] / self.wait[lo][0], 3),
                 "chg": round(self.wait[lo][2] / self.wait[lo][0], 3)}
                for lo, hi in LEAD_BUCKETS if self.wait[lo][0]]
        return {"curve": curve, "curve_n": sum(self.ch_n.values()), "wait": wait,
                "horizon": WAIT_HORIZON, "drop": WAIT_DROP}


def analyze_route(obs, latest, latest_day, acc_all):
    """obs[trip][lähtöpäivä] = [(keruu, hinta)] aikajärjestyksessä (vain täydet keruut).
    Palauttaa reitin analyysit ja arviot uusimman keruun hinnoista."""
    res = {}
    for trip, dates in obs.items():
        acc = Acc()
        by_lead = defaultdict(list)  # pv ennen lähtöä -> hinnat (vertailua varten)
        for out_date, pts in dates.items():
            od = dt.date.fromisoformat(out_date)
            seq = []
            for run, p in pts:
                rd = dt.date.fromisoformat(run[:10])
                seq.append((rd, (od - rd).days, p))
            acc.add_series(seq, latest_day)
            acc_all.setdefault(trip, Acc()).add_series(seq, latest_day)
            for _, lead, p in seq:
                by_lead[lead].append(p)
        for v in by_lead.values():
            v.sort()
        now = {}
        for out_date, pts in dates.items():
            if pts[-1][0] != latest:
                continue
            price = pts[-1][1]
            lead = (dt.date.fromisoformat(out_date) - latest_day).days
            below = total = 0
            for lv in range(lead - LEAD_WINDOW, lead + LEAD_WINDOW + 1):
                v = by_lead.get(lv)
                if v:
                    below += bisect.bisect_left(v, price)
                    total += len(v)
            prior = [p for _, p in pts[:-1]]
            now[out_date] = {
                "pct": round(below / total, 3) if total >= MIN_PCT_N else None,
                "n": total,
                "low": bool(len(prior) >= 5 and price < min(prior)),  # alin tälle lähtöpäivälle
                "prev": prior[-1] if prior else None,
                "min": min(prior) if prior else None,
                "obs": len(pts),
            }
        res[trip] = dict(acc.result(), now=now)
    return res


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def build(conn, out, max_min, active=None):
    """active: sallitut reitit {"HEL-BKK", ...} (configin nykyiset kohteet); None = kaikki."""
    latest = aggregate(conn, max_min)
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "data"))
    shutil.copy(os.path.join(HERE, "web", "index.html"), os.path.join(out, "index.html"))
    with open(os.path.join(out, ".nojekyll"), "w"):
        pass

    if not latest:
        write_json(os.path.join(out, "data", "overview.json"),
                   {"built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    "latest": None, "routes": {}})
        print("Ei dataa vielä - tyhjä sivu rakennettu.")
        return

    runs = full_runs(conn)
    latest = runs[-1] if runs else latest
    full = set(runs)
    hist_from = runs[-HISTORY_RUNS] if len(runs) >= HISTORY_RUNS else runs[0]

    # Yleiskuva: halvin per kohde ja matkan pituus jokaisesta keruusta (pieni taulu)
    routes = {}
    route_latest = {}  # reitin uusin keruu (kohteet kerätään vuorotellen, eivät kaikki samana päivänä)
    for run, o, d, n, price, out_date, airlines in conn.execute(
            "SELECT collected_at, origin, destination, trip_len, price, outbound_date, airlines "
            "FROM dest_min ORDER BY collected_at"):
        if active is not None and f"{o}-{d}" not in active:
            continue  # kohde poistettu seurannasta (data säilyy kannassa)
        if run not in full:
            continue
        r = routes.setdefault(f"{o}-{d}", {"trend": {}, "now": {}})
        k = trip_key(n)
        r["trend"].setdefault(k, []).append([run, price])
        # Rivit tulevat aikajärjestyksessä: viimeinen jää voimaan reitin uusimpana hintana
        route_latest[f"{o}-{d}"] = run
        ret = ret_date(out_date, n)
        r["now"][k] = {"price": price, "out": out_date, "ret": ret, "airlines": airlines,
                       "run": run, "tfs": gf_tfs(o, d, out_date, ret)}

    latest_day = dt.date.fromisoformat(latest[:10])
    since = (latest_day - dt.timedelta(days=ANALYSIS_DAYS)).isoformat()
    hist_idx = {r: i for i, r in enumerate(runs[runs.index(hist_from):])}
    acc_all = {}
    deals = []
    for route in sorted(routes):
        o, d = route.split("-", 1)
        route_run = route_latest.get(route, latest)
        # Reitin uusimman keruun kaikki tallennetut vaihtoehdot
        rows = [list(r) for r in conn.execute(
            "SELECT outbound_date, return_date, price, airlines, stops, duration_min, flight_numbers "
            "FROM fares WHERE collected_at = ? AND origin = ? AND destination = ? AND " + DUR_FILTER +
            " "
            "ORDER BY outbound_date, return_date, price",
            (route_run, o, d, max_min))]
        links = {}
        for row in rows:
            key = f"{row[0]}|{row[1] or ''}"
            if key not in links:
                links[key] = gf_tfs(o, d, row[0], row[1])
        write_json(os.path.join(out, "data", "latest", f"{route}.json"),
                   {"run": route_run, "rows": rows, "links": links})
        # Halvin hinta per lähtöpäivä kaikista täysistä keruista: historia ja analyysit
        obs = {}
        for run, out_date, n, price in conn.execute(
                "SELECT collected_at, outbound_date, trip_len, price FROM fare_min "
                "WHERE origin = ? AND destination = ? AND collected_at >= ? ORDER BY collected_at",
                (o, d, min(since, hist_from))):
            if run in full:
                obs.setdefault(trip_key(n), {}).setdefault(out_date, []).append((run, price))
        # Historia tiiviisti: keruut listana, pisteet [keruun indeksi, hinta]
        hist = {"runs": list(hist_idx), "t": {
            t: {od: [[hist_idx[r], p] for r, p in pts if r in hist_idx] for od, pts in dates.items()}
            for t, dates in obs.items()}}
        write_json(os.path.join(out, "data", "hist", f"{route}.json"), hist)
        an = analyze_route(obs, route_run, latest_day, acc_all)
        write_json(os.path.join(out, "data", "analysis", f"{route}.json"), an)
        # Parhaat löydöt: halvimmat suhteessa reitin tavalliseen hintaan samalla etukäteisajalla
        cheapest = {}
        for row in rows:  # rivit on järjestetty hinnan mukaan lähtö- ja paluupäivän sisällä
            cheapest.setdefault((row[0], row[1]), row)
        for (out_date, ret), row in cheapest.items():
            n = (dt.date.fromisoformat(ret) - dt.date.fromisoformat(out_date)).days if ret else None
            t = trip_key(n)
            a = an.get(t, {}).get("now", {}).get(out_date)
            if a and a["pct"] is not None and a["pct"] <= 0.1:
                deals.append({"route": route, "trip": t, "out": out_date, "ret": ret, "price": row[2],
                              "airlines": row[3], "stops": row[4], "pct": a["pct"], "low": a["low"],
                              "prev": a["prev"], "tfs": links.get(f"{out_date}|{ret or ''}")})
    write_json(os.path.join(out, "data", "analysis", "_all.json"),
               {t: a.result() for t, a in acc_all.items()})
    # Enintään 2 löytöä per kohde, ettei yksi kohde täytä listaa
    deals.sort(key=lambda x: (x["pct"], x["price"]))
    per_route = defaultdict(int)
    top = []
    for x in deals:
        if per_route[x["route"]] < 2:
            per_route[x["route"]] += 1
            top.append(x)

    write_json(os.path.join(out, "data", "overview.json"), {
        "built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "latest": latest,
        "n_runs": len(runs),
        "searches_ok": conn.execute("SELECT COUNT(*) FROM fare_min WHERE collected_at = ?", (latest,)).fetchone()[0],
        "searches_failed": conn.execute("SELECT COUNT(*) FROM errors WHERE collected_at = ?", (latest,)).fetchone()[0],
        "max_hours": round(max_min / 60) if max_min < 10 ** 8 else None,
        "routes": routes,
        "deals": top[:12],
    })
    print(f"Sivu rakennettu: {out} ({len(routes)} reittiä, {len(runs)} keruuta, uusin {latest})")


def main():
    ap = argparse.ArgumentParser(description="Rakenna hintasivu.")
    ap.add_argument("--db", default="flights.db")
    ap.add_argument("--out", default="_site")
    ap.add_argument("--config", default="config.json")
    args = ap.parse_args()
    try:
        conn = init_db(args.db)
    except RuntimeError as e:
        sys.exit(f"Kantaan ei saatu yhteyttä: {e}")
    cfg = load_config(args.config)
    hours = cfg.get("max_duration_hours") or 0
    active = {f"{o}-{d}" for o in cfg["origins"] for d in cfg["destinations"] if o != d}
    # 0 = ei rajaa: käytetään niin suurta rajaa, ettei mikään lento ylitä sitä
    build(conn, args.out, int(float(hours) * 60) if hours else 10 ** 9, active)


if __name__ == "__main__":
    main()
