"""Tests for the broken-bag repair planner (pure domain code)."""

import copy

import pytest

from src.domain.project import analyze, demo_rows
from src.domain.repair import bag_passes, plan_repair

SCALES = [
    {'feature': 'long_mm', 'reference_mean': 100.0, 'effective_scale': 10.0, 'coordinate_weight': 1.0},
    {'feature': 'short_mm', 'reference_mean': 100.0, 'effective_scale': 10.0, 'coordinate_weight': 1.0},
    {'feature': 'tone_lstar', 'reference_mean': 50.0, 'effective_scale': 10.0, 'coordinate_weight': 1.25},
]
OPTIONS = {'min_kit_pieces': 4, 'max_ward_distance': 1.5}


def piece(pid, long_mm=100.0, short_mm=100.0, tone=50.0, state='ok'):
    return {'piece_id': pid, 'lot_id': 'L', 'long_mm': long_mm, 'short_mm': short_mm,
            'tone_lstar': tone, 'state': state}


def bag(bag_id, coords, status='packed', broken=()):
    return {'bag_id': bag_id, 'group_id': bag_id, 'status': status, 'original_pieces': len(coords),
            'pieces': [piece(f'{bag_id}-{index}', long_mm, short_mm, tone,
                             'broken' if index in broken else 'ok')
                       for index, (long_mm, short_mm, tone) in enumerate(coords)]}


def close(n, offset=0.0):
    return [(100 + offset + i * 0.2, 100 + i * 0.2, 50 + i * 0.2) for i in range(n)]


def test_spare_repair_restores_original_count():
    target = bag('A', close(4), status='broken', broken=(0,))
    spare = piece('S', 100.1, 100.1, 50.1)
    plan = plan_repair([target], [spare], SCALES, OPTIONS)
    entry = plan['bags'][0]
    assert entry['action'] == 'repair'
    assert [replacement['piece_id'] for replacement in entry['replacements']] == ['S']
    assert entry['ward_distance_after'] <= OPTIONS['max_ward_distance']
    assert plan['summary']['repaired_bags'] == 1
    assert plan['summary']['spares_used'] == 1


def test_insufficient_material_leaves_bag():
    target = bag('A', close(4), status='broken', broken=(0, 1))
    plan = plan_repair([target], [piece('S')], SCALES, OPTIONS)
    assert plan['bags'][0]['action'] == 'leave'
    assert plan['bags'][0]['reason'] == 'insufficient_material'


def test_far_spare_fails_original_threshold():
    target = bag('A', close(4), status='broken', broken=(0,))
    far = piece('F', 160.0, 160.0, 90.0)
    plan = plan_repair([target], [far], SCALES, OPTIONS)
    assert plan['bags'][0]['action'] == 'leave'
    assert plan['bags'][0]['reason'] == 'no_qualifying_replacement'


def test_dismantle_only_when_it_increases_intact_bags():
    target = bag('A', close(4), status='broken', broken=(0,))
    donor = bag('C', close(4))
    plan = plan_repair([target, donor], [], SCALES, OPTIONS)
    # Intact before 1; dismantling C to repair A leaves 1 intact.  The stated
    # rule maximises intact bags first, so no dismantling happens on a tie.
    assert plan['bags'][0]['action'] == 'leave'
    assert plan['donors'] == []
    assert plan['summary']['intact_bags_after'] == 1


def test_dismantle_when_it_strictly_increases_intact_bags():
    first = bag('A', close(4), status='broken', broken=(0,))
    second = bag('B', close(4, offset=0.05), status='broken', broken=(0,))
    donor = bag('C', close(8))
    plan = plan_repair([first, second, donor], [], SCALES, OPTIONS)
    assert plan['summary']['repaired_bags'] == 2
    assert plan['summary']['donor_bags'] == 1
    assert plan['summary']['intact_bags_after'] == 2
    assert plan['donors'][0]['bag_id'] == 'C'


def test_tie_prefers_fewer_donor_bags_and_sorts_by_piece_id():
    first = bag('A', close(4), status='broken', broken=(0,))
    second = bag('B', close(4, offset=0.05), status='broken', broken=(0,))
    left = bag('C', close(6))
    right = bag('D', close(6))
    plan = plan_repair([first, second, left, right], [], SCALES, OPTIONS)
    assert plan['summary']['donor_bags'] == 1
    assert plan['donors'][0]['bag_id'] == 'C'


def test_piece_used_once_across_bags():
    first = bag('A', close(4), status='broken', broken=(0,))
    second = bag('B', close(4), status='broken', broken=(0,))
    spare = piece('S')
    plan = plan_repair([first, second], [spare], SCALES, OPTIONS)
    used = [replacement['piece_id'] for entry in plan['bags'] for replacement in entry['replacements']]
    assert len(used) == len(set(used))
    assert plan['summary']['repaired_bags'] == 1


def test_claimed_and_dismantled_bags_are_not_sources():
    target = bag('A', close(4), status='broken', broken=(0,))
    claimed = bag('C', close(4), status='claimed')
    dismantled = bag('D', close(4), status='dismantled')
    plan = plan_repair([target, claimed, dismantled], [], SCALES, OPTIONS)
    assert plan['bags'][0]['action'] == 'leave'
    assert plan['summary']['intact_bags_before'] == 0


def test_bag_passes_checks_both_original_thresholds():
    tight = [piece(f'P{i}', 100 + i * 0.05, 100, 50) for i in range(4)]
    loose = [piece(f'Q{i}', 100 + i * 20, 100, 50) for i in range(4)]
    assert bag_passes(tight, SCALES, OPTIONS)[0]
    assert not bag_passes(loose, SCALES, OPTIONS)[0]
    assert not bag_passes(tight[:3], SCALES, OPTIONS)[0]


def test_demo_data_plan_is_deterministic():
    result = analyze(demo_rows(), {})
    tables = {table['key']: table for table in result['tables']}
    members = [row for row in tables['kit_members']['rows'] if row['clusters'] == 5]
    bags = []
    spares = []
    for group in sorted({row['group_id'] for row in members}):
        rows = [row for row in members if row['group_id'] == group]
        ready = [row for row in rows if row['kit_status'] == 'ready']
        if ready:
            bags.append({'bag_id': group, 'group_id': group, 'status': 'packed',
                         'original_pieces': len(ready),
                         'pieces': [{'piece_id': row['id'], 'lot_id': row['lot_id'],
                                     'long_mm': row['long_mm'], 'short_mm': row['short_mm'],
                                     'tone_lstar': row['tone_lstar'], 'state': 'ok'} for row in ready]})
        for row in rows:
            if row['kit_status'] == 'hold':
                spares.append({'piece_id': row['id'], 'lot_id': row['lot_id'], 'long_mm': row['long_mm'],
                               'short_mm': row['short_mm'], 'tone_lstar': row['tone_lstar'], 'state': 'ok'})
    broken = copy.deepcopy(bags)
    broken[0]['pieces'][0]['state'] = 'broken'
    broken[0]['status'] = 'broken'
    first = plan_repair(broken, spares, tables['scaling']['rows'],
                        {'min_kit_pieces': 4, 'max_ward_distance': 5.0})
    second = plan_repair(copy.deepcopy(broken), spares, tables['scaling']['rows'],
                         {'min_kit_pieces': 4, 'max_ward_distance': 5.0})
    assert first == second
    # The held outlier is far from the tight bag; only a loose threshold works.
    assert first['bags'][0]['action'] == 'repair'
    assert first['bags'][0]['ward_distance_after'] <= 5.0
