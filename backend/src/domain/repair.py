"""Repair broken kit bags with spare pieces or by dismantling unclaimed bags.

The workshop packs the ``ready`` groups of one exact-``K`` cut into bags.  When
pieces in a bag shatter before class the bag must be restored to its original
piece count.  Replacements may come from two sources only:

* size-qualified pieces that the original sorting left on hold
  (``kit_status == 'hold'`` members of the same candidate), and
* pieces taken from good bags that nobody has picked up yet.

Every piece may be used at most once.  A candidate bag is accepted only after
re-running Ward *inside the bag* with the frozen historical scale and checking
the original run thresholds (``min_kit_pieces`` and ``max_ward_distance``).

The plan is chosen lexicographically:

1. leave as many bags intact as possible, i.e. maximise
   ``intact_before - dismantled + repaired``;
2. on a tie, dismantle as few good bags as possible.

Preferring spares over donor pieces is built into the search order: a bag's
candidate list is sorted so the fewest, cheapest spare-only repairs come first.
Worst-case work is capped by a node budget and a per-bag candidate width; the
deterministic greedy pass is always kept as a floor, so a truncated search still
returns a valid, reproducible plan.

The module is pure: it never touches the database, which keeps the planning
rule easy to test in isolation.
"""

from itertools import combinations
from math import comb, dist

from .settings import FEATURES
from .ward import build_tree

#: Upper bound for the number of replacement combinations examined per bag.
CANDIDATE_LIMIT = 4000
#: Upper bound for the number of search nodes in the branch-and-bound walk.
#: The greedy seed is always kept, so truncation degrades quality, not validity.
NODE_LIMIT = 60_000

#: Bag states that count as intact and may be dismantled for pieces.
DONOR_STATES = ('packed', 'repaired')
#: Bag states that are repair targets.
TARGET_STATES = ('broken',)
#: Bag states that are still claimable.
CLAIMABLE_STATES = ('packed', 'repaired')


def piece_point(piece: dict, scales: list[dict]) -> tuple[float, ...]:
    """Map one piece to the frozen, weighted standardised coordinates."""
    return tuple((piece[scale['feature']] - scale['reference_mean']) * scale['coordinate_weight']
                 / scale['effective_scale'] for scale in scales)


def bag_metrics(pieces: list[dict], scales: list[dict]) -> tuple[float, float]:
    """Return the root Ward merge distance and total SSE of one bag."""
    if not pieces:
        return 0.0, 0.0
    points = {piece['piece_id']: piece_point(piece, scales) for piece in pieces}
    tree = build_tree(points)
    root = tree.nodes[-1]
    return root.height, root.sse


def bag_passes(pieces: list[dict], scales: list[dict], options: dict) -> tuple[bool, float, float]:
    """Check one bag against the *original* thresholds of the run."""
    distance, sse = bag_metrics(pieces, scales)
    passes = len(pieces) >= options['min_kit_pieces'] and distance <= options['max_ward_distance']
    return passes, distance, sse


def _all_entries(spares: list[dict], donors: list[tuple[str, dict]]) -> list[dict]:
    entries = [{'source': 'spare', 'piece': piece, 'donor_bag_id': None}
               for piece in sorted(spares, key=lambda item: item['piece_id'])]
    entries += [{'source': 'donor', 'piece': piece, 'donor_bag_id': bag_id}
                for bag_id, piece in donors]
    return entries


def _candidate_limit(pieces: int) -> int:
    """Keep the work bounded: a Ward tree on a big bag costs O(pieces^2)."""
    return max(32, min(CANDIDATE_LIMIT, 400_000 // max(1, pieces * pieces)))


def _shortlist(entries: list[dict], need: int, survivors: list[dict], scales: list[dict],
               limit: int) -> list[dict]:
    """Keep the closest pieces when the raw combination count is too large.

    Only used for unusually large ledgers.  Pieces are ranked by standardised
    distance to the surviving pieces so the combinations that can plausibly
    stay under the Ward threshold are examined first.
    """
    if comb(max(len(entries), need), need) <= limit:
        return entries
    if survivors:
        centre = tuple(sum(values) / len(survivors) for values in
                       zip(*(piece_point(piece, scales) for piece in survivors)))
    else:
        centre = tuple(0.0 for _ in FEATURES)
    ranked = sorted(entries, key=lambda entry: (dist(piece_point(entry['piece'], scales), centre),
                                                entry['source'] != 'spare',
                                                entry['piece']['piece_id']))
    kept = len(ranked)
    while kept > need and comb(kept, need) > limit:
        kept -= 1
    selected = ranked[:max(kept, min(need, len(ranked)))]
    order = {id(entry): index for index, entry in enumerate(entries)}
    return sorted(selected, key=lambda entry: order[id(entry)])


def _candidates(bag: dict, spares: list[dict], donors: list[tuple[str, dict]],
                scales: list[dict], options: dict) -> list[dict]:
    survivors = sorted((piece for piece in bag['pieces'] if piece['state'] == 'ok'),
                       key=lambda piece: piece['piece_id'])
    need = bag['original_pieces'] - len(survivors)
    if need < 0:
        return []
    if need == 0:
        if len(survivors) != bag['original_pieces']:
            return []
        passes, distance, sse = bag_passes(survivors, scales, options)
        if not passes:
            return []
        return [{'entries': [], 'ward_distance': distance, 'sse': sse,
                 'donor_pieces': 0, 'donor_bags': 0, 'piece_key': ()}]
    limit = _candidate_limit(bag['original_pieces'])
    pool = _shortlist(_all_entries(spares, donors), need, survivors, scales, limit)
    if len(pool) < need:
        return []
    results = []
    for combo in combinations(pool, need):
        members = survivors + [entry['piece'] for entry in combo]
        if len(members) != bag['original_pieces']:  # repairs must restore the original count
            continue
        passes, distance, sse = bag_passes(members, scales, options)
        if not passes:
            continue
        donor_entries = [entry for entry in combo if entry['source'] == 'donor']
        results.append({
            'entries': list(combo),
            'ward_distance': distance,
            'sse': sse,
            'donor_pieces': len(donor_entries),
            'donor_bags': len({entry['donor_bag_id'] for entry in donor_entries}),
            'piece_key': tuple(entry['piece']['piece_id'] for entry in combo),
        })
    results.sort(key=lambda item: (item['donor_bags'], item['donor_pieces'], item['ward_distance'],
                                   item['piece_key']))
    return results[:limit]


#: Candidates kept per bag for the exact search.  They are already sorted
#: best-first, so the best repair is always among the kept ones.
SEARCH_WIDTH = 160


def _leave_reason(bag: dict, spares: list[dict], donor_pieces: int, has_candidates: bool) -> str:
    survivors = sum(1 for piece in bag['pieces'] if piece['state'] == 'ok')
    missing = bag['original_pieces'] - survivors
    if len(spares) + donor_pieces < missing:
        return 'insufficient_material'
    if has_candidates:
        return 'material_allocated_elsewhere'
    return 'no_qualifying_replacement'


def plan_repair(bags: list[dict], spares: list[dict], scales: list[dict], options: dict) -> dict:
    """Build the best repair plan for the current bag state.

    ``bags`` entries need ``bag_id``, ``group_id``, ``status``,
    ``original_pieces`` and ``pieces`` (piece dicts with ``piece_id``,
    ``state`` and the three measurements).  ``spares`` are unassigned pieces
    held in stock or freed by an earlier dismantling.  Only bags whose status
    is ``packed`` or ``repaired`` are donors; ``broken`` bags are repair
    targets.  Claimed, dismantled and stock rows take no part as targets.
    """
    broken = sorted((bag for bag in bags if bag['status'] in TARGET_STATES), key=lambda bag: bag['bag_id'])
    donor_bags = sorted((bag for bag in bags if bag['status'] in DONOR_STATES), key=lambda bag: bag['bag_id'])
    intact_before = len(donor_bags)
    donors = [(bag['bag_id'], piece) for bag in donor_bags
              for piece in sorted(bag['pieces'], key=lambda p: p['piece_id']) if piece['state'] == 'ok']
    candidates = {bag['bag_id']: _candidates(bag, spares, donors, scales, options) for bag in broken}

    def search(component: list[dict], budget: list[int]) -> tuple[tuple, dict[str, dict | None], bool]:
        """Best assignment for one independent component.

        Components never compete for the same piece or donor bag, so the local
        optimum combines into the global optimum.  Returns ``(intact_delta,
        -donor_bags)``, the assignment and whether the node budget ran out.
        """
        local_best: dict = {'score': None, 'assignment': None}
        local: dict[str, dict | None] = {}
        # Fail first: bags with the fewest feasible candidates go first.
        ordered = sorted(component, key=lambda bag: (
            min((len(candidate['entries']) for candidate in candidates[bag['bag_id']]),
                default=10 ** 9), bag['bag_id']))
        local_exhausted = False

        def visit(index: int, repaired: int, used: set[str], donor_used: set[str],
                  max_distance: float, total_distance: float) -> None:
            nonlocal local_exhausted
            if local_exhausted:
                return
            budget[0] -= 1
            if budget[0] < 0:
                local_exhausted = True
                return
            if local_best['score'] is not None:
                optimistic = repaired - len(donor_used) + (len(ordered) - index)
                best_intact, best_donors = local_best['score']
                if optimistic < best_intact:
                    return
                # Donor bags can only grow down the branch, so an equal intact
                # count with no donor advantage cannot beat the incumbent.
                if optimistic == best_intact and -len(donor_used) <= best_donors:
                    return
            if index == len(ordered):
                score = (repaired - len(donor_used), -len(donor_used))
                if local_best['score'] is None or score > local_best['score']:
                    local_best['score'] = score
                    local_best['assignment'] = dict(local)
                return
            bag = ordered[index]
            local[bag['bag_id']] = None
            visit(index + 1, repaired, used, donor_used, max_distance, total_distance)
            for candidate in candidates[bag['bag_id']][:SEARCH_WIDTH]:
                ids = {entry['piece']['piece_id'] for entry in candidate['entries']}
                if ids & used:
                    continue
                new_donors = {entry['donor_bag_id'] for entry in candidate['entries']
                              if entry['source'] == 'donor'} - donor_used
                local[bag['bag_id']] = candidate
                visit(index + 1, repaired + 1, used | ids, donor_used | new_donors,
                      max(max_distance, candidate['ward_distance']),
                      total_distance + candidate['ward_distance'])
            local[bag['bag_id']] = None

        # Seed with a deterministic greedy pass so a truncated search still
        # returns a usable, reproducible plan.
        used: set[str] = set()
        donor_used: set[str] = set()
        greedy: dict[str, dict | None] = {}
        repaired = 0
        max_distance = 0.0
        total_distance = 0.0
        for bag in ordered:
            greedy[bag['bag_id']] = None
            for candidate in candidates[bag['bag_id']]:
                ids = {entry['piece']['piece_id'] for entry in candidate['entries']}
                if ids & used:
                    continue
                new_donors = {entry['donor_bag_id'] for entry in candidate['entries']
                              if entry['source'] == 'donor'} - donor_used
                greedy[bag['bag_id']] = candidate
                used |= ids
                donor_used |= new_donors
                repaired += 1
                max_distance = max(max_distance, candidate['ward_distance'])
                total_distance += candidate['ward_distance']
                break
        local_best['score'] = (repaired - len(donor_used), -len(donor_used))
        local_best['assignment'] = greedy

        visit(0, 0, set(), set(), 0.0, 0.0)
        return local_best['score'], local_best['assignment'], local_exhausted

    def components() -> list[list[dict]]:
        """Group broken bags that compete for the same material."""
        spare_of = {bag['bag_id']: {entry['piece']['piece_id']
                                    for candidate in candidates[bag['bag_id']]
                                    for entry in candidate['entries']
                                    if entry['source'] == 'spare'} for bag in broken}
        donor_of = {bag['bag_id']: {entry['donor_bag_id']
                                    for candidate in candidates[bag['bag_id']]
                                    for entry in candidate['entries']
                                    if entry['source'] == 'donor'} for bag in broken}
        parent = list(range(len(broken)))

        def find(item: int) -> int:
            while parent[item] != item:
                parent[item] = parent[parent[item]]
                item = parent[item]
            return item

        for i, bag in enumerate(broken):
            for j in range(i + 1, len(broken)):
                other = broken[j]['bag_id']
                if (spare_of[bag['bag_id']] & spare_of[other]
                        or donor_of[bag['bag_id']] & donor_of[other]
                        or other in donor_of[bag['bag_id']]
                        or bag['bag_id'] in donor_of[other]):
                    parent[find(i)] = find(j)
        groups: dict[int, list[dict]] = {}
        for index, bag in enumerate(broken):
            groups.setdefault(find(index), []).append(bag)
        return list(groups.values())

    repaired = 0
    chosen: dict[str, dict | None] = {}
    exhausted = False
    groups = components()
    budget_per_component = max(2_000, NODE_LIMIT // max(1, len(groups)))
    for component in groups:
        score, local, local_exhausted = search(component, [budget_per_component])
        exhausted = exhausted or local_exhausted
        repaired += score[0]
        chosen.update(local)

    plan_bags = []
    donor_usage: dict[str, list[str]] = {}
    spare_used = 0
    for bag in broken:
        candidate = chosen.get(bag['bag_id'])
        survivors = [piece for piece in bag['pieces'] if piece['state'] == 'ok']
        entry = {'bag_id': bag['bag_id'], 'group_id': bag['group_id'],
                 'original_pieces': bag['original_pieces'], 'surviving_pieces': len(survivors),
                 'missing_pieces': bag['original_pieces'] - len(survivors),
                 'action': 'leave', 'replacements': [], 'ward_distance_after': None,
                 'passes': False,
                 'reason': _leave_reason(bag, spares, len(donors), bool(candidates[bag['bag_id']]))}
        if candidate is not None:
            entry.update({'action': 'repair', 'ward_distance_after': candidate['ward_distance'],
                          'passes': True, 'reason': ''})
            for item in candidate['entries']:
                piece = item['piece']
                entry['replacements'].append({
                    'piece_id': piece['piece_id'], 'lot_id': piece.get('lot_id', ''),
                    'long_mm': piece['long_mm'], 'short_mm': piece['short_mm'],
                    'tone_lstar': piece['tone_lstar'], 'from': item['source'],
                    'donor_bag_id': item['donor_bag_id']})
                if item['source'] == 'donor':
                    donor_usage.setdefault(item['donor_bag_id'], []).append(piece['piece_id'])
                else:
                    spare_used += 1
        plan_bags.append(entry)

    donor_rows = []
    for bag in donor_bags:
        taken = sorted(donor_usage.get(bag['bag_id'], []))
        if taken:
            donor_rows.append({'bag_id': bag['bag_id'], 'group_id': bag['group_id'],
                               'pieces_taken': taken, 'pieces_freed': len(bag['pieces']) - len(taken)})
    repaired = sum(1 for entry in plan_bags if entry['action'] == 'repair')
    return {
        'bags': plan_bags,
        'donors': donor_rows,
        'summary': {
            'broken_bags': len(broken), 'repaired_bags': repaired,
            'unrepaired_bags': len(broken) - repaired,
            'intact_bags_before': intact_before,
            'intact_bags_after': intact_before - len(donor_rows) + repaired,
            'donor_bags': len(donor_rows),
            'spares_used': spare_used,
            'spares_available': len(spares),
            'search_exhausted': exhausted,
        },
        'options': {'min_kit_pieces': options['min_kit_pieces'],
                    'max_ward_distance': options['max_ward_distance']},
    }
