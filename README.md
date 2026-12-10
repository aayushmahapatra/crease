# CREASE: live cricket analytics

```
python3 cricket-live/serve.py        # http://localhost:8326
```

Opens on India vs West Indies, 5th T20I (Cricbuzz id 151602). Paste any Cricbuzz match id (the number in a
`cricbuzz.com/live-cricket-scores/<id>/...` URL) or pick from the dropdown. Refreshes every 15 s while live.

**Replay**: `?id=151598&at=2:13` rewinds a match to innings 2, over 13. You can also use the Replay controls in the header.

## What it shows
- Win probability: a Monte Carlo ball-by-ball simulation calibrated so the median innings = venue par (`VENUE_PAR`
  in serve.py, override with `&par=210`). Adjusts for wickets in hand, scoring form so far and chase pressure.
- Worm, Manhattan, phase splits (powerplay / middle / death) vs par.
- At the crease: wagon wheel, SR vs pace/spin, SR by length, false-shot %, off/leg split, series form.
- Bowling: economy, dot %, quota left, speed, and the length that is leaking runs. Line and length heatmap, plus variations used.
- Analyst notes: rule-based reads on matchups, bowling resources, momentum, weaknesses and dismissal patterns.
- Tactics feed: bowling changes, field settings, plans and reviews taken from the commentary.
- Series form: earlier games in the same series, aggregated ball by ball.

- Captain's call: predicts who bowls the next over and why (spell, phase fit, series role, quota, matchups),
  then grades each actual call as Textbook / Plausible / Surprise and says whether that over was won or lost.
  On the first four T20Is it had the right bowler first 38% of the time and in its top 3 70% of the time.
- Pressure index (0-100) on the batting side, built from recent dots, balls since a boundary, recent wickets
  and the gap between the required rate and par.
- Pitch map per bowler, a venue panel (Cricbuzz venue stats and pitch report), and T20I career and recent form
  for every player in the XI.
- Dew setting in the header (none / some / heavy). It boosts the chasing side in the win model.
- Call the over: predict the runs band and whether a wicket falls before each over, scored against the model.
  In replay, use "+1 over" to play through a finished match.
- AI analyst (Claude Opus 5.5) gives an over-by-over read of the game and answers your questions. It needs:
  ```
  pip install anthropic
  export ANTHROPIC_API_KEY=sk-ant-...
  ```

## Career head-to-heads (Cricsheet)
Every men's T20I and IPL ball-by-ball meeting between the two XIs comes from [Cricsheet](https://cricsheet.org)
(about 4,900 games). It feeds the "Career vs this attack" chips in the crease card, the Head-to-head lab tab, the matchup
analyst notes, the pre-match duels, and a matchup term in the next-bowler model. Cricbuzz and Cricsheet name players
differently, so `h2h.py` matches players on surname, first initial and national team. To refresh after new games:
```
cd cricket-live/data/cricsheet/zips
curl -O https://cricsheet.org/downloads/t20s_json.zip -O https://cricsheet.org/downloads/ipl_json.zip
cd ../../.. && python3 build_h2h.py
```
The index includes the earlier games in this series. In a replay of an old match, the career numbers also include
that match itself.

## Phone / second screen
The server listens on your network and prints the address to open on your phone, e.g. `http://192.168.0.106:8326`.
Your phone needs to be on the same Wi-Fi. A narrow screen gets a compact layout with a sticky score bar.
Use `HOST=127.0.0.1 python3 cricket-live/serve.py` to keep it on this Mac only.

## Caveats
- Data comes from Cricbuzz's unofficial match-center JSON (`/api/mcenter/...`). If Cricbuzz changes it, `serve.py` needs updating.
- Length, line, shot and zone are read from the commentary text. About 75% of balls get a length tag, so treat them as indicative.
- The win-probability model is a transparent heuristic, not a trained model. It doesn't know about dew, team strength or individual batters.
