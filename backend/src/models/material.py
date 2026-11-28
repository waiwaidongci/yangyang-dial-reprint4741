from sqlalchemy import JSON, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class MaterialStock(Base):
    """印版/油墨库存，按类别字段与编号逐行记录可用件数。"""

    __tablename__ = 'material_stocks'
    __table_args__ = (UniqueConstraint('feature', 'code', name='uq_material_stock_code'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    feature: Mapped[str] = mapped_column(String(16), index=True)
    code: Mapped[str] = mapped_column(String(64), index=True)
    available: Mapped[int] = mapped_column(Integer)


class FormulaApproval(Base):
    """复核负责人按件签准的可换配方，每件至多一条。"""

    __tablename__ = 'formula_approvals'
    __table_args__ = (
        UniqueConstraint('run_id', 'piece_id', name='uq_formula_approval_piece'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    piece_id: Mapped[str] = mapped_column(String(64), index=True)
    plate_code: Mapped[str] = mapped_column(String(64))
    ink_code: Mapped[str] = mapped_column(String(64))
    risk: Mapped[float]
    reviewer_id: Mapped[int] = mapped_column(ForeignKey('accounts.id'))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(32))


class PickOrder(Base):
    """换料领料单：两种料扣齐才生成，重试凭请求键幂等返回原单。"""

    __tablename__ = 'pick_orders'
    __table_args__ = (
        UniqueConstraint('request_key', name='uq_pick_order_request_key'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    request_key: Mapped[str] = mapped_column(String(80), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    shift: Mapped[str] = mapped_column(String(32))
    piece_count: Mapped[int] = mapped_column(Integer)
    risk_sum: Mapped[float]
    status: Mapped[str] = mapped_column(String(16), index=True)
    detail: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(32))
