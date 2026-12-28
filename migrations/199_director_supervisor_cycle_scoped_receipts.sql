-- Scope persistent Director observation receipt identity to its supervision cycle.
--
-- Observation IDs are stable source identities and may legitimately recur in a
-- later cycle when the same entity/revision is observed again. The receipt
-- journal is cycle-scoped; a global receipt_id primary key incorrectly rejects
-- that later evidence. Keep receipt IDs unique within a cycle, not globally.
--
-- No existing receipt rows are rewritten or deleted.

ALTER TABLE public.director_supervisor_observation_receipts
    DROP CONSTRAINT IF EXISTS director_supervisor_observation_receipts_pkey;

ALTER TABLE public.director_supervisor_observation_receipts
    DROP CONSTRAINT IF EXISTS director_supervisor_receipts_cycle_id_unique;

ALTER TABLE public.director_supervisor_observation_receipts
    ADD CONSTRAINT director_supervisor_observation_receipts_pkey
    PRIMARY KEY (cycle_id, receipt_id);
