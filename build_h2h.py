#!/usr/bin/env python3
"""Build the career head-to-head index from Cricsheet ball-by-ball data.

Reads data/cricsheet/zips/{t20s_json,ipl_json}.zip (men's games only) and writes
data/h2h.sqlite with:
    h2h(bat, bowl, comp, balls, runs, outs, dots, fours, sixes, last)   comp = T20I | IPL
    people(id, name, teams, last, games)

    python3 cricket-live/build_h2h.py
"""
import json
import os
import sqlite3
import zipfile
from collections import defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))
ZIPS = os.path.join(ROOT, "data", "cricsheet", "zips")
OUT = os.path.join(ROOT, "data", "h2h.sqlite")
BOWLER_KINDS = {"bowled", "caught", "caught and bowled", "lbw", "stumped", "hit wicket"}


def main():
    h2h = defaultdict(lambda: [0, 0, 0, 0, 0, 0, ""])  # balls runs outs dots fours sixes last
    people = {}
    games = 0
    for fname, comp in (("t20s_json.zip", "T20I"), ("ipl_json.zip", "IPL")):
        with zipfile.ZipFile(os.path.join(ZIPS, fname)) as z:
            for name in z.namelist():
                if not name.endswith(".json"):
                    continue
                try:
                    m = json.loads(z.read(name))
                except ValueError:
                    continue
                info = m.get("info", {})
                if info.get("gender") != "male":
                    continue
                if comp == "T20I" and info.get("team_type") != "international":
                    continue
                date = (info.get("dates") or [""])[-1]
                reg = (info.get("registry") or {}).get("people", {})
                games += 1
                for team, plist in (info.get("players") or {}).items():
                    for pn in plist:
                        pid = reg.get(pn)
                        if not pid:
                            continue
                        p = people.setdefault(pid, {"name": pn, "teams": {}, "last": "", "games": 0})
                        key = f"{comp}:{team}"
                        p["teams"][key] = p["teams"].get(key, 0) + 1
                        p["games"] += 1
                        if date > p["last"]:
                            p["last"], p["name"] = date, pn
                for inn in m.get("innings", []):
                    for ov in inn.get("overs", []):
                        for d in ov.get("deliveries", []):
                            bat, bowl = reg.get(d.get("batter")), reg.get(d.get("bowler"))
                            if not bat or not bowl:
                                continue
                            ex = d.get("extras") or {}
                            r = h2h[(bat, bowl, comp)]
                            if "wides" not in ex:
                                r[0] += 1
                            rb = (d.get("runs") or {}).get("batter", 0)
                            r[1] += rb
                            if rb == 0 and not ex:
                                r[3] += 1
                            if rb == 4 and not (d.get("runs") or {}).get("non_boundary"):
                                r[4] += 1
                            if rb == 6:
                                r[5] += 1
                            for w in d.get("wickets") or []:
                                if w.get("kind") in BOWLER_KINDS and reg.get(w.get("player_out")) == bat:
                                    r[2] += 1
                            if date > r[6]:
                                r[6] = date
    if os.path.exists(OUT):
        os.remove(OUT)
    db = sqlite3.connect(OUT)
    db.execute("CREATE TABLE h2h(bat TEXT, bowl TEXT, comp TEXT, balls INT, runs INT, outs INT, dots INT, fours INT, sixes INT, last TEXT, PRIMARY KEY(bat, bowl, comp))")
    db.execute("CREATE TABLE people(id TEXT PRIMARY KEY, name TEXT, teams TEXT, last TEXT, games INT)")
    db.executemany("INSERT INTO h2h VALUES (?,?,?,?,?,?,?,?,?,?)", [(k[0], k[1], k[2], *v) for k, v in h2h.items()])
    db.executemany("INSERT INTO people VALUES (?,?,?,?,?)", [(k, v["name"], json.dumps(v["teams"]), v["last"], v["games"]) for k, v in people.items()])
    db.execute("CREATE INDEX h2h_bowl ON h2h(bowl)")
    db.commit()
    last = max((v["last"] for v in people.values()), default="")
    print(f"{games} games, {len(people)} players, {len(h2h)} batter-bowler pairs, latest game {last} -> {OUT}")


if __name__ == "__main__":
    main()
