"""Observable #616 S8 rows plus expected aggregate unavailable-history counts."""

POPULATION_ROWS = (
    ("contact-recovered", "contact_claim", "recovered"),
    ("contact-unchanged", "contact_claim", "unchanged"),
    ("contact-unsupported", "contact_claim", "unsupported"),
    ("ambiguous-recovered", "ambiguous_claim", "recovered"),
    ("ambiguous-unchanged", "ambiguous_claim", "unchanged"),
    ("ambiguous-unsupported", "ambiguous_claim", "unsupported"),
    ("relative-recovered", "relative_attribution", "recovered"),
    ("relative-unchanged", "relative_attribution", "unchanged"),
)

EXPECTED_TOTALS = {
    "recovered": 4,  # three claim populations plus one matching raw hit
    "unchanged": 4,  # three claim populations plus one nonmatching raw hit
    "unsupported": 2,
    "irrecoverable": 2,  # the real two-row raw-history aggregate; deleted claims are unavailable
}
