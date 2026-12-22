"""Deterministic offline training for proportionate candidate families.

Two rails live here rather than in the store:

* **research-derived features stay separable.** Weights are fitted per feature and the
  ``research_contributed`` flag rides with each one, so a candidate can always be read as
  "this much of the signal came from research" — which is what makes the F4.9 no-research
  variant a real comparison rather than a relabelling;
* **an unstable clustering never becomes an archetype.** Every supported ``k`` is scored
  by silhouette and bootstrap stability; if nothing clears both bars the answer is a
  scorecard blend, not the least-bad ``k``.

The clustering is a small, seeded, pure-Python Lloyd's algorithm. It is deliberately not a
scikit-learn dependency: the batch sizes here are tens of rows, the run has to be
bit-reproducible from a recorded seed, and a numerical library that changes its
initialization between versions would silently change a recorded candidate's checksum.
"""

from __future__ import annotations

import hashlib
import math
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from mip_contracts.backtest import CandidateArchetype, ConfidenceInterval, MetricValue
from mip_contracts.learning import (
    ClusterStability,
    LearningCandidateKind,
    LearningCandidateVersion,
    MissingFeatureProjection,
    ModelFamilyParameters,
    ModelFeatureParameter,
    ModelPayload,
    TrainingBatch,
    TrainingExample,
    build_learning_candidate,
)
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import CensoringPolicy, PredictionTargetSpec

#: A clustering has to clear both bars to be admitted as an archetype. Below either one the
#: candidate is a scorecard blend.
MIN_SILHOUETTE = 0.25
MIN_BOOTSTRAP_STABILITY = 0.70

#: How far a blend leans toward the learned weights when clustering was unstable. It is a
#: lean, not a replacement: the scorecard is still the majority of the answer.
UNSTABLE_BLEND_WEIGHT = 0.25

#: Which labels count as a positive outcome when fitting weights.
POSITIVE_LABELS = frozenset({BehaviorClass.converted})

#: The cluster search needs at least three rows per cluster plus one held-out row. This is
#: an uncertainty bound on each offered k, not an events-per-variable training rule.
MAX_ARCHETYPE_K = 12

#: Fixed optimization settings are part of the deterministic training implementation.
REGULARIZATION_STRENGTH = 1.0
REGULARIZED_ITERATIONS = 400
UNCERTAINTY_RESAMPLES = 256


@dataclass(frozen=True)
class _Vector:
    household_ref: str
    values: tuple[float, ...]
    positive: bool


def _seeded_unit(seed: str, *parts: object) -> float:
    """A deterministic float in [0, 1) from a seed and a coordinate. No global RNG."""
    material = "|".join([seed, *(str(part) for part in parts)])
    digest = hashlib.sha256(material.encode()).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def feature_names(batch: TrainingBatch) -> tuple[str, ...]:
    names: set[str] = set()
    for example in batch.examples:
        names.update(feature.name for feature in example.features)
    return tuple(sorted(names))


def research_contributed_features(batch: TrainingBatch) -> frozenset[str]:
    """Feature names any example marked research-derived. Separability, kept explicit."""
    return frozenset(
        feature.name
        for example in batch.examples
        for feature in example.features
        if feature.research_contributed
    )


def _feature_lookups(batch: TrainingBatch) -> tuple[dict[str, float], ...]:
    lookups: list[dict[str, float]] = []
    for example in batch.examples:
        lookup: dict[str, float] = {}
        for feature in example.features:
            value = float(feature.value)
            if not math.isfinite(value):
                raise ValueError(f"feature {feature.name!r} must be finite")
            lookup[feature.name] = value
        lookups.append(lookup)
    return tuple(lookups)


def _model_features(batch: TrainingBatch, *, ranks: bool) -> tuple[ModelFeatureParameter, ...]:
    names = feature_names(batch)
    lookups = _feature_lookups(batch)
    research = research_contributed_features(batch)
    parameters: list[ModelFeatureParameter] = []
    for name in names:
        observed = tuple(sorted(row[name] for row in lookups if name in row))
        if not observed:
            raise ValueError(f"feature {name!r} has no observed values")
        center = sum(observed) / len(observed)
        scale = math.sqrt(sum((value - center) ** 2 for value in observed) / len(observed))
        parameters.append(
            ModelFeatureParameter(
                name=name,
                center=round(center, 12),
                scale=round(scale if scale > 1e-12 else 1.0, 12),
                rank_reference_values=(
                    tuple(round(value, 12) for value in observed) if ranks else ()
                ),
                research_contributed=name in research,
            )
        )
    return tuple(parameters)


def _smoothed_base_rate(batch: TrainingBatch) -> float:
    positives = sum(example.label in POSITIVE_LABELS for example in batch.examples)
    return (positives + 1.0) / (len(batch.examples) + 2.0)


def fit_regularized_linear(
    batch: TrainingBatch,
) -> tuple[dict[str, float], ModelFamilyParameters]:
    """Fit a deterministic L2-regularized logistic model.

    Missing values project to each feature's recorded training mean, which becomes zero
    after standardization. This preserves unknownness without claiming an observed zero.
    """
    features = _model_features(batch, ranks=False)
    lookups = _feature_lookups(batch)
    base_rate = _smoothed_base_rate(batch)
    intercept = math.log(base_rate / (1.0 - base_rate))
    coefficients = [0.0] * len(features)
    rows = [
        tuple((lookup.get(row.name, row.center) - row.center) / row.scale for row in features)
        for lookup in lookups
    ]
    labels = [1.0 if example.label in POSITIVE_LABELS else 0.0 for example in batch.examples]
    row_count = len(rows)
    for iteration in range(REGULARIZED_ITERATIONS):
        intercept_gradient = 0.0
        gradients = [0.0] * len(features)
        for values, label in zip(rows, labels, strict=True):
            linear = intercept + sum(
                coefficient * value for coefficient, value in zip(coefficients, values, strict=True)
            )
            probability = _sigmoid(linear)
            error = probability - label
            intercept_gradient += error
            for index, value in enumerate(values):
                gradients[index] += error * value
        step = 0.35 / math.sqrt(iteration + 1.0)
        intercept -= step * intercept_gradient / row_count
        for index in range(len(coefficients)):
            penalized = gradients[index] / row_count + (
                REGULARIZATION_STRENGTH * coefficients[index] / row_count
            )
            coefficients[index] -= step * penalized
    weights = {
        row.name: round(coefficient, 12)
        for row, coefficient in zip(features, coefficients, strict=True)
    }
    parameters = ModelFamilyParameters(
        kind=LearningCandidateKind.regularized_linear,
        missing_feature_projection=MissingFeatureProjection.training_mean,
        intercept=round(intercept, 12),
        fallback_score=round(_sigmoid(intercept), 12),
        features=features,
    )
    return weights, parameters


def _empirical_rank(value: float, references: Sequence[float]) -> float:
    left = bisect_left(references, value)
    right = bisect_right(references, value)
    return (left + right) / (2.0 * len(references))


def fit_rank_baseline(
    batch: TrainingBatch,
) -> tuple[dict[str, float], ModelFamilyParameters]:
    """Fit a monotone empirical-rank baseline over independently observed features."""
    features = _model_features(batch, ranks=True)
    lookups = _feature_lookups(batch)
    labels = tuple(example.label in POSITIVE_LABELS for example in batch.examples)
    raw: list[tuple[ModelFeatureParameter, float, float]] = []
    for feature in features:
        positive_ranks: list[float] = []
        negative_ranks: list[float] = []
        for lookup, positive in zip(lookups, labels, strict=True):
            if feature.name not in lookup:
                continue
            rank = _empirical_rank(lookup[feature.name], feature.rank_reference_values)
            (positive_ranks if positive else negative_ranks).append(rank)
        positive_mean = sum(positive_ranks) / len(positive_ranks) if positive_ranks else 0.5
        negative_mean = sum(negative_ranks) / len(negative_ranks) if negative_ranks else 0.5
        difference = positive_mean - negative_mean
        raw.append((feature, abs(difference), 1.0 if difference >= 0.0 else -1.0))
    total = sum(row[1] for row in raw)
    weights = (
        {
            feature.name: round(
                direction * (importance / total if total > 0.0 else 1.0 / len(raw)), 12
            )
            for feature, importance, direction in raw
        }
        if raw
        else {}
    )
    parameters = ModelFamilyParameters(
        kind=LearningCandidateKind.rank_baseline,
        missing_feature_projection=MissingFeatureProjection.observed_rank_renormalized,
        intercept=0.0,
        fallback_score=round(_smoothed_base_rate(batch), 12),
        features=features,
    )
    return weights, parameters


def _sigmoid(value: float) -> float:
    if value >= 0.0:
        inverse = math.exp(-min(value, 700.0))
        return 1.0 / (1.0 + inverse)
    exponential = math.exp(max(value, -700.0))
    return exponential / (1.0 + exponential)


def _vectors(batch: TrainingBatch, names: Sequence[str]) -> list[_Vector]:
    rows: list[_Vector] = []
    for example in batch.examples:
        lookup = {feature.name: feature.value for feature in example.features}
        rows.append(
            _Vector(
                household_ref=example.household_ref,
                values=tuple(float(lookup.get(name, 0.0)) for name in names),
                positive=example.label in POSITIVE_LABELS,
            )
        )
    return rows


def fit_weights(batch: TrainingBatch) -> dict[str, float]:
    """Per-feature separation between positive and negative examples, normalized to 1.

    Deliberately a difference of means rather than a fitted model: the batch sizes this
    phase can honestly produce are tens of rows, and a logistic fit on tens of rows reads
    as more knowledge than the data holds. What this does support is the comparison the
    shadow pass makes — which features move which way, and by how much.
    """
    names = feature_names(batch)
    rows = _vectors(batch, names)
    positives = [row for row in rows if row.positive]
    negatives = [row for row in rows if not row.positive]
    if not names or not positives or not negatives:
        return {}
    raw: dict[str, float] = {}
    for index, name in enumerate(names):
        positive_mean = sum(row.values[index] for row in positives) / len(positives)
        negative_mean = sum(row.values[index] for row in negatives) / len(negatives)
        raw[name] = abs(positive_mean - negative_mean)
    total = sum(raw.values())
    if total <= 0:
        # Every feature separates the classes equally badly — which is a real answer, and a
        # uniform weighting states it without pretending one feature won.
        return {name: round(1.0 / len(names), 6) for name in names}
    return {name: round(value / total, 6) for name, value in raw.items()}


def _assign(rows: Sequence[_Vector], centroids: Sequence[tuple[float, ...]]) -> list[int]:
    assignments: list[int] = []
    for row in rows:
        best, best_distance = 0, math.inf
        for index, centroid in enumerate(centroids):
            distance = sum((a - b) ** 2 for a, b in zip(row.values, centroid, strict=True))
            if distance < best_distance:
                best, best_distance = index, distance
        assignments.append(best)
    return assignments


def _recentre(
    rows: Sequence[_Vector], assignments: Sequence[int], k: int, previous: Sequence[tuple]
) -> list[tuple[float, ...]]:
    centroids: list[tuple[float, ...]] = []
    for cluster in range(k):
        members = [row for row, index in zip(rows, assignments, strict=True) if index == cluster]
        if not members:
            centroids.append(tuple(previous[cluster]))
            continue
        width = len(members[0].values)
        centroids.append(
            tuple(
                round(sum(member.values[axis] for member in members) / len(members), 9)
                for axis in range(width)
            )
        )
    return centroids


def kmeans(
    rows: Sequence[_Vector], k: int, seed: str, *, iterations: int = 25
) -> tuple[list[tuple[float, ...]], list[int]]:
    if len(rows) < k:
        raise ValueError("a clustering needs at least as many rows as clusters")
    width = len(rows[0].values)
    # Seeded initialization by rank, not by sampling: the same seed and the same rows give
    # the same starting centroids on any machine and any Python build.
    ordered = sorted(
        rows, key=lambda row: (_seeded_unit(seed, k, row.household_ref), row.household_ref)
    )
    centroids = [ordered[index].values for index in range(k)]
    assignments = _assign(rows, centroids)
    for _ in range(iterations):
        centroids = _recentre(rows, assignments, k, centroids)
        moved = _assign(rows, centroids)
        if moved == assignments:
            break
        assignments = moved
    if width == 0:
        centroids = [tuple() for _ in range(k)]
    return centroids, assignments


def silhouette(rows: Sequence[_Vector], assignments: Sequence[int], k: int) -> float:
    if k < 2 or len(rows) <= k:
        return -1.0
    scores: list[float] = []
    for index, row in enumerate(rows):
        own = assignments[index]
        same = [
            other
            for position, other in enumerate(rows)
            if assignments[position] == own and position != index
        ]
        if not same:
            scores.append(0.0)
            continue
        cohesion = sum(_distance(row, other) for other in same) / len(same)
        separations: list[float] = []
        for cluster in range(k):
            if cluster == own:
                continue
            members = [
                other for position, other in enumerate(rows) if assignments[position] == cluster
            ]
            if members:
                separations.append(sum(_distance(row, other) for other in members) / len(members))
        if not separations:
            scores.append(0.0)
            continue
        separation = min(separations)
        denominator = max(cohesion, separation)
        scores.append(0.0 if denominator == 0 else (separation - cohesion) / denominator)
    return round(sum(scores) / len(scores), 6)


def _distance(left: _Vector, right: _Vector) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left.values, right.values, strict=True)))


def bootstrap_stability(
    rows: Sequence[_Vector], k: int, seed: str, *, resamples: int = 16
) -> float:
    """Fraction of seeded resamples that reproduce the full-sample co-membership pairs.

    Co-membership rather than label identity, because cluster *numbering* is arbitrary and
    comparing labels across fits would report instability that is not there.
    """
    if len(rows) < k + 1:
        return 0.0
    _, base = kmeans(rows, k, seed)
    base_pairs = _co_membership(rows, base)
    agreements = 0.0
    for resample in range(resamples):
        sample = [
            rows[int(_seeded_unit(seed, "bootstrap", resample, position) * len(rows))]
            for position in range(len(rows))
        ]
        unique = {row.household_ref: row for row in sample}
        if len(unique) < k:
            continue
        subset = [unique[ref] for ref in sorted(unique)]
        _, assignments = kmeans(subset, k, f"{seed}|{resample}")
        pairs = _co_membership(subset, assignments)
        shared = set(pairs) & set(base_pairs)
        if not shared:
            continue
        agreements += sum(1 for pair in shared if pairs[pair] == base_pairs[pair]) / len(shared)
    return round(agreements / resamples, 6)


def _co_membership(
    rows: Sequence[_Vector], assignments: Sequence[int]
) -> dict[tuple[str, str], bool]:
    pairs: dict[tuple[str, str], bool] = {}
    for left in range(len(rows)):
        for right in range(left + 1, len(rows)):
            key = tuple(sorted((rows[left].household_ref, rows[right].household_ref)))
            pairs[key] = assignments[left] == assignments[right]  # type: ignore[index]
    return pairs


@dataclass(frozen=True)
class ClusterSearch:
    best: ClusterStability | None
    considered: tuple[ClusterStability, ...]
    centroids: tuple[tuple[float, ...], ...]


def supported_cluster_ks(row_count: int) -> tuple[int, ...]:
    """Return k values with three observed rows per cluster plus one held-out row."""
    k_max = min(MAX_ARCHETYPE_K, (row_count - 1) // 3)
    return tuple(range(2, k_max + 1)) if k_max >= 2 else ()


def search_archetypes(
    batch: TrainingBatch, seed: str, *, k_range: Sequence[int] | None = None
) -> ClusterSearch:
    """Try each supportable k and return a winner only if it clears both bars."""
    names = feature_names(batch)
    rows = _vectors(batch, names)
    requested_ks = tuple(k_range) if k_range is not None else supported_cluster_ks(len(rows))
    if any(isinstance(k, bool) or k < 2 or k > MAX_ARCHETYPE_K for k in requested_ks) or len(
        set(requested_ks)
    ) != len(requested_ks):
        raise ValueError(f"k_range must contain unique values in [2, {MAX_ARCHETYPE_K}]")
    ks = tuple(sorted(requested_ks))
    considered: list[ClusterStability] = []
    best: ClusterStability | None = None
    best_centroids: tuple[tuple[float, ...], ...] = ()
    for k in ks:
        if len(rows) < 3 * k + 1 or not names:
            continue
        centroids, assignments = kmeans(rows, k, seed)
        score = silhouette(rows, assignments, k)
        stability = bootstrap_stability(rows, k, seed)
        stable = score >= MIN_SILHOUETTE and stability >= MIN_BOOTSTRAP_STABILITY
        row = ClusterStability(
            k=k,
            silhouette=max(-1.0, min(1.0, score)),
            bootstrap_stability=max(0.0, min(1.0, stability)),
            stable=stable,
        )
        considered.append(row)
        if stable and (best is None or row.silhouette > best.silhouette):
            best = row
            best_centroids = tuple(centroids)
    return ClusterSearch(best=best, considered=tuple(considered), centroids=best_centroids)


def _pairwise_rank_separation(
    payload: ModelPayload, examples: Sequence[TrainingExample]
) -> tuple[float, int]:
    positives = [example_score(payload, row) for row in examples if row.label in POSITIVE_LABELS]
    negatives = [
        example_score(payload, row) for row in examples if row.label not in POSITIVE_LABELS
    ]
    comparisons = len(positives) * len(negatives)
    if comparisons == 0:
        return 0.5, 0
    won = sum(left > right for left in positives for right in negatives)
    tied = sum(left == right for left in positives for right in negatives)
    return (won + 0.5 * tied) / comparisons, min(len(positives), len(negatives))


def _resampled_pairwise_separations(
    payload: ModelPayload, batch: TrainingBatch, *, seed: str
) -> tuple[float, ...]:
    positives = [row for row in batch.examples if row.label in POSITIVE_LABELS]
    negatives = [row for row in batch.examples if row.label not in POSITIVE_LABELS]
    values: list[float] = []
    for resample in range(UNCERTAINTY_RESAMPLES):
        sampled = tuple(
            positives[int(_seeded_unit(seed, "positive", resample, index) * len(positives))]
            for index in range(len(positives))
        ) + tuple(
            negatives[int(_seeded_unit(seed, "negative", resample, index) * len(negatives))]
            for index in range(len(negatives))
        )
        point, _effective_n = _pairwise_rank_separation(payload, sampled)
        values.append(point)
    return tuple(sorted(values))


def _separation_metric(payload: ModelPayload, batch: TrainingBatch, *, seed: str) -> MetricValue:
    """Household-resampled interval with a conservative class-size uncertainty bound.

    Pairwise comparisons share households, so treating every pair as independent would
    manufacture precision. The interval includes both seeded household-bootstrap percentiles
    and a Wilson bound using the thinner class count. Its width shrinks from evidence, never
    from a sample floor.
    """
    point, effective_n = _pairwise_rank_separation(payload, batch.examples)
    if effective_n == 0:
        return MetricValue(
            name="pairwise_rank_separation",
            supportable=False,
            note="pairwise separation requires observed examples in both outcome classes",
        )
    z = 1.959963984540054
    denominator = 1.0 + z * z / effective_n
    center = (point + z * z / (2.0 * effective_n)) / denominator
    radius = (
        z
        * math.sqrt(point * (1.0 - point) / effective_n + z * z / (4.0 * effective_n * effective_n))
        / denominator
    )
    resampled = _resampled_pairwise_separations(payload, batch, seed=seed)
    low_index = int(0.025 * (len(resampled) - 1))
    high_index = int(0.975 * (len(resampled) - 1))
    return MetricValue(
        name="pairwise_rank_separation",
        value=round(point, 9),
        interval=ConfidenceInterval(
            low=round(max(0.0, min(resampled[low_index], center - radius)), 9),
            high=round(min(1.0, max(resampled[high_index], center + radius)), 9),
            resamples=UNCERTAINTY_RESAMPLES,
            seed=seed,
        ),
        note=(
            "in-sample descriptive separation only; seeded household bootstrap widened by "
            "a Wilson bound over the thinner outcome class because pairs are not independent; "
            "this is not held-out lift or production evidence"
        ),
    )


def _unavailable_families(
    offered: set[LearningCandidateKind],
    *,
    target_spec: PredictionTargetSpec | None,
    cluster_reason: str,
) -> tuple[MetricValue, ...]:
    reasons: dict[LearningCandidateKind, str] = {
        LearningCandidateKind.heuristic_weights: (
            "rank_baseline is the offered current-source baseline for this training run"
        ),
        LearningCandidateKind.archetype: cluster_reason,
        LearningCandidateKind.scorecard_blend: cluster_reason,
    }
    if target_spec is None:
        hazard_reason = (
            "discrete_time_hazard requires a PredictionTargetSpec declaring a censored horizon "
            "and per-example exposure, censoring, and outcome facts"
        )
    elif target_spec.censoring is not CensoringPolicy.right_censored_at_horizon:
        hazard_reason = "discrete_time_hazard requires right_censored_at_horizon"
    else:
        hazard_reason = (
            "discrete_time_hazard requires per-example exposure duration, censoring indicator, "
            "and horizon outcome facts; TrainingExample does not supply them"
        )
    reasons[LearningCandidateKind.discrete_time_hazard] = hazard_reason
    return tuple(
        MetricValue(name=kind.value, supportable=False, note=reasons[kind])
        for kind in sorted(set(LearningCandidateKind) - offered, key=lambda row: row.value)
    )


def _base_metrics(
    batch: TrainingBatch,
    weights: dict[str, float],
    payload: ModelPayload,
    *,
    seed: str,
    unavailable: tuple[MetricValue, ...],
) -> tuple[MetricValue, ...]:
    research = research_contributed_features(batch)
    return (
        MetricValue(
            name="research_contributed_weight",
            value=round(sum(abs(weights.get(name, 0.0)) for name in research), 6),
        ),
        MetricValue(name="training_sample_size", value=float(len(batch.examples))),
        _separation_metric(payload, batch, seed=seed),
        *unavailable,
    )


def train_candidates(
    batch: TrainingBatch,
    *,
    seed: str,
    now: datetime,
    target_spec: PredictionTargetSpec | None = None,
) -> tuple[LearningCandidateVersion, ...]:
    """Offer fitted families in proportion to observed support, without selecting a winner."""
    regularized_weights, regularized_parameters = fit_regularized_linear(batch)
    rank_weights, rank_parameters = fit_rank_baseline(batch)
    regularized_payload = ModelPayload(
        label=f"regularized-linear-{batch.batch_id[-12:]}",
        weights=regularized_weights,
        parameters=regularized_parameters,
    )
    rank_payload = ModelPayload(
        label=f"rank-baseline-{batch.batch_id[-12:]}",
        weights=rank_weights,
        parameters=rank_parameters,
    )

    search = search_archetypes(batch, seed)
    cluster_kind: LearningCandidateKind | None = None
    if search.considered:
        cluster_kind = (
            LearningCandidateKind.archetype
            if search.best is not None
            else LearningCandidateKind.scorecard_blend
        )
        cluster_reason = (
            "stable clustering was offered, so the unstable scorecard blend was not needed"
            if search.best is not None
            else "no supported k cleared both silhouette and bootstrap stability"
        )
    else:
        cluster_reason = "clustering requires at least three rows per k plus one held-out row"
    offered = {
        LearningCandidateKind.regularized_linear,
        LearningCandidateKind.rank_baseline,
    }
    if cluster_kind is not None:
        offered.add(cluster_kind)
    unavailable = _unavailable_families(
        offered,
        target_spec=target_spec,
        cluster_reason=cluster_reason,
    )

    regularized = build_learning_candidate(
        training_batch_ref=batch.content_checksum,
        kind=LearningCandidateKind.regularized_linear,
        payload=regularized_payload,
        metrics=_base_metrics(
            batch,
            regularized_weights,
            regularized_payload,
            seed=f"{seed}:regularized",
            unavailable=unavailable,
        ),
        created_at=now,
    )
    rank = build_learning_candidate(
        training_batch_ref=batch.content_checksum,
        kind=LearningCandidateKind.rank_baseline,
        payload=rank_payload,
        metrics=_base_metrics(
            batch,
            rank_weights,
            rank_payload,
            seed=f"{seed}:rank",
            unavailable=unavailable,
        ),
        created_at=now,
    )

    candidates = [rank, regularized]
    legacy_weights = fit_weights(batch)
    legacy_metrics = (
        MetricValue(
            name="research_contributed_weight",
            value=round(
                sum(legacy_weights.get(name, 0.0) for name in research_contributed_features(batch)),
                6,
            ),
        ),
        MetricValue(name="training_sample_size", value=float(len(batch.examples))),
        *unavailable,
    )
    if cluster_kind is LearningCandidateKind.archetype and search.best is not None:
        candidates.append(
            build_learning_candidate(
                training_batch_ref=batch.content_checksum,
                kind=LearningCandidateKind.archetype,
                payload=ModelPayload(
                    label=f"archetype-k{search.best.k}-{batch.batch_id[-12:]}",
                    weights=legacy_weights,
                    archetype=CandidateArchetype(
                        k=search.best.k,
                        silhouette=search.best.silhouette,
                        bootstrap_stability=search.best.bootstrap_stability,
                        centroids=search.centroids,
                    ),
                ),
                metrics=legacy_metrics,
                stability=search.best,
                created_at=now,
            )
        )
    elif cluster_kind is LearningCandidateKind.scorecard_blend:
        candidates.append(
            build_learning_candidate(
                training_batch_ref=batch.content_checksum,
                kind=LearningCandidateKind.scorecard_blend,
                payload=ModelPayload(
                    label=f"scorecard-blend-{batch.batch_id[-12:]}",
                    weights=legacy_weights,
                    blend_weight=UNSTABLE_BLEND_WEIGHT,
                ),
                metrics=(
                    *legacy_metrics,
                    MetricValue(
                        name="stable_clusterings",
                        value=0.0,
                        note="no supported k cleared both silhouette and bootstrap stability",
                    ),
                ),
                created_at=now,
            )
        )
    return tuple(candidates)


def example_score(payload: ModelPayload, example: TrainingExample) -> float:
    """Execute a historical scorecard or a fitted payload on the 0–100 scale."""
    lookup: dict[str, float] = {}
    for input_feature in example.features:
        value = float(input_feature.value)
        if not math.isfinite(value):
            raise ValueError(f"feature {input_feature.name!r} must be finite")
        lookup[input_feature.name] = value
    parameters = payload.parameters
    if parameters is not None and parameters.kind is LearningCandidateKind.regularized_linear:
        linear = parameters.intercept
        for parameter in parameters.features:
            observed = lookup.get(parameter.name, parameter.center)
            linear += payload.weights[parameter.name] * (
                (observed - parameter.center) / parameter.scale
            )
        return round(100.0 * _sigmoid(linear), 6)
    if parameters is not None and parameters.kind is LearningCandidateKind.rank_baseline:
        total = 0.0
        observed_weight = 0.0
        for parameter in parameters.features:
            if parameter.name not in lookup:
                continue
            weight = payload.weights[parameter.name]
            rank = _empirical_rank(lookup[parameter.name], parameter.rank_reference_values)
            total += abs(weight) * (rank if weight >= 0.0 else 1.0 - rank)
            observed_weight += abs(weight)
        probability = total / observed_weight if observed_weight else parameters.fallback_score
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise ValueError("rank baseline parameters produced an out-of-range score")
        return round(100.0 * probability, 6)
    if not payload.weights:
        return 0.0
    total = sum(weight * float(lookup.get(name, 0.0)) for name, weight in payload.weights.items())
    return round(100.0 * max(0.0, min(1.0, total)), 6)


__all__ = [
    "MIN_BOOTSTRAP_STABILITY",
    "MIN_SILHOUETTE",
    "MAX_ARCHETYPE_K",
    "POSITIVE_LABELS",
    "UNSTABLE_BLEND_WEIGHT",
    "ClusterSearch",
    "bootstrap_stability",
    "example_score",
    "feature_names",
    "fit_rank_baseline",
    "fit_regularized_linear",
    "fit_weights",
    "kmeans",
    "research_contributed_features",
    "search_archetypes",
    "silhouette",
    "supported_cluster_ks",
    "train_candidates",
]
