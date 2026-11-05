"""
NSE IQ200 ICT Angel One -> Google Sheets Bridge V2.0
Research/decision-support only. Does NOT place orders.

Security:
- Set credentials as environment variables; do not hard-code secrets.
- Google service-account JSON remains a local file.
- Missing/stale/invalid data is rejected. No synthetic FVG/BPR fallback.
"""

import os
import json
import time
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests
import pyotp
import gspread
from SmartApi import SmartConnect

# ----------------------------- CONFIGURATION -----------------------------
GOOGLE_JSON_FILE = os.getenv("GOOGLE_JSON_FILE", "service_account.json")
GOOGLE_SHEET_NAME = os.getenv(
    "GOOGLE_SHEET_NAME", "NSE_IQ200_ICT_FVG_Command_Center"
)
WORKSHEET_NAME = os.getenv("GOOGLE_WORKSHEET_NAME", "1_IQ200_Command_Center")

ANGEL_API_KEY = os.getenv("ANGEL_API_KEY", "")
ANGEL_CLIENT_CODE = os.getenv("ANGEL_CLIENT_CODE", "")
ANGEL_PIN = os.getenv("ANGEL_PIN", "")
ANGEL_TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET", "")

SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)
INDEX_TOKENS = {"NIFTY": "99926000", "BANKNIFTY": "99926009"}
STOCK_TOKENS = {
    "HDFCBANK": "1333",
    "ICICIBANK": "4963",
    "RELIANCE": "2885",
}
ALL_NSE_TOKENS = {**INDEX_TOKENS, **STOCK_TOKENS}

POLL_SECONDS = float(os.getenv("POLL_SECONDS", "5"))
CANDLE_REFRESH_SECONDS = int(os.getenv("CANDLE_REFRESH_SECONDS", "60"))
MAX_CANDLE_AGE_MINUTES = int(os.getenv("MAX_CANDLE_AGE_MINUTES", "15"))
SCRIP_CACHE_FILE = f"angel_scrip_master_{datetime.now():%Y%m%d}.json"
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("iq200_bridge")


class DataQualityError(RuntimeError):
    pass


def require_credentials() -> None:
    missing = [
        name for name, value in {
            "ANGEL_API_KEY": ANGEL_API_KEY,
            "ANGEL_CLIENT_CODE": ANGEL_CLIENT_CODE,
            "ANGEL_PIN": ANGEL_PIN,
            "ANGEL_TOTP_SECRET": ANGEL_TOTP_SECRET,
        }.items() if not value
    ]
    if missing:
        raise RuntimeError(
            "Missing environment variables: " + ", ".join(missing)
        )
    if not os.path.exists(GOOGLE_JSON_FILE):
        raise RuntimeError(
            f"Google service-account file not found: {GOOGLE_JSON_FILE}"
        )


def login_angel_one() -> SmartConnect:
    require_credentials()
    api = SmartConnect(api_key=ANGEL_API_KEY)
    otp = pyotp.TOTP(ANGEL_TOTP_SECRET).now()
    response = api.generateSession(ANGEL_CLIENT_CODE, ANGEL_PIN, otp)
    if not response or not response.get("status"):
        raise RuntimeError(
            f"Angel One login failed: {(response or {}).get('message', 'No response')}"
        )
    log.info("Angel One session created.")
    return api


def load_scrip_master() -> List[dict]:
    if os.path.exists(SCRIP_CACHE_FILE):
        try:
            with open(SCRIP_CACHE_FILE, "r", encoding="utf-8") as handle:
                cached = json.load(handle)
            if isinstance(cached, list) and cached:
                return cached
        except (OSError, json.JSONDecodeError):
            log.warning("Scrip cache unreadable; downloading a fresh copy.")

    response = requests.get(SCRIP_MASTER_URL, timeout=30)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or not payload:
        raise DataQualityError("Angel One scrip master is empty or invalid.")

    with open(SCRIP_CACHE_FILE, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)

    return payload


def get_nfo_index_options(master: List[dict]) -> List[dict]:
    result = [
        item for item in master
        if item.get("exch_seg") == "NFO"
        and item.get("instrumenttype") == "OPTIDX"
        and item.get("name") in INDEX_TOKENS
    ]
    if not result:
        raise DataQualityError("No NIFTY/BANKNIFTY OPTIDX contracts in scrip master.")
    return result


def safe_float(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DataQualityError(f"Invalid numeric field: {field}")
    if number <= 0:
        raise DataQualityError(f"Non-positive market value: {field}")
    return number


def market_data(api: SmartConnect, exchange: str, tokens: List[str]) -> Dict[str, dict]:
    response = api.getMarketData("FULL", {exchange: tokens})
    if not response or not response.get("status"):
        raise DataQualityError(
            f"{exchange} market-data API failed: {(response or {}).get('message')}"
        )
    fetched = ((response.get("data") or {}).get("fetched") or [])
    by_token = {str(item.get("symbolToken")): item for item in fetched}
    missing = [token for token in tokens if token not in by_token]
    if missing:
        raise DataQualityError(f"{exchange} quote missing token(s): {missing}")
    return by_token


def parse_candle_time(value: Any) -> datetime:
    text = str(value).replace("T", " ").replace("Z", "")
    # Angel One timestamps are normally local exchange timestamps.
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            pass
    raise DataQualityError(f"Unrecognized candle timestamp: {value}")


def fetch_completed_5m_candles(
    api: SmartConnect, index_name: str
) -> List[dict]:
    now = datetime.now()
    start = now - timedelta(days=5)
    response = api.getCandleData({
        "exchange": "NSE",
        "symboltoken": INDEX_TOKENS[index_name],
        "interval": "FIVE_MINUTE",
        "fromdate": start.strftime("%Y-%m-%d 09:15"),
        "todate": now.strftime("%Y-%m-%d %H:%M"),
    })
    if not response or not response.get("status"):
        raise DataQualityError(
            f"{index_name} candle API failed: {(response or {}).get('message')}"
        )

    rows = response.get("data") or []
    parsed = {}
    for row in rows:
        if not row or len(row) < 6:
            continue
        stamp = parse_candle_time(row[0])
        # Exclude the currently forming 5-minute candle.
        if stamp + timedelta(minutes=5) > now:
            continue
        o, h, low, close, volume = map(float, row[1:6])
        if min(o, h, low, close) <= 0 or h < max(o, low, close) or low > min(o, h, close):
            continue
        parsed[stamp] = {
            "time": stamp, "open": o, "high": h, "low": low,
            "close": close, "volume": volume,
        }

    candles = [parsed[key] for key in sorted(parsed)]
    if len(candles) < 15:
        raise DataQualityError(f"{index_name}: only {len(candles)} valid completed candles.")

    age_minutes = (now - candles[-1]["time"]).total_seconds() / 60
    if age_minutes > MAX_CANDLE_AGE_MINUTES:
        raise DataQualityError(
            f"{index_name}: latest completed candle is stale ({age_minutes:.1f} min)."
        )
    return candles


def find_fvgs(
    candles: List[dict], index_name: str, bias: str
) -> Tuple[dict, List[dict]]:
    min_gap = 6.0 if index_name == "NIFTY" else 15.0
    bullish, bearish = [], []

    # Three-candle ICT imbalance scan. Only completed candles are supplied.
    for i in range(2, len(candles)):
        first, middle, third = candles[i - 2], candles[i - 1], candles[i]
        if third["low"] > first["high"]:
            gap = third["low"] - first["high"]
            if gap >= min_gap:
                bullish.append({
                    "top": third["low"], "bottom": first["high"],
                    "time": third["time"], "gap": gap,
                    "origin": min(first["low"], middle["low"]),
                })
        if first["low"] > third["high"]:
            gap = first["low"] - third["high"]
            if gap >= min_gap:
                bearish.append({
                    "top": first["low"], "bottom": third["high"],
                    "time": third["time"], "gap": gap,
                    "origin": max(first["high"], middle["high"]),
                })

    chosen_pool = bullish if bias == "BULLISH" else bearish
    opposite_pool = bearish if bias == "BULLISH" else bullish
    if not chosen_pool:
        raise DataQualityError(f"No qualifying {bias.lower()} FVG found.")

    # Prefer the newest unmitigated FVG. A bullish zone is mitigated if a later
    # candle trades through its bottom; bearish if a later candle trades through its top.
    selected = None
    selected_index = None
    for item in reversed(chosen_pool):
        idx = next(
            (j for j, c in enumerate(candles) if c["time"] == item["time"]),
            None,
        )
        if idx is None:
            continue
        later = candles[idx + 1:]
        if bias == "BULLISH":
            mitigated = any(c["low"] <= item["bottom"] for c in later)
        else:
            mitigated = any(c["high"] >= item["top"] for c in later)
        if not mitigated:
            selected, selected_index = item, idx
            break

    if selected is None:
        raise DataQualityError(f"No unmitigated {bias.lower()} FVG found.")

    # A BPR exists only when the bullish and bearish price ranges genuinely overlap.
    is_bpr = False
    for opposite in opposite_pool:
        overlap = min(selected["top"], opposite["top"]) - max(
            selected["bottom"], opposite["bottom"]
        )
        if overlap > 0:
            is_bpr = True
            break

    recent = candles[-35:]
    recent_high = max(c["high"] for c in recent)
    recent_low = min(c["low"] for c in recent)
    buffer = 15.0 if index_name == "NIFTY" else 35.0

    if bias == "BULLISH":
        origin_sl = round(selected["origin"] - buffer, 2)
        risk = max(1.0, ((selected["top"] + selected["bottom"]) / 2) - origin_sl)
        target = round(max(recent_high, selected["top"] + risk * 2.0), 2)
    else:
        origin_sl = round(selected["origin"] + buffer, 2)
        risk = max(1.0, origin_sl - ((selected["top"] + selected["bottom"]) / 2))
        target = round(min(recent_low, selected["bottom"] - risk * 2.0), 2)

    return {
        "fvg_top": round(selected["top"], 2),
        "fvg_bottom": round(selected["bottom"], 2),
        "origin_sl": origin_sl,
        "target_dol": target,
        "is_bpr": "YES" if is_bpr else "NO",
        "detected_at": selected["time"].strftime("%Y-%m-%d %H:%M:%S"),
    }, candles


def find_swing_points(candles: List[dict], side: str, lookback: int = 3) -> List[Tuple[int, float]]:
    points = []
    for i in range(lookback, len(candles) - lookback):
        value = candles[i][side]
        window = [c[side] for c in candles[i - lookback:i + lookback + 1]]
        if side == "high" and value == max(window) and window.count(value) == 1:
            points.append((i, value))
        elif side == "low" and value == min(window) and window.count(value) == 1:
            points.append((i, value))
    return points


def ict_smt_status(
    active_candles: List[dict], peer_candles: List[dict], bias: str
) -> str:
    # Compare the latest two confirmed swing points on synchronized 5m bars.
    active_by_time = {c["time"]: c for c in active_candles}
    peer_by_time = {c["time"]: c for c in peer_candles}
    common_times = sorted(set(active_by_time) & set(peer_by_time))
    if len(common_times) < 20:
        return "NEUTRAL"
    a = [active_by_time[t] for t in common_times]
    p = [peer_by_time[t] for t in common_times]
    side = "low" if bias == "BULLISH" else "high"
    a_swings = find_swing_points(a, side)
    p_swings = find_swing_points(p, side)
    if len(a_swings) < 2 or len(p_swings) < 2:
        return "NEUTRAL"

    a1, a2 = a_swings[-2][1], a_swings[-1][1]
    p1, p2 = p_swings[-2][1], p_swings[-1][1]

    if bias == "BULLISH":
        # One index makes a lower low while the other does not.
        divergence = (a2 < a1 and p2 >= p1) or (p2 < p1 and a2 >= a1)
    else:
        # One index makes a higher high while the other does not.
        divergence = (a2 > a1 and p2 <= p1) or (p2 > p1 and a2 <= a1)
    return "CONFIRMED" if divergence else "NEUTRAL"


def flow_status(item: dict, bias: str) -> str:
    ltp = safe_float(item.get("ltp"), "stock ltp")
    opening = safe_float(item.get("open"), "stock open")
    change = (ltp - opening) / opening
    if abs(change) < 0.0015:
        return "NEUTRAL"
    aligned = (change > 0 and bias == "BULLISH") or (
        change < 0 and bias == "BEARISH"
    )
    return "ALIGNED" if aligned else "OPPOSING"


def expiry_date(contract: dict):
    return datetime.strptime(contract["expiry"].upper(), "%d%b%Y").date()


def contract_strike(contract: dict) -> float:
    # Angel One master strike is commonly stored in paise (e.g. 2250000 = 22500).
    return float(contract["strike"]) / 100.0


def resolve_option_contract(
    options: List[dict], index_name: str, spot: float, bias: str
) -> dict:
    today = datetime.now().date()
    opt_type = "CE" if bias == "BULLISH" else "PE"
    contracts = []
    for item in options:
        if item.get("name") != index_name or not str(item.get("symbol", "")).endswith(opt_type):
            continue
        try:
            exp = expiry_date(item)
            strike = contract_strike(item)
            if exp >= today and item.get("token") and strike > 0:
                contracts.append((exp, strike, item))
        except (ValueError, TypeError, KeyError):
            continue
    if not contracts:
        raise DataQualityError(f"No valid {index_name} {opt_type} contracts.")

    expiries = sorted({x[0] for x in contracts})
    expiry = expiries[0]
    now = datetime.now()
    if expiry == today and now.hour >= 13 and len(expiries) > 1:
        expiry = expiries[1]

    strikes = sorted({strike for exp, strike, _ in contracts if exp == expiry})
    if not strikes:
        raise DataQualityError("No strikes available for selected expiry.")

    # Choose the nearest one/two available ITM strikes from the actual master,
    # rather than assuming a fixed strike interval.
    atm = min(strikes, key=lambda x: abs(x - spot))
    itm_candidates = [s for s in strikes if (s < atm if opt_type == "CE" else s > atm)]
    target = (
        max(itm_candidates) if opt_type == "CE" and itm_candidates
        else min(itm_candidates) if opt_type == "PE" and itm_candidates
        else atm
    )
    matches = [
        item for exp, strike, item in contracts
        if exp == expiry and strike == target
    ]
    if not matches:
        raise DataQualityError("Could not resolve an option contract.")
    chosen = matches[0]
    return {
        "token": str(chosen["token"]),
        "symbol": chosen["symbol"],
        "strike": target,
        "opt_type": opt_type,
        "expiry": expiry,
        "is_expiry": "YES" if expiry == today else "NO",
        "lot_size": int(float(chosen.get("lotsize", 0) or 0)) or None,
    }


def classify_option_oi(
    previous: Optional[Tuple[float, float]],
    current_price: float,
    current_oi: float,
) -> str:
    if previous is None:
        return "NEUTRAL"
    old_price, old_oi = previous
    if old_price <= 0 or old_oi <= 0 or current_oi <= 0:
        return "NEUTRAL"
    price_change = (current_price - old_price) / old_price
    oi_change = (current_oi - old_oi) / old_oi
    if abs(price_change) < 0.002 or abs(oi_change) < 0.005:
        return "NEUTRAL"
    # For the selected directional option (CE for bullish, PE for bearish),
    # premium up + OI up = long buildup; premium up + OI down = short covering.
    if price_change > 0 and oi_change > 0:
        return "SUPPORTIVE"
    if price_change > 0 and oi_change < 0:
        return "SUPPORTIVE"
    if price_change < 0 and oi_change > 0:
        return "OPPOSING"
    if price_change < 0 and oi_change < 0:
        return "OPPOSING"
    return "NEUTRAL"


def in_killzone(now: datetime) -> str:
    clock = now.strftime("%H:%M")
    return "YES" if (
        "09:20" <= clock <= "11:30" or "13:15" <= clock <= "15:05"
    ) else "NO"


def update_dashboard(
    ws, index_name: str, expiry_flag: str, spot: float, fvg: dict,
    option_ltp: float, kz: str, smt: str, flows: dict, oi_status: str,
    data_status: str,
) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # Do NOT rewrite B25/B26 or any formula ranges. B24 is deliberately left
    # untouched as a manual rule-compliance confirmation in the dashboard.
    payload = [
        {"range": "B7", "values": [[expiry_flag]]},
        {"range": "B9:B15", "values": [
            [spot],
            [fvg["fvg_top"]],
            [fvg["fvg_bottom"]],
            [fvg["origin_sl"]],
            [fvg["target_dol"]],
            [option_ltp],
            [fvg["is_bpr"]],
        ]},
        {"range": "B18:B23", "values": [
            [kz],
            [smt],
            [flows["HDFCBANK"]],
            [flows["ICICIBANK"]],
            [flows["RELIANCE"]],
            [oi_status],
        ]},
        {"range": "B27:B28", "values": [[data_status], [stamp]]},
    ]
    ws.batch_update(payload, value_input_option="USER_ENTERED")


def run_bridge() -> None:
    require_credentials()
    log.info("Connecting to Google Sheets...")
    gc = gspread.service_account(filename=GOOGLE_JSON_FILE)
    sheet = gc.open(GOOGLE_SHEET_NAME)
    ws = sheet.worksheet(WORKSHEET_NAME)

    api = login_angel_one()
    options = get_nfo_index_options(load_scrip_master())

    previous_option_state = None
    cached_candles = {}
    cached_fvg = {}
    last_candle_fetch = {}
    last_selected = (None, None)

    log.info("V2 bridge running. Use B5=NIFTY/BANKNIFTY and B6=BULLISH/BEARISH.")

    while True:
        try:
            config = ws.batch_get(["B5:B6"])[0]
            active_index = (
                config[0][0].strip().upper()
                if len(config) > 0 and config[0] else "NIFTY"
            )
            bias = (
                config[1][0].strip().upper()
                if len(config) > 1 and config[1] else "BULLISH"
            )
            if active_index not in INDEX_TOKENS:
                raise DataQualityError("B5 must be NIFTY or BANKNIFTY.")
            if bias not in ("BULLISH", "BEARISH"):
                raise DataQualityError("B6 must be BULLISH or BEARISH.")

            nse = market_data(api, "NSE", list(ALL_NSE_TOKENS.values()))
            nifty = nse[INDEX_TOKENS["NIFTY"]]
            banknifty = nse[INDEX_TOKENS["BANKNIFTY"]]
            spot_item = nifty if active_index == "NIFTY" else banknifty
            spot = safe_float(spot_item.get("ltp"), "index spot")
            for key in ("HDFCBANK", "ICICIBANK", "RELIANCE"):
                safe_float(nse[STOCK_TOKENS[key]].get("ltp"), f"{key} ltp")

            now_epoch = time.time()
            selection = (active_index, bias)
            if (
                selection != last_selected
                or active_index not in last_candle_fetch
                or now_epoch - last_candle_fetch.get(active_index, 0) >= CANDLE_REFRESH_SECONDS
            ):
                active_candles = fetch_completed_5m_candles(api, active_index)
                peer_index = "BANKNIFTY" if active_index == "NIFTY" else "NIFTY"
                peer_candles = fetch_completed_5m_candles(api, peer_index)
                fvg, active_candles = find_fvgs(active_candles, active_index, bias)
                cached_candles[active_index] = active_candles
                cached_candles[peer_index] = peer_candles
                cached_fvg[selection] = fvg
                last_candle_fetch[active_index] = now_epoch
                last_selected = selection

            fvg = cached_fvg[selection]
            active_candles = cached_candles[active_index]
            peer_index = "BANKNIFTY" if active_index == "NIFTY" else "NIFTY"
            peer_candles = cached_candles[peer_index]
            smt = ict_smt_status(active_candles, peer_candles, bias)

            contract = resolve_option_contract(options, active_index, spot, bias)
            option_quote = market_data(api, "NFO", [contract["token"]])[contract["token"]]
            option_ltp = safe_float(option_quote.get("ltp"), "option ltp")
            option_oi = safe_float(option_quote.get("opnInterest"), "option OI")
            oi_status = classify_option_oi(
                previous_option_state, option_ltp, option_oi
            )
            previous_option_state = (option_ltp, option_oi)

            flows = {
                name: flow_status(nse[token], bias)
                for name, token in STOCK_TOKENS.items()
            }
            # VALID means the required quote, option, and completed candle
            # data passed the checks above. It is not a guarantee of execution quality.
            status = "VALID"
            update_dashboard(
                ws, active_index, contract["is_expiry"], spot, fvg,
                option_ltp, in_killzone(datetime.now()), smt, flows,
                oi_status, status,
            )
            log.info(
                "%s %s | spot %.2f | FVG %.2f-%.2f | %s %.2f | "
                "SMT %s | OI %s | data %s",
                active_index, bias, spot, fvg["fvg_bottom"], fvg["fvg_top"],
                contract["symbol"], option_ltp, smt, oi_status, status,
            )
            time.sleep(POLL_SECONDS)

        except KeyboardInterrupt:
            log.info("Bridge stopped by user.")
            break
        except DataQualityError as exc:
            log.error("DATA INVALID: %s", exc)
            try:
                ws.update_acell("B27", "ERROR")
                ws.update_acell("B28", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            except Exception:
                log.exception("Could not update dashboard data-quality status.")
            time.sleep(max(POLL_SECONDS, 10))
        except Exception:
            log.exception("Unexpected bridge error.")
            try:
                ws.update_acell("B27", "ERROR")
                ws.update_acell("B28", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            except Exception:
                log.exception("Could not update dashboard data-quality status.")
            time.sleep(10)


if __name__ == "__main__":
    run_bridge()
