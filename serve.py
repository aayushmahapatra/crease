#!/usr/bin/env python3
"""CREASE - live cricket analytics server.

Proxies Cricbuzz match-center data, runs the analytics engine and serves the
dashboard.  stdlib only.

    python3 serve.py            -> http://localhost:8326
    /api/match?id=151602         live analytics for a match
    /api/match?id=151598&at=2:12.3   replay: state as of innings 2, over 12.3
    /api/live                    live/upcoming matches on Cricbuzz
"""
import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import analytics as A
import h2h as H2H

PORT = int(os.environ.get("PORT", 8326))
ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)
CB = "https://www.cricbuzz.com"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
DEFAULT_MATCH = int(os.environ.get("MATCH_ID", 151602))

# venue par first-innings totals for T20Is (rough, recent-era)
VENUE_PAR = {
    "chinnaswamy": 200, "wankhede": 195, "rajiv gandhi": 195, "eden": 185, "arun jaitley": 190, "ekana": 175,
    "narendra modi": 185, "chepauk": 170, "chidambaram": 170, "holkar": 205, "barsapara": 190, "greenfield": 180,
    "mohali": 190, "bindra": 190, "dharamsala": 185, "kotla": 190, "raipur": 185, "vizag": 185, "ys rajasekhara": 185,
}

_mem = {}
_lock = threading.Lock()


def http_get(url, ttl=10, disk=False):
    now = time.time()
    with _lock:
        hit = _mem.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    path = os.path.join(CACHE_DIR, re.sub(r"[^A-Za-z0-9]+", "_", url)[-180:])
    if disk and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            body = f.read()
    else:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip", "Referer": CB + "/"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                body = raw.decode("utf-8", "replace")
        except Exception as e:  # serve stale on failure
            if hit:
                return hit[1]
            raise RuntimeError(f"fetch failed {url}: {e}")
        if disk and body:
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
    with _lock:
        _mem[url] = (now, body)
    return body


def get_json(path, ttl=10, disk=False):
    body = http_get(CB + path, ttl=ttl, disk=disk)
    return json.loads(body) if body.strip() else {}


# ---------------------------------------------------------------- players

PLAYER_RE = re.compile(r'\{"id":(\d+),"name":"([^"]+)","fullName":"[^"]*","nickName":"[^"]*","captain":(true|false),"role":"([^"]*)","keeper":(true|false),"substitute":(true|false),"teamId":(\d+),"teamName":"([^"]*)","battingStyle":"([^"]*)","bowlingStyle":"([^"]*)"')
REGISTRY_PATH = os.path.join(CACHE_DIR, "players.json")
_registry = {}
if os.path.exists(REGISTRY_PATH):
    with open(REGISTRY_PATH) as f:
        _registry = {int(k): v for k, v in json.load(f).items()}


def squad(match_id, ttl=600, disk=False):
    """Players listed on the match squads page: {id: {...}} plus XI/bench membership."""
    try:
        html = http_get(f"{CB}/cricket-match-squads/{match_id}/x", ttl=ttl, disk=disk)
    except RuntimeError:
        return {}
    s = html.replace('\\"', '"')
    out = {}
    for m in PLAYER_RE.finditer(s):
        pid = int(m.group(1))
        seg = s[:m.start()]
        xi = seg.rfind('"playing XI"') > seg.rfind('"bench"')
        out[pid] = {"id": pid, "name": m.group(2), "captain": m.group(3) == "true", "role": m.group(4),
                    "keeper": m.group(5) == "true", "teamId": int(m.group(7)), "team": m.group(8),
                    "battingStyle": None if m.group(9) == "$undefined" else m.group(9),
                    "bowlingStyle": None if m.group(10) == "$undefined" else m.group(10), "xi": xi}
    if out:
        changed = False
        for pid, p in out.items():
            if _registry.get(pid, {}).get("bowlingStyle") != p["bowlingStyle"] or pid not in _registry:
                _registry[pid] = {k: p[k] for k in ("name", "team", "battingStyle", "bowlingStyle", "role")}
                changed = True
        if changed:
            with open(REGISTRY_PATH, "w") as f:
                json.dump(_registry, f)
    return out


def players_for(match_id, series_ids=()):
    sq = squad(match_id)
    for sid in series_ids:
        if not any(p.get("team") for p in _registry.values() if p) or len(_registry) < 30:
            squad(sid, ttl=10 ** 9, disk=True)
    reg = {pid: dict(p) for pid, p in _registry.items()}
    for pid, p in sq.items():
        reg[pid] = p
    return reg, sq


# ---------------------------------------------------------------- series

SERIES_CACHE = {}


def series_matches(series_id):
    html = http_get(f"{CB}/cricket-series/{series_id}/x/matches", ttl=3600)
    s = html.replace('\\"', '"')
    out, seen = [], set()
    for m in re.finditer(r'"matchId":(\d+),"seriesId":' + str(series_id) + r',[^{}]*?"matchDesc":"([^"]+)","matchFormat":"([^"]+)"[^{}]*?"startDate":"?(\d+)[^{}]*?"state":"([^"]+)"', s):
        mid = int(m.group(1))
        if mid in seen:
            continue
        seen.add(mid)
        out.append({"id": mid, "desc": m.group(2), "format": m.group(3), "start": int(m.group(4)), "state": m.group(5)})
    out.sort(key=lambda x: x["start"])
    return out


def commentary(match_id, inn, ttl=8, disk=False):
    d = get_json(f"/api/mcenter/{match_id}/full-commentary/{inn}", ttl=ttl, disk=disk)
    lst = []
    for c in d.get("commentary") or []:
        lst.extend(c.get("commentaryList") or [])
    return lst, d.get("matchDetails") or {}


def series_profile(match_id, series_id, fmt, before_ts):
    key = (series_id, fmt, match_id)
    if key in SERIES_CACHE and time.time() - SERIES_CACHE[key][0] < 1800:
        return SERIES_CACHE[key][1]
    try:
        ms = [m for m in series_matches(series_id) if m["format"] == fmt and m["id"] != match_id and m["start"] < before_ts]
    except Exception:
        ms = []
    reg = {pid: dict(p) for pid, p in _registry.items()}
    all_balls, games = [], []
    for m in ms:
        done = m["state"].lower() == "complete"
        squad(m["id"], ttl=10 ** 9, disk=done)
        reg = {pid: dict(p) for pid, p in _registry.items()}
        lists = {}
        for inn in (1, 2):
            try:
                lst, _ = commentary(m["id"], inn, ttl=3600, disk=done)
            except Exception:
                lst = []
            if lst:
                lists[inn] = lst
        balls, _ = A.build_balls(lists, reg)
        for b in balls:
            b["match"] = m["desc"]
        all_balls.extend(balls)
        games.append(m["desc"])
    bat = {b["id"]: b for b in A.batter_table(all_balls, fmt)}
    bowl = {b["id"]: b for b in A.bowler_table(all_balls, fmt, 20)}
    for b in bat.values():
        b.pop("wagon", None)
    res = {"games": games, "bat": bat, "bowl": bowl}
    SERIES_CACHE[key] = (time.time(), res)
    return res


# ---------------------------------------------------------------- match

WP_MEMO = {}


def par_for(venue, fmt):
    v = (venue or "").lower()
    base = 180
    for k, p in VENUE_PAR.items():
        if k in v:
            base = p
            break
    if fmt == "ODI":
        return round(base * 1.6)
    return base


def parse_at(at):
    if not at:
        return None
    m = re.match(r"(\d)[:/](\d+)(?:\.(\d))?", at)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)) + (int(m.group(3) or 0)) / 10


def build_match(match_id, at=None, par_override=None, dew=0):
    mini = get_json(f"/api/mcenter/{match_id}/miniscore", ttl=6)
    hdr = mini.get("matchHeader") or {}
    ms = mini.get("miniscore") or {}
    fmt = hdr.get("matchFormat") or "T20"
    max_overs = {"T20": 20, "ODI": 50, "T10": 10}.get(fmt, 20)
    state = hdr.get("state") or ""
    complete = bool(hdr.get("complete"))
    venue = hdr.get("venue") or {}
    series_id = hdr.get("seriesId")
    t1, t2 = hdr.get("team1") or {}, hdr.get("team2") or {}
    names = {t1.get("shortName"): t1.get("name"), t2.get("shortName"): t2.get("name")}

    inn_scores = ((ms.get("matchScoreDetails") or {}).get("inningsScoreList")) or []
    n_inns = max([s.get("inningsId", 0) for s in inn_scores] + [1 if state in ("In Progress", "Innings Break", "Complete", "Stumps") else 0])
    cutoff = parse_at(at)
    if cutoff:
        n_inns = min(n_inns, cutoff[0]) if n_inns else cutoff[0]

    lists = {}
    for inn in range(1, max(n_inns, 0) + 1):
        lst, _ = commentary(match_id, inn, ttl=8 if not complete else 600, disk=complete)
        lists[inn] = lst

    series_list = []
    try:
        series_list = [m["id"] for m in series_matches(series_id) if m["format"] == fmt] if series_id else []
    except Exception:
        pass
    reg, sq = players_for(match_id, series_list)
    balls, tnotes = A.build_balls(lists, reg)
    if cutoff:
        ci, co = cutoff
        balls = [b for b in balls if b["inn"] < ci or (b["inn"] == ci and b["ov"] <= co + 1e-6)]
        last_ts = balls[-1]["ts"] if balls else 0
        tnotes = [n for n in tnotes if (n["ts"] or 0) <= last_ts]

    par = par_override or par_for(venue.get("name"), fmt)
    sim = A.Sim(fmt, par, max_overs, dew=dew)

    innings = []
    for inn in sorted({b["inn"] for b in balls}):
        ib = [b for b in balls if b["inn"] == inn]
        bat_team = ib[0]["team"] if ib else None
        bowl_team = next((k for k in names if k and k != bat_team), None)
        innings.append({
            "inn": inn, "batTeam": bat_team, "bowlTeam": bowl_team,
            "batTeamName": names.get(bat_team, bat_team), "bowlTeamName": names.get(bowl_team, bowl_team),
            "summary": A.innings_summary(ib, fmt, max_overs),
            "bowlers": A.bowler_table(ib, fmt, max_overs),
            "batters": A.batter_table(ib, fmt),
            "matchups": A.matchups(ib)[:40],
        })

    cur = innings[-1] if innings else None
    target = None
    first = None
    if len(innings) >= 2:
        f = innings[0]["summary"]
        first = (f["runs"], f["legal"])
        target = f["runs"] + 1
        rt = hdr.get("revisedTarget") or {}
        if rt.get("revisedTarget") and not cutoff:
            target = int(rt["revisedTarget"])

    # who is at the crease
    crease = []
    if cur:
        if not cutoff and ms.get("inningsId") == cur["inn"]:
            for k in ("batsmanStriker", "batsmanNonStriker"):
                bid = (ms.get(k) or {}).get("batId")
                if bid:
                    crease.append(bid)
        if not crease:
            outs = {b["id"] for b in cur["batters"] if b["out"]}
            crease = [b["id"] for b in cur["batters"] if b["id"] not in outs][-2:]
            last = [b for b in balls if b["inn"] == cur["inn"]]
            if last and last[-1]["batId"] in crease:
                crease.remove(last[-1]["batId"])
                crease.insert(0, last[-1]["batId"])
    cur_bowler = None
    if cur:
        last = [b for b in balls if b["inn"] == cur["inn"]]
        if last:
            bid = last[-1]["bowlId"]
            if not cutoff and (ms.get("bowlerStriker") or {}).get("bowlId") and ms.get("inningsId") == cur["inn"]:
                bid = ms["bowlerStriker"]["bowlId"]
            cur_bowler = next((b for b in cur["bowlers"] if b["id"] == bid), None)

    # win probability
    wp = None
    timeline = []
    finished = False
    if cur:
        s = cur["summary"]
        if cur["inn"] == 1:
            finished = s["legal"] >= max_overs * 6 or s["wkts"] >= 10
            st = {"inn": 1, "runs": s["runs"], "wkts": s["wkts"], "legal": s["legal"]}
            wp = A.win_probability(st, sim, n=1500)
        else:
            finished = s["runs"] >= target or s["legal"] >= max_overs * 6 or s["wkts"] >= 10 or (complete and not cutoff)
            if finished:
                won_chasing = s["runs"] >= target
                res = hdr.get("result") or {}
                if complete and not cutoff and res.get("winningTeam"):
                    won_chasing = res["winningTeam"] == cur["batTeamName"]
                wp = {"pBatFirst": 0.0 if won_chasing else 1.0, "projected": s["runs"], "range": [s["runs"], s["runs"]]}
            else:
                st = {"inn": 2, "runs": s["runs"], "wkts": s["wkts"], "legal": s["legal"], "target": target,
                      "firstRuns": first[0], "firstLegal": first[1]}
                wp = A.win_probability(st, sim, n=2500)
        for ins in innings:
            key = (match_id, ins["inn"], par, ins["summary"]["legal"] // 6, target if ins["inn"] == 2 else None)
            ib = [b for b in balls if b["inn"] == ins["inn"]]
            if key not in WP_MEMO:
                WP_MEMO[key] = A.win_prob_timeline(ib, sim, target=target if ins["inn"] == 2 else None, first=first)
            timeline.extend(WP_MEMO[key])

    # series form
    series = None
    if series_id:
        try:
            series = series_profile(match_id, series_id, fmt, hdr.get("matchStartTimestamp") or time.time() * 1000)
        except Exception as e:
            series = {"error": str(e), "games": [], "bat": {}, "bowl": {}}

    squads = {}
    for pid, p in sq.items():
        squads.setdefault(p["team"], []).append(p)
    if not squads:  # before the toss: fall back to everyone seen in this series' squads
        teams = [t for t in names if t]
        for pid, p in reg.items():
            if p.get("team") in teams:
                squads.setdefault(p["team"], []).append({"id": pid, "name": p["name"], "role": p.get("role"), "team": p["team"],
                                                         "bowlingStyle": p.get("bowlingStyle"), "battingStyle": p.get("battingStyle"), "xi": True})

    # ---- career head-to-heads (Cricsheet)
    h2h_rows, h2h_ix = [], {}
    if H2H.available():
        teams = [t for t in names if t]
        for bt in teams:
            bw = next((t for t in teams if t != bt), None)
            bats = [p for p in squads.get(bt, []) if p.get("xi")]
            bowls = [p for p in squads.get(bw, []) if p.get("bowlingStyle") and p.get("xi")]
            for a in bats:
                ca = H2H.map_player(a["name"], names.get(bt))
                for b in bowls:
                    rec = H2H.pair(ca, H2H.map_player(b["name"], names.get(bw)))
                    if rec and rec["all"]["balls"] >= 6:
                        row = {"bat": a["name"], "bowl": b["name"], "batId": a["id"], "bowlId": b["id"], "batTeam": bt,
                               "btype": A.bowl_type(b.get("bowlingStyle")), **rec}
                        h2h_rows.append(row)
                        h2h_ix[(a["id"], b["id"])] = row

    # ---- captaincy, pressure, next over
    captaincy = {"next": [], "log": [], "nextOver": None}
    pressure = {}
    next_model = None
    if cur:
        cur_balls = [b for b in balls if b["inn"] == cur["inn"]]
        cands = [{"id": p["id"], "name": p["name"], "style": p.get("bowlingStyle"), "type": A.bowl_type(p.get("bowlingStyle")), "role": p.get("role")}
                 for p in sq.values() if p.get("team") == cur["bowlTeam"] and p.get("xi") and p.get("bowlingStyle")]
        ser_bowl = (series or {}).get("bowl") if series_id else None
        legal_now = cur["summary"]["legal"]
        over_done = legal_now % 6 == 0
        nxt = legal_now // 6 + 1
        if not finished and nxt <= max_overs:
            hands = [b["hand"] for b in cur["batters"] if b["id"] in crease and b["hand"]]
            prev = cur_balls if over_done else [b for b in cur_balls if b["over"] < nxt]
            target_over = nxt if over_done else nxt  # in-progress over: show the following one
            if not over_done:
                target_over = nxt + 1
                prev = cur_balls
            if target_over <= max_overs:
                captaincy["next"] = A.predict_next_bowler(prev, target_over, fmt, max_overs, cands, hands, ser_bowl,
                                                          h2h=[h2h_ix.get((c, b["id"])) for c in crease for b in cands], crease_ids=crease)[:5]
                captaincy["nextOver"] = target_over
            form = A.form_factor(cur["summary"]["runs"], legal_now, sim, cur["summary"]["wkts"])
            next_model = sim.over_expectation(legal_now if over_done else (nxt * 6), cur["summary"]["wkts"], form)
            next_model["over"] = nxt if over_done else nxt + 1
        key = ("cap", match_id, cur["inn"], legal_now // 6, par, bool(series))
        if key not in WP_MEMO:
            WP_MEMO[key] = A.captaincy_log(cur_balls, fmt, max_overs, cands, {}, ser_bowl, sim)
        captaincy["log"] = WP_MEMO[key]
        for ins in innings:
            ib = [b for b in balls if b["inn"] == ins["inn"]]
            pressure[ins["inn"]] = A.pressure_series(ib, max_overs, target=target if ins["inn"] == 2 else None, par=par)

    ctx = {"current": cur, "fmt": fmt, "maxOvers": max_overs, "target": target, "par": par, "parScale": sim.nominal,
           "firstSummary": innings[0]["summary"] if len(innings) >= 2 else None,
           "firstTeam": innings[0]["batTeam"] if innings else None, "wp": wp, "creaseIds": crease,
           "currentBowler": cur_bowler, "seriesBat": (series or {}).get("bat"), "h2h": h2h_ix}
    notes = A.insights(ctx) if cur and not (finished and cur["inn"] == 2) else (A.insights(ctx) if cur else [])

    feed = []
    for b in balls[-36:][::-1]:
        feed.append({k: b[k] for k in ("inn", "ov", "bat", "bowl", "total", "batRuns", "wicket", "four", "six", "wide", "noball",
                                       "length", "line", "shot", "zone", "vars", "kph", "btype", "falseShot", "text", "how")})

    status = hdr.get("status") or ms.get("status")
    if ms.get("status"):
        status = ms["status"]
    if cutoff:
        status = f"REPLAY at innings {cutoff[0]}, over {cutoff[1]}"

    return {
        "id": match_id, "updated": int(time.time()), "replay": bool(cutoff),
        "header": {"title": f"{t1.get('name', '?')} vs {t2.get('name', '?')}", "desc": hdr.get("matchDescription"),
                   "series": hdr.get("seriesName") or hdr.get("seriesDesc"), "seriesId": series_id, "format": fmt,
                   "state": state, "status": status, "complete": complete,
                   "venue": f"{venue.get('name', '')}, {venue.get('city', '')}", "start": hdr.get("matchStartTimestamp"),
                   "toss": hdr.get("tossResults") or {}, "teams": [t1.get("shortName"), t2.get("shortName")], "names": names,
                   "result": hdr.get("result") or {}},
        "par": par, "maxOvers": max_overs, "target": target, "innings": innings,
        "currentInn": cur["inn"] if cur else None, "crease": crease,
        "currentBowler": cur_bowler["id"] if cur_bowler else None,
        "mini": {"partnership": ms.get("partnerShip"), "recent": ms.get("recentOvsStats"), "lastWicket": ms.get("lastWicket"),
                 "crr": ms.get("currentRunRate"), "rrr": ms.get("requiredRunRate")} if not cutoff else {},
        "wp": wp, "wpTimeline": timeline, "insights": notes,
        "tactics": [n for n in tnotes][-40:][::-1], "feed": feed, "squads": squads,
        "series": {"games": series["games"], "bat": series["bat"], "bowl": series["bowl"]} if series else None,
        "h2h": {"available": H2H.available(), "rows": h2h_rows}, "captaincy": captaincy, "pressure": pressure, "nextOverModel": next_model, "dew": dew,
        "venue": venue_stats(series_id, venue.get("id"), fmt) if series_id and venue.get("id") else None,
        "career": career_for([p for ps in squads.values() for p in ps if p.get("xi")]),
        "analystEnabled": analyst_status(),
    }


# ---------------------------------------------------------------- venue

VENUE_CACHE = {}


def venue_stats(series_id, venue_id, fmt):
    key = (venue_id, fmt)
    if key in VENUE_CACHE:
        return VENUE_CACHE[key]
    try:
        html = http_get(f"{CB}/cricket-series/{series_id}/x/venues/{venue_id}/x", ttl=86400, disk=True)
    except RuntimeError:
        return None
    t = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    t = re.sub(r"<[^>]+>", " | ", t)
    t = re.sub(r"(\s*\|\s*)+", " | ", t)
    out = {"format": fmt}
    tag = {"T20": "T20", "ODI": "ODI", "Test": "TEST"}.get(fmt, "T20")
    m = re.search(r"STATS - " + tag + r" \|(.*?)(?:STATS - |\| Info \|)", t)
    if m:
        blk = m.group(1)

        def num(label):
            mm = re.search(re.escape(label) + r" \| (\d+)", blk)
            return int(mm.group(1)) if mm else None

        def rec(label):
            mm = re.search(re.escape(label) + r" \| (\d+) \| / \| (\d+) \| \( \| ([\d.]+) \| Ovs\) By \| (\w+) \| vs \| (\w+)", blk)
            return {"score": f"{mm.group(1)}/{mm.group(2)}", "overs": mm.group(3), "by": mm.group(4), "vs": mm.group(5)} if mm else None

        out.update({"matches": num("Total Matches"), "wonBatFirst": num("Matches won batting first"),
                    "wonBowlFirst": num("Matches won bowling first"), "avg1": num("Average 1st innings Score"),
                    "avg2": num("Average 2nd innings Score"), "highest": rec("Highest total recorded"),
                    "lowest": rec("Lowest total recorded"), "highestChased": rec("Highest score chased"),
                    "lowestDefended": rec("Lowest score defended")})
    m = re.search(r"How does the pitch play\? \| (.*?) \|", t)
    if m:
        out["pitch"] = m.group(1).strip()
    m = re.search(r"\| Ends \| (.*?) \|", t)
    if m:
        out["ends"] = m.group(1).strip()
    VENUE_CACHE[key] = out
    return out


# ---------------------------------------------------------------- career

CAREER = {}
CAREER_PATH = os.path.join(CACHE_DIR, "career.json")
if os.path.exists(CAREER_PATH):
    try:
        with open(CAREER_PATH) as f:
            CAREER = {int(k): v for k, v in json.load(f).items()}
    except Exception:
        CAREER = {}
_career_busy = set()


def _json_obj_after(s, key):
    i = s.find('"' + key + '":')
    if i < 0:
        return None
    j = s.find("{", i)
    depth = 0
    for k in range(j, min(len(s), j + 200000)):
        ch = s[k]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[j:k + 1])
                except Exception:
                    return None
    return None


def fetch_career(pid):
    try:
        html = http_get(f"{CB}/profiles/{pid}/x", ttl=86400)
    except RuntimeError:
        return
    s = html.replace('\\"', '"')
    res = {"t": time.time()}
    for kind in ("battingStats", "bowlingStats"):
        o = _json_obj_after(s, kind)
        if not o:
            continue
        hdr = o.get("headers", [])
        tab = {}
        for row in o.get("values", []):
            v = row.get("values", [])
            if not v:
                continue
            for col in ("T20", "IPL"):
                if col in hdr:
                    tab.setdefault(col, {})[v[0]] = v[hdr.index(col)]
        res[kind] = tab
    for kind in ("recentBatting", "recentBowling"):
        o = _json_obj_after(s, kind)
        if o:
            res[kind] = [r.get("values", [])[1:] for r in o.get("rows", [])][:6]
    CAREER[pid] = res


def _career_worker(ids):
    for pid in ids:
        if pid in CAREER and time.time() - CAREER[pid].get("t", 0) < 86400:
            continue
        fetch_career(pid)
    with open(CAREER_PATH, "w") as f:
        json.dump(CAREER, f)
    for pid in ids:
        _career_busy.discard(pid)


def career_for(players):
    ids = [p["id"] for p in players if p.get("id")]
    todo = [i for i in ids if (i not in CAREER or time.time() - CAREER[i].get("t", 0) > 86400) and i not in _career_busy]
    if todo:
        _career_busy.update(todo)
        threading.Thread(target=_career_worker, args=(todo,), daemon=True).start()
    return {i: CAREER[i] for i in ids if i in CAREER}


# ---------------------------------------------------------------- AI analyst (Claude)

ANALYST_MODEL = os.environ.get("CREASE_MODEL", "claude-opus-5-5")
ANALYST_CACHE = {}
ANALYST_SYSTEM = (
    "You are a sharp T20 cricket analyst on a live second-screen dashboard, writing for a fan who has watched "
    "cricket for decades. You get a JSON snapshot of a match with computed analytics: win probability, phase splits, "
    "bowler lengths, batter splits vs pace and spin, a pressure index, the next-bowler model and rule-based notes. "
    "Interpret it: what each side is trying to do, what is working, what should change, and what to watch next over. "
    "Be concrete. Use names and numbers from the data, and never invent stats that aren't in it. Length, line and "
    "zone tags are read from commentary text, so treat them as indicative. Write 4-6 short punchy bullet points, "
    "with no preamble and no headings. When the user asks a question, answer it directly in the same style."
)


def analyst_status():
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return {"ok": False, "why": "pip install anthropic"}
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_PROFILE")
            or os.path.isdir(os.path.expanduser("~/.config/anthropic"))):
        return {"ok": False, "why": "set ANTHROPIC_API_KEY before starting serve.py"}
    return {"ok": True, "model": ANALYST_MODEL}


def analyst_snapshot(d):
    cur = next((i for i in d["innings"] if i["inn"] == d["currentInn"]), None)
    if not cur:
        return {}
    slim_b = lambda b: {"name": b["name"], "type": b["type"], "overs": b["overs"], "runs": b["all"]["runs"], "wkts": b["all"]["wkts"],
                        "rpo": b["all"]["rpo"], "dotPct": b["all"]["dotPct"], "oversLeft": round(b["quotaLeft"] / 6, 1),
                        "byLength": {k: [v["balls"], v["runs"], v["wkts"]] for k, v in b["byLength"].items()},
                        "variations": b["vars"], "vsLHB_RHB_rpo": [b["vsHand"].get("LHB", {}).get("rpo"), b["vsHand"].get("RHB", {}).get("rpo")]}
    slim_bat = lambda b: {"name": b["name"], "hand": b["hand"], "runs": b["all"]["runs"], "balls": b["all"]["balls"],
                          "vsPace": [b["vsPace"]["runs"], b["vsPace"]["balls"]], "vsSpin": [b["vsSpin"]["runs"], b["vsSpin"]["balls"]],
                          "falseShotPct": b["all"]["falsePct"], "offRuns": b["offRuns"], "legRuns": b["legRuns"],
                          "byLength": {k: [v["balls"], v["runs"]] for k, v in b["byLength"].items()},
                          "out": b["out"], "atCrease": b["id"] in d["crease"]}
    pr = d["pressure"].get(cur["inn"]) or d["pressure"].get(str(cur["inn"])) or []
    return {
        "match": d["header"]["title"] + " - " + (d["header"]["desc"] or ""), "venue": d["header"]["venue"], "status": d["header"]["status"],
        "par": d["par"], "dew": d["dew"],
        "innings": [{"batting": i["batTeam"], "score": f"{i['summary']['runs']}/{i['summary']['wkts']}", "overs": i["summary"]["overs"],
                     "phases": [{k: p[k] for k in ("name", "runs", "wkts", "rpo", "dotPct", "bndPct")} for p in i["summary"]["phases"]],
                     "lastOvers": [{"over": o["over"], "runs": o["runs"], "wkts": o["wkts"], "bowler": o["bowler"], "balls": o["balls"]} for o in i["summary"]["overList"][-4:]]}
                    for i in d["innings"]],
        "target": d["target"], "winProb_battingFirst": d["wp"] and round(d["wp"]["pBatFirst"], 2),
        "projected": d["wp"] and d["wp"]["projected"],
        "pressureNow": pr[-1] if pr else None,
        "batters": [slim_bat(b) for b in cur["batters"]], "bowlers": [slim_b(b) for b in cur["bowlers"]],
        "nextBowlerModel": [{"name": n["name"], "p": n["p"], "why": n["reasons"]} for n in d["captaincy"]["next"][:3]],
        "captaincyLast5": d["captaincy"]["log"][-5:], "ruleNotes": [n["title"] + ": " + n["body"] for n in d["insights"][:8]],
        "recentTactics": [t["text"] for t in d["tactics"][:6]],
    }


def run_analyst(d, question=None):
    st = analyst_status()
    if not st["ok"]:
        return {"error": st["why"]}
    import anthropic
    cur = next((i for i in d["innings"] if i["inn"] == d["currentInn"]), None)
    key = (d["id"], d["currentInn"], cur["summary"]["legal"] // 6 if cur else -1, d.get("replay"), question or "")
    if key in ANALYST_CACHE:
        return ANALYST_CACHE[key]
    snap = analyst_snapshot(d)
    ask = question.strip() if question else "Give your read on the match right now and what to watch in the next over."
    client = anthropic.Anthropic()
    try:
        resp = client.beta.messages.create(
            model=ANALYST_MODEL,
            max_tokens=4000,
            system=ANALYST_SYSTEM,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": "Match snapshot (JSON):\n" + json.dumps(snap, separators=(",", ":")) + "\n\n" + ask}],
        )
    except anthropic.AuthenticationError:
        return {"error": "API key rejected"}
    except anthropic.RateLimitError:
        return {"error": "rate limited - try again in a minute"}
    except anthropic.APIStatusError as e:
        return {"error": f"API error {e.status_code}: {e.message}"}
    except anthropic.APIConnectionError:
        return {"error": "couldn't reach the Claude API"}
    if resp.stop_reason == "refusal":
        return {"error": "the model declined this request"}
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    out = {"text": text, "model": resp.model, "over": cur["summary"]["overs"] if cur else None}
    ANALYST_CACHE[key] = out
    return out


BUILD_CACHE = {}


def cached_build(mid, at, par, dew):
    key = (mid, at, par, dew)
    hit = BUILD_CACHE.get(key)
    if hit and time.time() - hit[0] < (3600 if at else 6):
        return hit[1]
    d = build_match(mid, at, par, dew)
    BUILD_CACHE[key] = (time.time(), d)
    return d


def lan_ip():
    import socket
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("10.255.255.255", 1))
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except Exception:
        return None


def live_list():
    html = http_get(f"{CB}/cricket-match/live-scores", ttl=60)
    out, seen = [], set()
    for m in re.finditer(r'live-cricket-scores/(\d+)/([a-z0-9-]+)', html):
        mid = int(m.group(1))
        if mid in seen:
            continue
        seen.add(mid)
        out.append({"id": mid, "slug": m.group(2), "title": m.group(2).replace("-", " ")})
    return out


# ---------------------------------------------------------------- http

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        if "gzip" in (self.headers.get("Accept-Encoding") or "") and len(data) > 2000:
            data = gzip.compress(data)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(ROOT, "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if u.path in ("/api/match", "/api/analyst"):
                mid = int(re.sub(r"\D", "", q.get("id", "")) or DEFAULT_MATCH)
                par = int(q["par"]) if q.get("par", "").isdigit() else None
                dew = int(q["dew"]) if q.get("dew", "") in ("0", "1", "2") else 0
                d = cached_build(mid, q.get("at") or None, par, dew)
                if u.path == "/api/analyst":
                    return self.send(200, json.dumps(run_analyst(d, q.get("q"))))
                return self.send(200, json.dumps(d))
            if u.path == "/api/live":
                return self.send(200, json.dumps({"default": DEFAULT_MATCH, "matches": live_list()}))
            return self.send(404, '{"error":"not found"}')
        except Exception as e:
            import traceback
            traceback.print_exc()
            return self.send(500, json.dumps({"error": str(e)}))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "dump":
        print(json.dumps(build_match(int(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else None), indent=1)[:6000])
        sys.exit()
    host = os.environ.get("HOST", "0.0.0.0")
    print(f"CREASE on http://localhost:{PORT}  (default match {DEFAULT_MATCH})", flush=True)
    if host == "0.0.0.0" and lan_ip():
        print(f"  on your phone (same Wi-Fi): http://{lan_ip()}:{PORT}", flush=True)
    st = analyst_status()
    print("  AI analyst: " + (f"on ({st['model']})" if st["ok"] else f"off - {st['why']}"), flush=True)
    ThreadingHTTPServer((host, PORT), H).serve_forever()
