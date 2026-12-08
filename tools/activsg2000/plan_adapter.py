"""Bridge canonical student plans into the prepared Texas DCOPF."""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from numbers import Real
from pathlib import Path
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from ercot_game.models import ConnectionPlan, GeneratorPlan, StoragePlan, TeamPlan
from ercot_game.csv_submission import TEAM_GENERATOR_COST_CURVE

from .carried_storage import CarriedStorage, read_carried_storage
from .dcopf import (
    DCOPFBendersDiagnostics,
    DCOPFInfeasible,
    DCOPFUnresolved,
    DCOPFResult,
    Generator,
    StorageDispatchAsset,
    _prepared_period_inputs,
    load_prepared_artifact,
    proportional_generator_split,
    solve_prepared_daily_blocks,
    solve_prepared_horizon,
    solve_prepared_horizon_benders,
    solve_prepared_period,
)


@dataclass(frozen=True)
class PlanPeriodResult:
    period_index: int
    dcopf: DCOPFResult
    submitted_load_mw: float


@dataclass(frozen=True)
class PlanDispatchResult:
    team_id: str
    periods: tuple[PlanPeriodResult, ...]
    time_step_hours: float = 1.0
    final_storage_soc_mwh_by_storage: dict[str, float] | None = None

    @property
    def total_submitted_load_mwh(self) -> float:
        return sum(item.submitted_load_mw for item in self.periods) * self.time_step_hours


@dataclass(frozen=True)
class BatchPeriodResult:
    period_index: int
    dcopf: DCOPFResult
    submitted_load_mw_by_team: dict[str, float]
    generator_dispatch_mw_by_team: dict[str, dict[str, float]]
    grid_purchase_mw_by_team: dict[str, float] | None = None
    grid_purchase_mw_by_team_by_bus: dict[str, dict[str, float]] | None = None
    storage_charge_mw_by_team: dict[str, dict[str, float]] | None = None
    storage_discharge_mw_by_team: dict[str, dict[str, float]] | None = None
    storage_soc_mwh_by_team: dict[str, dict[str, float]] | None = None
    # Carried (Submission 1) batteries: net discharge MW (negative charges).
    carried_storage_net_mw: dict[str, float] | None = None


@dataclass(frozen=True)
class BatchDispatchResult:
    team_ids: tuple[str, ...]
    periods: tuple[BatchPeriodResult, ...]
    service_fraction_by_team: dict[str, float] | None = None
    final_storage_soc_mwh_by_team: dict[str, dict[str, float]] | None = None
    solver_diagnostics: DCOPFBendersDiagnostics | None = None
    # Bus-periods/bus-days where the co-located generator tie-break could not
    # be applied and the solver's own split was kept (see
    # ``_colocated_generator_tie_break``).
    generator_split_fallbacks: tuple[dict[str, object], ...] = ()

    @property
    def final_soc_mwh_by_team(self) -> dict[str, dict[str, float]]:
        """Compatibility alias for persisted end-of-round storage state."""
        return self.final_storage_soc_mwh_by_team or {}


def _is_finite_number(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def _validate_period_indices(period_indices: tuple[int, ...]) -> None:
    if not period_indices:
        raise ValueError("period_indices must not be empty")
    if any(not isinstance(index, int) or isinstance(index, bool) for index in period_indices):
        raise ValueError("period_indices must contain integers")
    if len(set(period_indices)) != len(period_indices):
        raise ValueError("period_indices must not contain duplicates")


def _student_generator_id(*parts: str) -> str:
    """Encode student generator identity without delimiter collisions."""
    return "student:" + "".join(f"{len(part)}:{part}" for part in parts)


def _student_generator_segment_id(*parts: str, segment: int) -> str:
    return _student_generator_id(*parts, f"segment-{segment}")


def normalize_plan_for_adapter(
    plan: TeamPlan,
    *,
    horizon: int | None = None,
) -> TeamPlan:
    """Expand site-only plans before any adapter validation or evaluation.

    The public adapter accepts both the frozen site schema and the legacy
    expanded connection schema. Keeping this normalization here makes the
    adapter boundary safe for direct callers as well as the round coordinator.
    """
    if not isinstance(plan, TeamPlan):
        raise ValueError("plan must be a TeamPlan")
    if horizon is not None and (not isinstance(horizon, int) or horizon <= 0):
        raise ValueError("horizon must be a positive integer")
    if not plan.sites and not any(
        connection.profile == () for connection in plan.connections
    ):
        return plan

    connections = list(plan.connections)
    connection_by_id: dict[str, ConnectionPlan] = {}
    for connection in connections:
        if connection.connection_id in connection_by_id:
            raise ValueError(f"duplicate connection ID in team {plan.team_id}")
        connection_by_id[connection.connection_id] = connection

    site_ids: set[str] = set()
    for site in plan.sites:
        if site.site_id in site_ids:
            raise ValueError(f"duplicate site_id: {site.site_id}")
        site_ids.add(site.site_id)
        site_connection = ConnectionPlan(
            connection_id=site.site_id,
            bus_id=site.bus_id,
            capacity_mw=site.connection_capacity_mw,
            profile=() if horizon is None else (1.0,) * horizon,
        )
        previous = connection_by_id.get(site.site_id)
        if previous is not None:
            if (
                previous.bus_id != site_connection.bus_id
                or previous.capacity_mw != site_connection.capacity_mw
            ):
                raise ValueError(
                    f"site {site.site_id} conflicts with its connection specification"
                )
        else:
            connections.append(site_connection)
            connection_by_id[site.site_id] = site_connection

    if horizon is not None:
        connections = [
            ConnectionPlan(
                connection_id=connection.connection_id,
                bus_id=connection.bus_id,
                capacity_mw=connection.capacity_mw,
                profile=(1.0,) * horizon
                if not connection.profile
                else connection.profile,
            )
            for connection in connections
        ]

    generators = list(plan.generators)
    generator_sites = {generator.connection_id for generator in generators}
    storages = list(plan.storages)
    storage_sites = {storage.connection_id for storage in storages}
    for site in plan.sites:
        if site.site_id not in generator_sites and site.generator_capacity_mw != 0:
            generators.append(
                GeneratorPlan(
                    generator_id=f"generator:{plan.team_id}:{site.site_id}",
                    connection_id=site.site_id,
                    capacity_mw=site.generator_capacity_mw,
                    marginal_cost_per_mwh=0.0,
                )
            )
        if site.site_id not in storage_sites and (
            site.storage_power_mw != 0 or site.storage_energy_mwh != 0
        ):
            storages.append(
                StoragePlan(
                    storage_id=f"storage:{plan.team_id}:{site.site_id}",
                    connection_id=site.site_id,
                    power_mw=site.storage_power_mw,
                    energy_mwh=site.storage_energy_mwh,
                )
            )

    return TeamPlan(
        team_id=plan.team_id,
        connections=tuple(connections),
        generators=tuple(generators),
        storages=tuple(storages),
        sites=plan.sites,
    )


def check_generator_cap(plan: TeamPlan, max_generator_to_connection_ratio: float = 1.0) -> None:
    """Reject a submitted plan whose private generators exceed ratio x connection.

    Applies to the submitted (unprojected) plan: the fair projection scales
    connection capacity only, so a projected plan may legitimately exceed it.
    """
    from ercot_game.csv_submission import generator_cap_violation

    capacity_by_site = {site.site_id: site.connection_capacity_mw for site in plan.sites}
    for connection in plan.connections:
        capacity_by_site.setdefault(connection.connection_id, connection.capacity_mw)
    generator_by_site: dict[str, float] = {}
    for site in plan.sites:
        if site.generator_capacity_mw:
            generator_by_site[site.site_id] = site.generator_capacity_mw
    for generator in plan.generators:
        if generator.connection_id not in {site.site_id for site in plan.sites}:
            generator_by_site[generator.connection_id] = (
                generator_by_site.get(generator.connection_id, 0.0) + generator.capacity_mw
            )
    for site_id, generator_mw in sorted(generator_by_site.items()):
        message = generator_cap_violation(
            generator_mw,
            capacity_by_site.get(site_id, 0.0),
            max_generator_to_connection_ratio,
        )
        if message:
            raise ValueError(f"team {plan.team_id} site {site_id}: {message}")


# Private compatibility alias retained for existing callers during the public
# helper migration.
_normalize_plan_for_adapter = normalize_plan_for_adapter


def _validate_plan(
    plan: TeamPlan,
    *,
    batch: bool = False,
) -> dict[str, ConnectionPlan]:
    connection_by_id: dict[str, ConnectionPlan] = {
        connection.connection_id: connection for connection in plan.connections
    }
    if len(connection_by_id) != len(plan.connections):
        if batch:
            raise ValueError(f"duplicate connection ID in team {plan.team_id}")
        raise ValueError("connection IDs must be unique")
    for connection in plan.connections:
        if not isinstance(connection.bus_id, str) or not connection.bus_id:
            raise ValueError(f"connection {connection.connection_id} must identify a source bus")
        if not math.isfinite(connection.capacity_mw) or connection.capacity_mw < 0:
            raise ValueError(f"connection {connection.connection_id} capacity must be finite and non-negative")
        if any(not math.isfinite(value) or value < 0 for value in connection.profile):
            raise ValueError(f"connection {connection.connection_id} profile must be finite and non-negative")
    generator_ids = {generator.generator_id for generator in plan.generators}
    if len(generator_ids) != len(plan.generators):
        raise ValueError("generator IDs must be unique")
    for generator in plan.generators:
        if generator.connection_id not in connection_by_id:
            raise ValueError(f"generator {generator.generator_id} references unknown connection")
        if not math.isfinite(generator.capacity_mw) or generator.capacity_mw < 0:
            raise ValueError(f"generator {generator.generator_id} capacity must be finite and non-negative")
        if not math.isfinite(generator.marginal_cost_per_mwh) or generator.marginal_cost_per_mwh < 0:
            raise ValueError(f"generator {generator.generator_id} cost must be finite and non-negative")
    storage_ids = {storage.storage_id for storage in plan.storages}
    if len(storage_ids) != len(plan.storages):
        raise ValueError("storage IDs must be unique")
    for storage in plan.storages:
        if storage.connection_id not in connection_by_id:
            raise ValueError(f"storage {storage.storage_id} references unknown connection")
        if not _is_finite_number(storage.power_mw) or storage.power_mw <= 0:
            raise ValueError(f"storage {storage.storage_id} power must be finite and positive")
        if not _is_finite_number(storage.energy_mwh) or storage.energy_mwh <= 0:
            raise ValueError(f"storage {storage.storage_id} energy must be finite and positive")
        if storage.initial_state_of_charge_mwh is not None:
            if (
                not _is_finite_number(storage.initial_state_of_charge_mwh)
                or storage.initial_state_of_charge_mwh < storage.energy_mwh * 0.5
                or storage.initial_state_of_charge_mwh > storage.energy_mwh
            ):
                raise ValueError(
                    f"storage {storage.storage_id} initial state of charge must be finite "
                    "and at least half of, and within, its energy capacity"
                )
    return connection_by_id


def evaluate_plan_with_prepared_dcopf(
    artifact_dir: str | Path,
    plan: TeamPlan,
    *,
    period_indices: tuple[int, ...],
    time_step_hours: float = 1.0,
) -> PlanDispatchResult:
    """Evaluate a canonical plan against the 2,000-bus dispatch artifact.

    This adapter models fixed load: no curtailment or load shedding recourse.
    With a prepared artifact, storage dispatch is team-owned
    inside one coupled horizon DCOPF linear program: each storage asset has
    one signed net-power variable per period (positive discharges, negative
    charges), so no binary operating-mode variable is needed. This
    solver-backed path requires the optional
    ``highspy`` dependency. The deterministic continuous peak-shaving schedule
    below is only the legacy compatibility path for callers that do not
    provide a prepared artifact; it is not the centralized horizon model.

    Connection ``bus_id`` values must be source-artifact bus IDs. A connection
    contributes ``capacity_mw * profile[t]`` to its bus demand, or constant
    ``capacity_mw`` when its legacy-compatible profile is empty. Student
    generators are must-run load offsets at their connection bus: each runs
    at ``min(G, connection load)`` in every period, whatever its cost (see
    :func:`_student_generators`).  Batteries may discharge at most the
    team's load net of that generation at the bus.
    """
    _validate_period_indices(period_indices)
    plan = normalize_plan_for_adapter(plan, horizon=max(period_indices) + 1)
    if not math.isfinite(time_step_hours) or time_step_hours <= 0:
        raise ValueError("time_step_hours must be finite and positive")
    connection_by_id = _validate_plan(plan)
    ordered_connections = tuple(sorted(plan.connections, key=lambda item: item.connection_id))
    ordered_generators = tuple(sorted(plan.generators, key=lambda item: item.generator_id))

    if plan.storages and Path(artifact_dir).is_dir():
        base_demand_by_period = tuple(
            _connection_load_by_bus(ordered_connections, period_index)
            for period_index in period_indices
        )
        candidates_by_period = tuple(
            _student_generators(
                ordered_generators,
                connection_by_id,
                period_index,
            )
            for period_index in period_indices
        )
        storage_assets = tuple(
            StorageDispatchAsset(
                storage_id=storage.storage_id,
                team_id=plan.team_id,
                bus_id=connection_by_id[storage.connection_id].bus_id,
                power_mw=storage.power_mw,
                energy_mwh=storage.energy_mwh,
                initial_soc_mwh=_initial_storage_soc(storage),
            )
            for storage in sorted(plan.storages, key=lambda item: item.storage_id)
        )
        horizon_result = solve_prepared_horizon(
            artifact_dir=artifact_dir,
            period_indices=period_indices,
            additional_demand_mw_by_period=base_demand_by_period,
            additional_generators_by_period=candidates_by_period,
            storage_assets=storage_assets,
            owner_load_mw_by_team={
                plan.team_id: tuple(
                    _net_of_must_run(base_demand_by_period[offset], candidates_by_period[offset])
                    for offset in range(len(period_indices))
                )
            },
            time_step_hours=time_step_hours,
        )
        if len(horizon_result.periods) != len(period_indices):
            raise ValueError("horizon DCOPF returned a different number of periods")
        return PlanDispatchResult(
            team_id=plan.team_id,
            periods=tuple(
                PlanPeriodResult(
                    period_index=period_index,
                    dcopf=horizon_result.periods[offset],
                    submitted_load_mw=sum(base_demand_by_period[offset].values()),
                )
                for offset, period_index in enumerate(period_indices)
            ),
            time_step_hours=time_step_hours,
            final_storage_soc_mwh_by_storage=dict(horizon_result.final_soc_mwh_by_storage),
        )

    storage_schedule = _storage_schedule(
        plan,
        ordered_connections,
        period_indices,
        time_step_hours=time_step_hours,
    )

    def solve_with_schedule(schedule: dict[str, dict[str, object]]) -> tuple[PlanPeriodResult, ...]:
        results: list[PlanPeriodResult] = []
        for period_index in period_indices:
            if period_index < 0:
                raise ValueError("period indices must be non-negative")
            base_demand_by_bus = _connection_load_by_bus(ordered_connections, period_index)
            demand_by_bus = dict(base_demand_by_bus)
            for values in schedule.values():
                demand_by_bus[values["bus_id"]] = demand_by_bus.get(values["bus_id"], 0.0) + values["charge"][period_index] - values["discharge"][period_index]
            candidates = _student_generators(
                ordered_generators,
                connection_by_id,
                period_index,
            )
            dispatch = solve_prepared_period(
                artifact_dir,
                period_index=period_index,
                additional_demand_mw_by_bus=demand_by_bus,
                additional_generators=candidates,
            )
            results.append(
                PlanPeriodResult(
                    period_index=period_index,
                    dcopf=dispatch,
                    submitted_load_mw=sum(base_demand_by_bus.values()),
                )
            )
        return tuple(results)

    try:
        results = solve_with_schedule(storage_schedule)
    except DCOPFInfeasible:
        if not _storage_schedule_has_activity(storage_schedule):
            raise
        results = solve_with_schedule(_idle_storage_schedule(plan, ordered_connections, period_indices))
    return PlanDispatchResult(team_id=plan.team_id, periods=results, time_step_hours=time_step_hours)


def evaluate_plans_with_prepared_dcopf(
    artifact_dir: str | Path,
    plans: Sequence[TeamPlan],
    *,
    period_indices: tuple[int, ...],
    time_step_hours: float = 1.0,
    workers: int = 1,
    stop_on_infeasible: bool = False,
    storage_solver: str = "benders",
    storage_solver_backend: str = "auto",
    storage_solver_threads: int = 1,
    storage_wall_time_limit_seconds: float | None = 1500.0,
    storage_max_iterations: int = 200,
    storage_boundary_mode: str = "half_year_terminal_floor",
    storage_recourse_workers: int | None = None,
) -> BatchDispatchResult:
    """Evaluate all teams jointly on the shared prepared network.

    ``workers`` threads solve independent hourly periods (deterministic).
    ``storage_recourse_workers`` (default: ``workers``) threads solve the
    hourly recourse LPs of the Benders routes; with more than one the
    reusable recourse models are warm-started in a scheduling-dependent
    order, so the dispatch can differ at solver tolerance from a serial
    solve.  The batch evaluator passes 1 and parallelizes across whole
    dispatches instead.

    Base system demand and submitted data-center demand are both fixed. All
    teams are solved jointly on the shared network; if any period is
    infeasible, ``DCOPFInfeasible`` propagates to the batch orchestrator for
    failure isolation. The exception does not imply that every team receives
    an infeasible score.
    """
    if not plans:
        raise ValueError("at least one team plan is required")
    ordered_plans = tuple(
        sorted(
            (
                normalize_plan_for_adapter(plan, horizon=max(period_indices) + 1)
                for plan in plans
            ),
            key=lambda plan: plan.team_id,
        )
    )
    team_ids = tuple(plan.team_id for plan in ordered_plans)
    if len(set(team_ids)) != len(team_ids):
        raise ValueError("team IDs must be unique")
    _validate_period_indices(period_indices)
    if not math.isfinite(time_step_hours) or time_step_hours <= 0:
        raise ValueError("time_step_hours must be finite and positive")
    if not isinstance(workers, int) or isinstance(workers, bool) or workers <= 0:
        raise ValueError("workers must be a positive integer")
    if storage_solver not in {"benders", "monolithic"}:
        raise ValueError("storage_solver must be 'benders' or 'monolithic'")
    if storage_solver_backend not in {"auto", "highs", "gurobi"}:
        raise ValueError("storage_solver_backend must be 'auto', 'highs', or 'gurobi'")
    if not isinstance(storage_solver_threads, int) or isinstance(storage_solver_threads, bool) or storage_solver_threads <= 0:
        raise ValueError("storage_solver_threads must be a positive integer")
    if storage_boundary_mode not in {"half_year_terminal_floor", "daily_exact_cycle"}:
        raise ValueError(
            "storage_boundary_mode must be 'half_year_terminal_floor' or 'daily_exact_cycle'"
        )
    if not isinstance(storage_max_iterations, int) or storage_max_iterations <= 0:
        raise ValueError("storage_max_iterations must be a positive integer")
    if storage_wall_time_limit_seconds is not None and (
        not _is_finite_number(storage_wall_time_limit_seconds)
        or storage_wall_time_limit_seconds < 0
    ):
        raise ValueError("storage_wall_time_limit_seconds must be finite and non-negative")
    connection_by_team: dict[str, dict[str, ConnectionPlan]] = {}
    ordered_connections_by_team: dict[str, tuple[ConnectionPlan, ...]] = {}
    for plan in ordered_plans:
        _validate_plan(plan, batch=True)
        ordered_connections = tuple(sorted(plan.connections, key=lambda item: item.connection_id))
        ordered_connections_by_team[plan.team_id] = ordered_connections
        connection_by_team[plan.team_id] = {
            connection.connection_id: connection for connection in ordered_connections
        }

    if storage_recourse_workers is None:
        storage_recourse_workers = workers
    if (
        not isinstance(storage_recourse_workers, int)
        or isinstance(storage_recourse_workers, bool)
        or storage_recourse_workers <= 0
    ):
        raise ValueError("storage_recourse_workers must be a positive integer")
    carried = read_carried_storage(artifact_dir) if Path(artifact_dir).is_dir() else None
    if (carried is not None and carried.storages) or any(plan.storages for plan in ordered_plans):
        return _evaluate_batch_with_central_storage(
            artifact_dir,
            carried=carried,
            ordered_plans=ordered_plans,
            team_ids=team_ids,
            connection_by_team=connection_by_team,
            ordered_connections_by_team=ordered_connections_by_team,
            period_indices=period_indices,
            time_step_hours=time_step_hours,
            workers=storage_recourse_workers,
            storage_solver=storage_solver,
            storage_solver_backend=storage_solver_backend,
            storage_solver_threads=storage_solver_threads,
            storage_wall_time_limit_seconds=storage_wall_time_limit_seconds,
            storage_max_iterations=storage_max_iterations,
            storage_boundary_mode=storage_boundary_mode,
        )

    storage_schedules = {
        plan.team_id: _storage_schedule(
            plan,
            ordered_connections_by_team[plan.team_id],
            period_indices,
            time_step_hours=time_step_hours,
        )
        for plan in ordered_plans
    }

    colocated_groups = _colocated_generator_groups(ordered_plans, connection_by_team)
    generator_groups = _team_generator_groups(ordered_plans)
    split_fallbacks: list[dict[str, object]] = []

    def solve_period(
        period_index: int,
        schedules: dict[str, dict[str, dict[str, object]]],
    ) -> BatchPeriodResult:
        base_demand_by_team: dict[str, dict[str, float]] = {team_id: {} for team_id in team_ids}
        net_demand_by_team: dict[str, dict[str, float]] = {team_id: {} for team_id in team_ids}
        aggregate_demand: dict[str, float] = {}
        for plan in ordered_plans:
            for connection in ordered_connections_by_team[plan.team_id]:
                amount = _connection_load(connection, period_index)
                base_demand_by_team[plan.team_id][connection.bus_id] = (
                    base_demand_by_team[plan.team_id].get(connection.bus_id, 0.0) + amount
                )
            net_demand_by_team[plan.team_id] = dict(base_demand_by_team[plan.team_id])
            for bus_id, amount in base_demand_by_team[plan.team_id].items():
                aggregate_demand[bus_id] = aggregate_demand.get(bus_id, 0.0) + amount
            for values in schedules[plan.team_id].values():
                net_demand_by_team[plan.team_id][values["bus_id"]] = net_demand_by_team[plan.team_id].get(values["bus_id"], 0.0) + values["charge"][period_index] - values["discharge"][period_index]
                aggregate_demand[values["bus_id"]] = aggregate_demand.get(values["bus_id"], 0.0) + values["charge"][period_index] - values["discharge"][period_index]
        candidates = tuple(
            candidate
            for plan in ordered_plans
            for candidate in _student_generators(
                tuple(sorted(plan.generators, key=lambda item: item.generator_id)),
                connection_by_team[plan.team_id],
                period_index,
                id_prefix=(plan.team_id,),
            )
        )
        dispatch = solve_prepared_period(
            artifact_dir,
            period_index=period_index,
            additional_demand_mw_by_bus=aggregate_demand,
            additional_generators=candidates,
        )
        (dispatch,), network_fallbacks = _network_generator_tie_break(
            artifact_dir,
            (dispatch,),
            (candidates,),
            generator_groups,
            period_indices=(period_index,),
            demand_by_period=(aggregate_demand,),
        )
        split_fallbacks.extend(network_fallbacks)
        (dispatch,), fallbacks = _colocated_generator_tie_break(
            (dispatch,), (candidates,), colocated_groups, period_indices=(period_index,)
        )
        split_fallbacks.extend(fallbacks)
        generator_dispatch_by_team = {}
        for plan in ordered_plans:
            team_dispatch = {}
            for generator in sorted(plan.generators, key=lambda item: item.generator_id):
                team_dispatch[generator.generator_id] = sum(
                    dispatch.generation_mw.get(
                        _student_generator_segment_id(
                            plan.team_id, generator.generator_id, segment=segment
                        ),
                        0.0,
                    )
                    for segment in range(1, len(TEAM_GENERATOR_COST_CURVE) + 1)
                )
            generator_dispatch_by_team[plan.team_id] = team_dispatch
        grid_purchase_by_team_by_bus = {}
        for plan in ordered_plans:
            generator_bus_by_id = {
                generator.generator_id: connection_by_team[plan.team_id][generator.connection_id].bus_id
                for generator in plan.generators
            }
            purchases_by_bus = {}
            for bus_id, net_load in net_demand_by_team[plan.team_id].items():
                local_generation = sum(
                    amount
                    for generator_id, amount in generator_dispatch_by_team[plan.team_id].items()
                    if generator_bus_by_id.get(generator_id) == bus_id
                )
                purchases_by_bus[bus_id] = max(net_load - local_generation, 0.0)
            grid_purchase_by_team_by_bus[plan.team_id] = purchases_by_bus
        return BatchPeriodResult(
                period_index=period_index,
                dcopf=dispatch,
                submitted_load_mw_by_team={
                    team_id: sum(base_demand_by_team[team_id].values()) for team_id in team_ids
                },
                generator_dispatch_mw_by_team=generator_dispatch_by_team,
                grid_purchase_mw_by_team={
                    team_id: max(
                        sum(net_demand_by_team[team_id].values())
                        - sum(generator_dispatch_by_team[team_id].values()),
                        0.0,
                    )
                    for team_id in team_ids
                },
                grid_purchase_mw_by_team_by_bus=grid_purchase_by_team_by_bus,
                storage_charge_mw_by_team={
                    team_id: {storage_id: values["charge"][period_index] for storage_id, values in schedules[team_id].items()}
                    for team_id in team_ids
                },
                storage_discharge_mw_by_team={
                    team_id: {storage_id: values["discharge"][period_index] for storage_id, values in schedules[team_id].items()}
                    for team_id in team_ids
                },
                storage_soc_mwh_by_team={
                    team_id: {storage_id: values["soc"][period_index] for storage_id, values in schedules[team_id].items()}
                    for team_id in team_ids
                },
            )

    def solve_all(schedules: dict[str, dict[str, dict[str, object]]]) -> tuple[BatchPeriodResult, ...]:
        if workers == 1:
            return tuple(solve_period(period_index, schedules) for period_index in period_indices)
        if stop_on_infeasible:
            raise ValueError("stop_on_infeasible requires workers=1")
        with ThreadPoolExecutor(max_workers=workers) as executor:
            return tuple(executor.map(lambda index: solve_period(index, schedules), period_indices))

    try:
        periods = solve_all(storage_schedules)
    except DCOPFInfeasible:
        split_fallbacks.clear()
        if not any(_storage_schedule_has_activity(schedule) for schedule in storage_schedules.values()):
            raise
        idle_schedules = {
            plan.team_id: _idle_storage_schedule(
                plan,
                ordered_connections_by_team[plan.team_id],
                period_indices,
            )
            for plan in ordered_plans
        }
        periods = solve_all(idle_schedules)
    return BatchDispatchResult(
        team_ids=team_ids,
        periods=tuple(periods),
        generator_split_fallbacks=tuple(
            sorted(split_fallbacks, key=lambda item: (item["first_period_index"], item["bus_id"]))
        ),
    )


def _evaluate_batch_with_central_storage(
    artifact_dir: str | Path,
    *,
    ordered_plans: tuple[TeamPlan, ...],
    team_ids: tuple[str, ...],
    connection_by_team: dict[str, dict[str, ConnectionPlan]],
    ordered_connections_by_team: dict[str, tuple[ConnectionPlan, ...]],
    period_indices: tuple[int, ...],
    time_step_hours: float,
    workers: int = 1,
    storage_solver: str = "benders",
    storage_solver_backend: str = "auto",
    storage_solver_threads: int = 1,
    storage_wall_time_limit_seconds: float | None = 1500.0,
    storage_max_iterations: int = 200,
    storage_boundary_mode: str = "half_year_terminal_floor",
    carried: CarriedStorage | None = None,
) -> BatchDispatchResult:
    """Build one joint horizon solve and attribute storage only to its owner.

    Storage-bearing batches use exact Benders by default; ``monolithic``
    solves one exact LP per day (daily cycles) or one LP for the horizon.
    ``carried`` batteries (Submission 1 batteries in Submission 2) are
    dispatched in the same solve; they belong to no scored team.
    """
    base_demand_by_team: dict[str, tuple[dict[str, float], ...]] = {}
    for plan in ordered_plans:
        connections = ordered_connections_by_team[plan.team_id]
        if all(not connection.profile for connection in connections):
            constant_demand = _connection_load_by_bus(connections, period_indices[0])
            base_demand_by_team[plan.team_id] = (constant_demand,) * len(period_indices)
        else:
            base_demand_by_team[plan.team_id] = tuple(
                _connection_load_by_bus(connections, period_index)
                for period_index in period_indices
            )
    aggregate_demand_by_period = tuple(
        {
            bus_id: sum(
                base_demand_by_team[team_id][period_offset].get(bus_id, 0.0)
                for team_id in team_ids
            )
            for bus_id in {
                bus_id
                for team_id in team_ids
                for bus_id in base_demand_by_team[team_id][period_offset]
            }
        }
        for period_offset in range(len(period_indices))
    )
    constant_generators = all(
        all(not connection.profile for connection in ordered_connections_by_team[plan.team_id])
        for plan in ordered_plans
    )

    def team_candidates(plan: TeamPlan, period_index: int) -> tuple[Generator, ...]:
        return _student_generators(
            tuple(sorted(plan.generators, key=lambda item: item.generator_id)),
            connection_by_team[plan.team_id],
            period_index,
            id_prefix=(plan.team_id,),
        )

    if constant_generators:
        constant_by_team = {plan.team_id: team_candidates(plan, period_indices[0]) for plan in ordered_plans}
        candidates_by_team_by_period = (constant_by_team,) * len(period_indices)
    else:
        candidates_by_team_by_period = tuple(
            {plan.team_id: team_candidates(plan, period_index) for plan in ordered_plans}
            for period_index in period_indices
        )
    candidates_by_period = tuple(
        tuple(candidate for plan in ordered_plans for candidate in by_team[plan.team_id])
        for by_team in candidates_by_team_by_period
    )

    storage_records: list[tuple[str, str, str, str, float, float, float]] = []
    used_solver_storage_ids: set[str] = set()
    for plan in ordered_plans:
        for storage in sorted(plan.storages, key=lambda item: item.storage_id):
            solver_storage_id = storage.storage_id
            if solver_storage_id in used_solver_storage_ids:
                solver_storage_id = f"{plan.team_id}:{storage.storage_id}"
            while solver_storage_id in used_solver_storage_ids:
                solver_storage_id = f"{plan.team_id}:{solver_storage_id}"
            used_solver_storage_ids.add(solver_storage_id)
            connection = connection_by_team[plan.team_id][storage.connection_id]
            storage_records.append(
                (
                    plan.team_id,
                    storage.storage_id,
                    solver_storage_id,
                    connection.bus_id,
                    storage.power_mw,
                    storage.energy_mwh,
                    _initial_storage_soc(storage),
                )
            )

    storage_assets = tuple(
        StorageDispatchAsset(
            storage_id=solver_storage_id,
            team_id=team_id,
            bus_id=bus_id,
            power_mw=power_mw,
            energy_mwh=energy_mwh,
            initial_soc_mwh=initial_soc,
        )
        for team_id, _storage_id, solver_storage_id, bus_id, power_mw, energy_mwh, initial_soc in storage_records
    )
    owner_load_mw_by_team = {
        team_id: tuple(
            _net_of_must_run(
                base_demand_by_team[team_id][period_offset],
                candidates_by_team_by_period[period_offset][team_id],
            )
            for period_offset in range(len(period_indices))
        )
        for team_id in team_ids
    }
    carried_records: tuple[tuple[str, str, float, float], ...] = ()
    if carried is not None:
        taken = used_solver_storage_ids | set(team_ids)
        clash = sorted({storage_id for storage_id, *_rest in carried.storages} & taken)
        if clash:
            raise ValueError(f"carried storage IDs clash with this submission: {', '.join(clash)}")
        carried_records = tuple(
            (storage_id, bus_id, power_mw, energy_mwh)
            for storage_id, _owner_id, bus_id, power_mw, energy_mwh in carried.storages
        )
        storage_assets = storage_assets + tuple(
            StorageDispatchAsset(
                storage_id=storage_id,
                team_id=owner_id,
                bus_id=bus_id,
                power_mw=power_mw,
                energy_mwh=energy_mwh,
                initial_soc_mwh=0.5 * energy_mwh,
            )
            for storage_id, owner_id, bus_id, power_mw, energy_mwh in carried.storages
        )
        # A carried battery belongs to its Submission 1 team and serves that
        # team's whole load at its bus: its Submission 1 load net of
        # generation plus, if the team built there again, its Submission 2
        # load net of generation.  The solver groups batteries by (owner,
        # bus), so the team's carried and new batteries share that limit.
        for owner_id, loads in carried.owner_loads_by_period(period_indices).items():
            current = owner_load_mw_by_team.get(owner_id, tuple({} for _ in period_indices))
            owner_load_mw_by_team[owner_id] = tuple(
                {
                    bus_id: current[offset].get(bus_id, 0.0) + loads[offset].get(bus_id, 0.0)
                    for bus_id in set(current[offset]) | set(loads[offset])
                }
                for offset in range(len(period_indices))
            )
        for _sid, owner_id, *_rest in carried.storages:
            owner_load_mw_by_team.setdefault(owner_id, tuple({} for _ in period_indices))
    horizon_kwargs = dict(
        artifact_dir=artifact_dir,
        period_indices=period_indices,
        additional_demand_mw_by_period=aggregate_demand_by_period,
        additional_generators_by_period=candidates_by_period,
        storage_assets=storage_assets,
        owner_load_mw_by_team=owner_load_mw_by_team,
        time_step_hours=time_step_hours,
    )
    if storage_boundary_mode == "daily_exact_cycle":
        daily_block_periods = 24.0 / time_step_hours
        if not math.isfinite(daily_block_periods) or not daily_block_periods.is_integer():
            raise ValueError("daily_exact_cycle requires time_step_hours to divide 24 hours")
        daily_block_periods = int(daily_block_periods)
        if storage_solver == "monolithic":
            horizon_result = solve_prepared_daily_blocks(
                **horizon_kwargs,
                storage_solver="monolithic",
                block_hours=daily_block_periods,
            )
        else:
            horizon_kwargs.update(
                max_iterations=storage_max_iterations,
                parallel_workers=workers,
                solver_backend=storage_solver_backend,
                solver_threads=storage_solver_threads,
                wall_time_limit_seconds=storage_wall_time_limit_seconds,
                storage_cycle_hours=daily_block_periods,
                terminal_soc_policy="exact_half",
            )
            try:
                horizon_result = solve_prepared_horizon_benders(**horizon_kwargs)
            except DCOPFInfeasible:
                # Benders starts from every battery idle; when some hour fits
                # only with batteries discharging it stops there.  The exact
                # daily LP decides feasibility with the batteries dispatched.
                horizon_result = solve_prepared_daily_blocks(
                    artifact_dir=artifact_dir,
                    period_indices=period_indices,
                    additional_demand_mw_by_period=aggregate_demand_by_period,
                    additional_generators_by_period=candidates_by_period,
                    storage_assets=storage_assets,
                    owner_load_mw_by_team=owner_load_mw_by_team,
                    time_step_hours=time_step_hours,
                    storage_solver="monolithic",
                    block_hours=daily_block_periods,
                    # Gurobi decides quickly when a day does not fit, which
                    # sends the plans to the allocation; HiGHS solves the
                    # days that fit.
                    solver_backend=storage_solver_backend,
                    solver_threads=max(storage_solver_threads, workers),
                )
    else:
        solve_horizon = solve_prepared_horizon if storage_solver == "monolithic" else solve_prepared_horizon_benders
        if storage_solver == "benders":
            horizon_kwargs.update(
                max_iterations=storage_max_iterations,
                parallel_workers=workers,
                solver_threads=storage_solver_threads,
                solver_backend=storage_solver_backend,
                wall_time_limit_seconds=storage_wall_time_limit_seconds,
            )
        horizon_result = solve_horizon(**horizon_kwargs)
    if isinstance(horizon_result, str) or horizon_result.status != "optimal":
        raise DCOPFUnresolved(
            "storage horizon solver did not return an optimal dispatch: "
            f"{getattr(horizon_result, 'status', horizon_result)}"
        )
    if len(horizon_result.periods) != len(period_indices):
        raise ValueError("horizon DCOPF returned a different number of periods")

    storage_injection_by_period = []
    for dcopf in horizon_result.periods:
        injection: dict[str, float] = {}
        for _team_id, _storage_id, solver_storage_id, bus_id, _power, _energy, _soc in storage_records:
            injection[bus_id] = injection.get(bus_id, 0.0) + (
                dcopf.storage_discharge_mw.get(solver_storage_id, 0.0)
                - dcopf.storage_charge_mw.get(solver_storage_id, 0.0)
            )
        for solver_storage_id, bus_id, _power, _energy in carried_records:
            injection[bus_id] = injection.get(bus_id, 0.0) + (
                dcopf.storage_discharge_mw.get(solver_storage_id, 0.0)
                - dcopf.storage_charge_mw.get(solver_storage_id, 0.0)
            )
        storage_injection_by_period.append(injection)
    network_periods, network_fallbacks = _network_generator_tie_break(
        artifact_dir,
        horizon_result.periods,
        candidates_by_period,
        _team_generator_groups(ordered_plans),
        period_indices=period_indices,
        demand_by_period=aggregate_demand_by_period,
        storage_injection_by_period=storage_injection_by_period,
    )
    tie_broken_periods, colocated_fallbacks = _colocated_generator_tie_break(
        network_periods,
        candidates_by_period,
        _colocated_generator_groups(ordered_plans, connection_by_team),
        period_indices=period_indices,
    )
    split_fallbacks = network_fallbacks + colocated_fallbacks
    storage_by_solver_id = {
        solver_storage_id: (team_id, storage_id, bus_id)
        for team_id, storage_id, solver_storage_id, bus_id, _power_mw, _energy_mwh, _initial_soc in storage_records
    }
    periods: list[BatchPeriodResult] = []
    for period_offset, (period_index, dcopf) in enumerate(zip(period_indices, tie_broken_periods)):
        generator_dispatch_by_team: dict[str, dict[str, float]] = {}
        grid_purchase_by_team_by_bus: dict[str, dict[str, float]] = {}
        storage_charge_by_team: dict[str, dict[str, float]] = {team_id: {} for team_id in team_ids}
        storage_discharge_by_team: dict[str, dict[str, float]] = {team_id: {} for team_id in team_ids}
        storage_soc_by_team: dict[str, dict[str, float]] = {team_id: {} for team_id in team_ids}
        for solver_storage_id, (team_id, storage_id, _bus_id) in storage_by_solver_id.items():
            storage_charge_by_team[team_id][storage_id] = dcopf.storage_charge_mw.get(solver_storage_id, 0.0)
            storage_discharge_by_team[team_id][storage_id] = dcopf.storage_discharge_mw.get(solver_storage_id, 0.0)
            storage_soc_by_team[team_id][storage_id] = dcopf.storage_soc_mwh.get(solver_storage_id, 0.0)

        for plan in ordered_plans:
            team_dispatch: dict[str, float] = {}
            for generator in sorted(plan.generators, key=lambda item: item.generator_id):
                team_dispatch[generator.generator_id] = sum(
                    dcopf.generation_mw.get(
                        _student_generator_segment_id(
                            plan.team_id,
                            generator.generator_id,
                            segment=segment,
                        ),
                        0.0,
                    )
                    for segment in range(1, len(TEAM_GENERATOR_COST_CURVE) + 1)
                )
            generator_dispatch_by_team[plan.team_id] = team_dispatch

            net_load_by_bus = dict(base_demand_by_team[plan.team_id][period_offset])
            for solver_storage_id, (team_id, _storage_id, bus_id) in storage_by_solver_id.items():
                if team_id != plan.team_id:
                    continue
                net_load_by_bus[bus_id] = net_load_by_bus.get(bus_id, 0.0) + (
                    dcopf.storage_charge_mw.get(solver_storage_id, 0.0)
                    - dcopf.storage_discharge_mw.get(solver_storage_id, 0.0)
                )
            generator_bus_by_id = {
                generator.generator_id: connection_by_team[plan.team_id][generator.connection_id].bus_id
                for generator in plan.generators
            }
            grid_purchase_by_bus = {}
            for bus_id, net_load in net_load_by_bus.items():
                local_generation = sum(
                    amount
                    for generator_id, amount in team_dispatch.items()
                    if generator_bus_by_id.get(generator_id) == bus_id
                )
                grid_purchase_by_bus[bus_id] = max(net_load - local_generation, 0.0)
            grid_purchase_by_team_by_bus[plan.team_id] = grid_purchase_by_bus

        periods.append(
            BatchPeriodResult(
                period_index=period_index,
                dcopf=dcopf,
                submitted_load_mw_by_team={
                    team_id: sum(base_demand_by_team[team_id][period_offset].values())
                    for team_id in team_ids
                },
                generator_dispatch_mw_by_team=generator_dispatch_by_team,
                grid_purchase_mw_by_team={
                    team_id: sum(grid_purchase_by_team_by_bus[team_id].values())
                    for team_id in team_ids
                },
                grid_purchase_mw_by_team_by_bus=grid_purchase_by_team_by_bus,
                storage_charge_mw_by_team=storage_charge_by_team,
                storage_discharge_mw_by_team=storage_discharge_by_team,
                storage_soc_mwh_by_team=storage_soc_by_team,
                carried_storage_net_mw=(
                    {
                        solver_storage_id: dcopf.storage_discharge_mw.get(solver_storage_id, 0.0)
                        - dcopf.storage_charge_mw.get(solver_storage_id, 0.0)
                        for solver_storage_id, _bus, _power, _energy in carried_records
                    }
                    if carried_records
                    else None
                ),
            )
        )

    final_storage_soc_mwh_by_team: dict[str, dict[str, float]] = {team_id: {} for team_id in team_ids}
    for solver_storage_id, (team_id, storage_id, _bus_id) in storage_by_solver_id.items():
        final_storage_soc_mwh_by_team[team_id][storage_id] = horizon_result.final_soc_mwh_by_storage[solver_storage_id]
    return BatchDispatchResult(
        team_ids=team_ids,
        periods=tuple(periods),
        final_storage_soc_mwh_by_team=final_storage_soc_mwh_by_team,
        solver_diagnostics=horizon_result.diagnostics,
        generator_split_fallbacks=split_fallbacks,
    )


_SPLIT_TOLERANCE_MW = 1e-6


def _colocated_generator_groups(
    ordered_plans: Sequence[TeamPlan],
    connection_by_team: dict[str, dict[str, ConnectionPlan]],
) -> dict[str, tuple[tuple[float, tuple[str, ...]], ...]]:
    """Group every team generator by bus: ``{bus: ((G, segment_ids), ...)}``.

    Only buses hosting two or more generators are returned.
    """
    groups: dict[str, list[tuple[float, tuple[str, ...]]]] = {}
    for plan in ordered_plans:
        for generator in sorted(plan.generators, key=lambda item: item.generator_id):
            bus_id = connection_by_team[plan.team_id][generator.connection_id].bus_id
            segment_ids = tuple(
                _student_generator_segment_id(plan.team_id, generator.generator_id, segment=segment)
                for segment in range(1, len(TEAM_GENERATOR_COST_CURVE) + 1)
            )
            groups.setdefault(bus_id, []).append((float(generator.capacity_mw), segment_ids))
    return {bus_id: tuple(members) for bus_id, members in groups.items() if len(members) > 1}


def _proportional_bus_split(
    generation_mw: dict[str, float],
    members: tuple[tuple[float, tuple[str, ...]], ...],
    candidate_by_id: dict[str, Generator],
) -> dict[str, float] | None:
    """Re-split one bus's private generation in proportion to capacity G.

    Each generator's cap is the sum of its LP segment limits (capacity G,
    already truncated by its team's own load at the bus).  Water-filling:
    every uncapped generator produces the same fraction alpha of its G and
    capped generators sit at their cap, so the bus total is preserved.  The
    segments of each generator are filled in cost order.  Because all team
    generators share one convex cost shape, this split is cost-optimal, so
    the LP objective (and hence dispatch and LMPs) is unchanged.  Returns
    the new segment dispatch, or ``None`` if the cost or total check fails.
    """
    total = sum(generation_mw.get(segment_id, 0.0) for _g, ids in members for segment_id in ids)
    caps = [
        sum(candidate_by_id[segment_id].p_max_mw for segment_id in ids if segment_id in candidate_by_id)
        for _g, ids in members
    ]
    if total > sum(caps) + _SPLIT_TOLERANCE_MW:
        return None
    amounts = [0.0] * len(members)
    open_members = [index for index, (capacity, _ids) in enumerate(members) if capacity > 0.0 and caps[index] > 0.0]
    remaining = max(total, 0.0)
    # Fix members whose cap binds at the current common fraction, smallest first.
    open_members.sort(key=lambda index: caps[index] / members[index][0])
    while open_members:
        weight = sum(members[index][0] for index in open_members)
        alpha = remaining / weight
        first = open_members[0]
        if caps[first] <= alpha * members[first][0]:
            amounts[first] = caps[first]
            remaining -= caps[first]
            open_members.pop(0)
            continue
        for index in open_members:
            amounts[index] = alpha * members[index][0]
        break
    split: dict[str, float] = {}
    for amount, (_capacity, ids) in zip(amounts, members):
        left = amount
        for segment_id in ids:
            limit = candidate_by_id[segment_id].p_max_mw if segment_id in candidate_by_id else 0.0
            take = min(left, limit)
            split[segment_id] = take
            left -= take
        if left > _SPLIT_TOLERANCE_MW:
            return None
    old_cost = sum(
        generation_mw.get(segment_id, 0.0) * candidate_by_id[segment_id].marginal_cost_per_mwh
        for _g, ids in members for segment_id in ids if segment_id in candidate_by_id
    )
    new_cost = sum(
        amount * candidate_by_id[segment_id].marginal_cost_per_mwh
        for segment_id, amount in split.items() if segment_id in candidate_by_id
    )
    if abs(sum(split.values()) - total) > _SPLIT_TOLERANCE_MW or abs(new_cost - old_cost) > 1e-6 * max(1.0, abs(old_cost)):
        return None
    return split


def _team_generator_groups(
    ordered_plans: Sequence[TeamPlan],
) -> tuple[tuple[float, tuple[str, ...]], ...]:
    """Every team generator with positive capacity as ``(G, segment_ids)``."""
    return tuple(
        (
            float(generator.capacity_mw),
            tuple(
                _student_generator_segment_id(plan.team_id, generator.generator_id, segment=segment)
                for segment in range(1, len(TEAM_GENERATOR_COST_CURVE) + 1)
            ),
        )
        for plan in ordered_plans
        for generator in sorted(plan.generators, key=lambda item: item.generator_id)
        if generator.capacity_mw > 0.0
    )


def _team_generation_is_degenerate(
    generation_mw: dict[str, float],
    groups: Sequence[tuple[float, tuple[str, ...]]],
    candidate_by_id: dict[str, Generator],
) -> bool:
    """True when some cost segment is shared by two or more team generators
    and is neither empty nor full in total, so the LP may split it among
    them in more than one way."""
    by_cost: dict[float, list[float]] = {}
    for _capacity, segment_ids in groups:
        for segment_id in segment_ids:
            candidate = candidate_by_id.get(segment_id)
            if candidate is None or candidate.p_max_mw <= _SPLIT_TOLERANCE_MW:
                continue
            entry = by_cost.setdefault(candidate.marginal_cost_per_mwh, [0.0, 0.0, 0.0])
            entry[0] += 1
            entry[1] += generation_mw.get(segment_id, 0.0)
            entry[2] += candidate.p_max_mw
    return any(
        count >= 2 and _SPLIT_TOLERANCE_MW < total < limit - _SPLIT_TOLERANCE_MW
        for count, total, limit in by_cost.values()
    )


def _network_generator_tie_break(
    artifact_dir: str | Path,
    dcopfs: Sequence[DCOPFResult],
    candidates_by_period: Sequence[Sequence[Generator]],
    groups: Sequence[tuple[float, tuple[str, ...]]],
    *,
    period_indices: Sequence[int],
    demand_by_period: Sequence[dict[str, float]],
    storage_injection_by_period: Sequence[dict[str, float]] | None = None,
) -> tuple[tuple[DCOPFResult, ...], tuple[dict[str, object], ...]]:
    """Deterministic split of team generation across the whole network.

    Equally priced team generators are interchangeable whenever the network
    lets their output move, at the same bus or not, so the LP's split among
    them depends on the solver's variable order (and hence on site IDs).
    For each period where that can happen, the period LP is solved again
    with its cost held at the optimum and storage at its solved schedule,
    minimizing sum (output / G)^2 * G (see
    :func:`proportional_generator_split`).  Prices, the objective and storage
    are kept; generation, angles and flows come from the new optimal
    dispatch.  A period whose second solve fails keeps the LP split and is
    reported as a fallback.
    """
    if not groups:
        return tuple(dcopfs), ()
    artifact = load_prepared_artifact(str(Path(artifact_dir).resolve()))
    results = list(dcopfs)
    fallbacks: list[dict[str, object]] = []
    for offset, (period_index, dcopf) in enumerate(zip(period_indices, dcopfs)):
        candidates = tuple(candidates_by_period[offset])
        candidate_by_id = {candidate.generator_id: candidate for candidate in candidates}
        live = tuple(
            (capacity, tuple(segment_id for segment_id in segment_ids if segment_id in candidate_by_id))
            for capacity, segment_ids in groups
            if any(segment_id in candidate_by_id for segment_id in segment_ids)
        )
        if not _team_generation_is_degenerate(dcopf.generation_mw, live, candidate_by_id):
            continue
        buses, generators, branches, fixed = _prepared_period_inputs(
            artifact_dir,
            artifact,
            period_index=period_index,
            additional_demand_mw_by_bus=demand_by_period[offset],
            additional_generators=candidates,
            validate_artifact=False,
        )
        injections = dict(fixed)
        for bus_id, amount in (storage_injection_by_period[offset] if storage_injection_by_period else {}).items():
            injections[bus_id] = injections.get(bus_id, 0.0) + amount
        split = proportional_generator_split(
            buses=buses,
            generators=generators,
            branches=branches,
            fixed_injection_mw_by_bus=injections,
            base_mva=100.0,
            generation_mw=dcopf.generation_mw,
            groups=live,
        )
        if split is None:
            fallbacks.append(
                {"bus_id": "network", "first_period_index": period_index, "periods": 1, "reason": "qp_unsolved"}
            )
            continue
        generation, angles, flows = split
        results[offset] = replace(dcopf, generation_mw=generation, angle_by_bus=angles, flow_mw_by_branch=flows)
    return tuple(results), tuple(fallbacks)


def _colocated_generator_tie_break(
    dcopfs: Sequence[DCOPFResult],
    candidates_by_period: Sequence[Sequence[Generator]],
    groups: dict[str, tuple[tuple[float, tuple[str, ...]], ...]],
    *,
    period_indices: Sequence[int],
) -> tuple[tuple[DCOPFResult, ...], tuple[dict[str, object], ...]]:
    """Deterministic tie-break for co-located team generators.

    The LP fixes only each bus's total private generation; its split among
    generators at the same bus is degenerate.  For every bus and period the
    total is re-split in proportion to generator capacity (see
    :func:`_proportional_bus_split`); where that fails, the solver split of
    that bus-period is kept and a fallback record is returned.  Only ``generation_mw``
    entries of team generator segments change; bus totals, the objective,
    flows and LMPs are untouched.
    """
    if not groups:
        return tuple(dcopfs), ()
    count = len(dcopfs)
    new_generation = [dict(dcopf.generation_mw) for dcopf in dcopfs]
    fallbacks: list[dict[str, object]] = []
    for bus_id, members in sorted(groups.items()):
        for start in range(count):
            offsets = (start,)
            splits: dict[int, dict[str, float]] = {}
            reason = None
            for offset in offsets:
                candidate_by_id = {candidate.generator_id: candidate for candidate in candidates_by_period[offset]}
                split = _proportional_bus_split(dcopfs[offset].generation_mw, members, candidate_by_id)
                if split is None:
                    reason = "cost_or_total_mismatch"
                    break
                splits[offset] = split
            if reason is not None:
                fallbacks.append(
                    {
                        "bus_id": bus_id,
                        "first_period_index": period_indices[start],
                        "periods": len(offsets),
                        "reason": reason,
                    }
                )
                continue
            for offset in offsets:
                new_generation[offset].update(splits[offset])
    return (
        tuple(replace(dcopf, generation_mw=generation) for dcopf, generation in zip(dcopfs, new_generation)),
        tuple(fallbacks),
    )


def _connection_load_by_bus(
    connections: Sequence[ConnectionPlan],
    period_index: int,
) -> dict[str, float]:
    demand_by_bus: dict[str, float] = {}
    for connection in connections:
        amount = _connection_load(connection, period_index)
        demand_by_bus[connection.bus_id] = demand_by_bus.get(connection.bus_id, 0.0) + amount
    return demand_by_bus


def _connection_load(connection: ConnectionPlan, period_index: int) -> float:
    if period_index < 0:
        raise ValueError(f"connection {connection.connection_id} profile is too short for period {period_index}")
    if not connection.profile:
        return connection.capacity_mw
    if period_index >= len(connection.profile):
        raise ValueError(f"connection {connection.connection_id} profile is too short for period {period_index}")
    return connection.capacity_mw * connection.profile[period_index]


def _student_generators(
    generators: Sequence[GeneratorPlan],
    connection_by_id: dict[str, ConnectionPlan],
    period_index: int,
    *,
    id_prefix: tuple[str, ...] = (),
) -> tuple[Generator, ...]:
    """A team's generators in one period, each fixed at its must-run output.

    A site's generator offsets the site's own load: it runs at
    ``min(G, site load)`` in every period, whatever its cost and the grid
    price.  Its output is split into the three cost segments (filled in cost
    order) only to price it; every segment is fixed (``p_min = p_max``), so
    the generators change the dispatch only by lowering the net load at
    their bus.
    """
    remaining_by_connection: dict[str, float] = {}
    candidates: list[Generator] = []
    for generator in generators:
        connection = connection_by_id[generator.connection_id]
        remaining = remaining_by_connection.get(
            connection.connection_id, max(_connection_load(connection, period_index), 0.0)
        )
        output = min(max(generator.capacity_mw, 0.0), remaining)
        remaining_by_connection[connection.connection_id] = remaining - output
        for segment, (fraction, cost) in enumerate(TEAM_GENERATOR_COST_CURVE, start=1):
            capacity_mw = min(generator.capacity_mw * fraction, output)
            output = max(output - capacity_mw, 0.0)
            candidates.append(
                Generator(
                    generator_id=_student_generator_segment_id(*id_prefix, generator.generator_id, segment=segment),
                    bus_id=connection.bus_id,
                    p_min_mw=capacity_mw,
                    p_max_mw=capacity_mw,
                    marginal_cost_per_mwh=cost,
                )
            )
    return tuple(candidates)


def _must_run_by_bus(candidates: Sequence[Generator]) -> dict[str, float]:
    """Fixed team generation per bus."""
    by_bus: dict[str, float] = {}
    for candidate in candidates:
        by_bus[candidate.bus_id] = by_bus.get(candidate.bus_id, 0.0) + candidate.p_max_mw
    return by_bus


def _net_of_must_run(load_by_bus: dict[str, float], candidates: Sequence[Generator]) -> dict[str, float]:
    """A team's load at each bus net of its must-run generation: the most its
    batteries may discharge there."""
    must_run = _must_run_by_bus(candidates)
    return {bus_id: max(load - must_run.get(bus_id, 0.0), 0.0) for bus_id, load in load_by_bus.items()}


def _storage_schedule(
    plan: TeamPlan,
    connections: Sequence[ConnectionPlan],
    period_indices: tuple[int, ...],
    *,
    time_step_hours: float = 1.0,
) -> dict[str, dict[str, object]]:
    """Build the legacy deterministic continuous peak-shaving schedule.

    This helper is used only by the no-prepared-artifact compatibility path. It
    is not the centralized prepared-artifact horizon solve, which uses a
    binary-MIP formulation and requires ``highspy``. Storage is ideal-efficiency.
    It starts at half energy, never discharges more than its prior state, and
    ends at or above half energy. Charging is represented as additional owner
    load; storage cannot export to another team.
    """
    if not plan.storages:
        return {}
    if not math.isfinite(time_step_hours) or time_step_hours <= 0:
        raise ValueError("time_step_hours must be finite and positive")
    if tuple(period_indices) != tuple(range(min(period_indices), max(period_indices) + 1)):
        raise ValueError("storage-enabled evaluation requires contiguous period_indices")
    connection_by_id = {connection.connection_id: connection for connection in connections}
    load_by_connection = {
        connection.connection_id: {
            period: _connection_load(connection, period)
            for period in period_indices
        }
        for connection in connections
    }
    load_by_period = {
        period: sum(load_by_connection[connection_id][period] for connection_id in load_by_connection)
        for period in period_indices
    }
    inactive_connection_ids = {
        connection_id
        for connection_id, loads in load_by_connection.items()
        if not any(amount > 0.0 for amount in loads.values())
    }
    threshold = sorted(load_by_period.values())[len(load_by_period) // 2]
    storage_by_connection: dict[str, list[str]] = {}
    for storage in sorted(plan.storages, key=lambda item: item.storage_id):
        if storage.connection_id not in connection_by_id:
            raise ValueError(f"storage {storage.storage_id} references unknown connection")
        storage_by_connection.setdefault(storage.connection_id, []).append(storage.storage_id)
    result: dict[str, dict[str, object]] = {}
    for storage in sorted(plan.storages, key=lambda item: item.storage_id):
        connection = next(item for item in connections if item.connection_id == storage.connection_id)
        if storage.connection_id in inactive_connection_ids:
            result[storage.storage_id] = _idle_storage_entry(
                storage,
                connection,
                period_indices,
            )
            continue
        soc = _initial_storage_soc(storage)
        charge: dict[int, float] = {}
        discharge: dict[int, float] = {}
        soc_by_period: dict[int, float] = {}
        for period in period_indices:
            if load_by_period[period] < threshold:
                amount = min(storage.power_mw, max((storage.energy_mwh - soc) / time_step_hours, 0.0))
                charge[period] = max(amount, 0.0)
                discharge[period] = 0.0
            else:
                already_allocated = sum(
                    result[other_storage_id]["discharge"][period]
                    for other_storage_id in storage_by_connection[storage.connection_id]
                    if other_storage_id in result
                )
                residual_load = max(
                    load_by_connection[storage.connection_id][period] - already_allocated,
                    0.0,
                )
                amount = min(
                    storage.power_mw,
                    residual_load,
                    max((soc - storage.energy_mwh * 0.5) / time_step_hours, 0.0),
                )
                discharge[period] = max(amount, 0.0)
                charge[period] = 0.0
            soc += (charge[period] - discharge[period]) * time_step_hours
            soc = min(max(soc, 0.0), storage.energy_mwh)
            soc_by_period[period] = soc
        result[storage.storage_id] = {
            "bus_id": connection.bus_id,
            "charge": charge,
            "discharge": discharge,
            "soc": soc_by_period,
        }
    return result


def _idle_storage_schedule(
    plan: TeamPlan,
    connections: Sequence[ConnectionPlan],
    period_indices: tuple[int, ...],
) -> dict[str, dict[str, object]]:
    connection_by_id = {connection.connection_id: connection for connection in connections}
    return {
        storage.storage_id: _idle_storage_entry(
            storage,
            connection_by_id[storage.connection_id],
            period_indices,
        )
        for storage in sorted(plan.storages, key=lambda item: item.storage_id)
    }


def _idle_storage_entry(
    storage,
    connection: ConnectionPlan,
    period_indices: tuple[int, ...],
) -> dict[str, object]:
    return {
        "bus_id": connection.bus_id,
        "charge": {period: 0.0 for period in period_indices},
        "discharge": {period: 0.0 for period in period_indices},
        "soc": {
            period: _initial_storage_soc(storage)
            for period in period_indices
        },
    }


def _initial_storage_soc(storage) -> float:
    if not _is_finite_number(storage.power_mw) or storage.power_mw <= 0:
        raise ValueError(f"storage {storage.storage_id} power must be finite and positive")
    if not _is_finite_number(storage.energy_mwh) or storage.energy_mwh <= 0:
        raise ValueError(f"storage {storage.storage_id} energy must be finite and positive")
    initial = storage.initial_state_of_charge_mwh
    if initial is None:
        return storage.energy_mwh * 0.5
    if (
        not _is_finite_number(initial)
        or initial < storage.energy_mwh * 0.5
        or initial > storage.energy_mwh
    ):
        raise ValueError(
            f"storage {storage.storage_id} initial state of charge must be finite "
            "and at least half of, and within, its energy capacity"
        )
    return initial


def _storage_schedule_has_activity(schedule: dict[str, dict[str, object]]) -> bool:
    return any(
        charge != 0.0 or discharge != 0.0
        for values in schedule.values()
        for charge, discharge in zip(values["charge"].values(), values["discharge"].values())
    )
