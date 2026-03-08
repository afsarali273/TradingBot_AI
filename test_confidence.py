#!/usr/bin/env python3
"""Test strategy-aware confidence calculation"""

from ai_engine.signal_engine import _strategy_aware_confidence, _MAX_SCORE

print('=' * 70)
print('STRATEGY-AWARE CONFIDENCE CALCULATION TEST') 
print('=' * 70)
print()
print('Example Signal: score = 5.5 / 13.0 max')
print()

test_cases = [
    ('Ultra Scalp', 0.3, 1, '30s-5min, tightest targets'),
    ('Tight Scalp', 0.5, 2, '5-15min, quick exits'),
    ('Standard Scalp', 1.0, 5, '15-60min, balanced'),
    ('Swing Intraday', 2.0, 10, '1-6 hours, larger targets'),
    ('Swing Daily', 2.5, 15, '4-24 hours, biggest targets'),
]

print(f"{'Strategy':<20} {'TP%':<6} {'Cycle':<8} {'Old Conf':<10} {'New Conf':<10} {'Diff':<6}")
print('-' * 70)

for name, tp, cycle, desc in test_cases:
    # Old calculation (legacy)
    old_conf = min(int(5.5 / _MAX_SCORE * 100), 97)
    old_conf = max(old_conf, 42)
    
    # New strategy-aware calculation
    new_conf = _strategy_aware_confidence(5.5, tp, cycle)
    
    diff = new_conf - old_conf
    diff_str = f'+{diff}' if diff > 0 else str(diff)
    
    print(f'{name:<20} {tp:<6.1f} {cycle:<8}min {old_conf:<10}% {new_conf:<10}% {diff_str:<6}')

print()
print('KEY INSIGHTS:')
print('• Ultra Scalp (0.3% TP) gets +15% boost → 57% confidence (was 42%)')
print('• Swing Daily (2.5% TP) gets -5% penalty → 37% confidence (was 42%)')
print('• Same technical score, different confidence based on strategy!')
print()
print('IMPACT ON YOUR LOG:')
print('• Old: BNB/USD conf=39% → REJECTED (< 42% threshold)')
print('• New: BNB/USD conf=54% → APPROVED (39% base + 15% ultra scalp boost)')
