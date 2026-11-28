from pydantic import BaseModel, ConfigDict, Field


class FormulaApprovalCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    piece_id: str = Field(min_length=1, max_length=64)
    formula: str = Field(min_length=3, max_length=130, description='印版编号|油墨编号')
    note: str = Field(min_length=4, max_length=1000)


class FormulaApprovalInfo(BaseModel):
    run_id: int
    piece_id: str
    plate_code: str
    ink_code: str
    formula: str
    risk: float
    reviewer_id: int
    note: str
    created_at: str


class PickOrderCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    request_key: str = Field(min_length=4, max_length=80, pattern=r'[A-Za-z0-9][A-Za-z0-9._-]{3,79}')
    shift: str = Field(min_length=1, max_length=32)
    reconfigure: bool = Field(default=False, description='后到班组按余料重配时置 true')


class PickOrderLine(BaseModel):
    piece_id: str
    batch_id: str
    plate_code: str
    ink_code: str
    risk: float
    original_risk: float


class PickOrderInfo(BaseModel):
    id: int
    request_key: str
    run_id: int
    shift: str
    status: str
    piece_count: int
    risk_sum: float
    detail: list[PickOrderLine]
    created_at: str
    replayed: bool
    allocation_mode: str | None = None
