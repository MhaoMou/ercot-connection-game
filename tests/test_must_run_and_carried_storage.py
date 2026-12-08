"""Must-run site generators and Submission 1 batteries carried into Submission 2."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("highspy")

from ercot_game.base_load import carried_storage_from_submission1, grid_load_by_bus
from ercot_game.models import ConnectionPlan, GeneratorPlan, StoragePlan, TeamPlan
from tools.activsg2000.allocation import AllocationSite, allocate_sites
from tools.activsg2000.carried_storage import read_carried_storage, write_carried_storage
from tools.activsg2000.dcopf import clear_prepared_artifact_cache
from tools.activsg2000.plan_adapter import evaluate_plans_with_prepared_dcopf

HORIZON = 24
PERIODS = tuple(range(HORIZON))
PEAK = range(8, 16)
STORAGE = {"storage_solver": "monolithic", "storage_boundary_mode": "daily_exact_cycle"}


def _artifact(root: Path, *, bus_1=lambda t: 0.0, bus_2=lambda t: 0.0, expensive_mw: float = 0.0) -> Path:
    """Two buses joined by one 100 MW line; the sites sit at bus 2.

    The grid has 100 MW at $20/MWh at bus 1 and, with ``expensive_mw``,
    more at $200/MWh, so the price is $200 when bus 1 demand needs it.
    """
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
        f"cheap,1,0.0,{100.0 if expensive_mw else 1000.0},20.0,1,thermal\n"
    )
    if expensive_mw:
        generators += f"dear,1,0.0,{expensive_mw},200.0,1,thermal\n"
    (root / "generator_catalog.csv").write_text(generators, encoding="utf-8")
    (root / "generator_limits.csv").write_text(generators, encoding="utf-8")
    rows = ["period,1,2"] + [f"{t},{float(bus_1(t))},{float(bus_2(t))}" for t in PERIODS]
    (root / "demand_bus.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    clear_prepared_artifact_cache()
    return root


def _plan(team_id, connection_mw, generator_mw=0.0, power_mw=0.0, profile=1.0) -> TeamPlan:
    return TeamPlan(
        team_id,
        connections=(ConnectionPlan("s1", "2", connection_mw, (profile,) * HORIZON),),
        generators=(GeneratorPlan("gen", "s1", generator_mw, 150.0),) if generator_mw else (),
        storages=(StoragePlan("bat", "s1", power_mw, 4.0 * power_mw),) if power_mw else (),
    )


def _peaky(root: Path, **kwargs) -> Path:
    # $200/MWh in hours 8-15, $20/MWh otherwise.
    return _artifact(root, bus_1=lambda t: 150.0 if t in PEAK else 0.0, expensive_mw=1000.0, **kwargs)


def test_generator_runs_even_when_the_grid_is_cheaper(tmp_path) -> None:
    artifact = _artifact(tmp_path / "net")
    dispatch = evaluate_plans_with_prepared_dcopf(artifact, (_plan("team-a", 50.0, 30.0),), period_indices=PERIODS)
    for period in dispatch.periods:
        assert period.generator_dispatch_mw_by_team["team-a"]["gen"] == pytest.approx(30.0, abs=1e-6)
        assert period.grid_purchase_mw_by_team["team-a"] == pytest.approx(20.0, abs=1e-6)
        assert abs(float(period.dcopf.balance_dual_by_bus["2"])) == pytest.approx(20.0, abs=1e-6)


def test_generator_output_is_capped_at_the_site_load(tmp_path) -> None:
    artifact = _artifact(tmp_path / "net")
    plan = _plan("team-a", 50.0, 30.0, profile=0.4)  # 20 MW of load
    dispatch = evaluate_plans_with_prepared_dcopf(artifact, (plan,), period_indices=PERIODS)
    for period in dispatch.periods:
        assert period.generator_dispatch_mw_by_team["team-a"]["gen"] == pytest.approx(20.0, abs=1e-6)
        assert period.grid_purchase_mw_by_team["team-a"] == pytest.approx(0.0, abs=1e-6)


def test_battery_discharges_at_most_the_load_net_of_generation(tmp_path) -> None:
    artifact = _peaky(tmp_path / "net")
    plan = _plan("team-a", 50.0, 30.0, power_mw=40.0)
    dispatch = evaluate_plans_with_prepared_dcopf(artifact, (plan,), period_indices=PERIODS, **STORAGE)
    discharge = [period.storage_discharge_mw_by_team["team-a"]["bat"] for period in dispatch.periods]
    assert max(discharge) == pytest.approx(20.0, abs=1e-6)  # 50 MW load - 30 MW generation
    for period in dispatch.periods:
        assert period.generator_dispatch_mw_by_team["team-a"]["gen"] == pytest.approx(30.0, abs=1e-6)


def _carry(artifact: Path, owner_load_mw: float, power_mw: float = 40.0, owner: str = "team-x") -> None:
    write_carried_storage(
        artifact,
        [(f"s1:{owner}:bat", owner, "2", power_mw, 4.0 * power_mw)],
        [(t, owner, "2", owner_load_mw) for t in PERIODS],
    )


def test_carried_battery_is_dispatched_centrally_and_not_scored(tmp_path) -> None:
    # Submission 1 left 25 MW of load at bus 2 (in the base demand) and a
    # 40 MW / 160 MWh battery that may discharge at most that 25 MW.
    artifact = _peaky(tmp_path / "net", bus_2=lambda t: 25.0)
    _carry(artifact, 25.0)
    dispatch = evaluate_plans_with_prepared_dcopf(
        artifact, (_plan("team-b", 10.0),), period_indices=PERIODS, **STORAGE
    )
    net = [period.carried_storage_net_mw["s1:team-x:bat"] for period in dispatch.periods]
    assert max(net) == pytest.approx(25.0, abs=1e-6)  # discharges in the peak, up to its owner's load
    assert min(net) < -1.0  # and charges off-peak
    assert sum(net) == pytest.approx(0.0, abs=1e-6)  # half full at the start and the end of the day
    for period in dispatch.periods:
        assert period.storage_discharge_mw_by_team == {"team-b": {}}
        assert set(period.submitted_load_mw_by_team) == {"team-b"}


def test_allocation_counts_the_carried_battery(tmp_path) -> None:
    # Bus 2 room: 70 MW off-peak, 55 MW in hours 8-15.  A carried 10 MW /
    # 40 MWh battery can charge 20 MWh before the peak and discharge 40 MWh
    # in it: 5 MW in each of the 8 peak hours, so a 100 MW site gets
    # alpha = 0.60 instead of 0.55.
    def site():
        return AllocationSite("team-b", "s1", "2", 100.0, (1.0 * 100.0,) * HORIZON)

    plain = _artifact(tmp_path / "plain", bus_2=lambda t: 45.0 if t in PEAK else 30.0)
    without = allocate_sites(plain, [site()], period_indices=PERIODS, block_periods=24, solver_backend="highs")
    carried = _artifact(tmp_path / "carried", bus_2=lambda t: 45.0 if t in PEAK else 30.0)
    _carry(carried, 30.0, power_mw=10.0)
    with_battery = allocate_sites(carried, [site()], period_indices=PERIODS, block_periods=24, solver_backend="highs")
    assert without.alpha_by_site[("team-b", "s1")] == pytest.approx(0.55, abs=1e-4)
    assert with_battery.alpha_by_site[("team-b", "s1")] == pytest.approx(0.60, abs=1e-4)


def test_allocation_treats_the_generator_as_must_run(tmp_path) -> None:
    # 70 MW of room; a 100 MW site with a 50 MW generator asks 50 MW of the
    # grid, and a plain 60 MW site shares the rest: equal (1 - alpha).
    artifact = _artifact(tmp_path / "net", bus_2=lambda t: 30.0)
    sites = [
        AllocationSite("team-a", "s1", "2", 100.0, (100.0,) * HORIZON, generator_mw=50.0),
        AllocationSite("team-b", "s1", "2", 60.0, (60.0,) * HORIZON),
    ]
    result = allocate_sites(artifact, sites, period_indices=PERIODS, block_periods=24, solver_backend="highs")
    alpha_a = result.alpha_by_site[("team-a", "s1")]
    alpha_b = result.alpha_by_site[("team-b", "s1")]
    assert 50.0 * alpha_a + 60.0 * alpha_b == pytest.approx(70.0, abs=1e-3)
    assert alpha_a == pytest.approx(alpha_b, abs=1e-4)


def test_submission_1_rows_become_load_net_of_generation_and_carried_batteries(tmp_path) -> None:
    rows = [
        {"period_index": t, "team_id": "team05", "site_id": "a", "bus_id": "2", "load_mw": 20.0,
         "generation_mw": 20.0, "storage_discharge_mw": 0.0, "storage_charge_mw": 0.0, "net_withdrawal_mw": 0.0}
        for t in (0, 1)
    ] + [
        {"period_index": t, "team_id": "team09", "site_id": "b", "bus_id": "2", "load_mw": 50.0,
         "generation_mw": 10.0, "storage_discharge_mw": 5.0 * t, "storage_charge_mw": 0.0, "net_withdrawal_mw": 0.0}
        for t in (0, 1)
    ]
    storage = [{"team_id": "team09", "site_id": "b", "storage_id": "bat", "bus_id": "2",
                "power_mw": 5.0, "energy_mwh": 20.0}]
    assert grid_load_by_bus(rows, 2) == {"2": pytest.approx([40.0, 40.0])}
    storages, owner_loads = carried_storage_from_submission1(rows, storage, 2)
    assert storages == [("s1:team09:bat", "team09", "2", 5.0, 20.0)]
    # Every team with a Submission 1 site at the bus has an owner load there,
    # with or without a battery (team05's generator covers its load).
    assert owner_loads == [
        (0, "team05", "2", 0.0), (0, "team09", "2", 40.0), (1, "team05", "2", 0.0), (1, "team09", "2", 40.0)
    ]
    write_carried_storage(tmp_path, storages, owner_loads)
    carried = read_carried_storage(tmp_path)
    assert carried.storages == (("s1:team09:bat", "team09", "2", 5.0, 20.0),)
    assert carried.owner_load("team09", "2", 1) == 40.0


def test_plans_that_fit_only_with_batteries_are_dispatched_jointly(tmp_path) -> None:
    # Bus 2 room: 70 MW off-peak, 55 MW in hours 8-15.  A 60 MW site fits
    # only if its 10 MW / 40 MWh battery discharges 5 MW in the peak, so the
    # all-idle start of the Benders route is infeasible; the exact daily LP
    # dispatches it instead of failing.
    artifact = _artifact(tmp_path / "net", bus_2=lambda t: 45.0 if t in PEAK else 30.0)
    plan = _plan("team-b", 60.0, power_mw=10.0)
    dispatch = evaluate_plans_with_prepared_dcopf(
        artifact, (plan,), period_indices=PERIODS, storage_boundary_mode="daily_exact_cycle"
    )
    for period in dispatch.periods:
        if period.period_index in PEAK:
            assert period.storage_discharge_mw_by_team["team-b"]["bat"] == pytest.approx(5.0, abs=1e-6)


def test_carried_battery_also_serves_its_team_submission_2_load(tmp_path) -> None:
    # team-b left 5 MW of Submission 1 load (net of generation) and a 40 MW
    # battery at bus 2, and adds a 10 MW site there in Submission 2: the
    # battery may discharge up to 15 MW, its team's whole load at the bus.
    artifact = _peaky(tmp_path / "own", bus_2=lambda t: 5.0)
    _carry(artifact, 5.0, owner="team-b")
    dispatch = evaluate_plans_with_prepared_dcopf(
        artifact, (_plan("team-b", 10.0),), period_indices=PERIODS, **STORAGE
    )
    net = [period.carried_storage_net_mw["s1:team-b:bat"] for period in dispatch.periods]
    assert max(net) == pytest.approx(15.0, abs=1e-6)
    # Another team's new site does not raise the limit.
    other = _peaky(tmp_path / "other", bus_2=lambda t: 5.0)
    _carry(other, 5.0, owner="team-x")
    dispatch = evaluate_plans_with_prepared_dcopf(
        other, (_plan("team-b", 10.0),), period_indices=PERIODS, **STORAGE
    )
    assert max(period.carried_storage_net_mw["s1:team-x:bat"] for period in dispatch.periods) == pytest.approx(
        5.0, abs=1e-6
    )
    # Submission 2 scores do not include the carried battery.
    for period in dispatch.periods:
        assert period.storage_discharge_mw_by_team == {"team-b": {}}


def test_allocation_lets_a_carried_battery_serve_its_team_new_site(tmp_path) -> None:
    # As above, but the carried battery's team has no Submission 1 load left
    # at the bus (its generator covered it): it may serve only its team's
    # new site.  Owned by team-b it lifts team-b's site to 0.60; owned by
    # another team it cannot discharge, and the site gets 0.55.
    def alpha(owner: str) -> float:
        artifact = _artifact(tmp_path / owner, bus_2=lambda t: 45.0 if t in PEAK else 30.0)
        _carry(artifact, 0.0, power_mw=10.0, owner=owner)
        site = AllocationSite("team-b", "s1", "2", 100.0, (100.0,) * HORIZON)
        result = allocate_sites(artifact, [site], period_indices=PERIODS, block_periods=24, solver_backend="highs")
        return result.alpha_by_site[("team-b", "s1")]

    assert alpha("team-b") == pytest.approx(0.60, abs=1e-4)
    assert alpha("team-x") == pytest.approx(0.55, abs=1e-4)


def _submission_1_load(artifact: Path, owner: str, load_mw: float) -> None:
    """A Submission 1 site of ``owner`` at bus 2, with no carried battery."""
    write_carried_storage(artifact, [], [(t, owner, "2", load_mw) for t in PERIODS])


def test_submission_1_load_counts_where_the_team_carried_no_battery(tmp_path) -> None:
    # team-b left 5 MW of Submission 1 load at bus 2 but no battery, and adds
    # a 10 MW site with a 40 MW battery there: the battery may discharge up
    # to 15 MW, its team's whole load at the bus.
    artifact = _peaky(tmp_path / "net", bus_2=lambda t: 5.0)
    _submission_1_load(artifact, "team-b", 5.0)
    dispatch = evaluate_plans_with_prepared_dcopf(
        artifact, (_plan("team-b", 10.0, power_mw=40.0),), period_indices=PERIODS, **STORAGE
    )
    discharge = [period.storage_discharge_mw_by_team["team-b"]["bat"] for period in dispatch.periods]
    assert max(discharge) == pytest.approx(15.0, abs=1e-6)


def test_allocation_counts_submission_1_load_where_the_team_carried_no_battery(tmp_path) -> None:
    # Bus 2 room: 70 MW off-peak, 55 MW in hours 8-15.  team-b adds a 1 MW
    # site with a 10 MW / 40 MWh battery; team-c adds a 100 MW site.  If
    # team-b's 20 MW of Submission 1 load at the bus counts, its battery can
    # discharge 5 MW in every peak hour and team-c gets alpha = 0.59; if not,
    # the battery may discharge only 1 MW and team-c gets 0.55.
    def alpha(owner: str) -> float:
        artifact = _artifact(tmp_path / owner, bus_2=lambda t: 45.0 if t in PEAK else 30.0)
        _submission_1_load(artifact, owner, 20.0)
        sites = [
            AllocationSite("team-b", "b", "2", 1.0, (1.0,) * HORIZON, storage_power_mw=10.0, storage_energy_mwh=40.0),
            AllocationSite("team-c", "c", "2", 100.0, (100.0,) * HORIZON),
        ]
        result = allocate_sites(artifact, sites, period_indices=PERIODS, block_periods=24, solver_backend="highs")
        assert result.alpha_by_site[("team-b", "b")] == pytest.approx(1.0, abs=1e-4)
        return result.alpha_by_site[("team-c", "c")]

    assert alpha("team-b") == pytest.approx(0.59, abs=1e-4)
    assert alpha("team-x") == pytest.approx(0.55, abs=1e-4)


def _gurobi_or_skip() -> None:
    from tools.activsg2000.dcopf import gurobi_is_available

    if not gurobi_is_available():
        pytest.skip("Gurobi is not available")


def test_gurobi_feasibility_check_leaves_a_feasible_horizon_to_highs(tmp_path) -> None:
    _gurobi_or_skip()
    from tools.activsg2000.dcopf import solve_prepared_horizon

    artifact = _artifact(tmp_path / "net", bus_2=lambda t: 45.0 if t in PEAK else 30.0)
    demand = ({"2": 50.0},) * HORIZON
    highs = solve_prepared_horizon(artifact, period_indices=PERIODS, additional_demand_mw_by_period=demand)
    checked = solve_prepared_horizon(
        artifact,
        period_indices=PERIODS,
        additional_demand_mw_by_period=demand,
        feasibility_backend="gurobi",
        solver_threads=2,
    )
    # HiGHS solves both, so dispatch and prices are identical.
    assert [p.generation_mw for p in checked.periods] == [p.generation_mw for p in highs.periods]
    assert [p.balance_dual_by_bus for p in checked.periods] == [p.balance_dual_by_bus for p in highs.periods]


def test_gurobi_feasibility_check_proves_a_horizon_infeasible(tmp_path) -> None:
    _gurobi_or_skip()
    from tools.activsg2000.dcopf import DCOPFInfeasible, solve_prepared_horizon

    # 45 + 60 MW at bus 2 in the peak exceeds the 100 MW line.
    artifact = _artifact(tmp_path / "net", bus_2=lambda t: 45.0 if t in PEAK else 30.0)
    with pytest.raises(DCOPFInfeasible, match="Gurobi"):
        solve_prepared_horizon(
            artifact,
            period_indices=PERIODS,
            additional_demand_mw_by_period=({"2": 60.0},) * HORIZON,
            feasibility_backend="gurobi",
        )


def test_plans_that_do_not_fit_even_with_batteries_fail_fast_with_gurobi(tmp_path) -> None:
    _gurobi_or_skip()
    from tools.activsg2000.dcopf import DCOPFInfeasible

    # 15 MW short in the peak, but the battery has only 10 MW: the exact daily
    # LP (after the Benders all-idle start fails) is infeasible, and Gurobi
    # proves it, which sends the plans to the allocation.
    artifact = _artifact(tmp_path / "net", bus_2=lambda t: 45.0 if t in PEAK else 30.0)
    plan = _plan("team-b", 70.0, power_mw=10.0)
    with pytest.raises(DCOPFInfeasible, match="Gurobi"):
        evaluate_plans_with_prepared_dcopf(
            artifact,
            (plan,),
            period_indices=PERIODS,
            storage_boundary_mode="daily_exact_cycle",
            storage_solver_backend="gurobi",
        )
