"""Look-alike: similarity to the ONE config-defined archetype (MVP §5.3, F4.3).

No KMeans, no learned clusters, no target set — the MVP is the "heuristic scorecard first"
rung of the Tech §4 maturity path. What is already real is the *shape* the later rungs
need: the engine takes a **list** of archetypes and maximises over it, so priors #2 and #3
(F4.3) and eventually learned centroids are config appends, not code.

The metric is a weighted, **one-sided** overlap, and both halves of that are load-bearing.

*Weighted overlap* rather than cosine, because cosine is scale-invariant: a household
evidenced on capacity alone points in almost the same direction as a household evidenced on
everything, so the "rich tourist" of worked example B would read as a near-perfect
look-alike on the strength of one dimension. Under overlap, a dimension nobody has resolved
contributes nothing at all, which is what makes B correctly score below A.

*One-sided* — a shortfall against the centroid costs, an overshoot never does — because the
alternative buries exactly the households this system exists to find. A two-sided metric
docks the ultra-wealthy optionality buyer (F4.3's prior #3) for being wealthier than the
seeded family, and docks the neighbour who skis more than the archetype for skiing more.
This is the same asymmetry the social boost carries (F4.4): evidence only ever moves a
record up. It also keeps fit monotone in confirmed evidence, which is a property worth
having and one the tests assert.
"""

from __future__ import annotations

from mip_contracts.config import Archetype

from .evidence import EvidenceView, saturate
from .params import EngineParams


def candidate_vector(view: EvidenceView, params: EngineParams) -> dict[str, float]:
    """The compact curated feature vector (Tech §4: small-N overfits big feature sets).

    Every dimension is built from *resolved* slots only, so an unresearched household
    reads zero on every dimension rather than being imputed a middle value.
    """
    vector: dict[str, float] = {}
    for dimension in params.dimensions:
        net = sum(item.contribution for item in view.resolved if item.name in dimension.slots)
        filled = saturate(max(0.0, net), params.dimension_saturation_k)
        vector[dimension.name] = filled * dimension.scale
    return vector


def similarity(vector: dict[str, float], archetype: Archetype) -> float:
    """Weighted, one-sided overlap of a candidate vector against one archetype centroid.

    Dimensions the archetype declares but the vector does not carry read as zero — an
    unevidenced dimension is a real dissimilarity, not a dimension to drop. A dimension the
    archetype places at zero carries no expectation and is skipped rather than scored.
    """
    accumulated = 0.0
    total_weight = 0.0
    for name, weight in archetype.weights.items():
        centre = archetype.centroid[name]
        if centre <= 0.0:
            continue  # No expectation on this dimension: it neither scores nor dilutes.
        total_weight += weight
        value = max(0.0, vector.get(name, 0.0))
        accumulated += weight * min(1.0, value / centre)
    if total_weight <= 0.0:
        return 0.0
    return max(0.0, min(1.0, accumulated / total_weight))


def lookalike_norm(
    vector: dict[str, float], archetypes: list[Archetype]
) -> tuple[float, str | None]:
    """``max_over_archetypes`` (Tech §4). Returns the score and the winning name."""
    best = 0.0
    winner: str | None = None
    for archetype in archetypes:
        score = similarity(vector, archetype)
        if winner is None or score > best:
            best, winner = score, archetype.name
    return best, winner


__all__ = ["candidate_vector", "lookalike_norm", "similarity"]
