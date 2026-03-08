#!/usr/bin/env python3
"""Check recent closed trades for pnl_pct calculation"""

import json

# Load portfolio
port = json.load(open('user_data/paper_portfolio.json'))

# Check recent closed trades
closed_trades = [t for t in port.get('trades', []) if 'pnl' in t][-7:]

print('=' * 80)
print('RECENT CLOSED TRADES - PnL% Check')
print('=' * 80)
print()
print(f"{'Pair':<12} {'Entry $':<12} {'Exit $':<12} {'PnL $':<12} {'PnL %':<12} {'Has %?':<8}")
print('-' * 80)

for t in closed_trades:
    pair = t.get('pair', 'N/A')
    entry = t.get('entry_price', 0)
    exit_price = t.get('price', 0)
    pnl = t.get('pnl', 0)
    pnl_pct = t.get('pnl_pct', None)
    has_pct = 'YES' if pnl_pct is not None else 'NO'
    pnl_pct_str = f'{pnl_pct:+.4f}%' if pnl_pct is not None else 'MISSING'
    
    print(f'{pair:<12} ${entry:<11.4f} ${exit_price:<11.4f} ${pnl:+11.4f} {pnl_pct_str:<12} {has_pct:<8}')

print()
print(f'Open positions: {len(port.get("positions", {}))}')
print()

# Calculate what pnl_pct SHOULD be for trades missing it
print('=' * 80)
print('RECALCULATED PnL% (for trades missing it)')
print('=' * 80)
print()

for t in closed_trades:
    if t.get('pnl_pct') is None:
        pair = t.get('pair', 'N/A')
        entry = t.get('entry_price', 0)
        exit_price = t.get('price', 0)
        pnl = t.get('pnl', 0)
        
        if entry > 0:
            # Recalculate based on direction
            side = t.get('side', '').lower()
            if side == 'sell':  # Closing a long
                calc_pct = ((exit_price - entry) / entry * 100)
            elif side == 'buy':  # Closing a short
                calc_pct = ((entry - exit_price) / entry * 100)
            else:
                calc_pct = 0
            
            print(f'{pair:<12} Entry ${entry:.4f} → Exit ${exit_price:.4f}')
            print(f'  → PnL ${pnl:+.4f} should be {calc_pct:+.4f}% (currently showing 0.00%)')
            print()
