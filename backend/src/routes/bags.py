from fastapi import APIRouter
from fastapi.responses import Response

from src.controllers.dependencies import Actor, Admin, Db, Writer
from src.schemas.bags import BagInfo, BreakageCreate, RepairRequest
from src.services import bags
from src.utils.csv_files import write_rows

router = APIRouter(prefix='/runs')


def _csv(table, filename):
    return Response(write_rows(table['columns'], table['rows']), media_type='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"'})


@router.get('/{run_id}/bags')
def inventory(run_id: int, session: Db, actor: Actor):
    return bags.inventory(session, run_id)


@router.post('/{run_id}/bags/{bag_id}/breakage', status_code=201)
def breakage(run_id: int, bag_id: str, payload: BreakageCreate, session: Db, actor: Writer):
    return bags.set_broken(session, run_id, bag_id, payload.piece_ids, actor)


@router.get('/{run_id}/repair-plan')
def repair_plan(run_id: int, session: Db, actor: Actor):
    return bags.plan_for(session, run_id)


@router.post('/{run_id}/repair-plan', status_code=201)
def apply_repair(run_id: int, payload: RepairRequest, session: Db, actor: Admin):
    return bags.apply_plan(session, run_id, payload, actor)


@router.post('/{run_id}/bags/{bag_id}/claim', response_model=BagInfo)
def claim(run_id: int, bag_id: str, session: Db, actor: Writer):
    return bags.claim(session, run_id, bag_id, actor)


@router.get('/{run_id}/export/kit_bags')
def export_bags(run_id: int, session: Db, actor: Actor):
    table = bags.claimable_export(session, run_id)
    return _csv(table, f'run-{run_id}-kit-bags.csv')
