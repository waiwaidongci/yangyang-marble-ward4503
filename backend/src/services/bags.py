"""Bag inventory, breakage, repair, pickup and claimable exports.

All operations on one run take a row lock on the run first.  That makes
``apply repair`` (sign-off) and ``claim`` (pickup) serialise per run, which is
what the shift rules require:

* pickup commits first -> the later repair plan is recomputed from what is
  actually left, and a stale optimistic hash is rejected with the fresh plan;
* dismantling commits first -> the bag is no longer claimable and pickup gets
  a 409.

Replenishment outbound requests carry a ``request_id``.  A retry returns the
stored response without touching any piece a second time.
"""

import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.constants.workflow import Decision
from src.domain.repair import plan_repair
from src.models.bag import KitBag, RepairTicket
from src.models.review import Review
from src.models.run import Run
from src.services.audit import record
from src.utils.time import utc_stamp

CLAIMABLE = ('packed', 'repaired')


def _table(run, key):
    for table in (run.result or {}).get('tables', []):
        if table['key'] == key:
            return table['rows']
    return []


def _recommended(run):
    for candidate in _table(run, 'cut_candidates'):
        if candidate.get('recommended'):
            return candidate
    return None


def _options(run):
    settings = run.settings or {}
    return {'min_kit_pieces': settings.get('min_kit_pieces', 4),
            'max_ward_distance': settings.get('max_ward_distance', 1.5)}


def _piece(row):
    return {'piece_id': row['id'], 'lot_id': row['lot_id'], 'long_mm': row['long_mm'],
            'short_mm': row['short_mm'], 'tone_lstar': row['tone_lstar'], 'state': 'ok'}


def _lock_run(session, run_id, lock=True):
    statement = select(Run).where(Run.id == run_id)
    if lock:
        statement = statement.with_for_update()
    run = session.scalar(statement)
    review = session.get(Review, run_id)
    if run is None or review is None or review.decision != Decision.APPROVED:
        raise LookupError('找不到已签核的运行')
    if not run.result:
        raise HTTPException(409, '运行尚未完成计算')
    return run


def ensure_inventory(session, run):
    """Create bag and spare rows for the recommended cut if they do not exist.

    Callers hold the run row lock, so a concurrent first reader cannot insert a
    duplicate inventory; the unique ``(run_id, bag_id)`` constraint backs this
    up on databases without row locks.
    """
    if session.scalar(select(KitBag.id).where(KitBag.run_id == run.id).limit(1)) is not None:
        return
    candidate = _recommended(run)
    if candidate is None:
        return
    clusters = candidate['clusters']
    rows = [row for row in _table(run, 'kit_members') if row['clusters'] == clusters]
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row['group_id'], []).append(row)
    now = utc_stamp()
    for group_id in sorted(groups):
        members = [row for row in groups[group_id] if row['kit_status'] == 'ready']
        if not members:
            continue
        pieces = [_piece(row) for row in sorted(members, key=lambda item: item['id'])]
        session.add(KitBag(run_id=run.id, bag_id=group_id, group_id=group_id, origin='ready',
                           status='packed', original_pieces=len(pieces),
                           ward_distance=members[0]['group_ward_distance'], members=pieces,
                           updated_at=now))
    for row in sorted(rows, key=lambda item: item['id']):
        if row['kit_status'] != 'hold':
            continue
        piece = _piece(row)
        session.add(KitBag(run_id=run.id, bag_id=f'SPARE-{piece["piece_id"]}',
                           group_id=row['group_id'], origin='hold', status='spare',
                           original_pieces=1, ward_distance=0.0, members=[piece], updated_at=now))
    session.flush()


def _bag_rows(session, run_id, lock=False):
    statement = select(KitBag).where(KitBag.run_id == run_id).order_by(KitBag.bag_id)
    if lock:
        statement = statement.with_for_update()
    return list(session.scalars(statement.execution_options(populate_existing=True)))


def _state(bags):
    planner_bags = []
    spares = []
    for bag in bags:
        if bag.status == 'spare':
            piece = bag.members[0]
            if piece.get('state', 'ok') == 'ok':
                spares.append(dict(piece))
            continue
        planner_bags.append({'bag_id': bag.bag_id, 'group_id': bag.group_id, 'status': bag.status,
                             'original_pieces': bag.original_pieces,
                             'pieces': [dict(piece) for piece in bag.members]})
    return planner_bags, spares


def _hash(plan):
    payload = [{'bag_id': item['bag_id'], 'action': item['action'],
                'replacements': [replacement['piece_id'] for replacement in item['replacements']]}
               for item in plan['bags']]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _plan_from(bags, run):
    planner_bags, spares = _state(bags)
    plan = plan_repair(planner_bags, spares, _table(run, 'scaling'), _options(run))
    candidate = _recommended(run)
    plan['candidate'] = candidate['clusters'] if candidate else None
    plan['plan_hash'] = _hash(plan)
    return plan


def _plan(session, run):
    return _plan_from(_bag_rows(session, run.id), run)


def plan_for(session, run_id):
    run = _lock_run(session, run_id)
    ensure_inventory(session, run)
    plan = _plan(session, run)
    session.commit()
    return plan


def set_broken(session, run_id, bag_id, piece_ids, actor):
    run = _lock_run(session, run_id)
    ensure_inventory(session, run)
    bag = session.scalar(select(KitBag).where(KitBag.run_id == run_id, KitBag.bag_id == bag_id)
                         .execution_options(populate_existing=True).with_for_update())
    if bag is None or bag.status == 'spare':
        raise LookupError('找不到该套件袋')
    if bag.status not in CLAIMABLE + ('broken',):
        raise HTTPException(409, '只有未领取且未拆袋的套件袋可以登记破损')
    wanted = [str(piece) for piece in piece_ids]
    if not wanted or len(set(wanted)) != len(wanted):
        raise ValueError('请列出互不重复的破损单件编号')
    known = {piece['piece_id']: piece for piece in bag.members}
    invalid = [piece for piece in wanted if piece not in known or known[piece].get('state') != 'ok']
    if invalid:
        raise ValueError('破损单件须属于该袋且尚未破损：' + '、'.join(invalid))
    broken = set(wanted)
    bag.members = [dict(piece, state='broken') if piece['piece_id'] in broken else piece
                   for piece in bag.members]
    bag.status = 'broken'
    bag.updated_at = utc_stamp()
    record(session, 'bag.broken', run_id, actor.id)
    session.commit()
    return {'run_id': run_id, 'bag_id': bag_id, 'broken_pieces': wanted,
            'surviving_pieces': sum(1 for piece in bag.members if piece.get('state') == 'ok'),
            'original_pieces': bag.original_pieces, 'status': bag.status}


def apply_plan(session, run_id, payload, actor):
    # Always take the run lock first.  Every bag mutation (breakage, sign-off,
    # pickup) uses the same order, so none of them can deadlock against each
    # other.  A retry with the same request id is answered from the ticket
    # after the lock, without touching any piece a second time.
    run = _lock_run(session, run_id)
    ticket = session.scalar(select(RepairTicket).where(RepairTicket.run_id == run_id,
                                                       RepairTicket.request_id == payload.request_id)
                            .with_for_update())
    if ticket is not None:
        session.commit()
        return ticket.response
    ensure_inventory(session, run)
    bags = _bag_rows(session, run_id, lock=True)
    plan = _plan_from(bags, run)
    if payload.expected_hash is not None and payload.expected_hash != plan['plan_hash']:
        session.commit()
        raise HTTPException(409, {'detail': '余料已变化，请按最新方案重新签核', 'plan': plan})
    applied = _apply(session, run, bags, plan)
    response = {**plan, 'applied': applied, 'request_id': payload.request_id}
    session.add(RepairTicket(run_id=run_id, request_id=payload.request_id,
                             actor_id=actor.id if actor else None, response=response,
                             created_at=utc_stamp()))
    record(session, 'repair.applied', run_id, actor.id if actor else None)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        again = session.scalar(select(RepairTicket).where(RepairTicket.run_id == run_id,
                                                          RepairTicket.request_id == payload.request_id))
        if again is not None:
            return again.response
        raise
    return response


def _apply(session, run, bags, plan):
    by_id = {bag.bag_id: bag for bag in bags}
    now = utc_stamp()
    repaired = 0
    spares_consumed = 0
    for entry in plan['bags']:
        if entry['action'] != 'repair':
            continue
        target = by_id[entry['bag_id']]
        survivors = [piece for piece in target.members if piece.get('state') == 'ok']
        additions = []
        for replacement in entry['replacements']:
            piece = {'piece_id': replacement['piece_id'], 'lot_id': replacement['lot_id'],
                     'long_mm': replacement['long_mm'], 'short_mm': replacement['short_mm'],
                     'tone_lstar': replacement['tone_lstar'], 'state': 'ok'}
            additions.append(piece)
            donor_id = replacement.get('donor_bag_id')
            if donor_id is None:
                spare = by_id[f'SPARE-{replacement["piece_id"]}']
                spare.members = [dict(piece, state='consumed')]
                spare.status = 'consumed'
                spare.updated_at = now
                spares_consumed += 1
                continue
            donor = by_id[donor_id]
            donor.members = [dict(member, state='taken') if member['piece_id'] == replacement['piece_id']
                             else member for member in donor.members]
        target.members = survivors + additions
        target.status = 'repaired'
        target.ward_distance = entry['ward_distance_after']
        target.updated_at = now
        repaired += 1
    dismantled = 0
    for entry in plan['donors']:
        donor = by_id[entry['bag_id']]
        leftovers = [member for member in donor.members if member.get('state') == 'ok']
        for piece in leftovers:
            session.add(KitBag(run_id=run.id, bag_id=f'SPARE-{piece["piece_id"]}',
                               group_id=donor.group_id, origin='leftover', status='spare',
                               original_pieces=1, ward_distance=0.0,
                               members=[dict(piece)], updated_at=now))
        donor.members = []
        donor.status = 'dismantled'
        donor.updated_at = now
        dismantled += 1
    return {'repaired_bags': repaired, 'dismantled_bags': dismantled,
            'spares_consumed': spares_consumed,
            'intact_bags_after': plan['summary']['intact_bags_after']}


def _bag_info(bag):
    return {'run_id': bag.run_id, 'bag_id': bag.bag_id, 'group_id': bag.group_id,
            'status': bag.status, 'original_pieces': bag.original_pieces,
            'pieces': [piece['piece_id'] for piece in bag.members if piece.get('state') == 'ok'],
            'ward_distance': bag.ward_distance, 'claimed_at': bag.claimed_at}


def claim(session, run_id, bag_id, actor):
    run = _lock_run(session, run_id)
    ensure_inventory(session, run)
    bag = session.scalar(select(KitBag).where(KitBag.run_id == run_id, KitBag.bag_id == bag_id)
                         .execution_options(populate_existing=True).with_for_update())
    if bag is None or bag.status == 'spare':
        raise LookupError('找不到该套件袋')
    if bag.status == 'claimed':
        if bag.claimed_by == actor.id:
            return _bag_info(bag)
        raise HTTPException(409, '该袋已被领走')
    if bag.status not in CLAIMABLE:
        raise HTTPException(409, '该袋已拆袋或破损待补，停止发放')
    if sum(1 for piece in bag.members if piece.get('state') == 'ok') != bag.original_pieces:
        raise HTTPException(409, '该袋尚未补足原件数，停止发放')
    bag.status = 'claimed'
    bag.claimed_by = actor.id
    bag.claimed_at = utc_stamp()
    bag.updated_at = bag.claimed_at
    record(session, 'bag.claimed', run_id, actor.id)
    session.commit()
    return _bag_info(bag)


def inventory(session, run_id):
    run = _lock_run(session, run_id)
    ensure_inventory(session, run)
    bags = _bag_rows(session, run_id)
    session.commit()
    rows = []
    spares = []
    for bag in bags:
        if bag.status == 'spare':
            spares.append(bag.members[0]['piece_id'])
            continue
        rows.append({'bag_id': bag.bag_id, 'group_id': bag.group_id, 'origin': bag.origin,
                     'status': bag.status, 'original_pieces': bag.original_pieces,
                     'surviving_pieces': sum(1 for piece in bag.members if piece.get('state') == 'ok'),
                     'ward_distance': bag.ward_distance,
                     'pieces': [piece['piece_id'] for piece in bag.members if piece.get('state') == 'ok'],
                     'claimed_at': bag.claimed_at})
    return {'run_id': run_id, 'bags': rows, 'spares_available': sorted(spares)}


BAG_LABELS = {'bag_id': '套件袋编号', 'group_id': '候选组编号', 'bag_status': '袋状态',
              'bag_pieces': '袋内件数', 'bag_ward_distance': '袋根合并距离',
              'piece_id': '边角料编号', 'lot_id': '来源批次', 'long_mm': '外接矩形长边（mm）',
              'short_mm': '外接矩形短边（mm）', 'tone_lstar': '色卡明度 L*'}
BAG_COLUMNS = list(BAG_LABELS)


def claimable_export(session, run_id):
    """Rows for the signed download: only complete, still-claimable bags."""
    run = _lock_run(session, run_id)
    ensure_inventory(session, run)
    bags = _bag_rows(session, run_id)
    session.commit()
    rows = []
    for bag in bags:
        if bag.status not in CLAIMABLE:
            continue
        pieces = [piece for piece in bag.members if piece.get('state') == 'ok']
        if len(pieces) != bag.original_pieces:
            continue
        for piece in pieces:
            rows.append({'bag_id': bag.bag_id, 'group_id': bag.group_id, 'bag_status': bag.status,
                         'bag_pieces': bag.original_pieces, 'bag_ward_distance': bag.ward_distance,
                         'piece_id': piece['piece_id'], 'lot_id': piece['lot_id'],
                         'long_mm': piece['long_mm'], 'short_mm': piece['short_mm'],
                         'tone_lstar': piece['tone_lstar']})
    return {'key': 'kit_bags', 'title': '仍可领取的完整套件袋',
            'columns': BAG_COLUMNS, 'labels': BAG_LABELS, 'rows': rows}
