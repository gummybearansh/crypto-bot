import requests
import time
import os
import json
import math
from binance.client import Client
from binance.enums import *
from dotenv import load_dotenv

# --- 1. CONFIGURATION ---
load_dotenv()
API_KEY = os.getenv('BINANCE_API_KEY')
API_SECRET = os.getenv('BINANCE_SECRET')
INVOLIO_TOKEN = 'Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1c2VyX2lkIjoiM2VlNmZiMzYtOTQxZS00OWI3LWFmNjAtNDA2ZmRkOTdkNzA0IiwiZXhwaXJlcyI6MTc2NDQ0MDM2Ni41ODM5NjU4LCJkZXZpY2VfaWQiOiIzNzA1ZGNhNC0yZDRkLTRjZWMtYjMyMC1mODE0ZjU5MzE0Y2EifQ.MznpdoP1d55wrquFjQWXmiJgD2sVBJYaUCyBhW-gfjY'

# --- 2. THE RULES OF WAR ---
# $5 Margin x 20x Leverage = $100 Position Size.
# This EXCEEDS the minimum order size (~$5-$10) for all pairs.
LEVERAGE = 20                
MARGIN_PER_TRADE = 5.0       
MAX_OPEN_POSITIONS = 3       

TARGET_PORTFOLIOS = [
    "05e3faf4a3ea40bcb8f3ab28e5b7f762",
    "add098a5636a4686b2e52783c6a4736f",
    "b4d0cda951b048d38b3a8a90b9291142"
]

# --- 3. MEMORY SYSTEMS ---
TRADES_FILE = "trades.json"

def load_trades():
    if os.path.exists(TRADES_FILE):
        try:
            with open(TRADES_FILE, 'r') as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_trades():
    with open(TRADES_FILE, 'w') as f:
        json.dump(active_bot_trades, f)

active_bot_trades = load_trades() 

print(">>> 🔌 Connecting to Binance MAINNET Futures...")
client = Client(API_KEY, API_SECRET)

# --- 4. UTILITIES ---

def get_binance_symbol(ticker):
    clean = ticker.replace('_', '').replace('/', '').upper()
    if not clean.endswith('USDT'):
        clean += 'USDT'
    return clean

def set_leverage(symbol):
    try:
        # 1. Set Leverage
        client.futures_change_leverage(symbol=symbol, leverage=LEVERAGE)
        
        # 2. Set Margin Type to ISOLATED (Safety)
        try:
            client.futures_change_margin_type(symbol=symbol, marginType='ISOLATED')
        except Exception as e:
            if "No need to change" not in str(e):
                pass 
                
    except Exception as e:
        print(f"!!! Failed to set leverage for {symbol}: {e}")

# PRECISION FIX
def get_quantity_precision(symbol):
    try:
        info = client.futures_exchange_info()
        for x in info['symbols']:
            if x['symbol'] == symbol:
                for f in x['filters']:
                    if f['filterType'] == 'LOT_SIZE':
                        step_size = float(f['stepSize'])
                        precision = int(round(-math.log(step_size, 10), 0))
                        return precision
        return 3 
    except:
        return 3

def calculate_quantity(symbol):
    try:
        price_info = client.futures_symbol_ticker(symbol=symbol)
        current_price = float(price_info['price'])
        
        # LOGIC: $5 Margin * 20x = $100 Position
        target_position_value = MARGIN_PER_TRADE * LEVERAGE
        
        raw_qty = target_position_value / current_price
        
        # USE REAL PRECISION
        precision = get_quantity_precision(symbol)
        qty = round(raw_qty, precision)
        
        if precision == 0: 
            qty = int(qty)
        
        return qty
    except Exception as e:
        print(f"!!! Math Error: {e}")
        return 0.0

# --- 5. INTELLIGENCE (INVOLIO) ---

def get_open_involio_trades(portfolio_id):
    url = "https://api.involio.com/v1_0/investments/get_investments"
    headers = {
        'authorization': INVOLIO_TOKEN,
        'content-type': 'application/json',
        'origin': 'https://involio.com',
        'user-agent': 'Mozilla/5.0'
    }
    payload = {
        "portfolioId": portfolio_id,
        "isOpen": True,
        "params": {"page": 1, "size": 20} 
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=10)
        if response.status_code == 200:
            return response.json()
        return None
    except Exception:
        return None

# --- 6. EXECUTION (OPENING) ---

def open_position(trade_id, ticker, is_long):
    symbol = get_binance_symbol(ticker)
    
    if len(active_bot_trades) >= MAX_OPEN_POSITIONS:
        return 

    print(f"\n>>> 🚨 NEW SIGNAL: {ticker} ({'LONG' if is_long else 'SHORT'})")
    
    set_leverage(symbol)
    
    qty = calculate_quantity(symbol)
    if qty == 0: return

    side = 'BUY' if is_long else 'SELL'
    
    try:
        print(f">>> 🚀 OPENING {side} {symbol} (Qty: {qty})...")
        
        client.futures_create_order(
            symbol=symbol,
            side=side,
            type='MARKET',
            quantity=qty
        )
        
        active_bot_trades[trade_id] = {
            'symbol': symbol,
            'side': side,
            'qty': qty
        }
        save_trades()
        print(f"✅ SUCCESS. Trade Locked.")
        
    except Exception as e:
        print(f"❌ OPEN FAILED: {e}")

# --- 7. EXECUTION (CLOSING) ---

def close_position(trade_id):
    if trade_id not in active_bot_trades: return
    
    trade_info = active_bot_trades[trade_id]
    symbol = trade_info['symbol']
    open_side = trade_info['side']
    qty = trade_info['qty']
    
    print(f"\n>>> 📉 CLOSING TRADE {trade_id} ({symbol})...")
    
    close_side = 'SELL' if open_side == 'BUY' else 'BUY'
    
    try:
        client.futures_create_order(
            symbol=symbol,
            side=close_side,
            type='MARKET',
            quantity=qty,
            reduceOnly=True
        )
        
        print(f"✅ CLOSED.")
        del active_bot_trades[trade_id]
        save_trades()
        
    except Exception as e:
        print(f"❌ CLOSE FAILED: {e}")

# --- 8. THE COMMANDER LOOP ---

def start_mainnet_bot():
    print(f">>> 🦅 BOT ONLINE. Margin: ${MARGIN_PER_TRADE} | Lev: {LEVERAGE}x")
    
    while True:
        scanned_trade_ids = set()
        scan_successful = True 

        # 1. SCANNING
        for pid in TARGET_PORTFOLIOS:
            print(f"> Scanning {pid[:6]}...", end="\r")
            
            data = get_open_involio_trades(pid)
            
            # SHIELD: If Involio API fails, do NOT panic sell
            if data is None:
                print(f"\n!!! API FAIL on {pid}. Skipping...")
                scan_successful = False
                continue 
            
            if 'investmentsTicker' in data:
                for trade in data['investmentsTicker']:
                    tid = trade['id']
                    scanned_trade_ids.add(tid)
                    
                    if tid not in active_bot_trades:
                        open_position(tid, trade['ticker'], trade['directionLong'])
            
            time.sleep(1) 

        # 2. CLEANUP (Only if scan was 100% healthy)
        if scan_successful:
            active_ids = list(active_bot_trades.keys())
            for trade_id in active_ids:
                if trade_id not in scanned_trade_ids:
                    close_position(trade_id)
        else:
            print("\n>>> 🛡️ SCAN INCOMPLETE. Holding positions.")

        time.sleep(10)

if __name__ == "__main__":
    start_mainnet_bot()