"""Text scanners and lexicons the assertion library is built on.

Kept separate from :mod:`mip_gates.assertions` because these are the parts that get
*tuned* — a lexicon edit is a reviewer-loop outcome (F8.6), not a rule change. The rules
themselves live next door and do not move.

Three ownership notes:

* Domain-based source rejection is retired per #465. The locked-empty compatibility field
  remains in :class:`~mip_contracts.config.ComplianceConfig`, while this module contains no
  hostname or domain scanner.
* The **contact-detail shapes** are deliberately NOT here either, for the same reason and
  since issue #190 for a demonstrated one. F9.6 is enforced at three points that cannot
  import each other — this gate, ``research``'s mapper, ``assembler``'s grounding walk —
  and when each kept its own copy of the shape they drifted, so #202's fixes landed on one
  and left the other two weaker. The shape now lives once, in
  :mod:`mip_contracts.privacy`; this module keeps the enforcement.
* ADR-0026 removed the excluded-category scanner and its lexicon. Contact detection stays
  because the assembler reuses it for the render-time redaction transform.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable, Iterator

from mip_contracts.privacy import strip_urls

# --------------------------------------------------------------------------------------
# Markup
# --------------------------------------------------------------------------------------

#: An SGML-ish tag: ``<cite index="2-2,2-3">`` and its closer. Only the *tag* matches —
#: whatever the tag wraps is prose and stays.
_MARKUP_TAG_RE = re.compile(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?/?>")


def strip_markup(text: str) -> str:
    """Drop SGML-ish tags, keeping every character they wrap.

    A provider that answers with inline citation markup —
    ``<cite index="2-2,2-3">founder of Bluegate</cite>`` — puts source *indices* into a
    prose field. Those digits are addressing metadata, not assertions about a person, and
    reading them as numbers made an early example run assert ``212`` and ``517``: a
    rejection nobody could act on, for a claim the run never made (issue #156).

    Only tag syntax is removed, never text, so nothing can be hidden from a scanner by
    wrapping it: ``<b>Silverman Locke</b>`` still asserts Silverman Locke. Prompt `12` rule 9
    forbids the markup in the first place; this is the layer that keeps a model ignoring
    it from producing an unattributable reason.
    """
    return _MARKUP_TAG_RE.sub(" ", text)


# --------------------------------------------------------------------------------------
# Recommended sales actions (F7.5) — "the system grades; the salesperson chooses the move"
# --------------------------------------------------------------------------------------

RECOMMENDED_ACTION_TERMS: tuple[str, ...] = (
    "recommend",
    "recommended action",
    "we suggest",
    "you should",
    "next step",
    "next steps",
    "reach out",
    "follow up with",
    "call them",
    "send them",
    "invite them",
    "pitch them",
    "close them",
    "book a tour with",
    "action item",
)

_ACTION_RES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (term, re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE))
    for term in RECOMMENDED_ACTION_TERMS
)


def find_recommended_action(text: str) -> str | None:
    if not text:
        return None
    for _term, pattern in _ACTION_RES:
        match = pattern.search(text)
        if match:
            return match.group(0)
    return None


# --------------------------------------------------------------------------------------
# Significant tokens — the grounding heuristic
# --------------------------------------------------------------------------------------

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_WORD_RE = re.compile(r"[A-Za-z][\w'’\-]*")
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

#: English possessive endings, straight and curly: ``Quillwork's``, ``Meridonics'``.
_POSSESSIVE_RE = re.compile(r"(?:['’]s|['’])$", re.IGNORECASE)

#: A decade expression: a four-digit decade (``2010s``, ``1990s``, ``1800s``) or the
#: apostrophised two-digit form (``'90s``, ``'00s``). The modifiers English habitually puts
#: in front of one — ``mid-2010s``, ``early 2000s``, ``late '90s`` — are separate words and
#: need no rule of their own; this matches the decade itself wherever it sits, including
#: inside a hyphenated compound.
_DECADE_RE = re.compile(r"(?<![\d'’])(?:\d{3}0|['’]\d0)s(?!\w)")


def strip_decades(text: str) -> str:
    """Blank out decade expressions before the *number* scan in :func:`significant_tokens`.

    "He joined the adviser in the mid-2010s" asserts nothing about the year 2010. A decade
    word is an era pointer, reached for precisely when the writer does not know, or will
    not commit to, the year — and an example run that shows this (``run-5f970aca13c6``,
    issue #166) said so in the same breath: the sentence goes on to record that the sources
    disagree about which year it actually was. Scanning ``2010`` out of ``mid-2010s`` and
    demanding a claim that says 2010 asks the narrative to source an assertion it
    deliberately did not make, and rejected an otherwise fully backed run whole over that
    one token. Same false-positive family as PR #13's bare initial, PR #28's possessive and
    PR #164's hyphenated compound: the gate misreading its own input.

    **This is about the form, not about years** (issue #156). A bare year is untouched — "a
    1987 birth year" and "in 2010 he founded the firm" must still be backed, and still
    reject when they are not. Three neighbouring shapes are deliberately left out, because
    each is a figure about a person often enough that the strict reading is the right one:

    * ``1990's`` — apostrophe-plural, spelled identically to the possessive of the year
      1990. Ambiguous, so it keeps the strict reading.
    * ``90s`` and ``20s`` without the apostrophe — indistinguishable from an age range ("in
      his 20s") or a bare count.
    * anything not ending in a zero (``2015s``) — a decade begins on a multiple of ten, and
      requiring that zero is what stops an arbitrary digit run with an ``s`` on it from
      being waved through.

    Nothing is created here: no token is added, no corpus entry is admitted, and only the
    number scan sees the stripped text. The word scan is untouched, so a name cannot hide
    inside a decade expression — ``mid-2010s`` still yields ``mid`` to the capitalisation
    test exactly as it did before.
    """
    return _DECADE_RE.sub(" ", text)


def strip_possessive(word: str) -> str:
    """``Quillwork's`` → ``Quillwork``; ``Meridonics'`` → ``Meridonics``.

    A possessive is a grammatical inflection of a name, not a different name — the same
    move as PR #13's bare-initial rail. Keeping the suffix meant a narrative that wrote
    "Quillwork's board" carried the token ``quillwork's``, which no claim saying "Quillwork
    Inc." could ever match, and a pure paraphrase tripped ``narrative_assertion_unbacked``.

    A one-character result is left alone: ``'s`` on its own is not a name.
    """
    stripped = _POSSESSIVE_RE.sub("", word)
    return stripped or word


def hyphen_parts(word: str) -> list[str]:
    """``Alderbrook-area`` → ``["Alderbrook", "area"]``; a word with no hyphen → ``[word]``.

    A hyphenated compound is two words joined by grammar, and the join is the narrative's
    to make: "SEC-reported age", "Alderbrook-based foundation", "New York-based firm". Held
    together, the compound is a token no claim can ever match — a claim says "SEC" and it
    says "reported", never ``sec-reported`` — so several test runs that failed
    ``narrative_assertion_unbacked`` failed on a compound whose parts the claims carried
    in full (issue #156).

    Splitting is not a loosening, because each part then faces the *same* test it would
    have faced standing alone: a capitalised part still has to be backed, and a lowercase
    part ("area", "based", "reported") carries no entity weight in either form. What the
    split removes is the accident that a lowercase tail dragged a backed proper noun into
    a rejection with it.
    """
    return word.split("-") if "-" in word else [word]


#: Capitalised words that carry no entity weight even mid-sentence.
_CAPITALISED_STOPWORDS = frozenset(
    {
        "A",
        "An",
        "And",
        "But",
        "For",
        "However",
        "I",
        "If",
        "In",
        "It",
        "No",
        "Nor",
        "Not",
        "Of",
        "On",
        "Or",
        "The",
        "There",
        "This",
        "Those",
        "To",
        "We",
        "What",
        "When",
        "While",
    }
)


def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(text.strip()) if part.strip()]


def significant_tokens(text: str) -> set[str]:
    """Entity-ish and numeric tokens: the things a sentence *asserts*.

    Proper nouns and numbers are what a narrative can invent; ordinary prose is not. A
    sentence whose proper nouns and numbers all appear in the claim array is backed by it;
    one carrying a name or a figure that appears nowhere is asserting something the claims
    do not support (F8.2a, `12` §4).

    Sentence-initial capitalisation is not evidence of a proper noun, so the first word of
    each sentence is skipped.

    A bare single-letter token — a name initial like the "W." in "Philip W. Thornbury" — is
    not a claim-bearing assertion either. It carries no entity weight on its own (it cannot
    be looked up or contradicted the way a name or number can), so treating it as something
    that needs independent claim backing produces a false reject on an otherwise
    claim-backed sentence. Multi-character proper nouns and numbers are unaffected.

    Possessives are stripped for the same reason (see :func:`strip_possessive`): "Quillwork's"
    and "Quillwork" are one name, and a narrative is allowed to inflect the nouns it is
    paraphrasing. Hyphenated compounds are split for the same reason again (see
    :func:`hyphen_parts`), each part judged by this function's own capitalisation test.

    Markup is stripped before any of this (see :func:`strip_markup`) so that a citation
    tag's indices are not read as figures the sentence asserts. The text the tag wraps is
    scanned exactly as if the tag had never been there.

    Decade expressions are removed from the number scan alone (see :func:`strip_decades`):
    "the mid-2010s" is an era, not the year 2010. Every other number, a bare year included,
    is scanned exactly as before.
    """
    cleaned = strip_markup(strip_urls(text))
    tokens: set[str] = set()
    for sentence in split_sentences(cleaned):
        words = list(_WORD_RE.finditer(sentence))
        for position, match in enumerate(words):
            word = strip_possessive(match.group(0))
            if position == 0 or word in _CAPITALISED_STOPWORDS:
                continue
            for part in hyphen_parts(word):
                if not part or part in _CAPITALISED_STOPWORDS:
                    continue
                if len(part) == 1 and part.isalpha():
                    continue
                if part[0].isupper():
                    tokens.add(part.lower())
    for number in _NUMBER_RE.finditer(strip_decades(cleaned)):
        tokens.add(number.group(0).replace(",", "").rstrip("."))
    return tokens


def corpus_tokens(parts: Iterable[str]) -> set[str]:
    """The token set a narrative may draw on: every claim, source date, URL and admitted
    gap in the run. Deliberately generous — the check exists to catch invention, not to
    police paraphrase.

    Hyphenated corpus words contribute their parts as well as the whole compound, the
    mirror of :func:`significant_tokens`: a claim writing "New York-based firm" has said
    "York", and a narrative writing "New York City" should not be told otherwise.
    """
    tokens: set[str] = set()
    for part in parts:
        if not part:
            continue
        for word in _WORD_RE.finditer(part):
            whole = strip_possessive(word.group(0))
            tokens.add(whole.lower())
            tokens.update(piece.lower() for piece in hyphen_parts(whole) if piece)
        # A decade says only "during this era". It must not back a narrative's bare year
        # at the decade boundary (issue #179); an independently stated year remains.
        for number in _NUMBER_RE.finditer(strip_decades(part)):
            tokens.add(number.group(0).replace(",", "").rstrip("."))
    return tokens


def normalised_words(text: str) -> str:
    """Casefold words while collapsing punctuation, whitespace, and possessives."""
    words: list[str] = []
    for match in _WORD_RE.finditer(text):
        stripped = strip_possessive(match.group(0))
        words.extend(part.casefold() for part in re.findall(r"[A-Za-z0-9]+", stripped))
    return " ".join(words)


def natural_date_tokens(iso_date: str) -> set[str]:
    """Return prose-form tokens for a ``YYYY-MM-DD`` source date.

    ``corpus_tokens`` retains the ISO digits themselves. This supplies the full and
    abbreviated month names plus the unpadded day that a narrative uses when it spells
    the same source date out.
    """
    try:
        _year, month, day = iso_date.split("-")
        month_num = int(month)
        day_num = int(day)
        if not 1 <= month_num <= 12 or not 1 <= day_num <= 31:
            return set()
    except ValueError:
        return set()
    return {
        calendar.month_name[month_num].lower(),
        calendar.month_abbr[month_num].lower(),
        str(day_num),
    }


# --------------------------------------------------------------------------------------
# Acronyms — an acronym is backed by its expansion
# --------------------------------------------------------------------------------------

#: Words a well-formed acronym steps over rather than spells: "business development
#: company" → BDC, "Bureau of Labor Statistics" → BLS, "Securities and Exchange
#: Commission" → SEC. They may sit *inside* a matched expansion but never contribute a
#: letter to it.
ACRONYM_FORMATION_STOPWORDS = frozenset({"of", "and", "for", "the", "in"})

#: The longest acronym we will try to back. Six letters is past every real one we have
#: seen in claim text and keeps the generated set small.
_MAX_ACRONYM_LEN = 6

#: The shortest corpus word allowed to contribute a letter to an expansion. Function
#: words ("is", "at", "by", "as") are not what acronyms are built from, and letting them
#: contribute is the cheapest way to manufacture coincidental matches.
_MIN_EXPANSION_WORD_LEN = 3

#: What a narrative token has to look like before we will even ask whether an expansion
#: backs it. Tokens arrive lowercased, so case is no longer evidence: length and being
#: purely alphabetic is all that is left. One letter is already handled (a name initial
#: is skipped outright); seven-plus-letter tokens are words, not acronyms.
_ACRONYM_CANDIDATE_RE = re.compile(rf"^[a-z]{{2,{_MAX_ACRONYM_LEN}}}$")


def expansion_acronyms(parts: Iterable[str]) -> set[str]:
    """Every acronym the corpus spells out in full, as lowercase letter strings.

    An acronym and its expansion are the same assertion written two ways — paraphrase,
    not invention — so a narrative saying "BDC" over a claim saying "business development
    company" is backed. This is the same false-positive class as PR #13's bare initial and
    PR #28's possessive: the check exists to catch a name or figure the claims never
    contained, not to insist the narrative reuse the claim's exact wording.

    The match is deliberately tight in one dimension and deliberately loose in another:

    * **Contiguous.** The expansion must be a run of adjacent words inside a *single*
      corpus part. Initials gathered from words scattered across a claim — or across two
      different claims — back nothing. Only :data:`ACRONYM_FORMATION_STOPWORDS` may be
      skipped inside a run, and they contribute no letter.
    * **Content words only.** Every letter-contributing word must be at least
      :data:`_MIN_EXPANSION_WORD_LEN` characters. This is the sanity rail: without it,
      "he is at a big deal company" spells half the alphabet and the rule degrades into
      "any short token is fine".

    What remains is coincidence between an unbacked token and three-ish adjacent content
    words — "bought developed condos" spelling ``bdc``. That residual is accepted, and it
    is accepted for a specific reason: the corpus is the run's own reviewer-approved claim
    text, not attacker-controlled input. The failure mode of over-tightening (rejecting
    real, fully backed runs, which is what an early example run did) is the one that
    actually costs us; the adversarial reviewer (F8.2) is the layer that catches an
    assertion made out of otherwise-innocuous words.
    """
    acronyms: set[str] = set()
    for part in parts:
        if not part:
            continue
        words = [strip_possessive(match.group(0)).lower() for match in _WORD_RE.finditer(part)]
        for start in range(len(words)):
            if words[start] in ACRONYM_FORMATION_STOPWORDS:
                continue  # a run never *starts* on a skipped word
            letters: list[str] = []
            for word in words[start:]:
                if word in ACRONYM_FORMATION_STOPWORDS:
                    continue
                if len(word) < _MIN_EXPANSION_WORD_LEN or not word[0].isalpha():
                    break
                letters.append(word[0])
                if len(letters) >= 2:
                    acronyms.add("".join(letters))
                if len(letters) == _MAX_ACRONYM_LEN:
                    break
    return acronyms


#: The shortest token we will try to inflect. Below this, adding or dropping a trailing
#: "s" turns one short name into another ("Le"/"Les") rather than into its own plural.
_MIN_INFLECTABLE_LEN = 4


def _number_forms(token: str) -> set[str]:
    """The other number of ``token``, singular and plural, or nothing.

    Purely alphabetic tokens only: a year or a dollar figure is not a noun and "1987" must
    never be backed by "1987s".
    """
    if len(token) < _MIN_INFLECTABLE_LEN or not token.isalpha():
        return set()
    forms = {token + "s", token + "es"}
    if token.endswith("es"):
        forms.add(token[:-2])
    if token.endswith("s"):
        forms.add(token[:-1])
    return forms


def _number_agreement_backed(token: str, corpus: set[str]) -> bool:
    """Is ``token`` the singular or plural of something the corpus already carries?

    "Harold Crane Fellows" in a claim and "a Harold Crane Fellow" in the narrative are one
    membership written two ways. Number is a grammatical inflection of a noun, exactly as
    the possessive is (:func:`strip_possessive`, PR #28) — and the narrative is written to
    summarise, which is the operation that turns a list into a singular. Three of the live
    ``narrative_assertion_unbacked`` rejections were nothing but this (issue #156).
    """
    return any(form in corpus for form in _number_forms(token))


#: The one derivational suffix admitted, as ``base`` ↔ ``base + suffix``. See
#: :func:`_derivational_forms` for what was refused and why.
DERIVATIONAL_SUFFIXES: tuple[str, ...] = ("ship",)

#: The shortest base a suffix may be added to or stripped back to. Below five letters the
#: remainder stops being the noun the derived word was built from and starts being a
#: different word that merely ends the same way: ``Township``/``town``, ``Airship``/``air``,
#: ``Hardship``/``hard``. Every office noun this rule exists for clears it — fellow, member,
#: partner, trustee, scholar, sponsor, leader, owner, director.
_MIN_DERIVATION_STEM_LEN = 5


def _derivational_forms(token: str) -> set[str]:
    """``fellowship`` → ``{fellow}``; ``fellow`` → ``{fellowship}``; else nothing.

    **What is admitted: ``-ship``, in both directions.** ``-ship`` attaches to a noun and
    names the office, status or programme *of* that noun's holder — "Harold Crane Fellows"
    and "the Harold Crane Fellowship" are one named thing in the two grammatical shapes
    English wants in the two sentence positions. The proper noun doing the identifying is
    the same on both sides; only the head noun's shape moves. The example run that shows
    this (``run-8f03d2a5115e``, issue #175) was rejected whole on that one
    token, with every other name, number, organisation and date in the narrative backed.

    **What was refused, and why.** Each of these is a derivation too, and each is left
    rejecting because it names a *different* thing rather than the same thing differently:

    * ``-ion``/``-ation``, ``-ment``, ``-ance``/``-ence`` — deverbal. They name an act or
      its product, not the actor: a ``Foundation`` is not "found", an ``Investment`` is not
      "invest". Admitting them would let "the Acme Foundation" stand on a claim that only
      contained the verb, which is the invention this assertion exists to catch.
    * ``-man``/``-men`` — a real derivation (``Chair``/``Chairman``) sitting on top of a
      catastrophic collision: it would back ``Silverman`` against a claim saying "silver", and
      an uncited Silverman Locke is the canonical genuine reject in this corpus (issue #156).
    * ``-hood``, ``-dom``, ``-ate``, ``-cy`` — referent shifts. A ``Neighborhood`` is a
      place and a neighbour is a person; a ``Directorate`` is a body and a director is a
      person; an ``Agency`` is a firm and an agent is a person.
    * ``-al``/``-ial``, ``-ic``, ``-ian``, ``-er``/``-or``, ``-ist``/``-ism`` — adjectival
      and agentive forms, where the derived word is routinely a *brand* built on a common
      noun: Continental is not the continent, Capital One is not capital, a New Yorker is
      not New York. These are exactly the entities a narrative can invent.

    No general stemmer is used and none should be: a stemmer decides morphology by shape,
    and every refusal above is a decision about reference that shape cannot see.

    Digits never derive (:data:`_MIN_INFLECTABLE_LEN`'s rule, kept here): the token must be
    purely alphabetic, so PR #164's exclusion of years from agreement is not reached around.
    """
    forms: set[str] = set()
    if not token.isalpha():
        return forms
    for suffix in DERIVATIONAL_SUFFIXES:
        if token.endswith(suffix):
            stem = token[: -len(suffix)]
            if len(stem) >= _MIN_DERIVATION_STEM_LEN:
                forms.add(stem)
        elif len(token) >= _MIN_DERIVATION_STEM_LEN:
            forms.add(token + suffix)
    return forms


def _derivation_backed(token: str, corpus: set[str]) -> bool:
    """Is ``token`` a :data:`DERIVATIONAL_SUFFIXES` form of something the corpus carries?

    Composed with number agreement on both ends, because the live case needs it: the claim
    says "Harold Crane **Fellows**" and the narrative says "Harold Crane **Fellowship**", so
    the path from one to the other is derivation *and* inflection — ``fellowship`` →
    ``fellow`` → ``fellows``. Either step alone leaves the run rejected.

    Backing only. Nothing is added to the corpus, no other assertion sees this, and a name
    or figure the claims never carried in any shape is still reported.
    """
    for base in {token} | _number_forms(token):
        for derived in _derivational_forms(base):
            if derived in corpus or _number_agreement_backed(derived, corpus):
                return True
    return False


def unsupported_tokens(
    sentence: str, corpus: set[str], *, acronyms: frozenset[str] | set[str] = frozenset()
) -> Iterator[str]:
    """Narrative tokens with no backing in ``corpus``.

    ``acronyms`` is the optional acronym index from :func:`expansion_acronyms`. It widens
    *backing only*: an acronym-shaped token whose expansion the corpus spells out is not
    reported. It creates no entity, and it is passed by exactly one caller — the narrative
    assertion — so no other rule sees a corpus it did not build itself.

    Singular/plural agreement widens backing the same way and under the same limit: it
    matches an existing corpus entry more loosely, and it manufactures no entity. So does
    the one admitted derivational suffix (:func:`_derivational_forms`), which composes with
    agreement so that "Fellowship" reaches a claim saying "Fellows". A name or figure the
    claims never contained is still reported, which is the whole rule.
    """
    for token in sorted(significant_tokens(sentence)):
        if token in corpus:
            continue
        if acronyms and token in acronyms and _ACRONYM_CANDIDATE_RE.match(token):
            continue
        if _number_agreement_backed(token, corpus):
            continue
        if _derivation_backed(token, corpus):
            continue
        yield token


__all__ = [
    "ACRONYM_FORMATION_STOPWORDS",
    "DERIVATIONAL_SUFFIXES",
    "RECOMMENDED_ACTION_TERMS",
    "corpus_tokens",
    "expansion_acronyms",
    "find_recommended_action",
    "hyphen_parts",
    "normalised_words",
    "significant_tokens",
    "split_sentences",
    "strip_decades",
    "strip_markup",
    "strip_possessive",
    "strip_urls",
    "unsupported_tokens",
]
