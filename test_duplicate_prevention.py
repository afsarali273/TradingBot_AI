#!/usr/bin/env python3
"""Test duplicate position prevention logic"""

import sys
sys.path.insert(0, '/Users/afsarali/AI_POC/TradingBot')

from ui_server.main import _exec_paper_trade_direct

print('=' * 60)
print('TEST 1: Attempt duplicate BTC/USD long (should SKIP)')
print('=' * 60)
result1 = _exec_paper_trade_direct('BTC/USD', 'buy', 100.0)
print(f'Result: {result1}')
print()

print('=' * 60)
print('TEST 2: Attempt duplicate XRP/USD short (should SKIP)')
print('=' * 60)
result2 = _exec_paper_trade_direct('XRP/USD', 'sell', 100.0)
print(f'Result: {result2}')
print()

print('=' * 60)
print('TEST 3: New ETH/USD long (should SUCCEED)')
print('=' * 60)
result3 = _exec_paper_trade_direct('ETH/USD', 'buy', 50.0)
print(f'Result: {result3}')
print()

print('=' * 60)
print('SUMMARY')
print('=' * 60)
print(f'Test 1 (duplicate long): SKIPPED = {result1.get("skipped", False)}')
print(f'Test 2 (duplicate short): SKIPPED = {result2.get("skipped", False)}')
print(f'Test 3 (new position): SUCCESS = {result3.get("ok", False)}')
