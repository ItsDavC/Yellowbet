"""Yellow Bet - aggiornamento automatico dei dati da API-Football (api-sports.io).

Gira su GitHub Actions e scrive in data/:
  SA.json LL.json BL.json L1.json PL.json -> partite, minuti/gialli/rossi per giocatore, calendario
  coppe.json                             -> Champions League e Coppa Italia (calendario + dati giocatori)
  infortuni.json                         -> infortunati e squalificati per le prossime partite
  prev.json                              -> totali della stagione scorsa (scaricati piano piano)
  stato.json                             -> esito dell'ultimo aggiornamento (letto dall'app)

La chiave sta nei Secrets di GitHub (API_FOOTBALL_KEY), mai nel codice.
Il piano gratuito ha 100 richieste al giorno: lo script controlla quante ne restano e si ferma prima.
Le partite gia' scaricate restano nei file: ogni giro scarica solo quelle nuove (le piu' recenti per prime).
"""

import datetime as dt
import json
import os
import sys
import time

import requests

API = "https://v3.football.api-sports.io"
KEY = os.environ.get("API_FOOTBALL_KEY", "").strip()
OUT = os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")
RESERVE = int(os.environ.get("RISERVA", "3"))

LEAGUES = {  # chiave app -> (id API-Football, nome)
    "SA": (135, "Serie A"),
    "LL": (140, "Liga"),
    "BL": (78, "Bundesliga"),
    "L1": (61, "Ligue 1"),
    "PL": (39, "Premier League"),  # solo per le inglesi in Champions
}
CUPS = {"CL": (2, "Champions League"), "CI": (137, "Coppa Italia")}
FINISHED = {"FT", "AET", "PEN"}
UPCOMING = {"NS", "TBD"}
ROLE = {"G": "P", "D": "DIF", "M": "CEN", "F": "ATT", "A": "ATT"}

log_lines = []
state = {"remaining": None, "used": 0, "pause": 6.5, "last": 0.0}


class ApiError(Exception):
    pass


def log(msg):
    print(msg, flush=True)
    log_lines.append(msg)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def current_season(today=None):
    today = today or now_utc().date()
    return today.year if today.month >= 7 else today.year - 1


def call(path, **params):
    if state["remaining"] is not None and path != "/status" and state["remaining"] <= RESERVE:
        raise ApiError("richieste del giorno finite")
    wait = state["pause"] - (time.time() - state["last"])
    if wait > 0:
        time.sleep(wait)
    last_err = None
    for attempt in range(3):
        state["last"] = time.time()
        try:
            r = requests.get(API + path, params=params, headers={"x-apisports-key": KEY}, timeout=40)
        except requests.RequestException as e:
            last_err = str(e)
            time.sleep(5 + attempt * 10)
            continue
        rem = r.headers.get("x-ratelimit-requests-remaining")
        if rem is not None and rem.lstrip("-").isdigit():
            state["remaining"] = int(rem)
        if r.status_code == 429:
            last_err = "troppe richieste al minuto"
            time.sleep(65)
            continue
        if r.status_code != 200:
            last_err = f"HTTP {r.status_code}"
            time.sleep(5)
            continue
        js = r.json()
        if path != "/status":
            state["used"] += 1
        errs = js.get("errors")
        if errs:
            msg = "; ".join(f"{k}: {v}" for k, v in errs.items()) if isinstance(errs, dict) else str(errs)
            if "rateLimit" in msg or "Too many" in msg:
                last_err = msg
                time.sleep(65)
                continue
            raise ApiError(msg)
        return js
    raise ApiError(last_err or "errore sconosciuto")


def load_json(name, default=None):
    p = os.path.join(OUT, name)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(name, obj):
    os.makedirs(OUT, exist_ok=True)
    p = os.path.join(OUT, name)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(p + ".tmp", p)


def utc_str(iso):
    """'2026-12-06T17:30:00+00:00' -> '2026-12-06 17:30:00' (UTC)."""
    try:
        d = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
        return d.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, AttributeError):
        return str(iso)[:19].replace("T", " ")


def fetch_fixtures(league_id, season):
    js = call("/fixtures", league=league_id, season=season)
    teams, played, upcoming = {}, [], []
    for f in js.get("response", []):
        fx, tm, gl = f["fixture"], f["teams"], f["goals"]
        h, a = tm["home"]["id"], tm["away"]["id"]
        teams[str(h)] = tm["home"]["name"]
        teams[str(a)] = tm["away"]["name"]
        st = (fx.get("status") or {}).get("short")
        d = utc_str(fx["date"])
        if st in FINISHED:
            played.append([fx["id"], d, h, a, gl.get("home") or 0, gl.get("away") or 0])
        elif st in UPCOMING:
            upcoming.append([fx["id"], d, h, a, tm["home"]["name"], tm["away"]["name"]])
    played.sort(key=lambda r: r[1])
    upcoming.sort(key=lambda r: r[1])
    return teams, played, upcoming


def fetch_players(fixture_id, players):
    js = call("/fixtures/players", fixture=fixture_id)
    rows = []
    for side in js.get("response", []):
        tid = side["team"]["id"]
        for p in side.get("players", []):
            pl = p["player"]
            st = (p.get("statistics") or [{}])[0]
            games, cards = st.get("games") or {}, st.get("cards") or {}
            mins = games.get("minutes") or 0
            role = ROLE.get(games.get("position") or "", "")
            pid = pl["id"]
            if pid is None:
                continue
            old = players.get(str(pid))
            players[str(pid)] = [pl.get("name") or (old[0] if old else ""), role or (old[1] if old else "")]
            if mins > 0:
                rows.append([fixture_id, pid, tid, int(mins), int(cards.get("yellow") or 0), int(cards.get("red") or 0), role])
    return rows


def main():
    if not KEY:
        log("Manca la chiave API_FOOTBALL_KEY nei Secrets del repository.")
        save_json("stato.json", {"finished": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"), "sources": {}, "log": log_lines,
                                 "error": "chiave mancante"})
        sys.exit(1)
    season = current_season()
    stato = {"started": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"), "season": season, "source": "API-Football",
             "sources": {}}
    try:
        st = call("/status").get("response") or {}
        plan = (st.get("subscription") or {}).get("plan", "?")
        req = st.get("requests") or {}
        lim, cur = req.get("limit_day"), req.get("current")
        if lim is not None and cur is not None:
            state["remaining"] = lim - cur
        state["pause"] = 6.5 if str(plan).lower() == "free" else 0.25
        stato["plan"] = {"name": plan, "limit_day": lim, "used_before": cur}
        log(f"Piano {plan}: usate {cur} richieste su {lim} oggi")
    except ApiError as e:
        log(f"Stato account: ERRORE {e}")
        stato["error"] = str(e)
        stato["finished"] = now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
        stato["log"] = log_lines
        save_json("stato.json", stato)
        sys.exit(1)

    # 1) calendari (1 richiesta per competizione)
    files, cup = {}, load_json("coppe.json", {}) or {}
    if cup.get("source") != "API-Football":
        cup = {}  # file del vecchio formato (Understat): si riparte da zero
    cup.setdefault("rows", {})
    for key, (lid, name) in LEAGUES.items():
        old = load_json(f"{key}.json")
        if old and old.get("season") != season:
            old = None
        try:
            teams, played, upcoming = fetch_fixtures(lid, season)
        except ApiError as e:
            log(f"{key}: ERRORE calendario {e}")
            stato["sources"][key] = {"ok": False, "error": str(e)[:300]}
            if old:
                files[key] = old
            continue
        if not played and not upcoming:
            log(f"{key}: nessuna partita restituita (stagione {season} non disponibile nel piano?)")
        files[key] = {"v": 2, "league": key, "name": name, "season": season, "teams": teams,
                      "players": (old or {}).get("players", {}), "matches": played,
                      "rows": (old or {}).get("rows", []), "fixtures": [u[:4] for u in upcoming]}
    for key, (lid, name) in CUPS.items():
        try:
            teams, played, upcoming = fetch_fixtures(lid, season)
            cup[key] = [[u[1], u[4], u[5], None, None, u[0], u[2], u[3]] for u in upcoming]
            cup[key + "_played"] = played
            cup.setdefault("teams", {}).update(teams)
            stato["sources"][key] = {"ok": True, "fixtures": len(upcoming), "played": len(played)}
        except ApiError as e:
            log(f"{key}: ERRORE calendario {e}")
            stato["sources"][key] = {"ok": False, "error": str(e)[:300]}

    # squadre -> campionato (gli id delle squadre sono gli stessi in tutte le competizioni)
    team_league = {}
    for key in ("PL", "L1", "BL", "LL", "SA"):
        for tid in (files.get(key) or {}).get("teams", {}):
            team_league[tid] = key
    for key in CUPS:
        for r in cup.get(key, []):
            r[3] = f"{team_league[str(r[6])]}:{r[6]}" if str(r[6]) in team_league else None
            r[4] = f"{team_league[str(r[7])]}:{r[7]}" if str(r[7]) in team_league else None
    cl_teams = {str(t) for r in cup.get("CL", []) for t in (r[6], r[7])}
    cl_teams |= {str(t) for r in cup.get("CL_played", []) for t in (r[2], r[3])}

    # 2) coda delle partite finite senza dati giocatori, dalle piu' recenti
    queue = []
    for key, f in files.items():
        have = {r[0] for r in f["rows"]}
        for m in f["matches"]:
            if m[0] in have:
                continue
            if key == "PL" and str(m[2]) not in cl_teams and str(m[3]) not in cl_teams:
                continue
            queue.append((m[1], key, m[0]))
    for key in CUPS:
        have = {r[0] for r in cup["rows"].get(key, [])}
        for m in cup.get(key + "_played", []):
            if m[0] not in have:
                queue.append((m[1], key, m[0]))
    queue.sort(reverse=True)
    log(f"Partite da scaricare: {len(queue)}")

    # 3) infortuni (una volta al giorno, prima dei dettagli partita)
    inj = load_json("infortuni.json", {}) or {}
    today = now_utc().strftime("%Y-%m-%d")
    if inj.get("date") != today:
        by_fx = {}
        ok = True
        for key, lid in [("SA", 135), ("LL", 140), ("BL", 78), ("L1", 61), ("CL", 2)]:
            try:
                js = call("/injuries", league=lid, season=season)
            except ApiError as e:
                log(f"Infortuni {key}: {e}")
                ok = False
                break
            for it in js.get("response", []):
                fx = it.get("fixture") or {}
                if not fx.get("date") or utc_str(fx["date"])[:10] < today:
                    continue
                pl = it.get("player") or {}
                by_fx.setdefault(str(fx.get("id")), []).append(
                    [pl.get("id"), (it.get("team") or {}).get("id"), pl.get("type") or "", pl.get("reason") or ""])
        if ok:
            inj = {"date": today, "byFixture": by_fx}
            save_json("infortuni.json", inj)
            log(f"Infortuni/squalifiche: {sum(len(v) for v in by_fx.values())} segnalazioni in {len(by_fx)} partite")

    # 4) dati giocatori partita per partita, finche' ci sono richieste
    done = 0
    for _, key, mid in queue:
        try:
            if key in files:
                rows = fetch_players(mid, files[key]["players"])
                files[key]["rows"].extend(rows)
            else:
                pl = cup.setdefault("players", {})
                rows = fetch_players(mid, pl)
                cup["rows"].setdefault(key, []).extend(rows)
            done += 1
        except ApiError as e:
            log(f"Stop dettagli partita: {e}")
            break
    left = len(queue) - done
    log(f"Scaricate {done} partite, ne restano {left}")

    # 5) stagione scorsa, solo quando il resto e' completo
    prev = load_json("prev.json", None)
    if not prev or prev.get("season") != season - 1 or "progress" not in prev:
        prev = {"season": season - 1, "players": {}, "progress": {}, "leagues": []}
    if left == 0:
        for key in ("SA", "LL", "BL", "L1", "PL"):
            pr = prev["progress"].setdefault(key, {"page": 0, "total": None})
            while pr["total"] is None or pr["page"] < pr["total"]:
                try:
                    js = call("/players", league=LEAGUES[key][0], season=season - 1, page=pr["page"] + 1)
                except ApiError as e:
                    log(f"Stagione scorsa {key}: {e}")
                    break
                pr["total"] = (js.get("paging") or {}).get("total") or 0
                pr["page"] += 1
                for it in js.get("response", []):
                    p = it["player"]
                    v = prev["players"].setdefault(str(p["id"]), [p.get("name") or "", 0, 0, 0, ""])
                    for s in it.get("statistics") or []:
                        if (s.get("league") or {}).get("id") != LEAGUES[key][0]:
                            continue
                        g, c = s.get("games") or {}, s.get("cards") or {}
                        v[1] += g.get("minutes") or 0
                        v[2] += c.get("yellow") or 0
                        v[3] += c.get("red") or 0
                        v[4] = v[4] or ROLE.get((g.get("position") or "")[:1], "")
                if pr["total"] == 0:
                    break
            if pr["total"] is not None and pr["page"] >= pr["total"] and key not in prev["leagues"]:
                prev["leagues"].append(key)
            if state["remaining"] is not None and state["remaining"] <= RESERVE:
                break
    save_json("prev.json", prev)

    # 6) salvataggio
    stamp = now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, f in files.items():
        have = {r[0] for r in f["rows"]}
        f["missing"] = len([m for m in f["matches"] if m[0] not in have and
                            (key != "PL" or str(m[2]) in cl_teams or str(m[3]) in cl_teams)])
        f["updated"] = stamp
        save_json(f"{key}.json", f)
        stato["sources"][key] = {"ok": True, "played": len(f["matches"]), "fixtures": len(f["fixtures"]),
                                 "missing": f["missing"], "rows": len(f["rows"])}
    cup.pop("unlinked", None)
    cup["updated"] = stamp
    cup["source"] = "API-Football"
    save_json("coppe.json", cup)
    stato["queue_left"] = left
    stato["requests_used"] = state["used"]
    stato["requests_left"] = state["remaining"]
    stato["prev"] = {k: v for k, v in prev["progress"].items()}
    stato["finished"] = stamp
    stato["log"] = log_lines[-60:]
    save_json("stato.json", stato)
    log(f"Richieste usate in questo giro: {state['used']}; rimaste oggi: {state['remaining']}")
    if not files:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        import traceback
        log("ERRORE IMPREVISTO:\n" + traceback.format_exc())
        save_json("stato.json", {"finished": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"), "sources": {},
                                 "error": "errore imprevisto", "log": log_lines[-60:]})
        sys.exit(1)
