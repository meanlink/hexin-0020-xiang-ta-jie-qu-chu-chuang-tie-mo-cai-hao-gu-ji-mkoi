"""Pure batch roll-allocation solver.

Each window must take exactly one roll. A window only contributes candidates
whose cut method is compliant *and* whose scrap allowance could be estimated.
The best complete assignment minimises, in order:

1. total reserved length across the whole batch (mm);
2. number of distinct rolls consumed;
3. a stable signature so equal solutions are reproducible.

Everything here works on plain data structures; database and model calls live
in the batch service.
"""


def plan_allocation(window_candidates, capacities):
    """Return the best full assignment, or None when no full assignment exists.

    ``window_candidates`` is a list (one entry per window) of candidate dicts,
    each carrying at least ``roll_code`` and ``allowance_mm``.
    ``capacities`` maps roll code to the length still available (mm).
    The returned assignment is a list of candidate dicts in window order.
    """
    ordered = [
        sorted(list(candidates), key=lambda c: (c["allowance_mm"], c["roll_code"]))
        for candidates in window_candidates
    ]
    # Most constrained windows first; keep input order as a stable tie-breaker.
    order = sorted(range(len(ordered)), key=lambda i: (len(ordered[i]), i))
    floors = [min((c["allowance_mm"] for c in ordered[i]), default=None) for i in range(len(ordered))]
    if any(floor is None for floor in floors):
        return None

    remaining = dict(capacities)
    best = {"sum": None, "rolls": None, "signature": None, "picked": None}
    chosen = {}

    def signature(picked_by_window):
        return tuple(
            (window_idx, picked_by_window[window_idx]["roll_code"])
            for window_idx in sorted(picked_by_window)
        )

    def walk(depth, total, used_rolls):
        if depth == len(order):
            sig = signature(chosen)
            key = (total, len(used_rolls), sig)
            if best["sum"] is None or key < (best["sum"], best["rolls"], best["signature"]):
                best.update(sum=total, rolls=len(used_rolls), signature=sig, picked=dict(chosen))
            return

        window_idx = order[depth]
        # Lower bound on total length: every remaining window needs its cheapest candidate.
        bound = total + sum(floors[order[d]] for d in range(depth, len(order)))
        if best["sum"] is not None and bound > best["sum"]:
            return
        if best["rolls"] is not None and len(used_rolls) > best["rolls"]:
            return

        for candidate in ordered[window_idx]:
            roll = candidate["roll_code"]
            allowance = candidate["allowance_mm"]
            if remaining.get(roll, 0) < allowance:
                continue
            remaining[roll] -= allowance
            chosen[window_idx] = candidate
            walk(depth + 1, total + allowance, used_rolls | {roll})
            del chosen[window_idx]
            remaining[roll] += allowance

    walk(0, 0, frozenset())
    if best["picked"] is None:
        return None
    return [best["picked"][i] for i in range(len(ordered))]
