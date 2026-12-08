import os, time, threading, requests
from datetime import datetime, timezone, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler

BOT_TOKEN = (os.environ.get("GOLD_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or "").strip()
CHAT_ID = (os.environ.get("GOLD_CHAT_ID") or os.environ.get("CHAT_ID") or "").strip()
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()

IST = timezone(timedelta(hours=5, minutes=30))
SYMBOL = "GC=F"                 # Gold Futures (Real-Time XAU/USD Proxy)
VIRTUAL_BALANCE = 500.0         # Starting Virtual Capital ($500)
RISK_PER_TRADE_PCT = 0.015      # 1.5% Risk per scalp (~$7.50 risk)
SPREAD_SLIPPAGE = 0.35          # Realistic Gold Spread + Slippage ($0.35/oz)

# V2 Sniper Scalp SL & Fast Profit Protection
ATR_SL_MULT = 1.5               # Tighter 1.5x ATR SL (Clamped $3.50 to $7.50)
BE_TRIGGER_DOLLARS = 3.50       # +$3.50 move -> SL moves to Breakeven (+$0.60)
PARTIAL_TP_DOLLARS = 5.50       # +$5.50 move -> Book 50% profit & lock +$1.80 floor
TRAIL_START_DOLLARS = 7.50      # +$7.50 move -> Tight $2.50 trail behind peak
TRAIL_GAP_DOLLARS = 2.50
DAILY_LOSS_LIMIT_PCT = 0.04     # Pause trading if daily loss hits -4%
UNIVERSAL_COOLDOWN_SEC = 1800   # 30-min cooldown after ANY trade close (Win or Loss)
ZONE_BLOCK_SEC = 5400           # 90-min block near a recent SL price (+/- $4.00)

active_trade = None
closed_trades = []
latest_price = 0.0
latest_vwap = 0.0
trend_cache = {"dir": "CHOP", "adx": 0.0, "ts": 0}
last_close_time = 0
blocked_zones = []              # List of {"side": str, "price": float, "ts": float}
last_daily_report_date = ""
paused_today_date = ""

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"GOLD SCALPER V2 OK")
    def log_message(self, *args):
        pass

def start_http():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()

def send_tg(msg):
    if not BOT_TOKEN or not CHAT_ID:
        print("MISSING ENV: GOLD_BOT_TOKEN or GOLD_CHAT_ID is empty!")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
        if r.status_code != 200:
            print("TG API Err:", r.status_code, r.text)
    except Exception as e:
        print("TG Send Error:", e)

def keep_alive():
    while True:
        time.sleep(600)
        if RENDER_URL:
            try:
                requests.get(RENDER_URL, timeout=10)
            except Exception:
                pass

def get_session_info(now_ist):
    mins = now_ist.hour * 60 + now_ist.minute
    if (18 * 60) <= mins <= (22 * 60 + 30):
        return True, "🔥 NY KILLZONE (Prime Scalp)"
    if (12 * 60 + 30) <= mins < (18 * 60):
        return True, "🟢 LONDON SESSION (Active)"
    if (22 * 60 + 30) < mins <= (23 * 60 + 30):
        return True, "🟡 NY LATE SESSION"
    return False, "💤 ASIAN OFF-HOURS (Wait)"

def calc_unrealized(t, px):
    diff = (px - t["entry"]) if t["side"] == "BUY" else (t["entry"] - px)
    return (diff - SPREAD_SLIPPAGE) * t["rem_oz"]

def build_status():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%d-%m-%Y")
    _, session_str = get_session_info(now_ist)
    if paused_today_date == today_str:
        session_str = "🛑 PAUSED (Daily Loss Limit)"

    realized = sum(t["pnl"] for t in closed_trades)
    wins = sum(1 for t in closed_trades if t["pnl"] > 0)
    unrealized = calc_unrealized(active_trade, latest_price) if active_trade else 0.0
    cd_rem = max(0, int((UNIVERSAL_COOLDOWN_SEC - (time.time() - last_close_time)) / 60))

    header = (
        f"🥇 *XAU/USD Gold Sniper Scalper V2*\n"
        f"Session: *{session_str}*\n"
        f"Macro Bias (1H+15m): *{trend_cache['dir']}* (ADX: `{trend_cache['adx']:.1f}`)\n"
        f"Gold: `${latest_price:.2f}` | 5m VWAP: `${latest_vwap:.2f}`\n"
        f"Balance: *${VIRTUAL_BALANCE:.2f}* (Realized: `${realized:+.2f}`)\n"
        f"Floating: `${unrealized:+.2f}` | Closed: *{len(closed_trades)}* (W: *{wins}*)\n"
    )

    if active_trade:
        t = active_trade
        stage = "🔒TIGHT-TRAIL" if t["trailing"] else ("💰50%BOOKED" if t["partial_done"] else ("🛡️BE" if t["be_locked"] else "⚡15s-MONITOR"))
        pos_txt = (
            f"\n📌 *Active Scalp [{stage}]:*\n"
            f"• *{t['side']}* `{t['rem_oz']:.2f} oz` @ `${t['entry']:.2f}`\n"
            f"• SL: `${t['sl']:.2f}` | Peak: `${t['peak']:.2f}` | PnL: `${unrealized:+.2f}`"
        )
    else:
        cd_txt = f" (Cooldown: `{cd_rem}m` left)" if cd_rem > 0 else ""
        pos_txt = f"\n📌 *Active Scalp:* _Scanning 5m VWAP setup{cd_txt}..._"

    return header + pos_txt + "\n\n_Commands:_ `/status` | `/history` | `/session`"

def build_history():
    today_str = datetime.now(IST).strftime("%d-%m-%Y")
    today_trades = [t for t in closed_trades if t["date"] == today_str]
    if not today_trades and not active_trade:
        return f"📜 *Gold Scalp History ({today_str})*\n_No trades executed today yet._"
    lines = [f"📜 *Gold Scalp History ({today_str})*"]
    for i, t in enumerate(today_trades, 1):
        icon = "✅" if t["pnl"] > 0 else "❌"
        lines.append(
            f"{i}. {icon} *{t['side']}* `{t['oz']:.2f}oz` [{t['reason']}] `{t['time']}`\n"
            f"   Entry: `${t['entry']:.2f}` → Exit: `${t['exit']:.2f}` | Net: `${t['pnl']:+.2f}`"
        )
    total_pnl = sum(t["pnl"] for t in today_trades)
    wins = sum(1 for t in today_trades if t["pnl"] > 0)
    lines.append(
        f"\n📊 *Today Summary:* Closed: *{len(today_trades)}* (W: *{wins}* / L: *{len(today_trades)-wins}*)\n"
        f"💰 *Net PnL (After Spread):* `${total_pnl:+.2f}` | *Balance:* `${VIRTUAL_BALANCE:.2f}`"
    )
    return "\n".join(lines)

def tg_listener():
    offset = 0
    while True:
        try:
            if not BOT_TOKEN:
                time.sleep(10)
                continue
            r = requests.get(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 20},
                timeout=25,
            ).json()
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                txt = upd.get("message", {}).get("text", "").strip().lower()
                if txt in ("/status", "status", "/start"):
                    send_tg(build_status())
                elif txt in ("/history", "history", "/trades"):
                    send_tg(build_history())
                elif txt in ("/session", "session"):
                    now_ist = datetime.now(IST)
                    _, st = get_session_info(now_ist)
                    send_tg(f"🕒 *Gold Scalper Session*\nIST: `{now_ist.strftime('%H:%M IST')}`\nStatus: *{st}*")
        except Exception:
            time.sleep(5)

def fetch_gold_candles(interval, range_str):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}"
    r = requests.get(
        url,
        params={"interval": interval, "range": range_str},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10,
    )
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    ts = res["timestamp"]
    candles = []
    for i in range(len(ts)):
        if q["close"][i] is not None and q["high"][i] is not None and q["low"][i] is not None:
            candles.append({
                "dt": datetime.fromtimestamp(ts[i], tz=IST),
                "o": float(q["open"][i]),
                "h": float(q["high"][i]),
                "l": float(q["low"][i]),
                "c": float(q["close"][i]),
                "v": float(q["volume"][i] or 1.0),
            })
    return candles

def calc_ema(vals, period):
    k = 2 / (period + 1)
    ema = vals[0]
    for v in vals[1:]:
        ema = v * k + ema * (1 - k)
    return ema

def calc_rsi(vals, period=14):
    if len(vals) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(-period, 0):
        diff = vals[i] - vals[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g, avg_l = sum(gains) / period, sum(losses) / period
    return 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))

def calc_atr(candles, period=14):
    if len(candles) < period + 1:
        return 3.0
    trs = []
    for i in range(-period, 0):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / period

def calc_adx(candles, period=14):
    if len(candles) < period * 2:
        return 20.0
    plus_dm, minus_dm, tr_list = [], [], []
    for i in range(-period * 2 + 1, 0):
        up = candles[i]["h"] - candles[i - 1]["h"]
        dn = candles[i - 1]["l"] - candles[i]["l"]
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        tr_list.append(max(candles[i]["h"] - candles[i]["l"], abs(candles[i]["h"] - candles[i - 1]["c"]), abs(candles[i]["l"] - candles[i - 1]["c"])))
    atr_s = sum(tr_list[-period:])
    if atr_s == 0:
        return 0.0
    pdi = 100 * (sum(plus_dm[-period:]) / atr_s)
    mdi = 100 * (sum(minus_dm[-period:]) / atr_s)
    return 0.0 if (pdi + mdi) == 0 else 100 * abs(pdi - mdi) / (pdi + mdi)

def calc_intraday_vwap(candles_5m, today_str):
    today_c = [c for c in candles_5m if c["dt"].strftime("%d-%m-%Y") == today_str]
    src = today_c if len(today_c) >= 5 else candles_5m[-30:]
    pv_sum, v_sum = 0.0, 0.0
    for c in src:
        typical = (c["h"] + c["l"] + c["c"]) / 3.0
        vol = max(1.0, c["v"])
        pv_sum += typical * vol
        v_sum += vol
    return (pv_sum / v_sum) if v_sum > 0 else src[-1]["c"]

def update_macro_bias():
    global trend_cache
    if (time.time() - trend_cache["ts"]) < 600:
        return
    try:
        c_1h = fetch_gold_candles("1h", "1mo")
        time.sleep(0.4)
        c_15m = fetch_gold_candles("15m", "5d")
        if len(c_1h) >= 55 and len(c_15m) >= 25:
            cl_1h = [c["c"] for c in c_1h]
            cl_15m = [c["c"] for c in c_15m]
            ema21_1h = calc_ema(cl_1h[-30:], 21)
            ema50_1h = calc_ema(cl_1h[-55:], 50)
            ema21_15m = calc_ema(cl_15m[-25:], 21)
            adx_1h = calc_adx(c_1h, 14)

            if cl_1h[-1] > ema50_1h and ema21_1h > ema50_1h and cl_15m[-1] > ema21_15m and adx_1h >= 22:
                direction = "BULL"
            elif cl_1h[-1] < ema50_1h and ema21_1h < ema50_1h and cl_15m[-1] < ema21_15m and adx_1h >= 22:
                direction = "BEAR"
            else:
                direction = "CHOP"
            trend_cache = {"dir": direction, "adx": adx_1h, "ts": time.time()}
    except Exception as e:
        print("Macro bias err:", e)

def is_zone_blocked(side, px):
    now_ts = time.time()
    blocked_zones[:] = [z for z in blocked_zones if (now_ts - z["ts"]) < ZONE_BLOCK_SEC]
    for z in blocked_zones:
        if z["side"] == side and abs(px - z["price"]) <= 4.0:
            return True
    return False

def record_close(side, reason, entry, exit_px, oz_closed, is_final=True):
    global VIRTUAL_BALANCE, last_close_time
    raw_diff = (exit_px - entry) if side == "BUY" else (entry - exit_px)
    net_pnl = (raw_diff - SPREAD_SLIPPAGE) * oz_closed
    VIRTUAL_BALANCE += net_pnl
    if is_final:
        last_close_time = time.time()  # Universal cooldown after ANY final exit
        if reason == "STOP-LOSS":
            blocked_zones.append({"side": side, "price": entry, "ts": time.time()})
    t_now = datetime.now(IST)
    closed_trades.append({
        "side": side, "reason": reason, "oz": oz_closed,
        "entry": entry, "exit": exit_px, "pnl": net_pnl,
        "date": t_now.strftime("%d-%m-%Y"), "time": t_now.strftime("%H:%M IST"),
    })
    return net_pnl

def manage_active_scalp(px):
    global active_trade
    t = active_trade
    if t["side"] == "BUY":
        move = px - t["entry"]
        if px > t["peak"]:
            t["peak"] = px
        if move >= BE_TRIGGER_DOLLARS and not t["be_locked"]:
            t["sl"] = round(t["entry"] + 0.60, 2)
            t["be_locked"] = True
            send_tg(f"🛡️ *Scalp BE Locked!* BUY @ `${t['entry']:.2f}`\nSL moved to `${t['sl']:.2f}` (+${move:.2f})")
        if move >= PARTIAL_TP_DOLLARS and not t["partial_done"]:
            half_oz = round(t["rem_oz"] * 0.5, 2)
            t["rem_oz"] = round(t["rem_oz"] - half_oz, 2)
            t["partial_done"] = True
            t["sl"] = round(t["entry"] + 1.80, 2)
            booked = record_close("BUY", "PARTIAL-50%", t["entry"], px, half_oz, is_final=False)
            send_tg(f"💰 *50% Scalp Booked!* +`${booked:.2f}` @ `${px:.2f}`\nRunner SL locked at `${t['sl']:.2f}`")
        if move >= TRAIL_START_DOLLARS:
            new_sl = round(t["peak"] - TRAIL_GAP_DOLLARS, 2)
            if new_sl > t["sl"]:
                t["sl"] = new_sl
                t["trailing"] = True
        if px <= t["sl"]:
            reason = "TRAIL-RUNNER" if t["trailing"] else ("PROFIT-LOCK" if t["partial_done"] else ("BREAKEVEN" if t["be_locked"] else "STOP-LOSS"))
            pnl = record_close("BUY", reason, t["entry"], px, t["rem_oz"], is_final=True)
            active_trade = None
            send_tg(f"🔔 *GOLD {reason}* | BUY\nEntry: `${t['entry']:.2f}` → Exit: `${px:.2f}`\nNet PnL: `${pnl:+.2f}` | Balance: *${VIRTUAL_BALANCE:.2f}*\n_30m Cooldown Active_")
    else:
        move = t["entry"] - px
        if px < t["peak"]:
            t["peak"] = px
        if move >= BE_TRIGGER_DOLLARS and not t["be_locked"]:
            t["sl"] = round(t["entry"] - 0.60, 2)
            t["be_locked"] = True
            send_tg(f"🛡️ *Scalp BE Locked!* SELL @ `${t['entry']:.2f}`\nSL moved to `${t['sl']:.2f}` (+${move:.2f})")
        if move >= PARTIAL_TP_DOLLARS and not t["partial_done"]:
            half_oz = round(t["rem_oz"] * 0.5, 2)
            t["rem_oz"] = round(t["rem_oz"] - half_oz, 2)
            t["partial_done"] = True
            t["sl"] = round(t["entry"] - 1.80, 2)
            booked = record_close("SELL", "PARTIAL-50%", t["entry"], px, half_oz, is_final=False)
            send_tg(f"💰 *50% Scalp Booked!* +`${booked:.2f}` @ `${px:.2f}`\nRunner SL locked at `${t['sl']:.2f}`")
        if move >= TRAIL_START_DOLLARS:
            new_sl = round(t["peak"] + TRAIL_GAP_DOLLARS, 2)
            if new_sl < t["sl"]:
                t["sl"] = new_sl
                t["trailing"] = True
        if px >= t["sl"]:
            reason = "TRAIL-RUNNER" if t["trailing"] else ("PROFIT-LOCK" if t["partial_done"] else ("BREAKEVEN" if t["be_locked"] else "STOP-LOSS"))
            pnl = record_close("SELL", reason, t["entry"], px, t["rem_oz"], is_final=True)
            active_trade = None
            send_tg(f"🔔 *GOLD {reason}* | SELL\nEntry: `${t['entry']:.2f}` → Exit: `${px:.2f}`\nNet PnL: `${pnl:+.2f}` | Balance: *${VIRTUAL_BALANCE:.2f}*\n_30m Cooldown Active_")

def scan_gold_scalper():
    global active_trade, latest_price, latest_vwap, last_daily_report_date, paused_today_date
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%d-%m-%Y")

    if now_ist.hour == 23 and now_ist.minute >= 55 and last_daily_report_date != today_str:
        last_daily_report_date = today_str
        send_tg("🌙 *Gold Sniper V2 Daily Report*\n\n" + build_history())

    today_realized = sum(t["pnl"] for t in closed_trades if t["date"] == today_str)
    day_start_bal = VIRTUAL_BALANCE - today_realized
    if day_start_bal > 0 and today_realized <= -(day_start_bal * DAILY_LOSS_LIMIT_PCT):
        if paused_today_date != today_str:
            paused_today_date = today_str
            send_tg(f"🛑 *Gold Daily Loss Guard (-4%)*\nLoss: `${today_realized:+.2f}`. Paused until midnight IST.")

    # Fast 1m tick management when trade is active
    if active_trade:
        c_1m = fetch_gold_candles("1m", "1d")
        if c_1m:
            latest_price = c_1m[-1]["c"]
            manage_active_scalp(latest_price)
        return

    update_macro_bias()
    c_5m = fetch_gold_candles("5m", "5d")
    if len(c_5m) < 35:
        return

    closes = [c["c"] for c in c_5m]
    px = closes[-1]
    latest_price = px
    vwap = calc_intraday_vwap(c_5m, today_str)
    latest_vwap = vwap

    is_open, session_label = get_session_info(now_ist)
    if paused_today_date == today_str or not is_open:
        return
    if (time.time() - last_close_time) < UNIVERSAL_COOLDOWN_SEC:
        return

    ema9 = calc_ema(closes[-20:], 9)
    ema21 = calc_ema(closes[-25:], 21)
    rsi = calc_rsi(closes, 14)
    atr = calc_atr(c_5m, 14)
    sl_dist = max(3.50, min(7.50, round(atr * ATR_SL_MULT, 2)))
    risk_dollars = VIRTUAL_BALANCE * RISK_PER_TRADE_PCT
    lot_oz = max(0.10, round(risk_dollars / sl_dist, 2))
    last_candle = c_5m[-1]

    # 5m VWAP + EMA9/21 + Candle Color + 1H/15m Trend Confluence
    if (
        trend_cache["dir"] == "BULL"
        and px > vwap
        and px > ema9 > ema21
        and last_candle["c"] > last_candle["o"]
        and 53 <= rsi <= 66
        and not is_zone_blocked("BUY", px)
    ):
        sl = round(px - sl_dist, 2)
        active_trade = {
            "side": "BUY", "entry": px, "sl": sl, "peak": px,
            "rem_oz": lot_oz, "be_locked": False, "partial_done": False, "trailing": False
        }
        send_tg(
            f"🚀 *GOLD SNIPER BUY* [{session_label}]\n"
            f"1H+15m: `BULL` (ADX {trend_cache['adx']:.1f}) | 5m VWAP: `${vwap:.2f}`\n"
            f"Size: `{lot_oz:.2f} oz` @ `${px:.2f}` | RSI: `{rsi:.1f}`\n"
            f"Tight SL: `${sl:.2f}` (-${sl_dist:.2f}) | BE: +$3.5 | 50% TP: +$5.5"
        )
    elif (
        trend_cache["dir"] == "BEAR"
        and px < vwap
        and px < ema9 < ema21
        and last_candle["c"] < last_candle["o"]
        and 34 <= rsi <= 47
        and not is_zone_blocked("SELL", px)
    ):
        sl = round(px + sl_dist, 2)
        active_trade = {
            "side": "SELL", "entry": px, "sl": sl, "peak": px,
            "rem_oz": lot_oz, "be_locked": False, "partial_done": False, "trailing": False
        }
        send_tg(
            f"🔻 *GOLD SNIPER SELL* [{session_label}]\n"
            f"1H+15m: `BEAR` (ADX {trend_cache['adx']:.1f}) | 5m VWAP: `${vwap:.2f}`\n"
            f"Size: `{lot_oz:.2f} oz` @ `${px:.2f}` | RSI: `{rsi:.1f}`\n"
            f"Tight SL: `${sl:.2f}` (+${sl_dist:.2f}) | BE: +$3.5 | 50% TP: +$5.5"
        )

if __name__ == "__main__":
    threading.Thread(target=start_http, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    threading.Thread(target=tg_listener, daemon=True).start()
    send_tg(
        f"✅ *XAU/USD Gold Sniper Scalper V2 Live!*\n"
        f"• Engine: `1H+15m` Trend + `5m` VWAP Sniper + `1m` (15s) Fast Trail\n"
        f"• Fixes: 30m Universal Cooldown + $4 Rejection Zone Block + $7.50 Max SL\n"
        f"• Lock: BE (+$3.5) | 50% Book (+$5.5) | Tight $2.5 Trail (+$7.5)\n"
        f"Balance: *${VIRTUAL_BALANCE:.2f}* | Commands: `/status` `/history` `/session`"
    )
    while True:
        try:
            scan_gold_scalper()
            print(f"Gold V2 @ {datetime.now(IST).strftime('%H:%M:%S IST')} | Px: ${latest_price:.2f} | VWAP: ${latest_vwap:.2f} | Bal: ${VIRTUAL_BALANCE:.2f}")
        except Exception as e:
            print("Gold V2 loop err:", e)
        # Check every 15s when trade is open (1m fast trailing), every 45s when scanning
        time.sleep(15 if active_trade else 45)
