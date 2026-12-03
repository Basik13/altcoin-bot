import os, time, json, csv, requests, ccxt
from datetime import datetime, timezone, timedelta
from operator import itemgetter

TG_TOKEN = os.environ.get('TG_TOKEN')
TG_CHAT_ID = os.environ.get('TG_CHAT_ID')
STATE_FILE = 'portfolio.json'
JOURNAL_FILE = 'journal.csv'

NON_CRYPTO_TICKERS = {
    'XAU', 'XAG', 'PAXG', 'XAUT', 'TSLA', 'AAPL', 'NVDA', 'AMZN', 'GOOGL', 'META', 'MSFT',
    'COIN', 'MSTR', 'HOOD', 'PLTR', 'AMD', 'INTC', 'NFLX', 'BABA', 'UBER', 'CRCL', 'GME',
    'AMC', 'SPY', 'QQQ', 'IWM', 'DIA', 'EUR', 'GBP', 'JPY', 'CHF', 'AUD', 'CAD', 'NZD',
    'CNH', 'TRY', 'MXN', 'ZAR', 'USOIL', 'UKOIL', 'NGAS', 'COPPER', 'NATGAS', 'SPX', 'NDX'
}

def send_tg(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        requests.post(f"https://telegram.org{TG_TOKEN}/sendMessage", json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=10)
    except Exception:
        pass

def get_msk_now():
    return datetime.now(timezone.utc) + timedelta(hours=3)

def log_journal(coin, mode, score, pump, drop, outcome, pnl, reason):
    file_exists = os.path.exists(JOURNAL_FILE)
    msk_time = get_msk_now().strftime("%d.%m.%Y %H:%M")
    try:
        with open(JOURNAL_FILE, 'a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f, delimiter=';')
            if not file_exists:
                writer.writerow(['Дата (МСК)', 'Монета', 'Режим', 'Баллы', 'Памп %', 'Откат %', 'Исход', 'Итог $', 'Причина'])
            writer.writerow([msk_time, coin, mode, f"{score}/100", f"+{round(pump, 1)}%", f"{round(drop, 1)}%", outcome, round(pnl, 2), reason])
    except Exception:
        pass

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, 'r') as f:
            data = json.load(f)
            data.setdefault('balance', 1000.0)
            data.setdefault('positions', {})
            data.setdefault('wins', 0)
            data.setdefault('losses', 0)
            data.setdefault('cooldowns', {})
            data.setdefault('pnl_history', [])
            return data
    return {'balance': 1000.0, 'positions': {}, 'wins': 0, 'losses': 0, 'cooldowns': {}, 'pnl_history': []}

def calc_ema(prices, period):
    if len(prices) < period:
        return prices[-1]
    k = 2 / (period + 1)
    ema = sum(prices[:period]) / period
    for p in prices[period:]:
        ema = p * k + ema * (1 - k)
    return ema

def calc_rsi(prices, period=14):
    if len(prices) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))

def calc_atr(ohlcv, period=14):
    if len(ohlcv) < period + 1:
        return (ohlcv[-1][2] - ohlcv[-1][3]) if ohlcv else 0.0
    trs = [max(ohlcv[i][2] - ohlcv[i][3], abs(ohlcv[i][2] - ohlcv[i - 1][4]), abs(ohlcv[i][3] - ohlcv[i - 1][4])) for i in range(1, len(ohlcv))]
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr

def fetch_defillama_tvl():
    tvl_map = {}
    try:
        r = requests.get("https://llama.fi", timeout=8)
        if r.status_code == 200:
            for item in r.json():
                sym = (item.get('symbol') or '').upper().strip()
                tvl = float(item.get('tvl') or 0)
                fdv = float(item.get('fdv') or item.get('mcap') or 0)
                if sym and tvl > 0 and fdv > 0 and (sym not in tvl_map or tvl > tvl_map[sym]['tvl']):
                    tvl_map[sym] = {'tvl': tvl, 'fdv': fdv, 'ratio': fdv / tvl}
    except Exception:
        pass
    return tvl_map

state = load_state()
exchange = ccxt.okx({'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
spot_exchange = ccxt.okx({'enableRateLimit': True, 'options': {'defaultType': 'spot'}})
now_ts = time.time()
msk_dt_obj = get_msk_now()
msk_hour = msk_dt_obj.hour
state['cooldowns'] = {k: v for k, v in state['cooldowns'].items() if v > now_ts}
state['pnl_history'] = [x for x in state.get('pnl_history', []) if x.get('ts', 0) > now_ts - 86400]
pnl_24h = sum(x.get('pnl', 0) for x in state['pnl_history'])
kill_switch_active = pnl_24h <= -(state['balance'] * 0.0444)

try:
    tickers = exchange.fetch_tickers()
except Exception as e:
    send_tg(f"⚠️ Ошибка связи с биржей: {e}")
    exit(0)

try:
    spot_tickers = spot_exchange.fetch_tickers()
except Exception:
    spot_tickers = {}

btc_change_4h = 0.0
btc_safe = True
try:
    btc_ohlcv = exchange.fetch_ohlcv('BTC/USDT:USDT', timeframe='1h', limit=6)
    if len(btc_ohlcv) >= 5:
        btc_4h_ago = float(btc_ohlcv[-5][4])
        btc_now = float(btc_ohlcv[-1][4])
        btc_change_4h = (btc_now - btc_4h_ago) / btc_4h_ago * 100
        if btc_change_4h >= 1.33:
            btc_safe = False
except Exception:
    pass

near_funding = msk_hour in (2, 10, 18)

for sym in list(state['positions'].keys()):
    pos = state['positions'][sym]
    if sym not in tickers:
        continue
    curr_price = float(tickers[sym]['last'])
    coin = sym.replace('/USDT:USDT', '')
    tf_label = pos.get('tf', '1h')
    mode_tag = "15m Турбо" if tf_label == '15m' else ("1H Сверхновая" if pos.get('supernova') else "1H Импульс")
    pos_score = pos.get('score', 55)
    pos_pump = pos.get('pump_size', 35.0)
    pos_drop = pos.get('drop_pct', 35.0)
    hours_open = (now_ts - pos.get('open_ts', now_ts - 3600)) / 3600.0
    max_hold = 4.0 if tf_label == '15m' else 12.0

    if near_funding:
        try:
            fr_val = float(exchange.fetch_funding_rate(sym).get('fundingRate') or 0)
            unr_check = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
            if fr_val < -0.0025 and unr_check > 0.15:
                state['balance'] += unr_check
                state['pnl_history'].append({'ts': now_ts, 'pnl': unr_check})
                if not pos.get('tp1_hit', False):
                    state['wins'] += 1
                log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "⚡ ФИКС ДО ФАНДИНГА (+)", unr_check, f"Защита до списания фандинга ({round(fr_val*100, 2)}%)")
                send_tg(f"⚡ <b>ФИКС ДО ФАНДИНГА [{tf_label}]: {coin}/USDT</b>\n💸 Фандинг: <b>{round(fr_val*100, 2)}%</b>\n💰 Зафиксировано: <b>+{round(unr_check, 2)} $</b>\n💎 Баланс: <b>{round(state['balance'], 2)} $</b>")
                del state['positions'][sym]
                continue
        except Exception:
            pass

    if not pos.get('tp1_hit', False) and curr_price <= pos['tp1']:
        half_size = pos['size_usdt'] * 0.5
        profit = (pos['entry'] - curr_price) / pos['entry'] * half_size
        state['balance'] += profit
        state['wins'] += 1
        state['pnl_history'].append({'ts': now_ts, 'pnl': profit})
        pos['size_usdt'] = half_size
        pos['tp1_hit'] = True
        pos['stop'] = pos['entry']
        log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "🎯 ТЕЙК 1 (50%)", profit, "Достигнута первая цель ATR")
        send_tg(f"✨ <b>ТЕЙК-ПРОФИТ 1 [{tf_label}]: {coin}/USDT</b>\n💰 Фиксация 50%: <b>+{round(profit, 2)} $</b>\n🛡 Стоп в безубыток: <code>{pos['stop']}</code>\n🛸 <b>Слот освобождён!</b>\n💎 Баланс: <b>{round(state['balance'], 2)} $</b>")
        continue

    if pos.get('tp1_hit', False) and not pos.get('trail_active', False):
        if curr_price <= pos['tp1'] - (pos['tp1'] - pos['tp2']) * 0.5:
            pos['stop'] = pos['tp1']
            pos['trail_active'] = True
            send_tg(f"🛰 <b>ОРБИТАЛЬНЫЙ ТРЕЙЛИНГ [{tf_label}]: {coin}/USDT</b>\nСтоп подтянут на Тейк 1: <code>{pos['stop']}</code>")

    if curr_price <= pos['tp2']:
        profit = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        state['balance'] += profit
        state['pnl_history'].append({'ts': now_ts, 'pnl': profit})
        if not pos.get('tp1_hit', False):
            state['wins'] += 1
        log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "💰 ТЕЙК 2 (ПОЛНЫЙ)", profit, "Полное звёздное падение до второй цели ATR")
        send_tg(f"🪐 <b>ТЕЙК-ПРОФИТ 2 (ПОЛНЫЙ) [{tf_label}]: {coin}/USDT</b>\n💰 Остаток: <b>+{round(profit, 2)} $</b>\n💎 Баланс: <b>{round(state['balance'], 2)} $</b>")
        del state['positions'][sym]
    elif curr_price >= pos['stop']:
        loss = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        state['balance'] += loss
        state['pnl_history'].append({'ts': now_ts, 'pnl': loss})
        if pos.get('tp1_hit', False):
            log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "🛡 ТРЕЙЛИНГ-СТОП (+)", loss, "Закрытие по защитному трейлинг-стопу в безубыток/плюс")
            send_tg(f"🛡 <b>ЗАКРЫТИЕ ПО ЗАЩИТЕ [{tf_label}]: {coin}/USDT</b>\n💵 Итог остатка: <b>{round(loss, 2)} $</b>\n💎 Баланс: <b>{round(state['balance'], 2)} $</b>")
        else:
            state['losses'] += 1
            state['cooldowns'][sym] = now_ts + 43200
            reason_stop = "резкий вертикальный памп" if (curr_price - pos['entry']) / pos['entry'] > 0.08 else "плавный откуп покупателей выше EMA"
            log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "🔴 СТОП-ЛОСС (-)", loss, reason_stop)
            send_tg(f"🌑 <b>СТОП-ЛОСС [{tf_label}]: {coin}/USDT</b>\n💸 Убыток: <b>{round(loss, 2)} $</b>\n📝 Причина: <i>{reason_stop}</i>\n💎 Баланс: <b>{round(state['balance'], 2)} $</b>")
        del state['positions'][sym]
    elif hours_open >= max_hold:
        unr = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        if unr > 0:
            state['balance'] += unr
{curr_price} ({sign}{round(unrealized, 2)}$)")
risky_final = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
rockets_list.sort(key=itemgetter(0), reverse=True)
state['rockets'] = [item[1] for item in rockets_list[:8]]
with open(STATE_FILE, 'w') as f:
json.dump(state, f, indent=2)
top_rockets = "\n".join(map(itemgetter(1), rockets_list[:8])) if rockets_list else "🌑 В секторе тихо, метеоров пока нет"
pos_block = "\n".join(active_info) if active_info else "🌑 Активных орбит пока нет"
next_size = round(state['balance'] * 0.088, 2)
btc_sign = "+" if btc_change_4h >= 0 else ""
shield_status = f"🚨 KILL-SWITCH 24ч ({round(pnl_24h, 2)}$)" if kill_switch_active else (f"🛑 ГРАВИ-ШТОРМ (BTC {btc_sign}{round(btc_change_4h, 2)}% за 4ч!)" if not btc_safe else f"🌑 Космос чист ({btc_sign}{round(btc_change_4h, 2)}% за 4ч)")
msk_time = msk_dt_obj.strftime("%H:%M МСК")
send_tg(
f"🌌 ЗВЁЗДНОЕ ПАДЕНИЕ • STARFALL v9.0 TEST\n"
f"✦ {msk_time} • Предрелизный конвейер ✦\n"
f"━━━━━━━━━━━━━━━━━━\n"
f"🛰 Грави-щит: {shield_status}\n"
f"💎 Капитал: {round(state['balance'], 2)} $ (✨ {state['wins']} / 🌑 {state['losses']})\n"
f"⚙️ Ставки: 8.8% / 11.1% (база {next_size} $ • 7 орбит)\n\n"
f"🛸 Активные орбиты (риск {risky_final}/7 | всего {len(state['positions'])}):\n{pos_block}\n\n"
f"☄️ Метеоры на радаре (1H EMA33 + 15m EMA21):\n{top_rockets}\n"
f"━━━━━━━━━━━━━━━━━━\n"
f"✦ STARFALL v9.0 TEST • Maker + Фандинг + Динамич. ставка ✦"
)