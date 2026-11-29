from domain.batch_planner import plan_allocation


def cand(roll, allowance):
    return {"roll_code": roll, "allowance_mm": allowance}


def picked_rolls(assignment):
    return [item["roll_code"] for item in assignment]


def test_minimum_total_reserved_wins():
    windows = [
        [cand("R1", 100), cand("R2", 120)],
        [cand("R1", 100), cand("R2", 80)],
    ]
    # R1+R1 = 200, R1+R2 = 180, R2+R1 = 220, R2+R2 = 200 -> best 180.
    assignment = plan_allocation(windows, {"R1": 1000, "R2": 1000})
    assert picked_rolls(assignment) == ["R1", "R2"]
    assert sum(c["allowance_mm"] for c in assignment) == 180


def test_equal_total_prefers_fewer_rolls():
    windows = [
        [cand("R1", 100), cand("R2", 100)],
        [cand("R1", 100), cand("R3", 100)],
    ]
    # Every full assignment totals 200; the single-roll option (R1, R1) wins.
    assignment = plan_allocation(windows, {"R1": 1000, "R2": 1000, "R3": 1000})
    assert picked_rolls(assignment) == ["R1", "R1"]


def test_one_roll_per_window_shared_capacity_is_enforced():
    # Both windows only fit R1, but R1 cannot host both allowances.
    windows = [
        [cand("R1", 600)],
        [cand("R1", 600)],
    ]
    assert plan_allocation(windows, {"R1": 1000}) is None
    assignment = plan_allocation(windows, {"R1": 1200})
    assert picked_rolls(assignment) == ["R1", "R1"]


def test_window_without_candidates_rejects_whole_batch():
    windows = [
        [cand("R1", 100)],
        [],
    ]
    assert plan_allocation(windows, {"R1": 1000}) is None


def test_capacity_shortage_on_every_combination_returns_none():
    windows = [
        [cand("R1", 700), cand("R2", 700)],
        [cand("R1", 700), cand("R2", 700)],
    ]
    # Each roll only holds one window; two windows need two rolls but both must
    # split and neither roll has room for two -> still feasible via one each.
    assert plan_allocation(windows, {"R1": 700, "R2": 700}) is not None
    # Now R2 is too short for even one window, leaving R1 unable to cover both.
    assert plan_allocation(windows, {"R1": 900, "R2": 100}) is None


def test_cheapest_candidate_unavailable_falls_back_to_next():
    windows = [
        [cand("R1", 100), cand("R2", 150)],
    ]
    assignment = plan_allocation(windows, {"R1": 50, "R2": 1000})
    assert picked_rolls(assignment) == ["R2"]


def test_result_is_reproducible_and_in_window_order():
    windows = [
        [cand("R2", 90), cand("R1", 100)],
        [cand("R1", 80), cand("R2", 95)],
        [cand("R3", 70), cand("R1", 85)],
    ]
    first = plan_allocation(windows, {"R1": 1000, "R2": 1000, "R3": 1000})
    second = plan_allocation(windows, {"R1": 1000, "R2": 1000, "R3": 1000})
    assert picked_rolls(first) == picked_rolls(second)
    assert len(first) == 3


def test_more_constrained_window_does_not_block_solution():
    # The first window has a single option; the solver must reserve it before
    # exploring the flexible window, otherwise it can miss the only solution.
    windows = [
        [cand("R1", 500)],
        [cand("R1", 500), cand("R2", 500)],
    ]
    assignment = plan_allocation(windows, {"R1": 500, "R2": 1000})
    assert picked_rolls(assignment) == ["R1", "R2"]
