"""Qualifies `deploy/qdrant.yaml`'s optimizer CPU budget against Qdrant 1.12.4's permit arithmetic.

The arithmetic is unchanged in 1.12.5 and 1.12.6, the pinned server (as in `deploy/qdrant.yaml`).

`storage.performance.optimizer_cpu_budget` is two things at once in Qdrant 1.12: the number of
threads one HNSW build gets, and, because each optimization job holds a permit for its whole run,
the cap on how many jobs run at once across every collection (`lib/common/common/src/cpu.rs`,
`CpuBudget::try_acquire`; `lib/collection/src/update_handler.rs`, `launch_optimization`;
`lib/segment/src/index/hnsw_index/mod.rs`, `num_rayon_threads`). The 2026-10-17 out-of-memory
kill came from several concurrent segment merges, each building an inverted index on the heap,
so the budget must keep admitting one job at a time while giving that job many threads. The
permit rule is copied here from the source (a job asks for `desired` CPUs, gets
`min(free, desired)`, and is refused below `ceil(min(desired, budget) / 2)`), so a change to the
budget that would admit a second job fails here instead of on the box. No Qdrant is started.

See deploy/qdrant.yaml and docs/DECISIONS.md D8.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from wiki_mirror import embed

pytestmark = pytest.mark.unit

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"

#: Qdrant 1.12.4 (unchanged in 1.12.6) `thread_count_for_hnsw`
#: (`lib/common/common/src/defaults.rs`) for up to 48 cores:
#: the threads a build asks for when `max_indexing_threads` is 0.
_HNSW_THREADS_CAP = 8


def _budget() -> int:
    """The `optimizer_cpu_budget` the template sets."""
    config = yaml.safe_load((DEPLOY / "qdrant.yaml").read_text(encoding="utf-8"))
    budget = config["storage"]["performance"]["optimizer_cpu_budget"]
    assert isinstance(budget, int)
    return budget


def _permits(budget: int, cores: int) -> list[int]:
    """The CPUs each optimization job gets, until Qdrant refuses the next one.

    Mirrors `CpuBudget::try_acquire` with `max_indexing_threads` 0: a job desires
    `min(cores, 8)` CPUs, takes `min(free, desired)`, and is refused when that is under half of
    `min(desired, budget)`, rounded up.
    """
    desired = min(cores, _HNSW_THREADS_CAP)
    minimum = -(-min(desired, budget) // 2)
    free, granted = budget, []
    while min(free, desired) >= minimum:
        granted.append(min(free, desired))
        free -= granted[-1]
    return granted


@pytest.mark.parametrize("cores", [6, 8, 24, 48])
def test_the_budget_admits_one_optimization_job_at_a_time(cores: int) -> None:
    assert len(_permits(_budget(), cores)) == 1


def test_the_budget_gives_the_one_job_eight_threads_on_the_24_core_box() -> None:
    assert _permits(_budget(), cores=24) == [8]


def test_a_budget_of_twelve_would_admit_a_second_job() -> None:
    """The rule above is sensitive to the budget, so the two tests before it mean something."""
    assert len(_permits(12, cores=24)) == 2


def test_the_semantic_graph_leaves_the_thread_count_to_qdrants_default() -> None:
    """The permit arithmetic assumes `max_indexing_threads` is unset (0), so a build asks for 8."""
    assert embed.SEMANTIC_HNSW.max_indexing_threads is None
