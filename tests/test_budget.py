import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from astrbot_plugin_chizuru.budget import (
    BudgetLedger,
    BudgetRefusal,
    BudgetRefused,
    EXTRACTION_STOP_RATIO,
    PriceTable,
    TokenPrice,
    TokenUsage,
    UsageKind,
)
from astrbot_plugin_chizuru.config import BudgetSettings

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "astrbot_plugin_chizuru"
MODEL = "deepseek-flash"
# 每百万 token 1 / 2：估算用量 1000 输入 + 100 输出 ⇒ 每次 0.0012
PRICE = TokenPrice(Decimal("1"), Decimal("2"))
ESTIMATE_COST = Decimal("0.0012")


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 17, 12, 0, 0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


def settings(**overrides) -> BudgetSettings:
    values = {
        "input_token_budget": 1000,
        "output_token_budget": 100,
        "daily_amount": 0.0,
        "monthly_amount": 0.0,
        "require_budget_for_extraction": True,
    }
    values.update(overrides)
    return BudgetSettings(**values)


def ledger(*, prices=None, clock=None, **overrides) -> BudgetLedger:
    return BudgetLedger(
        settings(**overrides),
        prices=PriceTable({MODEL: PRICE}) if prices is None else prices,
        clock=clock,
    )


class UnconfiguredAmountTests(unittest.TestCase):
    """B2：暂不设金额。此时抽取保持关闭，聊天不受金额限制。"""

    def test_chat_runs_without_amounts_and_only_tokens_are_tracked(self):
        book = ledger(prices=PriceTable())
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        book.settle(reservation, TokenUsage(100, 50))

        snapshot = book.snapshot()
        self.assertFalse(snapshot.configured)
        self.assertEqual(snapshot.day_tokens, TokenUsage(100, 50))
        self.assertIsNone(snapshot.day_amount)
        self.assertIsNone(snapshot.day_limit)
        self.assertFalse(snapshot.paused)

    def test_extraction_stays_off_until_budget_is_configured(self):
        book = ledger()
        self.assertFalse(book.extraction_allowed)
        with self.assertRaises(BudgetRefused) as caught:
            book.reserve(UsageKind.EXTRACTION, MODEL)
        self.assertEqual(caught.exception.reason, BudgetRefusal.EXTRACTION_DISABLED)
        self.assertFalse(book.snapshot().extraction_allowed)

    def test_the_requirement_can_be_relaxed_explicitly(self):
        book = ledger(require_budget_for_extraction=False, prices=PriceTable())
        self.assertTrue(book.extraction_allowed)
        book.reserve(UsageKind.EXTRACTION, MODEL)


class SettlementTests(unittest.TestCase):
    def test_usage_settles_the_amount_exactly(self):
        book = ledger(daily_amount=1.0, prices=PriceTable({MODEL: PRICE}))
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        self.assertEqual(reservation.estimated_cost, ESTIMATE_COST)
        book.settle(reservation, TokenUsage(1000, 100))

        snapshot = book.snapshot()
        self.assertEqual(snapshot.day_amount, ESTIMATE_COST)
        self.assertFalse(snapshot.day_estimated)
        self.assertEqual(snapshot.outstanding, 0)

    def test_missing_usage_is_estimated_not_zero(self):
        book = ledger(daily_amount=1.0)
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        book.settle(reservation, None)

        snapshot = book.snapshot()
        self.assertEqual(snapshot.day_tokens, TokenUsage(1000, 100))
        self.assertEqual(snapshot.day_amount, ESTIMATE_COST)
        self.assertTrue(snapshot.day_estimated)

    def test_explicit_cost_wins_over_the_price_table(self):
        book = ledger(daily_amount=1.0)
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        book.settle(reservation, TokenUsage(1000, 100), cost=Decimal("0.5"))
        self.assertEqual(book.snapshot().day_amount, Decimal("0.5"))

    def test_unknown_or_repeated_settlement_is_a_programming_error(self):
        book = ledger(daily_amount=1.0)
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        book.settle(reservation)
        with self.assertRaises(ValueError):
            book.settle(reservation)
        with self.assertRaises(ValueError):
            book.cancel(reservation)
        with self.assertRaises(ValueError):
            book.cancel(reservation)

    def test_invalid_inputs_are_rejected(self):
        book = ledger(daily_amount=1.0)
        for kind in ("chat", None):
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):
                    book.reserve(kind, MODEL)
        for model in ("", " deepseek-flash", None):
            with self.subTest(model=model):
                with self.assertRaises(ValueError):
                    book.reserve(UsageKind.CHAT, model)

        reservation = book.reserve(UsageKind.CHAT, MODEL)
        with self.assertRaises(ValueError):
            book.settle(reservation, TokenUsage(1, 1), cost=Decimal("-1"))
        book.settle(reservation, TokenUsage(1, 1))
        with self.assertRaises(ValueError):
            TokenUsage(-1, 0)
        with self.assertRaises(ValueError):
            TokenUsage(True, 0)
        with self.assertRaises(ValueError):
            TokenPrice(Decimal("-1"), Decimal("0"))
        with self.assertRaises(ValueError):
            TokenPrice(1.0, Decimal("0"))


class LimitTests(unittest.TestCase):
    def test_reserved_amount_counts_toward_the_limit(self):
        book = ledger(daily_amount=0.002)
        first = book.reserve(UsageKind.CHAT, MODEL)
        second = book.reserve(UsageKind.CHAT, MODEL)
        # 两次在途预留（0.0024）已达 0.002：第三次拒绝，而不是无限叠加。
        with self.assertRaises(BudgetRefused) as caught:
            book.reserve(UsageKind.CHAT, MODEL)
        self.assertEqual(caught.exception.reason, BudgetRefusal.LIMIT_EXHAUSTED)
        self.assertEqual(book.snapshot().outstanding, 2)

        # 释放预留后额度恢复。
        book.cancel(first)
        book.cancel(second)
        book.reserve(UsageKind.CHAT, MODEL)

    def test_a_single_last_task_may_cross_the_limit(self):
        """上限小于一次估算时仍放行一次：超出量不超过一次预留估算，随后立即停用。"""
        book = ledger(daily_amount=0.001)
        book.reserve(UsageKind.CHAT, MODEL)
        with self.assertRaises(BudgetRefused):
            book.reserve(UsageKind.CHAT, MODEL)

    def test_unknown_price_blocks_spending_a_configured_budget(self):
        book = ledger(daily_amount=1.0, prices=PriceTable())
        with self.assertRaises(BudgetRefused) as caught:
            book.reserve(UsageKind.CHAT, MODEL)
        self.assertEqual(caught.exception.reason, BudgetRefusal.PRICE_UNKNOWN)

    def test_exhausted_budget_pauses_new_work(self):
        book = ledger(daily_amount=0.5)
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        # 实际账单高于估算（价格变化/统计延迟）：按实际入账并如实显示。
        book.settle(reservation, TokenUsage(1000, 100), cost=Decimal("1.0"))
        snapshot = book.snapshot()
        self.assertEqual(snapshot.day_amount, Decimal("1.0"))
        self.assertTrue(snapshot.paused)
        with self.assertRaises(BudgetRefused) as caught:
            book.reserve(UsageKind.CHAT, MODEL)
        self.assertEqual(caught.exception.reason, BudgetRefusal.LIMIT_EXHAUSTED)

    def test_extraction_stops_before_chat(self):
        """抽取优先停用：抽取在 90% 即停，聊天到上限才停。"""
        book = ledger(daily_amount=0.01)
        first = book.reserve(UsageKind.CHAT, MODEL)
        book.settle(first, TokenUsage(1000, 100), cost=Decimal("0.009"))

        self.assertFalse(book.extraction_allowed)
        with self.assertRaises(BudgetRefused) as caught:
            book.reserve(UsageKind.EXTRACTION, MODEL)
        self.assertEqual(caught.exception.reason, BudgetRefusal.EXTRACTION_DISABLED)

        chat = book.reserve(UsageKind.CHAT, MODEL)
        book.settle(chat, TokenUsage(1000, 100), cost=Decimal("0.002"))
        self.assertTrue(book.snapshot().paused)
        with self.assertRaises(BudgetRefused) as caught:
            book.reserve(UsageKind.CHAT, MODEL)
        self.assertEqual(caught.exception.reason, BudgetRefusal.LIMIT_EXHAUSTED)

    def test_monthly_limit_is_enforced_too(self):
        book = ledger(monthly_amount=0.002)
        book.reserve(UsageKind.CHAT, MODEL)
        book.reserve(UsageKind.CHAT, MODEL)
        with self.assertRaises(BudgetRefused):
            book.reserve(UsageKind.CHAT, MODEL)

    def test_stop_ratio_is_a_reviewable_suggestion(self):
        self.assertEqual(EXTRACTION_STOP_RATIO, Decimal("0.9"))


class RolloverTests(unittest.TestCase):
    def test_day_and_month_aggregates_reset_lazily(self):
        clock = FakeClock()
        book = ledger(daily_amount=10.0, monthly_amount=100.0, clock=clock)
        book.settle(book.reserve(UsageKind.CHAT, MODEL), TokenUsage(1000, 100))
        self.assertEqual(book.snapshot().day_amount, ESTIMATE_COST)

        clock.advance(days=1)
        next_day = book.snapshot()
        self.assertEqual(next_day.day_tokens, TokenUsage())
        self.assertEqual(next_day.day_amount, Decimal(0))
        self.assertEqual(next_day.month_amount, ESTIMATE_COST)

        clock.advance(days=40)
        next_month = book.snapshot()
        self.assertEqual(next_month.month_tokens, TokenUsage())
        self.assertEqual(next_month.month_amount, Decimal(0))

    def test_in_flight_reservations_survive_rollover(self):
        clock = FakeClock()
        book = ledger(daily_amount=10.0, monthly_amount=100.0, clock=clock)
        reservation = book.reserve(UsageKind.CHAT, MODEL)
        clock.advance(days=1)
        self.assertEqual(book.snapshot().outstanding, 1)
        book.settle(reservation, TokenUsage(500, 50))
        self.assertEqual(book.snapshot().outstanding, 0)


class StructuralTests(unittest.TestCase):
    def test_price_table_has_no_fallback_price(self):
        """不硬编码价目：缺项就是未知，而不是默认价格。"""
        table = PriceTable()
        self.assertIsNone(table.cost(MODEL, TokenUsage(1000, 100)))
        self.assertFalse(table.configured)

    def test_snapshot_reports_whether_prices_are_configured(self):
        """S4-01：`千鹤 状态` 据此说明"已配金额但价格未知"（R20 的可见性）。"""
        self.assertFalse(ledger(prices=PriceTable()).snapshot().prices_configured)
        self.assertTrue(ledger(daily_amount=1.0).snapshot().prices_configured)

    def test_module_does_not_import_the_framework(self):
        text = (PLUGIN_ROOT / "budget.py").read_text()
        self.assertNotIn("import astrbot", text)
        self.assertNotIn("from astrbot", text)


class CachedPricingTests(unittest.TestCase):
    """缓存命中按独立单价计费（DeepSeek 前缀缓存：命中价约为未命中的 1/50）。"""

    def test_cost_splits_cached_and_uncached_input(self):
        """输入 1000（其中 900 命中）：未命中 100×1 + 命中 900×0.02 + 输出 100×2。"""
        price = TokenPrice(Decimal("1"), Decimal("2"), Decimal("0.02"))
        table = PriceTable({MODEL: price})
        usage = TokenUsage(1000, 100, 900)
        # 100*1 + 900*0.02 + 100*2 = 100 + 18 + 200 = 318 → 0.000318
        self.assertEqual(table.cost(MODEL, usage), Decimal("0.000318"))

    def test_cached_price_absent_falls_back_to_uncached(self):
        """未配置缓存价时保守回落（只会高估，不会低估超支）。"""
        table = PriceTable({MODEL: PRICE})
        self.assertEqual(table.cost(MODEL, TokenUsage(1000, 100, 900)), Decimal("0.0012"))

    def test_cached_tokens_reduce_cost_only_when_price_configured(self):
        """同一用量，配置缓存价后成本严格更低；不配置则不变。"""
        usage = TokenUsage(1000, 100, 900)
        without = PriceTable({MODEL: PRICE}).cost(MODEL, usage)
        with_cached = PriceTable({MODEL: TokenPrice(Decimal("1"), Decimal("2"), Decimal("0.02"))})
        self.assertLess(with_cached.cost(MODEL, usage), without)

    def test_uncached_input_tokens_is_derived(self):
        self.assertEqual(TokenUsage(1000, 100, 900).uncached_input_tokens, 100)
        self.assertEqual(TokenUsage(1000, 100, 0).uncached_input_tokens, 1000)
        self.assertEqual(TokenUsage(1000, 100, 1000).uncached_input_tokens, 0)

    def test_cached_cannot_exceed_input(self):
        """命中量是输入总量的一部分：超出即非法，防止负的未命中量把成本算低。"""
        with self.assertRaises(ValueError):
            TokenUsage(100, 10, 101)
        with self.assertRaises(ValueError):
            TokenUsage(-1, 0, 0)
        with self.assertRaises(ValueError):
            TokenUsage(100, 10, -1)

    def test_add_accumulates_cached_tokens(self):
        total = TokenUsage(100, 10, 50) + TokenUsage(200, 20, 150)
        self.assertEqual(total, TokenUsage(300, 30, 200))

    def test_cached_price_rejects_negative_and_non_decimal(self):
        with self.assertRaises(ValueError):
            TokenPrice(Decimal("1"), Decimal("2"), Decimal("-1"))
        with self.assertRaises(ValueError):
            TokenPrice(Decimal("1"), Decimal("2"), 0.02)

    def test_all_cached_input_is_not_free(self):
        """全命中时仍按缓存价计费，不因未命中量为 0 而变免费。"""
        table = PriceTable({MODEL: TokenPrice(Decimal("1"), Decimal("2"), Decimal("0.02"))})
        # 1000*0.02 + 100*2 = 20 + 200 = 220 → 0.00022
        self.assertEqual(table.cost(MODEL, TokenUsage(1000, 100, 1000)), Decimal("0.00022"))


if __name__ == "__main__":
    unittest.main()
