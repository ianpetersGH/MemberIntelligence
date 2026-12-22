"""Query-URL provenance for negative evidence — and the credential rail on it.

An ABSENT resolution's source is **the query that was checked**, and its date is the day
the check ran (Functional §4 / Phase 2 H6). That makes a connector's request URL a value
this system *persists and renders*, which it was never previously: a URL that only ever
went out over the wire could carry an API key, and a URL that lands in ``fact.source_url``
and then in a dossier line cannot.

So every query URL crosses one function on its way to the store. :func:`sanitize_query_url`
is deliberately paranoid and fail-closed:

* anything that is not an ``http``/``https`` URL with a host comes back ``None`` — and a
  MISS with no citable URL cannot resolve ABSENT at all (``service._apply``), so the
  failure mode is UNKNOWN, never an uncitable negative;
* ``user:password@host`` userinfo is dropped;
* any query parameter whose name contains a secret-ish token is dropped **by name**, not by
  looking at its value. Guessing which *values* are secret is how a key ships; dropping
  ``api_key`` because it is called ``api_key`` cannot fail open. Over-dropping a harmless
  parameter costs a slightly less specific citation, which is the right side to err on;
* the fragment is discarded — OAuth-style flows put tokens there.

The rail lives here, in the enrichment core, rather than in any one connector: the service
sanitizes whatever it is handed, so a connector author who builds a URL with the key in it
still cannot get the key into the database.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

#: Schemes a citation may use. A ``file:``/``data:`` "source" is not a public record.
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})

#: Word-parts that make a query parameter a credential. Matched against the parameter
#: *name*, tokenised on non-alphanumerics, so ``api_key``, ``apiKey``, ``API-KEY`` and
#: ``access_token`` all go, and so does anything else spelled with these words.
SECRET_TOKENS: frozenset[str] = frozenset(
    {
        "key",
        "apikey",
        "token",
        "secret",
        "password",
        "passwd",
        "pwd",
        "signature",
        "sig",
        "auth",
        "credential",
        "credentials",
        "bearer",
        "session",
    }
)

#: Replaces the value of a dropped parameter, so a reader can see that a parameter was
#: removed rather than that the query never had one.
REDACTED = "REDACTED"


def _name_tokens(name: str) -> set[str]:
    token = ""
    tokens: set[str] = set()
    for char in name.lower():
        if char.isalnum():
            token += char
        elif token:
            tokens.add(token)
            token = ""
    if token:
        tokens.add(token)
    # ``apikey`` written as one word tokenises to one token; catch the compounds too.
    for whole in list(tokens):
        for part in SECRET_TOKENS:
            if part in whole and len(part) > 3:
                tokens.add(part)
    return tokens


def is_secret_param(name: str) -> bool:
    """Does this query-parameter *name* mark a credential? Names only, never values."""
    return bool(_name_tokens(name) & SECRET_TOKENS)


def sanitize_query_url(url: str | None) -> str | None:
    """The storable, renderable form of a query URL — or ``None`` if there isn't one.

    ``None`` in, ``None`` out; a non-web URL, ``None`` out. Otherwise: userinfo stripped,
    fragment dropped, and every credential-named query parameter replaced with
    ``REDACTED`` so the shape of the query survives and the secret does not.
    """
    if url is None:
        return None
    candidate = url.strip()
    if not candidate:
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.hostname:
        return None

    host = parts.hostname
    netloc = f"{host}:{parts.port}" if parts.port else host

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    cleaned = [(name, REDACTED if is_secret_param(name) else value) for name, value in pairs]
    query = urlencode(cleaned)

    return urlunsplit((parts.scheme.lower(), netloc, parts.path, query, ""))


__all__ = [
    "ALLOWED_SCHEMES",
    "REDACTED",
    "SECRET_TOKENS",
    "is_secret_param",
    "sanitize_query_url",
]
