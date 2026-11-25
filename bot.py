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

# 1. ПРОВЕРКА ОТКРЫТЫХ ВИРТУАЛЬНЫХ СДЕЛОК
closed_now = []
for sym, pos in state['positions'].items():
    if sym not in tickers:
        continue
    curr_price = tickers[sym]['last']
    
    if curr_price >= pos['stop']:
        pnl = (pos['entry'] - pos['stop']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['losses'] += 1
        closed_now.append(sym)
        send_tg(f"🛑 СТОП-ЛОСС: {sym}\nЦена: {curr_price}\nУбыток: {round(pnl, 2)} $\nБаланс: {round(state['balance'], 2)} $")
        continue

    if not pos['tp1_hit'] and curr_price <= pos['tp1']:
        half_size = pos['size_usdt'] * 0.5
        pnl = (pos['entry'] - pos['tp1']) / pos['entry'] * half_size
        state['balance'] += pnl
        pos['size_usdt'] -= half_size
        pos['tp1_hit'] = True
        pos['stop'] = pos['entry']
        send_tg(f"🎯 ТЕЙК-ПРОФИТ 1 (50%): {sym}\nПрибыль: +{round(pnl, 2)} $\nСтоп в безубыток!\nБаланс: {round(state['balance'], 2)} $")

    if curr_price <= pos['tp2']:
        pnl = (pos['entry'] - pos['tp2']) / pos['entry'] * pos['size_usdt']
        state['balance'] += pnl
        state['wins'] += 1
        closed_now.append(sym)
        send_tg(f"💰 ТЕЙК-ПРОФИТ 2: {sym}\nПрибыль: +{round(pnl, 2)} $\nБаланс: {round(state['balance'], 2)} $")

for sym in closed_now:
    del state['positions'][sym]

# 2. СКАНИРОВАНИЕ ФЬЮЧЕРСОВ OKX (КОРИДОР ОБЪЕМА 1M - 150M $)
hot_coins = []
for s, d in tickers.items():
    if s.endswith('/USDT:USDT') and d.get('baseVolume') and d.get('last'):
        vol_usdt = float(d['baseVolume']) * float(d['last'])
        if 1000000 <= vol_usdt <= 150000000:
            hot_coins.append(s)

rockets_found = []
for symbol in hot_coins:
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe='1h', limit=80)
        if len(bars) < 75:
            continue
        df = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        
        low_idx = df['low'].iloc[-74:-2].idxmin()
        high_idx = df['high'].iloc[-50:-2].idxmax()
        
        # Проверяем, что вершина была ПОСЛЕ дна (настоящий взлет, а не обвал!)
        if high_idx <= low_idx:
            continue
            
        base_low = df['low'].loc[low_idx]
        peak_high = df['high'].loc[high_idx]
        pump_size = ((peak_high - base_low) / base_low) * 100
        if pump_size < 30.0:
            continue

        coin_name = symbol.split('/')[0]
        rockets_found.append(f"{coin_name} (+{round(pump_size)}%)")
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
        mid_drop = peak_high - (peak_high - base_low) * 0.50
        
        if (prev['close'] >= mid_drop) and (curr['close'] < mid_drop) and (curr['close'] < curr['ema50']) and (curr['rsi'] < 50) and (curr['volume'] < curr['avg_vol'] * 1.2):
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
                f"🔥 [PAPER] ОТКРЫТ ШОРТ: {coin_name}/USDT\n"
                f"🚀 Взлет был: +{round(pump_size, 1)}%\n"
                f"📉 Вход: {price}\n"
                f"🛑 Стоп: {stop_p}\n"
                f"🎯 Тейк 1: {tp1_p} | Тейк 2: {tp2_p}"
            )
    except Exception:
        continue

with open(STATE_FILE, 'w') as f:
    json.dump(state, f, indent=2)

r_text = ", ".join(rockets_found[:10]) if rockets_found else "пока нет"
send_tg(f"📡 Отчет сканера OKX (проверено {len(hot_coins)} монет):\n💰 Баланс: {round(state['balance'], 2)} $\n📂 Открыто сделок: {len(state['positions'])}/3\n🚀 Ракеты (>30%): {r_text}")
