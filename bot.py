import os
import json
from operator import itemgetter
import ccxt
import pandas as pd
import requests

TG_TOKEN = os.environ.get('TG_TOKEN', '').strip()
TG_CHAT_ID = os.environ.get('TG_CHAT_ID', '').strip()
STATE_FILE = 'portfolio.json'

def send_tg(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    s = chr(47)
    base = "https:" + s + s + "api.telegram.org" + s + "bot" + TG_TOKEN + s + "sendMessage"
    r = requests.post(base, json={'chat_id': TG_CHAT_ID, 'text': text, 'parse_mode': 'HTML'}, timeout=10)
    print("Ответ Telegram:", r.status_code, r.text)

if os.path.exists(STATE_FILE):
    with open(STATE_FILE, 'r') as f:
        state = json.load(f)
else:
    state = {'balance': 1000.0, 'positions': {}, 'wins': 0, 'losses': 0}

exchange = ccxt.okx({'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
tickers = exchange.fetch_tickers()

# 0. ПРОВЕРКА ПОВОДЫРЯ (БИТКОИН ЗА ПОСЛЕДНИЕ 4 ЧАСА)
btc_safe = True
btc_change_4h = 0.0
try:
    btc_bars = exchange.fetch_ohlcv('BTC/USDT:USDT', timeframe='1h', limit=6)
    if len(btc_bars) >= 5:
        btc_open_4h = float(btc_bars[-5][1])
        btc_now = float(btc_bars[-1][4])
        btc_change_4h = ((btc_now - btc_open_4h) / btc_open_4h) * 100
        if btc_change_4h >= 2.5:
            btc_safe = False
except Exception:
    pass

# 1. ПРОВЕРКА ОТКРЫТЫХ СДЕЛОК + ТРЕЙЛИНГ-СТОП
closed_now = []
active_info = []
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
        else:
            state['losses'] += 1
        closed_now.append(sym)
        send_tg(f"🛑 <b>ЗАКРЫТО ПО СТОПУ: {coin}</b>\nЦена: <code>{curr_price}</code>\nИтог: <b>{round(pnl, 2)} $</b>\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")
        continue

    if not pos['tp1_hit'] and curr_price <= pos['tp1']:
        half_size = pos['size_usdt'] * 0.5
        pnl = (pos['entry'] - pos['tp1']) / pos['entry'] * half_size
        state['balance'] += pnl
        pos['size_usdt'] -= half_size
        pos['tp1_hit'] = True
        pos['stop'] = pos['entry']
        send_tg(f"🎯 <b>ТЕЙК-ПРОФИТ 1 (50%): {coin}</b>\nПрибыль: <b>+{round(pnl, 2)} $</b>\n🛡 Стоп переведен в безубыток!\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")

    if pos['tp1_hit'] and curr_price <= (pos['tp1'] + pos['tp2']) * 0.5 and pos['stop'] > pos['tp1']:
        pos['stop'] = pos['tp1']
        send_tg(f"🛡 <b>ТРЕЙЛИНГ-СТОП: {coin}</b>\nСтоп подтянут в плюс на уровень Тейка 1 (<code>{pos['tp1']}</code>)!")

    if curr_price <= pos['tp2']:
        pnl = (pos['entry'] - pos['tp2']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['wins'] += 1
        closed_now.append(sym)
        send_tg(f"💰 <b>ТЕЙК-ПРОФИТ 2 (ПОЛНЫЙ): {coin}</b>\nПрибыль: <b>+{round(pnl, 2)} $</b>\n💰 Баланс: <b>{round(state['balance'], 2)} $</b>")
        continue

    unrealized = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
    sign = "+" if unrealized >= 0 else ""
    icon = "🟢" if unrealized >= 0 else "🔴"
    active_info.append(f"{icon} <b>{coin}</b> ({round(pos['size_usdt'])}$): <code>{pos['entry']}</code> → <code>{curr_price}</code> (<b>{sign}{round(unrealized, 2)}$</b>)")

for sym in closed_now:
    del state['positions'][sym]

# 2. СКАНИРОВАНИЕ ФЬЮЧЕРСОВ OKX (1M - 150M $)
hot_coins = []
for s, d in tickers.items():
    if s.endswith('/USDT:USDT') and d.get('baseVolume') and d.get('last'):
        vol_usdt = float(d['baseVolume']) * float(d['last'])
        if 1000000 <= vol_usdt <= 150000000:
            hot_coins.append(s)

rockets_list = []
for symbol in hot_coins:
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe='1h', limit=80)
        if len(bars) < 75:
            continue
        df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        
        low_idx = df['low'].iloc[-74:-2].idxmin()
        high_idx = df['high'].iloc[-50:-2].max()
        if high_idx <= low_idx:
            continue
            
        base_low = float(df['low'].loc[low_idx])
        peak_high = float(df['high'].loc[high_idx])
        pump_size = ((peak_high - base_low) / base_low) * 100
        if pump_size < 30.0:
            continue

        coin_name = symbol.replace('/USDT:USDT', '')
        curr_p = float(df.iloc[-2]['close'])
        drop_pct = ((peak_high - curr_p) / (peak_high - base_low)) * 100
        
        if drop_pct > 65.0 or drop_pct < 0:
            continue

        mid_drop = peak_high - (peak_high - base_low) * 0.45
        dist_to_entry = ((curr_p - mid_drop) / curr_p) * 100
        
        if 45.0 <= drop_pct <= 65.0:
            badge = "🎯 <b>В ЗОНЕ ВХОДА</b>"
        elif 30.0 <= drop_pct < 45.0:
            badge = f"🟡 подходит (-{round(dist_to_entry, 1)}%)"
        else:
            badge = f"🚀 на вершине (-{round(dist_to_entry, 1)}%)"

        mega_mark = "☄️" if pump_size >= 70.0 else "•"
        rockets_list.append((drop_pct, f"{mega_mark} <b>{coin_name}</b> (+{round(pump_size)}%) | откат {round(drop_pct)}% — {badge}"))

        if not btc_safe or len(state['positions']) >= 3 or symbol in state['positions']:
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
        
        in_drop_zone = 45.0 <= drop_pct <= 65.0
        ema_trigger = (prev['close'] >= prev['ema50'] and curr['close'] < curr['ema50']) or (curr['close'] < curr['ema50'] and curr['close'] < curr['open'])
        rsi_ok = 32.0 < curr['rsi'] < 52.0
        vol_ok = curr['volume'] < (curr['avg_vol'] * 1.3)
        
        if in_drop_zone and ema_trigger and rsi_ok and vol_ok:
            funding_rate = 0.0
            try:
                f_info = exchange.fetch_funding_rate(symbol)
                funding_rate = float(f_info.get('fundingRate', 0.0))
            except Exception:
                pass

            if funding_rate < -0.005:
                send_tg(f"⚠️ <b>ПРОПУСК ЛОВУШКИ ({coin_name}):</b> сильный сигнал в шорт, но фандинг <b>{round(funding_rate*100, 2)}%</b> — высокий риск шорт-сквиза!")
                continue

            price = float(curr['close'])
            atr = float(curr['atr'])
            
            # АДАПТИВНЫЕ ЦЕЛИ ПОД СИЛУ ПАМПА (ТВОЯ ИДЕЯ v5.1!)
            if pump_size >= 70.0:
                mode_label = "☄️ МЕГА-РАКЕТА (дальние цели)"
                stop_p = round(price + (atr * 2.8), 6)
                tp1_p = round(price - (atr * 4.0), 6)
                tp2_p = round(price - (atr * 10.0), 6)
            else:
                mode_label = "⚡️ Умеренный памп (быстрый забор)"
                stop_p = round(price + (atr * 2.5), 6)
                tp1_p = round(price - (atr * 3.0), 6)
                tp2_p = round(price - (atr * 6.0), 6)

            trade_size = round(state['balance'] * 0.15, 2)
            
            state['positions'][symbol] = {
                'entry': price, 'stop': stop_p, 'tp1': tp1_p, 'tp2': tp2_p,
                'size_usdt': trade_size, 'tp1_hit': False
            }
            send_tg(
                f"🔥 <b>ОТКРЫТ ШОРТ: {coin_name}/USDT</b>\n"
                f"🎛 Профиль: <b>{mode_label}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"💵 Позиция: <b>{trade_size} $</b> (5% деп × 3x)\n"
                f"🚀 Памп был: <b>+{round(pump_size, 1)}%</b> (откат {round(drop_pct)}%)\n"
                f"📉 Вход: <code>{price}</code> | Фандинг: {round(funding_rate*100, 3)}%\n"
                f"🛑 Стоп: <code>{stop_p}</code>\n"
                f"🎯 Тейк 1: <code>{tp1_p}</code>\n"
                f"💰 Тейк 2: <code>{tp2_p}</code>"
            )
    except Exception:
        continue

with open(STATE_FILE, 'w') as f:
    json.dump(state, f, indent=2)

rockets_list.sort(key=itemgetter(0), reverse=True)
top_rockets = "\n".join(map(itemgetter(1), rockets_list[:7])) if rockets_list else "• Актуальных ракет пока нет"
pos_block = "\n".join(active_info) if active_info else "• Нет активных позиций"
next_size = round(state['balance'] * 0.15, 2)
btc_sign = "+" if btc_change_4h >= 0 else ""
btc_status = f"🟢 Норма ({btc_sign}{round(btc_change_4h, 2)}% за 4ч)" if btc_safe else f"🛑 <b>ПАУЗА ШОРТОВ (BTC {btc_sign}{round(btc_change_4h, 2)}% за 4ч!)</b>"

send_tg(
    f"📊 <b>АЛЬТКОИН-РАДАР v5.1 ADAPTIVE</b>\n"
    f"━━━━━━━━━━━━━━━━━━\n"
    f"🛡 Рынок BTC: {btc_status}\n"
    f"💰 Баланс: <b>{round(state['balance'], 2)} $</b> (✅ {state['wins']} / ❌ {state['losses']})\n"
    f"⚙️ След. ставка: <b>{next_size} $</b>\n\n"
    f"📂 <b>Активные сделки ({len(state['positions'])}/3):</b>\n{pos_block}\n\n"
    f"🎯 <b>Актуальные ракеты (откат ≤ 65%):</b>\n{top_rockets}"
)
