#!/usr/bin/env python3
"""DSE order book scraper (read-only, no login).

Opens the DSE investor portal, opens the Order Book panel, expands each
stock and records its price plus the buy/sell ladder.

Output (appended on every run, skipped if nothing changed):
  data/dse_summary.csv  one row per stock per run
  data/dse_ladder.csv   one row per ladder level per stock per run
On failure it saves debug/fail.png, debug/fail.html, debug/fail.txt.

Env options: DSE_URL, OUT_DIR, DEBUG_DIR, VIEWPORT=mobile, FORCE=1
"""
import csv
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

URL = os.getenv("DSE_URL", "https://investor.dse.co.tz")
OUT = Path(os.getenv("OUT_DIR", "data"))
DEBUG = Path(os.getenv("DEBUG_DIR", "debug"))
EAT = timezone(timedelta(hours=3))
# Overall time budget (seconds) for expanding rows; after this we stop retrying
# and save whatever was collected so a slow site can't hang the whole job.
DEADLINE = time.time() + int(os.getenv("SCRAPE_BUDGET", "300"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# Fallback list, used only if symbols can't be discovered from the page.
KNOWN = ["NMB", "CRDB", "VODA", "NICO", "ZAN TIMIZA ETF", "MCB", "DCB",
         "AFRIPRISE", "IEACLC-ETF", "TPCC", "TCC", "DSE", "SWIS",
         "VERTEX-ETF", "TOL", "MBP", "KCB", "TCCL", "PAL", "TTP", "TBL",
         "EABL", "JHL", "KA", "MKCB", "JATU", "MUCOBA", "NMG", "USL"]

NUM = re.compile(r"^[\d,]+(\.\d+)?$")
DASH = {"-", "—", "–"}
SKIP = {">", "›", "‹", "<", "^", "v", "⌃", "⌄"}


# ---------------------------------------------------------------- parsing
def to_num(s):
    s = s.replace(",", "").strip()
    try:
        return float(s) if "." in s else int(s)
    except ValueError:
        return None


def norm(text):
    return text.replace("−", "-").replace("\u00a0", " ")


def discover_symbols(text):
    """Symbol lines are followed by an UPPERCASE company-name line."""
    lines = [l.strip() for l in norm(text).splitlines() if l.strip()]
    found = []
    for i, l in enumerate(lines[:-1]):
        if (re.fullmatch(r"[A-Z][A-Z0-9\- ]{1,19}", l)
                and re.fullmatch(r"[A-Z][A-Z0-9 &.,'\-…]{7,}", lines[i + 1])
                and l not in found):
            found.append(l)
    return found


def _symbol_pat(sym):
    return re.compile(r"(?m)^[ \t]*" + re.escape(sym) + r"[ \t]*$")


def parse_row(text, sym):
    """Return (company, price, change_pct) from the collapsed row."""
    text = norm(text)
    for m in _symbol_pat(sym).finditer(text):
        lines = [l.strip() for l in text[m.end():m.end() + 400].splitlines()
                 if l.strip()]
        if not lines:
            continue
        company, price, change = lines[0], None, None
        for l in lines[1:8]:
            if price is None and NUM.match(l):
                price = to_num(l)
            elif change is None:
                c = re.search(r"([+\-]?\s*\d+(?:\.\d+)?)\s*%", l)
                if c:
                    change = float(c.group(1).replace(" ", ""))
        if price is not None:
            return company, price, change
    return "", None, None


def parse_ladder(text, sym, all_syms):
    """Return (rows, buy_pct, sell_pct); rows = [buy_qty, buy_px, sell_px, sell_qty]."""
    text = norm(text)
    others = [s for s in all_syms if s != sym]
    for m in _symbol_pat(sym).finditer(text):
        chunk = text[m.end():m.end() + 3000]
        tokens = chunk.split()
        up = [t.upper() for t in tokens]
        start = None
        for i in range(len(up)):
            if up[i:i + 4] == ["QTY", "BID", "ASK", "QTY"]:
                start = i + 4
                break
            if up[i:i + 8] == ["BUY", "QTY", "BUY", "PRICE", "SELL", "PRICE", "SELL", "QTY"]:
                start = i + 8
                break
        if start is None:
            continue
        # another stock's row sits before this ladder -> it isn't ours
        pos = chunk.upper().find("QTY")
        between = chunk[:pos] if pos >= 0 else ""
        if any(_symbol_pat(o).search(between) for o in others):
            continue
        vals = []
        for t in tokens[start:]:
            if t in SKIP:
                continue
            if NUM.match(t):
                vals.append(to_num(t))
            elif t in DASH:
                vals.append(None)
            else:
                break
        rows = [vals[i:i + 4] for i in range(0, len(vals) - len(vals) % 4, 4)]
        rows = [r for r in rows if any(v is not None for v in r)]
        b = re.search(r"Buy\s+(\d+)\s*%", chunk)
        s = re.search(r"Sell\s+(\d+)\s*%", chunk)
        return rows, (int(b.group(1)) if b else None), (int(s.group(1)) if s else None)
    return [], None, None


def page_meta(text):
    st = re.search(r"Market\s+(closed|open)", text, re.I)
    up = re.search(r"Updated\s+(\d{1,2}:\d{2}(?::\d{2})?)", text)
    return (st.group(1).lower() if st else ""), (up.group(1) if up else "")


# --------------------------------------------------------------- browser
def dump(page):
    DEBUG.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(DEBUG / "fail.png"), full_page=True)
        (DEBUG / "fail.html").write_text(page.content(), encoding="utf-8")
        (DEBUG / "fail.txt").write_text(page.inner_text("body"), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print("could not write debug files:", e)


def body_text(page):
    return page.inner_text("body")


def open_panel(page, timeout=30):
    """Look for the Order Book button, retrying until it renders."""
    import re as _re
    end = time.time() + timeout
    while time.time() < end:
        tries = [
            lambda: page.get_by_role("button", name=_re.compile(r"order\s*book", _re.I)),
            lambda: page.get_by_text(_re.compile(r"^\s*order\s*book\s*$", _re.I)),
            lambda: page.locator("[aria-label*='order' i], [title*='order' i]"),
        ]
        for make in tries:
            loc = make()
            for i in range(loc.count()):
                el = loc.nth(i)
                if el.is_visible():
                    el.click(timeout=5000)
                    return True
        time.sleep(1)
    print("TITLE:", page.title())
    print("BODY START:", body_text(page)[:500].replace("\n", " | "))
    return False


def wait_for_symbols(page, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        syms = discover_symbols(body_text(page))
        if len(syms) >= 10:
            return syms
        time.sleep(1)
    return []


def click_symbol(page, sym):
    loc = page.get_by_text(sym, exact=True)
    for i in reversed(range(loc.count())):
        el = loc.nth(i)
        if el.is_visible():
            el.scroll_into_view_if_needed()
            el.click(timeout=5000)
            return True
    return False


def wait_for_ladder(page, sym, all_syms, seconds):
    end = time.time() + seconds
    while time.time() < end:
        out = parse_ladder(body_text(page), sym, all_syms)
        if out[0]:
            return out
        time.sleep(0.5)
    return [], None, None


def ensure_expanded(page, sym, all_syms):
    """Expand sym's row if its ladder isn't already showing.
    Click, then wait for the ladder to appear (it can render slowly);
    retry the click once if nothing showed up."""
    out = parse_ladder(body_text(page), sym, all_syms)
    if out[0]:
        return out
    for _ in range(2):
        click_symbol(page, sym)
        out = wait_for_ladder(page, sym, all_syms, 6)
        if out[0]:
            return out
    return [], None, None


def log_missing(text, sym):
    t = norm(text)
    for m in _symbol_pat(sym).finditer(t):
        snippet = " | ".join(l.strip() for l in t[m.end():m.end() + 500].splitlines() if l.strip())
        print(f"DEBUG no ladder for {sym}: {snippet[:350]}")
        return
    print(f"DEBUG no ladder for {sym}: symbol not found in page text")


def run(page):
    opened = False
    for attempt in (1, 2):  # second attempt = fresh page load
        if attempt == 1:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        else:
            print("Order Book button not found - reloading and retrying")
            page.reload(wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:  # noqa: BLE001
            pass
        if open_panel(page):
            opened = True
            break
    if not opened:
        raise RuntimeError("Order Book button not found")
    syms = wait_for_symbols(page)
    if not syms:
        print("WARN: symbol discovery failed, using fallback list")
        syms = KNOWN
    first = body_text(page)
    status, updated = page_meta(first)
    if not status:
        hint = [l.strip() for l in first.splitlines()
                if re.search(r"(?i)market|closed|delayed|live", l)][:8]
        print("DEBUG market status not found; related lines:", hint)
    results = []
    for sym in syms:
        company, price, change = parse_row(first, sym)
        if time.time() < DEADLINE:
            rows, bp, sp = ensure_expanded(page, sym, syms)
        else:
            rows, bp, sp = [], None, None
        print(f"{sym}: price={price} rows={len(rows)}", flush=True)
        results.append(dict(symbol=sym, company=company, price=price,
                            change=change, rows=rows, bp=bp, sp=sp))
        time.sleep(random.uniform(0.8, 1.6))
    # second chance for any stock whose ladder didn't load the first time
    for r in results:
        if time.time() > DEADLINE:
            print("Budget used up, skipping retries", flush=True)
            break
        if not r["rows"]:
            r["rows"], r["bp"], r["sp"] = ensure_expanded(page, r["symbol"], syms)
            if not r["rows"]:
                log_missing(body_text(page), r["symbol"])
    if sum(1 for r in results if r["price"] is not None) < 5:
        raise RuntimeError("fewer than 5 stock prices parsed")
    return status, updated, results


# ---------------------------------------------------------------- output
def append_csv(path, header, rows):
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


def save(status, updated, results):
    OUT.mkdir(parents=True, exist_ok=True)
    fp = hashlib.sha1(json.dumps(
        [(r["symbol"], r["price"], r["change"], r["rows"]) for r in results],
        sort_keys=True).encode()).hexdigest()
    fpf = OUT / ".last_fingerprint"
    if (os.getenv("FORCE") != "1" and fpf.exists()
            and fpf.read_text().strip() == fp):
        print("No change since last run - nothing written.")
        return
    now = datetime.now(timezone.utc)
    utc = now.strftime("%Y-%m-%d %H:%M:%S")
    eat = now.astimezone(EAT).strftime("%Y-%m-%d %H:%M:%S")
    summ, lad = [], []

    def z(v):  # empty -> 0, so charts and sums work
        return 0 if v is None else v

    for r in results:
        rows = r["rows"]
        bid = z(rows[0][1]) if rows else 0
        ask = z(rows[0][2]) if rows else 0
        spread = ask - bid if (bid and ask) else 0
        summ.append([utc, eat, updated, status, r["symbol"], r["company"],
                     r["price"], z(r["change"]), bid, ask, spread,
                     z(r["bp"]), z(r["sp"])])
        if rows:
            for i, row in enumerate(rows, 1):
                lad.append([utc, r["symbol"], i] + [z(v) for v in row])
        else:  # no orders at all: still log the stock, as zeros
            lad.append([utc, r["symbol"], 1, 0, 0, 0, 0])
    append_csv(OUT / "dse_summary.csv",
               ["scraped_utc", "scraped_eat", "site_updated", "market",
                "symbol", "company", "price", "change_pct", "best_bid",
                "best_ask", "spread", "buy_depth_pct", "sell_depth_pct"], summ)
    append_csv(OUT / "dse_ladder.csv",
               ["scraped_utc", "symbol", "level", "buy_qty", "buy_price",
                "sell_price", "sell_qty"], lad)
    fpf.write_text(fp)
    missing = [r["symbol"] for r in results if not r["rows"]]
    print(f"Saved {len(summ)} stocks, {len(lad)} ladder rows. "
          f"Missing ladders: {missing or 'none'}")


def main():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        if os.getenv("VIEWPORT") == "mobile":
            args = dict(p.devices["Pixel 7"])
        else:
            args = {"viewport": {"width": 1280, "height": 900}, "user_agent": UA}
        ctx = browser.new_context(locale="en-US",
                                  timezone_id="Africa/Dar_es_Salaam", **args)
        page = ctx.new_page()
        try:
            save(*run(page))
        except Exception as e:  # noqa: BLE001
            print("FAILED:", e)
            dump(page)
            browser.close()
            sys.exit(1)
        browser.close()


if __name__ == "__main__":
    main()
