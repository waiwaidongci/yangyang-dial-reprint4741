"""返印组换料领域逻辑：配方风险、按件签准、配料清单与并发领料。

风险口径与编码册保持一致：冻结印版/油墨编码由全量历史拟合，未见类别回退到
冻结历史返印率。配方风险为印版编码与油墨编码的算术平均，全程使用舍入前的
浮点值比较，仅在出表时保留六位小数。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import fsum

from .encoding import History, fit_history, smoothed_rate

PLATE_FIELD = "plate_code"
INK_FIELD = "ink_code"
# 演示库存：每个有库存的印版/油墨编号初始可用件数。
DEFAULT_STOCK = 12
# 分支限界的备忘录规模上限，超出后退化为贪心，避免异常台账拖垮接口。
SEARCH_NODE_LIMIT = 200_000


@dataclass(frozen=True)
class FrozenCode:
    """冻结编码表中的单个类别编码（舍入前数值）。"""

    feature: str
    code: str
    rate: float
    support: int


@dataclass(frozen=True)
class FrozenBook:
    """由全量历史拟合的冻结编码表，待检与换料共用同一套表。"""

    prior: float
    weight: float
    codes: Mapping[tuple[str, str], FrozenCode]

    def rate(self, feature: str, code: str) -> float:
        found = self.codes.get((feature, code))
        return self.prior if found is None else found.rate

    def support(self, feature: str, code: str) -> int:
        found = self.codes.get((feature, code))
        return 0 if found is None else found.support

    def formula_risk(self, plate_code: str, ink_code: str) -> float:
        return (self.rate(PLATE_FIELD, plate_code) + self.rate(INK_FIELD, ink_code)) / 2


@dataclass(frozen=True)
class Formula:
    """一件待检首件的可换配方候选。"""

    piece_id: str
    batch_id: str
    original_plate: str
    original_ink: str
    plate_code: str
    ink_code: str
    plate_rate: float
    ink_rate: float
    original_risk: float
    risk: float
    review_threshold: float

    @property
    def eligible(self) -> bool:
        # 严格低于原件风险，且严格低于复核线（均按舍入前数值判断）。
        return self.risk < self.original_risk and self.risk < self.review_threshold


@dataclass(frozen=True)
class PieceCandidates:
    piece_id: str
    batch_id: str
    original_plate: str
    original_ink: str
    original_risk: float
    formulas: tuple[Formula, ...]


@dataclass
class Stock:
    """按类别编号记录的可用库存，领料时逐件扣减。"""

    levels: dict[tuple[str, str], int]

    @classmethod
    def from_levels(cls, levels: Mapping[tuple[str, str], int]) -> "Stock":
        return cls({key: int(amount) for key, amount in levels.items() if int(amount) > 0})

    def available(self, feature: str, code: str) -> int:
        return self.levels.get((feature, code), 0)

    def can_cover(self, formula: Formula) -> bool:
        return (self.available(PLATE_FIELD, formula.plate_code) >= 1
                and self.available(INK_FIELD, formula.ink_code) >= 1)

    def deduct(self, formula: Formula) -> None:
        plate_key = (PLATE_FIELD, formula.plate_code)
        ink_key = (INK_FIELD, formula.ink_code)
        if self.levels.get(plate_key, 0) < 1 or self.levels.get(ink_key, 0) < 1:
            raise RuntimeError("库存不足，无法扣料")
        self.levels[plate_key] -= 1
        self.levels[ink_key] -= 1

    def snapshot(self) -> dict[tuple[str, str], int]:
        return dict(self.levels)


def freeze_book(rows: list[dict], weight: float) -> FrozenBook:
    """从全量历史拟合冻结编码表；待检/留出标签不参与。"""

    train = [row for row in rows if row["split"] == "train"]
    if not train:
        raise ValueError("缺少历史拟合记录，无法冻结换料编码表。")
    history: History = fit_history(train)
    codes: dict[tuple[str, str], FrozenCode] = {}
    for (feature, code), count in history.categories.items():
        codes[(feature, code)] = FrozenCode(
            feature, code, smoothed_rate(count, history.prior, weight), count.rows
        )
    return FrozenBook(history.prior, weight, codes)


def pending_pieces(rows: list[dict]) -> list[dict]:
    return sorted((row for row in rows if row["split"] == "pending"), key=lambda row: row["id"])


def build_candidates(
    rows: list[dict],
    book: FrozenBook,
    review_threshold: float,
    inventory_codes: Mapping[tuple[str, str], int],
) -> list[PieceCandidates]:
    """为每件待检首件枚举库存中可供应的全部配方，并按规则筛选。

    原件自身（原印版+原油墨）不构成换料配方；仅保留风险严格低于原件且严格
    低于复核线的候选。候选按风险升序、编号升序排列，便于签准与配料稳定输出。
    """

    plates = sorted(code for feature, code in inventory_codes if feature == PLATE_FIELD)
    inks = sorted(code for feature, code in inventory_codes if feature == INK_FIELD)
    result = []
    for piece in pending_pieces(rows):
        original_plate = piece[PLATE_FIELD]
        original_ink = piece[INK_FIELD]
        original_risk = book.formula_risk(original_plate, original_ink)
        formulas = []
        for plate in plates:
            plate_rate = book.rate(PLATE_FIELD, plate)
            for ink in inks:
                if plate == original_plate and ink == original_ink:
                    continue
                formula = Formula(
                    piece_id=piece["id"],
                    batch_id=piece["batch_id"],
                    original_plate=original_plate,
                    original_ink=original_ink,
                    plate_code=plate,
                    ink_code=ink,
                    plate_rate=plate_rate,
                    ink_rate=book.rate(INK_FIELD, ink),
                    original_risk=original_risk,
                    risk=(plate_rate + book.rate(INK_FIELD, ink)) / 2,
                    review_threshold=review_threshold,
                )
                if formula.eligible:
                    formulas.append(formula)
        formulas.sort(key=lambda item: (item.risk, item.plate_code, item.ink_code))
        result.append(PieceCandidates(
            piece_id=piece["id"],
            batch_id=piece["batch_id"],
            original_plate=original_plate,
            original_ink=original_ink,
            original_risk=original_risk,
            formulas=tuple(formulas),
        ))
    return result


@dataclass
class Allocation:
    """一份配料清单：每件首件至多一个已签配方，两类料按库存可覆盖。"""

    selections: Mapping[str, Formula] = field(default_factory=dict)

    @property
    def piece_count(self) -> int:
        return len(self.selections)

    @property
    def risk_sum(self) -> float:
        return fsum(formula.risk for formula in self.selections.values())

    def ordered(self) -> list[Formula]:
        return [self.selections[piece_id] for piece_id in sorted(self.selections)]


def _greedy_allocation(pieces: list[PieceCandidates], stock: Stock) -> Allocation:
    """可行解基线：逐件尝试最低风险候选，失败的件跳过但不阻断后续件。

    它不保证最优，只保证库存可行，供搜索规模超限时兜底。
    """

    allocation = Allocation({})
    for piece in pieces:
        for formula in piece.formulas:  # 已按风险升序
            if stock.can_cover(formula):
                allocation.selections[piece.piece_id] = formula
                stock.deduct(formula)
                break
    return allocation


def _stock_key(levels: Mapping[tuple[str, str], int]) -> tuple[tuple[str, str, int], ...]:
    """库存快照的不可变键；零库存编号必须保留，否则不同状态会撞键。"""

    return tuple(sorted((feature, code, amount)
                        for (feature, code), amount in levels.items()))


def _key_levels(key: tuple[tuple[str, str, int], ...]) -> dict[tuple[str, str], int]:
    return {(feature, code): amount for feature, code, amount in key}


def plan_allocation(pieces: list[PieceCandidates], stock: Stock) -> Allocation:
    """求换料件数最多的配料清单；同数取换后风险之和最低。

    两件库存资源（印版、油墨）各按编号独立计数。搜索全程传递不可变库存
    快照，备忘录按 (件序号, 库存快照) 缓存后缀最优 (件数, 风险和)；
    重建阶段沿同一备忘录按需展开后继状态，因此不会读到未计算的状态。
    搜索规模异常时退回贪心可行解。
    """

    initial_levels = {key: amount for key, amount in stock.levels.items() if amount > 0}
    greedy = _greedy_allocation(pieces, Stock(dict(initial_levels)))
    memo: dict[tuple, tuple[int, float]] = {}
    nodes = 0
    aborted = False

    def suffix(index: int, stock_key: tuple) -> tuple[int, float]:
        """从第 index 件起、在给定库存快照下的最优 (换料件数, 风险和)。"""
        nonlocal nodes, aborted
        if aborted:
            return 0, 0.0
        nodes += 1
        if nodes > SEARCH_NODE_LIMIT:
            aborted = True
            raise RuntimeError("搜索规模超限")
        if index == len(pieces):
            return 0, 0.0
        memo_key = (index, stock_key)
        cached = memo.get(memo_key)
        if cached is not None:
            return cached
        levels = _key_levels(stock_key)
        best_count, best_risk = suffix(index + 1, stock_key)  # 本件不换
        piece = pieces[index]
        for formula in piece.formulas:
            plate_key = (PLATE_FIELD, formula.plate_code)
            ink_key = (INK_FIELD, formula.ink_code)
            if levels.get(plate_key, 0) < 1 or levels.get(ink_key, 0) < 1:
                continue
            next_levels = dict(levels)
            next_levels[plate_key] -= 1
            next_levels[ink_key] -= 1
            tail_count, tail_risk = suffix(index + 1, _stock_key(next_levels))
            candidate_count = tail_count + 1
            candidate_risk = tail_risk + formula.risk
            if (candidate_count > best_count
                    or (candidate_count == best_count and candidate_risk < best_risk)):
                best_count, best_risk = candidate_count, candidate_risk
        result = (best_count, best_risk)
        memo[memo_key] = result
        return result

    start_key = _stock_key(initial_levels)
    try:
        suffix(0, start_key)
    except RuntimeError:
        return greedy

    # 重建：每件都重新调用 suffix 取得“不换”和各可行“换”的真实后缀值，
    # 选与当前状态最优值一致的走法；需要的新状态会在同一备忘录上即时补齐。
    allocation = Allocation({})
    current_key = start_key
    for index, piece in enumerate(pieces):
        levels = _key_levels(current_key)
        skip_count, skip_risk = suffix(index + 1, current_key)
        best_choice = None  # (件数, 风险和, 配方, 下一状态键)
        for formula in piece.formulas:
            plate_key = (PLATE_FIELD, formula.plate_code)
            ink_key = (INK_FIELD, formula.ink_code)
            if levels.get(plate_key, 0) < 1 or levels.get(ink_key, 0) < 1:
                continue
            next_levels = dict(levels)
            next_levels[plate_key] -= 1
            next_levels[ink_key] -= 1
            next_key = _stock_key(next_levels)
            tail_count, tail_risk = suffix(index + 1, next_key)
            choice = (tail_count + 1, tail_risk + formula.risk, formula, next_key)
            if best_choice is None or (choice[0], -choice[1]) > (best_choice[0], -best_choice[1]):
                best_choice = choice
        if best_choice is not None and (
            best_choice[0] > skip_count
            or (best_choice[0] == skip_count and best_choice[1] < skip_risk)
        ):
            allocation.selections[piece.piece_id] = best_choice[2]
            current_key = best_choice[3]
    return allocation


def reconfigure(
    pieces: list[PieceCandidates],
    approved: Mapping[str, Formula],
    stock: Stock,
) -> Allocation:
    """后到班组按余料为本班全部待检首件重配。

    只允许使用各件已经签准的配方；件数最多优先，同数取换后风险之和最低。
    未签准或无可行配方的首件不进入清单。
    """

    limited = []
    for piece in pieces:
        signed = approved.get(piece.piece_id)
        if signed is None:
            # 未签准的首件不参与重配，但保留占位以覆盖全部待检件。
            limited.append(PieceCandidates(
                piece.piece_id, piece.batch_id, piece.original_plate,
                piece.original_ink, piece.original_risk, (),
            ))
            continue
        # 签准即持续有效：即使该配方已不在当前候选列表，仍作为唯一可选项，
        # 库存是否足够交由 plan_allocation 判断，而不是在这里丢弃。
        limited.append(PieceCandidates(
            piece.piece_id, piece.batch_id, piece.original_plate,
            piece.original_ink, piece.original_risk, (signed,),
        ))
    return plan_allocation(limited, stock)


def formula_key(formula: Formula) -> str:
    return f"{formula.plate_code}|{formula.ink_code}"
