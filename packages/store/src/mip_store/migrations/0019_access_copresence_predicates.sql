-- Replace the legacy access-control gate reader with the scoped activation predicates.
--
-- The active matrix contains source_configured plus the four predicate counterparts
-- for W09/W10/W11/W12.  The latest transition and latest observation for each
-- predicate are authoritative; an older active row never reopens a later disabled,
-- suspended, or otherwise stale capability.

CREATE OR REPLACE FUNCTION public.graph_copresence_gates_open() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $func$
    SELECT COALESCE((
        SELECT transition.new_state = 'active'
           AND transition.observed_state = 'active'
           AND transition.capability_fingerprint IS NOT NULL
        FROM public.activation_transition AS transition
        WHERE transition.capability_kind = 'access_rfid'
          AND transition.capability_instance IS NULL
        ORDER BY transition.event_seq DESC
        LIMIT 1
    ), FALSE)
    AND NOT EXISTS (
        SELECT 1
        FROM public.activation_required_predicate AS required
        WHERE required.capability_kind = 'access_rfid'
          AND required.declared_mode = 'active'
          AND NOT COALESCE((
              SELECT observation.inspected
                 AND observation.satisfied
                 AND observation.observed_at <= pg_catalog.now()
                 AND (
                     required.predicate_kind <> 'source_use_terms_recorded'
                     OR COALESCE((
                         SELECT terms.recorded_at <= pg_catalog.now()
                            AND terms.commercial_basis <> 'unknown'
                            AND pg_catalog.cardinality(terms.permitted_uses) > 0
                            AND NOT EXISTS (
                                SELECT 1
                                FROM pg_catalog.unnest(terms.permitted_uses) AS permitted(use)
                                CROSS JOIN pg_catalog.unnest(terms.prohibited_uses) AS prohibited(use)
                                WHERE public.research_anchor_casefold_v1(
                                          public.research_anchor_strip_v1(permitted.use)
                                      ) = public.research_anchor_casefold_v1(
                                          public.research_anchor_strip_v1(prohibited.use)
                                      )
                            )
                            AND observation.subject = terms.terms_ref
                            AND observation.observed_at = terms.recorded_at
                         FROM public.activation_source_use_terms AS terms
                         WHERE terms.capability_kind = required.capability_kind
                           AND terms.capability_instance IS NULL
                         ORDER BY terms.event_seq DESC
                         LIMIT 1
                     ), FALSE)
                 )
              FROM public.activation_requirement_observation AS observation
              WHERE observation.capability_kind = required.capability_kind
                AND observation.capability_instance IS NULL
                AND observation.predicate_kind = required.predicate_kind
              ORDER BY observation.event_seq DESC
              LIMIT 1
          ), FALSE)
    );
$func$;
