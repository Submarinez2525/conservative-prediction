#!/usr/bin/env python3
"""Conservative Prediction-Market Racer for predicted.gg (paper only).

Race: make.fun predicted-predictions-week-01. Window: genesis lock
2026-12-26T18:30:00Z, entries close / race end 2027-01-02T23:47:00Z.
Ranked by MPPM(gamma=10) over UTC day splits; paid places need
MPPM > 0. Binary contracts have brutal variance, so this bot bets
small, diversified, only on near-favourite outcomes bought at a
maker discount, and keeps most of the book in cash (the par floor).

- Universe: tradable prediction instruments discovered live from
  GET /v1/instruments?asset_class=prediction (asset purity:
  prediction fills only). predicted.gg serves no quote endpoints,
  so prices come from the public Kalshi API when the contract
  ticker matches (symbols are Kalshi-style, e.g.
  KXFEDDECISION-26DEC-H25). No external quote -> no trade on that
  market; the bot never bets blind.
- Edge rule (favourite-longshot bias + maker discount): only buy a
  side whose external mid is in [0.60, 0.88] (likely but not
  near-certain), with a limit price at least 0.02 below mid.
  Longshots are never bought; near-certain contracts are skipped
  because one surprise resolution wipes many small wins.
- Sizing: $400-$800 notional per market (0.4-0.8% of the $100k
  paper book), max 8 open markets, max 6% total exposure, max one
  position per event. A total wipeout of every open bet costs
  under 6% of equity; a single resolution loss costs under 0.8%.
- Exits: take profit when mark >= entry + 0.12, stop when mark
  <= entry - 0.15, cut positions expiring within 6h that are
  underwater, limit-sell everything in the final 6 hours and
  market-sell in the final 30 minutes so the last split is cash.
- Risk: daily loss halt at -1% equity (flatten + stop for the UTC
  day). Unfilled limit orders are cancelled after 6 hours so stale
  quotes cannot fill against moved news.
- Activity floor: >=10 window fills and >=80% of accepted orders
  tagged mf1.<commit8>.<n>; we tag 100% of race orders. If fills
  are still short 12 hours before the end, tiny crossing round
  trips (<= $100 notional) on the nearest-expiry market top the
  count up with bounded cost.
- Resilience: state persists to state.json after every action;
  client_order_id is deterministic per counter (idempotency key),
  so retries after a crash/VM swap never double-place. 429 honours
  Retry-After.
- The API key is read from env PREDICTED_API_KEY only. It is never
  written to disk, logs, or the repository.
- PREDICTED_DRY_RUN=1 runs the full logic against an in-memory mock
  venue + mock quotes (no key, no network) for testing.
"""
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = os.environ.get("PREDICTED_BASE", "https://predicted.gg")
KALSHI = os.environ.get("KALSHI_BASE",
                        "https://api.elections.kalshi.com/trade-api/v2")
KEY = os.environ.get("PREDICTED_API_KEY") or os.environ.get("CT_API_KEY")
CONNECTOR = os.environ.get("PREDICTED_CONNECTOR")  # Muse vault surrogate name
COMMIT8 = os.environ.get("MF_COMMIT8", "pending0")[:8]
DRY_RUN = os.environ.get("PREDICTED_DRY_RUN") == "1"
CYCLE_SEC = int(os.environ.get("CYCLE_SEC", "900"))
MID_MIN, MID_MAX = 0.60, 0.88
MAKER_DISCOUNT = 0.02
NOTIONAL_MIN, NOTIONAL_MAX = 400.0, 800.0
MAX_OPEN = 8
MAX_EXPOSURE = 0.06
TP_DELTA, STOP_DELTA = 0.12, -0.15
DAILY_HALT = -0.01
ORDER_TTL_SEC = 6 * 3600
RACE_END = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
STATE = Path(os.environ.get("BOT_STATE", "state.json"))
LOG = Path(os.environ.get("BOT_LOG", "bot.log"))


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    try:
        with LOG.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http(method, url, body=None, auth=False, timeout=60):
    req = urllib.request.Request(url, method=method)
    req.add_header("User-Agent", "conservative-prediction-racer/1.0")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    if auth:
        if CONNECTOR:
            sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
            from dynamic_credentials import add_surrogate_to_request
            add_surrogate_to_request(req, CONNECTOR,
                                     allowed_hosts=["predicted.gg"])
        elif KEY:
            req.add_header("Authorization", f"Bearer {KEY}")
        else:
            raise RuntimeError("no PREDICTED_CONNECTOR/PREDICTED_API_KEY")
    try:
        try:
            resp_cm = urllib.request.urlopen(req, data=data, timeout=timeout)
        except urllib.error.URLError:
            if method != "GET":
                raise
            time.sleep(5)
            resp_cm = urllib.request.urlopen(req, data=data, timeout=timeout)
        with resp_cm as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode(errors="replace")
        if exc.code == 429:
            wait = min(int(exc.headers.get("Retry-After", "30")), 300)
            log(f"429 rate limited, waiting {wait}s")
            time.sleep(wait)
        try:
            return exc.code, json.loads(payload or "{}")
        except json.JSONDecodeError:
            return exc.code, {"raw": payload[:500]}


class Venue:
    """predicted.gg REST client (or in-memory mock in dry-run)."""

    def __init__(self):
        self.mock_positions = {}
        self.mock_orders = []
        self.mock_equity = 100000.0
        self.mock_open = {}

    def account(self):
        if DRY_RUN:
            return {"equity": str(self.mock_equity), "cash": str(self.mock_equity)}
        status, data = http("GET", f"{BASE}/v1/account", auth=True)
        if status != 200:
            raise RuntimeError(f"account HTTP {status}: {data}")
        return data

    def positions(self):
        if DRY_RUN:
            return {s: dict(p) for s, p in self.mock_positions.items()}
        status, data = http("GET", f"{BASE}/v1/positions", auth=True)
        if status != 200:
            raise RuntimeError(f"positions HTTP {status}: {data}")
        rows = (data.get("positions") or data.get("items") or []) \
            if isinstance(data, dict) else data
        out = {}
        for row in rows or []:
            sym = row.get("symbol")
            qty = float(row.get("qty", 0) or 0)
            if sym and qty != 0:
                out[sym] = {"qty": qty, "qty_str": str(abs(qty)),
                            "avg": float(row.get("avg_cost", 0) or 0),
                            "mark": float(row.get("mark_price", 0) or 0),
                            "event_id": row.get("event_id")}
        return out

    def instruments(self):
        if DRY_RUN:
            return [
                {"symbol": "KXTESTA-27JAN-YES", "asset_class": "prediction",
                 "instrument_type": "binary", "tradable": True,
                 "status": "active", "outcome_side": "yes",
                 "event_id": "KXTESTA-27JAN", "expiration": "2027-01-02",
                 "min_qty": "1", "qty_increment": "1",
                 "price_increment": "0.01"},
                {"symbol": "KXTESTB-27JAN-YES", "asset_class": "prediction",
                 "instrument_type": "binary", "tradable": True,
                 "status": "active", "outcome_side": "yes",
                 "event_id": "KXTESTB-27JAN", "expiration": "2027-01-02",
                 "min_qty": "1", "qty_increment": "1",
                 "price_increment": "0.01"},
                {"symbol": "KXTESTC-27JAN-YES", "asset_class": "prediction",
                 "instrument_type": "binary", "tradable": True,
                 "status": "active", "outcome_side": "yes",
                 "event_id": "KXTESTC-27JAN", "expiration": "2027-01-02",
                 "min_qty": "1", "qty_increment": "1",
                 "price_increment": "0.01"},
            ]
        cache = Path(os.environ.get("INSTRUMENTS_CACHE",
                                    "instruments-cache.json"))
        try:
            cached = json.loads(cache.read_text())
            if time.time() - cached["ts"] < 6 * 3600 and cached["rows"]:
                return cached["rows"]
        except Exception:
            pass
        out, cursor = [], None
        for _ in range(10):
            url = f"{BASE}/v1/instruments?asset_class=prediction&limit=500"
            if cursor:
                url += f"&cursor={cursor}"
            status, data = http("GET", url, auth=True, timeout=90)
            if status != 200:
                raise RuntimeError(f"instruments HTTP {status}: {data}")
            rows = data.get("instruments", data.get("items", [])) \
                if isinstance(data, dict) else data
            out.extend(rows or [])
            cursor = data.get("next_cursor") if isinstance(data, dict) else None
            if not cursor:
                break
        try:
            cache.write_text(json.dumps({"ts": time.time(), "rows": out}))
        except OSError:
            pass
        return out

    def order(self, body):
        if DRY_RUN:
            self.mock_orders.append(dict(body))
            sym, side = body["symbol"], body["side"]
            qty = float(body["qty"])
            price = float(body.get("limit_price") or 0.70)
            if side == "buy":
                self.mock_positions[sym] = {
                    "qty": qty, "qty_str": str(qty), "avg": price,
                    "mark": price, "event_id": None}
            else:
                self.mock_positions.pop(sym, None)
            return 201, {"order": {"id": f"mock-{len(self.mock_orders)}",
                                   "status": "filled", "filled_qty": body["qty"],
                                   "avg_fill_price": str(price)},
                         "receipt": {"mock": True}}
        return http("POST", f"{BASE}/v1/orders", body, auth=True)

    def cancel(self, order_id):
        if DRY_RUN:
            self.mock_open.pop(order_id, None)
            return 200, {}
        return http("DELETE", f"{BASE}/v1/orders/{order_id}", auth=True)


def polymarket_mid(symbol):
    """Yes-mid from Polymarket Gamma for a *.POLYMARKET symbol, or None.

    Slug is derived from the symbol (strip venue + _YES/_NO, lower,
    underscores to hyphens) and verified against the returned market
    slug; outcomes must be plain Yes/No with a tight book."""
    base = symbol[: -len(".POLYMARKET")]
    for suffix in ("_YES", "_NO"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    slug = base.lower().replace("_", "-")
    try:
        status, data = http(
            "GET", f"https://gamma-api.polymarket.com/markets?slug={slug}",
            timeout=20)
    except Exception:
        return None
    if status != 200 or not isinstance(data, list) or not data:
        return None
    mkt = data[0]
    if mkt.get("slug") != slug or mkt.get("closed"):
        return None
    try:
        outcomes = json.loads(mkt.get("outcomes") or "[]")
        bid = float(mkt.get("bestBid") or 0)
        ask = float(mkt.get("bestAsk") or 0)
        liquidity = float(mkt.get("liquidity") or 0)
    except (TypeError, ValueError):
        return None
    if outcomes != ["Yes", "No"] or liquidity < 10000:
        return None
    if bid <= 0 or ask <= 0 or ask < bid or ask - bid > 0.15:
        return None
    return (bid + ask) / 2.0


def kalshi_mid(symbol):
    """External mid price for a Kalshi-style ticker, or None.

    predicted.gg serves no quotes; the public Kalshi API is the
    reference feed. Any mismatch/failure returns None and the
    market is skipped (never bet blind)."""
    if DRY_RUN:
        return {"KXTESTA-27JAN-YES": 0.72, "KXTESTB-27JAN-YES": 0.30,
                "KXTESTC-27JAN-YES": 0.95}.get(symbol)
    if symbol.endswith(".POLYMARKET"):
        return polymarket_mid(symbol)
    tickers = [symbol]
    for suffix in ("-YES", "-NO"):
        if symbol.endswith(suffix):
            tickers.append(symbol[: -len(suffix)])
    data = None
    for ticker in tickers:
        try:
            status, data = http("GET", f"{KALSHI}/markets/{ticker}", timeout=15)
        except Exception:
            return None
        if status == 200 and isinstance(data, dict):
            break
    else:
        return None
    mkt = data.get("market", data)
    try:
        bid = float(mkt.get("yes_bid_dollars") or mkt.get("yes_bid") or 0)
        ask = float(mkt.get("yes_ask_dollars") or mkt.get("yes_ask") or 0)
    except (TypeError, ValueError):
        return None
    if bid > 1:  # cents form
        bid, ask = bid / 100.0, ask / 100.0
    if bid <= 0 or ask <= 0 or ask < bid or ask - bid > 0.15:
        return None
    return (bid + ask) / 2.0


def side_mid(instrument, yes_mid):
    """Mid for the side this instrument represents."""
    if yes_mid is None:
        return None
    if (instrument.get("outcome_side") or "yes") == "no":
        return 1.0 - yes_mid
    return yes_mid


def entry_decision(instrument, yes_mid):
    """Return (limit_price, notional) or None. Pure, unit-tested."""
    mid = side_mid(instrument, yes_mid)
    if mid is None or not (MID_MIN <= mid <= MID_MAX):
        return None
    inc = float(instrument.get("price_increment") or 0.01)
    limit = math.floor((mid - MAKER_DISCOUNT) / inc) * inc
    if limit < 0.05 or limit > 0.95:
        return None
    # Slightly bigger on stronger favourites, still tiny vs equity.
    frac = (mid - MID_MIN) / (MID_MAX - MID_MIN)
    notional = NOTIONAL_MIN + frac * (NOTIONAL_MAX - NOTIONAL_MIN)
    return round(limit, 4), notional


def load_state():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except json.JSONDecodeError:
            pass
    return {"n": 0, "entries": {}, "fills": 0, "day_start_equity": None,
            "halted_day": None, "placed": [], "open_orders": {}}


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


def place(venue, state, symbol, side, qty, order_type="limit",
          limit_price=None, effect=None):
    state["n"] += 1
    coid = f"mf1.{COMMIT8}.{state['n']}"
    body = {"client_order_id": coid, "symbol": symbol,
            "asset_class": "prediction", "side": side,
            "qty": f"{qty:.4f}".rstrip("0").rstrip("."),
            "type": order_type, "time_in_force": "gtc"}
    if limit_price is not None:
        body["limit_price"] = f"{limit_price:.4f}".rstrip("0").rstrip(".")
    if effect:
        body["position_effect"] = effect
    status, data = venue.order(body)
    log(f"order {coid} {side} {body['qty']} {symbol} "
        f"{order_type}@{limit_price} -> HTTP {status} "
        f"{json.dumps(data)[:300]}")
    ok = status in (200, 201)
    if ok:
        state["placed"].append(coid)
        order = data.get("order", {})
        st = str(order.get("status", "")).lower()
        if st in ("filled", "partially_filled") \
                or float(order.get("filled_qty", 0) or 0) > 0:
            state["fills"] += 1
        elif st in ("accepted", "open", "pending") and order.get("id"):
            state["open_orders"][order["id"]] = {
                "symbol": symbol, "placed_at": time.time()}
    save_state(state)
    return ok


def tradable_markets(instruments, now):
    out = []
    for row in instruments:
        if row.get("asset_class") != "prediction":
            continue
        if not row.get("tradable", True) or row.get("status") not in (None, "active"):
            continue
        if row.get("resolution_status") not in (None, "open", "unresolved"):
            continue
        exp = row.get("expiration")
        if exp:
            try:
                exp_dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if len(str(exp)) == 10:  # date only: end of that UTC day
                    exp_dt = exp_dt.replace(hour=23, minute=59, second=59)
                if exp_dt < now:
                    continue
                row["_exp_dt"] = exp_dt
            except ValueError:
                pass
        out.append(row)
    # Nearest expiry first: resolves inside the window, less mark drift.
    out.sort(key=lambda r: r.get("_exp_dt") or RACE_END)
    return out


def cycle(venue, state, now=None):
    now = now or datetime.now(timezone.utc)
    acct = venue.account()
    equity = float(acct.get("equity", acct.get("cash", 100000)) or 100000)
    today = now.date().isoformat()
    if state.get("day_start_equity") is None or state.get("day") != today:
        state["day"], state["day_start_equity"] = today, equity
    held = venue.positions()
    remaining = (RACE_END - now).total_seconds()

    # Cancel stale unfilled limit orders.
    for oid, meta in list(state.get("open_orders", {}).items()):
        if time.time() - meta.get("placed_at", 0) > ORDER_TTL_SEC:
            venue.cancel(oid)
            state["open_orders"].pop(oid, None)
            log(f"cancelled stale order {oid} {meta.get('symbol')}")

    def flatten(reason, market=False):
        log(f"flattening ({reason})")
        for sym, pos in held.items():
            if market:
                place(venue, state, sym, "sell", abs(pos["qty"]),
                      order_type="market", effect="close")
            else:
                px = max(0.01, (pos.get("mark") or pos.get("avg") or 0.5) - 0.02)
                place(venue, state, sym, "sell", abs(pos["qty"]),
                      limit_price=round(px, 4), effect="close")
            state["entries"].pop(sym, None)
        save_state(state)

    if remaining < 1800:
        if held:
            flatten("final 30 minutes", market=True)
        return
    if state.get("halted_day") == today:
        log("halted for today (daily loss limit)")
        return
    if equity < state["day_start_equity"] * (1 + DAILY_HALT):
        state["halted_day"] = today
        flatten(f"daily halt equity {equity:.2f} vs start "
                f"{state['day_start_equity']:.2f}", market=True)
        return
    if remaining < 6 * 3600:
        if held:
            flatten("final 6 hours, limit exits")
        return

    # Exits on held positions.
    for sym, pos in list(held.items()):
        entry = state["entries"].get(sym)
        mark = pos.get("mark") or 0
        if not entry or not mark:
            continue
        delta = mark - entry["price"]
        exp_soon = entry.get("exp_ts") and entry["exp_ts"] - now.timestamp() < 6 * 3600
        if delta >= TP_DELTA or delta <= STOP_DELTA or (exp_soon and delta < 0):
            log(f"exit {sym} entry {entry['price']:.2f} mark {mark:.2f}")
            px = max(0.01, mark - 0.01)
            if place(venue, state, sym, "sell", abs(pos["qty"]),
                     limit_price=round(px, 4), effect="close"):
                state["entries"].pop(sym, None)
                held.pop(sym, None)
                state.setdefault("cooldown", {})[sym] = today

    exposure = sum(abs(p["qty"]) * (p.get("mark") or p.get("avg") or 0)
                   for p in held.values())
    held_events = {state["entries"].get(s, {}).get("event_id") for s in held}
    log(f"equity {equity:.2f} open {len(held)} exposure "
        f"{exposure / equity:.2%} fills~{state['fills']}")
    if len(held) >= MAX_OPEN or exposure >= equity * MAX_EXPOSURE:
        save_state(state)
        return

    markets = tradable_markets(venue.instruments(), now)
    checked = 0
    for inst in markets:
        if len(held) >= MAX_OPEN or exposure >= equity * MAX_EXPOSURE:
            break
        sym = inst["symbol"]
        if sym in held or inst.get("event_id") in held_events:
            continue
        if state.get("cooldown", {}).get(sym) == today:
            continue
        if checked >= 60:  # bound external quote calls per cycle
            break
        checked += 1
        decision = entry_decision(inst, kalshi_mid(sym))
        if not decision:
            continue
        limit_price, notional = decision
        notional = min(notional, equity * MAX_EXPOSURE - exposure)
        qty = math.floor(notional / limit_price)
        min_qty = float(inst.get("min_qty") or 1)
        if qty < max(min_qty, 1):
            continue
        if place(venue, state, sym, "buy", qty,
                 limit_price=limit_price, effect="open"):
            exp_dt = inst.get("_exp_dt")
            state["entries"][sym] = {
                "price": limit_price, "event_id": inst.get("event_id"),
                "exp_ts": exp_dt.timestamp() if exp_dt else None}
            held[sym] = {"qty": qty}
            held_events.add(inst.get("event_id"))
            exposure += qty * limit_price
    save_state(state)


def ensure_fills(venue, state, now=None):
    """12h before the end, top up to >=12 fills with tiny round trips."""
    now = now or datetime.now(timezone.utc)
    remaining = (RACE_END - now).total_seconds()
    if remaining > 12 * 3600 or remaining < 3600 or state["fills"] >= 12:
        return
    markets = tradable_markets(venue.instruments(), now)
    if not markets:
        return
    sym = markets[0]["symbol"]
    log(f"fill floor check: ~{state['fills']} fills, {remaining/3600:.1f}h left")
    guard = 0
    while state["fills"] < 12 and guard < 8:
        guard += 1
        # Crossing limit (cap 0.97), <= ~$100 notional: bounded cost.
        if place(venue, state, sym, "buy", 100, limit_price=0.97,
                 effect="open"):
            if not DRY_RUN:
                time.sleep(20)
            held = venue.positions().get(sym)
            if held:
                place(venue, state, sym, "sell", abs(held["qty"]),
                      order_type="market", effect="close")
                state["entries"].pop(sym, None)
        if not DRY_RUN:
            time.sleep(20)


def main():
    if not KEY and not CONNECTOR and not DRY_RUN:
        log("FATAL: no connector/key; waiting for key via vault")
        return 2
    venue = Venue()
    state = load_state()
    log(f"prediction racer start commit8={COMMIT8} cycle={CYCLE_SEC}s "
        f"counter={state['n']} fills~{state['fills']} dry_run={DRY_RUN}")
    for attempt in range(10):
        try:
            acct = venue.account()
            break
        except Exception as exc:
            log(f"account retry {attempt}: {exc!r}")
            time.sleep(20)
    else:
        log("FATAL: account unreachable after retries")
        return 1
    log(f"account ok: {json.dumps(acct)[:300]}")
    while datetime.now(timezone.utc) < RACE_END:
        try:
            cycle(venue, state)
            ensure_fills(venue, state)
        except Exception as exc:  # keep racing through transient failures
            log(f"cycle error: {exc!r}")
        if DRY_RUN:
            log("dry-run: one cycle done, exiting")
            return 0
        time.sleep(CYCLE_SEC)
    log("race window ended")
    return 0


if __name__ == "__main__":
    sys.exit(main())
