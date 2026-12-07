-- Speed up New Nature's exact, tenant-scoped Scripture reference lookup.
-- This index does not change candidate verification, approval, promotion, or
-- publishing authority. The partial predicate keeps unrelated knowledge rows
-- out of the index while matching the repository's exact lookup filters.
CREATE INDEX IF NOT EXISTS idx_knowledge_entries_scripture_lookup
    ON public.knowledge_entries (
        workspace_id,
        brand_id,
        (metadata ->> 'scripture_reference')
    )
    WHERE doc_type = 'bible_passage_text'
      AND metadata ->> 'source_type' = 'bible_passage_text';
