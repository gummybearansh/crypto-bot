import os
from binance.client import Client
from dotenv import load_dotenv

# Load keys
load_dotenv()
API_KEY = os.getenv('BINANCE_API_KEY')
API_SECRET = os.getenv('BINANCE_SECRET')

print(">>> 📡 Connecting to Binance Futures...")

try:
    # Connect
    client = Client(API_KEY, API_SECRET)
    
    # 1. Check Server Time (Basic Connectivity)
    server_time = client.get_server_time()
    print(f"✅ Connection Successful! Server Time: {server_time['serverTime']}")

    # 2. Check Futures Balance (Permission Check)
    # Note: If this fails, it means your keys don't have "Futures" permission enabled even for reading.
    print(">>> 💰 Checking Wallet...")
    futures_account = client.futures_account()
    
    # Find USDT balance
    usdt_balance = 0
    for asset in futures_account['assets']:
        if asset['asset'] == 'USDT':
            usdt_balance = float(asset['walletBalance'])
            break
            
    print(f"✅ Wallet Access Confirmed.")
    print(f">>> ACCOUNT BALANCE: ${usdt_balance:.2f} USDT")

    if usdt_balance < 20:
        print("⚠️ WARNING: Balance is low. Remember minimum trade requires ~$5 margin + fees.")
    else:
        print(">>> Ready for deployment.")

except Exception as e:
    print(f"❌ CONNECTION FAILED: {e}")
    print("Hint: Check if IP Restrictions are enabled on your key, or if 'Futures' is unchecked.")