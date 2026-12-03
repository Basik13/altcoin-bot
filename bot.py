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
    url = f"https://telegram.org{TG_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=10)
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
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))

def calc_atr(ohlcv, period=14):
    if len(ohlcv) < period + 1:
        return (ohlcv[-1][2] - ohlcv[-1][3]) if ohlcv else 0.0
    trs = []
    for i in range(1, len(ohlcv)):
        h, l, pc = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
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
                if sym and tvl > 0 and fdv > 0:
                    if sym not in tvl_map or tvl > tvl_map[sym]['tvl']:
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

# Проверка близости к часу списания фандинга (03:00, 11:00, 19:00 МСК)
near_funding = msk_hour in (2, 10, 18)

# 1. СОПРОВОЖДЕНИЕ ОТКРЫТЫХ ОРБИТ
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
    open_ts = pos.get('open_ts', now_ts - 3600)
    hours_open = (now_ts - open_ts) / 3600.0
    max_hold = 4.0 if tf_label == '15m' else 12.0

    # Защита от жёсткого отрицательного фандинга перед списанием (03:00 / 11:00 / 19:00 МСК)
    if near_funding:
        try:
            fr_info = exchange.fetch_funding_rate(sym)
            fr_val = float(fr_info.get('fundingRate') or 0)
            unr_check = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
            if fr_val < -0.0025 and unr_check > 0.15:
                state['balance'] += unr_check
                state['pnl_history'].append({'ts': now_ts, 'pnl': unr_check})
                if not pos.get('tp1_hit', False):
                    state['wins'] += 1
                log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "⚡ ФИКС ДО ФАНДИНГА (+)", unr_check, f"Защита прибыли до списания фандинга ({round(fr_val*100, 2)}%)")
                send_tg(
                    f"⚡ <b>ФИКС ДО ФАНДИНГА [{tf_label}]: {coin}/USDT</b>\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"💸 Ставка фандинга: <b>{round(fr_val*100, 2)}%</b> (списание в след. час)\n"
                    f"💰 Зафиксировано заранее: <b>+{round(unr_check, 2)} $</b>\n"
                    f"💎 Баланс: <b>{round(state['balance'], 2)} $</b>"
                )
                del state['positions'][sym]
                continue
        except Exception:
            pass

    if not pos.get('tp1_hit', False):
        if curr_price <= pos['tp1']:
            half_size = pos['size_usdt'] * 0.5
            profit = (pos['entry'] - curr_price) / pos['entry'] * half_size
            state['balance'] += profit
            state['wins'] += 1
            state['pnl_history'].append({'ts': now_ts, 'pnl': profit})
            pos['size_usdt'] = half_size
            pos['tp1_hit'] = True
            pos['stop'] = pos['entry']
            log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "🎯 ТЕЙК 1 (50%)", profit, "Достигнута первая цель ATR")
            send_tg(
                f"✨ <b>ТЕЙК-ПРОФИТ 1 [{tf_label}]: {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━\n"
                f"💰 Фиксация 50%: <b>+{round(profit, 2)} $</b>\n"
                f"🛡 Стоп переведен в безубыток: <code>{pos['stop']}</code>\n"
                f"🛸 <b>Слот на орбите освобождён!</b>\n"
                f"💎 Баланс: <b>{round(state['balance'], 2)} $</b>"
            )
            continue

    if pos.get('tp1_hit', False) and not pos.get('trail_active', False):
        mid_tp2 = pos['tp1'] - (pos['tp1'] - pos['tp2']) * 0.5
        if curr_price <= mid_tp2:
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
        send_tg(
            f"🪐 <b>ТЕЙК-ПРОФИТ 2 (ПОЛНЫЙ) [{tf_label}]: {coin}/USDT</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"💰 Фиксация остатка: <b>+{round(profit, 2)} $</b>\n"
            f"💎 Баланс: <b>{round(state['balance'], 2)} $</b>"
        )
        del state['positions'][sym]

    elif curr_price >= pos['stop']:
        loss = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        state['balance'] += loss
        state['pnl_history'].append({'ts': now_ts, 'pnl': loss})
        if pos.get('tp1_hit', False):
            log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "🛡 ТРЕЙЛИНГ-СТОП (+)", loss, "Закрытие по защитному трейлинг-стопу в безубыток/плюс")
            send_tg(
                f"🛡 <b>ЗАКРЫТИЕ ПО ЗАЩИТЕ [{tf_label}]: {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━\n"
                f"💵 Итог остатка: <b>{round(loss, 2)} $</b> (первая половина уже в плюсе!)\n"
                f"💎 Баланс: <b>{round(state['balance'], 2)} $</b>"
            )
        else:
            state['losses'] += 1
            state['cooldowns'][sym] = now_ts + 43200
            reason_stop = "резкий вертикальный памп" if (curr_price - pos['entry']) / pos['entry'] > 0.08 else "плавный откуп покупателей выше EMA"
            log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "🔴 СТОП-ЛОСС (-)", loss, reason_stop)
            send_tg(
                f"🌑 <b>СТОП-ЛОСС [{tf_label}]: {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━\n"
                f"💸 Убыток: <b>{round(loss, 2)} $</b>\n"
                f"📝 Причина: <i>{reason_stop}</i>\n"
                f"🕳 Монета ушла в чёрную дыру на 12 ч.\n"
                f"💎 Баланс: <b>{round(state['balance'], 2)} $</b>"
            )
        del state['positions'][sym]

    elif hours_open >= max_hold:
        unr = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        if unr > 0:
            state['balance'] += unr
            state['pnl_history'].append({'ts': now_ts, 'pnl': unr})
            if not pos.get('tp1_hit', False):
                state['wins'] += 1
            log_journal(coin, mode_tag, pos_score, pos_pump, pos_drop, "⏱ ФИКС ПО ТАЙМЕРУ (+)", unr, f"Закрытие плюсовой позиции по турбо-таймеру ({int(max_hold)}ч)")
            send_tg(
                f"⏱ <b>ТУРБО-ФИКСАЦИЯ [{tf_label}]: {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━\n"
                f"💰 Позиция в плюсе после {int(max_hold)}ч: <b>+{round(unr, 2)} $</b>\n"
                f"💎 Баланс: <b>{round(state['balance'], 2)} $</b>"
            )
            del state['positions'][sym]
# 2. СКАНЕР КОСМОСА v9.0 TEST (1H [EMA33, >=22.2%] + 15m [EMA21, >=9.9%], Фейдинг 25.5%-58.8%, Динамич. ставка 8.8%/11.1%)
defillama_data = fetch_defillama_tvl()
rockets_list = []
candidates_to_open = []
MAX_SLOTS = 7

for sym, t in tickers.items():
    if not sym.endswith('/USDT:USDT'):
        continue
    coin = sym.replace('/USDT:USDT', '')
    if coin in NON_CRYPTO_TICKERS or sym in state['positions'] or sym in state['cooldowns']:
        continue
    vol_usdt = float(t.get('quoteVolume') or 0)
    if not (1555555 <= vol_usdt <= 255555555):
        continue
    curr_price = float(t.get('last') or 0)
    if curr_price <= 0:
        continue

    try:
        ohlcv_1h = exchange.fetch_ohlcv(sym, timeframe='1h', limit=60)
        if len(ohlcv_1h) < 40:
            continue

        chosen_tf = None
        ohlcv_work = None
        pump_size = 0.0
        drop_pct = 0.0
        peak_high = 0.0

        # Контур 1: 1H (окно 22ч, порог пампа снижен до +22.2%, фейдинг расширен до 25.5%-58.8%)
        closed_1h = ohlcv_1h[:-1]
        recent_1h = closed_1h[-22:]
        min_1h = min(float(c[3]) for c in recent_1h)
        max_1h = max(float(c[2]) for c in recent_1h)
        if min_1h > 0 and max_1h > curr_price:
            p_1h = (max_1h - min_1h) / min_1h * 100
            d_1h = (max_1h - curr_price) / (max_1h - min_1h) * 100
            if p_1h >= 22.2 and d_1h <= 65.0:
                chosen_tf = '1h'
                ohlcv_work = ohlcv_1h
                pump_size = p_1h
                drop_pct = d_1h
                peak_high = max_1h

        # Контур 2: 15m (окно 6.5ч, порог пампа +9.9%, фейдинг расширен до 25.5%-58.8%)
        if not chosen_tf:
            ohlcv_15m = exchange.fetch_ohlcv(sym, timeframe='15m', limit=45)
            if len(ohlcv_15m) >= 32:
                closed_15m = ohlcv_15m[:-1]
                recent_15m = closed_15m[-26:]
                min_15m = min(float(c[3]) for c in recent_15m)
                max_15m = max(float(c[2]) for c in recent_15m)
                if min_15m > 0 and max_15m > curr_price:
                    p_15m = (max_15m - min_15m) / min_15m * 100
                    d_15m = (max_15m - curr_price) / (max_15m - min_15m) * 100
                    if p_15m >= 9.9 and d_15m <= 65.0:
                        chosen_tf = '15m'
                        ohlcv_work = ohlcv_15m
                        pump_size = p_15m
                        drop_pct = d_15m
                        peak_high = max_15m

        if not chosen_tf:
            continue

        closed_bars = ohlcv_work[:-1]
        closes = [float(c[4]) for c in closed_bars]
        volumes = [float(c[5]) for c in closed_bars]
        last_bar = closed_bars[-1]
        last_open, last_close, last_vol = float(last_bar[1]), float(last_bar[4]), float(last_bar[5])
        avg_vol = sum(volumes[-15:-1]) / 14 if len(volumes) >= 15 else (last_vol or 1.0)

        # Линия тренда: EMA 33 для 1H, EMA 21 для 15m
        ema_period = 33 if chosen_tf == '1h' else 21
        ema_line = calc_ema(closes, ema_period)
        rsi_val = calc_rsi(closes, 14)
        atr_val = calc_atr(closed_bars, 14)
        if atr_val <= 0:
            atr_val = curr_price * 0.03

        is_red_candle = last_close < last_open
        weak_green = (last_close >= last_open) and (last_vol < avg_vol * 1.44)
        below_ema = curr_price <= ema_line or last_close <= ema_line
        no_new_high = max(float(c[2]) for c in closed_bars[-3:]) < peak_high
        is_supernova = (chosen_tf == '1h' and pump_size >= 66.6)
        tf_icon = "⚡15m" if chosen_tf == '15m' else "🪐1H"

        if drop_pct < 25.5:
            rockets_list.append((pump_size, f"{tf_icon} <b>{coin}</b> (+{round(pump_size)}%) | откат {round(drop_pct)}% — 🌒 на вершине орбиты"))
            continue

        missing = []
        if not below_ema:
            missing.append(f"пробой EMA{ema_period}")
        if not (is_red_candle or weak_green):
            missing.append("красная свеча")
        if not (22.2 < rsi_val < 61.1):
            missing.append("баланс RSI")
        if not no_new_high:
            missing.append("откат от пика")

        if missing or drop_pct > 58.8:
            st = "🌖 сходит с орбиты" if drop_pct > 58.8 else f"🎯 <b>В ЗОНЕ ГРАВИТАЦИИ</b> (ждёт: {', '.join(missing)})"
            rockets_list.append((pump_size + 25, f"{tf_icon} <b>{coin}</b> (+{round(pump_size)}%) | откат {round(drop_pct)}% — {st}"))
            continue

        try:
            fr_data = exchange.fetch_funding_rate(sym)
            funding_rate = float(fr_data.get('fundingRate') or 0)
        except Exception:
            funding_rate = 0.0
        if funding_rate < -0.0055:
            rockets_list.append((pump_size, f"{tf_icon} <b>{coin}</b> — 🛑 <b>БАН ПО ФАНДИНГУ</b> ({round(funding_rate*100, 2)}%)"))
            continue

        spot_sym = f"{coin}/USDT"
        spot_vol = float(spot_tickers[spot_sym].get('quoteVolume') or 0) if spot_sym in spot_tickers else 0.0
        spot_price = float(spot_tickers[spot_sym].get('last') or 0) if spot_sym in spot_tickers else 0.0
        if spot_vol > vol_usdt * 0.66 and spot_price > curr_price * 1.003:
            rockets_list.append((pump_size, f"{tf_icon} <b>{coin}</b> — 🛑 <b>БАН: СПОТ-ПЫЛЕСОС</b> (скупают на споте)"))
            continue

        dna_bonus = 0
        dna_note = ""
        try:
            hist_1h = exchange.fetch_ohlcv(sym, timeframe='1h', limit=333)
            h_wins, h_losses = 0, 0
            i = 25
            while i < len(hist_1h) - 18:
                w_slice = hist_1h[i-24:i]
                w_min = min(float(x[3]) for x in w_slice)
                w_max = max(float(x[2]) for x in w_slice)
                c_p = float(hist_1h[i][4])
                if w_min > 0 and (w_max - w_min) / w_min >= 0.25 and (w_max - c_p) / (w_max - w_min) >= 0.28:
                    fut_low = min(float(x[3]) for x in hist_1h[i+1:i+16])
                    fut_high = max(float(x[2]) for x in hist_1h[i+1:i+16])
                    if fut_low <= c_p * 0.945:
                        h_wins += 1; i += 16; continue
                    elif fut_high >= c_p * 1.055:
                        h_losses += 1; i += 16; continue
                i += 1
            if h_wins + h_losses >= 2:
                if h_wins == 0 and h_losses >= 2:
                    rockets_list.append((pump_size, f"{tf_icon} <b>{coin}</b> — 🛑 <b>БАН ПО ДНК (14д: 0/{h_losses})</b>"))
                    continue
                elif h_wins > h_losses:
                    dna_bonus = min(15, (h_wins - h_losses) * 5)
                    dna_note = f"🧬 ДНК +{dna_bonus} ({h_wins}W/{h_losses}L)"
        except Exception:
            pass

        score = 30
        reasons = []
        if is_supernova:
            score += 20; reasons.append(f"☄️ Сверхновая +{round(pump_size)}%")
        elif chosen_tf == '15m' and pump_size >= 16.6:
            score += 15; reasons.append(f"⚡ Турбо-всплеск +{round(pump_size)}%")
        elif pump_size >= 33.3:
            score += 15; reasons.append(f"🚀 Импульс +{round(pump_size)}%")
        else:
            score += 8; reasons.append(f"📈 Взлёт +{round(pump_size)}%")

        if 33.3 <= drop_pct <= 48.8:
            score += 15; reasons.append("🎯 Идеальный перелом")
        else:
            score += 10; reasons.append("🌘 Ранний/глубокий фейдинг")

        if spot_vol == 0 or vol_usdt >= spot_vol * 11.1:
            score += 11; reasons.append("🕳 Вакуум без спота")

        is_bounce_kocha = False
        if len(closed_bars) >= 4:
            prev_low = min(float(closed_bars[-3][3]), float(closed_bars[-2][3]))
            bounce_pct = (last_open - prev_low) / prev_low * 100 if prev_low > 0 else 0
            if 2.2 <= bounce_pct <= 7.7 and is_red_candle and last_open <= ema_line * 1.015:
                is_bounce_kocha = True
                score += 10; reasons.append("🪃 Отскок-кочка")

        is_iceberg_wall = is_red_candle and (last_vol > avg_vol * 1.55)
        if is_iceberg_wall:
            score += 8; reasons.append("🧱 Стена продаж")

        if 15 <= msk_hour <= 23:
            score += 5; reasons.append("🇺🇸 Пик сессии")

        if coin in defillama_data and defillama_data[coin]['ratio'] > 8.0:
            score += 8; reasons.append("🔓 Давление разлоков")

        if dna_bonus > 0:
            score += dna_bonus; reasons.append(dna_note)

        score = min(100, score)
        min_req_score = 62 if (2 <= msk_hour <= 6) else 50
        if score < min_req_score:
            rockets_list.append((pump_size + 10, f"{tf_icon} <b>{coin}</b> ({score}/100) — мало баллов (нужно {min_req_score}+)"))
            continue

        candidates_to_open.append({
            'sym': sym, 'coin': coin, 'tf': chosen_tf, 'tf_icon': tf_icon,
            'score': score, 'curr_price': curr_price, 'atr_val': atr_val,
            'pump_size': pump_size, 'drop_pct': drop_pct, 'reasons': reasons,
            'is_supernova': is_supernova, 'is_bounce_kocha': is_bounce_kocha, 'is_iceberg_wall': is_iceberg_wall
        })
    except Exception:
        continue

candidates_to_open.sort(key=itemgetter('score'), reverse=True)

for cand in candidates_to_open:
    sym = cand['sym']
    coin = cand['coin']
    tf = cand['tf']
    score = cand['score']
    # Симуляция Maker-лимитного входа (+0.10% выше рынка)
    entry_price = round(cand['curr_price'] * 1.001, 6)
    atr_val = cand['atr_val']

    risky_slots = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
    if risky_slots >= MAX_SLOTS:
        weakest_sym = None
        weakest_score = 999
        for p_sym, p_data in state['positions'].items():
            if not p_data.get('tp1_hit', False):
                p_unr = (p_data['entry'] - float(tickers[p_sym]['last'])) / p_data['entry'] * p_data['size_usdt'] if p_sym in tickers else 0
                if p_unr <= 0 and p_data.get('score', 50) < weakest_score:
                    weakest_score = p_data.get('score', 50)
                    weakest_sym = p_sym
        if weakest_sym and score >= weakest_score + 15:
            w_pos = state['positions'][weakest_sym]
            w_curr = float(tickers[weakest_sym]['last'])
            w_pnl = (w_pos['entry'] - w_curr) / w_pos['entry'] * w_pos['size_usdt']
            state['balance'] += w_pnl
            state['pnl_history'].append({'ts': now_ts, 'pnl': w_pnl})
            w_coin = weakest_sym.replace('/USDT:USDT', '')
            log_journal(w_coin, w_pos.get('tf', '1h'), w_pos.get('score', 50), w_pos.get('pump_size', 0), w_pos.get('drop_pct', 0), "🔄 АУКЦИОН ОРБИТ", w_pnl, f"Замена на более мощный сигнал {coin} ({score}/100)")
            send_tg(f"🔄 <b>АУКЦИОН ОРБИТ:</b> закрыта слабая <b>{w_coin}</b> ({round(w_pnl, 2)}$) ради мощной <b>{coin}</b> ({score}/100)!")
            del state['positions'][weakest_sym]
        else:
            rockets_list.append((cand['pump_size'] + 40, f"{cand['tf_icon']} <b>{coin}</b> ({score}/100) — ждёт орбиту (7/7)"))
            continue

    if kill_switch_active or not btc_safe:
        block_why = "KILL-SWITCH 24ч" if kill_switch_active else f"ГРАВИ-ШТОРМ BTC +{round(btc_change_4h, 1)}%"
        rockets_list.append((cand['pump_size'] + 40, f"{cand['tf_icon']} <b>{coin}</b> ({score}/100) — 🛑 <b>БЛОК: {block_why}</b>"))
        continue

    if tf == '15m':
        stop_p = round(entry_price + 1.66 * atr_val, 6)
        tp1_p = round(entry_price - 1.33 * atr_val, 6)
        tp2_p = round(entry_price - 2.55 * atr_val, 6)
        mode_name = "⚡ 15m Турбо (EMA21)"
    elif cand['is_supernova']:
        stop_p = round(entry_price + 2.55 * atr_val, 6)
        tp1_p = round(entry_price - 2.66 * atr_val, 6)
        tp2_p = round(entry_price - 5.55 * atr_val, 6)
        mode_name = "☄️ 1H Сверхновая (EMA33)"
    else:
        stop_p = round(entry_price + 2.22 * atr_val, 6)
        tp1_p = round(entry_price - 2.11 * atr_val, 6)
        tp2_p = round(entry_price - 3.88 * atr_val, 6)
        mode_name = "🪐 1H Импульс (EMA33)"
    bet_pct = 0.111 if score >= 70 else 0.088
    size_usdt = round(state['balance'] * bet_pct, 2)
    elite_tag = "🔥 ЭЛИТ 11.1%" if score >= 70 else "⚙️ База 8.8%"

    state['positions'][sym] = {
        'tf': tf, 'entry': entry_price, 'size_usdt': size_usdt,
        'stop': stop_p, 'tp1': tp1_p, 'tp2': tp2_p, 'tp1_hit': False,
        'trail_active': False, 'score': score, 'supernova': cand['is_supernova'],
        'pump_size': cand['pump_size'], 'drop_pct': cand['drop_pct'], 'open_ts': now_ts
    }
    send_tg(
        f"🌠 <b>НОВАЯ ОРБИТА (ШОРТ): {coin}/USDT</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"🎛 Режим: <b>{mode_name}</b> • {elite_tag}\n"
        f"🧠 Рейтинг: <b>{score}/100 баллов</b>\n"
        f"📊 Причины: {', '.join(cand['reasons'])}\n"
        f"💵 Ставка: <b>{size_usdt} $</b> (плечо 3x)\n"
        f"📉 Maker-Вход: <code>{entry_price}</code>\n"
        f"🎯 Тейк 1 (50%): <code>{tp1_p}</code>\n"
        f"🪐 Тейк 2 (100%): <code>{tp2_p}</code>\n"
        f"🛑 Стоп-лосс: <code>{stop_p}</code>"
    )

active_info = []
for sym, pos in state['positions'].items():
    if sym in tickers:
        curr_price = float(tickers[sym]['last'])
        coin = sym.replace('/USDT:USDT', '')
        unrealized = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        pos['curr_price'] = curr_price
        pos['unrealized'] = round(unrealized, 2)
        sign = "+" if unrealized >= 0 else ""
        icon = "🛡" if pos.get('tp1_hit') else ("✨" if unrealized >= 0 else "🌑")
        tf_badge = f"[{pos.get('tf', '1h')}] "
        active_info.append(f"{icon} {tf_badge}<b>{coin}</b> ({round(pos['size_usdt'])}$): <code>{pos['entry']}</code> → <code>{curr_price}</code> (<b>{sign}{round(unrealized, 2)}$</b>)")

risky_final = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
rockets_list.sort(key=itemgetter(0), reverse=True)
state['rockets'] = [item[1] for item in rockets_list[:8]]

with open(STATE_FILE, 'w') as f:
    json.dump(state, f, indent=2)

top_rockets = "\n".join(map(itemgetter(1), rockets_list[:8])) if rockets_list else "🌑 <i>В секторе тихо, метеоров пока нет</i>"
pos_block = "\n".join(active_info) if active_info else "🌑 <i>Активных орбит пока нет</i>"
next_size = round(state['balance'] * 0.088, 2)
btc_sign = "+" if btc_change_4h >= 0 else ""
if kill_switch_active:
    shield_status = f"🚨 <b>KILL-SWITCH 24ч ({round(pnl_24h, 2)}$)</b>"
elif not btc_safe:
    shield_status = f"🛑 <b>ГРАВИ-ШТОРМ (BTC {btc_sign}{round(btc_change_4h, 2)}% за 4ч!)</b>"
else:
    shield_status = f"🌑 Космос чист ({btc_sign}{round(btc_change_4h, 2)}% за 4ч)"
msk_time = msk_dt_obj.strftime("%H:%M МСК")

send_tg(
    f"🌌 <b>ЗВЁЗДНОЕ ПАДЕНИЕ • STARFALL v9.0 TEST</b>\n"
    f"✦ <code>{msk_time}</code> • Предрелизный конвейер ✦\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"🛰 Грави-щит: {shield_status}\n"
    f"💎 Капитал: <b>{round(state['balance'], 2)} $</b> (✨ {state['wins']} / 🌑 {state['losses']})\n"
    f"⚙️ Ставки: <b>8.8% / 11.1%</b> (база {next_size} $ • 7 орбит)\n\n"
    f"🛸 <b>Активные орбиты (риск {risky_final}/7 | всего {len(state['positions'])}):</b>\n{pos_block}\n\n"
    f"☄️ <b>Метеоры на радаре (1H EMA33 + 15m EMA21):</b>\n{top_rockets}\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"✦ <i>STARFALL v9.0 TEST • Maker + Фандинг + Динамич. ставка</i> ✦"
)
