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
            writer.writerow(['Дата (МСК)', 'Монета', 'Профиль', 'Рейтинг', 'Памп %', 'Откат %', 'Исход', 'Итог ($)', 'Причина / Аналитика'])
        writer.writerow([
            msk_dt,
            coin,
            pos.get('mode', 'Стандарт'),
            f"{pos.get('score', '-')}/100",
            f"+{round(pos.get('pump_size', 0), 1)}%",
            f"{round(pos.get('drop_pct', 0))}%",
            outcome,
            round(pnl, 2),
            reason
        ])

def analyze_stop_reason(exchange, sym, pos, curr_price, btc_change_4h):
    reasons = []
    if btc_change_4h >= 1.5:
        reasons.append(f"BTC потянул рынок вверх (+{round(btc_change_4h, 2)}% за 4ч)")
    try:
        bars = exchange.fetch_ohlcv(sym, timeframe='1h', limit=25)
        if len(bars) >= 20:
            df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            last_bar = df.iloc[-1]
            prev_bar = df.iloc[-2]
            avg_vol = df['volume'].iloc[-20:-1].mean()
            if float(last_bar['volume']) > avg_vol * 2.0 or float(prev_bar['volume']) > avg_vol * 2.0:
                reasons.append("резкий всплеск объёма покупок (шорт-сквиз)")
            if float(last_bar['high']) >= pos['stop'] and float(last_bar['close']) < pos['stop']:
                reasons.append("вынос длинной верхней шпилькой (фитилём)")
    except Exception:
        pass
    if not reasons:
        reasons.append("плавный откуп покупателей выше EMA50")
    return "; ".join(reasons)

if os.path.exists(STATE_FILE):
    with open(STATE_FILE, 'r') as f:
        state = json.load(f)
else:
    state = {'balance': 1000.0, 'positions': {}, 'wins': 0, 'losses': 0, 'cooldowns': {}}

if 'cooldowns' not in state:
    state['cooldowns'] = {}

now_ts = time.time()
msk_now_str = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")
state['cooldowns'] = {sym: ts for sym, ts in state['cooldowns'].items() if now_ts - ts < 86400}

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
        if btc_change_4h >= 2.5:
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
        if pnl >= 0:
            state['wins'] += 1
            cause_txt = "Закрытие по защитному трейлинг-стопу в безубыток/плюс"
            log_journal(msk_now_str, coin, pos, "🛡 ТРЕЙЛИНГ-СТОП (+)", pnl, cause_txt)
            extra_info = "\n🛡 Закрыто по защитному стопу в плюс!"
        else:
            state['losses'] += 1
            state['cooldowns'][sym] = now_ts
            cause_txt = analyze_stop_reason(exchange, sym, pos, curr_price, btc_change_4h)
            log_journal(msk_now_str, coin, pos, "🛑 СТОП-ЛОСС (-)", pnl, cause_txt)
            extra_info = f"\n🔍 <b>Причина:</b> {cause_txt}\n🧊 Монета отправлена в карантин на 24ч."
        closed_now.append(sym)
        send_tg(f"🛑 <b>ЗАКРЫТО ПО СТОПУ: {coin}</b>\nЦена: <code>{curr_price}</code>\nИтог: <b>{round(pnl, 2)} $</b>{extra_info}\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")
        continue

    if not pos['tp1_hit'] and curr_price <= pos['tp1']:
        half_size = pos['size_usdt'] * 0.5
        pnl = (pos['entry'] - pos['tp1']) / pos['entry'] * half_size
        state['balance'] += pnl
        pos['size_usdt'] -= half_size
        pos['tp1_hit'] = True
        pos['stop'] = pos['entry']
        log_journal(msk_now_str, coin, pos, "🎯 ТЕЙК 1 (50%)", pnl, "Достигнута первая цель ATR; остаток переведён в безубыток")
        send_tg(f"🎯 <b>ТЕЙК-ПРОФИТ 1 (50%): {coin}</b>\nПрибыль: <b>+{round(pnl, 2)} $</b>\n🛡 Стоп в безубыток (слот освобождён)!\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")

    if pos['tp1_hit'] and curr_price <= (pos['tp1'] + pos['tp2']) * 0.5 and pos['stop'] > pos['tp1']:
        pos['stop'] = pos['tp1']
        send_tg(f"🛡 <b>ТРЕЙЛИНГ-СТОП: {coin}</b>\nСтоп подтянут на Тейк 1 (<code>{pos['tp1']}</code>)!")

    if curr_price <= pos['tp2']:
        pnl = (pos['entry'] - pos['tp2']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['wins'] += 1
        closed_now.append(sym)
        log_journal(msk_now_str, coin, pos, "💰 ТЕЙК 2 (ПОЛНЫЙ)", pnl, "Полное сдувание пампа до второй цели ATR")
        send_tg(f"💰 <b>ТЕЙК-ПРОФИТ 2 (ПОЛНЫЙ): {coin}</b>\nПрибыль: <b>+{round(pnl, 2)} $</b>\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")
        continue

    opened_at = pos.get('opened_at', now_ts)
    if pos['tp1_hit'] and (now_ts - opened_at) >= 86400 and curr_price < pos['entry']:
        pnl = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['wins'] += 1
        closed_now.append(sym)
        log_journal(msk_now_str, coin, pos, "⏱ ФИКС 24ч (+)", pnl, "Закрытие плюсового остатка по таймеру 24 часа")
        send_tg(f"⏱ <b>ФИКСАЦИЯ ПО ТАЙМЕРУ 24ч: {coin}</b>\nПрибыль: <b>+{round(pnl, 2)} $</b>\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")
        continue

for sym in closed_now:
    del state['positions'][sym]

risky_slots_used = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
hot_coins = []
for s, d in tickers.items():
    if s.endswith('/USDT:USDT') and d.get('baseVolume') and d.get('last'):
        base_coin = s.replace('/USDT:USDT', '')
        if base_coin in NON_CRYPTO_TICKERS:
            continue
        vol_usdt = float(d['baseVolume']) * float(d['last'])
        if 1000000 <= vol_usdt <= 150000000:
            hot_coins.append(s)

rockets_list = []
candidates = []

for symbol in hot_coins:
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe='1h', limit=80)
        if len(bars) < 75:
            continue
        df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        
        low_idx = df['low'].iloc[-74:-2].idxmin()
        high_idx = df['high'].iloc[-50:-2].idxmax()
        if high_idx <= low_idx:
            continue
            
        base_low = float(df['low'].loc[low_idx])
        peak_high = float(df['high'].loc[high_idx])
        pump_size = ((peak_high - base_low) / base_low) * 100
        if pump_size < 22.0:
            continue

        coin_name = symbol.replace('/USDT:USDT', '')
        curr_p = float(df.iloc[-2]['close'])
        drop_pct = ((peak_high - curr_p) / (peak_high - base_low)) * 100
        
        if drop_pct > 68.0 or drop_pct < 0:
            continue

        df['ema50'] = df['close'].ewm(span=50, adjust=False).mean()
        df['avg_vol'] = df['volume'].rolling(window=20).mean()
        delta = df['close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
        df['rsi'] = 100 - (100 / (1 + (gain / loss)))
        
        tr = pd.concat([
            df['high'] - df['low'],
            (df['high'] - df['close'].shift()).abs(),
            (df['low'] - df['close'].shift()).abs()
        ], axis=1).max(axis=1)
        df['atr'] = tr.rolling(window=14).mean()

        prev, curr = df.iloc[-3], df.iloc[-2]
        
        in_drop_zone = 38.0 <= drop_pct <= 68.0
        fresh_ema_cross = (prev['close'] >= prev['ema50']) and (curr['close'] < curr['ema50'])
        under_ema_red = (curr['close'] < curr['ema50']) and (curr['close'] < curr['open'])
        ema_trigger = fresh_ema_cross or under_ema_red
        rsi_ok = 22.0 < curr['rsi'] < 55.0
        is_red_candle = curr['close'] < curr['open']
        vol_ok = is_red_candle or (curr['volume'] < (curr['avg_vol'] * 1.4))
        no_new_high = float(df['high'].iloc[-4:-1].max()) < peak_high

        mid_drop = peak_high - (peak_high - base_low) * 0.38
        dist_to_entry = ((curr_p - mid_drop) / curr_p) * 100
        in_cooldown = symbol in state['cooldowns']
        
        if symbol not in state['positions']:
            if in_cooldown:
                badge = "🧊 <b>КАРАНТИН 24ч</b>"
            elif in_drop_zone:
                reasons = []
                if curr['close'] >= curr['ema50']:
                    reasons.append("пробой EMA50")
                elif not ema_trigger:
                    reasons.append("красную свечу")
                if not rsi_ok:
                    reasons.append("баланс RSI")
                if not vol_ok:
                    reasons.append("спад объёма")
                if not no_new_high:
                    reasons.append("откат от пика")
                if not btc_safe:
                    reasons.append("остывание BTC")
                if risky_slots_used >= 3:
                    reasons.append("свободный слот")
                
                if reasons:
                    badge = f"🎯 <b>В ЗОНЕ ВХОДА</b> (ждёт: {', '.join(reasons)})"
                else:
                    badge = "🔥 <b>СИГНАЛ ГОТОВ!</b>"
            elif 25.0 <= drop_pct < 38.0:
                badge = f"🟡 подходит (-{round(dist_to_entry, 1)}%)"
            else:
                badge = f"🚀 на вершине (-{round(dist_to_entry, 1)}%)"

            mega_mark = "☄️" if pump_size >= 65.0 else "•"
            rockets_list.append((drop_pct, f"{mega_mark} <b>{coin_name}</b> (+{round(pump_size)}%) | откат {round(drop_pct)}% — {badge}"))

        if not btc_safe or symbol in state['positions'] or in_cooldown:
            continue
        
        if in_drop_zone and ema_trigger and rsi_ok and vol_ok and no_new_high:
            score_pump = min(40.0, (pump_size / 90.0) * 40.0)
            score_drop = max(0.0, 25.0 - abs(48.0 - drop_pct) * 1.3)
            score_ema = 20.0 if fresh_ema_cross else 10.0
            body_pct = abs(float(curr['open']) - float(curr['close'])) / float(curr['open']) * 100
            score_candle = min(15.0, body_pct * 5.0)
            total_score = round(score_pump + score_drop + score_ema + score_candle)

            candidates.append({
                'score': total_score, 'symbol': symbol, 'coin_name': coin_name,
                'pump_size': pump_size, 'drop_pct': drop_pct,
                'price': float(curr['close']), 'atr': float(curr['atr'])
            })
    except Exception:
        continue

free_slots = 3 - risky_slots_used
if btc_safe and free_slots > 0 and candidates:
    candidates.sort(key=itemgetter('score'), reverse=True)
    skipped_names = []
    
    for cand in candidates:
        current_risky = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
        if current_risky >= 3:
            skipped_names.append(f"{cand['coin_name']} ({cand['score']}б)")
            continue
            
        symbol = cand['symbol']
        coin_name = cand['coin_name']
        
        funding_rate = 0.0
        try:
            f_info = exchange.fetch_funding_rate(symbol)
            funding_rate = float(f_info.get('fundingRate', 0.0))
        except Exception:
            pass

        if funding_rate < -0.005:
            send_tg(f"⚠️ <b>ПРОПУСК ЛОВУШКИ ({coin_name}, {cand['score']}/100б):</b> фандинг <b>{round(funding_rate*100, 2)}%</b> — риск сквиза!")
            continue

        price = cand['price']
        atr = cand['atr']
        pump_size = cand['pump_size']
        
        if pump_size >= 65.0:
            mode_label = "☄️ МЕГА-РАКЕТА (ускоренные цели)"
            short_mode = "Мега-ракета"
            stop_p = round(price + (atr * 2.8), 6)
            tp1_p = round(price - (atr * 3.8), 6)
            tp2_p = round(price - (atr * 7.5), 6)
        else:
            mode_label = "⚡️ Умеренный памп (быстрый забор)"
            short_mode = "Умеренный памп"
            stop_p = round(price + (atr * 2.5), 6)
            tp1_p = round(price - (atr * 2.8), 6)
            tp2_p = round(price - (atr * 4.8), 6)

        trade_size = round(state['balance'] * 0.15, 2)
        state['positions'][symbol] = {
            'entry': price, 'stop': stop_p, 'tp1': tp1_p, 'tp2': tp2_p,
            'size_usdt': trade_size, 'tp1_hit': False,
            'score': cand['score'], 'pump_size': pump_size,
            'drop_pct': cand['drop_pct'], 'mode': short_mode,
            'opened_at': now_ts
        }
        send_tg(
            f"🔥 <b>ОТКРЫТ ШОРТ: {coin_name}/USDT</b>\n"
            f"🏆 Рейтинг: <b>{cand['score']}/100 баллов</b>\n"
            f"🎛 Профиль: <b>{mode_label}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💵 Позиция: <b>{trade_size} $</b> (5% деп × 3x)\n"
            f"🚀 Памп был: <b>+{round(pump_size, 1)}%</b> (откат {round(cand['drop_pct'])}%)\n"
            f"📉 Вход: <code>{price}</code> | Фандинг: {round(funding_rate*100, 3)}%\n"
            f"🛑 Стоп: <code>{stop_p}</code>\n"
            f"🎯 Тейк 1: <code>{tp1_p}</code>\n"
            f"💰 Тейк 2: <code>{tp2_p}</code>"
        )

    if skipped_names:
        send_tg(f"⚖️ <b>Аукцион слотов:</b> места заняты лидерами, пропущены: {', '.join(skipped_names)}")

with open(STATE_FILE, 'w') as f:
    json.dump(state, f, indent=2)

active_info = []
for sym, pos in state['positions'].items():
    if sym in tickers:
        curr_price = float(tickers[sym]['last'])
        coin = sym.replace('/USDT:USDT', '')
        unrealized = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
        sign = "+" if unrealized >= 0 else ""
        icon = "🛡" if pos.get('tp1_hit') else ("🟢" if unrealized >= 0 else "🔴")
        active_info.append(f"{icon} <b>{coin}</b> ({round(pos['size_usdt'])}$): <code>{pos['entry']}</code> → <code>{curr_price}</code> (<b>{sign}{round(unrealized, 2)}$</b>)")

risky_final = sum(1 for p in state['positions'].values() if not p.get('tp1_hit', False))
rockets_list.sort(key=itemgetter(0), reverse=True)
top_rockets = "\n".join(map(itemgetter(1), rockets_list[:7])) if rockets_list else "• Актуальных ракет пока нет"
pos_block = "\n".join(active_info) if active_info else "• Нет активных позиций"
next_size = round(state['balance'] * 0.15, 2)
btc_sign = "+" if btc_change_4h >= 0 else ""
btc_status = f"🟢 Норма ({btc_sign}{round(btc_change_4h, 2)}% за 4ч)" if btc_safe else f"🛑 <b>ПАУЗА ШОРТОВ (BTC {btc_sign}{round(btc_change_4h, 2)}% за 4ч!)</b>"
msk_time = datetime.now(timezone(timedelta(hours=3))).strftime("%H:%M МСК")

send_tg(
    f"📊 <b>АЛЬТКОИН-РАДАР v6.1 FAST EXIT</b> • <code>{msk_time}</code>\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"🛡 Рынок BTC: {btc_status}\n"
    f"💰 Баланс: <b>{round(state['balance'], 2)} $</b> (✅ {state['wins']} / ❌ {state['losses']})\n"
    f"⚙️ След. ставка: <b>{next_size} $</b>\n\n"
    f"📂 <b>Активные сделки (риск {risky_final}/3 | всего {len(state['positions'])}):</b>\n{pos_block}\n\n"
    f"🎯 <b>Актуальные ракеты:</b>\n{top_rockets}\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"🟢 <i>Система активна • Авто-дневник в journal.csv</i>"
)
