INSERT INTO public.activation_gate_evidence
    (evidence_id, event_seq, capability_kind, capability_instance, gate_kind,
     satisfied, decision_ref, evidence_ref, actor, request_fingerprint)
VALUES
    ('legacy-access-source-contract', 0, 'access_rfid', NULL, 'source_contract', TRUE,
     'decision:legacy', 'evidence:legacy-source-contract', 'migration-fixture',
     '1111111111111111111111111111111111111111111111111111111111111111'),
    ('legacy-access-identity-map', 0, 'access_rfid', NULL, 'identity_map', TRUE,
     'decision:legacy', 'evidence:legacy-identity-map', 'migration-fixture',
     '2222222222222222222222222222222222222222222222222222222222222222'),
    ('legacy-access-retention', 0, 'access_rfid', NULL, 'data_granularity_retention', TRUE,
     'decision:legacy', 'evidence:legacy-retention', 'migration-fixture',
     '3333333333333333333333333333333333333333333333333333333333333333'),
    ('legacy-access-privacy', 0, 'access_rfid', NULL, 'privacy_basis', TRUE,
     'decision:legacy', 'evidence:legacy-privacy', 'migration-fixture',
     '4444444444444444444444444444444444444444444444444444444444444444'),
    ('legacy-vendor-commercial', 0, 'paid_vendor', 'legacy-vendor',
     'commercial_classification', TRUE, 'decision:legacy',
     'evidence:legacy-commercial', 'migration-fixture',
     '5555555555555555555555555555555555555555555555555555555555555555'),
    ('legacy-patron_crm-contract-old', 0, 'patron_crm', NULL, 'source_contract', TRUE,
     'decision:legacy', 'evidence:legacy-patron_crm-old', 'migration-fixture',
     '8888888888888888888888888888888888888888888888888888888888888888'),
    ('legacy-patron_crm-contract-revoked', 0, 'patron_crm', NULL, 'source_contract', FALSE,
     'decision:legacy', 'evidence:legacy-patron_crm-revoked', 'migration-fixture',
     '9999999999999999999999999999999999999999999999999999999999999999');

INSERT INTO public.activation_transition
    (transition_id, event_seq, capability_kind, capability_instance, prior_state,
     new_state, actor, evidence_ref, config_checksum, request_fingerprint)
VALUES
    ('legacy-access-active', 0, 'access_rfid', NULL, 'disabled', 'active',
     'migration-fixture', 'transition:legacy-access',
     'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
     '6666666666666666666666666666666666666666666666666666666666666666'),
    ('legacy-vendor-shadow', 0, 'paid_vendor', 'legacy-vendor', 'disabled', 'shadow',
     'migration-fixture', 'transition:legacy-vendor',
     'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
     '7777777777777777777777777777777777777777777777777777777777777777');
