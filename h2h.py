"""Career head-to-heads from the Cricsheet index (data/h2h.sqlite, built by build_h2h.py).

Cricbuzz and Cricsheet name players differently ("Sanju Samson" vs "SV Samson"), so players are
matched on surname + first initial, preferring someone who has played for the same national team.
"""
import json
import os
import re
import sqlite3
import threading
import unicodedata

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "h2h.sqlite")
_lock = threading.Lock()
_conn = None
_people = None
_by_surname = None
_map_cache = {}


def available():
    return os.path.exists(DB)


def _db():
    global _conn, _people, _by_surname
    if _conn is None:
        _conn = sqlite3.connect(DB, check_same_thread=False)
        _people = {}
        _by_surname = {}
        for pid, name, teams, last, games in _conn.execute("SELECT id, name, teams, last, games FROM people"):
            p = {"id": pid, "name": name, "teams": json.loads(teams), "last": last, "games": games}
            _people[pid] = p
            _by_surname.setdefault(_norm(name.split()[-1]), []).append(p)
    return _conn


def _norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", s.lower())


def _first_initial(cs_name):
    toks = cs_name.split()
    if len(toks) > 1 and toks[0].isupper() and len(toks[0]) <= 4:
        return toks[0][0].lower()  # "SV Samson"
    return _norm(toks[0])[:1]  # "Abhishek Sharma"


def _first_name(cs_name):
    toks = cs_name.split()
    if len(toks) > 1 and not (toks[0].isupper() and len(toks[0]) <= 4):
        return _norm(toks[0])
    return None


def map_player(name, team):
    """Cricbuzz full name + national team name ("India") -> Cricsheet person id or None."""
    if not available() or not name:
        return None
    key = (name, team)
    if key in _map_cache:
        return _map_cache[key]
    with _lock:
        _db()
        toks = name.split()
        first = _norm(toks[0])
        cands = []
        # surname may be one or two tokens ("Kumar Reddy"); try the last token
        for p in _by_surname.get(_norm(toks[-1]), []):
            if _first_initial(p["name"]) != first[:1]:
                continue
            fn = _first_name(p["name"])
            score = 0
            if fn:
                if fn == first:
                    score += 6
                elif fn[:3] == first[:3]:
                    score += 3  # Nitish / Nithish
                else:
                    continue
            nat = sum(v for k, v in p["teams"].items() if k == f"T20I:{team}")
            score += 10 if nat else 0
            score += min(p["games"], 50) / 25
            score += 1 if p["last"] >= "2024" else 0
            cands.append((score, p["id"]))
        cands.sort(reverse=True)
        pid = cands[0][1] if cands and cands[0][0] >= 1 else None
        _map_cache[key] = pid
        return pid


def pair(bat_id, bowl_id):
    """Career record of a batter vs a bowler: {'T20I': {...}, 'IPL': {...}, 'all': {...}} or None."""
    if not bat_id or not bowl_id:
        return None
    with _lock:
        rows = _db().execute("SELECT comp, balls, runs, outs, dots, fours, sixes, last FROM h2h WHERE bat=? AND bowl=?", (bat_id, bowl_id)).fetchall()
    if not rows:
        return None
    out = {}
    tot = {"balls": 0, "runs": 0, "outs": 0, "dots": 0, "fours": 0, "sixes": 0, "last": ""}
    for comp, balls, runs, outs, dots, fours, sixes, last in rows:
        out[comp] = {"balls": balls, "runs": runs, "outs": outs, "dots": dots, "fours": fours, "sixes": sixes, "last": last}
        for k in ("balls", "runs", "outs", "dots", "fours", "sixes"):
            tot[k] += out[comp][k]
        tot["last"] = max(tot["last"], last)
    tot["sr"] = round(100 * tot["runs"] / tot["balls"], 1) if tot["balls"] else None
    tot["dotPct"] = round(100 * tot["dots"] / tot["balls"]) if tot["balls"] else None
    out["all"] = tot
    return out


def name_of(pid):
    with _lock:
        _db()
    p = _people.get(pid)
    return p["name"] if p else None
