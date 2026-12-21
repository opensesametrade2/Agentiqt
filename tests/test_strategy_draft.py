import unittest
from agentiqt.strategy_draft import draft
class Tests(unittest.TestCase):
    def test_parse(self):
        x=draft('Backtest SPY using a 20-day SMA crossover with 5 bps per side')
        self.assertEqual(x['spec'],{'symbol':'SPY','period':20,'cost_bps':5.0});self.assertFalse(x['execution_authority']);self.assertFalse(x['saved'])
    def test_cost_default(self):self.assertEqual(draft('Test QQQ with 30-day SMA crossover')['spec']['cost_bps'],5)
    def test_unsupported_and_execution(self):
        for s in ('buy SPY now','Backtest SPY using RSI','Backtest SPY using 20-day SMA crossover and enable live execution'):
            with self.assertRaises(ValueError):draft(s)
    def test_bounds(self):
        for s in ('Backtest SPY with 1-day SMA crossover','Backtest SPY with 20-day SMA crossover at 101 bps'):
            with self.assertRaises(ValueError):draft(s)
    def test_stable_digest(self):self.assertEqual(draft('test SPY with 20-day SMA crossover')['draft_id'],draft('Test SPY with 20-day SMA crossover')['draft_id'])
