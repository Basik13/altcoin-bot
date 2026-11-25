import os
import json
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
    r = requests.post(base, json={'chat_id': TG_CHAT_ID, 'text': text}, timeout=10)
    print("Ответ Telegram:", r.status_code, r.text)

if os.path.exists(STATE_FILE):
    with open(STATE_FILE, 'r') as f:
        state = json.load(f)
else:
    state = {'balance': 1000.0, 'positions': {}, 'wins': 0, 'losses': 0}

exchange = ccxt.okx({'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
tickers = exchange.fetch_tickers()

# 1. ПРОВЕРКА ОТКРЫТЫХ СДЕЛОК + ТРЕЙЛИНГ-СТОП
closed_now = []
active_info = []
for sym, pos in state['positions'].items():
    if sym not in tickers:
        continue
    curr_price = float(tickers[sym]['last'])
    coin = sym.split('/')
    
    # Проверка Стоп-Лосса
    if curr_price >= pos['stop']:
        pnl = (pos['entry'] - pos['stop']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        if pnl >= 0:
            state['wins'] += 1
        else:
            state['losses'] += 1
        closed_now.append(sym)
        send_tg(f"🛑 ЗАКРЫТО ПО СТОПУ: {coin}\nЦена: {curr_price}\nИтог: {round(pnl, 2)} $\nБаланс: {round(state['balance'], 2)} $")
        continue

    # Проверка Тейк-Профита 1 (50% позиции)
    if not pos['tp1_hit'] and curr_price <= pos['tp1']:
        half_size = pos['size_usdt'] * 0.5
        pnl = (pos['entry'] - pos['tp1']) / pos['entry'] * half_size
        state['balance'] += pnl
        pos['size_usdt'] -= half_size
        pos['tp1_hit'] = True
        pos['stop'] = pos['entry'] # Перевод в безубыток
        send_tg(f"🎯 ТЕЙК-ПРОФИТ 1 (50%): {coin}\nПрибыль: +{round(pnl, 2)} $\nСтоп в безубытке!\nБаланс: {round(state['balance'], 2)} $")

    # Трейлинг-стоп: если прошли 70% пути до TP2, подтягиваем стоп на уровень TP1
    if pos['tp1_hit'] and curr_price <= (pos['tp1'] + pos['tp2']) * 0.5 and pos['stop'] > pos['tp1']:
        pos['stop'] = pos['tp1']
        send_tg(f"🛡 ТРЕЙЛИНГ-СТОП: {coin}\nСтоп подтянут в плюс на уровень Тейка 1 ({pos['tp1']})!")

    # Проверка Тейк-Профита 2 (остаток)
    if curr_price <= pos['tp2']:
        pnl = (pos['entry'] - pos['tp2']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['wins'] += 1
        closed_now.append(sym)
        send_tg(f"💰 ТЕЙК-ПРОФИТ 2 (ПОЛНЫЙ): {coin}\nПрибыль: +{round(pnl, 2)} $\nБаланс: {round(state['balance'], 2)} $")
        continue

    # Текущий плавающий PnL по открытой сделке
    unrealized = (pos['entry'] - curr_price) / pos['entry'] * pos['size_usdt']
    sign = "+" if unrealized >= 0 else ""
    active_info.append(f"• {coin}: вход {pos['entry']} -> сейчас {curr_price} ({sign}{round(unrealized, 2)}$)")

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
        high_idx = df['high'].iloc[-50:-2].idxmax()
        if high_idx <= low_idx:
            continue
            
        base_low = float(df['low'].loc[low_idx])
        peak_high = float(df['high'].loc[high_idx])
        pump_size = ((peak_high - base_low) / base_low) * 100
        if pump_size < 30.0:
            continue

        coin_name = symbol.split('/')
        curr_p = float(df.iloc[-2]['close'])
        
        # Считаем текущий откат от вершины в % от всего взлета
        drop_pct = ((peak_high - curr_p) / (peak_high - base_low)) * 100
        mid_drop = peak_high - (peak_high - base_low) * 0.45 # Зона входа начинается с 45% отката
        dist_to_entry = ((curr_p - mid_drop) / curr_p) * 100
        
        status_tag = "🔥 В ЗОНЕ ВХОДА!" if 45 <= drop_pct <= 65 else f"до входа -{round(max(0, dist_to_entry), 1)}%"
        rockets_list.append((drop_pct, f"• {coin_name} (+{round(pump_size)}%) | Откат: {round(drop_pct)}% ({status_tag})"))

        if len(state['positions']) >= 3 or symbol in state['positions']:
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
        
        # НОВАЯ ГИБКАЯ ЛОГИКА ВХОДА:
        # Цена в зоне 45-65% отката + (либо только что пробила EMA50 вниз, либо уже под ней и закрылась красной свечой)
        in_drop_zone = 45.0 <= drop_pct <= 65.0
        ema_trigger = (prev['close'] >= prev['ema50'] and curr['close'] < curr['ema50']) or (curr['close'] < curr['ema50'] and curr['close'] < curr['open'])
        rsi_ok = 32.0 < curr['rsi'] < 52.0 # Не лезем в перепроданное дно (<32)
        vol_ok = curr['volume'] < (curr['avg_vol'] * 1.3)
        
        if in_drop_zone and ema_trigger and rsi_ok and vol_ok:
            price = float(curr['close'])
            atr = float(curr['atr'])
            stop_p = round(price + (atr * 2.5), 6)
            tp1_p = round(price - (atr * 3.5), 6)
            tp2_p = round(price - (atr * 7.0), 6)
            
            state['positions'][symbol] = {
                'entry': price, 'stop': stop_p, 'tp1': tp1_p, 'tp2': tp2_p,
                'size_usdt': 150.0, 'tp1_hit': False
            }
            send_tg(
                f"🔥 [PAPER v4] ОТКРЫТ ШОРТ: {coin_name}/USDT\n"
                f"🚀 Взлет был: +{round(pump_size, 1)}% (откат {round(drop_pct)}%)\n"
                f"📉 Вход: {price}\n"
                f"🛑 Стоп: {stop_p}\n"
                f"🎯 Тейк 1: {tp1_p} | Тейк 2: {tp2_p}"
            )
    except Exception:
        continue

with open(STATE_FILE, 'w') as f:
    json.dump(state, f, indent=2)

# Сортируем ракеты так, чтобы самые близкие к входу были наверху списка!
rockets_list.sort(key=lambda x: abs(50 - x))
top_rockets = "\n".join([x[1] for x in rockets_list[:7]]) if rockets_list else "• Пока нет подходящих пампов"
pos_block = "\n".join(active_info) if active_info else "• Нет активных позиций"

send_tg(
    f"📊 СВОДКА БОТА v4.0 (OKX)\n"
    f"💰 Баланс: {round(state['balance'], 2)} $ (✅ {state['wins']} / ❌ {state['losses']})\n\n"
    f"📂 Открытые сделки ({len(state['positions'])}/3):\n{pos_block}\n\n"
    f"🎯 Топ ракет на прицеле:\n{top_rockets}"
)
