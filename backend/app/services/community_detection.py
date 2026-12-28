"""
igraph community detection in a separate process.

python-igraph holds the GIL for the whole run, so a thread pool does not keep the event loop
responsive (Walktrap on 2,000 genes takes over a second). One spawned worker process runs the
jobs one at a time. It starts on the first request, imports only this module and igraph
(about 80-120 MB), and ends with the application.
"""

import multiprocessing
import os
import random
import signal
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any

import igraph as ig

_pool: ProcessPoolExecutor | None = None
_pool_lock = threading.Lock()


def _exit_with_parent() -> None:
    parent = multiprocessing.parent_process()
    if parent is not None:
        parent.join()
        os._exit(0)


def _init_worker() -> None:
    # Ctrl-C reaches the whole process group; this worker ends with its parent instead
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # uvicorn ends by re-raising SIGTERM, which skips the executor's atexit shutdown and would
    # leave an orphan behind on every --reload
    threading.Thread(target=_exit_with_parent, daemon=True).start()


def _detect(
    n_vertices: int,
    edges: list[tuple[int, int]],
    weights: list[float] | None,
    algorithm: str,
    params: dict[str, Any],
    modularity_resolution: float,
) -> tuple[list[int], float]:
    """Runs in the worker: (cluster ID per vertex, modularity)."""
    graph = ig.Graph(n=n_vertices, edges=edges)
    # Leiden and Louvain draw from igraph's process-wide RNG (#331)
    ig.set_random_number_generator(random.Random(params.get("seed", 0)))

    if algorithm == "leiden":
        partition = graph.community_leiden(
            objective_function=params["objective"],
            weights=weights,
            resolution=params["resolution"],
            n_iterations=params["iterations"],
        )
    elif algorithm == "louvain":
        partition = graph.community_multilevel(weights=weights, resolution=params["resolution"])
    elif algorithm == "walktrap":
        partition = graph.community_walktrap(weights=weights, steps=params["steps"]).as_clustering()
    else:
        raise ValueError(f"Unknown algorithm: {algorithm}")

    # igraph returns NaN without edges, so an edgeless graph scores 0
    modularity = (
        graph.modularity(partition, weights=weights, resolution=modularity_resolution)
        if edges
        else 0.0
    )
    return partition.membership, modularity


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(
                max_workers=1,
                # Never fork a process that runs threads (DB pools, event loop)
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_init_worker,
            )
        return _pool


def _discard_pool(broken: ProcessPoolExecutor) -> None:
    global _pool
    with _pool_lock:
        if _pool is broken:
            _pool = None
    broken.shutdown(wait=False)


def detect_communities(*args: Any) -> tuple[list[int], float]:
    """Run ``_detect(*args)`` in the worker process; blocks, so call it from a thread."""
    pool = _get_pool()
    try:
        return pool.submit(_detect, *args).result()
    except BrokenProcessPool:  # the worker was killed (e.g. out of memory): one fresh attempt
        _discard_pool(pool)
        return _get_pool().submit(_detect, *args).result()
