"""The `12` prompts, shipped as **versioned package assets** (Architecture B.8).

Prompt *content* is owned by ``research``, not by ``llm``: ``llm`` owns routing, cost and
structured-output validation and makes no decision about what a research pass says. So the
`12` §2 system prompt and §3 user template live here, verbatim, one directory per prompt
version::

    prompts/
      12-v1/
        system.txt          # `12` §2, byte-for-byte
        user_template.txt   # `12` §3, byte-for-byte
        r1_task.txt         # the R1 triage task block (F3.9) — research's own text

`12` has no R1 section: the document specifies the deep pass. So R1's *task* block is this
component's own asset, shipped in the same versioned directory and appended after the §3
template. The §2 system prompt is unchanged and uncut — the rails are the rails at every
call site, and R1 differs only in the question it asks and how far it may go.

**Versioning scheme.** A prompt version is the `12` document's own version — ``12-v1`` for
`12` v1 — and it is the directory name, the value of
:attr:`~mip_contracts.config.ResearchBounds.prompt_version`, and a component of the run
``cache_key``. Editing a prompt is therefore never an in-place edit: it is a new directory
and a config bump, which legitimately re-researches every household (F3.15 / MVP step 10)
instead of silently mixing two prompts' output under one key.

The assets are frozen text: :func:`render_user_prompt` substitutes exactly the
:class:`~mip_contracts.research.ResearchSeed` fields a template version carries into the
placeholders it carries — eleven from ``12-v2.9``, seven from ``12-v2.8`` (ADR-0029 added
the street address), and six before — and there is no further hole to put anything else in
(F9.10, MVP §3 rail 6).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

from mip_contracts.research import ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

#: The prompt version this build ships and the MVP config pins.
PROMPT_VERSION = "12-v2.9"

#: Every prompt version whose assets are present in the package.
AVAILABLE_PROMPT_VERSIONS: tuple[str, ...] = (
    "12-v1",
    "12-v1.1",
    "12-v1.2",
    "12-v1.3",
    "12-v2",
    "12-v2.1",
    "12-v2.2",
    "12-v2.3",
    "12-v2.4",
    "12-v2.5",
    "12-v2.6",
    "12-v2.7",
    "12-v2.8",
    "12-v2.9",
)

#: Historical `12` §2 rule 9 ("THE NARRATIVE RESTATES; IT NEVER ADDS", from 12-v1.3
#: through 12-v2) enumerates what a
#: narrative sentence may draw on. This is that enumeration, keyed by the field name the
#: gate's :data:`~mip_gates.NARRATIVE_BACKING_FIELDS` uses and valued by the prose spelling
#: the prompt asset actually carries — so the mapping is checkable against both halves at
#: once, which a grep for loose substrings is not.
#:
#: The rule is the **stricter** half on purpose. The gate additionally accepts source URLs
#: and dates, ``ambiguous_candidates``, ``identity_anchors_used`` and R1 source leads;
#: promising the model less than the gate accepts means a run that obeys the rule cannot
#: fail the assertion, while the reverse — a gate that drops a field rule 9 still offers,
#: or a rule reworded to name a field the gate never reads — turns compliance into rejects
#: that look like model misbehaviour. The containment is asserted in ``test_prompts``
#: rather than trusted (issue #167).
NARRATIVE_BACKING_IN_RULE_9: dict[str, str] = {
    "claim": "a claim",
    "anchors": "an anchor",
    "unknowns": "an unknown",
    "contradictions": "a contradiction",
    "sources_checked_but_empty": "a sources_checked_but_empty entry",
}

#: One placeholder per ``ResearchSeed`` field the template version renders. The template's
#: braces are illustrative in the source document (``{e.g., "40s"}``), so substitution is
#: positional over the brace groups rather than ``str.format`` — and the count is asserted,
#: which is what makes an extra field impossible to smuggle in.
_PLACEHOLDER = re.compile(r"\{[^{}]*\}", re.DOTALL)

#: Fields rendered by each retained template family, in positional placeholder order.
#: This table makes every version's outbound boundary reviewable in one place and keeps
#: historical versions byte-replayable when :class:`ResearchSeed` grows.
_HISTORICAL_TEMPLATE_FIELDS = (
    "name",
    "spouse_name",
    "municipality",
    "age_band",
    "occupation_hint",
    "disambiguators",
)
_TEMPLATE_VALUES_BY_VERSION: dict[str, tuple[str, ...]] = {
    **{version: _HISTORICAL_TEMPLATE_FIELDS for version in AVAILABLE_PROMPT_VERSIONS[:-2]},
    "12-v2.8": (
        "name",
        "spouse_name",
        "municipality",
        "street_address",
        "age_band",
        "occupation_hint",
        "disambiguators",
    ),
    "12-v2.9": (
        "name",
        "spouse_name",
        "municipality",
        "street_address",
        "age_band",
        "occupation_hint",
        "disambiguators",
        "birth_date",
        "contact_anchors",
        "aliases",
        "attributed_context",
    ),
}


class PromptVersionNotFound(LookupError):
    """A prompt version with no assets in the package.

    Raised rather than falling back to the newest: a run whose prompt version is not the
    prompt it actually used is a corrupted cache key (F3.15).
    """


@dataclass(frozen=True)
class PromptSet:
    """The assets a research call site needs, plus the version that identifies them."""

    version: str
    system: str
    user_template: str
    #: The R1 triage task block (F3.9). Appended to the rendered §3 template for R1 only.
    r1_task: str = ""

    @property
    def placeholder_count(self) -> int:
        return len(_PLACEHOLDER.findall(self.user_template))


@dataclass(frozen=True)
class RenderedPrompt:
    """One seed's prompt, rendered and ready to hand to ``llm.complete(prompt=…)``.

    ``llm`` renders no prompt content — it owns routing, cost and structured output, and
    this component owns what a research pass says. This type is the handover shape, kept
    structural (``system`` / ``user`` / ``version``) rather than imported, because
    ``research`` depends on ``contracts`` and nothing else (Architecture E.1).
    """

    system: str
    user: str
    version: str


@lru_cache(maxsize=None)
def load_prompts(version: str = PROMPT_VERSION) -> PromptSet:
    """Load a versioned prompt set from the package's own assets."""
    if version not in AVAILABLE_PROMPT_VERSIONS:
        raise PromptVersionNotFound(
            f"no prompt assets for version {version!r}; this build ships "
            f"{list(AVAILABLE_PROMPT_VERSIONS)}. A prompt bump is a new asset directory "
            "plus a config change, never an edit in place."
        )
    root = resources.files(__name__).joinpath(version)
    return PromptSet(
        version=version,
        system=root.joinpath("system.txt").read_text(encoding="utf-8"),
        user_template=root.joinpath("user_template.txt").read_text(encoding="utf-8"),
        r1_task=root.joinpath("r1_task.txt").read_text(encoding="utf-8"),
    )


def seed_values(seed: ResearchSeed, version: str = PROMPT_VERSION) -> tuple[str, ...]:
    """The substitution values for one seed, in the template order of ``version``.

    ``12-v2.9`` adds the verified birth date at its recorded precision, typed contact
    anchors, aliases and short attributed context. ``12-v2.8`` renders seven fields and
    every earlier version renders the historical six. Retained templates therefore never
    acquire values they were not originally sent (F3.15).

    This function is the whole of what a third party ever sees about a household. It reads
    only the explicitly supplied, typed fields on
    :class:`~mip_contracts.research.ResearchSeed`; it performs no fact-store, note-store,
    slot or folio reads (F9.10).
    """

    def birth_date() -> str:
        if seed.birth_date is None or seed.birth_date_precision is None:
            return "unknown"
        if seed.birth_date_precision.value == "year":
            return f"{seed.birth_date.year:04d} (year precision)"
        if seed.birth_date_precision.value == "month":
            return f"{seed.birth_date:%Y-%m} (month precision)"
        return seed.birth_date.isoformat()

    rendered = {
        "name": seed.name,
        "spouse_name": seed.spouse_name or "unknown",
        "municipality": seed.municipality,
        "street_address": seed.street_address or "unknown",
        "age_band": seed.age_band,
        "occupation_hint": seed.occupation_hint or "none",
        "disambiguators": ", ".join(d.value for d in seed.disambiguators) or "none",
        "birth_date": birth_date(),
        "contact_anchors": ", ".join(
            f"{anchor.kind.value}: {anchor.value}" for anchor in seed.contact_anchors
        )
        or "none",
        "aliases": ", ".join(seed.aliases) or "none",
        "attributed_context": "\n".join(
            f"{item.kind.value} ({item.attribution}, "
            f"{item.as_of.isoformat() if item.as_of else 'undated'}): {item.statement}"
            for item in seed.attributed_context
        )
        or "none",
    }
    try:
        fields = _TEMPLATE_VALUES_BY_VERSION[version]
    except KeyError as error:
        raise PromptVersionNotFound(f"no template field order for version {version!r}") from error
    return tuple(rendered[field] for field in fields)


def render_user_prompt(seed: ResearchSeed, version: str = PROMPT_VERSION) -> str:
    """Render the `12` §3 user template for one seed.

    Substitution is positional over the template's brace groups; a template whose hole
    count has drifted from the value count its version renders is a hard error rather than
    a silently half-filled prompt.
    """
    prompts = load_prompts(version)
    values = seed_values(seed, version)
    holes = _PLACEHOLDER.findall(prompts.user_template)
    if len(holes) != len(values):
        raise ValueError(
            f"prompt {version} has {len(holes)} placeholders but the seed carries "
            f"{len(values)} values; the template and the seed fields its version renders "
            "must agree exactly (F9.10 — the seed's field list is the rail)"
        )
    remaining = list(values)
    return _PLACEHOLDER.sub(lambda _: remaining.pop(0), prompts.user_template)


def render_slot_catalogue(inventory: Sequence[SlotSpec] = DEFAULT_SLOT_INVENTORY) -> str:
    """The slots a claim may name, rendered from the inventory rather than written down.

    The inventory is config (Architecture E.10), so the catalogue the model reads has to be
    generated from it — a hand-maintained list in a prompt asset would drift from the slots
    the mapper actually accepts, and the failure mode of that drift is a claim quarantined
    for naming a slot the prompt told it to name.

    Only slots that accept at least one research category appear: a slot waiting on
    first-party data is not something a research pass can establish, and offering it would
    invite exactly the guess rule 8 exists to prevent.
    """
    lines = ['SIGNAL SLOTS — set "slot" to the one whose proposition your claim supports:']
    for spec in inventory:
        if not spec.research_categories:
            continue
        categories = " | ".join(c.value for c in spec.research_categories)
        description = spec.description or spec.slot_name.replace("_", " ")
        lines.append(f"- {spec.slot_name} ({categories}): {description}")
    lines.append(
        'If none of these is what your claim establishes, omit "slot". Never pick the nearest one.'
    )
    return "\n".join(lines)


def render_prompt(
    seed: ResearchSeed,
    version: str = PROMPT_VERSION,
    *,
    inventory: Sequence[SlotSpec] = DEFAULT_SLOT_INVENTORY,
) -> RenderedPrompt:
    """The whole prompt for one seed: `12` §2 system text plus the filled §3 template.

    From 12-v1.1 the task message carries the slot catalogue too, because rule 8 asks the
    producer to name a slot and a rule that names no options is not a rule.
    """
    user = render_user_prompt(seed, version)
    if version != "12-v1":
        user = f"{user}\n\n{render_slot_catalogue(inventory)}"
    return RenderedPrompt(
        system=load_prompts(version).system,
        user=user,
        version=version,
    )


def render_triage_prompt(seed: ResearchSeed, version: str = PROMPT_VERSION) -> RenderedPrompt:
    """The R1 prompt: the same seed, the same rails, a different question (F3.9).

    The §2 system text is sent **unchanged**. Trimming it "because R1 is cheap" is how the
    excluded categories and the identity discipline get lost on the pass that runs on
    everything — R1 is the widest surface in the system, not the smallest.
    """
    prompts = load_prompts(version)
    return RenderedPrompt(
        system=prompts.system,
        user=f"{render_user_prompt(seed, version)}\n\n{prompts.r1_task}",
        version=version,
    )


__all__ = [
    "AVAILABLE_PROMPT_VERSIONS",
    "NARRATIVE_BACKING_IN_RULE_9",
    "PROMPT_VERSION",
    "render_slot_catalogue",
    "PromptSet",
    "PromptVersionNotFound",
    "RenderedPrompt",
    "load_prompts",
    "render_prompt",
    "render_triage_prompt",
    "render_user_prompt",
    "seed_values",
]
