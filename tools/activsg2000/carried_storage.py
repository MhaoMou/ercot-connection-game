"""Submission 1 batteries carried into the Submission 2 dispatch.

In Submission 2 every Submission 1 site stays on the grid.  Its load net of
its must-run generator is fixed base demand (``demand_bus.csv`` of the
derived artifact), and its batteries stay in the dispatch: the grid operator
dispatches them centrally together with the Submission 2 batteries.  They are
not scored in Submission 2.

The derived artifact lists them in two files:

* ``carried_storage.csv``: ``storage_id, owner_id, bus_id, power_mw,
  energy_mwh``, one row per battery (allocated size);
* ``carried_owner_load.csv``: ``period_index, owner_id, bus_id,
  owner_load_mw``, the Submission 1 load net of must-run generation of each
  owner at each bus.

``owner_id`` is the team that built the battery.  A battery serves only its
team's load: a team's batteries at a bus, carried or new, may discharge at
most the team's Submission 1 load at the bus net of generation plus, when the
team builds there again, its Submission 2 load net of generation (the
Submission 2 dispatch and allocation add that part).  The owner load file
lists every team and bus with a Submission 1 site, including buses without a
carried battery.  An artifact without these files carries nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import csv
from dataclasses import dataclass
import math
from pathlib import Path

CARRIED_STORAGE_FILE = "carried_storage.csv"
CARRIED_OWNER_LOAD_FILE = "carried_owner_load.csv"
CARRIED_STORAGE_FIELDS = ("storage_id", "owner_id", "bus_id", "power_mw", "energy_mwh")
CARRIED_OWNER_LOAD_FIELDS = ("period_index", "owner_id", "bus_id", "owner_load_mw")
CARRIED_OWNER_PREFIX = "s1:"


@dataclass(frozen=True)
class CarriedStorage:
    """The carried batteries of a derived artifact."""

    storages: tuple[tuple[str, str, str, float, float], ...]
    # owner_id -> bus_id -> {artifact period index: owner load MW}
    owner_load_mw: Mapping[str, Mapping[str, Mapping[int, float]]]

    def owner_load(self, owner_id: str, bus_id: str, period_index: int) -> float:
        return float(self.owner_load_mw.get(owner_id, {}).get(bus_id, {}).get(period_index, 0.0))

    def owner_loads_by_period(self, period_indices: Sequence[int]) -> dict[str, tuple[dict[str, float], ...]]:
        """``{owner_id: ({bus_id: MW}, ...)}`` with one mapping per period."""
        return {
            owner_id: tuple(
                {bus_id: float(values.get(period_index, 0.0)) for bus_id, values in by_bus.items()}
                for period_index in period_indices
            )
            for owner_id, by_bus in self.owner_load_mw.items()
        }


def carried_storage_id(team_id: str, storage_id: str) -> str:
    """Solver ID of a carried battery, distinct from Submission 2 IDs."""
    return f"{CARRIED_OWNER_PREFIX}{team_id}:{storage_id}"


def _finite(value: str, path: Path, field: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{path}: {field} must be finite and non-negative")
    return number


def read_carried_storage(artifact_dir: str | Path) -> CarriedStorage | None:
    """The carried batteries of ``artifact_dir``, or ``None`` if there are none."""
    root = Path(artifact_dir)
    storage_path = root / CARRIED_STORAGE_FILE
    if not storage_path.is_file():
        return None
    load_path = root / CARRIED_OWNER_LOAD_FILE
    if not load_path.is_file():
        raise ValueError(f"{root} has {CARRIED_STORAGE_FILE} but no {CARRIED_OWNER_LOAD_FILE}")
    storages = []
    with storage_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CARRIED_STORAGE_FIELDS:
            raise ValueError(f"{storage_path} has an unexpected header")
        for row in reader:
            power = _finite(row["power_mw"], storage_path, "power_mw")
            energy = _finite(row["energy_mwh"], storage_path, "energy_mwh")
            if power > 0.0 and energy > 0.0:
                storages.append((row["storage_id"], row["owner_id"], row["bus_id"], power, energy))
    ids = [storage[0] for storage in storages]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{storage_path} repeats a storage_id")
    owner_load: dict[str, dict[str, dict[int, float]]] = {}
    with load_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CARRIED_OWNER_LOAD_FIELDS:
            raise ValueError(f"{load_path} has an unexpected header")
        for row in reader:
            owner_load.setdefault(row["owner_id"], {}).setdefault(row["bus_id"], {})[int(row["period_index"])] = _finite(
                row["owner_load_mw"], load_path, "owner_load_mw"
            )
    if not storages and not owner_load:
        return None
    return CarriedStorage(storages=tuple(sorted(storages)), owner_load_mw=owner_load)


def write_carried_storage(
    output_dir: str | Path,
    storages: Iterable[tuple[str, str, str, float, float]],
    owner_load_rows: Iterable[tuple[int, str, str, float]],
) -> None:
    """Write the two carried-storage files into a derived artifact."""
    root = Path(output_dir)
    with (root / CARRIED_STORAGE_FILE).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(CARRIED_STORAGE_FIELDS)
        for storage_id, owner_id, bus_id, power, energy in sorted(storages):
            writer.writerow([storage_id, owner_id, bus_id, repr(float(power)), repr(float(energy))])
    with (root / CARRIED_OWNER_LOAD_FILE).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(CARRIED_OWNER_LOAD_FIELDS)
        for period_index, owner_id, bus_id, load in sorted(owner_load_rows):
            writer.writerow([period_index, owner_id, bus_id, repr(max(0.0, float(load)))])
