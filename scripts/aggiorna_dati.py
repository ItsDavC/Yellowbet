"""Yellow Bet - aggiornamento automatico dei dati.

Gira su GitHub Actions (vedi .github/workflows/aggiorna.yml) e scrive in data/:
  SA.json LL.json BL.json L1.json PL.json  -> partite, rose partita per partita (minuti, gialli, rossi), calendario
  prev.json                                -> totali della stagione precedente per giocatore (prior)
  coppe.json                               -> calendario Champions League con le squadre collegate ai dati
  stato.json                               -> esito dell'ultimo aggiornamento (letto dall'app)

Fonte giocatori: understat.com (endpoint JSON usati dal sito stesso).
Le partite gia' scaricate restano in cache nei file JSON: ogni notte si scaricano solo quelle nuove.
"""

import datetime as dt
import difflib
import json
import os
import re
import sys
import time
import unicodedata

import requests

BASE = "https://understat.com"
LEAGUES = {  # chiave app -> slug Understat
    "SA": ("Serie_A", "Serie A"),
    "LL": ("La_liga", "Liga"),
    "BL": ("Bundesliga", "Bundesliga"),
    "L1": ("Ligue_1", "Ligue 1"),
    "PL": ("EPL", "Premier League"),  # serve solo per le inglesi in Champions
}
OUT = os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")
MAX_MATCH_REQUESTS = int(os.environ.get("MAX_MATCH_REQUESTS", "1500"))
PAUSE = float(os.environ.get("PAUSE", "0.6"))
BETING_EUROPE = os.environ.get("BETING_EUROPE", "https://new-app-23c44e.netlify.app/data/europe.json")

ROLE = {  # posizione Understat nella partita -> ruolo app
    "GK": "P",
    "DC": "DC",
    "DR": "TE", "DL": "TE", "DMR": "TE", "DML": "TE",
    "DMC": "MED",
    "MC": "CEN", "MR": "CEN", "ML": "CEN",
    "AMC": "TRQ", "AMR": "TRQ", "AML": "TRQ",
    "FW": "ATT", "FWR": "ATT", "FWL": "ATT",
    "Sub": "S",
}

log_lines = []


def log(msg):
    print(msg, flush=True)
    log_lines.append(msg)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def current_season(today=None):
    today = today or now_utc().date()
    return today.year if today.month >= 7 else today.year - 1


session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9",
})
_cookies_ok = False


def api(path):
    global _cookies_ok
    if not _cookies_ok:
        try:
            session.get(BASE, timeout=30)
        except requests.RequestException as e:
            log(f"Homepage Understat non raggiungibile: {e}")
        _cookies_ok = True
    url = BASE + path
    last = None
    for attempt in range(4):
        try:
            r = session.get(url, timeout=30, headers={"X-Requested-With": "XMLHttpRequest", "Referer": BASE + "/"})
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last = str(e)
        time.sleep(2 + attempt * 4)
    raise RuntimeError(f"{url}: {last}")


def i(x, d=0):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return d


def load_json(name):
    p = os.path.join(OUT, name)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return None


def save_json(name, obj):
    os.makedirs(OUT, exist_ok=True)
    p = os.path.join(OUT, name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)


def first_role(pos_string):
    """Ruolo grezzo dalla stringa della lista giocatori (es. 'D M S')."""
    t = (pos_string or "").split()
    if not t:
        return ""
    return {"GK": "P", "D": "DC", "M": "CEN", "F": "ATT"}.get(t[0], "")


def update_league(key, season, budget):
    slug, name = LEAGUES[key]
    old = load_json(f"{key}.json")
    if not old or old.get("season") != season:
        old = None
    data = api(f"/getLeagueData/{slug}/{season}")
    teams = {}
    for t in (data.get("teams") or {}).values():
        teams[str(t["id"])] = t["title"]
    matches, fixtures = [], []
    for m in data.get("dates") or []:
        h, a = i(m["h"]["id"]), i(m["a"]["id"])
        teams.setdefault(str(h), m["h"]["title"])
        teams.setdefault(str(a), m["a"]["title"])
        if m.get("isResult") in (True, "true", 1):
            matches.append([i(m["id"]), m["datetime"], h, a, i(m["goals"]["h"]), i(m["goals"]["a"])])
        else:
            fixtures.append([i(m["id"]), m["datetime"], h, a])
    matches.sort(key=lambda r: r[1])
    fixtures.sort(key=lambda r: r[1])

    players = {}
    for p in data.get("players") or []:
        players[str(p["id"])] = [p["player_name"], first_role(p.get("position"))]

    rows_by_match = {}
    if old:
        for r in old.get("rows", []):
            rows_by_match.setdefault(r[0], []).append(r)
        for pid, v in (old.get("players") or {}).items():
            players.setdefault(pid, v)
    done = set(rows_by_match)
    todo = [m for m in matches if m[0] not in done]
    fetched, failed = 0, 0
    for m in todo:
        if budget[0] <= 0:
            break
        budget[0] -= 1
        try:
            md = api(f"/getMatchData/{m[0]}")
        except RuntimeError as e:
            failed += 1
            log(f"  {key} partita {m[0]}: {e}")
            continue
        rows = []
        for side in ("h", "a"):
            for p in (md.get("rosters") or {}).get(side, {}).values():
                pid = i(p["player_id"])
                players.setdefault(str(pid), [p.get("player", ""), ""])
                rows.append([m[0], pid, i(p["team_id"]), i(p["time"]), i(p["yellow_card"]), i(p["red_card"]),
                             ROLE.get(p.get("position", ""), "")])
        if rows:
            rows_by_match[m[0]] = rows
            fetched += 1
        time.sleep(PAUSE)

    # ruolo prevalente nelle partite di questa stagione (esclusi gli ingressi dalla panchina)
    count = {}
    for rows in rows_by_match.values():
        for r in rows:
            if r[6] and r[6] != "S":
                count.setdefault(str(r[1]), {}).setdefault(r[6], 0)
                count[str(r[1])][r[6]] += 1
    for pid, c in count.items():
        if pid in players:
            players[pid][1] = max(c.items(), key=lambda kv: kv[1])[0]

    played_ids = {m[0] for m in matches}
    rows_all = [r for mid in sorted(rows_by_match) if mid in played_ids for r in rows_by_match[mid]]
    missing = len([m for m in matches if m[0] not in rows_by_match])
    out = {
        "v": 1, "league": key, "name": name, "season": season,
        "updated": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "teams": teams, "players": players,
        "matches": matches, "rows": rows_all, "fixtures": fixtures,
        "missing": missing,
    }
    save_json(f"{key}.json", out)
    log(f"{key}: {len(matches)} giocate, {len(fixtures)} in calendario, {fetched} nuove scaricate, "
        f"{failed} errori, {missing} ancora mancanti")
    return {"ok": True, "played": len(matches), "fixtures": len(fixtures), "new": fetched, "missing": missing,
            "errors": failed}


def update_prev(season):
    prev_season = season - 1
    old = load_json("prev.json")
    if old and old.get("season") == prev_season and len(old.get("leagues", [])) == len(LEAGUES):
        log("prev.json gia' completo")
        return {"ok": True, "cached": True}
    players, leagues_ok = {}, []
    for key, (slug, _) in LEAGUES.items():
        try:
            data = api(f"/getLeagueData/{slug}/{prev_season}")
        except RuntimeError as e:
            log(f"prev {key}: {e}")
            continue
        for p in data.get("players") or []:
            pid = str(p["id"])
            v = players.setdefault(pid, [p["player_name"], 0, 0, 0, first_role(p.get("position"))])
            v[1] += i(p.get("time"))
            v[2] += i(p.get("yellow_cards"))
            v[3] += i(p.get("red_cards"))
        leagues_ok.append(key)
        time.sleep(PAUSE)
    save_json("prev.json", {"season": prev_season, "leagues": leagues_ok, "players": players})
    log(f"prev.json: {len(players)} giocatori ({', '.join(leagues_ok)})")
    return {"ok": bool(leagues_ok), "players": len(players)}


# ---------- Champions League: calendario e collegamento squadre ----------

ALIAS = {
    "paris sg": "paris saint germain", "psg": "paris saint germain", "paris saint-germain": "paris saint germain",
    "ath madrid": "atletico madrid", "atletico de madrid": "atletico madrid", "atletico": "atletico madrid",
    "man city": "manchester city", "man united": "manchester united", "man utd": "manchester united",
    "rb leipzig": "rasenballsport leipzig", "leipzig": "rasenballsport leipzig",
    "dortmund": "borussia dortmund", "leverkusen": "bayer leverkusen", "bayer 04 leverkusen": "bayer leverkusen",
    "ein frankfurt": "eintracht frankfurt", "frankfurt": "eintracht frankfurt",
    "m'gladbach": "borussia m.gladbach", "gladbach": "borussia m.gladbach",
    "bayern munchen": "bayern munich", "bayern": "bayern munich", "fc bayern munchen": "bayern munich",
    "betis": "real betis", "sociedad": "real sociedad", "ath bilbao": "athletic club", "athletic bilbao": "athletic club",
    "internazionale": "inter", "inter milan": "inter", "milan": "ac milan",
    "stuttgart": "vfb stuttgart", "newcastle": "newcastle united", "spurs": "tottenham",
    "tottenham hotspur": "tottenham", "nott'm forest": "nottingham forest", "nottm forest": "nottingham forest",
    "wolves": "wolverhampton wanderers", "brighton & hove albion": "brighton", "olympique lyonnais": "lyon",
    "olympique de marseille": "marseille", "hellas verona": "verona", "celta": "celta vigo", "espanol": "espanyol",
    "vallecano": "rayo vallecano", "mainz": "mainz 05", "fc koln": "fc cologne", "koln": "fc cologne",
    "st etienne": "saint-etienne", "west ham united": "west ham", "sporting cp": "sporting lisbon",
}
NOISE = {"fc", "cf", "ac", "as", "ssc", "sc", "afc", "calcio", "club", "1913", "1907", "1909", "sv", "vfl", "tsg"}


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().strip()
    return re.sub(r"\s+", " ", s)


def norm_tokens(s):
    return " ".join(t for t in re.split(r"[^a-z0-9.']+", norm(s)) if t and t not in NOISE)


def build_team_index():
    idx = {}
    for key in LEAGUES:
        d = load_json(f"{key}.json")
        if not d:
            continue
        for tid, title in d["teams"].items():
            ref = f"{key}:{tid}"
            idx[norm(title)] = ref
            idx[norm_tokens(title)] = ref
    return idx


def link_team(name, idx):
    n = norm(name)
    n = ALIAS.get(n, n)
    if n in idx:
        return idx[n]
    t = norm_tokens(n)
    if t in idx:
        return idx[t]
    close = difflib.get_close_matches(t, list(idx), n=1, cutoff=0.9)
    return idx[close[0]] if close else None


def fetch_cl_fixtures(season):
    """Prova piu' fonti; restituisce lista [dataISO, casa, trasferta] e il nome della fonte."""
    tries = [
        (f"https://fixturedownload.com/feed/json/champions-league-{season}", "fixturedownload"),
        (f"https://fixturedownload.com/feed/json/uefa-champions-league-{season}", "fixturedownload"),
    ]
    for url, src in tries:
        try:
            r = requests.get(url, timeout=30, headers={"User-Agent": session.headers["User-Agent"]})
            if r.status_code == 200:
                js = r.json()
                out = []
                for m in js:
                    d = (m.get("DateUtc") or "").replace("Z", "").strip()
                    if m.get("HomeTeam") and m.get("AwayTeam") and d:
                        out.append([d[:16].replace(" ", "T"), m["HomeTeam"], m["AwayTeam"]])
                if out:
                    return out, src + " " + url
        except (requests.RequestException, ValueError) as e:
            log(f"CL {url}: {e}")
    try:
        r = requests.get(BETING_EUROPE, timeout=30)
        if r.status_code == 200:
            js = r.json()
            out = [[m[0], m[2], m[3]] for m in js.get("matches", []) if len(m) >= 4 and m[1] == "CL"]
            if out:
                return out, "BETing europe.json"
    except (requests.RequestException, ValueError) as e:
        log(f"CL BETing: {e}")
    return [], None


def update_cups(season):
    idx = build_team_index()
    cl, src = fetch_cl_fixtures(season)
    if not cl:
        old = load_json("coppe.json")
        log("CL: nessuna fonte disponibile, tengo il file precedente")
        return {"ok": False, "kept": bool(old)}
    out, unlinked = [], set()
    for d, h, a in cl:
        rh, ra = link_team(h, idx), link_team(a, idx)
        for nm, rf in ((h, rh), (a, ra)):
            if not rf:
                unlinked.add(nm)
        out.append([d, h, a, rh, ra])
    out.sort(key=lambda r: r[0])
    save_json("coppe.json", {"updated": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"), "source": src, "CL": out,
                             "unlinked": sorted(unlinked)})
    log(f"CL: {len(out)} partite da {src}; squadre senza dati giocatori: {len(unlinked)}")
    return {"ok": True, "matches": len(out), "source": src}


def main():
    season = current_season()
    log(f"Stagione Understat {season} ({season}/{(season + 1) % 100:02d})")
    stato = {"started": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"), "season": season, "sources": {}}
    budget = [MAX_MATCH_REQUESTS]
    ok_leagues = 0
    for key in LEAGUES:
        try:
            stato["sources"][key] = update_league(key, season, budget)
            ok_leagues += 1
        except Exception as e:  # noqa: BLE001
            log(f"{key}: ERRORE {e}")
            stato["sources"][key] = {"ok": False, "error": str(e)[:300]}
    try:
        stato["sources"]["prev"] = update_prev(season)
    except Exception as e:  # noqa: BLE001
        log(f"prev: ERRORE {e}")
        stato["sources"]["prev"] = {"ok": False, "error": str(e)[:300]}
    try:
        stato["sources"]["CL"] = update_cups(season)
    except Exception as e:  # noqa: BLE001
        log(f"CL: ERRORE {e}")
        stato["sources"]["CL"] = {"ok": False, "error": str(e)[:300]}
    stato["finished"] = now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
    stato["log"] = log_lines[-60:]
    save_json("stato.json", stato)
    if ok_leagues == 0:
        log("Nessun campionato aggiornato: Understat non risponde a GitHub.")
        sys.exit(1)


if __name__ == "__main__":
    main()
