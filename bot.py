import os
import json
import csv
import time
from datetime import datetime, timezone, timedelta
from operator import itemgetter
import ccxt
import pandas as pd
import requests

TG_TOKEN = os.environ.get('TG_TOKEN', '').strip()
TG_CHAT_ID = os.environ.get('TG_CHAT_ID', '').strip()
STATE_FILE = 'portfolio.json'
JOURNAL_FILE = 'journal.csv'

NON_CRYPTO_TICKERS = {
    'NVDL', 'NVDA', 'TSLA', 'AAPL', 'MSFT', 'AMZN', 'GOOGL', 'GOOG', 'META',
    'COIN', 'MSTR', 'HOOD', 'AMD', 'INTC', 'NFLX', 'QQQ', 'SPY', 'TQQQ', 'SQQQ',
    'XAU', 'XAG', 'WTI', 'BRENT', 'EUR', 'GBP', 'JPY', 'CRCL', 'GME', 'AMC', 'NBIS'
}

def send_tg(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    s = chr(47)
    base = "https:" + s + s + "api.telegram.org" + s + "bot" + TG_TOKEN + s + "sendMessage"
    requests.post(base, json={'chat_id': TG_CHAT_ID, 'text': text, 'parse_mode': 'HTML'}, timeout=10)

def log_journal(msk_dt, coin, pos, outcome, pnl, reason):
    file_exists = os.path.exists(JOURNAL_FILE)
    with open(JOURNAL_FILE, 'a', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f, delimiter=';')
        if not file_exists:
            writer.writerow(['Дата (МСК)', 'Монета', 'Контур / Профиль', 'Рейтинг', 'Памп %', 'Откат %', 'Исход', 'Итог ($)', 'Причина / Аналитика'])
        writer.writerow([
            msk_dt,
            coin,
            pos.get('mode', '1H Стандарт'),
            f"{pos.get('score', '-')}/100",
            f"+{round(pos.get('pump_size', 0), 1)}%",
            f"{round(pos.get('drop_pct', 0))}%",
            outcome,
            round(pnl, 2),
            reason
        ])

def analyze_stop_reason(exchange, sym, pos, curr_price, btc_change_4h):
    reasons = []
    if btc_change_4h >= 1.33:
        reasons.append(f"BTC потянул рынок вверх (+{round(btc_change_4h, 2)}% за 4ч)")
    try:
        bars = exchange.fetch_ohlcv(sym, timeframe='1h', limit=25)
        if len(bars) >= 20:
            df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            last_bar = df.iloc[-1]
            prev_bar = df.iloc[-2]
            avg_vol = df['volume'].iloc[-20:-1].mean()
            if float(last_bar['volume']) > avg_vol * 2.11 or float(prev_bar['volume']) > avg_vol * 2.11:
                reasons.append("резкий всплеск объёма покупок (шорт-сквиз)")
            if float(last_bar['high']) >= pos['stop'] and float(last_bar['close']) < pos['stop']:
                reasons.append("вынос длинной верхней шпилькой (фитилём)")
    except Exception:
        pass
    if not reasons:
        reasons.append("плавный откуп покупателей выше EMA")
    return "; ".join(reasons)

def check_token_unlock(coin_name):
    try:
        s = chr(47)
        url = "https:" + s + s + "api.llama.fi" + s + "protocols"
        resp = requests.get(url, timeout=3)
        if resp.status_code == 200:
            for item in resp.json():
                if str(item.get('symbol', '')).upper() == coin_name.upper():
                    mcap = float(item.get('mcap') or 0)
                    tvl = float(item.get('tvl') or 0)
                    if mcap > 0 and tvl > 0 and (mcap / tvl) > 8.0:
                        return 8, "🔓 Разлок/FDV"
        return 0, ""
    except Exception:
        return 0, ""
def check_14d_dna(exchange, symbol):
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe='1h', limit=333)
        if len(bars) < 120:
            return True, 0, "🌑 новая орбита"
        df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        tr = pd.concat([
            df['high'] - df['low'],
            (df['high'] - df['close'].shift()).abs(),
            (df['low'] - df['close'].shift()).abs()
        ], axis=1).max(axis=1)
        df['atr'] = tr.rolling(window=14).mean()
        
        wins, losses = 0, 0
        i = 25
        while i < len(df) - 24:
            low_p = float(df['low'].iloc[i-24:i].min())
            high_p = float(df['high'].iloc[i-12:i+1].max())
            if low_p > 0 and ((high_p - low_p) / low_p) * 100 >= 28.8:
                entry_p = float(df['close'].iloc[i+2])
                atr_v = float(df['atr'].iloc[i+2])
                if atr_v > 0:
                    stop_lvl = entry_p + atr_v * 2.55
                    tp_lvl = entry_p - atr_v * 2.88
                    future = df.iloc[i+3:i+22]
                    for _, row in future.iterrows():
                        if float(row['high']) >= stop_lvl:
                            losses += 1
                            break
                        if float(row['low']) <= tp_lvl:
                            wins += 1
                            break
                i += 18
            else:
                i += 4
        if losses >= 2 and wins == 0:
            return False, -33, f"🕳 чёрная дыра 14д ({wins}W/{losses}L)"
        if wins > losses:
            return True, min(15, (wins - losses) * 5), f"🧬 чистая ДНК 14д ({wins}W/{losses}L)"
        return True, 0, f"🌗 нейтральная ДНК ({wins}W/{losses}L)"
    except Exception:
        return True, 0, "🌑 нет истории 14д"

def check_spot_futures_xray(tickers, symbol, fut_vol_usdt, fut_price):
    spot_sym = symbol.replace(':USDT', '')
    if spot_sym not in tickers or not tickers[spot_sym].get('last'):
        return True, 11, "🌑 ВАКУУМ (только фьюч)"
    spot_d = tickers[spot_sym]
    spot_price = float(spot_d['last'])
    spot_vol_usdt = float(spot_d.get('baseVolume') or 0) * spot_price
    
    if spot_vol_usdt > fut_vol_usdt * 0.66 and spot_price > fut_price * 1.003:
        return False, -33, "⛔️ СПОТ-ГИГАНТ (скуп на споте)"
    if spot_vol_usdt == 0 or (fut_vol_usdt / spot_vol_usdt) >= 11.1:
        return True, 11, "🌑 ВАКУУМ (пузырь без спота)"
    return True, 0, "🪐 Баланс Спот/Фьюч"

if os.path.exists(STATE_FILE):
    with open(STATE_FILE, 'r') as f:
        state = json.load(f)
else:
    state = {'balance': 1000.0, 'positions': {}, 'wins': 0, 'losses': 0, 'cooldowns': {}, 'pnl_log': []}

if 'cooldowns' not in state:
    state['cooldowns'] = {}
if 'pnl_log' not in state:
    state['pnl_log'] = []

now_ts = time.time()
msk_dt_obj = datetime.now(timezone(timedelta(hours=3)))
msk_now_str = msk_dt_obj.strftime("%d.%m.%Y %H:%M")
msk_hour = msk_dt_obj.hour

state['cooldowns'] = {sym: ts for sym, ts in state['cooldowns'].items() if now_ts - ts < 43200}
state['pnl_log'] = [item for item in state['pnl_log'] if now_ts - item['ts'] < 86400]

exchange = ccxt.okx({'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
tickers = exchange.fetch_tickers()
btc_safe = True
btc_change_4h = 0.0
try:
    btc_bars = exchange.fetch_ohlcv('BTC/USDT:USDT', timeframe='1h', limit=6)
    if len(btc_bars) >= 5:
        btc_open_4h = float(itemgetter(4)(btc_bars[-5]))
        btc_now = float(itemgetter(4)(btc_bars[-1]))
        btc_change_4h = ((btc_now - btc_open_4h) / btc_open_4h) * 100
        if btc_change_4h >= 1.33:
            btc_safe = False
except Exception:
    pass

closed_now = []
for sym, pos in state['positions'].items():
    if sym not in tickers:
        continue
    curr_price = float(tickers[sym]['last'])
    coin = sym.replace('/USDT:USDT', '')
    
    if curr_price >= pos['stop']:
        pnl = (pos['entry'] - pos['stop']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['pnl_log'].append({'ts': now_ts, 'pnl': pnl})
        if pnl >= 0:
            state['wins'] += 1
            cause_txt = "Закрытие по защитному трейлинг-стопу в безубыток/плюс"
            log_journal(msk_now_str, coin, pos, "🛡 ТРЕЙЛИНГ-СТОП (+)", pnl, cause_txt)
            extra_info = "\n🛡 Закрыто по орбитальному трейлинг-стопу в плюс!"
        else:
            state['losses'] += 1
            state['cooldowns'][sym] = now_ts
            cause_txt = analyze_stop_reason(exchange, sym, pos, curr_price, btc_change_4h)
            log_journal(msk_now_str, coin, pos, "🛑 СТОП-ЛОСС (-)", pnl, cause_txt)
            extra_info = f"\n🔭 <b>Причина:</b> {cause_txt}\n🕳 Объект в чёрной дыре карантина на 12ч."
        closed_now.append(sym)
        send_tg(f"🌑 <b>СХОД С ОРБИТЫ (СТОП): {coin}</b>\n✦ ━━━━━━━━━━━━━━ ✦\nЦена: <code>{curr_price}</code>\nИтог: <b>{round(pnl, 2)} $</b>{extra_info}\n🌌 Капитал: <b>{round(state['balance'], 2)} $</b>")
        continue

    if not pos['tp1_hit'] and curr_price <= pos['tp1']:
        half_size = pos['size_usdt'] * 0.5
        pnl = (pos['entry'] - pos['tp1']) / pos['entry'] * half_size
        state['balance'] += pnl
        state['pnl_log'].append({'ts': now_ts, 'pnl': pnl})
        pos['size_usdt'] -= half_size
        pos['tp1_hit'] = True
        pos['stop'] = pos['entry']
        log_journal(msk_now_str, coin, pos, "🎯 ТЕЙК 1 (50%)", pnl, "Достигнута первая цель ATR; остаток переведён в безубыток")
        send_tg(f"✨ <b>ОРБИТА 1 ВЗЯТА (50%): {coin}</b>\n✦ ━━━━━━━━━━━━━━ ✦\nПрибыль: <b>+{round(pnl, 2)} $</b>\n🛡 Щит в безубыток (слот освобождён)!\n🌌 Капитал: <b>{round(state['balance'], 2)} $</b>")

    if pos['tp1_hit'] and curr_price <= (pos['tp1'] + pos['tp2']) * 0.5 and pos['stop'] > pos['tp1']:
        pos['stop'] = pos['tp1']
        send_tg(f"🛰 <b>ОРБИТАЛЬНЫЙ ТРЕЙЛИНГ: {coin}</b>\nЩит подтянут на Тейк 1 (<code>{pos['tp1']}</code>)!")

    if curr_price <= pos['tp2']:
        pnl = (pos['entry'] - pos['tp2']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['pnl_log'].append({'ts': now_ts, 'pnl': pnl})
        state['wins'] += 1
        closed_now.append(sym)
        log_journal(msk_now_str, coin, pos, "💰 ТЕЙК 2 (ПОЛНЫЙ)", pnl, "Полное звёздное падение до второй цели ATR")
        send_tg(f"🪐 <b>ПОЛНОЕ ЗВЁЗДНОЕ ПАДЕНИЕ: {coin}</b>\n✦ ━━━━━━━━━━━━━━ ✦\nПрибыль: <b>+{round(pnl, 2)} $</b>\n🌌 Капитал: <b>{round(state['balance'], 2)} $</b>")
        continue

    opened_at = pos.get('opened_at', 0)
    max_hold = 14400 if pos.get('tf') == '15m' else 43200
    if (now_ts - opened_at) >= max_hold and curr_price < pos['entry']:
        pnl = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['pnl_log'].append({'ts': now_ts, 'pnl': pnl})
        state['wins'] += 1
        closed_now.append(sym)
        log_journal(msk_now_str, coin, pos, "⏱ ФИКС ПО ТАЙМЕРУ (+)", pnl, "Закрытие плюсовой позиции по турбо-таймеру")
        send_tg(f"⏱ <b>ТУРБО-ФИКСАЦИЯ ПО ТАЙМЕРУ: {coin}</b>\n✦ ━━━━━━━━━━━━━━ ✦\nПрибыль: <b>+{round(pnl, 2)} $</b>\n🌌 Капитал: <b>{round(state['balance'], 2)} $</b>")
        continue

for sym in closed_now:
    del state['positions'][sym]

pnl_24h = sum(item['pnl'] for item in state['pnl_log'])
kill_switch_active = pnl_24h <= -(state['balance'] * 0.0444)

MAX_SLOTS = 7
risky_slots_used = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
hot_coins = []
for s, d in tickers.items():
    if s.endswith('/USDT:USDT') and d.get('baseVolume') and d.get('last'):
        base_coin = s.replace('/USDT:USDT', '')
        if base_coin in NON_CRYPTO_TICKERS:
            continue
        vol_usdt = float(d['baseVolume']) * float(d['last'])
        if 1555555 <= vol_usdt <= 255555555:
            hot_coins.append((s, vol_usdt))

rockets_list = []
candidates = []

def scan_timeframe(symbol, vol_usdt, tf, limit_bars, low_slice, high_slice, min_pump):
    bars = exchange.fetch_ohlcv(symbol, timeframe=tf, limit=limit_bars)
    if len(bars) < limit_bars - 5:
        return None
    df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
    low_idx = df['low'].iloc[-low_slice:-2].idxmin()
    high_idx = df['high'].iloc[-high_slice:-2].idxmax()
    if high_idx <= low_idx:
        return None
    base_low = float(df['low'].loc[low_idx])
    peak_high = float(df['high'].loc[high_idx])
    pump_size = ((peak_high - base_low) / base_low) * 100
    if pump_size < min_pump:
        return None
    curr_p = float(df.iloc[-2]['close'])
    drop_pct = ((peak_high - curr_p) / (peak_high - base_low)) * 100
    if drop_pct > 58.8 or drop_pct < 0:
        return None
    ema_span = 21 if tf == '15m' else 50
    df['ema_line'] = df['close'].ewm(span=ema_span, adjust=False).mean()
    df['avg_vol'] = df['volume'].rolling(window=20).mean()
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    df['rsi'] = 100 - (100 / (1 + (gain / loss)))
    tr = pd.concat([df['high'] - df['low'], (df['high'] - df['close'].shift()).abs(), (df['low'] - df['close'].shift()).abs()], axis=1).max(axis=1)
    df['atr'] = tr.rolling(window=14).mean()
    prev, curr = df.iloc[-3], df.iloc[-2]
    in_drop_zone = 33.3 <= drop_pct <= 58.8
    fresh_ema_cross = (prev['close'] >= prev['ema_line']) and (curr['close'] < curr['ema_line'])
    is_red_candle = curr['close'] < curr['open']
    under_ema_red = (curr['close'] < curr['ema_line']) and is_red_candle
    ema_trigger = (fresh_ema_cross and is_red_candle) or under_ema_red
    rsi_ok = 22.2 < curr['rsi'] < 61.1
    vol_ok = is_red_candle or (curr['volume'] < (curr['avg_vol'] * 1.44))
    no_new_high = float(df['high'].iloc[-4:-1].max()) < peak_high
    
    recent_low = float(df['low'].iloc[-6:-2].min())
    bounce_pct = ((float(curr['high']) - recent_low) / recent_low) * 100 if recent_low > 0 else 0
    is_bounce_kocha = (2.2 <= bounce_pct <= 7.7) and (curr['high'] <= curr['ema_line'] * 1.01) and is_red_candle
    is_iceberg_wall = is_red_candle and (float(curr['volume']) > float(curr['avg_vol']) * 1.55)

    mid_drop = peak_high - (peak_high - base_low) * 0.333
    dist_to_entry = ((curr_p - mid_drop) / curr_p) * 100
    return {
        'tf': tf, 'ema_span': ema_span, 'pump_size': pump_size, 'drop_pct': drop_pct, 'curr_p': curr_p,
        'atr': float(df['atr'].iloc[-2]), 'in_drop_zone': in_drop_zone,
        'ema_trigger': ema_trigger, 'fresh_ema_cross': fresh_ema_cross,
        'above_ema': curr['close'] >= curr['ema_line'], 'rsi_ok': rsi_ok,
        'vol_ok': vol_ok, 'no_new_high': no_new_high, 'dist_to_entry': dist_to_entry,
        'open': float(curr['open']), 'close': float(curr['close']),
        'is_bounce_kocha': is_bounce_kocha, 'is_iceberg_wall': is_iceberg_wall
    }

for symbol, vol_usdt in hot_coins:
    try:
        coin_name = symbol.replace('/USDT:USDT', '')
        in_cooldown = symbol in state['cooldowns']
        res = scan_timeframe(symbol, vol_usdt, '1h', 80, 24, 20, 33.3)
        if not res and vol_usdt >= 1555555:
            res = scan_timeframe(symbol, vol_usdt, '15m', 80, 28, 24, 9.9)
        if not res:
            continue
        tf_tag = "⚡️15m" if res['tf'] == '15m' else "☄️1H"
        if symbol not in state['positions']:
            if in_cooldown:
                badge = "🕳 <b>ЧЁРНАЯ ДЫРА 12ч</b>"
            elif res['in_drop_zone']:
                reasons = []
                if res['above_ema']: reasons.append(f"пробой EMA{res['ema_span']}")
                elif not res['ema_trigger']: reasons.append("красную свечу")
                if not res['rsi_ok']: reasons.append("баланс RSI")
                if not res['vol_ok']: reasons.append("спад объёма")
                if not res['no_new_high']: reasons.append("откат от пика")
                if not btc_safe: reasons.append("остывание BTC")
                if kill_switch_active: reasons.append("Kill-Switch 24ч")
                if risky_slots_used >= MAX_SLOTS: reasons.append("свободный слот")
                badge = f"🎯 <b>В ЗОНЕ ГРАВИТАЦИИ</b> (ждёт: {', '.join(reasons)})" if reasons else "🌠 <b>ГОТОВ К ПАДЕНИЮ!</b>"
            elif 22.2 <= res['drop_pct'] < 33.3:
                badge = f"🌒 сходит с орбиты (-{round(res['dist_to_entry'], 1)}%)"
            else:
                badge = f"🪐 на вершине орбиты (-{round(res['dist_to_entry'], 1)}%)"
            rockets_list.append((res['drop_pct'], f"{tf_tag} <b>{coin_name}</b> (+{round(res['pump_size'])}%) | откат {round(res['drop_pct'])}% — {badge}"))
        if not btc_safe or kill_switch_active or symbol in state['positions'] or in_cooldown:
            continue
        if res['in_drop_zone'] and res['ema_trigger'] and res['rsi_ok'] and res['vol_ok'] and res['no_new_high']:
            norm_pump = res['pump_size'] * (2.5 if res['tf'] == '15m' else 1.0)
            score_pump = min(30.0, (norm_pump / 90.0) * 30.0)
            score_drop = max(0.0, 20.0 - abs(45.5 - res['drop_pct']) * 1.1)
            score_ema = 12.0 if res['fresh_ema_cross'] else 6.0
            body_pct = abs(res['open'] - res['close']) / res['open'] * 100
            score_candle = min(8.0, body_pct * 3.5)
            bonus_kocha = 10.0 if res['is_bounce_kocha'] else 0.0
            bonus_wall = 8.0 if res['is_iceberg_wall'] else 0.0
            bonus_time = 5.0 if 15 <= msk_hour <= 23 else 0.0
            base_score = round(score_pump + score_drop + score_ema + score_candle + bonus_kocha + bonus_wall + bonus_time)
            candidates.append({
                'score': base_score, 'symbol': symbol, 'coin_name': coin_name,
                'tf': res['tf'], 'pump_size': res['pump_size'], 'drop_pct': res['drop_pct'],
                'price': res['close'], 'atr': res['atr'], 'vol_usdt': vol_usdt,
                'kocha': res['is_bounce_kocha'], 'wall': res['is_iceberg_wall']
            })
    except Exception:
        continue

free_slots = MAX_SLOTS - risky_slots_used
if btc_safe and not kill_switch_active and free_slots > 0 and candidates:
    candidates.sort(key=itemgetter('score'), reverse=True)
    skipped_names = []
    for cand in candidates:
        current_risky = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
        if current_risky >= MAX_SLOTS:
            skipped_names.append(f"{cand['coin_name']} ({cand['score']}б)")
            continue
        symbol, coin_name = cand['symbol'], cand['coin_name']
        xray_ok, xray_bonus, xray_label = check_spot_futures_xray(tickers, symbol, cand['vol_usdt'], cand['price'])
        if not xray_ok:
            send_tg(f"🛡 <b>ЗАЩИТА СКАНЕРА ({coin_name}):</b> {xray_label} — запуск отменён!")
            continue
        dna_ok, dna_bonus, dna_label = check_14d_dna(exchange, symbol)
        if not dna_ok:
            send_tg(f"🕳 <b>ЧЁРНАЯ ДЫРА 14д ({coin_name}):</b> {dna_label} — пропуск!")
            continue
        unlock_bonus, unlock_label = check_token_unlock(coin_name)
        final_score = min(100, max(1, cand['score'] + xray_bonus + dna_bonus + unlock_bonus))
        if 2 <= msk_hour <= 6 and final_score < 62:
            continue
        funding_rate = 0.0
        try:
            f_info = exchange.fetch_funding_rate(symbol)
            funding_rate = float(f_info.get('fundingRate', 0.0))
        except Exception:
            pass
        if funding_rate < -0.0055:
            send_tg(f"⚠️ <b>АНОМАЛИЯ ФАНДИНГА ({coin_name}, {final_score}/100б):</b> фандинг <b>{round(funding_rate*100, 2)}%</b>!")
            continue
        price, atr, pump_size = cand['price'], cand['atr'], cand['pump_size']
        if cand['tf'] == '15m':
            mode_label, short_mode = "⚡️15m ТУРБО-МЕТЕОР", "15m Турбо"
            stop_p, tp1_p, tp2_p = round(price + (atr * 1.66), 6), round(price - (atr * 1.33), 6), round(price - (atr * 2.55), 6)
        elif pump_size >= 66.6:
            mode_label, short_mode = "☄️1H СВЕРХНОВАЯ", "1H Сверхновая"
            stop_p, tp1_p, tp2_p = round(price + (atr * 2.55), 6), round(price - (atr * 2.66), 6), round(price - (atr * 5.55), 6)
        else:
            mode_label, short_mode = "🪐1H ЗВЁЗДНЫЙ ИМПУЛЬС", "1H Импульс"
            stop_p, tp1_p, tp2_p = round(price + (atr * 2.22), 6), round(price - (atr * 2.11), 6), round(price - (atr * 3.88), 6)
        tags = [xray_label, dna_label]
        if cand['kocha']: tags.append("🌒 Отскок-кочка")
        if cand['wall']: tags.append("🧱 Стена продаж")
        if unlock_label: tags.append(unlock_label)
        trade_size = round(state['balance'] * 0.088, 2)
        state['positions'][symbol] = {
            'entry': price, 'stop': stop_p, 'tp1': tp1_p, 'tp2': tp2_p,
            'size_usdt': trade_size, 'tp1_hit': False,
            'score': final_score, 'pump_size': pump_size,
            'drop_pct': cand['drop_pct'], 'mode': short_mode,
            'tf': cand['tf'], 'opened_at': now_ts
        }
        send_tg(
            f"🌠 <b>ЗВЁЗДНОЕ ПАДЕНИЕ • ШОРТ: {coin_name}/USDT</b>\n"
            f"✦ ━━━━━━━━━━━━━━ ✦\n"
            f"✨ Рейтинг: <b>{final_score}/100 баллов</b>\n"
            f"🛸 Контур: <b>{mode_label}</b>\n"
            f"🔭 Телеметрия: {' | '.join(tags)}\n"
            f"✦ ━━━━━━━━━━━━━━ ✦\n"
            f"🌌 Ставка: <b>{trade_size} $</b> (2.9% деп × 3x)\n"
            f"☄️ Взлёт был: <b>+{round(pump_size, 1)}%</b> (откат {round(cand['drop_pct'])}%)\n"
            f"📉 Вход: <code>{price}</code> | Фандинг: {round(funding_rate*100, 3)}%\n"
            f"🛑 Щит-Стоп: <code>{stop_p}</code>\n"
            f"🎯 Орбита 1: <code>{tp1_p}</code>\n"
            f"🪐 Орбита 2: <code>{tp2_p}</code>"
        )
    if skipped_names:
        send_tg(f"⚖️ <b>Аукцион орбит:</b> слоты заняты лидерами, пропущены: {', '.join(skipped_names)}")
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
    f"🌌 <b>ЗВЁЗДНОЕ ПАДЕНИЕ • STARFALL v8.5 TURBO</b>\n"
    f"✦ <code>{msk_time}</code> • Турбо-конвейер ✦\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"🛰 Грави-щит: {shield_status}\n"
    f"💎 Капитал: <b>{round(state['balance'], 2)} $</b> (✨ {state['wins']} / 🌑 {state['losses']})\n"
    f"⚙️ След. ставка: <b>{next_size} $</b> (7 орбит)\n\n"
    f"🛸 <b>Активные орбиты (риск {risky_final}/7 | всего {len(state['positions'])}):</b>\n{pos_block}\n\n"
    f"☄️ <b>Метеоры на радаре (1H + 15m):</b>\n{top_rockets}\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"✦ <i>STARFALL v8.5 TURBO • EMA21 + Быстрая фиксация</i> ✦"
)
