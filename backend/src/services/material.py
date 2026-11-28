"""换料应用服务：库存、按件签准与两班并发领料的事务边界。

并发口径：领料在同一事务内以 `BEGIN IMMEDIATELY` 立即取得 SQLite 写锁，
完成“读余料 → 重配 → 两类料逐件扣齐 → 写单”。两班并发时后到班组在锁上
等待，先班提交后读到的即扣减后的余料；请求键唯一约束保证重试不重复扣料、
直接返回原单。
"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.config.database import Session
from src.domain.settings import FEATURES
from src.domain.substitution import (
    DEFAULT_STOCK,
    Stock,
    build_candidates,
    freeze_book,
    reconfigure,
)
from src.models.dataset import Dataset
from src.models.material import FormulaApproval, MaterialStock, PickOrder
from src.models.run import Run
from src.utils.time import utc_stamp

PICK_ISSUED = 'issued'


def _load_run(session, run_id: int) -> Run:
    run = session.get(Run, run_id)
    if run is None:
        raise LookupError('找不到运行')
    if run.status != 'completed' or not run.result:
        raise ValueError('仅计算成功的运行可发起换料')
    return run


def _settings_of(run: Run) -> tuple[float, float]:
    weight = float(run.settings.get('smoothing', 8))
    threshold = float(run.settings.get('review_threshold', 0.5))
    return weight, threshold


def _dataset_rows(session, run: Run) -> list[dict]:
    dataset = session.get(Dataset, run.dataset_id)
    if dataset is None:
        raise LookupError('找不到来源台账')
    return dataset.rows


def load_stock(session) -> Stock:
    levels = {
        (row.feature, row.code): row.available
        for row in session.scalars(select(MaterialStock))
        if row.available > 0
    }
    return Stock.from_levels(levels)


def ensure_demo_inventory(session, rows: list[dict]) -> int:
    """首次启用换料时铺库存：台账出现过的印版/油墨编号各给默认件数。"""

    if session.scalar(select(MaterialStock.id).limit(1)) is not None:
        return session.query(MaterialStock).count()
    codes = {feature: set() for feature in FEATURES}
    for row in rows:
        for feature in FEATURES:
            codes[feature].add(row[feature])
    for feature in FEATURES:
        for code in sorted(codes[feature]):
            session.add(MaterialStock(feature=feature, code=code, available=DEFAULT_STOCK))
    session.flush()
    return sum(len(values) for values in codes.values())


def _prepare(session, run_id: int):
    run = _load_run(session, run_id)
    weight, threshold = _settings_of(run)
    dataset_rows = _dataset_rows(session, run)
    book = freeze_book(dataset_rows, weight)
    stock = load_stock(session)
    pieces = build_candidates(dataset_rows, book, threshold, stock.snapshot())
    approvals = {
        row.piece_id: row
        for row in session.scalars(
            select(FormulaApproval).where(FormulaApproval.run_id == run_id)
        )
    }
    return run, pieces, stock, approvals


def _signed_formulas(pieces, approvals, book=None) -> dict:
    """把签准记录映射为配方对象。

    签准配方只要签准时合格即持续有效；库存是否够由配料搜索判断，因此这里
    不能因当前候选收缩而丢弃签准（后班重配尤其依赖完整签准集合）。
    提供冻结编码表时，按当前表补全编码与风险，保证报表数值口径一致。
    """

    from src.domain.substitution import Formula

    by_piece = {piece.piece_id: piece for piece in pieces}
    signed = {}
    for piece_id, approval in approvals.items():
        piece = by_piece.get(piece_id)
        if piece is None:
            continue
        # 优先取当前仍合格的候选对象，保留其编码与风险口径。
        match = next(
            (formula for formula in piece.formulas
             if formula.plate_code == approval.plate_code
             and formula.ink_code == approval.ink_code),
            None,
        )
        if match is not None:
            signed[piece_id] = match
            continue
        plate_rate = (book.rate('plate_code', approval.plate_code)
                      if book is not None else 0.0)
        ink_rate = (book.rate('ink_code', approval.ink_code)
                    if book is not None else 0.0)
        threshold = piece.formulas[0].review_threshold if piece.formulas else 0.0
        signed[piece_id] = Formula(
            piece_id=piece_id,
            batch_id=piece.batch_id,
            original_plate=piece.original_plate,
            original_ink=piece.original_ink,
            plate_code=approval.plate_code,
            ink_code=approval.ink_code,
            plate_rate=plate_rate,
            ink_rate=ink_rate,
            original_risk=piece.original_risk,
            risk=(plate_rate + ink_rate) / 2 if book is not None else float(approval.risk),
            review_threshold=threshold,
        )
    return signed


def inventory_overview(session, run_id: int) -> list[dict]:
    run = _load_run(session, run_id)
    weight, _ = _settings_of(run)
    book = freeze_book(_dataset_rows(session, run), weight)
    stock = load_stock(session)
    rows = []
    for feature in FEATURES:
        for code in sorted(code for field_name, code in stock.levels if field_name == feature):
            rows.append({
                'feature': feature,
                'code': code,
                'available': stock.available(feature, code),
                'encoded_rate': round(book.rate(feature, code), 6),
                'support': book.support(feature, code),
            })
    return rows


def list_candidates(session, run_id: int) -> list[dict]:
    _, pieces, _, approvals = _prepare(session, run_id)
    rows = []
    for piece in pieces:
        signed = approvals.get(piece.piece_id)
        for formula in piece.formulas:
            status = '待签准'
            if signed is not None:
                status = ('已签准' if signed.plate_code == formula.plate_code
                          and signed.ink_code == formula.ink_code else '未签准')
            rows.append({
                'piece_id': formula.piece_id,
                'batch_id': formula.batch_id,
                'original_plate': formula.original_plate,
                'original_ink': formula.original_ink,
                'original_risk': round(formula.original_risk, 6),
                'plate_code': formula.plate_code,
                'ink_code': formula.ink_code,
                'plate_rate': round(formula.plate_rate, 6),
                'ink_rate': round(formula.ink_rate, 6),
                'risk': round(formula.risk, 6),
                'review_threshold': round(formula.review_threshold, 6),
                'approval': status,
            })
    return rows


def _approval_info(approval: FormulaApproval) -> dict:
    return {
        'run_id': approval.run_id,
        'piece_id': approval.piece_id,
        'plate_code': approval.plate_code,
        'ink_code': approval.ink_code,
        'formula': f'{approval.plate_code}|{approval.ink_code}',
        'risk': round(approval.risk, 6),
        'reviewer_id': approval.reviewer_id,
        'note': approval.note,
        'created_at': approval.created_at,
    }


def approve_formula(session, run_id: int, payload, actor) -> dict:
    """复核负责人按件签准；对同一配方重复签准视为幂等成功。"""

    _, pieces, _, _ = _prepare(session, run_id)
    piece = next((item for item in pieces if item.piece_id == payload.piece_id), None)
    if piece is None:
        raise LookupError('找不到该待检首件，或其没有合格换料候选')
    plate, ink = _parse_formula(payload.formula)
    match = next(
        (formula for formula in piece.formulas
         if formula.plate_code == plate and formula.ink_code == ink),
        None,
    )
    if match is None:
        raise ValueError('该配方未通过换料筛选：风险须严格低于原件且低于复核线。')
    existing = session.scalar(
        select(FormulaApproval).where(
            FormulaApproval.run_id == run_id,
            FormulaApproval.piece_id == payload.piece_id,
        )
    )
    if existing is not None:
        if existing.plate_code == plate and existing.ink_code == ink:
            return _approval_info(existing)
        raise ValueError('该首件已签准其他配方，每件只可签准一个配方。')
    approval = FormulaApproval(
        run_id=run_id, piece_id=payload.piece_id, plate_code=plate, ink_code=ink,
        risk=match.risk, reviewer_id=actor.id, note=payload.note,
        created_at=utc_stamp(),
    )
    session.add(approval)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise ValueError('该首件已签准配方，请刷新后检查。')
    return _approval_info(approval)


def _parse_formula(value: str) -> tuple[str, str]:
    parts = value.split('|', 1)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise ValueError('配方须为“印版编号|油墨编号”形式。')
    return parts[0].strip(), parts[1].strip()


def list_approvals(session, run_id: int) -> list[dict]:
    _load_run(session, run_id)
    rows = session.scalars(
        select(FormulaApproval)
        .where(FormulaApproval.run_id == run_id)
        .order_by(FormulaApproval.piece_id)
    )
    return [_approval_info(row) for row in rows]


def pick_materials(session, run_id: int, payload) -> dict:
    # 幂等优先：同请求键直接返回原单，不触碰库存。
    existing = session.scalar(
        select(PickOrder).where(PickOrder.request_key == payload.request_key)
    )
    if existing is not None:
        return _order_info(existing, replayed=True)

    run, pieces, stock, approvals = _prepare(session, run_id)
    book = freeze_book(_dataset_rows(session, run), float(run.settings.get('smoothing', 8)))
    signed = _signed_formulas(pieces, approvals, book)
    if not signed:
        raise ValueError('尚无按件签准的配方，无法领料。')

    # 把当前延迟事务升级为 IMMEDIATE：立即取得 SQLite RESERVED 写锁。
    # 两班并发领料时后到者在此等待，先班提交后读到的即扣减后的余料，
    # 读事务仍走 WAL，不被写锁阻塞。
    connection = session.connection()
    connection.exec_driver_sql('COMMIT')
    connection.exec_driver_sql('BEGIN IMMEDIATE')
    stock = load_stock(session)
    # 首班与后班共用同一优化口径：限用各件已签配方，先求换料件数最多，
    # 同数取换后风险之和最低；后班用 reconfigure 显式声明按余料重配。
    allocation = reconfigure(pieces, signed, stock)
    if allocation.piece_count == 0:
        # 余料无法支撑任何已签配方时不发空单，事务回滚且不扣任何料。
        session.rollback()
        raise ValueError('余料不足以完成任何已签配方，本次不发单。')
    mode = 'reconfigure' if payload.reconfigure else 'standard'

    order, replayed = _issue_order(session, run, payload.shift, payload.request_key, allocation)
    info = _order_info(order, replayed=replayed)
    info['allocation_mode'] = mode
    return info


def _issue_order(session, run: Run, shift: str, request_key: str, allocation) -> PickOrder:
    # 两种料都扣齐才发单：逐件校验并扣减，任一不足则抛错由事务整体回滚。
    locked_rows = {}
    for formula in allocation.ordered():
        for feature, code in (('plate_code', formula.plate_code),
                              ('ink_code', formula.ink_code)):
            row = locked_rows.get((feature, code))
            if row is None:
                row = session.scalar(
                    select(MaterialStock).where(
                        MaterialStock.feature == feature,
                        MaterialStock.code == code,
                    )
                )
                if row is None:
                    raise ValueError(f'{code} 无库存记录，无法发单。')
                locked_rows[(feature, code)] = row
            if row.available < 1:
                raise ValueError(f'{code} 余料不足，配料清单无法整体发单。')
    for formula in allocation.ordered():
        locked_rows[('plate_code', formula.plate_code)].available -= 1
        locked_rows[('ink_code', formula.ink_code)].available -= 1

    detail = [
        {
            'piece_id': formula.piece_id,
            'batch_id': formula.batch_id,
            'plate_code': formula.plate_code,
            'ink_code': formula.ink_code,
            'risk': round(formula.risk, 6),
            'original_risk': round(formula.original_risk, 6),
        }
        for formula in allocation.ordered()
    ]
    order = PickOrder(
        request_key=request_key, run_id=run.id, shift=shift,
        piece_count=allocation.piece_count, risk_sum=allocation.risk_sum,
        status=PICK_ISSUED, detail=detail, created_at=utc_stamp(),
    )
    session.add(order)
    try:
        session.commit()
    except IntegrityError:
        # 并发下另一事务已用同一请求键落单：本事务回滚（含全部扣料），
        # 等待赢家提交后取回原单，保证重试不重复扣料。
        session.rollback()
        existing = _wait_for_order(request_key)
        if existing is None:
            raise ValueError('领料单请求键冲突，请更换后重试。')
        return existing, True
    return order, False


def _wait_for_order(request_key: str, attempts: int = 50) -> PickOrder | None:
    """冲突回滚后轮询等待并发赢家提交的同键领料单。"""

    import time

    for _ in range(attempts):
        existing = session_scalar_order(request_key)
        if existing is not None:
            return existing
        time.sleep(0.02)
    return session_scalar_order(request_key)


def session_scalar_order(request_key: str) -> PickOrder | None:
    with Session() as probe:
        return probe.scalar(select(PickOrder).where(PickOrder.request_key == request_key))


def list_orders(session, run_id: int) -> list[dict]:
    _load_run(session, run_id)
    rows = session.scalars(
        select(PickOrder).where(PickOrder.run_id == run_id).order_by(PickOrder.id)
    )
    return [_order_info(row) for row in rows]


def _order_info(order: PickOrder, replayed: bool = False) -> dict:
    return {
        'id': order.id,
        'request_key': order.request_key,
        'run_id': order.run_id,
        'shift': order.shift,
        'status': order.status,
        'piece_count': order.piece_count,
        'risk_sum': round(order.risk_sum, 6),
        'detail': order.detail,
        'created_at': order.created_at,
        'replayed': replayed,
    }
