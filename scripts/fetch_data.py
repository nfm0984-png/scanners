#!/usr/bin/env python3
"""Server-side data fetch for the Whale Scanner (runs in GitHub Actions).
Browsers block some APIs (CORS); this runs on a server and writes small JSON
files into data/ that the page reads from the same site."""
import json, os, sys, time, urllib.request, urllib.error, urllib.parse

ORCA = "https://orcalayer.com"
LB_PATHS = ["/api/public/v1/whales/leaderboard", "/api/v2/whales/leaderboard",
            "/api/v2/leaderboard", "/api/v2/whale-leaderboard"]
DATA_API = "https://data-api.polymarket.com"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
TOP = int(os.environ.get("TOP_WALLETS", "200"))
KALSHI_MIN_USD = float(os.environ.get("KALSHI_MIN_USD", "499"))


UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")


def get(url, headers=None, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=dict({"Accept": "application/json", "User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                                                 **({"Origin": "https://polymarket.com", "Referer": "https://polymarket.com/"} if "polymarket" in url else {}), **(headers or {})))
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 502, 503):
                time.sleep(2 * (i + 1))
                continue
            raise
        except Exception as e:  # network
            last = e
            time.sleep(1 + i)
    raise last


def rows_of(j):
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for k in ("whales", "data", "results", "leaderboard", "rows", "items"):
            if isinstance(j.get(k), list):
                return j[k]
    return []


def wallet_of(r):
    for k in ("wallet", "proxy_wallet", "wallet_address", "user", "address"):
        if r.get(k):
            return str(r[k]).lower()
    w = r.get("whale")
    if isinstance(w, dict):
        return wallet_of(w)
    return ""


def clip(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def quality(r, now=None):
    """0-100 copy-quality score for a sports wallet. Built on skill, not size:
    skill z-score, ROI, edge per bet, sample size and profit factor, with
    penalties for styles you can't copy in time (in-play / fast)."""
    import math
    now = now or time.time()
    res = max(int(r.get("resolved_markets") or 0), int(r.get("market_wins") or 0) + int(r.get("market_losses") or 0))
    vol = float(r.get("total_volume") or 0)
    pnl = float(r.get("total_pnl") or 0)
    roi = pnl / vol if vol > 0 else 0.0
    z = float(r.get("skill_z") or 0)
    edge = float(r.get("skill_edge_cents") or 0)
    pf = min(float(r.get("profit_factor") or 0), 10.0)
    s = (0.30 * clip(z / 8) + 0.25 * clip(roi / 0.10) + 0.15 * clip(edge / 10)
         + 0.15 * clip(math.log10(max(res, 1)) / 3.5) + 0.15 * clip((pf - 1) / 2))
    st = ",".join(r.get("styles") or []).lower()
    copy = "ok"
    if "fast" in st:
        s *= 0.55; copy = "fast"
    elif "inplay" in st:
        s *= 0.85; copy = "inplay"
    days = (now - float(r.get("last_trade_ts") or 0)) / 86400
    if days > 7:
        s *= 0.85
    if float(r.get("avg_entry_price") or 0.5) > 0.80:
        s *= 0.85
    return round(100 * s), {"res": res, "roi": round(roi, 4), "days": round(days, 1), "copy": copy}


def sports_pool():
    """Top sports wallets by copy-quality, not by all-time P&L. Drops inactive
    wallets, market makers / LPs, favorite farmers and tiny samples."""
    now, raw, seen = time.time(), [], set()
    for off in range(0, 1000, 100):
        try:
            got = rows_of(get(f"{ORCA}/api/v2/whales/leaderboard?category=sports&limit=100&offset={off}"))
        except Exception as e:
            print("sports lb fail", off, e, file=sys.stderr)
            break
        if not got:
            break
        raw += got
        time.sleep(0.3)
    pool = []
    for r in raw:
        w = wallet_of(r)
        if not w or w in seen:
            continue
        seen.add(w)
        q, d = quality(r, now)
        st = ",".join(r.get("styles") or []).lower()
        if (d["days"] > float(os.environ.get("MAX_IDLE_DAYS", "7")) or d["res"] < 20 or d["roi"] < 0.01 or float(r.get("profit_factor") or 0) < 1.1
                or float(r.get("total_pnl") or 0) < 5000 or r.get("liquidity_provider")
                or "maker" in st or "mm" in st.split(",") or float(r.get("avg_entry_price") or 0.5) > 0.88):
            continue
        r.update({"q": q, "roi": d["roi"], "copy": d["copy"], "res": d["res"]})
        pool.append(r)
    pool.sort(key=lambda r: -r["q"])
    print("sports pool:", len(pool), "of", len(raw))
    return pool


def activity(closed_sorted, window=14):
    """Share of days with settled bets over the last `window` days (0-1).
    If the latest 50 bets all fall inside the window, measure over their span."""
    now = time.time()
    ts = []
    for p in closed_sorted:
        t = float(p.get("timestamp") or 0)
        if t > 1e11:
            t /= 1000
        if t and now - t <= window * 86400:
            ts.append(t)
    if not ts:
        return 0.0
    days = {int(t // 86400) for t in ts}
    span = window
    if len(ts) == len(closed_sorted) and len(ts) >= 40:
        span = max(1, min(window, int((now - min(ts)) // 86400) + 1))
    return round(min(1.0, len(days) / span), 2)


def dead_open(open_rows, now=None):
    """Polymarket leaves LOSING positions 'open' at ~0c (nobody redeems a loser), so a closed-only
    history is mostly wins. Return resolved-but-unredeemed open positions as settled rows."""
    import datetime
    now = now or time.time()
    out = []
    for p in open_rows or []:
        c, cost = num(p.get("curPrice")), num(p.get("initialValue")) or 0
        if c is None or cost <= 0:
            continue
        t = 0
        try:
            t = datetime.datetime.strptime(str(p.get("endDate") or "")[:10], "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc).timestamp()
        except Exception:
            pass
        over = bool(p.get("redeemable")) or (t and t < now - 6 * 3600)
        if not over or not (c <= 0.02 or c >= 0.98):
            continue
        win = c >= 0.98
        cv, ap = num(p.get("currentValue")) or 0, num(p.get("avgPrice"))
        pnl = (cv - cost if cv > 0 else (cost * (1 / ap - 1) if ap else 0.01)) if win else -cost
        out.append({"title": p.get("title"), "outcome": p.get("outcome"), "avgPrice": ap, "initialValue": cost,
                    "realizedPnl": max(pnl, 0.01) if win else pnl, "timestamp": (t + 86399) if t else now - 86400,
                    "slug": p.get("slug"), "unred": 1})
    return out


def settled(closed_rows, open_rows):
    seen, out = set(), []
    for p in list(closed_rows or []) + dead_open(open_rows):
        k = (str(p.get("title") or "").lower(), str(p.get("outcome") or "").lower())
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def recent_form(lb, closed, pos=None):
    """Blend lifetime skill with the last 30 settled bets, so a wallet with a
    great history but a cold current run drops down the list."""
    for r in lb:
        w = wallet_of(r)
        allc = sorted(settled(closed.get(w), (pos or {}).get(w)), key=lambda p: -(float(p.get("timestamp") or 0)))
        act = activity(allc)
        c = allc[:30]
        res = [float(p.get("realizedPnl") or 0) for p in c if float(p.get("realizedPnl") or 0) != 0]
        r["active_days"] = act
        amult = 1.1 if act >= 0.7 else 1.0 if act >= 0.5 else 0.75 if act >= 0.3 else 0.5
        if len(res) < 5:
            r["recent"] = {"n": len(res), "act": act}
            r["drop"] = "too few recent bets"
            continue
        w = sum(1 for x in res if x > 0)
        pnl = sum(res)
        mult = 1.0
        if pnl < 0 and w / len(res) < 0.45:
            mult, tag = 0.5, "cold"
        elif pnl < 0:
            mult, tag = 0.8, "cooling"
        elif w / len(res) >= 0.55:
            mult, tag = 1.08, "hot"
        else:
            tag = "steady"
        r["q_life"] = r["q"]
        r["q"] = min(100, round(r["q"] * mult * amult))
        r["recent"] = {"n": len(res), "w": w, "pnl": round(pnl), "form": tag, "act": act}
        if pnl < 0 and w / len(res) < 0.45:
            r["drop"] = "losing lately"
    dropped = [r for r in lb if r.get("drop")]
    if len(lb) - len(dropped) >= 15:
        lb[:] = [r for r in lb if not r.get("drop")]
    print("recent-form drops:", len(dropped), "kept:", len(lb))
    lb.sort(key=lambda r: -r["q"])
    for i, r in enumerate(lb):
        r["rank"] = i + 1


def leaderboard():
    pool = sports_pool()
    if len(pool) >= 30:
        for i, r in enumerate(pool):
            r["rank"] = i + 1
        return pool
    rows, seen = [], set()
    for qs in ("limit=100", "limit=100&offset=100"):
        got = []
        for p in LB_PATHS:
            try:
                got = rows_of(get(ORCA + p + "?" + qs))
            except Exception as e:
                print("lb fail", p, qs, e, file=sys.stderr)
                continue
            if got:
                break
        for r in got:
            w = wallet_of(r)
            if w and w not in seen:
                seen.add(w)
                rows.append(r)
        if not got:
            break
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


POS_KEYS = ("title", "outcome", "avgPrice", "curPrice", "currentValue", "initialValue",
            "cashPnl", "percentPnl", "endDate", "redeemable", "slug", "boughtAt", "lastAt")
CLOSED_KEYS = ("title", "outcome", "avgPrice", "initialValue", "realizedPnl", "timestamp", "slug")


def slim(rows, keys):
    return [{k: r.get(k) for k in keys if k in r} for r in rows if isinstance(r, dict)]


def post(url, body, headers=None):
    h = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=h)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def pick(o, *keys):
    for k in keys:
        v = o.get(k)
        if v is not None and v != "":
            return v
    return None


def num(v):
    try:
        return float(v)
    except Exception:
        return None


def norm_pos(r):
    m = r.get("market") if isinstance(r.get("market"), dict) else {}
    title = pick(r, "title", "market_title", "question", "market_question", "name") or m.get("question") or m.get("title") \
        or (r.get("market") if isinstance(r.get("market"), str) else "") or ""
    cv = num(pick(r, "currentValue", "current_value", "value", "usd_value", "market_value"))
    iv = num(pick(r, "initialValue", "initial_value", "cost", "cost_basis", "invested", "initial_cost"))
    ap = num(pick(r, "avgPrice", "avg_price", "average_price", "entry_price", "avg_entry_price"))
    cp = num(pick(r, "curPrice", "cur_price", "current_price", "price", "mark_price"))
    sh = num(pick(r, "size", "shares", "quantity", "position_size"))
    if cv is None and sh is not None and cp is not None:
        cv = sh * cp
    if iv is None and sh is not None and ap is not None:
        iv = sh * ap
    return {"title": str(title), "outcome": str(pick(r, "outcome", "outcome_name", "side", "position") or ""),
            "avgPrice": ap, "curPrice": cp, "currentValue": cv, "initialValue": iv,
            "cashPnl": num(pick(r, "cashPnl", "pnl", "unrealized_pnl", "cash_pnl")),
            "endDate": pick(r, "endDate", "end_date", "end_time"), "slug": pick(r, "slug", "event_slug") or m.get("slug"),
            "redeemable": bool(pick(r, "redeemable", "is_resolved", "resolved"))}


ORCA_FORM = [None]


def orca_positions(w):
    key = os.environ.get("ORCA_KEY", "")
    forms = ["wallets", "addresses", "wallet", "wallet_addresses"]
    if ORCA_FORM[0]:
        forms = [ORCA_FORM[0]] + [f for f in forms if f != ORCA_FORM[0]]
    last = None
    for f in forms:
        for hdr in ([{"Authorization": "Bearer " + key, "X-API-Key": key}] if key else []) + [{}]:
            try:
                j = post(ORCA + "/api/public/v1/wallets/positions", {f: (w if f == "wallet" else [w])}, hdr)
            except Exception as e:
                last = e
                continue
            rows = None
            if isinstance(j, list):
                rows = j
            elif isinstance(j, dict):
                q = j.get(w) or (j.get("results") or {}).get(w) if isinstance(j.get("results"), dict) else j.get(w)
                if isinstance(q, list):
                    rows = q
                elif isinstance(q, dict) and isinstance(q.get("positions"), list):
                    rows = q["positions"]
                elif isinstance(j.get("positions"), list):
                    rows = j["positions"]
                else:
                    a = rows_of(j)
                    if a and isinstance(a[0], dict) and ("positions" in a[0] or "wallet" in a[0]):
                        z = next((y for y in a if str(y.get("wallet") or y.get("address") or "").lower() == w), a[0])
                        rows = z.get("positions") or []
                    else:
                        rows = a
            if rows is not None:
                ORCA_FORM[0] = f
                return [p for p in (norm_pos(r) for r in rows if isinstance(r, dict)) if p["title"]]
    raise last or RuntimeError("orca positions failed")


def v2_rows(w, status, limit):
    j = get(f"{DATA_API}/v2/positions?user={w}&status={status}&limit={limit}" + ("&sort_by=TIMESTAMP&sort_direction=DESC" if status == "CLOSED" else ""))
    return rows_of(j)


def v2_deep(w, status, sizes):
    """Ask for the deepest history first; fall back to smaller pages if the API refuses a big limit."""
    last = None
    for n in sizes:
        try:
            return v2_rows(w, status, n)
        except Exception as e:
            last = e
    raise last


def v2_pages(w, status, max_rows, cutoff=None):
    """Page through ALL of a wallet's positions. The API is cursor-only: passing offset gets HTTP 400,
    which used to stop history at the first ~100 bets."""
    rows, cur = [], None
    while len(rows) < max_rows:
        q = f"{DATA_API}/v2/positions?user={w}&status={status}&limit=1000"
        if status == "CLOSED":
            q += "&sort_by=TIMESTAMP&sort_direction=DESC"
        if cur:
            q += "&cursor=" + urllib.parse.quote(cur)
        try:
            j = get(q)
        except Exception:
            if rows:
                break
            return v2_deep(w, status, (100, 50))
        got = rows_of(j)
        rows += got
        pg = j.get("pagination") if isinstance(j, dict) else None
        cur = pg.get("next_cursor") if pg and pg.get("has_more") else None
        if not got or not cur:
            break
        if cutoff and min(tsec(r.get("last_event_at") or r.get("timestamp")) or time.time() for r in got) < cutoff:
            break
        time.sleep(0.2)
    return rows


def v2_year(w, max_rows=5000):
    """Closed bets going back up to a year."""
    return v2_pages(w, "CLOSED", max_rows, time.time() - 365 * 86400)


def tsec(x):
    try:
        v = float(x)
        return v / 1000 if v > 1e11 else v
    except Exception:
        pass
    try:
        import datetime
        return datetime.datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0


def period_stats(rows):
    """P&L over the last 30 days and the last 365 days of settled bets (losses included)."""
    now = time.time()
    out = {"p30": 0.0, "n30": 0, "p365": 0.0, "n365": 0, "days": 0}
    ts = []
    for p in rows:
        x = float(p.get("realizedPnl") or 0)
        t = tsec(p.get("timestamp"))
        if not x or not t:
            continue
        ts.append(t)
        age = now - t
        if age <= 365 * 86400:
            out["p365"] += x
            out["n365"] += 1
        if age <= 30 * 86400:
            out["p30"] += x
            out["n30"] += 1
    out["days"] = round((now - min(ts)) / 86400) if ts else 0
    out["p30"], out["p365"] = round(out["p30"]), round(out["p365"])
    return out


def from_v2(r):
    """Convert a v2 (snake_case) row to the camelCase shape the page already reads."""
    def g(*k):
        for x in k:
            if r.get(x) is not None:
                return r.get(x)
    ent = num(g("entry_cost_usdc", "total_cost_usdc"))
    return {"title": g("title"), "outcome": g("outcome"), "avgPrice": num(g("avg_price")),
            "curPrice": num(g("current_price")), "currentValue": num(g("current_value")),
            "initialValue": ent, "cashPnl": num(g("unrealized_pnl", "total_pnl")),
            "realizedPnl": num(g("realized_pnl", "total_pnl")), "endDate": g("end_date"),
            "slug": g("slug"), "redeemable": bool(g("redeemable")),
            "timestamp": g("last_event_at", "first_entry_at"),
            "boughtAt": g("first_entry_at"), "lastAt": g("last_event_at")}


def wallets_data(wallets):
    pos, closed = {}, {}
    for i, w in enumerate(wallets):
        try:
            open_all = [from_v2(r) for r in v2_pages(w, "OPEN", 4000)]
            OPEN_ALL[w] = open_all
            pos[w] = slim(open_all[:100], POS_KEYS)
        except Exception as e:
            print("positions fail", w, e, file=sys.stderr)
            try:
                pos[w] = orca_positions(w)
            except Exception as e2:
                print("orca positions fail", w, e2, file=sys.stderr)
        try:
            full = [from_v2(r) for r in v2_year(w)]
            st_rows = settled(full, OPEN_ALL.get(w) or pos.get(w))
            STATS[w] = period_stats(st_rows)
            CATS[w] = cat_records(st_rows)
            closed[w] = slim(full[:100], CLOSED_KEYS)
        except Exception as e:
            print("closed fail", w, e, file=sys.stderr)
        time.sleep(0.25)
    return pos, closed


ERR = [""]
STATS = {}
CATS = {}
OPEN_ALL = {}

# Sport detection is read from whale.html so the page and the server always agree.
def _sport_rules():
    import re
    try:
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "whale.html"), encoding="utf-8").read()
        i = src.index("var SPT=["); spt = src[i:src.index("];", i)]
        i = src.index("var TM={"); tm = src[i:src.index("};", i)]
        rules = [(re.compile(b), l) for b, l in re.findall(r'\[/(.*?)/,"([^"]+)","[^"]*"\]', spt)]
        teams = [(re.compile(b.replace("\\\\", "\\")), l) for l, b in re.findall(r'(\w+):\{e:"[^"]*",r:new RegExp\("(.*?)","g"\)\}', tm)]
        return rules, teams
    except Exception as e:
        print("sport rules fail", e, file=sys.stderr)
        return [], []


SPORT_RULES = _sport_rules()


def sport_of(t):
    t = str(t or "").lower()
    rules, teams = SPORT_RULES
    for rx, l in rules:
        if rx.search(t):
            return l
    best, bn = None, 0
    for rx, l in teams:
        n = len(set(rx.findall(t)))
        if n > bn:
            best, bn = l, n
    return best or "Other"


VET_N = 15


def cat_records(rows):
    """Per-sport record on the FULL year of settled bets, same formula as the page's catRec:
    edge = time-weighted (win - price paid), trust shrinks it toward 0 until there are many bets."""
    now, acc = time.time(), {}
    for p in rows:
        x = num(p.get("realizedPnl")) or 0
        if not x:
            continue
        l = sport_of(str(p.get("title") or "") + " " + str(p.get("slug") or ""))
        if l == "Other":
            continue
        for l in ([l, "Props"] if is_prop(p.get("title")) else [l]):
            a = acc.setdefault(l, [0, 0, 0.0, 0.0, 0.0])
            _acc(a, p, x, now)
    return _cat_out(acc)


def _acc(a, p, x, now):
    a[0] += 1
    a[1] += 1 if x > 0 else 0
    a[4] += x
    ap = num(p.get("avgPrice"))
    if ap and 0 < ap < 1:
        ts = tsec(p.get("timestamp")) or now
        wt = 0.5 ** (max(0, now - ts) / 86400 / 120)
        a[2] += wt * ((1 if x > 0 else 0) - ap)
        a[3] += wt


def _cat_out(acc):
    out = {}
    for l, (n, w, es, en, pnl) in acc.items():
        edge = es / en if en else None
        tr = edge * en / (en + 30) if edge is not None else 0
        out[l] = {"n": n, "w": w, "l": n - w, "pnl": round(pnl), "edge": round(edge, 4) if edge is not None else None,
                  "trust": round(tr, 4), "vet": n >= VET_N and tr > 0, "cold": n >= VET_N and tr <= 0}
    return out


def period_filter(lb):
    """Keep only cappers who are UP over the last 30 days AND the last 12 months."""
    for r in lb:
        st = STATS.get(wallet_of(r))
        if not st:
            continue
        r["per"] = st
        if CATS.get(wallet_of(r)) is not None:
            r["cat"] = CATS[wallet_of(r)]
        if st["n30"] < 3:
            r["drop"] = r.get("drop") or "too few bets this month"
        elif st["p30"] <= 0:
            r["drop"] = r.get("drop") or "down this month"
        elif st["p365"] <= 0:
            r["drop"] = r.get("drop") or "down over 12 months"
    dropped = [r for r in lb if r.get("drop")]
    if len(lb) - len(dropped) >= 15:
        lb[:] = [r for r in lb if not r.get("drop")]
    print("period drops:", len(dropped), "kept:", len(lb))
    for i, r in enumerate(lb):
        r["rank"] = i + 1


def kalshi_games():
    """Open single-game markets on Kalshi (who wins a game/match/fight), so the page can show what a
    double pays on Kalshi next to Polymarket's price. Series are discovered, not hard-coded."""
    out, dbg = [], {"series": [], "err": ""}
    try:
        sj = get(KALSHI + "/series?category=Sports")
        ser = (sj.get("series") if isinstance(sj, dict) else sj) or []
    except Exception as e:
        dbg["err"] += "series: " + str(e)[:150] + " "
        ser = []
    allser = [str(x.get("ticker") or "") for x in ser if isinstance(x, dict)]
    found = [t for t in allser if re_game(t)]
    import re
    props = ["KXNBAPTS", "KXNBAREB", "KXNBAAST", "KXNBA3PT"] + [t for t in allser if re.match(r"^KX(NBA|NFL|NHL|MLB|WNBA|NCAAF|NCAAMB)[A-Z0-9]*(PTS|REB|AST|3PT|PASSYDS|RUSHYDS|RECYDS|REC|RECS|PASSTDS|ANYTD|TDS|GOALS?|SOG|PTSNHL|HR|HITS|KS|TB)$", t)]
    props = list(dict.fromkeys(props))[:16]
    # The big leagues first, so rate limits never push them out; then whatever else Kalshi lists.
    main = ["KXNBAGAME", "KXNFLGAME", "KXNHLGAME", "KXMLBGAME", "KXNCAAFGAME", "KXNCAAMBGAME", "KXWNBAGAME", "KXEPLGAME",
            "KXUCLGAME", "KXLALIGAGAME", "KXSERIEAGAME", "KXBUNDESLIGAGAME", "KXLIGUE1GAME", "KXMLSGAME", "KXUELGAME",
            "KXUFCFIGHT", "KXMMAFIGHT", "KXATPMATCH", "KXWTAMATCH", "KXFACUPGAME", "KXCOPPAITALIAGAME", "KXLIGAPORTUGALGAME",
            "KXEREDIVISIEGAME", "KXLIGAMXGAME", "KXCS2GAME", "KXLOLGAME", "KXVALORANTGAME", "KXDOTA2GAME"]
    tick = [t for t in main if t in found or not found] + [t for t in found if t not in main]
    tick = tick[:60] + [t for t in props if t not in tick]
    dbg["series"] = tick
    now = time.time()
    for t in tick[:80]:
        cur, n = "", 0
        while n < 3:
            q = f"{KALSHI}/markets?series_ticker={urllib.parse.quote(t)}&status=open&limit=1000" + (f"&cursor={urllib.parse.quote(cur)}" if cur else "")
            j = None
            for wait in (0, 2, 5):
                time.sleep(wait)
                try:
                    j = get(q, tries=1)
                    break
                except Exception as e:
                    if "429" not in str(e):
                        break
                    err = e
            if j is None:
                dbg["err"] += t + " "
                break
            for m in j.get("markets", []) or []:
                ct = tsec(m.get("expected_expiration_time") or m.get("close_time"))
                if ct and ct > now + 4 * 86400:
                    continue
                def px(side):
                    for k in (side + "_ask_dollars", side + "_ask"):
                        v = m.get(k)
                        if v is None or v == "":
                            continue
                        try:
                            v = float(v)
                        except Exception:
                            continue
                        return round(v / 100.0, 4) if k.endswith("_ask") and v > 1 else round(v, 4)
                    return None
                out.append({"t": m.get("ticker"), "e": m.get("event_ticker"), "ttl": m.get("title"),
                            "y": m.get("yes_sub_title"), "r": str(m.get("rules_primary") or "")[:220],
                            "ya": px("yes"), "na": px("no"), "ct": int(ct) if ct else None})
            n += 1
            cur = j.get("cursor") or ""
            if not cur:
                break
            time.sleep(0.3)
        time.sleep(0.35)
    if out:
        dbg["sample"] = out[:3]
    print("kalshi game markets:", len(out), "series:", len(tick))
    return {"m": out, "dbg": dbg}


PROP_RX = None


def is_prop(t):
    """Player prop: 'LeBron James: Points O/U 25.5', 'Will X score 2+ goals?'. Game lines (a 'vs' before the colon) are not props."""
    import re
    global PROP_RX
    if PROP_RX is None:
        st = (r"points|rebounds|assists|steals|blocks|threes|three-pointers|3-pointers|rushing yards|receiving yards|passing yards|"
              r"receptions|passing tds|passing touchdowns|rushing tds|receiving tds|touchdowns|interceptions|strikeouts|hits|home runs|"
              r"total bases|rbis|goals|shots on target|shots|saves|sacks|tackles|pra")
        PROP_RX = re.compile(r"^(?:will\s+)?[A-Z][\w.'\- ]+?(?::|\s+(?:to\s+)?(?:score|record|have|get|throw|rush|catch|make|hit|total))[^?]*?\b(" + st + r")\b", re.I)
    t = str(t or "")
    if re.search(r"season|leader|\bmost\b|\blead the\b|mvp|award", t, re.I):
        return False
    head = t.split(":")[0]
    if re.search(r"\s(vs\.?|v|@)\s", head, re.I) or re.search(r"\bwin\b|spread|moneyline", head, re.I):
        return False
    return bool(PROP_RX.search(t))


def backtest_one(w, key):
    """Orca's copy backtest: what copying this wallet's resolved positions would have returned."""
    j = get(f"{ORCA}/api/v2/whale/{w}/backtest?limit=500", {"X-API-Key": key, "Authorization": "Bearer " + key}, tries=2)
    if not isinstance(j, dict):
        return None
    sm = j.get("summary") or {}
    ps = j.get("positions") or rows_of(j) or []
    now, cost, pnl, n, won, flat, c30, p30, n30 = time.time(), 0.0, 0.0, 0, 0, 0.0, 0.0, 0.0, 0
    for p in ps:
        if not isinstance(p, dict) or p.get("won") is None:
            continue
        nc, x, ap = num(p.get("net_cost")) or 0, num(p.get("pnl")) or 0, num(p.get("avg_entry_price"))
        n += 1
        won += 1 if p.get("won") else 0
        cost += abs(nc)
        pnl += x
        if ap and 0 < ap < 1:
            flat += (1 / ap - 1) if p.get("won") else -1
        t = tsec(p.get("resolved_at"))
        if t and now - t <= 30 * 86400:
            c30 += abs(nc); p30 += x; n30 += 1
    if not n:
        return {"n": 0, "sum": {k: sm.get(k) for k in ("total", "resolved", "wins", "losses", "win_rate", "total_pnl")}}
    return {"n": n, "w": won, "roi": round(pnl / cost, 4) if cost else None, "flat": round(flat / n, 4),
            "pnl": round(pnl), "n30": n30, "roi30": round(p30 / c30, 4) if c30 else None}


def daily_one(w, key):
    """Orca daily P&L for the last 3 weeks, newest first: [[day, pnl], ...] (active days only)."""
    since = int(time.time()) - 21 * 86400
    j = get(f"{ORCA}/api/v2/business/wallet/{w}/pnl-daily?since={since}", {"X-API-Key": key, "Authorization": "Bearer " + key}, tries=2)
    D = (j.get("days") or j.get("data") or j.get("rows")) if isinstance(j, dict) else j
    out = []
    for d in D or []:
        if not isinstance(d, dict):
            continue
        day, x = str(d.get("day") or d.get("date") or ""), num(d.get("pnl_usd") if d.get("pnl_usd") is not None else d.get("pnl"))
        if day and x is not None and abs(x) >= 1:
            out.append({"d": day, "p": round(x, 2)})
    out.sort(key=lambda z: z["d"], reverse=True)
    return out[:10]


OLD_LB = None


def _old_lb():
    global OLD_LB
    if OLD_LB is not None:
        return OLD_LB
    try:
        with open(os.path.join(OUT, "leaderboard.json")) as f:
            OLD_LB = {wallet_of(r): r for r in json.load(f)}
    except Exception:
        OLD_LB = {}
    return OLD_LB


def backtests(lb):
    """Orca backtest + daily P&L per leaderboard capper. Needs the ORCA_KEY repo secret.
    Re-uses results younger than 3 hours so the Orca daily request limit is not wasted."""
    key = os.environ.get("ORCA_KEY", "")
    if not key:
        print("backtests: skipped (no ORCA_KEY secret)")
        return
    old, now, ok, okd = _old_lb(), time.time(), 0, 0
    for r in lb[:80]:
        w = wallet_of(r)
        o = old.get(w) or {}
        if o.get("bt") and now - (o.get("btT") or 0) < 3 * 3600:
            r["bt"], r["btT"] = o["bt"], o["btT"]
            ok += 1
        else:
            try:
                bt = backtest_one(w, key)
                if bt:
                    r["bt"], r["btT"] = bt, int(now)
                    ok += 1
            except Exception as e:
                print("backtest fail", w, str(e)[:100], file=sys.stderr)
            time.sleep(0.15)
        if o.get("daily") is not None and now - (o.get("dailyT") or 0) < 3 * 3600:
            r["daily"], r["dailyT"] = o["daily"], o["dailyT"]
            okd += 1
        else:
            try:
                r["daily"], r["dailyT"] = daily_one(w, key), int(now)
                okd += 1
            except Exception as e:
                print("daily fail", w, str(e)[:100], file=sys.stderr)
            time.sleep(0.15)
    print("backtests:", ok, "daily:", okd)


def re_game(t):
    import re
    return bool(re.search(r"(GAME|MATCH|FIGHT)$", t.upper()))


def kalshi_combos():
    meta, trades = {}, []
    try:
        j = get(KALSHI + "/markets?mve_filter=only&status=open&limit=1000")
        for m in j.get("markets", []):
            meta[m["ticker"]] = {"yes_sub_title": m.get("yes_sub_title"), "title": m.get("title"),
                                 "mve_selected_legs": m.get("mve_selected_legs") or []}
    except Exception as e:
        print("kalshi markets fail", e, file=sys.stderr); ERR[0] += "markets: " + str(e)[:120] + " "
    cursor, pages = "", 0
    since = int(time.time()) - 3 * 3600
    while pages < 30:
        q = f"{KALSHI}/markets/trades?limit=1000&min_ts={since}" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        try:
            j = get(q)
        except Exception as e:
            print("kalshi trades fail", e, file=sys.stderr); ERR[0] += "trades: " + str(e)[:120] + " "
            break
        trades += j.get("trades", [])
        pages += 1
        cursor = j.get("cursor") or ""
        if not cursor:
            break

    def price(t, side):
        for k in (side + "_price_dollars", side + "_price_fixed"):
            if t.get(k) is not None:
                try:
                    return float(t[k])
                except Exception:
                    pass
        c = t.get(side + "_price")
        return c / 100.0 if c is not None else float("nan")

    big, combo = [], 0
    for t in trades:
        tk = str(t.get("ticker", ""))
        if not (tk in meta or tk.upper().startswith("KXMVE")):
            continue
        combo += 1
        try:
            n = float(t.get("count_fp") if t.get("count_fp") is not None else t.get("count"))
        except Exception:
            continue
        side = "no" if str(t.get("taker_side", "yes")).lower() == "no" else "yes"
        p = price(t, side)
        usd = n * p
        if usd >= KALSHI_MIN_USD:
            try:
                ts = int(time.mktime(time.strptime(t["created_time"][:19], "%Y-%m-%dT%H:%M:%S"))) * 1000
            except Exception:
                ts = 0
            big.append({"tk": tk, "usd": round(usd, 2), "side": side, "p": p, "ts": ts})
    big.sort(key=lambda x: -x["usd"])
    big = big[:25]
    need = [x["tk"] for x in big if x["tk"] not in meta][:25]
    for tk in need:
        try:
            m = get(f"{KALSHI}/markets/{urllib.parse.quote(tk)}").get("market") or {}
            meta[tk] = {"yes_sub_title": m.get("yes_sub_title"), "title": m.get("title"),
                        "mve_selected_legs": m.get("mve_selected_legs") or []}
        except Exception as e:
            print("kalshi market fail", tk, e, file=sys.stderr)
    keep = {x["tk"] for x in big}
    return {"rows": big, "meta": {k: v for k, v in meta.items() if k in keep},
            "seen": len(trades), "combo": combo, "pages": pages, "mkts": len(meta), "err": ERR[0]}


PW = "https://polywhaler.com/api/v2"
PW_HOURS = int(os.environ.get("PW_HOURS", "12"))
# The key is shared with another scanner: this one never uses more than PW_DAILY_CAP requests per UTC day,
# and paces itself to ~40/minute so both together stay under Polywhaler's 100/minute.
PW_DAILY_CAP = int(os.environ.get("PW_DAILY_CAP", "5000"))
PW_USED = {"day": "", "n": 0}


class PWCap(Exception):
    pass


def pw_get(path, key):
    import datetime
    day = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    if PW_USED["day"] != day:
        PW_USED.update(day=day, n=0)
    if PW_USED["n"] >= PW_DAILY_CAP:
        raise PWCap("daily cap reached")
    PW_USED["n"] += 1  # count every attempt, failed ones too
    try:
        return get(PW + path, {"Authorization": "Bearer " + key}, tries=1)
    finally:
        time.sleep(1.5)


def pw_since(hours):
    import datetime
    return (datetime.datetime.utcnow() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pw_trades(key, venue, pages, hours=None):
    """Sports whale trades from Polywhaler over the last `hours` (default PW_HOURS), newest first."""
    since = pw_since(hours or PW_HOURS)
    rows, cur = [], ""
    for _ in range(pages):
        q = f"/trades?venue={venue}&sports=only&from={since}&limit=500" + ("&include=smartMoney" if venue == "polymarket" else "")
        if cur:
            q += "&cursor=" + urllib.parse.quote(cur)
        j = pw_get(q, key)
        rows += (j.get("data") or []) if isinstance(j, dict) else []
        pg = (j.get("pagination") or {}) if isinstance(j, dict) else {}
        cur = pg.get("nextCursor") if pg.get("hasMore") else ""
        if not cur:
            break
    return rows


def pw_slim(t):
    m, tr, sm = t.get("market") or {}, t.get("trader") or {}, t.get("smartMoney") or {}
    return {"w": t.get("wallet"), "who": tr.get("name") or tr.get("pseudonym"), "tier": sm.get("tier"),
            "sc": sm.get("score"), "rk": sm.get("rank"), "ttl": m.get("title"), "ev": m.get("eventSlug"),
            "tk": m.get("ticker"), "cid": m.get("conditionId"), "end": m.get("endsAt"), "o": t.get("outcome"), "sd": t.get("side"),
            "usd": round(num(t.get("amountUsd")) or 0), "px": num(t.get("priceProbability")), "at": t.get("tradedAt")}


def pw_signal(key):
    """How did whale money do on SETTLED sports markets over the last 7 days?
    Per-bet: win rate vs price paid (edge). Per-market: did the side with more whale money win?"""
    groups = {"all": "All Polymarket whale buys", "smart": "Smart/Genius wallet buys", "big": "$25k+ buys",
              "long": "Long shots (under 40¢)", "kx": "Kalshi whale buys"}
    G = {k: {"lab": v, "n": 0, "w": 0, "px": 0.0, "ret": 0.0} for k, v in groups.items()}
    mk = {}

    dbg = {"st": {}, "keys": None, "rows": 0}

    def feed(rows, venue):
        for t in rows:
            if isinstance(t.get("trade"), dict):  # /outcomes items may wrap the trade
                t = dict(t["trade"], resolution=t.get("resolution") or t["trade"].get("resolution") or {k: t.get(k) for k in ("status", "winningOutcome")})
            r = t.get("resolution") or {}
            if not isinstance(r, dict):
                r = {}
            if dbg["keys"] is None and (r or t.get("status")):
                dbg["keys"] = sorted(r.keys())[:12] or ["top:" + str(t.get("status"))]
            st = str(r.get("status") or t.get("status") or "").lower()
            st = {"won": "win", "lost": "loss", "lose": "loss", "winner": "win", "loser": "loss"}.get(st, st)
            wo = r.get("winningOutcome", r.get("winner"))
            if st not in ("win", "loss") and wo is not None and t.get("outcome"):
                st = "win" if str(wo).lower() == str(t.get("outcome")).lower() else "loss"
            dbg["st"][st or "none"] = dbg["st"].get(st or "none", 0) + 1
            dbg["rows"] += 1
            m = t.get("market") or {}
            k = venue + ":" + str(m.get("conditionId") or m.get("ticker") or "")
            o = str(t.get("outcome") or "").lower()
            usd = num(t.get("amountUsd")) or 0
            buy = str(t.get("side") or "BUY").upper() == "BUY"
            e = mk.setdefault(k, {"m": {}, "win": None})
            if wo is not None:
                e["win"] = str(wo).lower()
            if buy and o:
                e["m"][o] = e["m"].get(o, 0) + usd
            if not buy or st not in ("win", "loss"):
                continue
            px = num(t.get("priceProbability"))
            if not px or not 0 < px < 1:
                continue
            won = st == "win"
            sm = (t.get("smartMoney") or {}).get("tier") in ("smart", "genius")
            keys = ["kx"] if venue == "kx" else ["all"] + (["smart"] if sm else []) + (["big"] if usd >= 25000 else []) + (["long"] if px < 0.4 else [])
            for g in keys:
                a = G[g]
                a["n"] += 1; a["w"] += won; a["px"] += px; a["ret"] += (1 / px - 1) if won else -1

    feed(pw_trades(key, "polymarket", 16, 7 * 24), "pm")
    try:
        feed(pw_trades(key, "kalshi", 8, 7 * 24), "kx")
    except PWCap:
        pass
    if G["all"]["n"] == 0:
        # Backup: Polywhaler's settled-bets feed, kept to sports markets.
        for status in ("win", "loss"):
            cur, q0 = "", None
            for _ in range(6):
                j = None
                for q in ([q0] if q0 else [f"/outcomes?status={status}&limit=500", f"/outcomes?status={status}&limit=100", f"/outcomes?status={status}"]):
                    try:
                        j = pw_get(q + ("&cursor=" + urllib.parse.quote(cur) if cur else ""), key)
                        q0 = q
                        break
                    except urllib.error.HTTPError as e:
                        dbg.setdefault("http", []).append(f"{q[:40]} {e.code} " + (e.read().decode("utf-8", "replace")[:160] if hasattr(e, "read") else ""))
                if j is None:
                    break
                rows = []
                for x in (j.get("data") or []):
                    tr = x.get("trade") if isinstance(x.get("trade"), dict) else x
                    cat = str(((tr.get("market") or {}).get("category")) or "").lower()
                    if cat in ("sports", "esports", ""):
                        y = dict(x)
                        y.setdefault("status", status)
                        rows.append(y)
                feed(rows, "pm")
                pg = j.get("pagination") or {}
                cur = pg.get("nextCursor") if pg.get("hasMore") else ""
                if not cur:
                    break
    out = {"T": int(time.time()), "g": [], "mk": {}, "dbg": dbg}
    for k, a in G.items():
        n = a["n"]
        out["g"].append({"k": k, "lab": a["lab"], "n": n, "w": a["w"], "wr": round(a["w"] / n, 3) if n else None,
                         "px": round(a["px"] / n, 3) if n else None, "edge": round((a["w"] - a["px"]) / n, 3) if n else None,
                         "roi": round(a["ret"] / n, 3) if n else None})
    for lab, lop in (("money", 1.0), ("lopsided", 2.0)):
        n = w = 0
        for v in mk.values():
            if not v["win"] or len(v["m"]) < 1:
                continue
            srt = sorted(v["m"].items(), key=lambda z: -z[1])
            top, nxt = srt[0], (srt[1][1] if len(srt) > 1 else 0)
            if top[1] < 5000 or top[1] < lop * nxt or (lop == 1.0 and top[1] == nxt):
                continue
            n += 1; w += top[0] == v["win"]
        out["mk"][lab] = {"n": n, "w": w}
    return out


def pw_add(agg, k, t, smart=False):
    """Per market, per outcome: b = USD bought, s = USD sold (sb/ss = by Smart/Genius wallets)."""
    o = str(t.get("outcome") or "").strip().lower()
    usd = num(t.get("amountUsd")) or 0
    if not k or not o or usd <= 0:
        return
    a = agg.setdefault(k, {}).setdefault(o, {"b": 0, "s": 0, "sb": 0, "ss": 0, "n": 0, "big": 0})
    buy = str(t.get("side") or "BUY").upper() == "BUY"
    a["b" if buy else "s"] += round(usd)
    if smart:
        a["sb" if buy else "ss"] += round(usd)
    a["n"] += 1
    a["big"] = max(a["big"], round(usd))


def pw_new_cappers(st, lb, old):
    """Wallets Polywhaler rates Smart/Genius that bet sports lately but aren't on our board.
    Checked with OUR rules (up over 30 days and 12 months) using Polymarket's free data, not Polywhaler requests."""
    mine = {wallet_of(r) for r in lb}
    now, cand = time.time(), {}
    for t in st:
        w = str(t.get("w") or "").lower()
        if w and w not in mine and t.get("tier") in ("smart", "genius"):
            c = cand.setdefault(w, {"who": t.get("who"), "tier": t.get("tier"), "sc": t.get("sc"), "rk": t.get("rk"), "n": 0, "usd": 0})
            c["n"] += 1; c["usd"] += t.get("usd") or 0
    for w, o in old.items():  # keep recent finds for a day
        if w not in cand and w not in mine and now - (o.get("T") or 0) < 86400:
            cand[w] = o
    out, checked = {}, 0
    for w, c in sorted(cand.items(), key=lambda z: -(z[1].get("usd") or 0))[:40]:
        o = old.get(w) or {}
        if o.get("per") and now - (o.get("T") or 0) < 12 * 3600:
            c.update(per=o["per"], cat=o.get("cat"), T=o["T"])
        elif checked < 10:
            checked += 1
            try:
                full = [from_v2(r) for r in v2_year(w, 2000)]
                rows = settled(full, [from_v2(r) for r in v2_pages(w, "OPEN", 1000)])
                c.update(per=period_stats(rows), cat=cat_records(rows), T=int(now))
            except Exception as e:
                print("new capper fail", w, str(e)[:80], file=sys.stderr)
                continue
        else:
            continue
        p = c["per"]
        c["ok"] = bool(p["n30"] >= 3 and p["p30"] > 0 and p["p365"] > 0)
        out[w] = c
    return out


def polywhaler(lb):
    """Polywhaler (Quant API): Kalshi + Polymarket sports whale money per market, and Polywhaler's
    Smart Money rating for our cappers. Needs the POLYWHALER_KEY repo secret. ~700 requests/day."""
    key = os.environ.get("POLYWHALER_KEY", "")
    if not key:
        print("polywhaler: skipped (no POLYWHALER_KEY secret)")
        return None
    out = {"t": int(time.time() * 1000), "h": PW_HOURS, "kx": {}, "pm": {}, "sm": {}, "err": "", "dbg": {}}
    prev = {}
    try:
        with open(os.path.join(OUT, "polywhaler.json")) as f:
            prev = json.load(f)
    except Exception:
        pass
    PW_USED.update(prev.get("used") or {})
    try:
        kt = pw_trades(key, "kalshi", 4, 24)
        out["kh"] = 24
        for t in kt:
            pw_add(out["kx"], (t.get("market") or {}).get("ticker"), t)
        out["kt"] = [pw_slim(t) for t in kt[:400]]  # 🟣 Kalshi Whales tab
    except Exception as e:
        out["err"] += "kalshi: " + str(e)[:150] + " "
    try:
        out["pp"] = []
        for t in pw_trades(key, "polymarket", 6):
            if is_prop((t.get("market") or {}).get("title")) and len(out["pp"]) < 200:
                out["pp"].append(pw_slim(t))  # player props for the Props tab
            sm = t.get("smartMoney") or {}
            pw_add(out["pm"], (t.get("market") or {}).get("conditionId"), t, sm.get("tier") in ("smart", "genius"))
            pw_add(out.setdefault("pms", {}), (t.get("market") or {}).get("marketSlug"), t, sm.get("tier") in ("smart", "genius"))
    except Exception as e:
        out["err"] += "polymarket: " + str(e)[:150] + " "
    # 🔥 Hot Games: sports events ranked by whale money over the last 24h (1 request).
    out["hot"] = []  # Hot Games tab removed
    # 🧩 Split bets: positions built from smaller fills that together pass the whale size (1 request).
    try:
        j = pw_get(f"/positions/aggregated?category=sports&from={pw_since(24)}&limit=500", key)
        ag = []
        for x in (j.get("data") or []):
            m = x.get("market") or {}
            usd = num(pick(x, "valueUsd", "amountUsd", "totalUsd", "sizeUsd", "costUsd", "totalAmountUsd"))
            if not usd:
                continue
            ag.append({"w": str(x.get("wallet") or "").lower(), "cid": m.get("conditionId") or x.get("conditionId"),
                       "o": x.get("outcome"), "usd": round(usd), "n": pick(x, "fillCount", "tradeCount", "fills", "trades")})
        if j.get("data") and "ag" not in out["dbg"]:
            out["dbg"]["ag"] = str(j["data"][0])[:300]
        out["ag"] = ag
    except PWCap:
        out["ag"] = prev.get("ag") or []
    except Exception as e:
        out["err"] += "aggregated: " + str(e)[:150] + " "
        out["ag"] = prev.get("ag") or []
    # 🎓 Smart Money Sports: bets by wallets Polywhaler scores 60+ (1 request).
    try:
        j = pw_get(f"/smart-money/trades?minScore=60&sports=only&from={pw_since(PW_HOURS)}&limit=200", key)
        out["st"] = [pw_slim(t) for t in (j.get("data") or [])]
    except Exception as e:
        out["err"] += "smart trades: " + str(e)[:150] + " "
        out["st"] = prev.get("st") or []
    # ✅ Signal Check: grade whale money on settled sports games, every 6 hours (~25 requests).
    sig = prev.get("sig") or {}
    graded = sum(g.get("n") or 0 for g in sig.get("g") or [])
    if time.time() - (sig.get("T") or 0) > (6 * 3600 if graded else 900):
        try:
            sig = pw_signal(key)
        except PWCap:
            pass
        except Exception as e:
            body = ""
            if isinstance(e, urllib.error.HTTPError):
                try:
                    body = e.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
            out["err"] += "signal: " + str(e)[:150] + " " + body + " "
    out["sig"] = sig
    # Polywhaler's own rating of each capper, refreshed every 12 hours to save requests.
    old = prev.get("sm") or {}
    now, fresh = time.time(), 0
    for r in lb[:80]:
        w = wallet_of(r)
        o = old.get(w)
        if o and now - (o.get("T") or 0) < 12 * 3600 and ("cl" in o or o.get("nt")):
            out["sm"][w] = o
            continue
        if fresh >= 20:  # spread first-time lookups over a few runs
            if o:
                out["sm"][w] = o
            continue
        fresh += 1
        try:
            d = pw_get(f"/wallets/{w}", key).get("data") or {}
            sm, st = d.get("smartMoney") or {}, d.get("stats") or {}
            cl = []
            for c in d.get("clusters") or []:
                cid = c.get("clusterId") if isinstance(c, dict) else c
                if cid is not None:
                    cl.append({"id": str(cid), "c": (c.get("confidence") if isinstance(c, dict) else None),
                               "n": (c.get("size") if isinstance(c, dict) else None)})
            if d.get("clusters") and "cl" not in out["dbg"]:
                out["dbg"]["cl"] = str(d.get("clusters"))[:300]
            rec = {"T": int(now), "tier": sm.get("tier"), "score": sm.get("score"), "rank": sm.get("rank"),
                   "wr": st.get("winRate"), "pnl": st.get("pnlUsd"), "ins": bool(d.get("confirmedInsider")), "cl": cl}
            try:  # 📈 / 📉 score trend over ~30 days
                import datetime
                frm = (datetime.date.today() - datetime.timedelta(days=45)).isoformat()
                hj = pw_get(f"/wallets/{w}/score/history?from={frm}", key)
                H = hj.get("data") if isinstance(hj, dict) else hj
                H = H.get("history") if isinstance(H, dict) else H
                pts = [(str(x.get("date") or x.get("day") or ""), num(x.get("score"))) for x in (H or []) if isinstance(x, dict)]
                pts = sorted(p for p in pts if p[0] and p[1] is not None)
                if "hist" not in out["dbg"]:
                    out["dbg"]["hist"] = str((H or [])[:2])[:300]
                if len(pts) >= 5:
                    cut = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
                    older = [p for p in pts if p[0] <= cut] or pts[:1]
                    rec["tr"] = round(pts[-1][1] - older[-1][1], 1)
            except PWCap:
                pass
            except Exception as e:
                print("score history fail", w, str(e)[:80], file=sys.stderr)
            out["sm"][w] = rec
        except PWCap:
            if o:
                out["sm"][w] = o
            continue
        except urllib.error.HTTPError as e:
            out["sm"][w] = {"T": int(now), "tier": None, "nt": 1} if e.code == 404 else (o or {})
            if e.code in (401, 403):
                out["err"] += f"wallets: HTTP {e.code} (check the key / Quant plan) "
                break
        except Exception as e:
            print("polywhaler wallet fail", w, str(e)[:100], file=sys.stderr)
    if not out["kx"] and not out["pm"] and prev.get("used", {}).get("day") == PW_USED["day"]:
        out["kx"], out["pm"] = prev.get("kx") or {}, prev.get("pm") or {}  # cap hit: keep the last good read
    out["used"] = dict(PW_USED)
    print("polywhaler: requests today", PW_USED["n"], "of", PW_DAILY_CAP)
    try:
        out["nc"] = pw_new_cappers(out.get("st") or [], lb, prev.get("nc") or {})
    except Exception as e:
        out["err"] += "new cappers: " + str(e)[:150] + " "
    print("polywhaler: kalshi mkts", len(out["kx"]), "poly mkts", len(out["pm"]), "rated", len(out["sm"]), out["err"])
    return out


def kalshi_details(tickers, combo_meta):
    """Leg-by-leg details for the Kalshi Whales cards, from Kalshi's free public API:
    what each leg is (stat, game), when it starts, its price now, and whether it already hit.
    Cached in data/kalshi_legs.json; settled legs are never fetched again."""
    old = {}
    try:
        with open(os.path.join(OUT, "kalshi_legs.json")) as f:
            old = json.load(f)
    except Exception:
        pass
    MK, EV, CB = old.get("mk") or {}, old.get("ev") or {}, old.get("cb") or {}
    now, calls = time.time(), [0]

    def kget(path):
        calls[0] += 1
        time.sleep(0.12)
        return get(KALSHI + path, tries=2)

    def market(t):
        o = MK.get(t)
        if o and (o.get("res") or now - (o.get("T") or 0) < 20 * 60):
            return o
        if calls[0] > 400:
            return o
        try:
            m = kget("/markets/" + urllib.parse.quote(t)).get("market") or {}
        except Exception as e:
            print("kalshi market fail", t, str(e)[:80], file=sys.stderr)
            return o
        px = None
        for k in ("last_price_dollars", "yes_ask_dollars"):
            if m.get(k) not in (None, ""):
                px = num(m.get(k)); break
        if px is None and m.get("last_price") is not None:
            px = (num(m.get("last_price")) or 0) / 100.0
        MK[t] = o = {"T": int(now), "ttl": m.get("title"), "y": m.get("yes_sub_title"), "ev": m.get("event_ticker"),
                     "st": m.get("status"), "res": m.get("result") or "", "px": px,
                     "exp": m.get("expected_expiration_time") or m.get("close_time"),
                     "occ": m.get("occurrence_datetime") or m.get("event_start_time") or m.get("start_time"),
                     "legs": [{"t": l.get("market_ticker"), "s": l.get("side")} for l in (m.get("mve_selected_legs") or [])]}
        return o

    def event(e):
        if not e or e in EV:
            return EV.get(e)
        if calls[0] > 400:
            return None
        try:
            v = kget("/events/" + urllib.parse.quote(e)).get("event") or {}
            EV[e] = {"ttl": v.get("title"), "sub": v.get("sub_title"), "ser": v.get("series_ticker")}
        except Exception as ex:
            print("kalshi event fail", e, str(ex)[:80], file=sys.stderr)
            EV[e] = None
        return EV[e]

    for tk in list(dict.fromkeys(t for t in tickers if t))[:60]:
        legs = [{"t": l.get("market_ticker"), "s": l.get("side")} for l in ((combo_meta.get(tk) or {}).get("mve_selected_legs") or [])]
        m = market(tk)
        if not legs and m:
            legs = m.get("legs") or []
        if legs:
            CB[tk] = legs
            for l in legs[:12]:
                lm = market(l["t"]) if l.get("t") else None
                if lm:
                    event(lm.get("ev"))
        elif m:
            event(m.get("ev"))
    keep = set(tickers)
    for tk in list(CB):
        if tk not in keep:
            del CB[tk]
    live = {l["t"] for v in CB.values() for l in v} | set(tickers)
    MK = {k: v for k, v in MK.items() if k in live}
    evs = {v.get("ev") for v in MK.values() if v}
    EV = {k: v for k, v in EV.items() if k in evs}
    print("kalshi details: combos", len(CB), "markets", len(MK), "events", len(EV), "calls", calls[0])
    return {"t": int(now * 1000), "cb": CB, "mk": MK, "ev": EV}


KSOC = "https://api.elections.kalshi.com/v1/social"


def kalshi_bettors(names):
    """Public Kalshi bettor records (the same keyless API kalshi.com profile pages use):
    profit, money traded, markets, and recent trades. Money values are in 1/10,000 of a dollar.
    Bettors who hide their stats come back as private. Cached 6h per bettor."""
    old = {}
    try:
        with open(os.path.join(OUT, "kalshi_bettors.json")) as f:
            old = json.load(f)
    except Exception:
        pass
    B, now, calls = old.get("b") or {}, time.time(), 0
    dbg = old.get("dbg") or {}
    for nm in list(dict.fromkeys(n for n in names if n))[:60]:
        o = B.get(nm)
        if o and now - (o.get("T") or 0) < 6 * 3600 and (not o.get("tr") or o["tr"][0].get("ts")):
            continue
        if calls > 180:
            break
        q = urllib.parse.quote(nm)
        rec = {"T": int(now)}
        try:
            calls += 1
            p = get(f"{KSOC}/profile?nickname={q}", tries=2)
            p = p.get("profile") or p
            rec.update(fol=p.get("follower_count") or p.get("followers"), joined=p.get("created_ts") or p.get("joined_ts") or p.get("created_time"),
                       cats=p.get("top_categories") or p.get("categories"))
        except Exception as e:
            rec["err"] = str(e)[:80]
        try:
            calls += 1
            m = get(f"{KSOC}/profile/metrics?nickname={q}", tries=2)
            m = m.get("metrics") or m
            if m.get("pnl") is None and m.get("dollars_traded") is None:
                rec["priv"] = 1
            else:
                rec.update(pnl=round((m.get("pnl") or 0) / 10000.0, 2), traded=round((m.get("dollars_traded") or 0) / 10000.0, 2),
                           mk=m.get("num_markets_traded"), oi=m.get("open_interest"))
        except urllib.error.HTTPError as e:
            rec["priv"] = 1 if e.code in (401, 403, 404) else rec.get("priv")
        except Exception as e:
            rec["err"] = str(e)[:80]
        # recent trades: try the endpoints kalshi.com uses; keep whichever answers
        for path in (f"/trades?nickname={q}&limit=50", f"/profile/trades?nickname={q}&limit=50"):
            try:
                calls += 1
                t = get(KSOC + path, tries=1)
                rows = t.get("trades") if isinstance(t, dict) else t
                if isinstance(rows, list):
                    if rows and "trades" not in dbg:
                        dbg["trades"] = {"path": path, "keys": sorted(rows[0].keys())[:30], "top": sorted(t.keys()) if isinstance(t, dict) else []}
                    tr = []
                    for r in rows[:50]:
                        side = r.get("taker_side") if r.get("taker_nickname") == nm else (r.get("maker_side") or ("no" if r.get("taker_side") == "yes" else "yes"))
                        tr.append({"tk": r.get("ticker") or r.get("market_ticker"), "s": side or r.get("side"),
                                   "px": num(r.get("price_dollars")) if r.get("price_dollars") is not None else (num(r.get("yes_price")) or 0) / 100.0,
                                   "n": num(r.get("count_fp") or r.get("count")), "ts": r.get("create_date") or r.get("created_time") or r.get("ts")})
                    rec["tr"] = tr
                    break
            except Exception as e:
                dbg.setdefault("trade_errs", {})[path.split("?")[0]] = str(e)[:80]
        B[nm] = rec
    print("kalshi bettors:", len(B), "calls", calls)
    return {"t": int(now * 1000), "b": B, "dbg": dbg}


def probe(wallet):
    """Record what each data source returns for one wallet so problems are visible in data/debug.json."""
    tests = []
    key = os.environ.get("ORCA_KEY", "")

    def rec(name, fn):
        try:
            code, body = fn()
            tests.append({"name": name, "status": code, "len": len(body), "snippet": body[:400]})
        except urllib.error.HTTPError as e:
            try:
                b = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                b = ""
            tests.append({"name": name, "status": e.code, "snippet": b})
        except Exception as e:
            tests.append({"name": name, "error": str(e)[:200]})

    def req(url, method="GET", body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (whale-scanner-data)"}
        if data:
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        r = urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=h), timeout=30)
        return r.status, r.read().decode("utf-8", "replace")

    rec("polymarket positions", lambda: req(f"{DATA_API}/v2/positions?user={wallet}&limit=2"))
    rec("polymarket closed", lambda: req(f"{DATA_API}/v2/positions?user={wallet}&status=CLOSED&limit=2"))
    rec("orca wallet GET", lambda: req(f"{ORCA}/api/v2/wallet/{wallet}"))
    for field in ("wallets", "addresses", "wallet", "wallet_addresses"):
        body = {field: [wallet] if field != "wallet" else wallet}
        rec("orca positions POST " + field, lambda b=body: req(f"{ORCA}/api/public/v1/wallets/positions", "POST", b))
        if key:
            rec("orca positions POST+key " + field, lambda b=body: req(f"{ORCA}/api/public/v1/wallets/positions", "POST", b, {"X-API-Key": key}))
    return tests


def dump(name, obj):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def main():
    t = int(time.time() * 1000)
    pos = {}
    _old_lb()  # remember last run's backtests before leaderboard.json is overwritten
    lb = leaderboard()
    print("leaderboard rows:", len(lb))
    if lb:
        dump("leaderboard.json", lb)
        wallets = [wallet_of(r) for r in lb[:TOP]]
        try:
            dump("debug.json", {"t": t, "wallet": wallets[0], "tests": probe(wallets[0])})
        except Exception as e:
            print("probe fail", e, file=sys.stderr)
        pos, closed = wallets_data(wallets)
        print("positions:", len(pos), "closed:", len(closed))
        if lb and lb[0].get("q") is not None:
            recent_form(lb, closed, pos)
            period_filter(lb)
            try:
                backtests(lb)
            except Exception as e:
                print("backtests fail", e, file=sys.stderr)
            dump("leaderboard.json", lb)
        dump("positions.json", pos)
        dump("closed.json", closed)
    k = kalshi_combos()
    print("kalshi combo trades:", k["combo"], "big:", len(k["rows"]))
    dump("kalshi.json", k)
    try:
        g = kalshi_games()
        g["t"] = t
        dump("kalshi_games.json", g)
    except Exception as e:
        print("kalshi games fail", e, file=sys.stderr)
    pw = None
    try:
        pw = polywhaler(lb)
        if pw:
            dump("polywhaler.json", pw)
    except Exception as e:
        print("polywhaler fail", e, file=sys.stderr)
    try:
        tks = [r["tk"] for r in k.get("rows") or [] if 0 < (r.get("p") or 0) < 0.97] + [t.get("tk") for t in ((pw or {}).get("kt") or [])]
        dump("kalshi_legs.json", kalshi_details(tks, k.get("meta") or {}))
    except Exception as e:
        print("kalshi details fail", e, file=sys.stderr)
    try:  # public records of the named Kalshi bettors on the Whales tab
        dump("kalshi_bettors.json", kalshi_bettors([t.get("who") for t in ((pw or {}).get("kt") or [])]))
    except Exception as e:
        print("kalshi bettors fail", e, file=sys.stderr)
    try:  # 🧠 self-learning: log picks, grade settled ones, update data/model.json
        import learn
        learn.run(OUT, lb, pos, pw, get, sport_of, wallet_of)
    except Exception as e:
        print("learn fail", e, file=sys.stderr)
    dump("meta.json", {"t": t, "lb": len(lb)})


if __name__ == "__main__":
    main()
