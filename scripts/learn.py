"""Self-learning for the Whale Scanner.

Every run (every 30 min) this:
  1. LOGS each live pick the scanner could make: a market/side held by an eligible capper
     (up over 30 days and 12 months), with the signals known at that moment.
  2. GRADES logged picks once their market settles (Polymarket gamma API, free).
  3. LEARNS which signals beat the price: edge = win rate minus price paid.
     Small samples are shrunk toward zero, so a lucky week can't move anything.
  4. Writes data/model.json, which the page uses to nudge each leg's score.

Your core rules (eligible cappers, bankroll-based bet size) are never changed by this.
"""
import json
import os
import statistics
import sys
import time
import urllib.parse

MIN_N = 40          # settled picks a signal needs before it can move scores
SHRINK = 60         # how strongly small samples are pulled toward "no effect"
MAX_ADJ = 6.0       # most points one signal can add/remove
MAX_TOTAL = 15.0    # most points all signals together can add/remove (enforced on the page)
KEEP_SETTLED = 4000
GAMMA = "https://gamma-api.polymarket.com/markets"


def ptype(title):
    t = str(title or "").lower()
    if any(k in t for k in ("points", "rebounds", "assists", "threes", "yards", "receptions", "touchdown",
                             "strikeouts", "home run", "shots on", "saves", "goalscorer", "to score")) and ":" in t:
        return "prop"
    if "o/u" in t or "over/under" in t or "total" in t:
        return "total"
    if "spread" in t or "handicap" in t or "(-" in t or "(+" in t:
        return "spread"
    return "ml"


def pxb(p):
    return "<35" if p < 0.35 else "35-55" if p < 0.55 else "55-75" if p < 0.75 else "75+"


def keys_of(f):
    """Signal keys for one pick. The page builds the exact same keys (learnKeys in whale.html)."""
    k = ["all", "sport:" + f["sport"], "type:" + f["type"], "cap:" + ("3+" if f["cap"] >= 3 else str(f["cap"])),
         "big:" + ("yes" if f["big"] else "no"), "px:" + pxb(f["px"])]
    if f.get("pw"):
        k.append("pw:" + f["pw"])
    if f.get("smart"):
        k.append("smart:yes")
    if f.get("trend"):
        k.append("trend:" + f["trend"])
    if f.get("linked"):
        k.append("linked:yes")
    if f.get("hot"):
        k.append("form:hot")
    return k


LABELS = {"all": "All scanner picks", "type:ml": "Moneylines", "type:spread": "Spreads", "type:total": "Totals (O/U)",
          "type:prop": "Player props", "cap:1": "1 capper on it", "cap:2": "2 cappers agree", "cap:3+": "3+ cappers agree",
          "big:yes": "🔥 Big bets (vs their bankroll)", "big:no": "Normal-size bets", "px:<35": "Long shots (under 35¢)",
          "px:35-55": "Coin flips (35–55¢)", "px:55-75": "Favorites (55–75¢)", "px:75+": "Heavy favorites (75¢+)",
          "pw:agree": "🐳 Polywhaler money agrees", "pw:against": "🐳 Polywhaler money against", "pw:none": "No clear whale money",
          "smart:yes": "🎓 Smart/Genius capper on it", "trend:up": "📈 Capper rising", "trend:down": "📉 Capper falling",
          "linked:yes": "🔗 Linked wallets on it", "form:hot": "Capper on a hot streak"}


def label(k):
    return LABELS.get(k) or (k.split(":", 1)[1] if k.startswith("sport:") else k)


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def run(out_dir, lb, pos, pw, get, sport_of, wallet_of):
    now = time.time()
    log_path = os.path.join(out_dir, "learn_log.json")
    L = _load(log_path, {"open": {}, "done": []})
    O, D = L.get("open") or {}, L.get("done") or []
    pw = pw or {}
    SM, PMS = pw.get("sm") or {}, pw.get("pms") or {}
    form = {wallet_of(r): ((r.get("recent") or {}).get("form") == "hot") for r in lb}
    eligible = {wallet_of(r) for r in lb if not r.get("drop")}

    # ---- 1. log live picks
    legs = {}
    for w, rows in (pos or {}).items():
        w = str(w).lower()
        if w not in eligible or not isinstance(rows, list):
            continue
        sizes = [r.get("initialValue") or 0 for r in rows if (r.get("initialValue") or 0) > 0]
        med = statistics.median(sizes) if len(sizes) >= 5 else None
        for r in rows:
            cp, slug = r.get("curPrice"), r.get("slug")
            if not slug or r.get("redeemable") or cp is None or not 0.05 < cp < 0.95:
                continue
            if now - (r.get("lastAt") or r.get("boughtAt") or 0) > 2 * 86400:
                continue  # only fresh bets count as live picks
            sp = sport_of(str(r.get("title") or "") + " " + str(slug))
            if sp == "Other":
                continue
            k = slug + "|" + str(r.get("outcome"))
            g = legs.setdefault(k, {"slug": slug, "o": r.get("outcome"), "title": r.get("title"), "end": r.get("endDate"),
                                    "sport": sp, "type": ptype(r.get("title")), "px": cp, "ws": set(), "cl": set(), "big": False,
                                    "smart": False, "tu": False, "td": False, "hot": False})
            g["ws"].add(w)
            s = SM.get(w) or {}
            g["cl"].add("c:" + s["cl"][0]["id"] if s.get("cl") else w)
            if med and (r.get("initialValue") or 0) >= 2 * med:
                g["big"] = True
            if s.get("tier") in ("smart", "genius"):
                g["smart"] = True
            if (s.get("tr") or 0) >= 3:
                g["tu"] = True
            if (s.get("tr") or 0) <= -3:
                g["td"] = True
            if form.get(w):
                g["hot"] = True
    for k, g in legs.items():
        m = PMS.get(g["slug"])
        pwv = None
        if m:
            o = str(g["o"]).lower()
            on = ag = 0
            for kk, z in m.items():
                if kk == o:
                    on += z["b"]; ag += z["s"]
                else:
                    ag += z["b"]; on += z["s"]
            pwv = "none" if on + ag < 5000 else "agree" if on >= 2 * ag else "against" if ag >= 2 * on else "none"
        f = {"sport": g["sport"], "type": g["type"], "cap": len(g["cl"]), "big": g["big"], "px": round(g["px"], 3),
             "pw": pwv, "smart": g["smart"], "trend": "up" if g["tu"] else "down" if g["td"] else None,
             "linked": len(g["ws"]) > len(g["cl"]), "hot": g["hot"]}
        old = O.get(k)
        if old:  # keep the first price; let the signals firm up until the game
            f["px"] = old["f"]["px"]
            f["cap"] = max(f["cap"], old["f"]["cap"])
            f["big"] = f["big"] or old["f"]["big"]
            old["f"] = f
            old["seen"] = int(now)
        else:
            O[k] = {"slug": g["slug"], "o": g["o"], "title": g["title"], "end": g["end"], "t": int(now), "seen": int(now), "f": f}

    # ---- 2. grade settled picks
    due = [k for k, v in O.items() if v.get("end") and str(v["end"])[:10] <= time.strftime("%Y-%m-%d", time.gmtime(now))]
    due.sort(key=lambda k: O[k].get("chk") or 0)
    checked = graded = 0
    for k in due[:150]:
        v = O[k]
        v["chk"] = int(now)
        checked += 1
        try:
            # finished markets are only returned when asked for with closed=true
            j = get(GAMMA + "?closed=true&slug=" + urllib.parse.quote(v["slug"]))
            m = (j[0] if isinstance(j, list) and j else (j if isinstance(j, dict) else {})) or {}
            if not m.get("closed"):
                if now - v["t"] > 14 * 86400:
                    del O[k]  # never settled (cancelled / delisted)
                continue
            outs = m.get("outcomes"); prs = m.get("outcomePrices")
            outs = json.loads(outs) if isinstance(outs, str) else outs or []
            prs = [float(x) for x in (json.loads(prs) if isinstance(prs, str) else prs or [])]
            idx = [i for i, x in enumerate(outs) if str(x).lower() == str(v["o"]).lower()]
            if not idx or len(prs) != len(outs):
                del O[k]; continue
            p = prs[idx[0]]
            if 0.02 < p < 0.98:
                del O[k]; continue  # void / 50-50 resolution
            D.append({"f": v["f"], "w": 1 if p >= 0.98 else 0, "t": v["t"], "g": int(now), "title": v["title"], "o": v["o"], "end": v.get("end")})
            del O[k]
            graded += 1
        except Exception as e:
            print("learn grade fail", v["slug"], str(e)[:80], file=sys.stderr)
        time.sleep(0.05)
    D = D[-KEEP_SETTLED:]
    with open(log_path, "w") as fh:
        json.dump({"open": O, "done": D}, fh, separators=(",", ":"))

    # ---- 3. learn
    st = {}
    for d in D:
        for k in keys_of(d["f"]):
            a = st.setdefault(k, {"n": 0, "w": 0, "px": 0.0})
            a["n"] += 1; a["w"] += d["w"]; a["px"] += d["f"]["px"]
    base = st.get("all")
    base_edge = (base["w"] - base["px"]) / base["n"] if base and base["n"] else 0.0
    feats = {}
    for k, a in st.items():
        edge = (a["w"] - a["px"]) / a["n"]
        rel = edge - (base_edge if k != "all" else 0.0)       # vs the scanner's average pick
        shr = rel * a["n"] / (a["n"] + SHRINK)                 # shrink small samples toward 0
        adj = 0.0 if (a["n"] < MIN_N or k == "all") else max(-MAX_ADJ, min(MAX_ADJ, round(shr * 100 * 0.6, 1)))
        feats[k] = {"lab": label(k), "n": a["n"], "w": a["w"], "wr": round(a["w"] / a["n"], 3),
                    "px": round(a["px"] / a["n"], 3), "edge": round(edge, 3), "rel": round(rel, 3), "adj": adj}
    # ---- 4. scoreboard: record, $10-per-pick profit, weeks, sport & bet-type tables, recent picks
    def tally(rows):
        w = sum(d["w"] for d in rows)
        pl = sum((10 * (1 / d["f"]["px"] - 1)) if d["w"] else -10 for d in rows if d["f"]["px"] > 0)
        return {"n": len(rows), "w": w, "l": len(rows) - w, "pl": round(pl, 2), "stk": 10 * len(rows),
                "roi": round(pl / (10 * len(rows)), 3) if rows else None}
    wk = 7 * 86400
    gt = lambda d: d.get("g") or d["t"]
    by = lambda key: {k: tally([d for d in D if d["f"].get(key) == k]) for k in sorted({d["f"].get(key) for d in D if d["f"].get(key)})}
    days = {}
    for d in sorted(D, key=gt):
        day = str(d.get("end") or "")[:10] or time.strftime("%Y-%m-%d", time.gmtime(gt(d) - 8 * 3600))
        days.setdefault(day, []).append(d)
    run_pl, daily = 0.0, []
    for day in sorted(days)[-30:]:
        t_ = tally(days[day]); run_pl += t_["pl"]
        daily.append({"d": day, "n": t_["n"], "w": t_["w"], "pl": t_["pl"], "cum": round(run_pl, 2)})
    sb = {"all": tally(D), "wk": tally([d for d in D if now - gt(d) < wk]),
          "pwk": tally([d for d in D if wk <= now - gt(d) < 2 * wk]), "sport": by("sport"), "type": by("type"),
          "daily": daily,
          "recent": [{"ttl": d.get("title"), "o": d.get("o"), "w": d["w"], "px": d["f"]["px"], "g": gt(d), "sp": d["f"]["sport"]}
                     for d in sorted(D, key=gt)[-20:][::-1]]}
    # ---- 5. change log: what changed, with date/time
    old_m = _load(os.path.join(out_dir, "model.json"), {})
    LOG = list(old_m.get("log") or [])
    of = old_m.get("feats") or {}
    if graded:
        new_d = D[-graded:]
        w_ = sum(d["w"] for d in new_d)
        LOG.append({"ts": int(now), "kind": "graded", "txt": f"Graded {graded} finished picks: {w_} won, {graded - w_} lost",
                    "pl": round(sum((10 * (1 / d["f"]["px"] - 1)) if d["w"] else -10 for d in new_d if d["f"]["px"] > 0), 2)})
    for k, f in feats.items():
        a0 = (of.get(k) or {}).get("adj", 0.0) or 0.0
        a1 = f["adj"]
        a0 = a0 if abs(a0) >= 0.5 else 0.0   # ignore tiny nudges in the log
        a1s = a1 if abs(a1) >= 0.5 else 0.0
        if abs(a1s - a0) < 0.5:
            continue
        a1 = a1s
        if a0 == 0 and a1 != 0:
            kind, txt = ("up" if a1 > 0 else "down"), ("Started trusting " if a1 > 0 else "Started trusting less: ") + f["lab"]
        elif a1 == 0:
            kind, txt = "off", "Stopped adjusting " + f["lab"] + " (no clear effect any more)"
        else:
            kind, txt = ("up" if a1 > a0 else "down"), ("Trusting more: " if a1 > a0 else "Trusting less: ") + f["lab"]
        LOG.append({"ts": int(now), "kind": kind, "k": k, "txt": txt, "from": a0, "to": a1, "n": f["n"], "rel": f["rel"]})
    LOG = LOG[-300:]
    model = {"log": LOG, "sb": sb, "t": int(now * 1000), "n": len(D), "open": len(O), "base": round(base_edge, 3), "min_n": MIN_N,
             "max_total": MAX_TOTAL, "feats": feats, "since": (min(d["t"] for d in D) if D else int(now))}
    with open(os.path.join(out_dir, "model.json"), "w") as fh:
        json.dump(model, fh, separators=(",", ":"))
    print("learn: open", len(O), "new legs", len(legs), "checked", checked, "graded", graded, "settled total", len(D))
    return model
