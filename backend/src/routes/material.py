from fastapi import APIRouter

from src.controllers.dependencies import Actor, Admin, Db, Writer
from src.schemas.material import (
    FormulaApprovalCreate,
    FormulaApprovalInfo,
    PickOrderCreate,
    PickOrderInfo,
)
from src.services import material

router = APIRouter(prefix='/runs/{run_id}/materials')


@router.get('/inventory')
def inventory(run_id: int, session: Db, actor: Actor):
    return {'run_id': run_id, 'rows': material.inventory_overview(session, run_id)}


@router.get('/candidates')
def candidates(run_id: int, session: Db, actor: Actor):
    return {'run_id': run_id, 'rows': material.list_candidates(session, run_id)}


@router.get('/approvals', response_model=list[FormulaApprovalInfo])
def approvals(run_id: int, session: Db, actor: Actor):
    return material.list_approvals(session, run_id)


@router.post('/approvals', response_model=FormulaApprovalInfo, status_code=201)
def approve(run_id: int, payload: FormulaApprovalCreate, session: Db, actor: Admin):
    return material.approve_formula(session, run_id, payload, actor)


@router.post('/pick-orders', response_model=PickOrderInfo, status_code=201)
def pick(run_id: int, payload: PickOrderCreate, session: Db, actor: Writer):
    return material.pick_materials(session, run_id, payload)


@router.get('/pick-orders', response_model=list[PickOrderInfo])
def orders(run_id: int, session: Db, actor: Actor):
    return material.list_orders(session, run_id)
