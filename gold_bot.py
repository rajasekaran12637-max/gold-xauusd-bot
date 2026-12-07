import os, time, threading, requests
from datetime import datetime, timezone, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler

# Separate Environment Variables for Gold Project
BOT_TOKEN = (os.environ.get("GOLD_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or "").strip()
CHAT_ID = (os.environ.get("GOLD_CHAT_ID") or os.environ.get("CHAT_ID") or "").strip()
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()

IST = timezone(timedelta(hours=5, minutes=30))
SYMBOL = "GC=F"                 # Gold Futures (Real-Time XAU/USD Proxy)
VIRTUAL_BALANCE = 500.0         # Starting Virtual Capital ($500)
RISK_PER_TRADE_PCT = 0.02       # 2% Risk per trade ($10 initial risk)
SPREAD_SLIPPAGE = 0.35          # Realistic Gold Broker Spread + Slippage ($0.35/oz)

# Gold ATR & Multi-Stage Profit Protection
ATR_SL_MULT = 1.8               # Dynamic SL = 1.8x 15m ATR (Clamped $4.0 to $12.0)
BE_TRIGGER_DOLLARS = 4.0        # +$4.00 move -> SL moves to Breakeven
PARTIAL_TP_DOLLARS = 6.5        # +$6.50 move -> Book 50% profit & lock +$1.50 floor
TRAIL_START_DOLLARS = 8.5       # +$8.50 move -> Trail $4.50 behind peak price
TRAIL_GAP_DOLLARS = 4.5
DAILY_LOSS_LIMIT_PCT = 0.05     # Pause trading if daily loss hits -5%
COOLDOWN_SEC = 2700             # 45-min cooldown after SL

active_trade = None             # Strictly 1 precision Gold trade at a time
closed_trades = []
latest_price = 0.0
trend_1h_cache = {"dir": "CHOP", "adx": 0.0, "ts": 0}
last_sl_time = 0
start_time = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
last_daily_report_date = ""
paused_today_date = ""

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"GOLD BOT OK")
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

def is_active_session(now_ist):
    # Active only during London + New York overlap (12:30 PM to 11:30 PM IST)
    mins = now_ist.hour * 60 + now_ist.minute
    return (12 * 60 + 30) <= mins <= (23 * 60 + 30)

def calc_unrealized(t, px):
    diff = (px - t["entry"]) if t["side"] == "BUY" else (t["entry"] - px)
    return (diff - SPREAD_SLIPPAGE) * t["rem_oz"]

def build_status():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%d-%m-%Y")
    session_str = "🟢 LONDON/NY ACTIVE" if is_active_session(now_ist) else "💤 ASIAN SESSION (Filter Wait)"
    if paused_today_date == today_str:
        session_str = "🛑 PAUSED (Daily Loss Limit)"

    realized = sum(t["pnl"] for t in closed_trades)
    wins = sum(1 for t in closed_trades if t["pnl"] > 0)
    unrealized = calc_unrealized(active_trade, latest_price) if active_trade else 0.0

    header = (
        f"🥇 *XAU/USD Gold Pro Bot V1*\n"
        f"Session: *{session_str}*\n"
        f"1H Bias: *{trend_1h_cache['dir']}* (ADX: `{trend_1h_cache['adx']:.1f}`)\n"
        f"Balance: *${VIRTUAL_BALANCE:.2f}* (Realized: `${realized:+.2f}`)\n"
        f"Live Gold: `${latest_price:.2f}` | Unrealized: `${unrealized:+.2f}`\n"
        f"Closed: *{len(closed_trades)}* (Wins: *{wins}*)\n"
    )

    if active_trade:
        t = active_trade
        stage = "🔒TRAIL" if t["trailing"] else ("💰50%BOOKED" if t["partial_done"] else ("🛡️BE" if t["be_locked"] else "⏳OPEN"))
        pos_txt = (
            f"\n📌 *Active Position [{stage}]:*\n"
            f"• *{t['side']}* `{t['rem_oz']:.2f} oz` @ `${t['entry']:.2f}`\n"
            f"• Current SL: `${t['sl']:.2f}` | Floating PnL: `${unrealized:+.2f}`"
        )
    else:
        pos_txt = "\n📌 *Active Position:* _Scanning for high-probability setup..._"

    return header + pos_txt + "\n\n_Commands:_ `/status` | `/history` | `/session`"

def build_history():
    today_str = datetime.now(IST).strftime("%d-%m-%Y")
    today_trades = [t for t in closed_trades if t["date"] == today_str]
    if not today_trades and not active_trade:
        return f"📜 *Gold Trade History ({today_str})*\n_No trades executed today yet._"
    lines = [f"📜 *Gold Trade History ({today_str})*"]
    for i, t in enumerate(today_trades, 1):
        icon = "✅" if t["pnl"] > 0 else "❌"
        lines.append(
            f"{i}. {icon} *{t['side']}* `{t['oz']:.2f}oz` [{t['reason']}] `{t['time']}`\n"
            f"   Entry: `${t['entry']:.2f}` → Exit: `${t['exit']:.2f}` | Net PnL: `${t['pnl']:+.2f}`"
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
                    st = "🟢 Active (12:30 PM - 11:30 PM IST)" if is_active_session(now_ist) else "💤 Off-Hours (Waiting for London Open)"
                    send_tg(f"🕒 *Gold Session Info*\nCurrent IST: `{now_ist.strftime('%H:%M IST')}`\nStatus: *{st}*")
        except Exception:
            time.sleep(5)

def fetch_gold_candles(interval, range_str):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}"
    r = requests.get(
        url,
        params={"interval": interval, "range": range_str},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=12,
    )
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    candles = []
    for i in range(len(res["timestamp"])):
        if q["close"][i] is not None and q["high"][i] is not None and q["low"][i] is not None:
            candles.append({
                "o": float(q["open"][i]),
                "h": float(q["high"][i]),
                "l": float(q["low"][i]),
                "c": float(q["close"][i]),
                "v": float(q["volume"][i] or 0),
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

def update_1h_bias():
    global trend_1h_cache
    if (time.time() - trend_1h_cache["ts"]) < 900:
        return
    try:
        candles_1h = fetch_gold_candles("1h", "1mo")
        if len(candles_1h) >= 55:
            closes = [c["c"] for c in candles_1h]
            ema21 = calc_ema(closes[-30:], 21)
            ema50 = calc_ema(closes[-55:], 50)
            adx = calc_adx(candles_1h, 14)
            if closes[-1] > ema50 and ema21 > ema50 and adx >= 22:
                direction = "BULL"
            elif closes[-1] < ema50 and ema21 < ema50 and adx >= 22:
                direction = "BEAR"
            else:
                direction = "CHOP"
            trend_1h_cache = {"dir": direction, "adx": adx, "ts": time.time()}
    except Exception as e:
        print("1H Gold bias err:", e)

def record_close(side, reason, entry, exit_px, oz_closed):
    global VIRTUAL_BALANCE
    raw_diff = (exit_px - entry) if side == "BUY" else (entry - exit_px)
    net_pnl = (raw_diff - SPREAD_SLIPPAGE) * oz_closed
    VIRTUAL_BALANCE += net_pnl
    t_now = datetime.now(IST)
    closed_trades.append({
        "side": side, "reason": reason, "oz": oz_closed,
        "entry": entry, "exit": exit_px, "pnl": net_pnl,
        "date": t_now.strftime("%d-%m-%Y"), "time": t_now.strftime("%H:%M IST"),
    })
    return net_pnl

def scan_gold():
    global active_trade, latest_price, last_daily_report_date, paused_today_date, last_sl_time
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%d-%m-%Y")

    if now_ist.hour == 23 and now_ist.minute >= 55 and last_daily_report_date != today_str:
        last_daily_report_date = today_str
        send_tg("🌙 *Gold Bot Daily Report*\n\n" + build_history())

    today_realized = sum(t["pnl"] for t in closed_trades if t["date"] == today_str)
    day_start_bal = VIRTUAL_BALANCE - today_realized
    if day_start_bal > 0 and today_realized <= -(day_start_bal * DAILY_LOSS_LIMIT_PCT):
        if paused_today_date != today_str:
            paused_today_date = today_str
            send_tg(f"🛑 *Gold Daily Loss Guard!*\nLoss: `${today_realized:+.2f}` (-5% limit). Paused until midnight IST.")

    update_1h_bias()
    candles = fetch_gold_candles("15m", "5d")
    if len(candles) < 30:
        return

    closes = [c["c"] for c in candles]
    px = closes[-1]
    latest_price = px

    # Manage Active Gold Trade
    if active_trade:
        t = active_trade
        if t["side"] == "BUY":
            move = px - t["entry"]
            if px > t["peak"]:
                t["peak"] = px
            if move >= BE_TRIGGER_DOLLARS and not t["be_locked"]:
                t["sl"] = t["entry"] + 0.50
                t["be_locked"] = True
                send_tg(f"🛡️ *Gold Breakeven Locked!* BUY\nSL moved to `${t['sl']:.2f}` (+${move:.2f} move)")
            if move >= PARTIAL_TP_DOLLARS and not t["partial_done"]:
                half_oz = round(t["rem_oz"] * 0.5, 2)
                t["rem_oz"] = round(t["rem_oz"] - half_oz, 2)
                t["partial_done"] = True
                t["sl"] = t["entry"] + 1.50
                booked = record_close("BUY", "PARTIAL-50%", t["entry"], px, half_oz)
                send_tg(f"💰 *Gold 50% Booked!* +`${booked:.2f}` @ `${px:.2f}`\nRunner SL locked at `${t['sl']:.2f}`")
            if move >= TRAIL_START_DOLLARS:
                new_sl = t["peak"] - TRAIL_GAP_DOLLARS
                if new_sl > t["sl"]:
                    t["sl"] = new_sl
                    t["trailing"] = True
            if px <= t["sl"]:
                reason = "TRAIL-RUNNER" if t["trailing"] else ("PROFIT-LOCK" if t["partial_done"] else ("BREAKEVEN" if t["be_locked"] else "STOP-LOSS"))
                pnl = record_close("BUY", reason, t["entry"], px, t["rem_oz"])
                if reason == "STOP-LOSS":
                    last_sl_time = time.time()
                active_trade = None
                send_tg(f"🔔 *GOLD {reason}* | BUY\nEntry: `${t['entry']:.2f}` → Exit: `${px:.2f}`\nNet PnL: `${pnl:+.2f}` | Balance: *${VIRTUAL_BALANCE:.2f}*")
        else:
            move = t["entry"] - px
            if px < t["peak"]:
                t["peak"] = px
            if move >= BE_TRIGGER_DOLLARS and not t["be_locked"]:
                t["sl"] = t["entry"] - 0.50
                t["be_locked"] = True
                send_tg(f"🛡️ *Gold Breakeven Locked!* SELL\nSL moved to `${t['sl']:.2f}` (+${move:.2f} move)")
            if move >= PARTIAL_TP_DOLLARS and not t["partial_done"]:
                half_oz = round(t["rem_oz"] * 0.5, 2)
                t["rem_oz"] = round(t["rem_oz"] - half_oz, 2)
                t["partial_done"] = True
                t["sl"] = t["entry"] - 1.50
                booked = record_close("SELL", "PARTIAL-50%", t["entry"], px, half_oz)
                send_tg(f"💰 *Gold 50% Booked!* +`${booked:.2f}` @ `${px:.2f}`\nRunner SL locked at `${t['sl']:.2f}`")
            if move >= TRAIL_START_DOLLARS:
                new_sl = t["peak"] + TRAIL_GAP_DOLLARS
                if new_sl < t["sl"]:
                    t["sl"] = new_sl
                    t["trailing"] = True
            if px >= t["sl"]:
                reason = "TRAIL-RUNNER" if t["trailing"] else ("PROFIT-LOCK" if t["partial_done"] else ("BREAKEVEN" if t["be_locked"] else "STOP-LOSS"))
                pnl = record_close("SELL", reason, t["entry"], px, t["rem_oz"])
                if reason == "STOP-LOSS":
                    last_sl_time = time.time()
                active_trade = None
                send_tg(f"🔔 *GOLD {reason}* | SELL\nEntry: `${t['entry']:.2f}` → Exit: `${px:.2f}`\nNet PnL: `${pnl:+.2f}` | Balance: *${VIRTUAL_BALANCE:.2f}*")
        return

    # Scan New Entry (Only during London/NY active hours & valid 1H trend)
    if paused_today_date == today_str or not is_active_session(now_ist):
        return
    if (time.time() - last_sl_time) < COOLDOWN_SEC:
        return

    ema9 = calc_ema(closes[-20:], 9)
    ema21 = calc_ema(closes[-25:], 21)
    rsi = calc_rsi(closes, 14)
    atr = calc_atr(candles, 14)
    sl_dist = max(4.0, min(12.0, round(atr * ATR_SL_MULT, 2)))
    risk_dollars = VIRTUAL_BALANCE * RISK_PER_TRADE_PCT
    lot_oz = max(0.10, round(risk_dollars / sl_dist, 2))

    if trend_1h_cache["dir"] == "BULL" and ema9 > ema21 and 52 <= rsi <= 68:
        sl = round(px - sl_dist, 2)
        active_trade = {
            "side": "BUY", "entry": px, "sl": sl, "peak": px,
            "rem_oz": lot_oz, "be_locked": False, "partial_done": False, "trailing": False
        }
        send_tg(
            f"🚀 *GOLD BUY (LONG)* [1H: BULL | ADX: {trend_1h_cache['adx']:.1f}]\n"
            f"Size: `{lot_oz:.2f} oz` | Entry: `${px:.2f}`\n"
            f"ATR SL: `${sl:.2f}` (-${sl_dist:.2f}) | BE: +$4 | 50% TP: +$6.5"
        )
    elif trend_1h_cache["dir"] == "BEAR" and ema9 < ema21 and 32 <= rsi <= 48:
        sl = round(px + sl_dist, 2)
        active_trade = {
            "side": "SELL", "entry": px, "sl": sl, "peak": px,
            "rem_oz": lot_oz, "be_locked": False, "partial_done": False, "trailing": False
        }
        send_tg(
            f"🔻 *GOLD SELL (SHORT)* [1H: BEAR | ADX: {trend_1h_cache['adx']:.1f}]\n"
            f"Size: `{lot_oz:.2f} oz` | Entry: `${px:.2f}`\n"
            f"ATR SL: `${sl:.2f}` (+${sl_dist:.2f}) | BE: +$4 | 50% TP: +$6.5"
        )

if __name__ == "__main__":
    threading.Thread(target=start_http, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    threading.Thread(target=tg_listener, daemon=True).start()
    send_tg(
        f"✅ *XAU/USD Gold Pro Bot V1 Live!*\n"
        f"• Strategy: `1H` EMA50 + ADX (>22) & `15m` Momentum\n"
        f"• Filter: London/NY Session Only (12:30 PM - 11:30 PM IST)\n"
        f"• Protection: BE (+$4) | 50% Book (+$6.5) | Trail (+$8.5)\n"
        f"Balance: *${VIRTUAL_BALANCE:.2f}* | Commands: `/status` `/history` `/session`"
    )
    while True:
        try:
            scan_gold()
            print(f"Gold Scan @ {datetime.now(IST).strftime('%H:%M:%S IST')} | Px: ${latest_price:.2f} | Bal: ${VIRTUAL_BALANCE:.2f}")
        except Exception as e:
            print("Gold loop err:", e)
        time.sleep(60)
