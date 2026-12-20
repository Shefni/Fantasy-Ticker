"""
Sleeper leagues for the fantasy ticker.

Turns Sleeper's free public data into the same shape the ticker already uses for ESPN
(players with points, projections and stat lines, and head-to-head games), so everything
else - alerts, touchdown banners, lineup view, win % - works the same way.

Sleeper needs no login to read a league: a username or a League ID is enough.
Nothing here is sent anywhere except to Sleeper.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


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

API = os.environ.get("SLEEPER_API", "https://api.sleeper.app/v1").rstrip("/")
STATS_API = os.environ.get("SLEEPER_STATS_API", "https://api.sleeper.com").rstrip("/")

# Sleeper's stat names -> the names the ticker uses (the ESPN ones)
STAT_MAP = {
    "pass_att": "passingAttempts", "pass_cmp": "passingCompletions", "pass_yd": "passingYards",
    "pass_td": "passingTouchdowns", "pass_int": "passingInterceptions", "pass_2pt": "passing2PtConversions",
    "rush_att": "rushingAttempts", "rush_yd": "rushingYards", "rush_td": "rushingTouchdowns",
    "rush_2pt": "rushing2PtConversions",
    "rec": "receivingReceptions", "rec_tgt": "receivingTargets", "rec_yd": "receivingYards",
    "rec_td": "receivingTouchdowns", "rec_2pt": "receiving2PtConversions",
    "fum_lost": "lostFumbles", "fum": "fumbles",
    "xpm": "madeExtraPoints", "xpa": "attemptedExtraPoints", "xpmiss": "missedExtraPoints",
    "fga": "attemptedFieldGoals", "fgmiss": "missedFieldGoals",
    "sack": "defensiveSacks", "int": "defensiveInterceptions", "fum_rec": "defensiveFumbles",
    "def_td": "defensiveTouchdowns", "safe": "defensiveSafeties", "blk_kick": "defensiveBlockedKicks",
    "pts_allow": "defensivePointsAllowed", "kr_td": "kickoffReturnTouchdowns", "pr_td": "puntReturnTouchdowns",
    "st_td": "kickoffReturnTouchdowns",
}
FG_KEYS = ("fgm_0_19", "fgm_20_29", "fgm_30_39", "fgm_40_49", "fgm_50p", "fgm_50_59", "fgm_60p")
# stats only a defence has (a quarterback's "int" is an interception he threw, so keep the two apart)
DEF_ONLY = ("sack", "int", "fum_rec", "def_td", "safe", "blk_kick", "pts_allow")
SLOT_NAMES = {"FLEX": "RB/WR/TE", "SUPER_FLEX": "OP", "REC_FLEX": "WR/TE", "WRRB_FLEX": "RB/WR",
              "DEF": "D/ST", "BN": "BE", "IDP_FLEX": "IDP"}
INJURY = {"QUESTIONABLE": "QUESTIONABLE", "DOUBTFUL": "DOUBTFUL", "OUT": "OUT", "IR": "INJURY_RESERVE",
          "SUS": "SUSPENSION", "PUP": "INJURY_RESERVE", "COV": "ACTIVE"}


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "FantasyTicker/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        return json.loads(r.read().decode("utf-8"))


def num(x, default=0.0):
    try:
        return float(x)
    except Exception:
        return default


# --------------------------------------------------------------------------
# the objects the ticker reads (same attribute names as ESPN's)
# --------------------------------------------------------------------------


class SPlayer:
    def __init__(self, pid, info, slot, points, proj, stats, scoring, is_def):
        self.playerId = info.get("espn") or pid     # ESPN's id gives the right head-shot photo
        self.sleeper_id = pid
        self.name = info.get("name") or ("Player " + str(pid))
        self.position = "D/ST" if is_def else (info.get("pos") or "")
        self.slot_position = slot
        self.proTeam = info.get("team") or ""
        self.points = points
        self.projected_points = proj
        self.game_played = None       # the ticker uses the NFL scoreboard for how far along each game is
        self.injuryStatus = INJURY.get(str(info.get("injury") or "").upper(), "ACTIVE")
        bd, pb = {}, {}
        for k, v in (stats or {}).items():
            if not isinstance(v, (int, float)):
                continue
            if k in DEF_ONLY and not is_def:
                continue
            if k in STAT_MAP:
                bd[STAT_MAP[k]] = float(v)
                w = scoring.get(k)
                if isinstance(w, (int, float)) and w and not (k == "pts_allow"):
                    pb[STAT_MAP[k]] = round(float(v) * w, 4)
        fgs = num((stats or {}).get("fgm"), 0.0) or sum(num((stats or {}).get(k)) for k in FG_KEYS)
        if fgs:
            bd["madeFieldGoals"] = fgs
            pb["madeFieldGoals"] = round(sum(num((stats or {}).get(k)) * num(scoring.get(k)) for k in FG_KEYS) or fgs * num(scoring.get("fgm")), 4)
        if "xpm" in (stats or {}) and scoring.get("xpm"):
            pb["madeExtraPoints"] = round(num(stats.get("xpm")) * num(scoring.get("xpm")), 4)
        self.breakdown = bd
        self.points_breakdown = pb


class STeam:
    def __init__(self, name, wins=0, losses=0, ties=0, team_id=None, owner_name=None):
        self.team_name = name
        self.wins, self.losses, self.ties = wins, losses, ties
        self.team_id = team_id          # Sleeper roster id: stays the same when the team is renamed
        self.owner_name = owner_name    # the owner's Sleeper username


class SGame:
    def __init__(self, home, away, home_lineup, away_lineup, home_score, away_score):
        self.home_team, self.away_team = home, away
        self.home_lineup, self.away_lineup = home_lineup, away_lineup
        self.home_score, self.away_score = home_score, away_score


# --------------------------------------------------------------------------
# Sleeper's big player list (names, positions, teams): about 5 MB, so keep a copy for a day
# --------------------------------------------------------------------------

_PLAYERS = {"at": 0.0, "data": None}


def load_players(cache_file=None):
    if _PLAYERS["data"] is not None and time.time() - _PLAYERS["at"] < 6 * 3600:
        return _PLAYERS["data"]
    cache = Path(cache_file) if cache_file else None
    if cache and cache.exists() and time.time() - cache.stat().st_mtime < 24 * 3600:
        try:
            _PLAYERS["data"] = json.loads(cache.read_text(encoding="utf-8"))
            _PLAYERS["at"] = time.time()
            return _PLAYERS["data"]
        except Exception:
            pass
    raw = fetch(API + "/players/nfl", timeout=60)
    slim = {}
    for pid, p in raw.items():
        pos = p.get("position")
        if pos not in ("QB", "RB", "WR", "TE", "K", "DEF"):
            continue
        if pos == "DEF":
            name = ((p.get("first_name") or p.get("team") or "") + " D/ST").strip()
        else:
            name = p.get("full_name") or ((p.get("first_name") or "") + " " + (p.get("last_name") or "")).strip()
        slim[str(pid)] = {"name": name, "pos": pos, "team": p.get("team") or "", "injury": p.get("injury_status") or "",
                          "espn": p.get("espn_id")}
    _PLAYERS["data"], _PLAYERS["at"] = slim, time.time()
    if cache:
        try:
            cache.write_text(json.dumps(slim), encoding="utf-8")
        except Exception:
            pass
    return slim


_FEED = {}


def feed(kind, season, week, ttl):
    """Stats ("stats") or projections ("projections") for every player this week: {sleeper id: {stat: value}}.
    Shared by all leagues so two Sleeper leagues do not download it twice."""
    key = (kind, season, week)
    hit = _FEED.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    url = "%s/%s/nfl/%s/%s?season_type=regular" % (STATS_API, kind, season, week)
    data = fetch(url, timeout=40)
    out = {}
    items = data.values() if isinstance(data, dict) else data
    for it in items:
        if isinstance(it, dict) and it.get("player_id") is not None and isinstance(it.get("stats"), dict):
            out[str(it["player_id"])] = it["stats"]
    _FEED[key] = (time.time(), out)
    return out


def nfl_state():
    try:
        return fetch(API + "/state/nfl", timeout=15)
    except Exception:
        return {}


# --------------------------------------------------------------------------
# lookups for the setup screen
# --------------------------------------------------------------------------


def current_season():
    st = nfl_state()
    return str(st.get("league_season") or st.get("season") or time.strftime("%Y"))


def team_label(user, roster):
    meta = (user or {}).get("metadata") or {}
    return (meta.get("team_name") or (user or {}).get("display_name") or (user or {}).get("username")
            or ("Team " + str(roster.get("roster_id"))))


def record_of(roster):
    s = roster.get("settings") or {}
    return int(s.get("wins") or 0), int(s.get("losses") or 0), int(s.get("ties") or 0)


def lookup(league_id=None, username=None):
    """Used by the setup screen. With only a username: that person's Sleeper leagues this season.
    With a League ID: the league's name and teams, and which one is the user's."""
    try:
        user = None
        if username:
            user = fetch("%s/user/%s" % (API, urllib.parse.quote(username.strip())))
            if not user or not user.get("user_id"):
                return {"ok": False, "error": "Sleeper doesn't know that username."}
        if not league_id:
            if not user:
                return {"ok": False, "error": "Enter a Sleeper username or a League ID."}
            season = current_season()
            lgs = fetch("%s/user/%s/leagues/nfl/%s" % (API, user["user_id"], season)) or []
            return {"ok": True, "leagues": [{"league_id": str(l["league_id"]), "name": l.get("name", "League")} for l in lgs]}
        lg = fetch("%s/league/%s" % (API, str(league_id).strip()))
        if not lg or not lg.get("league_id"):
            return {"ok": False, "error": "Sleeper couldn't find that League ID."}
        users = {u["user_id"]: u for u in (fetch("%s/league/%s/users" % (API, league_id)) or [])}
        rosters = fetch("%s/league/%s/rosters" % (API, league_id)) or []
        teams, mine = [], None
        for r in rosters:
            u = users.get(r.get("owner_id"))
            w, l, t = record_of(r)
            name = team_label(u, r)
            teams.append({"roster_id": r.get("roster_id"), "name": name, "record": "%d-%d" % (w, l),
                          "owner": (u or {}).get("username", "")})
            if user and r.get("owner_id") == user["user_id"]:
                mine = name
        return {"ok": True, "league_name": lg.get("name", "League"), "teams": teams, "mine": mine}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": "Sleeper said no (%s). Check the number and try again." % e.code}
    except Exception as e:
        return {"ok": False, "error": "Could not reach Sleeper (%s)." % e}


# --------------------------------------------------------------------------
# one league, live
# --------------------------------------------------------------------------


class SleeperLeague:
    def __init__(self, league_id, data_dir=None):
        self.league_id = str(league_id)
        self.cache_file = (Path(data_dir) / "sleeper_players.json") if data_dir else None
        self.league = None
        self.users = {}
        self.rosters = []
        self.made = 0.0
        self.warned = set()

    def _warn(self, key, msg):
        if key not in self.warned:
            self.warned.add(key)
            print(msg, flush=True)

    def _load(self):
        if self.league is None or time.time() - self.made > 20 * 60:
            self.league = fetch("%s/league/%s" % (API, self.league_id))
            if not self.league or not self.league.get("league_id"):
                raise RuntimeError("Sleeper league %s not found" % self.league_id)
            self.users = {u["user_id"]: u for u in (fetch("%s/league/%s/users" % (API, self.league_id)) or [])}
            self.rosters = fetch("%s/league/%s/rosters" % (API, self.league_id)) or []
            self.made = time.time()

    def reset(self):
        self.made = 0.0

    def games(self):
        """([games], week) for this week, in the same shape as ESPN's box scores."""
        self._load()
        st = nfl_state()
        week = int(st.get("week") or 1)
        if week < 1:
            week = 1
        season = str(st.get("season") or self.league.get("season") or time.strftime("%Y"))
        scoring = {k: v for k, v in (self.league.get("scoring_settings") or {}).items() if isinstance(v, (int, float))}
        positions = list(self.league.get("roster_positions") or [])
        slots = [p for p in positions if p != "BN"]
        matchups = fetch("%s/league/%s/matchups/%d" % (API, self.league_id, week)) or []
        players = load_players(self.cache_file)
        try:
            stats = feed("stats", season, week, ttl=10)
        except Exception as e:
            stats = {}
            self._warn("stats", "Sleeper stat lines are not available right now (%s) - points still work." % e)
        try:
            projs = feed("projections", season, week, ttl=600)
        except Exception as e:
            projs = {}
            self._warn("proj", "Sleeper projections are not available right now (%s)." % e)
        rec = num(scoring.get("rec"), 0.0)
        by_roster = {r.get("roster_id"): r for r in self.rosters}

        def team_of(rid):
            r = by_roster.get(rid, {})
            u = self.users.get(r.get("owner_id"))
            w, l, t = record_of(r)
            return STeam(team_label(u, {"roster_id": rid}), w, l, t, team_id=rid,
                         owner_name=str((u or {}).get("username") or (u or {}).get("display_name") or "").lower() or None)

        def projected(pid):
            ps = projs.get(pid) or {}
            if not ps:
                return 0.0
            total, hit = 0.0, False
            for k, v in ps.items():
                w = scoring.get(k)
                if isinstance(v, (int, float)) and isinstance(w, (int, float)) and w:
                    total += v * w
                    hit = True
            if hit and total > 0:
                return round(total, 2)
            for k in ("pts_ppr" if rec >= 1 else ("pts_half_ppr" if rec >= 0.5 else "pts_std"), "pts_ppr", "pts_half_ppr", "pts_std"):
                if isinstance(ps.get(k), (int, float)):
                    return round(float(ps[k]), 2)
            return 0.0

        def lineup(m):
            out = []
            pp = m.get("players_points") or {}
            for i, pid in enumerate(m.get("starters") or []):
                pid = str(pid)
                if pid in ("0", "", "None"):
                    continue
                raw_slot = slots[i] if i < len(slots) else "FLEX"
                info = players.get(pid) or {"name": "Player " + pid}
                is_def = raw_slot == "DEF" or info.get("pos") == "DEF"
                out.append(SPlayer(pid, info, SLOT_NAMES.get(raw_slot, raw_slot), num(pp.get(pid)), projected(pid),
                                   stats.get(pid), scoring, is_def))
            return out

        games, groups = [], {}
        for m in matchups:
            groups.setdefault(m.get("matchup_id"), []).append(m)
        for mid, ms in groups.items():
            if len(ms) == 1:   # a bye week, or a league with an odd number of teams
                a = ms[0]
                games.append(SGame(team_of(a.get("roster_id")), STeam(None), lineup(a), [], num(a.get("points")), 0.0))
            else:
                a, b = ms[0], ms[1]
                games.append(SGame(team_of(a.get("roster_id")), team_of(b.get("roster_id")), lineup(a), lineup(b),
                                   num(a.get("points")), num(b.get("points"))))
        return games, week
