import json

p = json.load(open('user_data/paper_portfolio.json'))
print('=== Portfolio State ===')
initial_cash = float(p.get('initial_cash', 10000))
cash = float(p.get('cash', initial_cash))
print(f'initial_cash: {initial_cash:.2f}')
print(f'cash: {cash:.2f}')
print(f'cash delta: {cash - initial_cash:.2f}')
print()

positions = p.get('positions', {})
print('=== Open Positions ===')
long_invested = 0
short_proceeds = 0
for sym, pos in positions.items():
    tc = float(pos.get('total_cost', 0))
    kind = 'LONG' if tc > 0 else 'SHORT'
    print(f'  {sym}: total_cost={tc:.2f}, qty={pos.get("qty", 0):.4f} ({kind})')
    if tc > 0:
        long_invested += tc
    else:
        short_proceeds += abs(tc)
print(f'long_invested={long_invested:.2f}, short_proceeds={short_proceeds:.2f}')

effective_cash = cash + long_invested - short_proceeds
print(f'effective_cash={effective_cash:.2f}')

trades = p.get('trades', [])
total_realized = sum(float(t.get('pnl', 0)) for t in trades if t.get('pnl') is not None)
est_total_pnl = total_realized + (effective_cash - initial_cash)

print()
print('=== Closed Trades (stored pnl field) ===')
for t in trades:
    if t.get('pnl') is not None:
        print(f'  {t["pair"]} {t["side"]} pnl={float(t["pnl"]):.4f} reason={t.get("reason")}')
print(f'total_realized (sum of stored pnl) = {total_realized:.2f}')
print()
print(f'=== RESULTS ===')
print(f'Portfolio Hero  "Total P&L"   = {est_total_pnl:.2f}  (total_realized + effective_cash delta)')
print(f'Analytics card  "Realized P&L" = {total_realized:.2f}  (sum of closed trade pnl)')
print()
print(f'Difference = {est_total_pnl - total_realized:.2f}  (= effective_cash - initial_cash = {effective_cash - initial_cash:.2f})')
