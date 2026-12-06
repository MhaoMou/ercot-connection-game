"""Deterministic split of private generation among co-located team generators."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("highspy")

from ercot_game.batch_evaluation import generator_energy_mwh_by_day
from ercot_game.csv_submission import TEAM_GENERATOR_COST_CURVE
from ercot_game.models import ConnectionPlan, GeneratorPlan, TeamPlan
from tools.activsg2000.dcopf import clear_prepared_artifact_cache
from tools.activsg2000.plan_adapter import evaluate_plans_with_prepared_dcopf

DAYS = 2
HORIZON = 24 * DAYS
PERIODS = tuple(range(HORIZON))


def _artifact(root: Path) -> Path:
    """Bus 1 (cheap grid) -- 100 MW line -- bus 2 (sites); hosting dips to 75 MW at 18-19h."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "bus.csv").write_text("bus_id,type\n1,3\n2,1\n", encoding="utf-8")
    (root / "bus_load_base.csv").write_text("bus_id,base_load_mw\n1,0.0\n2,0.0\n", encoding="utf-8")
    (root / "branch_limits.csv").write_text(
        "branch_id,from_bus_id,to_bus_id,reactance_pu,thermal_limit_mva,status\nbr1,1,2,0.1,100.0,1\n",
        encoding="utf-8",
    )
    (root / "dcline.csv").write_text("status,from_bus_id,to_bus_id,Pt\n", encoding="utf-8")
    generators = (
        "generator_id,bus_id,p_min_mw,p_max_mw,marginal_cost_c1_per_mwh,status,profile_type\n"
        "g1,1,0.0,1000.0,20.0,1,thermal\n"
    )
    (root / "generator_catalog.csv").write_text(generators, encoding="utf-8")
    (root / "generator_limits.csv").write_text(generators, encoding="utf-8")
    rows = ["period,1,2"] + [
        f"{t},0.0,{25.0 if t % 24 in (18, 19) else 0.0}" for t in PERIODS
    ]
    (root / "demand_bus.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    clear_prepared_artifact_cache()
    return root


def _plan(team_id: str, connection_mw: float, generator_mw: float, bus_id: str = "2") -> TeamPlan:
    return TeamPlan(
        team_id=team_id,
        connections=(ConnectionPlan("site-1", bus_id, connection_mw, (1.0,) * HORIZON),),
        generators=(GeneratorPlan("gen-1", "site-1", generator_mw, 0.0),),
    )


def _fuel(amount: float, capacity: float) -> float:
    cost, remaining = 0.0, amount
    for fraction, price in TEAM_GENERATOR_COST_CURVE:
        take = min(remaining, fraction * capacity)
        cost += take * price
        remaining -= take
    return cost


def _team_metrics(dispatch, plan: TeamPlan) -> dict[str, float]:
    capacity = plan.generators[0].capacity_mw
    fuel = energy_cost = generation = 0.0
    for period in dispatch.periods:
        amount = period.generator_dispatch_mw_by_team[plan.team_id]["gen-1"]
        generation += amount
        fuel += _fuel(amount, capacity)
        lmp = period.dcopf.balance_dual_by_bus
        energy_cost += sum(
            mw * max(0.0, lmp[bus]) for bus, mw in period.grid_purchase_mw_by_team_by_bus[plan.team_id].items()
        )
    return {"fuel": fuel, "energy_cost": energy_cost, "generation": generation}


def _bus_total(period, bus_id="2") -> float:
    return sum(
        mw for generator_id, mw in period.dcopf.generation_mw.items() if generator_id.startswith("student:")
    )


ROUTES = (pytest.param({}, id="hourly"),)


@pytest.mark.parametrize("kwargs", ROUTES)
def test_identical_colocated_teams_get_identical_outcomes(tmp_path, kwargs) -> None:
    artifact = _artifact(tmp_path / "toy")
    plans = (_plan("team-a", 50.0, 30.0), _plan("team-b", 50.0, 30.0))
    solved = evaluate_plans_with_prepared_dcopf(artifact, plans, period_indices=PERIODS, **kwargs)
    a, b = (_team_metrics(solved, plan) for plan in plans)
    assert a == pytest.approx(b, abs=1e-6)
    # Must-run: each generator offsets 30 MW of its site's load in every hour.
    assert a["generation"] == pytest.approx(30.0 * HORIZON)
    assert solved.generator_split_fallbacks == ()
    for plan in plans:
        assert generator_energy_mwh_by_day(solved, plan.team_id)["gen-1"] == pytest.approx([30.0 * 24] * DAYS)


@pytest.mark.parametrize("kwargs", ROUTES)
def test_unequal_capacities_run_at_capacity(tmp_path, kwargs) -> None:
    artifact = _artifact(tmp_path / "toy")
    plans = (_plan("team-a", 50.0, 40.0), _plan("team-b", 50.0, 20.0))
    dispatch = evaluate_plans_with_prepared_dcopf(artifact, plans, period_indices=PERIODS, **kwargs)
    for period in dispatch.periods:
        assert period.generator_dispatch_mw_by_team["team-a"]["gen-1"] == pytest.approx(40.0, abs=1e-9)
        assert period.generator_dispatch_mw_by_team["team-b"]["gen-1"] == pytest.approx(20.0, abs=1e-9)


def test_generator_is_capped_at_its_own_site_load(tmp_path) -> None:
    # team-a's site is only 10 MW, so its 30 MW generator runs at 10 MW.
    artifact = _artifact(tmp_path / "toy")
    plans = (_plan("team-a", 10.0, 30.0), _plan("team-b", 90.0, 30.0))
    dispatch = evaluate_plans_with_prepared_dcopf(artifact, plans, period_indices=PERIODS)
    assert dispatch.generator_split_fallbacks == ()
    for period in dispatch.periods:
        a = period.generator_dispatch_mw_by_team["team-a"]["gen-1"]
        b = period.generator_dispatch_mw_by_team["team-b"]["gen-1"]
        assert (a, b) == pytest.approx((10.0, 30.0), abs=1e-6)
