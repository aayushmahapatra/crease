"""CREASE analytics engine.

Turns Cricbuzz ball-by-ball commentary into match analytics:
per-ball parsing (outcome, length, line, shot zone, variations), bowler /
batter / matchup aggregates, phase splits, a Monte Carlo win-probability
model and a rule-based "analyst notes" generator.

Everything here is pure (no network) so it can be replayed on cached data.
"""
import math
import random
import re
from collections import defaultdict

# --------------------------------------------------------------------------
# Text parsing
# --------------------------------------------------------------------------

def resolve_text(c):
    t = c.get("commText", "") or ""
    vals = (c.get("commentaryFormats") or {}).get("bold", {})
    for fid, v in zip(vals.get("formatId", []), vals.get("formatValue", [])):
        t = t.replace(fid, v)
    return t.replace("\\n", "\n")


OUTCOME_RE = re.compile(r"^(.+?) to (.+?), (.+?)(?:,|!|\.|$)", re.S)

LENGTH_RULES = [
    ("Yorker", r"\byorker|\bblock-?hole|\bin the blockhole|\bat the toes|\btoe-crusher"),
    ("Full toss", r"full[- ]toss|\bbeamer"),
    ("Short", r"\bbouncer|\bbumper|short[- ]pitched|\bshort ball|\bshort one|\bdug in|\bbanged in|\bshort(?! (?:fine|third|leg|cover|mid|extra|point|square|of a length|boundary|run))(?:,| and| on| outside| down| into| at| wide|\b)"),
    ("Back of length", r"back of (?:a )?length|back-of-(?:a-)?length|short of (?:a|good) length|\bhard length|\bheavy length"),
    ("Good length", r"good length|\bon a length|\bon length|\blength ball|\bgood-length|\bfuller length|\btesting length"),
    ("Full", r"\bfull(?:er)?\b(?! (?:stretch|face|flow|blooded|marks|house|of))|\boverpitched|half[- ]volley|\bpitched up|\btossed up|\bflighted|\bdriving length"),
]
LENGTH_RE = [(n, re.compile(p, re.I)) for n, p in LENGTH_RULES]
LENGTH_ORDER = ["Yorker", "Full", "Good length", "Back of length", "Short", "Full toss"]

LINE_RULES = [
    ("Wide off", r"wide outside off|wide of off|way outside off|well outside off|wide line|\bwide yorker"),
    ("Outside off", r"outside off|outside the off|fourth stump|4th stump|fifth stump|corridor|channel"),
    ("Stumps", r"\bon off\b|off-?stump|\bon middle|middle stump|at the stumps|on the stumps|middle and off|middle and leg|\bstraight\b"),
    ("Leg", r"down leg|on the pads|\bon pads|leg-?stump|\bon leg\b|into the pads|\bhip\b|\bthe body|into the body|at the body|\bribs"),
]
LINE_RE = [(n, re.compile(p, re.I)) for n, p in LINE_RULES]
LINE_ORDER = ["Wide off", "Outside off", "Stumps", "Leg"]

# field positions -> angle in degrees. 0 = straight down the ground,
# positive = off side, negative = leg side, 180 = behind the keeper.
ZONES = [
    ("deep backward point", 110), ("backward point", 110), ("deep extra cover", 50),
    ("extra cover", 45), ("deep cover", 70), ("cover-point", 82), ("cover point", 82),
    ("short third", 145), ("third man", 150), ("third", 150), ("gully", 125), ("slips", 140), ("slip", 140),
    ("sweeper", 72), ("point", 95), ("covers", 62), ("cover", 62),
    ("long-off", 18), ("long off", 18), ("mid-off", 28), ("mid off", 28),
    ("long-on", -18), ("long on", -18), ("mid-on", -28), ("mid on", -28),
    ("cow corner", -45), ("deep mid-wicket", -60), ("deep midwicket", -60), ("mid-wicket", -62), ("midwicket", -62),
    ("deep backward square", -118), ("backward square", -118), ("deep square leg", -95), ("deep square", -95), ("square leg", -95),
    ("short fine leg", -150), ("fine leg", -155), ("long leg", -150), ("fine", -160),
    ("past the keeper", 178), ("over the keeper", 178), ("behind the keeper", 178), ("over the slips", 140),
    ("down the ground", 0), ("straight back", 0), ("past the bowler", 0), ("over the bowler", 0), ("sightscreen", 0),
    ("off side", 70), ("off-side", 70), ("leg side", -70), ("leg-side", -70), ("on side", -50),
]
ZONE_RE = [(re.compile(r"\b" + re.escape(n) + r"\b", re.I), n, a) for n, a in ZONES]

SECTORS = [  # (name, lo, hi) inclusive-exclusive on off-positive angle
    ("Fine leg", -181, -135), ("Square leg", -135, -80), ("Midwicket", -80, -40), ("Long-on", -40, 0),
    ("Long-off", 0, 40), ("Cover", 40, 80), ("Point", 80, 125), ("Third man", 125, 181),
]

SHOT_RULES = [
    ("Reverse/switch", r"reverse[- ]?(?:sweep|scoop|hit|lap|pull)|switch[- ]hit"),
    ("Scoop/ramp", r"\bscoop|\bramp|\blap(?:ped|s)?\b|\bpaddle"),
    ("Sweep", r"\bsweep|\bslog[- ]sweep"),
    ("Pull/hook", r"\bpull|\bhook"),
    ("Cut", r"\bcut(?:s|ting)?\b|\bslash|\bupper-?cut"),
    ("Drive", r"\bdrive|\bdriven|\bdriving"),
    ("Loft/slog", r"\bloft|\bslog|\bheave|\bswing(?:s)? hard|\bmows?\b|\bclear(?:s|ed)? the front leg|\bsmash|\bswat|\bslap"),
    ("Flick/glance", r"\bflick|\bclip|\bglance|\bwork(?:s|ed) it|\bnudge|\bwhip|\btuck"),
    ("Defend/leave", r"\bdefend|\bblock|\bleave|\bleft alone|\bshoulder(?:s)? arms|\bpat(?:s|ted)?\b|\bdead bat|\bsoft hands"),
]
SHOT_RE = [(n, re.compile(p, re.I)) for n, p in SHOT_RULES]

FALSE_SHOT_RE = re.compile(r"\bedge|\bbeaten|play(?:s|ed)? and miss|\bmiss(?:es|ed)\b|\bmiscue|\btop-?edge|\bmistime|\bmis-?hit|\bsliced|\bskied|\bspliced|\bchance|\bdropped|\bput down|\bjust short of|\bjust wide of|\bthick edge|\bleading edge|\bthrough the gate|\bclose to", re.I)

VARIATION_RULES = [
    ("Slower ball", r"slower|\boff-?cutter|\bleg-?cutter|\bcutter|\bknuckle|back of the hand|\bdipping full|\boff-?pace|\bchange of pace|\bpace off"),
    ("Bouncer", r"\bbouncer|\bbumper"),
    ("Yorker", r"\byorker"),
    ("Wide yorker", r"wide yorker|wide of off.*yorker"),
    ("Round the wicket", r"round the wicket|around the wicket|\brtw\b|from round"),
    ("Googly", r"\bgoogly|wrong-?'?un|\bwrong one"),
    ("Carrom/slider", r"\bcarrom|\bslider|\barm[- ]ball|\bquicker one|\bskidd(?:ed|er|ing)"),
    ("Turn", r"\bturn(?:s|ed|ing)?\b|\bspun\b|\bspins\b|\brips\b|\bgrip(?:s|ped)?\b"),
    ("Swing/seam", r"\bswing|\bswung|\bseam(?:s|ed)?\b|\bnip(?:s|ped)?\b|\bjag|\binswing|\boutswing|\bhoop"),
]
VARIATION_RE = [(n, re.compile(p, re.I)) for n, p in VARIATION_RULES]

SPEED_RE = re.compile(r"(\d{2,3}(?:\.\d)?)\s?(?:kph|km/h|kmph)", re.I)

TACTIC_RE = re.compile(
    r"\bfield\b|fielder (?:in place|at|posted|moved|brought)|\bslips? in|in the ring|\bsweeper|\bpushed back|\bbrought up|\b(?:is|are|comes?) up\b|"
    r"\bplan\b|\bploy|\btactic|round the wicket|into the attack|\bbrings? (?:on|in|back)|\bbowling change|\bstrategic|\bimpact player|"
    r"\bfine leg|\bthird man|\bdeep point|\blong-on|\bcow corner|\btimeout|\breview|\bdrs\b|\bdew\b|\bwet ball|\bpitch\b|\bsurface|\bgrip|\bslow(?:er)? (?:pitch|surface)|"
    r"\bmatch-?up|\bleft-hander|\bright-hander|\bwide line|\bstay(?:s|ing)? wide|\boff-?side field|\bleg-?side field|\bheavy (?:off|leg)",
    re.I,
)

# stricter version for ball commentary, where field positions are just shot descriptions
TACTIC_BALL_RE = re.compile(
    r"\bfield(?:ing)? (?:set|change|placement|is|has)|\bfielder (?:in place|posted|moved|brought)|\bslips? in place|\bin the ring|\bpushed back|\bbrought up|\bmoves? (?:the|his) |"
    r"\bplan\b|\bploy|\btactic|round the wicket|\bchanges? the angle|into the attack|\bstrategic|\bimpact player|\bmatch-?up|\breview|\bdrs\b|\bdew\b|\bwet ball|"
    r"\bpitch (?:is|has)|\bsurface|\bholding|\bstopping|\bkeeps? (?:low|it wide)|\bwide line|\bstays? wide|\boff-?side field|\bleg-?side field|\bheavy (?:off|leg)|\bset (?:him|it) up|\bsetting up|\btargets?\b|\bexecut",
    re.I,
)


def parse_outcome(phrase):
    """Map the commentary outcome clause ('1 run', '5 wides', 'out Caught by X!!')."""
    p = phrase.strip().lower()
    o = {"kind": "runs", "wide": False, "noball": False, "bye": False, "legbye": False, "wicket": False, "how": None}
    if p.startswith("out"):
        o["kind"] = "wicket"
        o["wicket"] = True
        for how, pat in [("Caught & bowled", r"caught ?& ?bowled|c&b"), ("Caught", r"caught"), ("LBW", r"lbw"),
                         ("Bowled", r"bowled"), ("Stumped", r"stumped"), ("Run out", r"run ?out"),
                         ("Hit wicket", r"hit wicket")]:
            if re.search(pat, p):
                o["how"] = how
                break
        return o
    if "wide" in p:
        o["wide"] = True
        o["kind"] = "wide"
    if "no ball" in p or "no-ball" in p:
        o["noball"] = True
        o["kind"] = "noball"
    if "leg bye" in p:
        o["legbye"] = True
        o["kind"] = "legbye"
    elif re.search(r"\bbyes?\b", p):
        o["bye"] = True
        o["kind"] = "bye"
    return o


def first_match(rules, text):
    for name, rx in rules:
        if rx.search(text):
            return name
    return None


def find_zone(text):
    best = None
    for rx, name, ang in ZONE_RE:
        m = rx.search(text)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), name, ang)
    return (best[1], best[2]) if best else (None, None)


def sector_of(angle):
    for name, lo, hi in SECTORS:
        if lo <= angle < hi:
            return name
    return "Third man"


# --------------------------------------------------------------------------
# Players / bowler type
# --------------------------------------------------------------------------

def bowl_type(style):
    s = (style or "").lower()
    if not s or s == "$undefined":
        return None
    if any(k in s for k in ("orthodox", "break", "googly", "chinaman", "spin", "wrist", "unorthodox")):
        return "spin"
    if any(k in s for k in ("fast", "medium", "seam")):
        return "pace"
    return None


def spin_kind(style):
    s = (style or "").lower()
    if "off break" in s or "offbreak" in s:
        return "off"
    if "leg break" in s or "googly" in s:
        return "leg"
    if "orthodox" in s:
        return "sla"
    if "chinaman" in s or "unorthodox" in s:
        return "lwr"
    return None


def turns_away(style, bat_hand):
    """Does this spinner's stock ball turn away from a batter of this hand?"""
    k = spin_kind(style)
    if not k or not bat_hand:
        return None
    left = bat_hand.upper().startswith("L")
    if k in ("off", "lwr"):
        return left
    if k in ("leg", "sla"):
        return not left
    return None


# --------------------------------------------------------------------------
# Ball model
# --------------------------------------------------------------------------

def build_balls(innings_lists, players):
    """innings_lists: {innId: [commentary items]} -> (balls, notes)."""
    balls, notes = [], []
    for inn, items in innings_lists.items():
        items = sorted(items, key=lambda c: c.get("timestamp", 0))
        last_ov = 0.0
        for c in items:
            text = resolve_text(c)
            if not c.get("ballNbr"):
                # between-ball commentary: field changes, plans, conditions
                if text and TACTIC_RE.search(text) and "\n" not in text.strip()[:200]:
                    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if TACTIC_RE.search(s)]
                    if sents:
                        notes.append({"inn": inn, "over": c.get("overNumber") or last_ov, "ts": c.get("timestamp"), "text": " ".join(sents)[:420], "kind": "note"})
                continue
            last_ov = float(c.get("overNumber") or last_ov)
            m = OUTCOME_RE.match(text)
            phrase = m.group(3) if m else ""
            body = text[m.end():] if m else text
            o = parse_outcome(phrase)
            if "WICKET" in (c.get("event") or "") and not o["wicket"]:
                o["wicket"] = True
                o["kind"] = "wicket"
            bs, bw = c.get("batsmanStriker") or {}, c.get("bowlerStriker") or {}
            total = int(c.get("totalRuns") or 0)
            bat = int(c.get("legalRuns") or 0)
            if o["bye"] or o["legbye"]:
                bat = 0
            if o["wide"]:
                bat = 0
            if o["wicket"] and bat == 0 and total > 0 and not (o["wide"] or o["noball"]):
                bat = total  # run out while running: runs completed count to batter
            ov = float(c.get("overNumber") or 0)
            over_idx = int(math.floor(ov + 1e-9))
            ball_in = int(round((ov - over_idx) * 10))
            if ball_in == 0:
                ball_in = 6
                over_idx -= 1
            ptxt = phrase.lower()
            four = "four" in ptxt or (bat == 4 and "FOUR" in (c.get("event") or ""))
            six = "six" in ptxt or (bat == 6 and "SIX" in (c.get("event") or ""))
            bowl_id = bw.get("bowlId")
            bat_id = bs.get("batId")
            pb, pw = players.get(bowl_id, {}), players.get(bat_id, {})
            zone_name, angle = find_zone(body) if (bat > 0 or o["wicket"]) else (None, None)
            speeds = [float(x) for x in SPEED_RE.findall(text)]
            b = {
                "inn": inn, "n": c.get("ballNbr"), "ov": ov, "over": over_idx + 1, "bi": ball_in, "ts": c.get("timestamp"),
                "batId": bat_id, "bat": bs.get("batName"), "bowlId": bowl_id, "bowl": bw.get("bowlName"),
                "team": c.get("batTeamName"), "score": c.get("batTeamScore"),
                "total": total, "batRuns": bat, "legal": not (o["wide"] or o["noball"]),
                "faced": not o["wide"], "wide": o["wide"], "noball": o["noball"], "bye": o["bye"], "legbye": o["legbye"],
                "four": four, "six": six, "wicket": o["wicket"], "how": o["how"],
                "length": first_match(LENGTH_RE, body), "line": first_match(LINE_RE, body),
                "shot": first_match(SHOT_RE, body), "zone": zone_name, "angle": angle,
                "sector": sector_of(angle) if angle is not None else None,
                "falseShot": bool(FALSE_SHOT_RE.search(body)),
                "vars": [n for n, rx in VARIATION_RE if rx.search(body)],
                "kph": max(speeds) if speeds else None,
                "btype": bowl_type(pb.get("bowlingStyle")), "bstyle": pb.get("bowlingStyle"),
                "hand": pw.get("battingStyle"),
                "event": c.get("event"), "text": text,
            }
            # bowler-charged runs exclude byes/leg-byes
            b["bowlRuns"] = 0 if (b["bye"] or b["legbye"]) else total
            if b["noball"] and (b["bye"] or b["legbye"]):
                b["bowlRuns"] = 1
            b["dot"] = b["legal"] and total == 0
            balls.append(b)
            if TACTIC_BALL_RE.search(body) and len(body) > 40:
                # keep only the sentences that carry tactical content
                sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", body) if TACTIC_BALL_RE.search(s)]
                if sents:
                    notes.append({"inn": inn, "over": ov, "ts": c.get("timestamp"), "text": " ".join(sents)[:400], "kind": "ball", "bowl": b["bowl"], "bat": b["bat"]})
    balls.sort(key=lambda b: (b["inn"], b["ts"] or 0))
    # infer bowler type from speed when the squad lacks a style
    by_bowler = defaultdict(list)
    for b in balls:
        if b["kph"]:
            by_bowler[b["bowlId"]].append(b["kph"])
    for b in balls:
        if b["btype"] is None and by_bowler.get(b["bowlId"]):
            sp = sorted(by_bowler[b["bowlId"]])[len(by_bowler[b["bowlId"]]) // 2]
            b["btype"] = "spin" if sp < 112 else "pace"
    notes.sort(key=lambda n: n["ts"] or 0)
    return balls, notes


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

def fmt_overs(legal):
    return f"{legal // 6}.{legal % 6}"


def phases_for(fmt):
    if fmt == "ODI":
        return [("Powerplay", 1, 10), ("Middle", 11, 40), ("Death", 41, 50)]
    if fmt == "T10":
        return [("Powerplay", 1, 2), ("Middle", 3, 7), ("Death", 8, 10)]
    return [("Powerplay", 1, 6), ("Middle", 7, 15), ("Death", 16, 20)]


def phase_of(over, phases):
    for name, a, z in phases:
        if a <= over <= z:
            return name
    return phases[-1][0]


def empty_stat():
    return {"balls": 0, "runs": 0, "dots": 0, "fours": 0, "sixes": 0, "wkts": 0, "falseShots": 0, "extras": 0}


def add(stat, b, bowler_view):
    if bowler_view:
        if b["legal"]:
            stat["balls"] += 1
        stat["runs"] += b["bowlRuns"]
        stat["extras"] += (b["total"] if b["wide"] else (1 if b["noball"] else 0))
        if b["wicket"] and b["how"] != "Run out":
            stat["wkts"] += 1
    else:
        if b["faced"]:
            stat["balls"] += 1
        stat["runs"] += b["batRuns"]
        if b["wicket"]:
            stat["wkts"] += 1
    if b["dot"]:
        stat["dots"] += 1
    if b["four"] and b["batRuns"] == 4:
        stat["fours"] += 1
    if b["six"]:
        stat["sixes"] += 1
    if b["falseShot"]:
        stat["falseShots"] += 1


def finish(stat, bowler_view):
    n = stat["balls"]
    stat["sr"] = round(100 * stat["runs"] / n, 1) if n else None
    stat["rpo"] = round(6 * stat["runs"] / n, 2) if n else None
    stat["dotPct"] = round(100 * stat["dots"] / n) if n else None
    stat["bndPct"] = round(100 * (stat["fours"] + stat["sixes"]) / n) if n else None
    stat["falsePct"] = round(100 * stat["falseShots"] / n) if n else None
    if bowler_view:
        stat["overs"] = fmt_overs(n)
    return stat


def innings_summary(balls, fmt, max_overs):
    phases = phases_for(fmt)
    overs = defaultdict(lambda: {"runs": 0, "wkts": 0, "extras": 0, "legal": 0, "bowler": None, "bowlId": None, "balls": []})
    ph = {p[0]: empty_stat() for p in phases}
    runs = wk = legal = 0
    worm = [{"over": 0, "runs": 0, "wkts": 0}]
    fow = []
    last_boundary_legal = 0
    for b in balls:
        o = overs[b["over"]]
        o["runs"] += b["total"]
        o["wkts"] += 1 if b["wicket"] else 0
        o["extras"] += b["total"] - b["batRuns"]
        o["bowler"], o["bowlId"] = b["bowl"], b["bowlId"]
        o["balls"].append("W" if b["wicket"] else ("wd" if b["wide"] else ("nb" if b["noball"] else str(b["total"]))))
        runs += b["total"]
        if b["legal"]:
            legal += 1
            o["legal"] += 1
        if b["wicket"]:
            wk += 1
            fow.append({"score": runs, "wkts": wk, "bat": b["bat"], "how": b["how"], "bowl": b["bowl"], "ov": b["ov"]})
        if b["four"] or b["six"]:
            last_boundary_legal = legal
        add(ph[phase_of(b["over"], phases)], b, True)
    cum = 0
    cumw = 0
    over_list = []
    for k in sorted(overs):
        o = overs[k]
        cum += o["runs"]
        cumw += o["wkts"]
        if o["legal"] >= 6 or k < max(overs):
            worm.append({"over": k, "runs": cum, "wkts": cumw})
        else:
            worm.append({"over": round(k - 1 + o["legal"] / 6, 3), "runs": cum, "wkts": cumw})
        over_list.append({"over": k, "runs": o["runs"], "wkts": o["wkts"], "extras": o["extras"], "bowler": o["bowler"], "bowlId": o["bowlId"], "balls": o["balls"], "legal": o["legal"]})
    phase_out = []
    for name, a, z in phases:
        s = finish(ph[name], True)
        s.update({"name": name, "from": a, "to": z})
        phase_out.append(s)
    return {
        "runs": runs, "wkts": wk, "legal": legal, "overs": fmt_overs(legal),
        "rr": round(6 * runs / legal, 2) if legal else 0, "overList": over_list, "worm": worm,
        "phases": phase_out, "fow": fow, "ballsSinceBoundary": legal - last_boundary_legal,
    }


def bowler_table(balls, fmt, max_overs):
    phases = phases_for(fmt)
    quota = {"T20": 4, "ODI": 10, "T10": 2}.get(fmt, 4)
    out = {}
    for b in balls:
        k = b["bowlId"]
        if k not in out:
            out[k] = {"id": k, "name": b["bowl"], "type": b["btype"], "style": b["bstyle"], "all": empty_stat(),
                      "byPhase": {p[0]: empty_stat() for p in phases}, "byLength": defaultdict(empty_stat),
                      "byLine": defaultdict(empty_stat), "vsHand": defaultdict(empty_stat), "vars": defaultdict(int),
                      "kph": [], "wides": 0, "noballs": 0, "overs": set(), "classified": 0, "pitch": []}
        r = out[k]
        add(r["all"], b, True)
        add(r["byPhase"][phase_of(b["over"], phases)], b, True)
        if b["length"]:
            add(r["byLength"][b["length"]], b, True)
            r["classified"] += 1
        if b["line"]:
            add(r["byLine"][b["line"]], b, True)
        if b["length"]:
            r["pitch"].append([b["length"], b["line"], b["total"], 1 if b["wicket"] else 0, b["bat"], b["ov"]])
        if b["hand"]:
            add(r["vsHand"]["LHB" if b["hand"].upper().startswith("L") else "RHB"], b, True)
        for v in b["vars"]:
            r["vars"][v] += 1
        if b["kph"]:
            r["kph"].append(b["kph"])
        r["wides"] += 1 if b["wide"] else 0
        r["noballs"] += 1 if b["noball"] else 0
        r["overs"].add(b["over"])
    res = []
    for r in out.values():
        finish(r["all"], True)
        r["byPhase"] = {k: finish(v, True) for k, v in r["byPhase"].items()}
        r["byLength"] = {k: finish(v, True) for k, v in sorted(r["byLength"].items(), key=lambda kv: LENGTH_ORDER.index(kv[0]))}
        r["byLine"] = {k: finish(v, True) for k, v in sorted(r["byLine"].items(), key=lambda kv: LINE_ORDER.index(kv[0]))}
        r["vsHand"] = {k: finish(v, True) for k, v in r["vsHand"].items()}
        r["vars"] = dict(r["vars"])
        r["kphAvg"] = round(sum(r["kph"]) / len(r["kph"]), 1) if r["kph"] else None
        r["kphMax"] = max(r["kph"]) if r["kph"] else None
        del r["kph"]
        r["oversList"] = sorted(r["overs"])
        r["overs"] = fmt_overs(r["all"]["balls"])
        r["quotaLeft"] = max(0, quota * 6 - r["all"]["balls"])
        res.append(r)
    res.sort(key=lambda r: min(r["oversList"]) if r["oversList"] else 99)
    return res


def batter_table(balls, fmt):
    phases = phases_for(fmt)
    out = {}
    order = []
    for b in balls:
        k = b["batId"]
        if k not in out:
            out[k] = {"id": k, "name": b["bat"], "hand": b["hand"], "all": empty_stat(), "vsPace": empty_stat(), "vsSpin": empty_stat(),
                      "byLength": defaultdict(empty_stat), "byPhase": {p[0]: empty_stat() for p in phases}, "shots": defaultdict(empty_stat),
                      "sectors": defaultdict(lambda: {"runs": 0, "n": 0}), "wagon": [], "out": None, "vsSpinAway": empty_stat(), "vsSpinIn": empty_stat()}
            order.append(k)
        r = out[k]
        add(r["all"], b, False)
        add(r["byPhase"][phase_of(b["over"], phases)], b, False)
        if b["btype"] == "pace":
            add(r["vsPace"], b, False)
        elif b["btype"] == "spin":
            add(r["vsSpin"], b, False)
            ta = turns_away(b["bstyle"], b["hand"])
            if ta is True:
                add(r["vsSpinAway"], b, False)
            elif ta is False:
                add(r["vsSpinIn"], b, False)
        if b["length"]:
            add(r["byLength"][b["length"]], b, False)
        if b["shot"]:
            add(r["shots"][b["shot"]], b, False)
        if b["sector"] and b["batRuns"] > 0:
            r["sectors"][b["sector"]]["runs"] += b["batRuns"]
            r["sectors"][b["sector"]]["n"] += 1
        if b["angle"] is not None and (b["batRuns"] > 0 or b["wicket"]):
            r["wagon"].append({"a": b["angle"], "r": b["batRuns"], "w": b["wicket"], "zone": b["zone"]})
        if b["wicket"]:
            r["out"] = {"how": b["how"], "bowl": b["bowl"], "over": b["ov"], "length": b["length"], "zone": b["zone"], "btype": b["btype"]}
    res = []
    for k in order:
        r = out[k]
        for key in ("all", "vsPace", "vsSpin", "vsSpinAway", "vsSpinIn"):
            finish(r[key], False)
        r["byLength"] = {kk: finish(v, False) for kk, v in sorted(r["byLength"].items(), key=lambda kv: LENGTH_ORDER.index(kv[0]))}
        r["byPhase"] = {kk: finish(v, False) for kk, v in r["byPhase"].items()}
        r["shots"] = {kk: finish(v, False) for kk, v in r["shots"].items()}
        r["sectors"] = dict(r["sectors"])
        off = sum(v["runs"] for s, v in r["sectors"].items() if s in ("Long-off", "Cover", "Point", "Third man"))
        on = sum(v["runs"] for s, v in r["sectors"].items() if s in ("Long-on", "Midwicket", "Square leg", "Fine leg"))
        r["offRuns"], r["legRuns"] = off, on
        res.append(r)
    return res


def matchups(balls):
    m = {}
    for b in balls:
        k = (b["batId"], b["bowlId"])
        if k not in m:
            m[k] = {"bat": b["bat"], "bowl": b["bowl"], "batId": b["batId"], "bowlId": b["bowlId"], "btype": b["btype"], **empty_stat()}
        add(m[k], b, False)
    return sorted((finish(v, False) for v in m.values()), key=lambda v: -v["balls"])


# --------------------------------------------------------------------------
# Win probability: Monte Carlo ball simulation
# --------------------------------------------------------------------------

BASE_SHAPE = {  # relative weights of legal-ball outcomes before calibration
    "Powerplay": {0: 0.44, 1: 0.30, 2: 0.06, 3: 0.004, 4: 0.13, 6: 0.04},
    "Middle": {0: 0.36, 1: 0.42, 2: 0.08, 3: 0.004, 4: 0.08, 6: 0.05},
    "Death": {0: 0.30, 1: 0.36, 2: 0.10, 3: 0.004, 4: 0.12, 6: 0.09},
}
WKT_P = {"Powerplay": 0.042, "Middle": 0.045, "Death": 0.075}
PHASE_RPO = {"Powerplay": 8.9, "Middle": 8.5, "Death": 10.8}  # modern T20I bat-run rates (extras added separately)
EXTRAS_PER_BALL = 0.06
# scoring ability falls away once the specialist batting is gone
DEPTH_FACTOR = [1.0, 1.0, 1.0, 0.98, 0.95, 0.9, 0.84, 0.75, 0.62, 0.5]
DEPTH_WKT = [1.0, 1.0, 1.0, 1.02, 1.06, 1.12, 1.22, 1.38, 1.6, 1.9]


def calibrated(phase, target_rpb):
    shape = BASE_SHAPE[phase]
    w = WKT_P[phase]
    # scale boundary weight so E[runs | not out] matches target, keep 1s/2s
    lo, hi = 0.2, 4.0
    for _ in range(40):
        k = (lo + hi) / 2
        s = dict(shape)
        s[4] *= k
        s[6] *= k
        tot = sum(s.values())
        e = sum(r * p for r, p in s.items()) / tot * (1 - w)
        if e < target_rpb:
            lo = k
        else:
            hi = k
    s = dict(shape)
    s[4] *= k
    s[6] *= k
    tot = sum(s.values())
    return [(r, p / tot) for r, p in s.items()]


class Sim:
    _calib = {}

    def __init__(self, fmt, par, max_overs=20, dew=0):
        self.max_overs = max_overs
        self.dew = dew  # 0 none, 1 moderate, 2 heavy: helps the chasing side
        self.phases = phases_for(fmt)
        self.wk_mult = 0.55 if fmt == "ODI" else 1.0
        base_total = sum(PHASE_RPO[p] * (z - a + 1) for p, a, z in self.phases) + EXTRAS_PER_BALL * 6 * max_overs
        self.scale = par / base_total
        self.nominal = self.scale
        self.cache = {}
        # self-calibrate so the median simulated first innings lands on par
        key = (fmt, par, max_overs)
        if key not in Sim._calib:
            rng = random.Random(1)
            for _ in range(4):
                tot = sorted(self.run_innings(rng, 0, 0, 0, 1.0)[0] for _ in range(700))
                med = tot[len(tot) // 2]
                self.scale *= (par / med) ** 0.9
                self.cache = {}
            Sim._calib[key] = self.scale
        self.scale = Sim._calib[key]
        self.cache = {}

    def dist(self, phase, mult):
        key = (phase, round(mult, 2))
        if key not in self.cache:
            self.cache[key] = calibrated(phase, PHASE_RPO[phase] / 6 * self.scale * mult)
        return self.cache[key]

    def phase_at(self, legal):
        over = legal // 6 + 1
        return phase_of(over, self.phases)

    def run_innings(self, rng, runs, wkts, legal, form, target=None):
        max_balls = self.max_overs * 6
        while legal < max_balls and wkts < 10:
            if target is not None and runs >= target:
                break
            ph = self.phase_at(legal)
            mult = form * DEPTH_FACTOR[wkts]
            wp = WKT_P[ph] * DEPTH_WKT[wkts] * self.wk_mult
            if target is not None:
                if self.dew:
                    mult *= 1 + 0.022 * self.dew
                    wp *= 1 - 0.045 * self.dew
                balls_left = max_balls - legal
                need_rpb = (target - runs) / balls_left
                par_rpb = PHASE_RPO[ph] / 6 * self.scale * mult
                press = need_rpb / max(par_rpb, 0.5)
                if press > 1.15:  # chasing hard: more boundaries attempted, more wickets
                    agg = min(press, 2.2)
                    mult *= 1 + 0.35 * (agg - 1)
                    wp *= 1 + 0.9 * (agg - 1)
                elif press < 0.7:  # cruising: take fewer risks
                    wp *= 0.75
                    mult *= 0.92
            if rng.random() < EXTRAS_PER_BALL * 0.75:
                runs += 1  # wide/no-ball: run, no legal ball
                continue
            legal += 1
            if rng.random() < wp:
                wkts += 1
                continue
            u = rng.random()
            acc = 0
            for r, p in self.dist(ph, round(mult, 2)):
                acc += p
                if u <= acc:
                    runs += r
                    break
        return runs, wkts, legal


def form_factor(runs, legal, sim, wkts):
    """Shrunk ratio of actual scoring to model expectation so far."""
    if legal <= 0:
        return 1.0
    exp = 0
    for i in range(legal):
        ph = sim.phase_at(i)
        exp += PHASE_RPO[ph] / 6 * sim.nominal + EXTRAS_PER_BALL
    ratio = runs / exp if exp else 1
    w = legal / (legal + 48.0)
    return max(0.7, min(1.35, 1 + (ratio - 1) * w))


def win_probability(state, sim, n=2000, seed=7):
    """state: {inn, runs, wkts, legal, target?, firstRuns?, firstLegal?}. Returns P(batting-first team wins) etc."""
    rng = random.Random(seed)
    if state["inn"] == 1:
        form = form_factor(state["runs"], state["legal"], sim, state["wkts"])
        totals = []
        wins = 0
        for _ in range(n):
            t, _, _ = sim.run_innings(rng, state["runs"], state["wkts"], state["legal"], form)
            totals.append(t)
            # chasing side, conditions-adjusted by how this pitch is playing (half weight)
            pitch = 1 + (form - 1) * 0.5
            c, _, _ = sim.run_innings(rng, 0, 0, 0, pitch, target=t + 1)
            if c <= t:
                wins += 1
        totals.sort()
        return {"pBatFirst": wins / n, "projected": totals[len(totals) // 2],
                "range": [totals[int(len(totals) * 0.2)], totals[int(len(totals) * 0.8)]]}
    target = state["target"]
    form = form_factor(state["runs"], state["legal"], sim, state["wkts"])
    pitch = form_factor(state.get("firstRuns", 0), state.get("firstLegal", 0), sim, 0)
    form = 0.5 * form + 0.5 * pitch
    chased = 0
    finals = []
    for _ in range(n):
        r, w, l = sim.run_innings(rng, state["runs"], state["wkts"], state["legal"], form, target=target)
        finals.append(r)
        if r >= target:
            chased += 1
    finals.sort()
    return {"pBatFirst": 1 - chased / n, "projected": finals[len(finals) // 2],
            "range": [finals[int(len(finals) * 0.2)], finals[int(len(finals) * 0.8)]]}


def win_prob_timeline(inn_balls, sim, target=None, first=None, n=400):
    """P(batting-first wins) at the end of each over of an innings."""
    out = []
    runs = wk = legal = 0
    inn = 1 if target is None else 2
    for b in inn_balls:
        runs += b["total"]
        wk += 1 if b["wicket"] else 0
        legal += 1 if b["legal"] else 0
        if b["legal"] and legal % 6 == 0:
            st = {"inn": inn, "runs": runs, "wkts": wk, "legal": legal}
            if inn == 2:
                st.update({"target": target, "firstRuns": first[0], "firstLegal": first[1]})
                if runs >= target or wk >= 10:
                    break
            p = win_probability(st, sim, n=n, seed=legal)
            out.append({"inn": inn, "over": legal // 6, "p": round(p["pBatFirst"], 3)})
    return out


# --------------------------------------------------------------------------
# Analyst notes (rule-based interpretation)
# --------------------------------------------------------------------------

def _pct(a, b):
    return round(100 * a / b) if b else 0


def insights(ctx):
    """ctx carries everything computed for the current match. Returns ranked notes."""
    notes = []

    def note(cat, title, body, weight, tone="neutral"):
        notes.append({"cat": cat, "title": title, "body": body, "w": weight, "tone": tone})

    inn = ctx.get("current")
    if not inn:
        return notes
    fmt, max_overs = ctx["fmt"], ctx["maxOvers"]
    s = inn["summary"]
    bat_team, bowl_team = inn["batTeam"], inn["bowlTeam"]
    legal = s["legal"]
    balls_left = max_overs * 6 - legal
    phases = phases_for(fmt)
    cur_phase = phase_of(legal // 6 + 1, phases)

    # ---- match situation
    if inn["inn"] == 2 and ctx.get("target"):
        need = ctx["target"] - s["runs"]
        if need > 0 and balls_left > 0:
            rrr = 6 * need / balls_left
            note("Situation", f"{bat_team} need {need} off {balls_left}",
                 f"Required rate {rrr:.2f} vs current {s['rr']:.2f}. "
                 + (f"Two quiet overs (~7 rpo) would push the asking rate to {6 * (need - 14) / max(balls_left - 12, 1):.1f}." if balls_left > 18 else "Every dot ball now costs about " + f"{6 * need / max(balls_left - 1, 1) - rrr:.2f} on the asking rate."),
                 9, "warn" if rrr > s["rr"] + 1.5 else "good")
        first = ctx.get("firstSummary")
        if first:
            at = None
            for w in first["worm"]:
                if w["over"] <= legal / 6 + 1e-6:
                    at = w
            if at and legal >= 12:
                diff = s["runs"] - at["runs"]
                note("Situation", f"{'Ahead of' if diff >= 0 else 'Behind'} {ctx['firstTeam']} at the same stage",
                     f"{bat_team} {s['runs']}/{s['wkts']} vs {ctx['firstTeam']} {at['runs']}/{at['wkts']} after {s['overs']} overs "
                     f"({'+' if diff >= 0 else ''}{diff} runs, {at['wkts'] - s['wkts']:+d} wickets in hand).", 6, "good" if diff >= 0 else "warn")
    elif inn["inn"] == 1 and ctx.get("wp"):
        wp = ctx["wp"]
        note("Situation", f"Projected {bat_team} total: {wp['projected']}",
             f"Model range {wp['range'][0]}-{wp['range'][1]} (20th-80th pct) from {s['runs']}/{s['wkts']} in {s['overs']}, "
             f"vs a par of ~{ctx['par']} here.", 7)

    for p in s["phases"]:
        if p["balls"] >= 6 and p["name"] != cur_phase or (p["name"] == cur_phase and p["balls"] >= 18):
            par_rpo = PHASE_RPO.get(p["name"], 8.5) * ctx["parScale"] + 0.36
            diff = (p["rpo"] or 0) - par_rpo
            if abs(diff) > 1.2:
                note("Phase", f"{p['name']}: {p['runs']}/{p['wkts']} at {p['rpo']} rpo",
                     f"That is {'well above' if diff > 0 else 'below'} the ~{par_rpo:.1f} rpo you'd expect at this venue. "
                     f"Dot% {p['dotPct']}, boundary% {p['bndPct']}.", 4, "good" if diff > 0 else "warn")

    # ---- momentum
    ol = s["overList"]
    if len(ol) >= 6:
        last3 = sum(o["runs"] for o in ol[-3:])
        prev = sum(o["runs"] for o in ol[:-3]) / max(len(ol) - 3, 1)
        if last3 / 3 > prev + 3:
            note("Momentum", f"{bat_team} accelerating", f"{last3} runs in the last 3 overs ({last3 / 3:.1f} rpo) vs {prev:.1f} rpo before.", 6, "good")
        elif last3 / 3 < prev - 3:
            note("Momentum", f"{bowl_team} have pulled it back", f"Only {last3} in the last 3 overs ({last3 / 3:.1f} rpo) vs {prev:.1f} rpo before.", 6, "warn")
    if s["ballsSinceBoundary"] >= 12:
        note("Momentum", f"No boundary for {s['ballsSinceBoundary']} balls",
             "Pressure is building. Batters usually force a release shot around here, which is a wicket window for the bowling side.", 7, "warn")

    # ---- bowling resources & interpretation
    bowlers = inn["bowlers"]
    quota = {"T20": 4, "ODI": 10}.get(fmt, 4)
    if balls_left > 0 and legal >= 30:
        left = [b for b in bowlers if b["quotaLeft"] > 0]
        pace_left = sum(b["quotaLeft"] for b in left if b["type"] == "pace") / 6
        spin_left = sum(b["quotaLeft"] for b in left if b["type"] == "spin") / 6
        death_start = phases[-1][1]
        overs_to_death = max(0, death_start - 1 - legal // 6)
        items = ", ".join(f"{b['name'].split()[-1]} {b['quotaLeft'] // 6}" + (f".{b['quotaLeft'] % 6}" if b['quotaLeft'] % 6 else "") for b in sorted(left, key=lambda b: -b["quotaLeft"]))
        po = lambda x: f"{int(x)}" + (f".{round((x - int(x)) * 6)}" if x != int(x) else "")
        body = f"Overs left: {items}. That's {po(pace_left)} of pace and {po(spin_left)} of spin."
        if spin_left and overs_to_death and spin_left > overs_to_death:
            body += f" With only {overs_to_death} overs before the death, {bowl_team} must squeeze some spin into the death."
        elif overs_to_death and spin_left:
            body += f" Expect the spin to be used up before over {death_start}."
        note("Captaincy", f"{bowl_team} bowling resources", body, 6)

    for b in bowlers:
        a = b["all"]
        if a["balls"] < 9:
            continue
        nm = b["name"]
        bl = b["byLength"]
        lens = [(k, v) for k, v in bl.items() if v["balls"] >= 3]
        if lens:
            worst = max(lens, key=lambda kv: kv[1]["runs"] / kv[1]["balls"])
            best = min(lens, key=lambda kv: (kv[1]["runs"] / kv[1]["balls"]) - 2 * kv[1]["wkts"])
            wrpb = worst[1]["runs"] / worst[1]["balls"]
            if wrpb >= 1.9 and worst[0] != best[0]:
                note("Bowling", f"{nm}: {worst[0].lower()} is leaking",
                     f"{worst[1]['runs']} runs off {worst[1]['balls']} {worst[0].lower()} balls ({6 * wrpb:.1f} rpo). "
                     f"{best[0]} has gone for {best[1]['runs']} off {best[1]['balls']}"
                     + (f" with {best[1]['wkts']} wicket(s)" if best[1]["wkts"] else "")
                     + f". The fix: bowl more {best[0].lower()}.", 7 if a["balls"] >= 12 else 5, "warn")
        if b["wides"] + b["noballs"] >= 3:
            note("Bowling", f"{nm}: discipline", f"{b['wides']} wides and {b['noballs']} no-balls so far. Free runs, plus a free hit for every no-ball.", 5, "warn")
        if a["rpo"] is not None and a["balls"] >= 12 and a["rpo"] <= 6.5:
            note("Bowling", f"{nm} is choking the scoring", f"{a['runs']}/{a['wkts']} in {b['overs']} at {a['rpo']} rpo, {a['dotPct']}% dots."
                 + (f" {b['quotaLeft'] // 6} over(s) left: a captain would save them for a big moment." if b["quotaLeft"] >= 6 else ""), 6, "good")
        v = b["vars"]
        if a["balls"] >= 12 and b["type"] == "pace" and v.get("Slower ball", 0) / a["balls"] >= 0.25:
            note("Tactics", f"{nm} is living on change-ups", f"{v['Slower ball']} of {a['balls']} balls mentioned as slower/cutters. That suggests the surface is gripping, or he's hiding pace from hitters.", 4)
        if v.get("Round the wicket", 0) >= 3:
            note("Tactics", f"{nm} going round the wicket", f"{v['Round the wicket']} deliveries from round the wicket. Usually it's to cramp a batter or change the angle into a left-hander.", 3)
        hand = b["vsHand"]
        if hand.get("LHB", {}).get("balls", 0) >= 6 and hand.get("RHB", {}).get("balls", 0) >= 6:
            l, r = hand["LHB"]["rpo"], hand["RHB"]["rpo"]
            if abs(l - r) >= 4:
                worse = "left-handers" if l > r else "right-handers"
                note("Matchup", f"{nm} struggles vs {worse}", f"{l} rpo to LHB vs {r} rpo to RHB. Keep him away from the {worse} if you can.", 5, "warn")

    # ---- batters at the crease (or last in) : strengths & weaknesses
    crease_ids = ctx.get("creaseIds") or []
    for bt in inn["batters"]:
        if bt["id"] not in crease_ids:
            continue
        a = bt["all"]
        nm = bt["name"]
        if a["balls"] < 6:
            note("Batting", f"{nm} is new at the crease", f"{a['runs']} off {a['balls']}. Fresh batters have the highest dismissal rate in their first ~10 balls. This is the bowling side's window.", 6)
            continue
        vp, vs = bt["vsPace"], bt["vsSpin"]
        if vp["balls"] >= 6 and vs["balls"] >= 6 and abs(vp["sr"] - vs["sr"]) >= 40:
            strong, weak = ("pace", "spin") if vp["sr"] > vs["sr"] else ("spin", "pace")
            note("Batting", f"{nm}: dominant vs {strong}, stuck vs {weak}",
                 f"SR {vp['sr']} vs pace ({vp['balls']}b) but {vs['sr']} vs spin ({vs['balls']}b). The matchup play is to bowl {weak} at him.", 8, "warn")
        away, into = bt["vsSpinAway"], bt["vsSpinIn"]
        if away["balls"] >= 5 and into["balls"] >= 5 and abs(away["sr"] - into["sr"]) >= 50:
            note("Matchup", f"{nm} vs spin turning {'away' if away['sr'] < into['sr'] else 'in'}",
                 f"SR {away['sr']} vs spin turning away, {into['sr']} vs spin turning in.", 5)
        tot = bt["offRuns"] + bt["legRuns"]
        if tot >= 15:
            leg = _pct(bt["legRuns"], tot)
            if leg >= 68:
                note("Batting", f"{nm} is leg-side heavy", f"{leg}% of his runs are on the leg side. Bowl full and wide outside off with a sweeper, and make him hit to the bigger side.", 6)
            elif leg <= 32:
                note("Batting", f"{nm} lives on the off side", f"{100 - leg}% of runs through the off side. Tighter lines at the stumps or into the body will cramp him.", 6)
        bl = bt["byLength"]
        for ln, v in bl.items():
            if v["balls"] >= 4 and v["sr"] is not None:
                if v["sr"] <= 70 and a["sr"] and a["sr"] >= 120:
                    note("Batting", f"{nm} stuck vs {ln.lower()}", f"SR {v['sr']} off {v['balls']} {ln.lower()} balls vs {a['sr']} overall.", 5, "warn")
                elif v["sr"] >= 220 and v["balls"] >= 5:
                    note("Batting", f"{nm} feasting on {ln.lower()}", f"{v['runs']} off {v['balls']} (SR {v['sr']}). Bowlers must avoid this length.", 5, "good")
        if a["falsePct"] and a["balls"] >= 10 and a["falsePct"] >= 25:
            note("Batting", f"{nm} is living dangerously", f"False shots (edges/miscues/play-and-miss) on {a['falsePct']}% of balls. He hasn't been in control, and the runs may flatter him.", 5, "warn")
        ser = (ctx.get("seriesBat") or {}).get(bt["id"])
        if ser and ser["all"]["balls"] >= 20:
            sp, ss = ser["vsPace"], ser["vsSpin"]
            if sp["balls"] >= 10 and ss["balls"] >= 10 and abs((sp["sr"] or 0) - (ss["sr"] or 0)) >= 35:
                note("Series form", f"{nm} this series: pace {sp['sr']} / spin {ss['sr']} SR",
                     f"{ser['all']['runs']} runs off {ser['all']['balls']} across the series. "
                     f"Weaker vs {'spin' if (ss['sr'] or 0) < (sp['sr'] or 0) else 'pace'} over a bigger sample.", 4)

    # ---- career head-to-heads for the batters in
    hx = ctx.get("h2h") or {}
    bowl_left = {b["id"]: b for b in bowlers}
    for (bat_id, bowl_id), rec in hx.items():
        if bat_id not in crease_ids:
            continue
        a = rec["all"]
        if rec["batTeam"] != bat_team or a["balls"] < 12:
            continue
        b = bowl_left.get(bowl_id)
        if b is not None and b["quotaLeft"] <= 0:
            continue
        has_overs = "" if b is None else f" He has {b['quotaLeft'] // 6} over(s) left."
        if a["sr"] <= 110 and (a["outs"] >= 1 or a["balls"] >= 15):
            note("Matchup", f"{rec['bowl']} has {rec['bat'].split()[-1]}'s number",
                 f"Career T20: {a['runs']} off {a['balls']} (SR {a['sr']}), out {a['outs']} time(s), {a['dotPct']}% dots." + has_overs
                 + " If the captain is reading the data, this is the change to make.", 8, "warn")
        elif a["outs"] >= 2:
            note("Matchup", f"{rec['bowl']} vs {rec['bat'].split()[-1]}: wickets, but at a cost",
                 f"Career T20: dismissed him {a['outs']} times in {a['balls']} balls, but conceded {a['runs']} (SR {a['sr']}). A gamble for a wicket." + has_overs, 6)
        elif a["sr"] >= 175 and a["outs"] == 0:
            note("Matchup", f"{rec['bat'].split()[-1]} owns {rec['bowl']}",
                 f"Career T20: {a['runs']} off {a['balls']} (SR {a['sr']}), never dismissed. The bowling side should hide him from this batter.", 7, "good")

    # ---- dismissal pattern
    wk = [b for b in inn["batters"] if b["out"]]
    if len(wk) >= 3:
        hows = defaultdict(int)
        for b in wk:
            hows[b["out"]["how"] or "?"] += 1
        top = max(hows.items(), key=lambda kv: kv[1])
        if top[1] >= 3:
            note("Pattern", f"{top[1]} of {len(wk)} wickets: {top[0].lower()}", "A recurring mode of dismissal often means a shared plan is working. Watch for the bowling side to keep it up.", 4)
        bytype = defaultdict(int)
        for b in wk:
            bytype[b["out"]["btype"] or "?"] += 1
        if bytype.get("spin", 0) >= 3 and bytype.get("spin", 0) >= len(wk) * 0.6:
            note("Pattern", "Spin is doing the damage", f"{bytype['spin']} of {len(wk)} wickets to spin. The surface is likely gripping.", 5)

    # ---- spinner matchup reading (current bowler)
    cb = ctx.get("currentBowler")
    if cb and cb.get("type") == "spin" and crease_ids:
        hands = [b["hand"] for b in inn["batters"] if b["id"] in crease_ids and b["hand"]]
        aways = [turns_away(cb.get("style"), h) for h in hands]
        if any(aways):
            note("Tactics", f"Why {cb['name']} now?", f"His stock ball ({(cb.get('style') or '').lower()}) turns away from the {'left' if hands[aways.index(True)].upper().startswith('L') else 'right'}-hander at the crease. That's a classic matchup bowling change.", 5)

    notes.sort(key=lambda n: -n["w"])
    seen = set()
    out = []
    for n in notes:
        if n["title"] in seen:
            continue
        seen.add(n["title"])
        out.append(n)
    return out[:18]


def over_expectation(self, legal, wkts, form):
    """Expected runs and P(>=1 wicket) for the next over."""
    ph = self.phase_at(legal)
    mult = form * DEPTH_FACTOR[min(wkts, 9)]
    wp = WKT_P[ph] * DEPTH_WKT[min(wkts, 9)] * self.wk_mult
    d = self.dist(ph, round(mult, 2))
    e = sum(r * p for r, p in d) * (1 - wp) + EXTRAS_PER_BALL * 0.75 * 1.0
    return {"runs": round(6 * e + 0.3, 1), "pWicket": round(1 - (1 - wp) ** 6, 2)}


Sim.over_expectation = over_expectation
del over_expectation


# --------------------------------------------------------------------------
# Captaincy: who bowls next?
# --------------------------------------------------------------------------

def _spell_len(overs_set, over):
    """Consecutive-from-one-end spell length ending at `over` (overs over, over-2, ...)."""
    n = 0
    o = over
    while o in overs_set:
        n += 1
        o -= 2
    return n


BOWLER_TEMP = 1.6
BOWLER_MIX = 0.15  # blend with uniform: captains surprise us


def predict_next_bowler(prev_balls, next_over, fmt, max_overs, candidates, crease_hands, series_bowl, h2h=None, crease_ids=None):
    """prev_balls: this innings' balls before `next_over`. candidates: [{id,name,style,type,role}].
    Returns ranked [{id,name,p,reasons}]."""
    phases = phases_for(fmt)
    quota = {"T20": 4, "ODI": 10, "T10": 2}.get(fmt, 4)
    phase = phase_of(next_over, phases)
    death_start = phases[-1][1]
    per = {}
    for b in prev_balls:
        r = per.setdefault(b["bowlId"], {"overs": set(), "legal": 0, "runs": 0, "wkts": 0, "name": b["bowl"], "type": b["btype"], "style": b["bstyle"]})
        r["overs"].add(b["over"])
        r["legal"] += 1 if b["legal"] else 0
        r["runs"] += b["bowlRuns"]
        r["wkts"] += 1 if (b["wicket"] and b["how"] != "Run out") else 0
    cands = {c["id"]: dict(c) for c in candidates}
    for bid, r in per.items():
        cands.setdefault(bid, {"id": bid, "name": r["name"], "style": r["style"], "type": r["type"], "role": "Bowler"})
    overs_left_inn = max_overs - next_over + 1
    out = []
    for bid, c in cands.items():
        r = per.get(bid, {"overs": set(), "legal": 0, "runs": 0, "wkts": 0})
        used_overs = len(r["overs"])
        left = quota - used_overs
        if left <= 0 or (next_over - 1) in r["overs"]:
            continue
        reasons = []
        sc = 0.0
        btype = c.get("type") or bowl_type(c.get("style"))
        role = (c.get("role") or "").lower()
        if not btype:
            btype = "spin" if "spin" in role else "pace"
            if used_overs == 0 and "bowler" not in role:
                continue
        if used_overs == 0 and "bowler" not in role and "allrounder" not in role:
            sc -= 2.2  # part-timer
            reasons.append("part-timer")
        elif used_overs == 0 and next_over > 4:
            sc -= 0.5
        spell = _spell_len(r["overs"], next_over - 2)
        if spell:
            if spell >= 3:
                sc -= 0.8
                reasons.append(f"already {spell} on the trot")
            else:
                sc += 1.5
                reasons.append(f"continuing spell ({spell} over{'s' if spell > 1 else ''} so far)")
        fit = {"Powerplay": {"pace": 0.7, "spin": -0.3}, "Middle": {"pace": -0.1, "spin": 0.7}, "Death": {"pace": 1.0, "spin": -0.9}}[phase][btype]
        sc += fit
        if fit >= 0.7:
            reasons.append(f"{btype} suits the {phase.lower()}")
        ser = (series_bowl or {}).get(bid)
        if ser and ser["all"]["balls"] >= 24:
            tot = ser["all"]["balls"]
            share = ser["byPhase"].get(phase, {}).get("balls", 0) / tot
            exp = next((z - a + 1 for n, a, z in phases if n == phase), 5) / max_overs
            sc += 1.6 * (share - exp)
            if share - exp > 0.15:
                reasons.append(f"bowls {round(100 * share)}% of his overs in the {phase.lower()} this series")
            death_share = ser["byPhase"].get("Death", {}).get("balls", 0) / tot
            if phase != "Death" and death_share > 0.35 and left <= 2 and next_over < death_start:
                sc -= 1.0
                reasons.append("likely being saved for the death")
        if used_overs and left * 2 - 1 >= overs_left_inn:
            sc += 1.6
            reasons.append(f"{left} overs left: has to bowl almost every other over")
        if r["legal"] >= 6:
            rpo = 6 * r["runs"] / r["legal"]
            sc += -0.35 * (rpo - 9) / 3
            if rpo >= 12:
                reasons.append(f"expensive today ({rpo:.1f} rpo)")
            elif rpo <= 7:
                reasons.append(f"economical today ({rpo:.1f} rpo)")
        if r["wkts"]:
            sc += 0.25 * r["wkts"]
            reasons.append(f"{r['wkts']} wicket{'s' if r['wkts'] > 1 else ''} today")
        if btype == "spin":
            away = [turns_away(c.get("style"), h) for h in crease_hands]
            n_away = sum(1 for a in away if a)
            if n_away:
                sc += 0.35 * n_away
                reasons.append("turns away from " + ("both batters" if n_away == 2 else "a batter at the crease"))
        for rec in (h2h or []):
            if not rec or rec["bowlId"] != bid or rec["batId"] not in (crease_ids or []):
                continue
            a = rec["all"]
            w = min(a["balls"], 30) / 30
            edge = max(-0.6, min(0.6, (130 - a["sr"]) / 100)) * w + 0.25 * min(a["outs"], 3)
            sc += edge
            if edge >= 0.35:
                reasons.append(f"career edge over {rec['bat'].split()[-1]} ({a['runs']} off {a['balls']}, {a['outs']} out)")
            elif edge <= -0.35:
                reasons.append(f"{rec['bat'].split()[-1]} has his measure ({a['runs']} off {a['balls']})")
        out.append({"id": bid, "name": c["name"], "type": btype, "score": sc, "reasons": reasons, "oversLeft": left})
    if not out:
        return []
    m = max(o["score"] for o in out)
    z = sum(math.exp((o["score"] - m) / BOWLER_TEMP) for o in out)
    for o in out:
        o["p"] = round((1 - BOWLER_MIX) * math.exp((o["score"] - m) / BOWLER_TEMP) / z + BOWLER_MIX / len(out), 3)
        del o["score"]
    out.sort(key=lambda o: -o["p"])
    return out


def captaincy_log(inn_balls, fmt, max_overs, candidates, hands_by_id, series_bowl, sim):
    """For each completed over: predicted bowler vs actual, and how the over went vs expectation."""
    by_over = defaultdict(list)
    for b in inn_balls:
        by_over[b["over"]].append(b)
    log = []
    prev = []
    for ov in sorted(by_over):
        bl = by_over[ov]
        if ov >= 2:
            # batters at the crease at the start of the over
            hands = []
            for x in bl[:1]:
                if x.get("hand"):
                    hands.append(x["hand"])
            preds = predict_next_bowler(prev, ov, fmt, max_overs, candidates, hands, series_bowl)
            actual = bl[0]["bowlId"]
            rank = next((i for i, p in enumerate(preds) if p["id"] == actual), None)
            runs = sum(b["total"] for b in bl)
            wk = sum(1 for b in bl if b["wicket"])
            legal = sum(1 for b in prev if b["legal"])
            wk_before = sum(1 for b in prev if b["wicket"])
            exp = sim.over_expectation(legal, wk_before, 1.0)["runs"]
            verdict = "Textbook" if rank == 0 else ("Plausible" if rank is not None and rank <= 2 else "Surprise")
            log.append({"over": ov, "bowler": bl[0]["bowl"], "predicted": preds[0]["name"] if preds else None,
                        "pActual": preds[rank]["p"] if rank is not None else 0, "verdict": verdict,
                        "runs": runs, "wkts": wk, "expRuns": exp,
                        "outcome": "won the over" if (wk or runs <= exp - 3) else ("lost the over" if runs >= exp + 4 else "par over")})
        prev.extend(bl)
    return log


# --------------------------------------------------------------------------
# Pressure index (on the batting side, 0-100)
# --------------------------------------------------------------------------

def pressure_series(inn_balls, max_overs, target=None, par=None):
    out = []
    legal_seq = []
    runs = 0
    since_b = 0
    legal_n = 0
    for b in inn_balls:
        runs += b["total"]
        if b["legal"]:
            legal_n += 1
            legal_seq.append(b)
            since_b = 0 if (b["four"] or b["six"]) else since_b + 1
        elif b["four"] or b["six"]:
            since_b = 0
        if b["legal"] and legal_n % 6 == 0 or b is inn_balls[-1]:
            win = legal_seq[-12:]
            dots = sum(1 for x in win if x["dot"]) / max(len(win), 1)
            wk18 = sum(1 for x in legal_seq[-18:] if x["wicket"])
            comp = {
                "dots": max(-10, min(30, 30 * (dots - 0.33) / 0.33)),
                "drought": 22 * min(since_b, 18) / 18,
                "wickets": min(30, 14 * wk18),
            }
            if target and legal_n < max_overs * 6:
                need = target - runs
                rrr = 6 * need / max(max_overs * 6 - legal_n, 1)
                crr = 6 * runs / max(legal_n, 1)
                comp["rate"] = max(-12, min(30, 3.5 * (rrr - crr)))
            elif par:
                exp_now = par * legal_n / (max_overs * 6)
                comp["rate"] = max(-12, min(20, (exp_now - runs) / max(par, 1) * 120))
            else:
                comp["rate"] = 0
            val = max(0, min(100, 25 + sum(comp.values())))
            out.append({"over": round(legal_n / 6, 2), "p": round(val), "c": {k: round(v) for k, v in comp.items()}})
    return out
