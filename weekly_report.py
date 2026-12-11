"""
weekly_report.py -- how much would ONE LOT have made on the bot's alerts?

Reads the trade log(s) in this folder (*_trade_log.csv). For every alert the
bot plays out three separate trades -- "exit at T1", "exit at T2", "exit at T3"
-- each with the same stoploss (whichever comes first, else exit at EXIT_TIME).
This report adds up the Rs per lot for each plan, per week, so you can see
which target you should actually be taking.

A 4th plan, "Split", is scaling out: buy 3 lots, sell 1 lot at each of T1/T2/T3
(each lot keeps the original stoploss). It is shown per lot (total / 3) so it
compares fairly with the others, plus the 3-lot total.

Results are grouped by EXPIRY CYCLE (all alerts on contracts of the same
expiry), not by calendar week -- that is how a weekly option actually lives.

It also shows which alert of the day does best (1st / 2nd / 3rd) and which
time slot (09:16 / 09:29 / 09:59) -- win rate and Rs per lot for each.

Usage (from the bot folder):
    python weekly_report.py            # last 4 expiry cycles
    python weekly_report.py 8          # last 8 expiry cycles
    python weekly_report.py all        # everything in the log

Figures are BEFORE brokerage, taxes and slippage. Set COST_PER_TRADE_RS below
to your real round-trip cost per lot to see net numbers.
"""

import csv
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import re

FOLDER = Path(__file__).parent
ALERT_SLOTS = ["09:16", "09:29", "09:59"]   # same as the bot's slots
SLOT_END = "15:00"
_MONTH_CODE = {**{str(i): i for i in range(1, 10)}, "O": 10, "N": 11, "D": 12}
_MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL",
                                        "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
COST_PER_TRADE_RS = 0      # e.g. 60 = brokerage + charges for one buy + one sell

# Two families of exit plans, each played out on every alert:
#   %   : T1/T2/T3 = +20/40/60% of entry          (stoploss -20%)
#   pts : P1/P2/P3 = +15/25/40 points over entry  (stoploss = p_stoploss column)
# plus a "Split" for each family (3 lots, one sold at each target).
FAMILIES = {"%": ["t1", "t2", "t3"], "pts": ["p1", "p2", "p3"]}
SPLIT = {"%": "S%", "pts": "Spts"}
FAMILY_OF = {k: f for f, ks in FAMILIES.items() for k in ks} | {v: f for f, v in SPLIT.items()}
FAMILY_NAME = {"%": "% targets", "pts": "Point targets (SL -20%)"}
# Trailing-stop plans: no fixed target, no split.
FAMILIES["trail"] = ["trail_pct", "trail_pts", "trail_wide"]
SPLIT["trail"] = None
FAMILY_NAME["trail"] = "Trailing stop (let winners run)"
for _k in FAMILIES["trail"]:
    FAMILY_OF[_k] = "trail"


def register_tight_families(rows):
    """Add the 'tight stoploss' point plans (p1sl10 ...) found in the log."""
    sls = sorted({int(m.group(1)) for r in rows for k in r
                  for m in [re.fullmatch(r"p1sl(\d+)_result", k)] if m})
    for sl in sls:
        fam = f"sl{sl}"
        FAMILIES[fam] = [f"p{k}sl{sl}" for k in (1, 2, 3)]
        SPLIT[fam] = f"Ssl{sl}"
        FAMILY_NAME[fam] = f"Point targets, SL -{sl} pts"
        for k in FAMILIES[fam] + [SPLIT[fam]]:
            FAMILY_OF[k] = fam


def parse_date(d):
    """Log dates, including ones Excel rewrote as 11/6/2026."""
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(d.strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unknown date format in log: {d!r}")


def load_rows():
    rows = []
    for f in sorted(FOLDER.glob("*_trade_log.csv")):
        with f.open(newline="", encoding="utf-8-sig") as fh:
            rows += list(csv.DictReader(fh))
    return rows


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _final(x):
    return (x or "").split(" ")[0] in ("HIT", "SL", "EOD", "TRAIL")


def measured(rows, fam="%"):
    """Rows where every plan in this family has a final result."""
    return [r for r in rows if all(_final(r.get(f"{k}_result")) for k in FAMILIES[fam])]


def trade_pnl(r, k):
    """Rs per lot for one plan on one alert."""
    fam = FAMILY_OF[k]
    if k == SPLIT.get(fam):
        return sum(trade_pnl(r, j) for j in FAMILIES[fam]) / len(FAMILIES[fam])
    return (num(r.get(f"{k}_pnl_rs")) or 0) - COST_PER_TRADE_RS


def plan_stats(rows, k):
    fam = FAMILY_OF[k]
    done = measured(rows, fam)
    kinds = [] if k == SPLIT.get(fam) else [
        {"TRAIL": "HIT"}.get(x, x) for x in ((r.get(f"{k}_result") or "").split(" ")[0] for r in done)]
    pnl = [trade_pnl(r, k) for r in done]
    wins = sum(1 for p in pnl if p > 0)
    w = [p for p in pnl if p > 0]
    l = [p for p in pnl if p <= 0]
    return {"avg_win": sum(w) / len(w) if w else None, "avg_loss": sum(l) / len(l) if l else None,
            "n": len(done), "hit": kinds.count("HIT"), "sl": kinds.count("SL"),
            "eod": kinds.count("EOD"), "rs": sum(pnl),
            "win": (wins / len(done) * 100) if done else None,
            "avg": (sum(pnl) / len(done)) if done else None}


def plan_labels(rows):
    """{plan: label} e.g. t1 -> 'T1 (+20%)', p1 -> 'P1 (+15 pts)', from the log."""
    labels = {"S%": "Split T1-3", "Spts": "Split P1-3",
              "trail_pct": "Trail 25%", "trail_pts": "Trail pts",
              "trail_wide": "Trail 40% @+50"}
    for fam in FAMILIES:
        if fam.startswith("sl"):
            labels[SPLIT[fam]] = f"Split -{fam[2:]}"
            for k in FAMILIES[fam]:
                labels[k] = k.upper()
    for k in FAMILIES["%"]:
        labels[k] = k.upper()
    for k in FAMILIES["pts"]:
        labels[k] = k.upper()
    for r in rows:
        e = num(r.get("entry"))
        ts = [num(r.get(k)) for k in FAMILIES["%"]]
        if e and all(ts):
            for k, t in zip(FAMILIES["%"], ts):
                labels[k] = f"{k.upper()} (+{(t - e) / e * 100:.0f}%)"
            break
    for r in rows:
        e = num(r.get("entry"))
        ps = [num(r.get(k)) for k in FAMILIES["pts"]]
        if e and all(ps):
            for k, p in zip(FAMILIES["pts"], ps):
                labels[k] = f"{k.upper()} (+{p - e:.0f} pts)"
                for fam in FAMILIES:
                    if fam.startswith("sl"):
                        labels[f"{k}sl{fam[2:]}"] = f"{k.upper()} +{p - e:.0f}/-{fam[2:]}"
            break
    return labels


def plans_of(fam):
    return FAMILIES[fam] + ([SPLIT[fam]] if SPLIT.get(fam) else [])


def counts_line(rows):
    nodata = sum(r.get("result") == "NO DATA" for r in rows)
    done = len(measured(rows, "%"))
    still = len(rows) - done - nodata
    bits = [f"{len(rows)} alerts", f"{done} measured"]
    if nodata:
        bits.append(f"{nodata} no data")
    if still:
        bits.append(f"{still} open / not tracked yet")
    pts = len(measured(rows, "pts"))
    if pts != done:
        bits.append(f"{pts} with point-target results")
    return ", ".join(bits)


def plan_table(rows, labels, indent="  "):
    print(f"{indent}{'Exit plan':<15} {'Hit':>4} {'SL':>4} {'EOD':>4}  {'Win%':>5}  "
          f"{'Avg/trade':>10}  {'Rs per lot':>11}  {'avg win / avg loss':>19}  {'need win%':>9}")
    for fam in FAMILIES:
        if not measured(rows, fam):
            print(f"{indent}{FAMILY_NAME[fam]}: nothing measured yet")
            continue
        for k in plans_of(fam):
            s = plan_stats(rows, k)
            win = f"{s['win']:.0f}%" if s["win"] is not None else "-"
            avg = f"{s['avg']:+,.0f}" if s["avg"] is not None else "-"
            if k == SPLIT.get(fam):
                hit = sl = eod = "-"
                extra = f"   (3 lots: {s['rs'] * 3:+,.0f})"
            else:
                hit, sl, eod, extra = s["hit"], s["sl"], s["eod"], ""
            aw, al = s["avg_win"], s["avg_loss"]
            wl = (f"{aw:+,.0f} / {al:+,.0f}" if aw is not None and al is not None else "-")
            # win rate needed to break even with these average win / loss sizes
            need = (f"{abs(al) / (aw + abs(al)) * 100:.0f}%" if aw and al else "-")
            print(f"{indent}{labels[k]:<15} {hit:>4} {sl:>4} {eod:>4}  {win:>5}  "
                  f"{avg:>10}  {s['rs']:>+11,.0f}  {wl:>19}  {need:>9}{extra}")


def best_plan_line(rows, labels):
    stats = [(plan_stats(rows, k)["rs"], labels[k])
             for fam in FAMILIES if measured(rows, fam) for k in plans_of(fam)]
    if not stats:
        return "-"
    rs, label = max(stats)
    return f"{label} {rs:+,.0f}"


def breakdown(rows, key, title, labels):
    groups = defaultdict(list)
    for r in rows:
        groups[(r.get(key) or "-").strip() or "-"].append(r)
    for fam in FAMILIES:
        if not measured(rows, fam):
            continue
        print(f"\n  By {title} -- {FAMILY_NAME[fam]}:      (Rs per lot)")
        print(f"    {'':<34} {'measured':>8}  " + "  ".join(f"{labels[k]:>13}" for k in plans_of(fam)))
        for g in sorted(groups):
            rs = groups[g]
            n = len(measured(rs, fam))
            if not n:
                continue
            label = g if len(g) <= 34 else g[:32] + ".."
            vals = "  ".join(f"{plan_stats(rs, k)['rs']:>+13,.0f}" for k in plans_of(fam))
            print(f"    {label:<34} {n:>8}  {vals}")


def expiry_of(r):
    """(expiry date, label). Uses the logged expiry; for older rows reads it from
    the symbol: weekly NIFTY26N0924600CE = 2026-11-09; monthly NIFTY26NOV... has
    no day in it, so it is grouped as that month's monthly expiry."""
    if r.get("expiry"):
        try:
            d = datetime.strptime(r["expiry"][:10], "%Y-%m-%d").date()
            return d, f"{d:%a %d %b %Y}"
        except ValueError:
            pass
    sym = r.get("tradingsymbol", "")
    m = re.match(r"^[A-Z]+?(\d{2})([1-9OND])(\d{2})\d{3,6}(CE|PE)$", sym)
    if m:
        d = date(2000 + int(m.group(1)), _MONTH_CODE[m.group(2)], int(m.group(3)))
        return d, f"{d:%a %d %b %Y}"
    m = re.match(r"^[A-Z]+?(\d{2})([A-Z]{3})\d{3,6}(CE|PE)$", sym)
    if m and m.group(2) in _MONTHS:
        y, mo = 2000 + int(m.group(1)), _MONTHS[m.group(2)]
        last = (date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1))
        return last, f"{last:%b %Y} monthly"
    return r["_date"], f"unknown expiry ({r['_date']})"


def slot_of(r):
    """The logged slot, or worked out from the alert time for older rows."""
    if (r.get("slot") or "").strip():
        return f"Slot {r['slot']}"
    t = (r.get("time") or "")[:5]
    starts = ALERT_SLOTS + [SLOT_END]
    for i in range(len(ALERT_SLOTS)):
        if starts[i] <= t < starts[i + 1]:
            return f"Slot {i + 1}"
    return "outside slots"


def slot_label(name):
    if not name.startswith("Slot "):
        return name
    i = int(name.split()[1]) - 1
    end = ALERT_SLOTS[i + 1] if i + 1 < len(ALERT_SLOTS) else SLOT_END
    return f"{name} ({ALERT_SLOTS[i]}-{end})"


def tag_alert_order(rows):
    """1st / 2nd / 3rd alert of the day, per index."""
    by_day = defaultdict(list)
    for r in rows:
        by_day[(r.get("index"), r["date"])].append(r)
    for day_rows in by_day.values():
        for n, r in enumerate(sorted(day_rows, key=lambda r: r.get("time", "")), 1):
            r["_order"] = {1: "1st alert of day", 2: "2nd alert of day",
                           3: "3rd alert of day"}.get(n, f"{n}th alert of day")


def accuracy_table(rows, keyfunc, title, labels, label_fn=lambda k: k):
    """Win rate and Rs per lot for each exit plan, per group -- 'which works best'."""
    groups = defaultdict(list)
    for r in rows:
        groups[keyfunc(r)].append(r)
    best = None
    for fam in FAMILIES:
        if not measured(rows, fam):
            continue
        print(f"\n  {title} -- {FAMILY_NAME[fam]}:      win% and Rs per lot")
        print(f"    {'':<26} {'measured':>8}  " + "  ".join(f"{labels[k]:>17}" for k in plans_of(fam)))
        for g in sorted(groups):
            rs = groups[g]
            n = len(measured(rs, fam))
            if not n:
                continue
            cells = []
            for k in plans_of(fam):
                st = plan_stats(rs, k)
                win = f"{st['win']:.0f}%" if st["win"] is not None else "-"
                cells.append(f"{win:>4} {st['rs']:>+12,.0f}")
                if best is None or st["rs"] > best[0]:
                    best = (st["rs"], label_fn(g), labels[k])
            print(f"    {label_fn(g):<26} {n:>8}  " + "  ".join(f"{c:>17}" for c in cells))
    if best:
        print(f"    -> best so far: {best[1]} with {best[2]} ({best[0]:+,.0f})")


def scalp_section(rows):
    """For a scalper: how far each alert ran, how fast, and the best minute to exit."""
    sr = [r for r in rows if (r.get("activated") or "").startswith(("YES", "NO"))]
    print("\n" + "-" * 100)
    print("SCALPING VIEW (points vs entry -- from the alert minute until the stoploss)")
    if not sr:
        print("  no alerts with scalping data yet (starts with alerts tracked from 12 Nov)")
        return
    n = len(sr)
    act = sum(r["activated"] == "YES" for r in sr)
    peaks = [num(r.get("peak_pts")) for r in sr if num(r.get("peak_pts")) is not None]
    mins = sorted(num(r.get("mins_to_peak")) for r in sr if num(r.get("mins_to_peak")) is not None)
    lots = [num(r.get("lot_size")) or 0 for r in sr]
    lot = max(set(lots), key=lots.count) if lots else 0
    print(f"  Alerts: {n}   activated (went 10+ pts into profit before SL): {act} of {n} "
          f"({act / n * 100:.0f}%)")
    if peaks:
        print(f"  Peak before stoploss: average {sum(peaks) / len(peaks):+.1f} pts, "
              f"best {max(peaks):+.1f}, worst {min(peaks):+.1f}")
    if mins:
        print(f"  Minutes from alert to peak: median {mins[len(mins) // 2]:.0f} "
              f"(fastest {mins[0]:.0f}, slowest {mins[-1]:.0f})")
    cols = sorted({int(k[4:-1]) for r in sr for k in r if re.fullmatch(r"pts_\d+m", k)})
    best = None
    print("\n  Exit after N minutes (fixed time exit, that minute's price):")
    print(f"    {'minute':>8}  {'avg pts':>8}  {'in profit':>10}  {'Rs/lot avg':>11}")
    for m in cols:
        vals = [num(r.get(f"pts_{m}m")) for r in sr if num(r.get(f"pts_{m}m")) is not None]
        if not vals:
            continue
        avg = sum(vals) / len(vals)
        pos = sum(v > 0 for v in vals)
        print(f"    {m:>6}m  {avg:>+8.1f}  {pos:>4} of {len(vals):<3}  {avg * lot:>+11,.0f}")
        if best is None or avg > best[1]:
            best = (m, avg)
    if best:
        print(f"    -> best fixed exit so far: {best[0]} minutes ({best[1]:+.1f} pts avg)")
    for m in sorted({int(k[9:-1]) for r in sr for k in r if re.fullmatch(r"best_pts_\d+m", k)}):
        vals = [num(r.get(f"best_pts_{m}m")) for r in sr if num(r.get(f"best_pts_{m}m")) is not None]
        if vals:
            print(f"  Best price within first {m} min: average {sum(vals) / len(vals):+.1f} pts "
                  f"(the most a perfect exit could take in that window)")
    by = defaultdict(list)
    for r in sr:
        by[slot_of(r)].append(r)
    print("\n  By slot:")
    for g in sorted(by):
        rs = by[g]
        pk = [num(r.get("peak_pts")) for r in rs if num(r.get("peak_pts")) is not None]
        a = sum(r["activated"] == "YES" for r in rs)
        print(f"    {slot_label(g):<26} {len(rs):>3} alerts  activated {a}/{len(rs)}  "
              f"avg peak {sum(pk) / len(pk) if pk else 0:+.1f} pts")


def morning_scorecard():
    """How often the 8:45 report called Nifty's opening direction right."""
    path = FOLDER / "morning_log.csv"
    if not path.exists():
        return
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r.get("actual_open")]
    print("\n" + "-" * 100)
    print("MORNING REPORT SCORECARD (8:45 prediction vs Nifty's actual open)")
    if not rows:
        print("  no days completed yet -- the 5 PM report fills in the actual open")
        return
    n = len(rows)
    ok = sum(r.get("open_correct") == "YES" for r in rows)
    print(f"  Opening direction called right: {ok} of {n} days ({ok / n * 100:.0f}%)"
          f"   [UP / DOWN / FLAT, flat = within +/-0.15%]")
    by_pred = defaultdict(list)
    for r in rows:
        by_pred[r.get("predicted_open", "?")].append(r)
    for pred in ("UP", "FLAT", "DOWN"):
        g = by_pred.get(pred)
        if g:
            okp = sum(r.get("open_correct") == "YES" for r in g)
            acts = ", ".join(f"{a} {sum(r.get('actual_open') == a for r in g)}"
                             for a in ("UP", "FLAT", "DOWN"))
            print(f"    predicted {pred:<4}: {okp}/{len(g)} right   (actual: {acts})")
    print("\n  Each section's BULLISH / BEARISH verdict vs the actual open (NEUTRAL days skipped):")
    for key, name in [("us", "US markets"), ("crude", "Crude"), ("yields", "Bond yields"),
                      ("rupee", "Rupee"), ("gift", "GIFT Nifty"), ("adr", "Indian ADRs"),
                      ("war", "War & news"), ("data", "Economic data")]:
        calls = [r for r in rows if r.get(f"{key}_verdict") in ("BULLISH", "BEARISH")]
        if not calls:
            print(f"    {name:<13} no directional calls yet")
            continue
        right = sum((r[f"{key}_verdict"] == "BULLISH" and r["actual_open"] == "UP") or
                    (r[f"{key}_verdict"] == "BEARISH" and r["actual_open"] == "DOWN")
                    for r in calls)
        print(f"    {name:<13} {right}/{len(calls)} right ({right / len(calls) * 100:.0f}%)")
    gaps = [r for r in rows if r.get("actual_open") in ("UP", "DOWN")]
    if gaps:
        faded = sum(r.get("after_open") in ("FADED", "RECOVERED") for r in gaps)
        print(f"\n  Gap openings that reversed by the close: {faded} of {len(gaps)} "
              f"({faded / len(gaps) * 100:.0f}%) -- why the bot waits for the 09:16/09:29 slots")
    errs = [num(r.get("gift_error_pts")) for r in rows
            if r.get("gift_source") == "Kite" and num(r.get("gift_error_pts")) is not None]
    if errs:
        avg = sum(errs) / len(errs)
        print(f"  GIFT Nifty (Kite) vs actual open: average miss {avg:+.0f} pts over {len(errs)} days "
              f"({'opens ABOVE' if avg > 0 else 'opens BELOW'} what GIFT showed at 8:45)")


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    arg = sys.argv[1] if len(sys.argv) > 1 else "4"
    rows = load_rows()
    if not rows:
        print(f"No *_trade_log.csv found in {FOLDER}")
        return
    for r in rows:
        r["_date"] = parse_date(r["date"])
        r["date"] = r["_date"].isoformat()
        try:
            r["time"] = datetime.strptime(r.get("time", ""), "%H:%M:%S").strftime("%H:%M:%S")
        except ValueError:
            pass
    for r in rows:
        r["_expiry"], r["_expiry_label"] = expiry_of(r)
    cycles_all = sorted({r["_expiry"] for r in rows})
    if arg != "all":
        keep = set(cycles_all[-int(arg):])
        rows = [r for r in rows if r["_expiry"] in keep]
    if not rows:
        print("No alerts in that period.")
        return
    rows.sort(key=lambda r: (r["_date"], r.get("time", "")))
    tag_alert_order(rows)
    register_tight_families(rows)
    labels = plan_labels(rows)
    cost = f", minus Rs {COST_PER_TRADE_RS} costs per trade" if COST_PER_TRADE_RS else \
        " (before brokerage / taxes / slippage)"

    print("=" * 100)
    print(f"ONE-LOT RESULTS BY EXPIRY  {rows[0]['_date']} to {rows[-1]['_date']}{cost}")
    print("Each alert is played out as separate trades: exit at T1 / T2 / T3 (% of entry) and")
    print("at P1 / P2 / P3 (fixed points). Split = 3 lots, one sold at each target (per lot;")
    print("3-lot total in brackets).")
    print("=" * 100)

    cycles = defaultdict(list)
    for r in rows:
        cycles[(r["_expiry"], r["_expiry_label"])].append(r)
    for (exp, label) in sorted(cycles):
        cr = cycles[(exp, label)]
        days = sorted({r["_date"] for r in cr})
        idx = ", ".join(sorted({r.get("index") or "?" for r in cr}))
        print(f"\nExpiry {label} [{idx}] -- alerts {days[0]:%d %b} to {days[-1]:%d %b} -- "
              f"{counts_line(cr)}")
        if measured(cr) or measured(cr, "pts"):
            plan_table(cr, labels)
        else:
            print("  nothing measured in this cycle")

    print("\n" + "-" * 100)
    print(f"ALL EXPIRIES -- {counts_line(rows)}")
    plan_table(rows, labels)
    for fam in FAMILIES:
        n_cycles = sum(1 for c in cycles.values() if measured(c, fam))
        if n_cycles:
            print(f"\n  Average per measured expiry, {FAMILY_NAME[fam]} ({n_cycles}): " + " | ".join(
                f"{labels[k]} {plan_stats(rows, k)['rs'] / n_cycles:+,.0f}" for k in plans_of(fam)))
    if any(measured(rows, f) for f in FAMILIES):
        print(f"  Best plan so far: {best_plan_line(rows, labels)}")

    print("\n" + "-" * 100)
    print("WHICH ALERT WORKS BEST?")
    accuracy_table(rows, lambda r: r["_order"], "By alert order (1st / 2nd / 3rd of the day)", labels)
    accuracy_table(rows, slot_of, "By time slot", labels, slot_label)

    if len({r.get('index') for r in rows}) > 1:
        breakdown(rows, "index", "index", labels)
    breakdown(rows, "rsi_verdict", "RSI verdict", labels)
    breakdown(rows, "breakout", "breakout status", labels)
    breakdown(rows, "type", "CE / PE", labels)
    scalp_section(rows)
    morning_scorecard()
    print("\nSplit needs 3x the capital of the single-target plans (3 lots per trade).")
    print("Hit = target reached before stoploss.  SL = stoploss first.  "
          "EOD = neither by exit time.\nno data = contract expired before tracking "
          "started, so Kite had no candles for it.")


if __name__ == "__main__":
    main()
