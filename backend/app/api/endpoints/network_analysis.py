"""
Network Analysis API endpoints - PPI networks and functional enrichment
"""

import time
from typing import Any

import igraph as ig
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db
from app.core.cache_decorator import cache
from app.core.exceptions import ValidationError
from app.core.logging import get_logger
from app.core.rate_limit import LIMIT_NETWORK, limiter
from app.schemas.network import (
    GOEnrichmentRequest,
    GOEnrichmentResponse,
    HPOBatchEnrichmentRequest,
    HPOBatchEnrichmentResponse,
    HPOEnrichmentRequest,
    HPOEnrichmentResponse,
    NetworkBuildRequest,
    NetworkBuildResponse,
    NetworkClusterRequest,
    NetworkClusterResponse,
    SubgraphRequest,
)
from app.services.enrichment_service import (
    EnrichmentService,
    EnrichrError,
    EnrichrTimeoutError,
)
from app.services.network_analysis_service import network_service

router = APIRouter()
logger = get_logger(__name__)

# Service instances (stateless - no session stored)
enrichment_service = EnrichmentService()


def igraph_to_cytoscape(
    graph: ig.Graph, cluster_colors: dict[int, str] | None = None
) -> dict[str, Any]:
    """
    Convert igraph to Cytoscape.js JSON format.

    Args:
        graph: igraph.Graph with gene_id and symbol vertex attributes
        cluster_colors: Optional mapping of cluster_id -> color (hex)

    Returns:
        Cytoscape.js JSON with nodes and edges
    """
    elements = []

    # Add nodes
    for vertex in graph.vs:
        gene_id = vertex["gene_id"]
        symbol = vertex["symbol"]

        node_data = {
            "data": {
                "id": str(gene_id),
                "label": symbol,
                "gene_id": gene_id,
                "degree": vertex.degree(),
            }
        }

        # Add cluster color if provided
        if cluster_colors and "cluster_id" in vertex.attributes():
            cluster_id = vertex["cluster_id"]
            node_data["data"]["cluster_id"] = cluster_id
            if cluster_id in cluster_colors:
                node_data["data"]["color"] = cluster_colors[cluster_id]

        elements.append(node_data)

    # Add edges
    for edge in graph.es:
        source_id = graph.vs[edge.source]["gene_id"]
        target_id = graph.vs[edge.target]["gene_id"]

        edge_data = {
            "data": {
                "id": f"{source_id}_{target_id}",
                "source": str(source_id),
                "target": str(target_id),
                "weight": edge["weight"] if "weight" in edge.attributes() else 1.0,
                "string_score": edge["string_score"]
                if "string_score" in edge.attributes()
                else None,
            }
        }

        elements.append(edge_data)

    return {"elements": elements}


def generate_cluster_colors(num_clusters: int) -> dict[int, str]:
    """
    Generate distinct colors for clusters.

    Uses a categorical color palette for visual distinction.

    Args:
        num_clusters: Number of clusters to color

    Returns:
        {cluster_id: hex_color}
    """
    # Material Design categorical palette (up to 20 distinct colors)
    colors = [
        "#1f77b4",  # Blue
        "#ff7f0e",  # Orange
        "#2ca02c",  # Green
        "#d62728",  # Red
        "#9467bd",  # Purple
        "#8c564b",  # Brown
        "#e377c2",  # Pink
        "#7f7f7f",  # Gray
        "#bcbd22",  # Olive
        "#17becf",  # Cyan
        "#aec7e8",  # Light blue
        "#ffbb78",  # Light orange
        "#98df8a",  # Light green
        "#ff9896",  # Light red
        "#c5b0d5",  # Light purple
        "#c49c94",  # Light brown
        "#f7b6d2",  # Light pink
        "#c7c7c7",  # Light gray
        "#dbdb8d",  # Light olive
        "#9edae5",  # Light cyan
    ]

    # Cycle colors if more clusters than colors
    return {i: colors[i % len(colors)] for i in range(num_clusters)}


@router.post("/build", response_model=NetworkBuildResponse)
@limiter.limit(LIMIT_NETWORK)
@cache(namespace="network_analysis", ttl=3600)
async def build_network(
    request: Request,
    response: Response,
    body: NetworkBuildRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Build protein-protein interaction network from STRING-DB data.

    Constructs network from gene_annotations.annotations JSONB column
    where source='string_ppi'.

    Performance: <1s for 500 nodes, cached for 1 hour
    """
    start_time = time.time()

    # Validate max nodes
    if len(body.gene_ids) > 2000:
        raise ValidationError(
            field="gene_ids", reason=f"Maximum 2000 genes allowed, got {len(body.gene_ids)}"
        )

    await logger.info(
        "Building network", gene_count=len(body.gene_ids), min_score=body.min_string_score
    )

    # Build network using service (DB work runs in the thread pool)
    graph = await network_service.build_network_from_string_data(
        gene_ids=body.gene_ids, session=db, min_string_score=body.min_string_score
    )
    if graph.vcount() == 0:
        raise HTTPException(status_code=404, detail="No valid genes found")
    unknown_gene_ids = graph["unknown_gene_ids"]

    await logger.info(
        "Initial network built",
        nodes=graph.vcount(),
        edges=graph.ecount(),
        components=len(graph.connected_components()),
    )

    # Apply filtering if requested
    if body.min_degree > 0 or body.remove_isolated or body.largest_component_only:
        await logger.info(
            "Applying network filters",
            min_degree=body.min_degree,
            remove_isolated=body.remove_isolated,
            largest_component_only=body.largest_component_only,
        )
        graph = await network_service.filter_network(
            graph=graph,
            session=db,
            min_degree=body.min_degree,
            remove_isolated=body.remove_isolated,
            largest_component_only=body.largest_component_only,
        )
        await logger.info(
            "Network filtering applied", final_nodes=graph.vcount(), final_edges=graph.ecount()
        )

    # Convert to Cytoscape.js format and compute component count off the event loop
    def _serialize_build() -> tuple[dict[str, Any], int, int, int]:
        return (
            igraph_to_cytoscape(graph),
            graph.vcount(),
            graph.ecount(),
            len(graph.connected_components()),
        )

    cytoscape_json, nodes, edges, components = await run_in_threadpool(_serialize_build)

    elapsed_ms = (time.time() - start_time) * 1000

    await logger.info(
        "Network build complete",
        nodes=nodes,
        edges=edges,
        components=components,
        elapsed_ms=round(elapsed_ms, 2),
    )

    return NetworkBuildResponse(
        nodes=nodes,
        edges=edges,
        components=components,
        cytoscape_json=cytoscape_json,
        unknown_gene_ids=unknown_gene_ids,
    )


@router.post("/cluster", response_model=NetworkClusterResponse)
@limiter.limit(LIMIT_NETWORK)
@cache(namespace="network_analysis", ttl=3600)
async def cluster_network(
    request: Request,
    response: Response,
    body: NetworkClusterRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Detect communities in PPI network using graph clustering.

    Supports Leiden (default), Louvain, and Walktrap algorithms.

    Performance: <2s for 500 nodes with Leiden
    """
    start_time = time.time()

    # Validate max nodes
    if len(body.gene_ids) > 2000:
        raise ValidationError(
            field="gene_ids", reason=f"Maximum 2000 genes allowed, got {len(body.gene_ids)}"
        )

    await logger.info(
        "Clustering network",
        gene_count=len(body.gene_ids),
        algorithm=body.algorithm,
        remove_isolated=body.remove_isolated,
        min_degree=body.min_degree,
        min_cluster_size=body.min_cluster_size,
        largest_component_only=body.largest_component_only,
    )

    # Build network
    graph = await network_service.build_network_from_string_data(
        gene_ids=body.gene_ids, session=db, min_string_score=body.min_string_score
    )

    if graph.vcount() == 0:
        raise HTTPException(status_code=404, detail="No valid genes found")
    unknown_gene_ids = graph["unknown_gene_ids"]
    original_nodes = graph.vcount()

    await logger.info("Initial network for clustering", nodes=graph.vcount(), edges=graph.ecount())

    # Apply node filtering if requested
    if body.min_degree > 0 or body.remove_isolated or body.largest_component_only:
        await logger.info(
            "Applying node filters before clustering",
            min_degree=body.min_degree,
            remove_isolated=body.remove_isolated,
            largest_component_only=body.largest_component_only,
        )
        graph = await network_service.filter_network(
            graph=graph,
            session=db,
            min_degree=body.min_degree,
            remove_isolated=body.remove_isolated,
            largest_component_only=body.largest_component_only,
        )
        await logger.info(
            "Node filtering complete", filtered_nodes=graph.vcount(), filtered_edges=graph.ecount()
        )

    # Detect communities
    gene_to_cluster, modularity, parameters = await network_service.detect_communities(
        graph=graph, session=db, algorithm=body.algorithm, seed=body.seed
    )

    # Apply cluster size filtering if requested
    if body.min_cluster_size > 1:
        await logger.info(
            "Filtering clusters by size",
            original_clusters=len(set(gene_to_cluster.values())),
            min_cluster_size=body.min_cluster_size,
        )
        gene_to_cluster = await network_service.filter_clusters_by_size(
            gene_to_cluster=gene_to_cluster, session=db, min_cluster_size=body.min_cluster_size
        )

    # Calculate cluster colors
    num_clusters = len(set(gene_to_cluster.values()))
    cluster_colors = generate_cluster_colors(num_clusters)

    def _finalize_clustered_graph() -> tuple[dict[str, Any], int, int, int, bool]:
        work_graph = graph
        all_filtered = False
        if body.min_cluster_size > 1:
            genes_in_clusters = set(gene_to_cluster.keys())
            vertices_to_keep = [v.index for v in work_graph.vs if v["gene_id"] in genes_in_clusters]
            if vertices_to_keep:
                work_graph = work_graph.subgraph(vertices_to_keep)
            else:
                work_graph = ig.Graph()
                all_filtered = True

        # Copy: the graph may be the service's cached instance, which must stay unannotated
        annotated = work_graph.copy()
        for vertex in annotated.vs:
            gene_id = vertex["gene_id"]
            vertex["cluster_id"] = gene_to_cluster.get(gene_id, -1)

        return (
            igraph_to_cytoscape(annotated, cluster_colors),
            annotated.vcount(),
            annotated.ecount(),
            len(annotated.connected_components()),
            all_filtered,
        )

    cytoscape_json, nodes, edges, components, all_filtered = await run_in_threadpool(
        _finalize_clustered_graph
    )
    if body.min_cluster_size > 1:
        if all_filtered:
            await logger.warning("All genes filtered out - returning empty graph")
        else:
            await logger.info(
                "Filtered graph to clustered genes only",
                original_nodes=original_nodes,
                filtered_nodes=nodes,
                removed_nodes=original_nodes - nodes,
            )

    elapsed_ms = (time.time() - start_time) * 1000

    await logger.info(
        "Clustering complete",
        num_clusters=num_clusters,
        modularity=round(modularity, 3),
        algorithm=body.algorithm,
        elapsed_ms=round(elapsed_ms, 2),
    )

    return NetworkClusterResponse(
        nodes=nodes,
        edges=edges,
        components=components,
        clusters=gene_to_cluster,
        num_clusters=num_clusters,
        modularity=round(modularity, 3),
        algorithm=body.algorithm,
        parameters=parameters,
        cytoscape_json=cytoscape_json,
        unknown_gene_ids=unknown_gene_ids,
    )


@router.post("/subgraph", response_model=NetworkBuildResponse)
@limiter.limit(LIMIT_NETWORK)
@cache(namespace="network_analysis", ttl=3600)
async def extract_subgraph(
    request: Request,
    response: Response,
    body: SubgraphRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Extract k-hop neighborhood subgraph around seed genes.

    Useful for focused visualization of genes and their immediate neighbors.
    """
    start_time = time.time()

    await logger.info("Extracting subgraph", seed_count=len(body.seed_gene_ids), k_hops=body.k)

    # Build full network
    full_graph = await network_service.build_network_from_string_data(
        gene_ids=body.gene_ids, session=db, min_string_score=body.min_string_score
    )

    # Extract k-hop subgraph
    subgraph = await network_service.get_k_hop_subgraph(
        graph=full_graph, seed_gene_ids=body.seed_gene_ids, session=db, k=body.k
    )

    # Convert to Cytoscape.js off the event loop
    def _serialize_subgraph() -> tuple[dict[str, Any], int, int, int]:
        return (
            igraph_to_cytoscape(subgraph),
            subgraph.vcount(),
            subgraph.ecount(),
            len(subgraph.connected_components()),
        )

    cytoscape_json, nodes, edges, components = await run_in_threadpool(_serialize_subgraph)

    elapsed_ms = (time.time() - start_time) * 1000

    await logger.info(
        "Subgraph extracted",
        nodes=nodes,
        edges=edges,
        elapsed_ms=round(elapsed_ms, 2),
    )

    return NetworkBuildResponse(
        nodes=nodes,
        edges=edges,
        components=components,
        cytoscape_json=cytoscape_json,
        unknown_gene_ids=full_graph["unknown_gene_ids"],
    )


@router.post("/enrich/hpo", response_model=HPOEnrichmentResponse)
@limiter.limit(LIMIT_NETWORK)
@cache(namespace="network_analysis", ttl=1800)
async def enrich_hpo(
    request: Request,
    response: Response,
    body: HPOEnrichmentRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Perform HPO term enrichment analysis using Fisher's exact test.

    Tests for over-representation of HPO phenotypes in gene cluster
    compared to background. Uses Benjamini-Hochberg FDR correction within
    this request only; to control FDR across communities use /enrich/hpo/batch.
    """
    start_time = time.time()

    await logger.info(
        "Starting HPO enrichment",
        cluster_size=len(body.cluster_genes),
        fdr_threshold=body.fdr_threshold,
    )

    # Perform enrichment
    results, excluded = await enrichment_service.enrich_hpo_terms(
        cluster_genes=body.cluster_genes,
        session=db,
        background_genes=body.background_genes,
        fdr_threshold=body.fdr_threshold,
    )

    elapsed_ms = (time.time() - start_time) * 1000

    await logger.info(
        "HPO enrichment complete", significant_terms=len(results), elapsed_ms=round(elapsed_ms, 2)
    )

    return HPOEnrichmentResponse(
        results=results,
        total_terms=len(results),
        cluster_size=len(body.cluster_genes),
        fdr_threshold=body.fdr_threshold,
        excluded_genes=excluded,
    )


@router.post("/enrich/hpo/batch", response_model=HPOBatchEnrichmentResponse)
@limiter.limit(LIMIT_NETWORK)
@cache(namespace="network_analysis", ttl=1800)
async def enrich_hpo_batch(
    request: Request,
    response: Response,
    body: HPOBatchEnrichmentRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    HPO enrichment for several communities with Benjamini-Hochberg FDR pooled
    across all community x term pairs with at least one overlapping community
    gene (the same test family as /enrich/hpo), not across every possible pair.
    """
    results, total_tests, excluded = await enrichment_service.enrich_hpo_terms_batch(
        communities=body.communities,
        session=db,
        fdr_threshold=body.fdr_threshold,
        background_genes=body.background_genes,
    )
    return HPOBatchEnrichmentResponse(
        results=results,
        total_tests=total_tests,
        fdr_threshold=body.fdr_threshold,
        excluded_genes=excluded,
    )


@router.post("/enrich/go", response_model=GOEnrichmentResponse)
@limiter.limit(LIMIT_NETWORK)
@cache(namespace="network_analysis", ttl=1800)
async def enrich_go(
    request: Request,
    response: Response,
    body: GOEnrichmentRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Perform GO/KEGG enrichment using GSEApy with Enrichr API.

    IMPORTANT: Enrichr API has rate limits (2s minimum interval).
    Requests may timeout if API is slow (default: 120s timeout).

    Gene sets:
    - GO_Biological_Process_2023
    - GO_Molecular_Function_2023
    - GO_Cellular_Component_2023
    - KEGG_2021_Human
    - Reactome_2022
    - WikiPathway_2023_Human
    """
    start_time = time.time()

    await logger.info(
        "Starting GO enrichment",
        cluster_size=len(body.cluster_genes),
        gene_set=body.gene_set,
        timeout_seconds=body.timeout_seconds,
    )

    # Perform enrichment; surface upstream failures as HTTP 504/502 so @cache never caches them
    try:
        results = await enrichment_service.enrich_go_terms(
            cluster_genes=body.cluster_genes,
            session=db,
            gene_set=body.gene_set,
            fdr_threshold=body.fdr_threshold,
            timeout_seconds=body.timeout_seconds,
            background_genes=body.background_genes,
        )
    except EnrichrTimeoutError as e:
        raise HTTPException(status_code=504, detail=str(e)) from e
    except EnrichrError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    elapsed_ms = (time.time() - start_time) * 1000

    await logger.info(
        "GO enrichment complete", significant_terms=len(results), elapsed_ms=round(elapsed_ms, 2)
    )

    return GOEnrichmentResponse(
        results=results,
        total_terms=len(results),
        cluster_size=len(body.cluster_genes),
        gene_set=body.gene_set,
        fdr_threshold=body.fdr_threshold,
    )
