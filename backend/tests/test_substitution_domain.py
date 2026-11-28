"""换料领域逻辑测试：风险口径、配方筛选、配料优化与重配。

直接以 unittest 运行，不依赖网络或数据库：
    PYTHONDONTWRITEBYTECODE=1 python -m tests.test_substitution_domain -v
"""

import itertools
import random
import unittest
from math import fsum

from src.domain.fixtures import demo_rows
from src.domain.settings import FEATURES
from src.domain.substitution import (
    DEFAULT_STOCK,
    Allocation,
    Formula,
    PieceCandidates,
    Stock,
    build_candidates,
    formula_key,
    freeze_book,
    plan_allocation,
    reconfigure,
)


def brute_force(pieces, stock_levels):
    """枚举每件“换/不换/选哪个配方”，返回件数最多、同数风险和最低的清单。"""

    best = None
    for combo in itertools.product(*[[None, *p.formulas] for p in pieces]):
        levels = dict(stock_levels)
        feasible = True
        for chosen in combo:
            if chosen is None:
                continue
            plate = ("plate_code", chosen.plate_code)
            ink = ("ink_code", chosen.ink_code)
            if levels.get(plate, 0) < 1 or levels.get(ink, 0) < 1:
                feasible = False
                break
            levels[plate] -= 1
            levels[ink] -= 1
        if not feasible:
            continue
        allocation = Allocation({f.piece_id: f for f in combo if f})
        score = (allocation.piece_count, -allocation.risk_sum)
        if best is None or score > best[0]:
            best = (score, allocation)
    return best[1]


def random_case(rng, allow_signature=0.45):
    n = rng.randint(1, 5)
    plates = [f"P{i}" for i in range(rng.randint(1, 3))]
    inks = [f"I{i}" for i in range(rng.randint(1, 3))]
    pieces = []
    for i in range(n):
        pid = f"W{i:02d}"
        forms = []
        for plate in plates:
            for ink in inks:
                if rng.random() < allow_signature:
                    forms.append(Formula(
                        pid, "B", "PX", "IX", plate, ink,
                        rng.uniform(0.05, 0.4), rng.uniform(0.05, 0.4),
                        0.9, rng.uniform(0.1, 0.49), 0.5,
                    ))
        forms.sort(key=lambda f: (f.risk, f.plate_code, f.ink_code))
        pieces.append(PieceCandidates(pid, "B", "PX", "IX", 0.9, tuple(forms)))
    levels = {**{("plate_code", p): rng.randint(0, n) for p in plates},
              **{("ink_code", i): rng.randint(0, n) for i in inks}}
    return pieces, levels


class FrozenBookTests(unittest.TestCase):
    def setUp(self):
        self.rows = demo_rows()
        self.book = freeze_book(self.rows, 8.0)

    def test_prior_matches_frozen_history_rate(self):
        # 与编码册 BUSINESS.md 口径一致：108 件历史的冻结返印率。
        self.assertAlmostEqual(self.book.prior, 41 / 108, places=12)
        self.assertAlmostEqual(self.book.prior, 0.3796296, places=6)

    def test_unknown_categories_fall_back_to_prior(self):
        # DP-N72、INK-GRY 对历史是未见类别，编码回退到冻结返印率。
        self.assertEqual(self.book.support("plate_code", "DP-N72"), 0)
        self.assertEqual(self.book.rate("plate_code", "DP-N72"), self.book.prior)
        self.assertEqual(self.book.rate("ink_code", "INK-GRY"), self.book.prior)

    def test_formula_risk_is_mean_of_two_encodings(self):
        risk = self.book.formula_risk("DP-24", "INK-BLU")
        self.assertAlmostEqual(
            risk,
            (self.book.rate("plate_code", "DP-24")
             + self.book.rate("ink_code", "INK-BLU")) / 2,
        )

    def test_holdout_labels_do_not_enter_frozen_table(self):
        # DP-N72 虽在留出出现，对待检仍按历史未见处理。
        self.assertNotIn(("plate_code", "DP-N72"), self.book.codes)


class CandidateFilterTests(unittest.TestCase):
    def setUp(self):
        self.rows = demo_rows()
        self.book = freeze_book(self.rows, 8.0)
        inventory = {}
        for row in self.rows:
            for feature in FEATURES:
                inventory[(feature, row[feature])] = DEFAULT_STOCK
        self.inventory = inventory
        self.pieces = build_candidates(self.rows, self.book, 0.5, inventory)

    def test_every_candidate_strictly_below_original_and_threshold(self):
        for piece in self.pieces:
            for formula in piece.formulas:
                self.assertLess(formula.risk, piece.original_risk)
                self.assertLess(formula.risk, 0.5)
                self.assertTrue(formula.eligible)

    def test_original_signature_excluded(self):
        for piece in self.pieces:
            self.assertFalse(
                any(f.plate_code == piece.original_plate
                    and f.ink_code == piece.original_ink
                    for f in piece.formulas)
            )

    def test_candidates_sorted_by_risk_then_code(self):
        for piece in self.pieces:
            keys = [(f.risk, f.plate_code, f.ink_code) for f in piece.formulas]
            self.assertEqual(keys, sorted(keys))

    def test_threshold_change_shrinks_candidate_set(self):
        stricter = build_candidates(self.rows, self.book, 0.3, self.inventory)
        before = sum(len(p.formulas) for p in self.pieces)
        after = sum(len(p.formulas) for p in stricter)
        self.assertLess(after, before)
        for piece in stricter:
            self.assertTrue(all(f.risk < 0.3 for f in piece.formulas))

    def test_all_pending_pieces_present(self):
        pending = [r for r in self.rows if r["split"] == "pending"]
        self.assertEqual(len(self.pieces), len(pending))
        self.assertEqual(
            {p.piece_id for p in self.pieces},
            {r["id"] for r in pending},
        )


class AllocationOptimizerTests(unittest.TestCase):
    def test_matches_brute_force_on_many_random_cases(self):
        rng = random.Random(251126)
        for _ in range(500):
            pieces, levels = random_case(rng)
            got = plan_allocation(pieces, Stock(dict(levels)))
            expected = brute_force(pieces, levels)
            self.assertEqual(got.piece_count, expected.piece_count)
            self.assertAlmostEqual(got.risk_sum, expected.risk_sum, places=9)

    def test_never_exceeds_stock_and_uses_piece_formulas(self):
        rng = random.Random(7)
        for _ in range(100):
            pieces, levels = random_case(rng, allow_signature=0.6)
            allocation = plan_allocation(pieces, Stock(dict(levels)))
            used = {}
            by_piece = {p.piece_id: p for p in pieces}
            for formula in allocation.ordered():
                used[("plate_code", formula.plate_code)] = (
                    used.get(("plate_code", formula.plate_code), 0) + 1)
                used[("ink_code", formula.ink_code)] = (
                    used.get(("ink_code", formula.ink_code), 0) + 1)
                self.assertIn(
                    formula_key(formula),
                    [formula_key(f) for f in by_piece[formula.piece_id].formulas],
                )
            for key, amount in levels.items():
                self.assertLessEqual(used.get(key, 0), amount)

    def test_demo_scale_covers_more_pieces_under_rich_stock(self):
        rows = demo_rows()
        book = freeze_book(rows, 8.0)
        inventory = {}
        for row in rows:
            for feature in FEATURES:
                inventory[(feature, row[feature])] = DEFAULT_STOCK
        pieces = build_candidates(rows, book, 0.5, inventory)
        allocation = plan_allocation(pieces, Stock(dict(inventory)))
        # 24 件待检，受单一印版库存（12 件）约束至少可换 12 件以上。
        self.assertGreaterEqual(allocation.piece_count, 12)
        self.assertLessEqual(allocation.piece_count, len(pieces))

    def test_empty_inputs(self):
        self.assertEqual(plan_allocation([], Stock({})).piece_count, 0)
        no_choice = [PieceCandidates("W", "B", "P", "I", 0.9, ())]
        self.assertEqual(plan_allocation(no_choice, Stock({})).piece_count, 0)

    def test_tie_break_prefers_lower_risk_sum(self):
        # 两件只能二选一覆盖时，选风险更低的那件，件数相同但风险和更低。
        f1 = Formula("W1", "B", "PX", "IX", "P1", "I1", 0.2, 0.2, 0.9, 0.2, 0.5)
        f2 = Formula("W2", "B", "PX", "IX", "P1", "I1", 0.4, 0.4, 0.9, 0.4, 0.5)
        pieces = [
            PieceCandidates("W1", "B", "PX", "IX", 0.9, (f1,)),
            PieceCandidates("W2", "B", "PX", "IX", 0.9, (f2,)),
        ]
        stock = Stock({("plate_code", "P1"): 1, ("ink_code", "I1"): 1})
        allocation = plan_allocation(pieces, stock)
        self.assertEqual(allocation.piece_count, 1)
        self.assertEqual(allocation.ordered()[0].piece_id, "W1")


class ReconfigureTests(unittest.TestCase):
    def test_reconfigure_uses_only_signed_formulas(self):
        rng = random.Random(99)
        for _ in range(200):
            pieces, levels = random_case(rng, allow_signature=0.5)
            signed = {}
            for piece in pieces:
                if piece.formulas and rng.random() < 0.7:
                    signed[piece.piece_id] = rng.choice(piece.formulas)
            allocation = reconfigure(pieces, signed, Stock(dict(levels)))
            for formula in allocation.ordered():
                approved = signed[formula.piece_id]
                self.assertEqual(formula.plate_code, approved.plate_code)
                self.assertEqual(formula.ink_code, approved.ink_code)

    def test_reconfigure_matches_brute_force_on_signed_only(self):
        rng = random.Random(123)
        for _ in range(200):
            pieces, levels = random_case(rng)
            signed = {}
            for piece in pieces:
                if piece.formulas and rng.random() < 0.7:
                    signed[piece.piece_id] = rng.choice(piece.formulas)
            limited = [
                PieceCandidates(
                    p.piece_id, p.batch_id, p.original_plate, p.original_ink,
                    p.original_risk,
                    (signed[p.piece_id],) if p.piece_id in signed else (),
                )
                for p in pieces
            ]
            got = reconfigure(pieces, signed, Stock(dict(levels)))
            expected = brute_force(limited, levels)
            self.assertEqual(got.piece_count, expected.piece_count)
            self.assertAlmostEqual(got.risk_sum, expected.risk_sum, places=9)

    def test_unsigned_pieces_are_never_allocated(self):
        f = Formula("W1", "B", "PX", "IX", "P1", "I1", 0.2, 0.2, 0.9, 0.2, 0.5)
        pieces = [
            PieceCandidates("W1", "B", "PX", "IX", 0.9, (f,)),
            PieceCandidates("W2", "B", "PX", "IX", 0.9, (f,)),
        ]
        # 只签准 W1；即使库存充足，W2 也不得进入重配清单。
        allocation = reconfigure(
            pieces, {"W1": f},
            Stock({("plate_code", "P1"): 5, ("ink_code", "I1"): 5}),
        )
        self.assertEqual([f.piece_id for f in allocation.ordered()], ["W1"])

    def test_signed_formula_honored_even_when_absent_from_current_candidates(self):
        # 签准配方已不在当前候选列表（如库存收缩导致候选重建）时仍然有效，
        # 库存够就必须能被重配选中，库存不够则自然跳过。
        signed = Formula("W1", "B", "PX", "IX", "P9", "I9", 0.2, 0.2, 0.9, 0.2, 0.5)
        pieces = [PieceCandidates("W1", "B", "PX", "IX", 0.9, ())]
        rich = Stock({("plate_code", "P9"): 2, ("ink_code", "I9"): 2})
        allocation = reconfigure(pieces, {"W1": signed}, rich)
        self.assertEqual(allocation.piece_count, 1)
        self.assertEqual(allocation.ordered()[0].plate_code, "P9")

        poor = Stock({("plate_code", "P9"): 0, ("ink_code", "I9"): 0})
        self.assertEqual(reconfigure(pieces, {"W1": signed}, poor).piece_count, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
