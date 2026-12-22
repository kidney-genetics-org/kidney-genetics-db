"""Community detection runs in a worker process: same partitions, responsive event loop."""

import asyncio
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import igraph as ig
import pytest

from app.services import community_detection
from app.services.network_analysis_service import NetworkAnalysisService


def _graph(n: int, m: int, seed: int = 0) -> ig.Graph:
    rng = random.Random(seed)
    pairs = {tuple(sorted(rng.sample(range(n), 2))) for _ in range(m)}
    graph = ig.Graph(n=n, edges=sorted(pairs, key=lambda _: rng.random()))
    graph.vs["gene_id"] = [1000 + i for i in range(n)]
    if graph.ecount():
        graph.es["weight"] = [rng.randint(400, 999) / 1000 for _ in range(graph.ecount())]
    return graph


def _reference(service: NetworkAnalysisService, graph: ig.Graph, algorithm: str, seed: int):
    """The same calls on the caller's graph in this process."""
    config, weights = service.config, "weight" if graph.ecount() else None
    ig.set_random_number_generator(random.Random(seed))
    try:
        if algorithm == "leiden":
            resolution = config["leiden_resolution"]
            partition = graph.community_leiden(
                objective_function=config["leiden_objective"],
                weights=weights,
                resolution=resolution,
                n_iterations=config["leiden_iterations"],
            )
        elif algorithm == "louvain":
            resolution = config["louvain_resolution"]
            partition = graph.community_multilevel(weights=weights, resolution=resolution)
        else:
            resolution = 1.0
            partition = graph.community_walktrap(
                weights=weights, steps=config["walktrap_steps"]
            ).as_clustering()
    finally:
        ig.set_random_number_generator(random)
    clusters = {graph.vs[v]["gene_id"]: c for c, vs in enumerate(partition) for v in vs}
    modularity = (
        graph.modularity(partition, weights=weights, resolution=resolution)
        if graph.ecount()
        else 0.0
    )
    return clusters, modularity


@pytest.mark.unit
@pytest.mark.parametrize("algorithm", ["leiden", "louvain", "walktrap"])
def test_partitions_match_an_in_process_run(algorithm):
    service = NetworkAnalysisService()
    full = _graph(150, 700)
    graphs = [full, full.subgraph(range(20, 120)), _graph(5, 0), _graph(60, 40, seed=3)]
    for graph in graphs:
        for seed in (0, 7):
            clusters, modularity, _ = service._detect_communities_sync(graph, algorithm, seed)
            expected, expected_modularity = _reference(service, graph, algorithm, seed)
            assert list(clusters.items()) == list(expected.items())  # same IDs, same order
            assert modularity == expected_modularity


@pytest.mark.unit
@pytest.mark.asyncio
async def test_event_loop_stays_responsive_during_walktrap():
    service = NetworkAnalysisService()
    await service.detect_communities(_graph(5, 6), MagicMock(), "walktrap")  # start the worker
    graph = _graph(1800, 22000)
    longest = 0.0

    async def watch() -> None:
        nonlocal longest
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0.002)
            now = time.perf_counter()
            longest, last = max(longest, now - last), now

    watcher = asyncio.create_task(watch())
    await asyncio.sleep(0.02)
    started = time.perf_counter()
    await service.detect_communities(graph, MagicMock(), "walktrap")
    duration = time.perf_counter() - started
    watcher.cancel()
    # Holding the GIL stalls the loop for nearly the whole run
    assert longest < duration / 2, f"stalled {longest:.3f}s of {duration:.3f}s"


@pytest.mark.unit
def test_killed_worker_is_replaced():
    service = NetworkAnalysisService()
    graph = _graph(30, 60)
    before = service._detect_communities_sync(graph, "leiden", 1)
    (worker_pid,) = community_detection._get_pool()._processes
    os.kill(worker_pid, signal.SIGKILL)
    assert service._detect_communities_sync(graph, "leiden", 1) == before


PARENT = """
import os, signal
from app.services import community_detection
if __name__ == "__main__":
    community_detection.detect_communities(2, [(0, 1)], None, "walktrap", {"steps": 4}, 1.0)
    print(*community_detection._get_pool()._processes, flush=True)
    os.kill(os.getpid(), signal.SIGTERM)  # how uvicorn ends: no atexit handlers
"""


@pytest.mark.unit
def test_worker_ends_with_a_terminated_parent(tmp_path):
    script = tmp_path / "parent.py"
    script.write_text(PARENT)
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])}
    with (tmp_path / "out").open("w+") as out:  # a pipe would stay open in the orphan
        parent = subprocess.run([sys.executable, str(script)], env=env, stdout=out, timeout=60)
        out.seek(0)
        worker_pid = int(out.read().split()[-1])
    assert parent.returncode == -signal.SIGTERM

    def running() -> bool:
        try:
            with open(f"/proc/{worker_pid}/stat") as stat:
                return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False

    deadline = time.monotonic() + 10
    while running() and time.monotonic() < deadline:
        time.sleep(0.05)
    orphaned = running()
    if orphaned:
        os.kill(worker_pid, signal.SIGKILL)
    assert not orphaned
