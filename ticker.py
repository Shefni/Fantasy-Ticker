"""
Fantasy football ticker.

  py ticker.py          live: reads config.json and your three ESPN leagues
  py ticker.py --demo   demo: fake plays so you can preview alerts and touchdowns

Keep this file, ticker.html and config.json in the same folder.
Nothing here is sent anywhere except to ESPN (to read your leagues) and to
your own browser on this computer (127.0.0.1).
"""
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import webbrowser


def _ssl_context():
    """Security certificates for web requests. The Mac app has no system certificates of its own,
    so use the bundle that comes with the 'certifi' package (the same one the ESPN reader uses)."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


SSL_CTX = _ssl_context()
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:  # team names can contain symbols the Windows console cannot show
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

HERE = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)   # when packaged, the bundled files are unpacked here
# where your own files (teams, settings) live: next to this file, or in the app's data folder when installed
DATA = Path(os.environ.get("TICKER_DATA") or HERE)
try:
    DATA.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
CONFIG_FILE = DATA / "config.json"
ARGS = sys.argv[1:]
DEMO = "--demo" in ARGS
NO_OPEN = "--no-open" in ARGS


def arg_value(name, default):
    for a in ARGS:
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


PORT = int(arg_value("--port", 8765))

# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------


def season_year():
    """The NFL season we are in (January and February still belong to the season before)."""
    d = datetime.date.today()
    return d.year if d.month >= 3 else d.year - 1


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


SETTINGS_FILE = DATA / "settings.json"
SETTINGS = {"delay_seconds": 30, "poll_seconds": 15, "scale": 0.8, "opacity": 0.8, "muted": False}
if DEMO:
    SETTINGS["delay_seconds"] = int(arg_value("--delay", 0))
    SETTINGS["poll_seconds"] = 2
else:
    SETTINGS.update(read_json(SETTINGS_FILE, {}))

LOCK = threading.Lock()
HISTORY = []  # snapshots: {"ts", "week", "matchups"}
EVENTS = []  # events: {"id", "ts", ...}
STATUS = {"error": "Starting...", "last_ok": 0.0}
NEXT_ID = [1]
PREV = {}  # (league index, player id) -> last seen numbers
PREV_WIN = {}  # league index -> last win %
TREND = {}     # league index -> [(time, my win %)] for the little up/down arrow
TREND_WINDOW = 20 if DEMO else 180   # seconds to look back (the demo runs fast)
BIG_PLAY_YARDS = 40   # a single play of at least this many yards gets the BIG PLAY look
LAST_WEEK = {}  # league index -> week number seen last poll


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + str(msg), flush=True)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def num(x, default=0.0):
    try:
        return float(x)
    except Exception:
        return default


def clean(d):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            try:
                out[str(k)] = float(v)
            except Exception:
                pass
    return out


def team_name(t):
    return getattr(t, "team_name", None) or "BYE"


def record_str(t):
    """"7-3" (or "7-3-1" with ties) from the team's season record, or "" if ESPN gave none."""
    w, l = getattr(t, "wins", None), getattr(t, "losses", None)
    if not isinstance(w, int) or not isinstance(l, int):
        return ""
    t_ = getattr(t, "ties", 0)
    return "%d-%d-%d" % (w, l, t_) if isinstance(t_, int) and t_ else "%d-%d" % (w, l)


def is_starter(p):
    return str(getattr(p, "slot_position", "BE")).upper() not in ("BE", "IR", "")


# How far along each NFL game is (0 = not started, 1 = over), from ESPN's public
# scoreboard. This is what makes the projected totals move as games are played.
NFL_PROGRESS = {}
GAME_INFO = {}  # team abbreviation -> "CHI 26-17 3:58 3rd" / "@BUF Fri 3:20 AM" / "GB 26-13 Final" (as ESPN's app shows it)
BALL_NOW = {}  # team abbreviation -> True for teams whose offense is on the field right now
RZ_NOW = {}  # team abbreviation -> "1st & Goal at DAL 7" for teams that have the ball in the red zone right now
SCORES_PREV = {}     # NFL team -> points last time we looked (to notice that a team just scored)
SCORE_PENDING = {}   # NFL team -> True: it just scored a touchdown and the extra point / 2-point try is still to come
SCORE_DONE = {}      # NFL team -> True: its scoring play is over, so it is no longer "on the field" until the ball changes hands
FIELD_HIST = []  # (time, {teams with the ball}, {teams in the red zone}) - so the lineup view follows the stream delay like everything else
_PROGRESS_AT = [0.0]
_PROGRESS_WARN = [0.0]
_ABBR = {"WAS": "WSH", "JAC": "JAX", "LA": "LAR", "OAK": "LV", "SD": "LAC", "STL": "LAR"}


def norm_team(ab):
    ab = str(ab or "").upper().strip()
    return _ABBR.get(ab, ab)


GAME_OPP = {}   # NFL team -> the team it plays this week (lets a D/ST light up while its defense is on the field)


def refresh_progress():
    import urllib.request
    url = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = {}
    rz = {}
    info = {}
    ball = {}
    scores = {}
    for ev in data.get("events", []) or []:
        st = ev.get("status", {}) or {}
        typ = st.get("type", {}) or {}
        state = typ.get("state")
        if state == "post":
            frac = 1.0
        elif state == "pre":
            frac = 0.0
        else:
            period = int(num(st.get("period"), 1))
            clock = num(st.get("clock"), 0.0)
            if "HALF" in str(typ.get("name", "")).upper():
                frac = 0.5
            elif period > 4:
                frac = 0.99
            else:
                frac = ((period - 1) * 900 + (900 - clock)) / 3600.0
            frac = min(max(frac, 0.0), 0.99)
        for comp in ev.get("competitions", []) or []:
            for c in comp.get("competitors", []) or []:
                ab = norm_team((c.get("team", {}) or {}).get("abbreviation"))
                if ab:
                    out[ab] = frac
                    if state == "in":
                        try:
                            scores[ab] = int(float(c.get("score")))
                        except Exception:
                            pass
            cab = [norm_team(((c.get("team", {}) or {}).get("abbreviation"))) for c in (comp.get("competitors", []) or [])]
            if len(cab) == 2 and all(cab):
                GAME_OPP[cab[0]], GAME_OPP[cab[1]] = cab[1], cab[0]
            try:
                info.update(game_texts(ev, comp, state, st))
            except Exception:
                pass
            # which team has the ball inside the 20 right now
            sit = comp.get("situation", {}) or {}
            poss = str(sit.get("possession") or "")
            if state == "in" and poss:
                for c in comp.get("competitors", []) or []:
                    tm = c.get("team", {}) or {}
                    if poss in (str(c.get("id") or ""), str(tm.get("id") or "")):
                        ab = norm_team(tm.get("abbreviation"))
                        if ab:
                            ball[ab] = True
                            if sit.get("isRedZone"):
                                rz[ab] = str(sit.get("downDistanceText") or sit.get("shortDownDistanceText") or "")
    return out, rz, info, ball, scores


def game_texts(ev, comp, state, st):
    """The little game line ESPN's app shows under a player: opponent, score and clock, or kickoff time."""
    cs = comp.get("competitors", []) or []
    if len(cs) != 2:
        return {}
    ab = [norm_team((c.get("team", {}) or {}).get("abbreviation")) for c in cs]
    out = {}
    for k in (0, 1):
        me, opp = cs[k], cs[1 - k]
        away = str(me.get("homeAway", "")).lower() == "away"
        if state == "pre":
            when = ""
            try:
                dt = datetime.datetime.strptime(str(ev.get("date", ""))[:16], "%Y-%m-%dT%H:%M")
                dt = dt.replace(tzinfo=datetime.timezone.utc).astimezone()
                when = dt.strftime("%a ") + str(int(dt.strftime("%I"))) + dt.strftime(":%M %p")
            except Exception:
                pass
            text = ("@" if away else "") + ab[1 - k] + (" " + when if when else "")
        else:
            score = "%s-%s" % (str(me.get("score", "0")).split(".")[0], str(opp.get("score", "0")).split(".")[0])
            text = ("@" if away else "") + ab[1 - k] + " " + score
            if state == "post":
                text += " Final"
            else:
                typ = st.get("type", {}) or {}
                period = int(num(st.get("period"), 1))
                if "HALF" in str(typ.get("name", "")).upper():
                    text += " Half"
                else:
                    text += " " + str(st.get("displayClock") or "") + " " + ({1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(period, "OT"))
        if ab[k]:
            out[ab[k]] = text.strip()
    return out


def on_team_score(ab, delta):
    """A team's score went up by delta. A touchdown alone (6) leaves the extra point / 2-point try to come, so its
    box stays as it is; any other score (field goal, extra point, 2-pointer, a touchdown with the try already done) ends it."""
    if delta == 6:
        SCORE_PENDING[ab] = True
    elif delta > 0:
        SCORE_PENDING.pop(ab, None)
        SCORE_DONE[ab] = True


def settle_holds(rz, ball):
    """Forget the score flags of teams that no longer have the ball, and take a team whose scoring play is over
    out of the red zone / on-the-field lists (it is not there anymore)."""
    for d in (SCORE_PENDING, SCORE_DONE):
        for ab in [a for a in d if a not in ball]:
            d.pop(ab, None)
    for ab in list(SCORE_DONE):
        rz.pop(ab, None)
        ball.pop(ab, None)


def rz_alert_ok(ab, text):
    """No red-zone alert for a team that just scored (its extra point or 2-point try is not a new trip to the red zone)."""
    if ab in SCORE_PENDING or ab in SCORE_DONE:
        return False
    t = str(text or "").lower()
    return bool(t) and not re.search(r"\b(pat|2-?pt|two[- ]point|conversion|extra point)\b", t)


def note_field():
    """Remember who has the ball right now, stamped with the time, for the delayed lineup view."""
    now = time.time()
    FIELD_HIST.append((now, dict(BALL_NOW), dict(RZ_NOW)))
    while len(FIELD_HIST) > 2 and FIELD_HIST[1][0] < now - 400:
        FIELD_HIST.pop(0)


def field_at(t):
    """(ball, red zone) as they were at time t."""
    pick = None
    for h in FIELD_HIST:
        if h[0] <= t:
            pick = h
        else:
            break
    if pick is None:
        pick = FIELD_HIST[0] if FIELD_HIST else (0, {}, {})
    return pick[1], pick[2]


def field_for(p, ball, rz):
    """0 = nothing, 1 = yellow (on the field), 2 = red (red zone). A player: his offense has the ball.
    A D/ST: its defense is on the field (the other team has the ball); red when that team is in the red zone."""
    if p.get("fo"):
        t = p.get("team")
    elif p.get("fd"):
        t = GAME_OPP.get(p.get("team"))
    else:
        return 0
    return 2 if t in rz else (1 if t in ball else 0)


def with_field(matchups, t):
    """Copy of the matchups with each player's yellow / red box worked out for time t."""
    ball, rz = field_at(t)
    out = []
    for m in matchups:
        r = m.get("roster") if isinstance(m, dict) else None
        if not r:
            out.append(m)
            continue
        m2 = dict(m)
        m2["roster"] = {side: [dict(p, field=field_for(p, ball, rz)) for p in r.get(side, [])] for side in ("mine", "opp")}
        out.append(m2)
    return out


def maybe_refresh_progress(force=False):
    if DEMO or time.time() - _PROGRESS_AT[0] < (0 if force else 4):
        return
    _PROGRESS_AT[0] = time.time()
    try:
        got, rz, info, ball, scores = refresh_progress()
        for ab, sc in scores.items():
            if ab in SCORES_PREV and sc > SCORES_PREV[ab]:
                on_team_score(ab, sc - SCORES_PREV[ab])
            SCORES_PREV[ab] = sc
        settle_holds(rz, ball)
        # swap the new values in without ever leaving a dictionary empty (the other thread may be reading it)
        for d, new in ((RZ_NOW, rz), (BALL_NOW, ball), (GAME_INFO, info)):
            for k in [k for k in d if k not in new]:
                d.pop(k, None)
            d.update(new)
        note_field()
        if got:
            first = not NFL_PROGRESS
            NFL_PROGRESS.update(got)
            if first:
                log("Game clocks loaded for %d teams - projections will move during games." % len(got))
    except Exception as e:
        # say it once in a while, not every few seconds
        if time.time() - _PROGRESS_WARN[0] > 300:
            _PROGRESS_WARN[0] = time.time()
            log("Could not read game clocks (%s) - using the simpler estimate." % e)


def kickoff_progress(p):
    """How far into his game a player is, from the kickoff time alone (about 3 h 05 for a game).
    Used only when the live game clock cannot be read, so projections still move during games."""
    gd = getattr(p, "game_date", None)
    if not gd:
        return None
    try:
        import datetime as _dt
        el = (_dt.datetime.now() - gd).total_seconds()
    except Exception:
        return None
    if el <= 0:
        return 0.0
    return min(el / (185 * 60.0), 0.99)


def remaining(p):
    """Projected points a starter still has to score this week."""
    proj = max(num(getattr(p, "projected_points", 0)), 0.0)
    pts = num(getattr(p, "points", 0))
    # a player ruled out (e.g. hurt mid-game) will not score any more: ESPN counts him as done
    if str(getattr(p, "injuryStatus", "") or "").upper() in ("OUT", "INJURY_RESERVE", "SUSPENSION", "SUSPENDED"):
        return 0.0
    frac = NFL_PROGRESS.get(norm_team(getattr(p, "proTeam", "")))
    if frac is not None:
        pos = (str(getattr(p, "position", "")) + " " + str(getattr(p, "slot_position", ""))).upper()
        if "D/ST" in pos or "DST" in pos:
            # ESPN blends a defense's projection with what it has so far (points
            # allowed swing a lot), so early points do not all carry over.
            return (1.0 - frac) * (proj - pts)
        return proj * (1.0 - frac)
    prog = None
    gp = getattr(p, "game_played", None)
    if gp is not None:
        g = num(gp, -1)
        if g >= 0:
            prog = g / 100.0 if g > 1.0 else g
    if prog is not None and prog < 1.0:
        kp = kickoff_progress(p)
        if kp is not None:
            prog = kp
    if prog is None or (prog == 0 and pts != 0):
        if pts == 0:
            prog = 0.0
        elif proj > 0:
            prog = min(1.0, pts / proj)
        else:
            prog = 1.0
    prog = min(max(prog, 0.0), 1.0)
    return proj * (1.0 - prog)


def phi(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


WIN_SPREAD = 0.333


def win_percent(my_score, opp_score, my_rem, opp_rem, my_var, opp_var):
    """Our own win-chance estimate (ESPN's number is not available)."""
    if my_rem + opp_rem < 0.05 and (my_score + opp_score) > 0:
        if my_score > opp_score:
            return 100
        return 0 if my_score < opp_score else 50
    diff = (my_score + my_rem) - (opp_score + opp_rem)
    # Spread fitted to ESPN's own Win Prob (12 side-by-side comparisons during live
    # games, all within about 1 point): one third of the points still to be scored.
    # It shrinks to nothing as the games end.
    sd = max(WIN_SPREAD * max(my_rem + opp_rem, 0.0), 2.0)
    return min(99, max(1, int(round(phi(diff / sd) * 100))))


OUT_STATUSES = ("OUT", "INJURY_RESERVE", "SUSPENSION", "SUSPENDED")


def is_out(p):
    return str(getattr(p, "injuryStatus", "") or "").upper() in OUT_STATUSES


def to_play(p):
    """True if this starter still has football left to play this week."""
    if is_out(p):
        return False
    frac = NFL_PROGRESS.get(norm_team(getattr(p, "proTeam", "")))
    if frac is not None:
        return frac < 1.0
    if NFL_PROGRESS and getattr(p, "proTeam", ""):
        return False  # his team is not in this week's schedule (bye)
    gp = num(getattr(p, "game_played", 0), 0.0)
    gp = gp / 100.0 if gp > 1.0 else gp
    return gp < 1.0


def left_count(lineup):
    return sum(1 for p in lineup if is_starter(p) and to_play(p))


MEDIAN_DEFAULT = {"Red Zone Raiders": 6}  # demo only: team name -> how many top scorers of the week get the median win


def team_totals(game):
    out = []
    for side in ("home", "away"):
        t = getattr(game, side + "_team", None)
        if not getattr(t, "team_name", None):
            continue  # bye
        rem, _ = side_calc(getattr(game, side + "_lineup", None) or [])
        out.append((t.team_name, num(getattr(game, side + "_score", 0)), rem))
    return out


def median_percent(games, my_name, top_n, sims=4000):
    """Chance (0-100) that my team finishes in the top `top_n` scorers of the league this week."""
    teams = []
    for g in games or []:
        teams.extend(team_totals(g))
    idx = next((i for i, t in enumerate(teams) if t[0] == my_name), None)
    if idx is None or len(teams) <= top_n:
        return None
    means = [t[1] + t[2] for t in teams]
    sds = [max(0.47 * t[2], 1.4) if t[2] > 0.05 else 0.0 for t in teams]
    if all(t[2] <= 0.05 for t in teams):
        better = sum(1 for i, t in enumerate(teams) if i != idx and t[1] > teams[idx][1])
        return 100 if better < top_n else 0
    hit = 0
    for _ in range(sims):
        vals = [m + (random.gauss(0.0, sd) if sd else 0.0) for m, sd in zip(means, sds)]
        me = vals[idx]
        if sum(1 for i, v in enumerate(vals) if i != idx and v > me) < top_n:
            hit += 1
    return min(99, max(1, int(round(100.0 * hit / sims))))


def short_name(n):
    """"Patrick Mahomes" -> "P. Mahomes" (team defenses keep their name), like ESPN's app."""
    n = str(n or "").strip()
    w = n.split()
    if len(w) < 2 or "D/ST" in n.upper():
        return n
    return w[0][0] + ". " + " ".join(w[1:])


def stat_line(bd, pos):
    """The stat line ESPN's app shows for a player, e.g. '18/27, 245 YD, 2 TD' or '12 CAR, 58 YD, 1 TD'. Only uses what ESPN sent."""
    def g(*keys):
        for k in keys:
            if k in bd:
                return bd[k]
        return 0.0

    def has(*keys):
        return any(k in bd for k in keys)

    def n(x):
        return str(int(round(x)))

    pos = str(pos or "").upper()
    parts = []
    if pos in ("D/ST", "DST"):
        for key, lab in (("defensiveSacks", "SCK"), ("defensiveInterceptions", "INT"), ("defensiveFumbles", "FR"),
                         ("defensiveSafeties", "SAF"), ("defensiveBlockedKicks", "BLK")):
            if g(key) > 0:
                parts.append("%s %s" % (n(g(key)), lab))
        tds = g("defensiveTouchdowns") + g("interceptionReturnTouchdowns") + g("fumbleReturnTouchdowns") + g("kickoffReturnTouchdowns") + g("puntReturnTouchdowns")
        if tds > 0:
            parts.append("%s TD" % n(tds))
        if has("defensivePointsAllowed"):
            parts.append("%s PA" % n(g("defensivePointsAllowed")))
        return ", ".join(parts[:4])
    if pos == "K":
        made = g("madeFieldGoals") or (g("madeFieldGoalsFromUnder40") + g("madeFieldGoalsFrom40To49") + g("madeFieldGoalsFrom50Plus"))
        miss = g("missedFieldGoals")
        att = g("attemptedFieldGoals") or (made + miss)
        if att > 0 or made > 0:
            parts.append(("%s/%s FG" % (n(made), n(att))) if att else ("%s FG" % n(made)))
        xm, xmiss = g("madeExtraPoints"), g("missedExtraPoints")
        xa = g("attemptedExtraPoints") or (xm + xmiss)
        if xa > 0 or xm > 0:
            parts.append(("%s/%s XP" % (n(xm), n(xa))) if xa else ("%s XP" % n(xm)))
        return ", ".join(parts)
    groups = []   # each group is one run of numbers; groups are set apart with a bar
    if pos == "QB":
        comp, att, yds, td, ints = g("passingCompletions"), g("passingAttempts"), g("passingYards"), g("passingTouchdowns"), g("passingInterceptions")
        seg = []
        if att > 0:
            seg.append("%s/%s" % (n(comp), n(att)))
        if yds or att > 0 or comp > 0:
            seg.append("%s YD" % n(yds))
        if td > 0:
            seg.append("%s TD" % n(td))
        if ints > 0:
            seg.append("%s INT" % n(ints))
        if seg:
            groups.append(seg)
    rcar, ryd, rtd = g("rushingAttempts"), g("rushingYards"), g("rushingTouchdowns")
    if rcar > 0 or ryd != 0 or rtd > 0:
        seg = []
        if pos != "QB" and rcar > 0:
            seg += ["%s CAR" % n(rcar), "%s YD" % n(ryd)]
            if rtd > 0:
                seg.append("%s TD" % n(rtd))
        else:
            seg.append("%s RUSH YD" % n(ryd))
            if rtd > 0:
                seg.append("%s TD" % n(rtd))
        groups.append(seg)
    rec, ryds, rectd = g("receivingReceptions"), g("receivingYards"), g("receivingTouchdowns")
    if rec > 0 or ryds != 0 or rectd > 0:
        seg = ["%s REC" % n(rec), "%s YD" % n(ryds)]
        if rectd > 0:
            seg.append("%s TD" % n(rectd))
        groups.append(seg)
    ret = g("kickoffReturnTouchdowns") + g("puntReturnTouchdowns")
    if ret > 0:
        groups.append(["%s RET TD" % n(ret)])
    fl = g("lostFumbles")
    if fl > 0:
        groups.append(["%s FUM" % n(fl)])
    return " | ".join(", ".join(x) for x in groups)


def peek_row(p):
    """One line of the lineup view (press Ctrl+Alt+P): who, game, points so far, projected points."""
    pts = num(getattr(p, "points", 0))
    orig = max(num(getattr(p, "projected_points", 0)), 0.0)
    team = norm_team(getattr(p, "proTeam", ""))
    frac = NFL_PROGRESS.get(team)
    gp = num(getattr(p, "game_played", 0), 0.0)
    began = (frac > 0) if frac is not None else (abs(pts) > 0 or gp > 0 or (kickoff_progress(p) or 0) > 0)
    final = (frac is not None and frac >= 1.0) or (frac is None and gp >= 100)
    began = began or final
    rem = remaining(p)
    status = str(getattr(p, "injuryStatus", "") or "").upper()
    slot = str(getattr(p, "slot_position", "") or "").upper()
    pos = str(getattr(p, "position", "") or "").upper()
    if "/" in slot and "D/ST" not in slot:
        slot = "FLX"
    elif slot == "FLEX":
        slot = "FLX"
    elif slot in ("OP", "SUPERFLEX", "SUPER_FLEX", "Q/W/R/T"):
        slot = "SFLX"   # super flex (a quarterback may go here)
    elif slot in ("DST", "D/ST"):
        slot = "D/ST"
    inj = {"QUESTIONABLE": "Q", "DOUBTFUL": "D", "OUT": "O", "INJURY_RESERVE": "IR", "SUSPENSION": "S", "SUSPENDED": "S"}.get(status, "")
    proj = round(pts + rem, 1)
    arrow = 0
    if began and not final:
        arrow = 1 if proj > orig + 0.05 else (-1 if proj < orig - 0.05 else 0)
    # whether his offense can light up (defenses never do, nor players whose game is over); the yellow / red itself is added
    # when the state is served, so it follows the stream delay
    fo = slot != "D/ST" and pos not in ("D/ST", "DST") and not final
    return {
        "slot": slot or pos, "name": short_name(getattr(p, "name", "")), "pid": getattr(p, "playerId", None), "team": team,
        "info": GAME_INFO.get(team, ""), "pts": round(pts, 2) if began else None,
        "proj": round(orig, 1) if final else proj,   # finished: his original projection stays under his points
        "live": bool(began and not final), "inj": inj, "arrow": arrow, "field": 0, "fo": bool(fo),
        "fd": bool((slot == "D/ST" or pos in ("D/ST", "DST")) and not final),
        "stats": (stat_line(clean(getattr(p, "breakdown", {})), pos or slot) or ("No stats" if pos not in ("D/ST", "DST") else "")) if began else "",
    }


def side_calc(lineup):
    rem = 0.0
    var = 0.0
    for p in lineup:
        if is_starter(p):
            r = remaining(p)
            rem += r
            var += (0.5 * r) ** 2
    return rem, var


# --------------------------------------------------------------------------
# turning stat changes into words
# --------------------------------------------------------------------------

LABELS = {
    "passingYards": "passing yards",
    "passingTouchdowns": "passing TD",
    "passingInterceptions": "interception thrown",
    "passing2PtConversions": "2-pt conversion",
    "rushingYards": "rushing yards",
    "rushingTouchdowns": "rushing TD",
    "rushing2PtConversions": "2-pt conversion",
    "receivingYards": "receiving yards",
    "receivingReceptions": "reception",
    "receivingTouchdowns": "receiving TD",
    "receiving2PtConversions": "2-pt conversion",
    "lostFumbles": "fumble lost",
    "fumbles": "fumble",
    "defensiveSacks": "sack",
    "defensiveInterceptions": "interception",
    "defensiveFumbles": "fumble recovery",
    "defensiveTouchdowns": "defensive TD",
    "defensiveBlockedKicks": "blocked kick",
    "defensiveSafeties": "safety",
    "kickoffReturnTouchdowns": "kick return TD",
    "puntReturnTouchdowns": "punt return TD",
    "defensivePointsAllowed": "points allowed",
}
PLURAL = ("reception", "sack", "interception", "fumble lost", "fumble recovery", "blocked kick", "safety")


def humanize(key):
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    s = re.sub(r"([A-Za-z])(\d)", r"\1 \2", s)
    return s.lower()


def fmt_amount(x):
    x = round(x, 2)
    return str(int(x)) if x == int(x) else str(x)


def describe(old_bd, new_bd, old_pb, new_pb):
    """Returns (text, is_touchdown) describing what changed for one player."""
    keys = [k for k in set(new_pb) | set(old_pb) if abs(new_pb.get(k, 0) - old_pb.get(k, 0)) > 0.004]
    if not keys:
        keys = [k for k in set(new_bd) | set(old_bd) if abs(new_bd.get(k, 0) - old_bd.get(k, 0)) > 0.004]
    td = False
    for k in keys:
        if "touchdown" in k.lower() and (
            new_bd.get(k, 0) - old_bd.get(k, 0) > 0 or new_pb.get(k, 0) - old_pb.get(k, 0) > 0
        ):
            td = True
    keys.sort(key=lambda k: (0 if "touchdown" in k.lower() else 1, -abs(new_pb.get(k, 0) - old_pb.get(k, 0))))
    parts = []
    for k in keys[:3]:
        raw = new_bd.get(k, 0) - old_bd.get(k, 0)
        label = LABELS.get(k) or humanize(k)
        if raw == 0 or (abs(raw) == 1 and raw > 0 and "yard" not in label):
            parts.append(label)
        else:
            shown = label + ("s" if abs(raw) != 1 and label in PLURAL else "")
            parts.append(("-" if raw < 0 else "") + fmt_amount(abs(raw)) + " " + shown)
    return (", ".join(parts) if parts else "scoring play"), td


def no_gain(old_bd, new_bd, old_pb, new_pb):
    """A play that happened but earned nothing: points were scored AND lost on it and they cancel out
    (e.g. a 10-yard catch in PPR, +2.0, and a lost fumble, -2.0). Returns the words describing the play, or ''."""
    ch = [new_pb.get(k, 0) - old_pb.get(k, 0) for k in set(new_pb) | set(old_pb)]
    ch = [c for c in ch if abs(c) > 0.004]
    if not (any(c > 0 for c in ch) and any(c < 0 for c in ch)):
        return ""
    return describe(old_bd, new_bd, old_pb, new_pb)[0]


def combine_stacks(found):
    """A quarterback and his pass catcher (RB/WR/TE, same NFL team) on the same fantasy team who both score on the
    same play become ONE event, shown as a combined touchdown (or a combined alert when it is not a touchdown)."""
    plays = [e for e in found if e.get("kind") == "play" and e["delta"] > 0]
    used, out = set(), []
    for qb in plays:
        if qb["pos"] != "QB" or not qb.get("_pass") or id(qb) in used:
            continue
        for r in plays:
            if id(r) in used or r is qb or r["pos"] not in ("RB", "WR", "TE") or not qb["team"] or r["team"] != qb["team"]:
                continue
            if bool(r["td"]) != bool(qb["td"]) or not r.get("_catch"):
                continue
            used.add(id(qb)); used.add(id(r))
            yd = max(qb.get("yd", 0), r.get("yd", 0))
            ev = dict(qb)
            ev.update({
                "name2": r["name"], "pos2": r["pos"], "pid2": r["pid"], "d1": qb["delta"], "d2": r["delta"],
                "delta": round(qb["delta"] + r["delta"], 2),
                "total": round(qb["total"] + r["total"], 2),
                "desc": ("%d-yard " % yd if yd else "") + ("touchdown pass" if qb["td"] else "completion"),
                "td": bool(qb["td"]), "stack": True,
            })
            if yd >= BIG_PLAY_YARDS:
                ev["big"] = int(yd)
            else:
                ev.pop("big", None)
            out.append((qb, ev))
            break
    if not out:
        return found
    repl = {id(a): b for a, b in out}
    gone = {id(r) for r in plays if id(r) in used} - set(repl)
    return [repl.get(id(e), e) for e in found if id(e) not in gone]


def detect_player(idx, p):
    """Compare one player with the last poll. Returns a list of events (possibly empty)."""
    pid = getattr(p, "playerId", None)
    key = (idx, pid)
    pts = num(getattr(p, "points", 0))
    bd = clean(getattr(p, "breakdown", {}))
    pb = clean(getattr(p, "points_breakdown", {}))
    status = str(getattr(p, "injuryStatus", "") or "").upper()
    old = PREV.get(key)
    PREV[key] = {"points": pts, "bd": bd, "pb": pb, "status": status, "rem": remaining(p)}
    if old is None or not is_starter(p):
        return []
    base = {
        "name": str(getattr(p, "name", "Player")),
        "pos": str(getattr(p, "position", "")),
        "pid": pid,
        "team": str(getattr(p, "proTeam", "") or ""),
        "total": round(pts, 2),
    }
    events = []
    team_frac = NFL_PROGRESS.get(norm_team(getattr(p, "proTeam", "")), 0.0)
    prev_status = old.get("status", "")
    if status in OUT_STATUSES and prev_status not in OUT_STATUSES and team_frac < 1.0:
        # ruled out: shown across the whole screen like a touchdown
        ev = dict(base)
        ev.update({"kind": "out", "delta": 0.0, "lost": round(old.get("rem", 0.0), 1), "desc": "ruled out",
                   "inGame": bool(team_frac > 0 or abs(pts) > 0), "td": False})
        events.append(ev)
    elif status in ("QUESTIONABLE", "DOUBTFUL") and prev_status in ("", "ACTIVE", "NORMAL") and team_frac < 1.0:
        # newly questionable: same full-screen look as ruled out
        ev = dict(base)
        ev.update({"kind": "questionable", "status": status, "delta": 0.0, "desc": status.lower(),
                   "risk": round(old.get("rem", 0.0), 1), "inGame": bool(team_frac > 0 or abs(pts) > 0), "td": False})
        events.append(ev)
    delta = round(pts - old["points"], 2)
    if abs(delta) >= 0.005:
        desc, td = describe(old["bd"], bd, old["pb"], pb)
        ev = dict(base)
        ev.update({"kind": "play", "delta": delta, "desc": desc, "td": bool(td and delta > 0)})
        yd = max([new - old["bd"].get(k, 0) for k, new in bd.items() if "yard" in k.lower()] or [0])
        if delta > 0 and yd >= BIG_PLAY_YARDS:
            ev["big"] = int(round(yd))
        ev["yd"] = int(round(yd)) if yd > 0 else 0
        # what kind of play it was, so a quarterback and his pass catcher can be matched up (see combine_stacks)
        def grew(k):
            return bd.get(k, 0) - old["bd"].get(k, 0) > 0.004
        ev["_pass"] = bool(grew("passingTouchdowns") if ev["td"] else grew("passingYards"))
        ev["_catch"] = bool(grew("receivingTouchdowns") if ev["td"] else (grew("receivingYards") or grew("receivingReceptions")))
        events.append(ev)
    else:
        text = "" if base["pos"].upper() in ("D/ST", "DST") else no_gain(old["bd"], bd, old["pb"], pb)
        if text:
            ev = dict(base)
            ev.update({"kind": "nogain", "delta": 0.0, "desc": text, "td": False})
            events.append(ev)
    return events


def red_zone_events(lineup, newly):
    """One 'red zone' heads-up per NFL team that just got the ball inside the 20, for the starters on that team."""
    groups = {}
    for p in lineup:
        if not is_starter(p) or is_out(p):
            continue
        pos = (str(getattr(p, "position", "")) + " " + str(getattr(p, "slot_position", ""))).upper()
        if "D/ST" in pos or "DST" in pos or str(getattr(p, "position", "")).upper() == "K":
            continue
        t = norm_team(getattr(p, "proTeam", ""))
        if t in newly:
            groups.setdefault(t, []).append(p)
    out = []
    for t, ps in groups.items():
        ps.sort(key=lambda x: -num(getattr(x, "projected_points", 0)))
        lead = ps[0]
        text = newly[t] or ""
        if len(ps) > 1:
            text = (text + " · " if text else "") + "+%d more" % (len(ps) - 1)
        out.append({
            "kind": "rz", "name": str(getattr(lead, "name", "Player")), "pos": str(getattr(lead, "position", "")),
            "pid": getattr(lead, "playerId", None), "team": t, "total": round(num(getattr(lead, "points", 0)), 2),
            "delta": 0.0, "desc": text, "td": False,
        })
    return out


# --------------------------------------------------------------------------
# one matchup
# --------------------------------------------------------------------------


def find_game(games, my_name):
    for g in games or []:
        if my_name in (team_name(g.home_team), team_name(g.away_team)):
            return g
    return None


def win_trend(idx, win):
    """How many points your win % moved over the last few minutes (None until there is enough history)."""
    now = time.time()
    hist = TREND.setdefault(idx, [])
    hist.append((now, win))
    while len(hist) > 2 and hist[1][0] < now - TREND_WINDOW:
        hist.pop(0)
    if now - hist[0][0] < TREND_WINDOW * 0.5:
        return None
    return win - hist[0][1]


def is_close(my_score, opp_score, my_left, opp_left):
    """Within a touchdown and nearly out of players: the matchup is about to be decided."""
    if my_left is None or opp_left is None:
        return False
    left = my_left + opp_left
    return 0 < left <= 3 and abs(my_score - opp_score) <= 7.0


def build_matchup(idx, my_name, game, newly_rz=None):
    home_name, away_name = team_name(game.home_team), team_name(game.away_team)
    mine, opp = ("home", "away") if my_name == home_name else ("away", "home")
    my_team = home_name if mine == "home" else away_name
    opp_team = home_name if opp == "home" else away_name
    my_rec = record_str(getattr(game, mine + "_team", None))
    opp_rec = record_str(getattr(game, opp + "_team", None))
    my_score = num(getattr(game, mine + "_score", 0))
    opp_score = num(getattr(game, opp + "_score", 0))
    my_lineup = list(getattr(game, mine + "_lineup", None) or [])
    opp_lineup = list(getattr(game, opp + "_lineup", None) or [])
    my_rem, my_var = side_calc(my_lineup)
    opp_rem, opp_var = side_calc(opp_lineup)
    my_win = win_percent(my_score, opp_score, my_rem, opp_rem, my_var, opp_var)
    m = {
        "league": my_name,
        "my": my_team,
        "opp": opp_team,
        "myRec": my_rec,
        "oppRec": opp_rec,
        "myScore": round(my_score, 2),
        "oppScore": round(opp_score, 2),
        "myProj": round(my_score + my_rem, 1),
        "oppProj": round(opp_score + opp_rem, 1),
        "myWin": my_win,
        "oppWin": 100 - my_win,
        "myLeft": left_count(my_lineup),
        "oppLeft": left_count(opp_lineup),
    }
    events = []
    for side, lineup in (("mine", my_lineup), ("opp", opp_lineup)):
        found = []
        for p in lineup:
            found.extend(detect_player(idx, p))
        if newly_rz:
            found.extend(red_zone_events(lineup, newly_rz))
        found = combine_stacks(found)
        for ev in found:
            ev.update({
                "i": idx,
                "side": side,
                "my": my_team,
                "opp": opp_team,
                "myScore": m["myScore"],
                "oppScore": m["oppScore"],
                "win_before": PREV_WIN.get(idx),
                "win_after": my_win,
            })
            events.append(ev)
    PREV_WIN[idx] = my_win
    m["roster"] = {"mine": [peek_row(p) for p in my_lineup if is_starter(p)],
                   "opp": [peek_row(p) for p in opp_lineup if is_starter(p)]}
    m["trend"] = win_trend(idx, my_win)
    m["close"] = is_close(my_score, opp_score, m["myLeft"], m["oppLeft"])
    return m, events


def placeholder_matchup(name):
    return {"league": name, "my": name, "opp": "-", "myScore": 0, "oppScore": 0,
            "myProj": 0, "oppProj": 0, "myWin": 50, "oppWin": 50}


# --------------------------------------------------------------------------
# one poll of all leagues
# --------------------------------------------------------------------------



# --------------------------------------------------------------------------
# league view (Ctrl+Alt+L): every matchup in one league; in the playoffs, the brackets
# --------------------------------------------------------------------------

ROUND_NAMES = {1: "Final", 2: "Semifinals", 3: "Quarterfinals", 4: "Round of 16"}
WINNERS_TIER = "WINNERS_BRACKET"


def _side_card(g, side, my_name):
    t = getattr(g, side + "_team", None)
    name = getattr(t, "team_name", None) if t is not None else None
    lineup = list(getattr(g, side + "_lineup", None) or [])
    score = num(getattr(g, side + "_score", 0))
    rem, var = side_calc(lineup) if lineup else (0.0, 0.0)
    seed = getattr(t, "standing", None) if t is not None else None
    return {"name": name or "BYE", "rec": record_str(t) if name else "", "score": round(score, 2),
            "proj": round(score + rem, 1), "left": left_count(lineup) if lineup else 0,
            "seed": int(seed) if isinstance(seed, (int, float)) and seed > 0 else None,
            "mine": bool(name and name == my_name), "_rem": rem, "_var": var, "bye": not name}


def game_card(g, my_name):
    h, a = _side_card(g, "home", my_name), _side_card(g, "away", my_name)
    if h["bye"] or a["bye"]:
        hw = 100 if a["bye"] else 0
    else:
        hw = win_percent(h["score"], a["score"], h["_rem"], a["_rem"], h["_var"], a["_var"])
    for s in (h, a):
        s.pop("_rem"), s.pop("_var")
    h["win"], a["win"] = hw, 100 - hw
    tier = str(getattr(g, "matchup_type", "") or "NONE").upper()
    return {"h": h, "a": a, "mine": h["mine"] or a["mine"], "tier": tier}


def bracket_order(size):
    """Seeds in bracket order: 8 -> [1, 8, 4, 5, 2, 7, 3, 6] (1 plays 8, the winner meets 4-5's winner...)."""
    order = [1, 2]
    while len(order) < size:
        n = len(order) * 2 + 1
        order = [x for s in order for x in (s, n - s)]
    return order


def _between(games, a, b):
    for g in games or []:
        names = (team_name(g.home_team), team_name(g.away_team))
        if a in names and (b is None or b in names):
            return g
    return None


def build_bracket(info, games, my_name):
    """Winners bracket as rounds of matches (filled in from the real results, the live round, then what comes next),
    plus the consolation / losers games ESPN lists for each playoff week."""
    n, reg, cur = info["teams"], info["reg_end"], info["week"]
    seeds = {name: s for name, s in info["seeds"].items() if s and s <= n}
    by_seed = {s: name for name, s in seeds.items()}
    size = 1
    while size < n:
        size *= 2
    rounds_total = size.bit_length() - 1
    week_games = dict(info["past"])
    week_games[cur] = games
    slots = [by_seed.get(s) for s in bracket_order(size)]   # None = a bye
    rounds, used = [], {}
    for r in range(1, rounds_total + 1):
        wk = reg + r
        wg = week_games.get(wk)
        matches, nxt = [], []
        for k in range(0, len(slots), 2):
            a, b = slots[k], slots[k + 1]
            m = {"week": wk, "a": None, "b": None, "status": "upcoming", "winner": None}
            if a is None and b is None:
                nxt.append(None)
                matches.append(m)
                continue
            if a is None or b is None:   # a bye: the other team goes straight through
                t = a or b
                m.update(status="bye", a={"name": t, "seed": seeds.get(t), "mine": t == my_name}, winner="a")
                nxt.append(t)
                matches.append(m)
                continue
            g = _between(wg, a, b) if wg is not None else None
            if g is None and wg is not None:
                # ESPN paired it differently (re-seeding): trust ESPN's own winners-bracket game for team a
                g = next((x for x in wg if a in (team_name(x.home_team), team_name(x.away_team))
                          and str(getattr(x, "matchup_type", "") or "").upper() in (WINNERS_TIER, "NONE", "")), None)
                if g is not None:
                    b = team_name(g.away_team) if team_name(g.home_team) == a else team_name(g.home_team)
            if g is not None:
                c = game_card(g, my_name)
                sa, sb = (c["h"], c["a"]) if team_name(g.home_team) == a else (c["a"], c["h"])
                used[(wk, id(g))] = True
                for s, nm in ((sa, a), (sb, b)):
                    s["seed"] = seeds.get(nm, s.get("seed"))
                m["a"], m["b"] = sa, sb
                if wk < cur:
                    m["status"] = "final"
                    win_a = sa["score"] > sb["score"] or (sa["score"] == sb["score"] and (seeds.get(a) or 99) < (seeds.get(b) or 99))
                    m["winner"] = "a" if win_a else "b"
                    nxt.append(a if win_a else b)
                else:
                    m["status"] = "live" if wk == cur else "upcoming"
                    nxt.append(None)
            else:
                m["a"] = {"name": a, "seed": seeds.get(a), "mine": a == my_name}
                m["b"] = {"name": b, "seed": seeds.get(b), "mine": b == my_name}
                nxt.append(None)
            matches.append(m)
        rounds.append({"name": ROUND_NAMES.get(rounds_total - r + 1, "Round %d" % r), "week": wk, "matches": matches})
        # the next round: known winners go in, unknown ones stay empty (shown as "TBD")
        slots = [t if t else "" for t in nxt]      # "" = not decided yet (never a bye)
    # empty strings mean "not decided yet"
    for rd in rounds:
        for m in rd["matches"]:
            for k in ("a", "b"):
                if m[k] is not None and not m[k].get("name"):
                    m[k] = {"name": "", "tbd": True}
    champ = None
    last = rounds[-1]["matches"][0] if rounds and rounds[-1]["matches"] else None
    if last and last["winner"]:
        champ = last[last["winner"]]["name"]
    # consolation / losers games, week by week, as ESPN lists them
    losers = []
    for wk in range(reg + 1, cur + 1):
        wg = week_games.get(wk) or []
        cards = []
        for g in wg:
            if used.get((wk, id(g))):
                continue
            tier = str(getattr(g, "matchup_type", "") or "NONE").upper()
            if tier == WINNERS_TIER:
                continue
            c = game_card(g, my_name)
            c["final"] = wk < cur
            c["label"] = "Consolation" if tier == "WINNERS_CONSOLATION_LADDER" else ""
            cards.append(c)
        if cards:
            losers.append({"name": "Week %d" % wk, "week": wk, "games": cards})
    return {"rounds": rounds, "champion": champ, "losers": losers}


def league_view(idx, provider, games, my_name):
    cards = [game_card(g, my_name) for g in games or []]
    cards.sort(key=lambda c: (not c["mine"]))
    lv = {"title": "", "my": my_name, "cards": cards, "playoffs": False}
    try:
        lv["title"] = provider.league_title(idx) if hasattr(provider, "league_title") else ""
    except Exception:
        pass
    info = None
    if hasattr(provider, "playoff_info"):
        try:
            info = provider.playoff_info(idx)
        except Exception as e:
            log("Could not read the playoff bracket (%s)" % e)
    if info:
        lv["playoffs"] = True
        lv["week"] = info["week"]
        lv["bracket"] = build_bracket(info, games, my_name)
    return lv


def poll_once(provider):
    now = time.time()
    maybe_refresh_progress()
    matchups, new_events, errors, week = [], [], [], None
    views = []
    last = HISTORY[-1]["matchups"] if HISTORY else []
    last_views = HISTORY[-1].get("leagues", []) if HISTORY else []
    newly_rz = provider.new_rz()
    for idx, my_name in enumerate(provider.names):
        try:
            games, wk = provider.box_scores(idx)
            week = wk or week
            if wk is not None and LAST_WEEK.get(idx) not in (None, wk):
                # a new week started: every player's points reset to zero, so start fresh
                for key in [k for k in PREV if k[0] == idx]:
                    del PREV[key]
                PREV_WIN.pop(idx, None)
                TREND.pop(idx, None)
                log("New week (%s) for %s - starting fresh." % (wk, my_name))
            if wk is not None:
                LAST_WEEK[idx] = wk
            if hasattr(provider, "my_name_now"):
                my_name = provider.my_name_now(idx, games)
            game = find_game(games, my_name)
            if game is None:
                raise RuntimeError("could not find your team ('%s') in this week's matchups - open Settings and press Check on this league" % my_name)
            m, evs = build_matchup(idx, my_name, game, newly_rz)
            top = provider.median_top(idx)
            if top:
                try:
                    pct = median_percent(games, my_name, top)
                    if pct is not None:
                        m["median"] = pct
                        m["medianTop"] = top
                except Exception as e:
                    log("Could not work out the median chance (%s)" % e)
            matchups.append(m)
            new_events.extend(evs)
            try:
                views.append(league_view(idx, provider, games, my_name))
            except Exception as e:
                log("Could not build the league view (%s)" % e)
                views.append(last_views[idx] if idx < len(last_views) else None)
        except Exception as e:  # keep going with the other leagues
            errors.append("%s: %s" % (my_name, e))
            provider.reset(idx)
            matchups.append(last[idx] if idx < len(last) else placeholder_matchup(my_name))
            views.append(last_views[idx] if idx < len(last_views) else None)
    with LOCK:
        HISTORY.append({"ts": now, "week": week or (HISTORY[-1]["week"] if HISTORY else None), "matchups": matchups, "leagues": views})
        while len(HISTORY) > 2 and HISTORY[1]["ts"] < now - SETTINGS["delay_seconds"] - 60:
            HISTORY.pop(0)
        for ev in new_events:
            ev["id"] = NEXT_ID[0]
            NEXT_ID[0] += 1
            ev["ts"] = now
            EVENTS.append(ev)
        del EVENTS[:-300]
        STATUS["error"] = "; ".join(errors) if errors else None
        if not errors:
            STATUS["last_ok"] = now
    for ev in new_events:
        who = "yours" if ev["side"] == "mine" else "opponent"
        if ev.get("kind", "play") != "play":
            log("%s %s (%s) - %s" % (ev["kind"].upper(), ev["name"], who, ev["desc"]))
        else:
            log("%s%s %s (%s) - %s%s" % (
                "+" if ev["delta"] >= 0 else "", ev["delta"], ev["name"], who, ev["desc"],
                "  ** TOUCHDOWN **" if ev["td"] else ""))
    if errors:
        log("PROBLEM: " + " | ".join(errors))


def field_loop():
    """Checks who has the ball every few seconds, on its own, so the yellow / red boxes stay close to live."""
    while True:
        try:
            maybe_refresh_progress()
        except Exception:
            pass
        time.sleep(2)


def poll_loop(provider):
    first = True
    while True:
        try:
            prov = PROVIDER[0]
            if prov is None:
                time.sleep(1)
                continue
            poll_once(prov)
            if first or getattr(prov, "_announced", False) is False:
                prov._announced = True
                first = False
                log("Connected. Showing %d matchups." % len(prov.names))
        except Exception as e:
            with LOCK:
                STATUS["error"] = str(e)
            log("PROBLEM: %s" % e)
        time.sleep(max(2, int(SETTINGS["poll_seconds"])))


# --------------------------------------------------------------------------
# data sources: live ESPN, or demo
# --------------------------------------------------------------------------


class LiveProvider:
    """Reads the leagues in config.json. Each league says which service it is on: "espn" (the default) or "sleeper"."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.names = [lg.get("name") or "" for lg in cfg["leagues"]]
        self.leagues = [None] * len(self.names)
        self.made = [0.0] * len(self.names)
        self._rz_prev = None

    def platform(self, idx):
        return str(self.cfg["leagues"][idx].get("platform") or "espn").lower()

    def median_top(self, idx):
        lg = self.cfg["leagues"][idx]
        top = int(lg.get("median_top") or 0)
        if top and self.in_playoffs(idx):
            return 0      # there is no median win in the playoffs
        return top

    def in_playoffs(self, idx):
        try:
            league = self.leagues[idx]
            if self.platform(idx) == "sleeper":
                start = int(((league.league or {}).get("settings") or {}).get("playoff_week_start") or 0)
                return bool(start and getattr(league, "week", 0) and league.week >= start)
            reg = int(getattr(getattr(league, "settings", None), "reg_season_count", 0) or 0)
            return bool(reg and int(getattr(league, "current_week", 0) or 0) > reg)
        except Exception:
            return False

    def new_rz(self):
        """Teams that got the ball in the red zone since the last poll (the very first poll reports none)."""
        cur = dict(RZ_NOW)
        if self._rz_prev is None:
            self._rz_prev = set(cur)
            return {}
        newly = {t: txt for t, txt in cur.items() if t not in self._rz_prev and rz_alert_ok(t, txt)}
        self._rz_prev = set(cur)
        return newly

    def _league(self, idx):
        from espn_api.football import League

        if self.leagues[idx] is None or time.time() - self.made[idx] > 3 * 3600:
            lg = self.cfg["leagues"][idx]
            self.leagues[idx] = League(
                league_id=int(lg["league_id"]), year=int(self.cfg.get("year") or season_year()),
                espn_s2=self.cfg.get("espn_s2"), swid=self.cfg.get("swid"))
            self.made[idx] = time.time()
        return self.leagues[idx]

    def box_scores(self, idx):
        if self.platform(idx) == "sleeper":
            import sleeper
            if self.leagues[idx] is None:
                self.leagues[idx] = sleeper.SleeperLeague(self.cfg["leagues"][idx]["league_id"], DATA)
            return self.leagues[idx].games()
        league = self._league(idx)
        return league.box_scores(), getattr(league, "current_week", None)

    def league_title(self, idx):
        league = self.leagues[idx]
        if self.platform(idx) == "sleeper":
            return str(((league.league or {}) if league else {}).get("name") or "")
        return str(getattr(getattr(league, "settings", None), "name", "") or "")

    def playoff_info(self, idx):
        """ESPN only: during the playoffs, what the bracket needs (seeds, earlier playoff weeks' results)."""
        if self.platform(idx) == "sleeper":
            return None
        league = self.leagues[idx]
        s = getattr(league, "settings", None)
        reg = int(getattr(s, "reg_season_count", 0) or 0)
        n = int(getattr(s, "playoff_team_count", 0) or 0)
        cur = int(getattr(league, "current_week", 0) or 0)
        if not (reg and n and cur > reg):
            return None
        if not hasattr(self, "past_weeks"):
            self.past_weeks = {}
        past = {}
        for w in range(reg + 1, cur):
            key = (idx, int(getattr(league, "league_id", 0) or 0), w)
            if key not in self.past_weeks:     # a finished week never changes: read it once
                self.past_weeks[key] = league.box_scores(w)
            past[w] = self.past_weeks[key]
        seeds = {t.team_name: getattr(t, "standing", None) for t in getattr(league, "teams", [])}
        return {"reg_end": reg, "teams": n, "week": cur, "past": past, "seeds": seeds}

    def my_name_now(self, idx, games):
        """This week's name of your team in league idx. Teams get renamed, so find it by what does not change:
        the team id saved at setup, then (ESPN) your SWID among the team's owners / (Sleeper) your username,
        and only then by the saved name. Remembers the team id and the new name for next time."""
        lg = self.cfg["leagues"][idx]
        saved = lg.get("name") or ""
        teams = []
        for g in games or []:
            for t in (getattr(g, "home_team", None), getattr(g, "away_team", None)):
                if t is not None and getattr(t, "team_name", None):
                    teams.append(t)
        pick = None
        tid = lg.get("team_id")
        if tid is not None:
            pick = next((t for t in teams if str(getattr(t, "team_id", "")) == str(tid)), None)
        if pick is None:
            if self.platform(idx) == "sleeper":
                user = str(lg.get("username") or "").strip().lower()
                if user:
                    pick = next((t for t in teams if getattr(t, "owner_name", None) == user), None)
            else:
                swid = norm_swid(self.cfg.get("swid"))
                if swid:
                    for t in teams:
                        owners = getattr(t, "owners", None) or []
                        ids = [str(o.get("id", "") if isinstance(o, dict) else o).upper() for o in owners]
                        if swid in ids:
                            pick = t
                            break
        if pick is None:
            pick = next((t for t in teams if t.team_name == saved), None)
        if pick is None:
            return saved
        changed = False
        if getattr(pick, "team_id", None) is not None and lg.get("team_id") != pick.team_id:
            lg["team_id"] = pick.team_id
            changed = True
        if pick.team_name != saved:
            log("Your team in league %s is now called '%s' (was '%s')." % (lg.get("league_id"), pick.team_name, saved))
            lg["name"] = pick.team_name
            changed = True
        if changed:
            self.names[idx] = pick.team_name
            try:
                disk = read_json(CONFIG_FILE, None) or {}
                for d in disk.get("leagues", []):
                    if str(d.get("league_id")) == str(lg.get("league_id")) and str(d.get("platform") or "espn") == str(lg.get("platform") or "espn"):
                        d["name"], d["team_id"] = lg["name"], lg.get("team_id")
                tmp = CONFIG_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(disk, indent=2), encoding="utf-8")
                tmp.replace(CONFIG_FILE)
            except Exception as e:
                log("Could not save the new team name (%s)" % e)
        return pick.team_name

    def reset(self, idx):
        if self.platform(idx) == "sleeper":
            if self.leagues[idx] is not None:
                self.leagues[idx].reset()
        else:
            self.leagues[idx] = None


PROVIDER = [None]   # the live data source; swapped when the teams are changed in Settings
MAX_LEAGUES = 4


def reset_state():
    """Forget everything about the old teams (after the teams were changed)."""
    with LOCK:
        HISTORY.clear()
        EVENTS.clear()
        PREV.clear()
        PREV_WIN.clear()
        TREND.clear()
        LAST_WEEK.clear()


def load_provider():
    """(Re)read config.json. Returns True if there are teams to show."""
    cfg = read_json(CONFIG_FILE, None)
    if not cfg or not cfg.get("leagues"):
        PROVIDER[0] = None
        STATUS["error"] = "Needs setup - open Settings (Ctrl+Alt+, ) to add your teams."
        return False
    cfg["leagues"] = cfg["leagues"][:MAX_LEAGUES]
    PROVIDER[0] = LiveProvider(cfg)
    reset_state()
    STATUS["error"] = "Starting..."
    return True


DEMO_TEAMS = {"Ja'Marr Chase": "CIN", "Joe Burrow": "CIN", "Trevor Lawrence": "JAX", "Malik Nabers": "NYG",
              "Jahmyr Gibbs": "DET", "DK Metcalf": "PIT", "Nico Collins": "HOU", "George Kittle": "SF",
              "Dak Prescott": "DAL", "CeeDee Lamb": "DAL", "Tee Higgins": "CIN",
              "Drake Maye": "NE", "Matthew Stafford": "LAR", "Chuba Hubbard": "CAR", "Brenton Strange": "JAX",
              "Javonte Williams": "DEN", "Tucker Kraft": "GB", "Bijan Robinson": "ATL", "Drake London": "ATL",
              "Dalton Kincaid": "BUF", "Jakobi Meyers": "JAX",
              "Derrick Henry": "BAL", "Justin Jefferson": "MIN", "Saquon Barkley": "PHI", "Texans D/ST": "HOU",
              "Harrison Butker": "KC", "Jonathan Taylor": "IND", "Puka Nacua": "LAR", "Amon-Ra St. Brown": "DET",
              "Eagles D/ST": "PHI", "Brandon Aubrey": "DAL", "Kyren Williams": "LAR", "Davante Adams": "LAR",
              "Zay Flowers": "BAL", "Ravens D/ST": "BAL", "Evan McPherson": "CIN", "Breece Hall": "NYJ",
              "Garrett Wilson": "NYJ", "Travis Etienne": "JAX", "Steelers D/ST": "PIT", "Cairo Santos": "CHI",
              "Josh Jacobs": "GB", "Jaxon Smith-Njigba": "SEA", "Chris Olave": "NO", "Broncos D/ST": "DEN",
              "Jake Elliott": "PHI", "Alvin Kamara": "NO", "Kenneth Walker": "SEA", "Trey McBride": "ARI",
              "Bills D/ST": "BUF", "Ka'imi Fairbairn": "HOU"}
DEMO_INFO = {   # the game line under each player (demo only)
    "DET": "CHI 26-17 3:58 3rd", "NE": "@LAC Sun 11:05 PM", "HOU": "BAL Sun 8:00 PM", "SF": "SEA Sun 11:25 PM",
    "LAR": "@GB 13-26 Final", "CAR": "@TB Tue 3:15 AM", "PIT": "@DEN Fri 10:00 PM", "JAX": "TEN Sun 8:00 PM",
    "CIN": "NO Sun 8:00 PM", "DEN": "PIT Fri 10:00 PM", "GB": "LAR 26-13 Final", "DAL": "PHI Thu 11:30 PM",
    "ATL": "@MIN Sun 8:00 PM", "BUF": "KC Fri 3:20 AM", "NYG": "@IND Sun 8:00 PM",
    "BAL": "HOU Sun 8:00 PM", "MIN": "ATL Sun 8:00 PM", "PHI": "@DAL Thu 11:30 PM", "KC": "@BUF Fri 3:20 AM",
    "IND": "NYG Sun 8:00 PM", "NYJ": "MIA Sun 8:00 PM", "SEA": "@SF Sun 11:25 PM", "NO": "CIN Sun 8:00 PM",
    "ARI": "WSH Sun 11:25 PM", "CHI": "@DET 17-26 3:58 3rd",
}


class FakePlayer:
    def __init__(self, name, pos, slot, pid, proj):
        self.name, self.position, self.slot_position, self.playerId = name, pos, slot, pid
        self.projected_points, self.points, self.game_played = proj, 0.0, 0
        self.breakdown, self.points_breakdown, self.proTeam = {}, {}, DEMO_TEAMS.get(name, "")
        self.injuryStatus = "ACTIVE"


DEMO_RECORDS = {   # team name -> (wins, losses, ties), just for the demo
    "Gridiron Guardians": (8, 2, 0), "Blitz Brothers": (5, 5, 0),
    "Fourth Down Heroes": (7, 3, 0), "Hail Mary Club": (4, 5, 1),
    "Red Zone Raiders": (6, 4, 0), "Waiver Wire Wizards": (3, 7, 0),
}


class FakeTeam:
    def __init__(self, name):
        self.team_name = name
        self.wins, self.losses, self.ties = DEMO_RECORDS.get(name, (6, 4, 0))


class FakeGame:
    def __init__(self, mine_name, opp_name, mine_players, opp_players, mine_home):
        self.mine_home = mine_home
        self.mine_lineup = [FakePlayer(*p) for p in mine_players]
        self.opp_lineup = [FakePlayer(*p) for p in opp_players]
        mt, ot = FakeTeam(mine_name), FakeTeam(opp_name)
        self.home_team, self.away_team = (mt, ot) if mine_home else (ot, mt)

    @property
    def home_lineup(self):
        return self.mine_lineup if self.mine_home else self.opp_lineup

    @property
    def away_lineup(self):
        return self.opp_lineup if self.mine_home else self.mine_lineup

    @property
    def home_score(self):
        return round(sum(p.points for p in self.home_lineup), 2)

    @property
    def away_score(self):
        return round(sum(p.points for p in self.away_lineup), 2)

    def lineup(self, side):
        return self.mine_lineup if side == "mine" else self.opp_lineup


DEMO_DATA = [
    ("Gridiron Guardians", "Blitz Brothers", False,
     [("Drake Maye", "QB", "QB", 4431452, 21.99), ("Jahmyr Gibbs", "RB", "RB", 4429795, 23.86),
      ("Derrick Henry", "RB", "RB", 3043078, 14.2),
      ("Nico Collins", "WR", "WR", 4258173, 13.66), ("Justin Jefferson", "WR", "WR", 4262921, 15.1),
      ("George Kittle", "TE", "TE", 3040151, 15.35), ("Saquon Barkley", "RB", "RB/WR/TE", 3929630, 18.4),
      ("Texans D/ST", "D/ST", "D/ST", 9904, 7.2), ("Harrison Butker", "K", "K", 3040466, 9.8),
      ("Bench Guy", "RB", "BE", 1, 8.0)],
     [("Matthew Stafford", "QB", "QB", 12483, 16.98), ("Chuba Hubbard", "RB", "RB", 4241416, 20.01),
      ("Jonathan Taylor", "RB", "RB", 4242335, 17.3),
      ("DK Metcalf", "WR", "WR", 4047650, 10.57), ("Puka Nacua", "WR", "WR", 4426515, 16.2),
      ("Brenton Strange", "TE", "TE", 4430539, 9.57), ("Amon-Ra St. Brown", "WR", "RB/WR/TE", 4374302, 15.7),
      ("Eagles D/ST", "D/ST", "D/ST", 9905, 8.9), ("Brandon Aubrey", "K", "K", 4361741, 9.4)]),
    ("Fourth Down Heroes", "Hail Mary Club", True,
     [("Trevor Lawrence", "QB", "QB", 4360310, 21.56), ("Javonte Williams", "RB", "RB", 4361579, 15.05),
      ("Kyren Williams", "RB", "RB", 4361411, 14.9),
      ("Davante Adams", "WR", "WR", 16800, 12.2), ("Zay Flowers", "WR", "WR", 4429205, 13.3),
      ("Tucker Kraft", "TE", "TE", 4572680, 9.43), ("Ja'Marr Chase", "WR", "RB/WR/TE", 4362628, 23.39),
      ("Ravens D/ST", "D/ST", "D/ST", 9906, 7.0), ("Evan McPherson", "K", "K", 4038524, 8.9)],
     [("Dak Prescott", "QB", "QB", 2577417, 16.61), ("Bijan Robinson", "RB", "RB", 4430807, 19.06),
      ("Breece Hall", "RB", "RB", 4426385, 13.4),
      ("Drake London", "WR", "WR", 4426502, 15.16), ("Garrett Wilson", "WR", "WR", 4569618, 12.8),
      ("George Kittle", "TE", "TE", 3040151, 15.61), ("Travis Etienne", "RB", "RB/WR/TE", 4239996, 11.2),
      ("Steelers D/ST", "D/ST", "D/ST", 9907, 6.7), ("Cairo Santos", "K", "K", 3051889, 9.5)]),
    ("Red Zone Raiders", "Waiver Wire Wizards", False,
     [("Dak Prescott", "QB", "QB", 2577417, 16.55), ("Bijan Robinson", "RB", "RB", 4430807, 16.77),
      ("Josh Jacobs", "RB", "RB", 4047365, 13.9),
      ("CeeDee Lamb", "WR", "WR", 4241389, 14.1), ("Jaxon Smith-Njigba", "WR", "WR", 4567048, 15.3),
      ("Dalton Kincaid", "TE", "TE", 4385690, 7.22), ("Chris Olave", "WR", "RB/WR/TE", 4366031, 13.1),
      ("Broncos D/ST", "D/ST", "D/ST", 9908, 7.9), ("Jake Elliott", "K", "K", 3121409, 8.6)],
     [("Joe Burrow", "QB", "QB", 3915511, 19.03), ("Alvin Kamara", "RB", "RB", 3054850, 12.4),
      ("Kenneth Walker", "RB", "RB", 4567048, 12.1),
      ("Malik Nabers", "WR", "WR", 4595348, 13.07), ("Jakobi Meyers", "WR", "WR", 3916433, 9.82),
      ("Trey McBride", "TE", "TE", 4361307, 12.6), ("Tee Higgins", "WR", "RB/WR/TE", 4035538, 11.2),
      ("Bills D/ST", "D/ST", "D/ST", 9909, 7.4), ("Ka'imi Fairbairn", "K", "K", 3045190, 8.8)]),
]

DEMO_OPP = {"DAL": "PHI", "NYG": "HOU", "DET": "BUF", "PIT": "BAL", "CIN": "DEN", "ATL": "SF", "SEA": "NO", "JAX": "GB"}


if os.environ.get("DEMO_FOURTH"):   # preview only: a 4th league
    DEMO_DATA.append(("Fourth & Long", "Waiver Wolves", False, DEMO_DATA[1][4], DEMO_DATA[2][3]))

if os.environ.get("DEMO_EXTRA"):   # preview only: leagues with a super flex and / or a third flex spot
    DEMO_DATA[0][3].extend([("Tyreek Hill", "WR", "RB/WR/TE", 3116406, 12.1), ("Josh Allen", "QB", "OP", 3918298, 20.5)])
    DEMO_DATA[0][4].extend([("Mike Evans", "WR", "RB/WR/TE", 15795, 11.0), ("Lamar Jackson", "QB", "OP", 3916387, 21.0)])
    DEMO_DATA[1][3].append(("Rashee Rice", "WR", "RB/WR/TE", 4569173, 12.0))
    DEMO_DATA[1][4].append(("Jaylen Waddle", "WR", "RB/WR/TE", 4372485, 11.0))

# (seconds after start, league index, side, player, kind, yards)
# kind "rz": the "player" is an NFL team that just got the ball in the red zone, "yards" is the situation text
# kind "out": that player is ruled out; kind "done": that player's game is over
DEMO_SCRIPT = [
    (0, 0, "", "", "poss", "DET,DAL,PIT,NYG"),
    (2, 0, "mine", "Harrison Butker", "fg", 0),
    (2, 2, "opp", "Bills D/ST", "sack", 0),
    (3, 1, "mine", "Ja'Marr Chase", "rec", 18),
    (9, 0, "mine", "Jahmyr Gibbs", "rush_fumble", 20),
    (7, 2, "opp", "Malik Nabers", "rec", 22),
    (11, 1, "mine", "CIN", "rz", "1st & Goal at IND 6"),
    (13, 0, "opp", "Chuba Hubbard", "questionable", 0),
    (16, 2, "opp", "Malik Nabers", "out", 0),
    (19, 0, "", "CIN", "rz_end", 0),
    (19, 0, "", "", "poss", "DET,ATL,PIT,SF"),
    (20, 0, "mine", "Jahmyr Gibbs", "rush", 23),
    (22, 0, "mine", "Nico Collins", "rec", 12),
    (24, 0, "opp", "DK Metcalf", "rec", 15),
    (26, 0, "mine", "George Kittle", "rec", 20),
    (28, 0, "opp", "Chuba Hubbard", "rush", 9),
    (30, 0, "mine", "Drake Maye", "done", 0),
    (31, 1, "mine", "Trevor Lawrence", "done", 0),
    (33, 0, "opp", "Chuba Hubbard", "rush_fumble", 14),
    (34, 2, "mine", "Bijan Robinson", "rec", 52),
    (36, 0, "", "DET", "rz", "1st & Goal at CHI 8"),
    (41, 2, "mine", "Dak Prescott", "pass", 24),
    (41, 2, "mine", "CeeDee Lamb", "rec", 24),
    (38, 0, "mine", "Jahmyr Gibbs", "rush_td", 42),
    (42, 0, "", "DET", "score", 6),
    (44, 1, "mine", "Tucker Kraft", "out", 0),
    (47, 2, "mine", "Bijan Robinson", "rush_td", 28),
    (47, 0, "", "DET", "score", 1),
    (48, 0, "", "", "poss", "DAL,CIN,NYG,HOU,PIT"),
    (49, 0, "opp", "Chuba Hubbard", "rush", 44),
    (52, 0, "mine", "Nico Collins", "rec_fumble", 10),
    (55, 0, "", "PIT", "score", 6),
    (55, 0, "", "PIT", "rz", "PAT at BAL 15"),
    (56, 0, "opp", "DK Metcalf", "rec_td", 31),
    (58, 0, "", "PIT", "score", 1),
    (63, 2, "mine", "Dak Prescott", "pass_td", 31),
    (63, 2, "mine", "CeeDee Lamb", "rec_td", 31),
    (73, 2, "opp", "Joe Burrow", "pass_td", 18),
    (73, 2, "opp", "Tee Higgins", "rec_td", 18),
]

EXTRA_NAMES = ["Gridiron Gang", "Fourth & Long", "Waiver Wolves", "Hail Mary Inc", "Pocket Rockets",
               "Blitz Krieg", "Taco Tuesday", "Goal Line Stand", "Punt Perfect", "Backfield Mafia"]
EXTRA_NAMES_0 = ["Sunday Scaries", "Fantasy Pharaohs", "Hut Hut Hike", "End Zone Elite", "Bye Week Blues",
                 "Two Point Tries", "Monday Night Lights", "Sack Masters", "Trick Play Tribe", "The Long Snappers"]
# the demo league that is in the playoffs (semifinals live), with seeds
PLAYOFF_SEEDS = {"Fourth Down Heroes": 1, "Sunday Scaries": 2, "Blitz Krieg": 3, "Hail Mary Club": 4, "Pocket Rockets": 5,
                 "Taco Tuesday": 6, "Punt Perfect": 7, "Backfield Mafia": 8, "Goal Line Stand": 9, "Waiver Wolves": 10,
                 "Fourth & Long": 11, "Gridiron Gang": 12}


class PastGame:
    """A finished demo game (an earlier playoff week)."""
    def __init__(self, home, away, hs, as_, tier):
        self.home_team, self.away_team = FakeTeam(home), (FakeTeam(away) if away else None)
        self.home_score, self.away_score = hs, as_
        self.home_lineup, self.away_lineup = [], []
        self.matchup_type = tier


DEMO_PAST = {15: [PastGame("Hail Mary Club", "Pocket Rockets", 112.62, 98.4, "WINNERS_BRACKET"),
                  PastGame("Blitz Krieg", "Taco Tuesday", 104.9, 121.34, "WINNERS_BRACKET"),
                  PastGame("Sunday Scaries", "Punt Perfect", 131.08, 109.5, "WINNERS_BRACKET"),
                  PastGame("Backfield Mafia", "Gridiron Gang", 96.22, 88.7, "LOSERS_CONSOLATION_LADDER"),
                  PastGame("Goal Line Stand", "Fourth & Long", 101.4, 117.86, "LOSERS_CONSOLATION_LADDER")]}


def make_extra_games(names=None, pairs=None):
    """The other teams of a demo league: they score a little as the demo runs."""
    names = names or EXTRA_NAMES
    pairs = pairs or [(names[k], names[k + 1]) for k in range(0, len(names), 2)]
    games = []
    for k, (n1, n2) in enumerate(pairs):
        k *= 2
        def roster(n):
            return [("QB " + n, "QB", "QB", 9000 + k * 10 + len(n), 18.0),
                    ("RB " + n, "RB", "RB", 9100 + k * 10 + len(n), 14.0),
                    ("WR " + n, "WR", "WR", 9200 + k * 10 + len(n), 13.0)]
        games.append(FakeGame(n1, n2, roster(n1), roster(n2), True))
    return games


class DemoProvider:
    def __init__(self):
        GAME_INFO.update(DEMO_INFO)
        note_field()
        self.names = [d[0] for d in DEMO_DATA]
        self.games = [FakeGame(d[0], d[1], d[3], d[4], d[2]) for d in DEMO_DATA]
        self.t0 = time.time()
        self.script = list(DEMO_SCRIPT)
        self.next_random = 0.0
        self.extras = make_extra_games()
        self.extras_by = {0: make_extra_games(EXTRA_NAMES_0),
                          1: make_extra_games(pairs=[("Sunday Scaries", "Taco Tuesday"), ("Blitz Krieg", "Pocket Rockets"),
                                                     ("Backfield Mafia", "Fourth & Long"), ("Gridiron Gang", "Goal Line Stand")]),
                          2: self.extras}
        tiers = ["WINNERS_BRACKET", "WINNERS_CONSOLATION_LADDER", "LOSERS_CONSOLATION_LADDER", "LOSERS_CONSOLATION_LADDER"]
        for g, tier in zip(self.extras_by[1], tiers):
            g.matchup_type = tier
        self.games[1].matchup_type = "WINNERS_BRACKET"
        self.rz_new = {}

    def median_top(self, idx):
        return MEDIAN_DEFAULT.get(self.names[idx], 0)

    def new_rz(self):
        out, self.rz_new = self.rz_new, {}
        return out

    def play(self, idx, side, pname, kind, y):
        if kind == "poss":  # who has the ball right now: y is a comma list of NFL teams
            BALL_NOW.clear()
            BALL_NOW.update({t: True for t in str(y).split(",") if t})
            for t in list(RZ_NOW):
                if t not in BALL_NOW:
                    RZ_NOW.pop(t, None)
            settle_holds(RZ_NOW, BALL_NOW)
            note_field()
            return
        if kind == "score":   # an NFL team scored: y is the number of points
            on_team_score(pname, int(y))
            settle_holds(RZ_NOW, BALL_NOW)
            note_field()
            return
        if kind == "rz_end":
            RZ_NOW.pop(pname, None)
            note_field()
            return
        if kind == "rz":
            if rz_alert_ok(pname, y):
                self.rz_new[pname] = str(y)
            RZ_NOW[pname] = str(y)
            BALL_NOW[pname] = True
            note_field()
            return
        p = next(x for x in self.games[idx].lineup(side) if x.name == pname)
        self.apply(p, kind, y)

    def apply(self, p, kind, y):
        def add(key, raw, pts):
            p.breakdown[key] = p.breakdown.get(key, 0) + raw
            p.points_breakdown[key] = p.points_breakdown.get(key, 0) + pts
            p.points = round(p.points + pts, 2)

        if kind in ("rush", "rush_td", "rush_fumble"):
            p.breakdown["rushingAttempts"] = p.breakdown.get("rushingAttempts", 0) + 1
        if kind in ("pass", "pass_td"):
            p.breakdown["passingAttempts"] = p.breakdown.get("passingAttempts", 0) + 2
            p.breakdown["passingCompletions"] = p.breakdown.get("passingCompletions", 0) + 1
        if kind == "fg":
            p.breakdown["madeFieldGoals"] = p.breakdown.get("madeFieldGoals", 0) + 1
            p.breakdown["attemptedFieldGoals"] = p.breakdown.get("attemptedFieldGoals", 0) + 1
            p.breakdown["madeExtraPoints"] = p.breakdown.get("madeExtraPoints", 0) + 1
            p.breakdown["attemptedExtraPoints"] = p.breakdown.get("attemptedExtraPoints", 0) + 1
            p.points = round(p.points + 4.0, 2)
            p.game_played = min(100, p.game_played + 12)
            return
        if kind == "sack":
            p.breakdown["defensiveSacks"] = p.breakdown.get("defensiveSacks", 0) + 1
            p.breakdown["defensivePointsAllowed"] = 14
            p.points = round(p.points + 1.0, 2)
            p.game_played = min(100, p.game_played + 12)
            return
        if kind == "rush":
            add("rushingYards", y, y * 0.1)
        elif kind == "rec":
            add("receivingReceptions", 1, 1.0)
            add("receivingYards", y, y * 0.1)
        elif kind == "rush_td":
            add("rushingYards", y, y * 0.1)
            add("rushingTouchdowns", 1, 6.0)
        elif kind == "rec_td":
            add("receivingReceptions", 1, 1.0)
            add("receivingYards", y, y * 0.1)
            add("receivingTouchdowns", 1, 6.0)
        elif kind == "rush_fumble":      # a run that earns points and a lost fumble that takes them all back
            add("rushingYards", y, y * 0.1)
            add("lostFumbles", 1, -y * 0.1)
        elif kind == "rec_fumble":
            add("receivingReceptions", 1, 1.0)
            add("receivingYards", y, y * 0.1)
            add("lostFumbles", 1, -(1.0 + y * 0.1))
        elif kind == "pass":
            add("passingYards", y, y * 0.04)
        elif kind == "fumble":
            add("lostFumbles", 1, -2.0)
        elif kind == "pass_td":
            add("passingYards", y, y * 0.04)
            add("passingTouchdowns", 1, 4.0)
        elif kind == "out":
            p.injuryStatus = "OUT"
            return
        elif kind == "questionable":
            p.injuryStatus = "QUESTIONABLE"
            return
        elif kind == "done":
            p.game_played = 100
            return
        p.game_played = min(100, p.game_played + 12)

    def league_title(self, idx):
        return ["Insta League", "The League '26", "Diesels Fantasy Football"][idx] if idx < 3 else "League"

    def playoff_info(self, idx):
        if idx != 1:
            return None
        return {"reg_end": 14, "teams": 7, "week": 16, "past": DEMO_PAST, "seeds": dict(PLAYOFF_SEEDS)}

    def advance_extras(self):
        if random.random() < 0.8:
            g = random.choice([x for v in self.extras_by.values() for x in v])
            p = random.choice(g.lineup(random.choice(["mine", "opp"])))
            self.apply(p, "rush", random.randint(6, 40))

    def advance(self):
        elapsed = time.time() - self.t0
        while self.script and self.script[0][0] <= elapsed:
            _, idx, side, pname, kind, y = self.script.pop(0)
            self.play(idx, side, pname, kind, y)
        if not self.script and time.time() >= self.next_random:
            self.next_random = time.time() + random.uniform(9, 14)
            idx = random.randrange(len(self.games))
            side = random.choice(["mine", "opp"])
            p = random.choice([x for x in self.games[idx].lineup(side) if is_starter(x) and x.position in ("QB", "RB", "WR", "TE")])
            if p.position == "QB":
                kind = random.choice(["pass_td", "rush"])
            else:
                kind = random.choice(["rush", "rec", "rec", "rush_td", "rec_td"])
            self.play(idx, side, p.name, kind, random.randint(5, 45))

    def box_scores(self, idx):
        if idx == 0:
            self.advance()
        if idx == 2:
            self.advance_extras()
        return [self.games[idx]] + self.extras_by.get(idx, []), (16 if idx == 1 else 10)

    def reset(self, idx):
        pass


# --------------------------------------------------------------------------
# tiny local web server
# --------------------------------------------------------------------------


def pick_snapshot(cutoff):
    chosen = None
    for snap in HISTORY:
        if snap["ts"] <= cutoff:
            chosen = snap
        else:
            break
    return chosen or (HISTORY[0] if HISTORY else None)


_DPI_SET = []


def covers(r, m, tol=6):
    """Does window rect r (left, top, right, bottom) cover monitor rect m? A few pixels of slack for window borders."""
    return r[0] <= m[0] + tol and r[1] <= m[1] + tol and r[2] >= m[2] - tol and r[3] >= m[3] - tol


_FS_LAST = [None]
SHELL_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "SysListView32", "Windows.UI.Core.CoreWindow",
                 "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland")


def area(r):
    return max(0, r[2] - r[0]) * max(0, r[3] - r[1])


def decide_fullscreen(windows, mon, tol=6):
    """windows: visible top-level windows on this monitor, front to back, as (rect, class_name, title).
    The window in front that is big (most of the monitor) decides: if it covers the whole monitor, a video is
    full screen. Small windows (a chat pop-up, a notification) in front of it are ignored.
    Returns (is_full, the window that decided or None)."""
    need = 0.6 * area(mon)
    for w in windows:
        rect = w[0]
        if area(rect) < need:
            continue
        return covers(rect, mon, tol), w
    return False, None


def foreground_fullscreen(ticker_hwnd=None):
    """Is a video full screen on the monitor the ticker is on?
    Looks at ALL windows on the ticker's monitor, front to back, not only the one you clicked last - with two
    monitors you are usually clicked into the other one. Done with Windows' own monitor numbers, so screen scaling
    (125%, 150%) cannot throw the comparison off.
    Returns {"full": True/False, "rect": [l, t, r, b] or None}."""
    out = {"full": False, "rect": None}
    if os.name != "nt":
        return out
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        if not _DPI_SET:
            _DPI_SET.append(1)
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromPoint.restype = wintypes.HANDLE
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClassNameW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        def monitor_rect(hm):
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if hm and user32.GetMonitorInfoW(hm, ctypes.byref(mi)):
                return [mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom]
            return None

        # which monitor is the ticker on? (if unknown, the one of the window in front)
        hm_t = None
        my_pid = wintypes.DWORD(0)
        if ticker_hwnd:
            th = wintypes.HWND(int(ticker_hwnd))
            hm_t = user32.MonitorFromWindow(th, 2)
            user32.GetWindowThreadProcessId(th, ctypes.byref(my_pid))
        if not hm_t:
            hm_t = user32.MonitorFromWindow(user32.GetForegroundWindow(), 2)
        mon = monitor_rect(hm_t)
        if mon is None:
            return out

        try:
            dwm = ctypes.windll.dwmapi
        except Exception:
            dwm = None
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(h, _):
            try:
                if not user32.IsWindowVisible(h) or user32.IsIconic(h):
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
                if my_pid.value and pid.value == my_pid.value:
                    return True      # the ticker itself
                if dwm is not None:  # hidden "ghost" windows of apps that are not really on screen
                    cloaked = wintypes.DWORD(0)
                    if dwm.DwmGetWindowAttribute(h, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
                        return True
                ex = user32.GetWindowLongW(h, -20) & 0xFFFFFFFF
                if ex & 0x00000020 or ex & 0x08000000:   # click-through or never-active overlays (not a video)
                    return True
                cls = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(h, cls, 256)
                if cls.value in SHELL_CLASSES:
                    return True
                r = wintypes.RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                rect = [r.left, r.top, r.right, r.bottom]
                if area(rect) <= 0:
                    return True
                cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
                if user32.MonitorFromPoint(wintypes.POINT(cx, cy), 0) != hm_t:
                    return True      # centred on another monitor
                title = ctypes.create_unicode_buffer(120)
                user32.GetWindowTextW(h, title, 120)
                found.append((rect, cls.value, title.value))
            except Exception:
                pass
            return True

        user32.EnumWindows(each, 0)   # goes front to back
        full, deciding = decide_fullscreen(found, mon)
        out["full"] = full
        out["rect"] = mon if full else None
        state = (full, deciding[1] if deciding else None)
        if state != _FS_LAST[0]:   # say what it sees whenever it changes, so a problem is easy to diagnose
            _FS_LAST[0] = state
            if deciding:
                print("[full screen] %s  (front window: %s \"%s\", rect %s, monitor %s)" % (
                    "ON" if full else "off", deciding[1], deciding[2][:40], deciding[0], mon))
            else:
                print("[full screen] off  (no big window on this monitor, monitor %s)" % (mon,))
    except Exception as e:
        print("[full screen] check failed:", e)
    return out


# --------------------------------------------------------------------------
# setup screen: look up a league, save the teams, bring over an older install
# --------------------------------------------------------------------------


def norm_swid(x):
    x = str(x or "").strip()
    if x and not x.startswith("{"):
        x = "{" + x
    if x and not x.endswith("}"):
        x = x + "}"
    return x.upper() if x else x


def public_config():
    """Everything the setup screen may see: never the ESPN codes themselves."""
    cfg = read_json(CONFIG_FILE, None) or {}
    return {
        "leagues": [{"platform": str(l.get("platform") or "espn").lower(), "league_id": str(l.get("league_id", "")),
                     "name": l.get("name", ""), "username": l.get("username", ""), "median_top": l.get("median_top", 0)}
                    for l in cfg.get("leagues", [])],
        "has_espn_codes": bool(cfg.get("swid") and cfg.get("espn_s2")),
        "settings": {"delay_seconds": SETTINGS.get("delay_seconds", 30), "opacity": SETTINGS.get("opacity", 0.8)},
        "needs_setup": not bool(cfg.get("leagues")),
        "max_leagues": MAX_LEAGUES,
        "demo": DEMO,
    }


DEMO_LOOKUP = {   # the setup screen's pretend ESPN answers (demo mode only)
    "482910377": ("Sunday Showdown League", [("Gridiron Gang", "6-4"), ("Pocket Rockets", "5-5"), ("Taco Tuesday", "4-6")], "Gridiron Gang"),
    "771204856": ("Office League 2026", [("Pocket Rockets", "5-5"), ("Bench Mob", "7-3")], "Pocket Rockets"),
    "905511264": ("College Friends", [("Taco Tuesday", "4-6"), ("Waiver Wire Warriors", "8-2")], "Taco Tuesday"),
}


def lookup_espn(league_id, swid, s2, year):
    lid = str(league_id or "").strip()
    if not lid.isdigit():
        return {"ok": False, "error": "A League ID is just numbers (it is in the league's web address)."}
    if DEMO:
        time.sleep(1.0)
        hit = DEMO_LOOKUP.get(lid)
        if not hit:
            return {"ok": False, "error": "ESPN couldn't find that league (demo knows a few IDs)."}
        return {"ok": True, "league_name": hit[0], "teams": [{"name": n, "record": r} for n, r in hit[1]], "mine": hit[2]}
    cfg = read_json(CONFIG_FILE, None) or {}
    swid = norm_swid(swid or cfg.get("swid"))
    s2 = str(s2 or cfg.get("espn_s2") or "").strip()
    try:
        from espn_api.football import League
    except Exception:
        return {"ok": False, "error": "The ESPN reader is not installed (espn_api)."}
    try:
        lg = League(league_id=int(lid), year=int(year or season_year()), espn_s2=s2 or None, swid=swid or None)
    except Exception as e:
        kind = type(e).__name__
        if "Access" in kind or "401" in str(e) or "private" in str(e).lower():
            return {"ok": False, "error": "ESPN said this league is private and the two codes were not accepted. Re-copy SWID and espn_s2."}
        if "Invalid" in kind or "404" in str(e):
            return {"ok": False, "error": "ESPN couldn't find that League ID for this season."}
        return {"ok": False, "error": "Could not reach ESPN (%s)." % e}
    mine, teams = None, []
    for t in lg.teams:
        ids = [str(o.get("id", "")).upper() for o in (getattr(t, "owners", None) or []) if isinstance(o, dict)]
        if swid and swid in ids:
            mine = t.team_name
        teams.append({"name": t.team_name, "record": record_str(t)})
    name = getattr(getattr(lg, "settings", None), "name", None) or "League"
    return {"ok": True, "league_name": name, "teams": teams, "mine": mine}


def api_lookup(body):
    platform = str(body.get("platform") or "espn").lower()
    if platform == "sleeper":
        import sleeper
        return sleeper.lookup(league_id=(body.get("league_id") or "").strip() or None,
                              username=(body.get("username") or "").strip() or None)
    return lookup_espn(body.get("league_id"), body.get("swid"), body.get("espn_s2"), body.get("year"))


def old_install_dirs():
    cands = []
    if os.environ.get("TICKER_OLD_DIR"):
        cands.append(Path(os.environ["TICKER_OLD_DIR"]))
    if os.name == "nt":
        cands.append(Path("C:/Fantasy Ticker"))
        cands.append(Path(os.environ.get("USERPROFILE", "")) / "Desktop" / "Fantasy Ticker")
        cands.append(Path(os.environ.get("USERPROFILE", "")) / "Documents" / "Fantasy Ticker")
    else:
        cands.append(Path.home() / "Fantasy Ticker")
    return [c for c in cands if c and c != DATA and (c / "config.json").exists()]


def old_install_summary():
    for d in old_install_dirs():
        cfg = read_json(d / "config.json", None)
        if cfg and cfg.get("leagues"):
            st = read_json(d / "settings.json", {})
            return {"found": True, "dir": str(d), "has_codes": bool(cfg.get("swid") and cfg.get("espn_s2")),
                    "leagues": [{"platform": "espn", "league_id": str(l.get("league_id", "")), "name": l.get("name", ""),
                                 "median_top": l.get("median_top", 0)} for l in cfg["leagues"]],
                    "delay_seconds": st.get("delay_seconds", 30), "opacity": st.get("opacity", 0.8)}
    return {"found": False}


def api_import_old():
    for d in old_install_dirs():
        cfg = read_json(d / "config.json", None)
        if cfg and cfg.get("leagues"):
            for l in cfg["leagues"]:
                l.setdefault("platform", "espn")
            CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            st = read_json(d / "settings.json", {})
            for k in ("delay_seconds", "opacity", "scale"):
                if k in st:
                    SETTINGS[k] = st[k]
            save_settings()
            return {"ok": True}
    return {"ok": False, "error": "No older install found."}


def save_settings():
    if DEMO:
        return
    try:
        SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
    except Exception:
        pass


def api_save_config(body):
    leagues = []
    for l in (body.get("leagues") or [])[:MAX_LEAGUES]:
        plat = str(l.get("platform") or "espn").lower()
        lid = str(l.get("league_id") or "").strip()
        name = str(l.get("name") or "").strip()
        if not lid or not name or plat not in ("espn", "sleeper"):
            return {"ok": False, "error": "Every team needs a League ID that was checked."}
        item = {"platform": plat, "league_id": lid if plat == "sleeper" else int(lid), "name": name}
        if l.get("username"):
            item["username"] = str(l["username"]).strip()
        if l.get("median_top"):
            item["median_top"] = int(l["median_top"])
        leagues.append(item)
    if not leagues:
        return {"ok": False, "error": "Add at least one team."}
    cfg = read_json(CONFIG_FILE, None) or {}
    # keep each team's id (learned while running) so a renamed team is still found
    known = {(str(d.get("platform") or "espn"), str(d.get("league_id"))): d.get("team_id") for d in cfg.get("leagues", [])}
    for item in leagues:
        tid = known.get((item["platform"], str(item["league_id"])))
        if tid is not None:
            item["team_id"] = tid
    cfg["leagues"] = leagues
    cfg["year"] = int(body.get("year") or cfg.get("year") or season_year())
    if body.get("swid"):
        cfg["swid"] = norm_swid(body["swid"])
    if body.get("espn_s2"):
        cfg["espn_s2"] = str(body["espn_s2"]).strip()
    if any(l["platform"] == "espn" for l in leagues) and not (cfg.get("swid") and cfg.get("espn_s2")):
        return {"ok": False, "error": "ESPN teams need the two ESPN codes (SWID and espn_s2)."}
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if "delay_seconds" in body:
        SETTINGS["delay_seconds"] = int(max(0, min(120, num(body["delay_seconds"], 30))))
    if "opacity" in body:
        SETTINGS["opacity"] = round(max(0.2, min(1.0, num(body["opacity"], 0.8))), 2)
    save_settings()
    if not DEMO:
        load_provider()
    return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _local_only(self):
        """Only this computer's own pages may change settings (stops other websites from poking at them)."""
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        return host in ("localhost", "127.0.0.1", "[::1]")

    def do_POST(self):
        u = urlparse(self.path)
        if not self._local_only() or self.headers.get("X-Ticker") != "1":
            self._send(403, "forbidden", "text/plain")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except Exception:
            self._send(400, "bad request", "text/plain")
            return
        try:
            if u.path == "/api/lookup":
                out = api_lookup(body)
            elif u.path == "/api/config":
                out = api_save_config(body)
            elif u.path == "/api/import_old":
                out = api_import_old()
            else:
                self._send(404, "not found", "text/plain")
                return
        except Exception as e:
            out = {"ok": False, "error": str(e)}
        self._send(200, json.dumps(out), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/setup":
            try:
                self._send(200, (HERE / "setup.html").read_bytes(), "text/html; charset=utf-8")
            except Exception:
                self._send(500, "setup.html is missing - keep it in the same folder as ticker.py", "text/plain")
        elif u.path == "/api/config" and self._local_only():
            self._send(200, json.dumps(public_config()), "application/json")
        elif u.path == "/api/old_install" and self._local_only():
            self._send(200, json.dumps(old_install_summary()), "application/json")
        elif u.path in ("/", "/index.html"):
            try:
                self._send(200, (HERE / "ticker.html").read_bytes(), "text/html; charset=utf-8")
            except Exception:
                self._send(500, "ticker.html is missing - keep it in the same folder as ticker.py", "text/plain")
        elif u.path == "/state":
            LAST_POLL[0] = time.time()
            since = int(q.get("since", ["-1"])[0])
            now = time.time()
            cutoff = now - SETTINGS["delay_seconds"]
            with LOCK:
                snap = pick_snapshot(cutoff)
                eligible = [e for e in EVENTS if e["ts"] <= cutoff]
                top = max([e["id"] for e in eligible], default=0)
                events = [] if since < 0 else [e for e in eligible if e["id"] > since]
                payload = {
                    "week": snap["week"] if snap else None,
                    "matchups": with_field(snap["matchups"], cutoff) if snap else [],
                    "leagues": snap.get("leagues", []) if snap else [],
                    "events": events,
                    "cursor": max(since, top),
                    "delay": SETTINGS["delay_seconds"],
                    "scale": SETTINGS.get("scale", 0.8),
                    "opacity": SETTINGS.get("opacity", 0.8),
                    "muted": bool(SETTINGS.get("muted", False)),
                    "status": {"error": STATUS["error"], "age": round(now - STATUS["last_ok"], 1) if STATUS["last_ok"] else None},
                }
            self._send(200, json.dumps(payload), "application/json")
        elif u.path == "/fullscreen":
            self._send(200, json.dumps(foreground_fullscreen(q.get("hwnd", [None])[0])), "application/json")
        elif u.path == "/delay":
            cur = int(SETTINGS["delay_seconds"])
            if "set" in q:
                cur = int(q["set"][0])
            elif "delta" in q:
                cur += int(q["delta"][0])
            SETTINGS["delay_seconds"] = max(0, min(180, cur))
            if not DEMO:
                try:
                    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
                except Exception:
                    pass
            log("Stream delay is now %d seconds" % SETTINGS["delay_seconds"])
            self._send(200, json.dumps({"delay": SETTINGS["delay_seconds"]}), "application/json")
        elif u.path == "/opacity":
            cur = float(SETTINGS.get("opacity", 0.8))
            if "set" in q:
                cur = float(q["set"][0])
            elif "delta" in q:
                cur += float(q["delta"][0])
            SETTINGS["opacity"] = round(max(0.3, min(1.0, cur)), 2)
            if not DEMO:
                try:
                    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
                except Exception:
                    pass
            self._send(200, json.dumps({"opacity": SETTINGS["opacity"]}), "application/json")
        elif u.path == "/mute":
            if "set" in q:
                SETTINGS["muted"] = q["set"][0] in ("1", "true", "on")
            else:
                SETTINGS["muted"] = not SETTINGS.get("muted", False)
            if not DEMO:
                try:
                    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
                except Exception:
                    pass
            log("Sound is now %s" % ("OFF (muted)" if SETTINGS["muted"] else "ON"))
            self._send(200, json.dumps({"muted": SETTINGS["muted"]}), "application/json")
        elif u.path == "/scale":
            cur = float(SETTINGS.get("scale", 0.8))
            if "set" in q:
                cur = float(q["set"][0])
            elif "delta" in q:
                cur += float(q["delta"][0])
            SETTINGS["scale"] = round(max(0.5, min(1.2, cur)), 2)
            if not DEMO:
                try:
                    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
                except Exception:
                    pass
            self._send(200, json.dumps({"scale": SETTINGS["scale"]}), "application/json")
        else:
            self._send(404, "not found", "text/plain")


def open_window(url):
    """Open the ticker as a small app-style window (Chrome or Edge), else a normal tab."""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LocalAppData", "")
    candidates = [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for exe in candidates:
        if exe and os.path.exists(exe):
            try:
                height = int(168 * float(SETTINGS.get("scale", 0.8))) + 45
                subprocess.Popen([exe, "--app=" + url, "--window-size=1920,%d" % height])
                return
            except Exception:
                pass
    webbrowser.open(url)


def open_electron(url):
    """Frameless, see-through, always-on-top window. Needs Node.js and 'npm install' once."""
    if "--chrome" in ARGS:
        return None
    if os.name == "nt":
        exe = HERE / "node_modules" / "electron" / "dist" / "electron.exe"
    elif sys.platform == "darwin":
        exe = HERE / "node_modules" / "electron" / "dist" / "Electron.app" / "Contents" / "MacOS" / "Electron"
    else:
        exe = HERE / "node_modules" / "electron" / "dist" / "electron"
    if not exe.exists() or not (HERE / "main.js").exists():
        return None
    try:
        env = dict(os.environ)
        env["TICKER_URL"] = url
        env["TICKER_DATA"] = str(DATA)
        env["TICKER_HAS_TEAMS"] = "1" if PROVIDER[0] is not None else "0"
        env.pop("ELECTRON_RUN_AS_NODE", None)
        return subprocess.Popen([str(exe), str(HERE)], env=env, cwd=str(HERE))
    except Exception as e:
        log("Could not start the app window (%s) - using a normal window instead." % e)
        return None


LAST_POLL = [time.time()]


def idle_watchdog():
    """Installed app only: if the app window has gone (crashed or killed), stop this background program too."""
    last_tick = time.time()
    while True:
        time.sleep(5)
        now = time.time()
        if now - last_tick > 15:      # the computer was asleep: do not count that as the window being gone
            LAST_POLL[0] = now
        last_tick = now
        if now - LAST_POLL[0] > 60:
            os._exit(0)


def main():
    if os.environ.get("TICKER_EXIT_WHEN_IDLE"):
        threading.Thread(target=idle_watchdog, daemon=True).start()
    if DEMO:
        PROVIDER[0] = DemoProvider()
        for a, b in DEMO_OPP.items():
            GAME_OPP[a], GAME_OPP[b] = b, a
        log("DEMO MODE - fake plays, nothing is read from ESPN.")
    else:
        if load_provider():
            p = PROVIDER[0]
            log("Reading %d leagues every %s seconds. Stream delay: %s seconds."
                % (len(p.names), SETTINGS["poll_seconds"], SETTINGS["delay_seconds"]))
        else:
            log("No teams set up yet - the Settings screen will open so you can add them.")
    threading.Thread(target=poll_loop, args=(None,), daemon=True).start()
    if not DEMO:
        threading.Thread(target=field_loop, daemon=True).start()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print("Port %d is busy. Close any other ticker window and try again." % PORT)
        sys.exit(1)
    url = "http://localhost:%d/" % PORT
    log("Ticker is running at " + url + "  (close this window or press Ctrl+C to stop)")
    proc = None
    if not NO_OPEN:
        proc = open_electron(url)
        if proc is None:
            open_window(url if PROVIDER[0] is not None else url + "setup")
        else:
            log("Ticker window started. Ctrl+Alt+Q closes it.")
    try:
        if proc is not None:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            proc.wait()
            log("Ticker window closed.")
        else:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()


if __name__ == "__main__":
    main()
