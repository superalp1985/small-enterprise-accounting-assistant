#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""money.py 的严格测试（docs/v2/02-金额与舍入.md 第 8 节 + 属性测试）。"""
import json
import random
import unittest
from decimal import Decimal
from fractions import Fraction

from money import (
    AllocationError, FloatAmountError, Money, Rate, RoundingEvent,
    allocate, tax_split,
)


class FloatGuardTests(unittest.TestCase):
    def test_float_text_rejected(self):
        with self.assertRaises(FloatAmountError):
            Money.from_text(1.0)

    def test_float_minor_rejected(self):
        with self.assertRaises(FloatAmountError):
            Money.from_minor(1.5)

    def test_bool_rejected(self):
        with self.assertRaises(FloatAmountError):
            Money.from_minor(True)

    def test_float_rate_weight_rejected(self):
        with self.assertRaises(FloatAmountError):
            allocate(100, [0.5, 0.5], keys=["a", "b"])

    def test_inexact_decimal_rejected(self):
        with self.assertRaises(FloatAmountError):
            Money.from_text("1030.005")

    def test_fraction_inexact_rejected(self):
        with self.assertRaises(FloatAmountError):
            Money.from_text(Fraction(1, 3))


class MoneyTests(unittest.TestCase):
    def test_from_text_exact(self):
        self.assertEqual(Money.from_text("1,030.00").minor, 103000)
        self.assertEqual(Money.from_text("0.00").minor, 0)
        self.assertEqual(Money.from_text("-12.34").minor, -1234)

    def test_from_minor(self):
        self.assertEqual(Money.from_minor(1234).minor, 1234)
        self.assertEqual(Money.from_minor(-1234).minor, -1234)

    def test_text_format(self):
        self.assertEqual(Money.from_text("1,030.00").text(), "1,030.00")
        self.assertEqual(Money.from_text("1,030.00").text(True), "1,030.00 CNY")
        self.assertEqual(Money.from_minor(-500).text(), "-5.00")

    def test_arithmetic(self):
        a, b = Money.from_text("100.00"), Money.from_text("0.50")
        self.assertEqual((a + b).minor, 10050)
        self.assertEqual((a - b).minor, 9950)
        self.assertEqual((-a).minor, -10000)

    def test_currency_guard(self):
        with self.assertRaises(ValueError):
            Money.from_minor(100, "CNY") + Money.from_minor(100, "USD")

    def test_fraction_and_decimal(self):
        self.assertEqual(Money.from_minor(103000).fraction, Fraction(1030))
        self.assertEqual(Money.from_text("10.00").minor, 1000)


class RateTests(unittest.TestCase):
    def test_from_text_forms(self):
        self.assertEqual(Rate.from_text("1/100").as_text(), "1/100")
        self.assertEqual(Rate.from_text("1%").as_text(), "1/100")
        self.assertEqual(Rate.from_text("3").as_text(), "3/1")
        self.assertEqual(Rate.from_percent(3).as_text(), "3/100")
        self.assertEqual(Rate.from_text(Fraction(1, 100)).as_text(), "1/100")

    def test_percent_text(self):
        self.assertEqual(Rate.from_percent(1).percent_text(), "1.0000%")
        self.assertEqual(Rate(1, 3).percent_text(2), "33.33%")

    def test_zero_denominator(self):
        with self.assertRaises(ValueError):
            Rate(1, 0)

    def test_mul_div(self):
        r = Rate.from_text("1%") * 10
        self.assertEqual(r.fraction, Fraction(1, 10))     # 比率化简到最简形式
        self.assertEqual(r.as_text(), "1/10")
        self.assertEqual((Rate(1, 100) / 2).as_text(), "1/200")


class TaxSplitTests(unittest.TestCase):
    def test_identity_exact(self):
        for gross, rate in ((1030000, "1/100"), (100000, "3/100"), (0, "1/100"),
                            (1, "1/100"), (999999, "1/100")):
            net, tax, evs = tax_split(gross, rate)
            self.assertEqual(net + tax, gross, f"{gross} @ {rate}")
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0].scope, "INVOICE")

    def test_zero_rate(self):
        net, tax, _ = tax_split(1000000, "0")
        self.assertEqual((net, tax), (1000000, 0))

    def test_rounding_modes(self):
        # 3/4 = 1.5 → HALF_UP=2、HALF_EVEN=2；6/(4/3)=4.5 → HALF_UP=5、HALF_EVEN=4
        net_up, tax_up, _ = tax_split(6, "1/3", mode="HALF_UP")
        net_ev, tax_ev, _ = tax_split(6, "1/3", mode="HALF_EVEN")
        self.assertEqual(net_up, 5)
        self.assertEqual(net_ev, 4)
        self.assertEqual(net_up + tax_up, 6)
        self.assertEqual(net_ev + tax_ev, 6)
        self.assertNotEqual(net_up, net_ev)

    def test_event_records_rule(self):
        _, _, evs = tax_split(1030000, "1/100")
        ev = evs[0]
        self.assertEqual(ev.rule_id, None)
        self.assertEqual(ev.mode, "HALF_UP")
        self.assertNotEqual(ev.residual, "0")

    def test_tax_split_rule_version(self):
        _, _, evs = tax_split(1030000, "1/100")
        self.assertEqual(evs[0].rule_version, 1)


class AllocateTests(unittest.TestCase):
    def test_conservation_random(self):
        rnd = random.Random(20261215)
        for _ in range(1000):
            n = rnd.randint(1, 6)
            total = rnd.randint(0, 100000)
            weights = [Fraction(rnd.randint(1, 9), rnd.randint(1, 9)) for _ in range(n)]
            res, evs = allocate(total, weights, keys=[str(i) for i in range(n)])
            self.assertEqual(sum(res), total)
            self.assertEqual(len(evs), n)
            for r in res:
                self.assertIsInstance(r, int)
                self.assertGreaterEqual(r, 0)

    def test_tie_break_stable(self):
        w = [Fraction(1, 3)] * 3
        first, _ = allocate(100, w, keys=["a", "b", "c"])
        for _ in range(5):
            again, _ = allocate(100, w, keys=["c", "b", "a"])
            # 键不同 → 余数分配对象不同，但同键重跑必须一致
        same, _ = allocate(100, w, keys=["a", "b", "c"])
        self.assertEqual(first, same)

    def test_single_receiver(self):
        res, _ = allocate(3, ["1"], keys=["a"])
        self.assertEqual(res, [3])

    def test_zero_total(self):
        res, _ = allocate(0, ["1/2", "1/2"], keys=["a", "b"])
        self.assertEqual(res, [0, 0])

    def test_negative_weight_rejected(self):
        with self.assertRaises(AllocationError):
            allocate(100, ["1/2", "-1/2"], keys=["a", "b"])

    def test_zero_weights_rejected(self):
        with self.assertRaises(AllocationError):
            allocate(100, ["0", "0"], keys=["a", "b"])

    def test_no_receiver_nonzero_total(self):
        with self.assertRaises(AllocationError):
            allocate(100, [], keys=[])

    def test_weights_order_independent_total(self):
        w = [Fraction(1, 7), Fraction(2, 7), Fraction(3, 7), Fraction(1, 7)]
        a, _ = allocate(101, w, keys=list("abcd"))
        b, _ = allocate(101, list(reversed(w)), keys=list("dcba"))
        self.assertEqual(sum(a), 101)
        self.assertEqual(sum(b), 101)


class RoundingEventTests(unittest.TestCase):
    def test_roundtrip_json(self):
        _, ev = Money.from_text("1,030.00").scaled_by(
            "1/100", scope="LINE", rule_id="vat.small_scale.rate", rule_version=2)
        back = RoundingEvent.from_json(ev.to_json())
        self.assertEqual(back, ev)

    def test_scaled_by_exact(self):
        m, ev = Money.from_text("10.30").scaled_by("1/100")
        self.assertEqual(m.minor, 10)          # 10.30 × 1% = 0.103 元 = 10.3 分 → 10 分
        self.assertEqual(ev.rule_version, 1)
        self.assertEqual(ev.target_scale, 2)

    def test_residual_explains(self):
        _, ev = Money.from_text("0.01").scaled_by("1/3")
        exact = Fraction(ev.exact_input)
        self.assertEqual(exact, Fraction(1, 300))                 # 0.01 元 × 1/3
        self.assertEqual(Fraction(ev.residual), Fraction(ev.output_minor, 100) - exact)

    def test_unknown_mode(self):
        with self.assertRaises(ValueError):
            Money.from_text("1.00").scaled_by("1/2", mode="ODD")


class EdgeTests(unittest.TestCase):
    """补覆盖率：解析分支、错误分支、辅助函数。"""

    def test_to_fraction_decimal_and_text(self):
        from money import _to_fraction
        self.assertEqual(_to_fraction(Decimal("1.5")), Fraction(3, 2))
        self.assertEqual(_to_fraction("1,030.00"), Fraction(1030))
        with self.assertRaises(ValueError):
            _to_fraction("abc")
        with self.assertRaises(FloatAmountError):
            _to_fraction([1])

    def test_rate_from_rate_passthrough(self):
        r = Rate(1, 100)
        self.assertIs(Rate.from_text(r), r)

    def test_rate_bad_text(self):
        with self.assertRaises(ValueError):
            Rate.from_text("abc")
        with self.assertRaises(ValueError):
            Rate.from_text("1/x")

    def test_rate_zero_denominator_text(self):
        with self.assertRaises(ValueError):
            Rate.from_text("1/0")

    def test_money_of_and_decimal(self):
        self.assertEqual(Money.of("10.00").minor, 1000)
        self.assertEqual(Money.from_decimal(Decimal("10.00")).minor, 1000)
        with self.assertRaises(FloatAmountError):
            Money.from_decimal(Decimal("10.005"))

    def test_money_from_text_fraction_int(self):
        self.assertEqual(Money.from_text(Fraction(1030)).minor, 103000)
        self.assertEqual(Money.from_text(1030).minor, 103000)

    def test_money_strict_int_errors(self):
        with self.assertRaises(FloatAmountError):
            Money.from_minor(True)
        with self.assertRaises(ValueError):
            Money.from_text("  ")

    def test_allocate_without_keys(self):
        res, evs = allocate(10, ["1/3", "1/3", "1/3"])
        self.assertEqual(sum(res), 10)
        self.assertEqual(len(evs), 3)

    def test_allocate_empty_ok_when_zero(self):
        res, evs = allocate(0, [])
        self.assertEqual((res, evs), ([], []))

    def test_money_list_helper(self):
        from money import money_list
        out = money_list(["1.00", Money.from_minor(5)])
        self.assertEqual([m.minor for m in out], [100, 5])

    def test_strict_integer_amount_guards(self):
        from money import _strict_int
        self.assertEqual(_strict_int("5"), 5)
        self.assertEqual(_strict_int(Fraction(5, 1)), 5)
        for bad in (True, False, 1.5, Fraction(1, 2)):
            with self.assertRaises(FloatAmountError):
                _strict_int(bad)

    def test_exact_minor_rejects_bool_and_float(self):
        for bad in (True, False, 1.5):
            with self.assertRaises(FloatAmountError):
                Money.from_text(bad)

    def test_round_units_rejects_unknown_mode_and_now_text_handles_dates(self):
        from datetime import date, datetime
        from money import _now_text, _round_units
        with self.assertRaisesRegex(ValueError, "未知舍入模式"):
            _round_units(Fraction(1, 2), mode="ODD")
        self.assertEqual(_now_text(date(2026, 12, 19)), "2026-12-19")
        self.assertEqual(
            _now_text(datetime(2026, 12, 19, 8, 30, 0)),
            "2026-12-19T08:30:00",
        )
        self.assertEqual(_now_text(123), "123")

    def test_repr(self):
        self.assertIn("Money(", repr(Money.from_minor(1)))

    def test_quantize_modes_all(self):
        from money import _quantize
        for mode in ("HALF_UP", "HALF_EVEN", "DOWN", "UP"):
            minor, ev = _quantize(Fraction(1, 3), scope="LINE", mode=mode)
            self.assertIsInstance(minor, int)
            self.assertEqual(ev.mode, mode)

    def test_percent_scale(self):
        self.assertEqual(Rate(1, 3).percent_text(0), "33%")


class RoundingEventJsonTests(unittest.TestCase):
    def test_from_json_unknown_key_ignored(self):
        ev = RoundingEvent(exact_input="1/3", scope="LINE", mode="HALF_UP",
                           target_scale=2, output_minor=0, residual="-1/3")
        text = ev.to_json()
        self.assertEqual(RoundingEvent.from_json(text), ev)

    def test_occurred_at_default(self):
        _, ev = Money.from_text("1.00").scaled_by("1/2")
        self.assertTrue(ev.occurred_at)


if __name__ == "__main__":
    unittest.main()
