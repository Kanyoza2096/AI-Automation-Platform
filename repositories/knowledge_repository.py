from typing import List, Optional, Iterable
from types import SimpleNamespace
import logging
import re
from repositories.base import Repository
from models.knowledge_entry import KnowledgeEntry

logger = logging.getLogger("kanyoza.repositories.knowledge")

# Keep each PostgREST page comfortably below the server default row cap.
_KNOWLEDGE_ENTRIES_PAGE_SIZE = 500

class KnowledgeRepository(Repository[KnowledgeEntry]):
    """Supabase + In-Memory fallback repository for KnowledgeEntries."""

    def __init__(self, supabase_client=None):
        self.supabase = supabase_client
        self._in_memory = {}

    def find_by_id(self, record_id: str) -> Optional[KnowledgeEntry]:
        if not self.supabase:
            return self._in_memory.get(record_id)
        try:
            res = self.supabase.table('knowledge_entries').select('*').eq('id', record_id).execute()
            if res.data:
                return KnowledgeEntry(**res.data[0])
            return None
        except Exception as e:
            logger.error("Failed to find knowledge entry %s: %s", record_id, e)
            raise RuntimeError(
                f"Knowledge entry {record_id} could not be loaded"
            ) from e

    def save(self, entity: KnowledgeEntry) -> KnowledgeEntry:
        if not self.supabase:
            self._in_memory[entity.id] = entity
            return entity
        try:
            data = entity.model_dump(mode='json')
            res = self.supabase.table('knowledge_entries').upsert(data).execute()
            if res.data:
                return KnowledgeEntry(**res.data[0])
            # Do not claim durable success unless the database confirms the
            # upsert. A no-representation response is ambiguous for ingestion.
            raise RuntimeError(
                f"Knowledge entry {entity.id} was not confirmed by Supabase"
            )
        except Exception as e:
            # A production ingestion must not report success when Supabase
            # persistence failed. In-memory fallback would disappear across
            # requests/restarts and create a false-positive indexed record.
            logger.error("Failed to save knowledge entry %s: %s", entity.id, e)
            raise RuntimeError(
                f"Knowledge entry {entity.id} could not be persisted"
            ) from e

    def delete(self, record_id: str) -> bool:
        if not self.supabase:
            if record_id in self._in_memory:
                del self._in_memory[record_id]
                return True
            return False
        try:
            self.supabase.table('knowledge_entries').delete().eq('id', record_id).execute()
            return True
        except Exception as e:
            logger.error("Failed to delete knowledge entry %s: %s", record_id, e)
            raise RuntimeError(
                f"Knowledge entry {record_id} could not be deleted"
            ) from e

    def find_by_brand(self, brand_id: str, workspace_id: str) -> List[KnowledgeEntry]:
        """Load knowledge entries for one brand inside one workspace only."""
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required for knowledge retrieval")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required for scoped knowledge retrieval")

        if not self.supabase:
            return [
                entry for entry in self._in_memory.values()
                if entry.brand_id == brand_id and entry.workspace_id == workspace_id
            ]
        try:
            # PostgREST applies a default row cap even when the caller asks
            # for select("*"). Fetch every page with a stable keyset cursor so
            # older knowledge records cannot disappear behind the first 1,000.
            rows = []
            last_id = None
            while True:
                query = (
                    self.supabase.table("knowledge_entries")
                    .select("*")
                    .eq("brand_id", brand_id)
                    .eq("workspace_id", workspace_id)
                )
                if last_id is not None:
                    query = query.gt("id", last_id)
                result = (
                    query.order("id", desc=False)
                    .limit(_KNOWLEDGE_ENTRIES_PAGE_SIZE)
                    .execute()
                )
                page = result.data or []
                if not page:
                    break
                rows.extend(page)
                next_id = str(page[-1].get("id") or "").strip()
                if not next_id or (last_id is not None and next_id <= last_id):
                    raise RuntimeError(
                        "Knowledge pagination did not advance; refusing a partial index"
                    )
                last_id = next_id
                if len(page) < _KNOWLEDGE_ENTRIES_PAGE_SIZE:
                    break
            return [KnowledgeEntry(**row) for row in rows]
        except Exception as e:
            logger.error(
                "Failed to find knowledge entries for brand %s in workspace %s: %s",
                brand_id, workspace_id, e,
            )
            raise RuntimeError(
                f"Knowledge entries for brand {brand_id} in workspace {workspace_id} could not be loaded"
            ) from e


    def find_topic_candidates_by_brand(
        self, brand_id: str, workspace_id: str, *,
        allowed_themes: Optional[Iterable[str]] = None,
        doc_type: Optional[str] = None,
    ) -> List[SimpleNamespace]:
        """Load topic metadata only, never full content or embedding payloads."""
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required for topic retrieval")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required for scoped topic retrieval")
        themes = sorted({str(x).strip() for x in (allowed_themes or ()) if str(x).strip()})
        if not self.supabase:
            entries = [
                e for e in self._in_memory.values()
                if e.brand_id == brand_id and e.workspace_id == workspace_id
                and (not doc_type or e.doc_type == doc_type)
                and (not themes or str((e.metadata or {}).get("theme") or "") in themes)
                and (e.metadata or {}).get("retrieval_excluded") is not True
            ]
            return [SimpleNamespace(
                id=e.id, brand_id=e.brand_id, workspace_id=e.workspace_id,
                doc_type=e.doc_type, title=e.title, metadata=e.metadata or {}, content="",
            ) for e in entries]
        try:
            rows, last_id = [], None
            while True:
                query = (
                    self.supabase.table("knowledge_entries")
                    .select("id,brand_id,workspace_id,doc_type,metadata")
                    .eq("brand_id", brand_id).eq("workspace_id", workspace_id)
                )
                if doc_type:
                    query = query.eq("doc_type", doc_type)
                if themes:
                    query = query.in_("metadata->>theme", themes)
                if last_id is not None:
                    query = query.gt("id", last_id)
                page = query.order("id", desc=False).limit(_KNOWLEDGE_ENTRIES_PAGE_SIZE).execute().data or []
                if not page:
                    break
                rows.extend(page)
                next_id = str(page[-1].get("id") or "").strip()
                if not next_id or (last_id is not None and next_id <= last_id):
                    raise RuntimeError("Knowledge topic pagination did not advance")
                last_id = next_id
                if len(page) < _KNOWLEDGE_ENTRIES_PAGE_SIZE:
                    break
            return [SimpleNamespace(
                id=str(row.get("id") or ""), brand_id=str(row.get("brand_id") or ""),
                workspace_id=str(row.get("workspace_id") or ""),
                doc_type=str(row.get("doc_type") or "text"),
                title=str((row.get("metadata") or {}).get("title") or "").strip(),
                metadata=row.get("metadata") if isinstance(row.get("metadata"), dict) else {},
                content="",
            ) for row in rows if (row.get("metadata") or {}).get("retrieval_excluded") is not True]
        except Exception as exc:
            logger.error("Failed to load scoped topic metadata: %s", exc)
            raise RuntimeError("Scoped Knowledge Base topics could not be loaded") from exc

    def find_by_brand_topic(
        self, brand_id: str, workspace_id: str, topic: str,
        allowed_themes: Optional[Iterable[str]] = None, *, limit: int = 8,
    ) -> List[KnowledgeEntry]:
        """Fetch a bounded set of full source rows matching one selected topic."""
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required for topic material retrieval")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required for scoped topic material retrieval")
        topic = str(topic or "").strip()
        if not topic:
            return []
        bounded = max(1, min(int(limit), 16))
        themes = {str(x).strip().casefold() for x in (allowed_themes or ()) if str(x).strip()}
        if not self.supabase:
            rows = [
                e for e in self._in_memory.values()
                if e.brand_id == brand_id and e.workspace_id == workspace_id
            ]
        else:
            try:
                rows, seen = [], set()
                for column in ("metadata->>title",):
                    result = (
                        self.supabase.table("knowledge_entries").select("id,workspace_id,brand_id,content,doc_type,metadata")
                        .eq("brand_id", brand_id).eq("workspace_id", workspace_id)
                        .eq(column, topic).limit(bounded).execute()
                    )
                    for row in result.data or []:
                        rid = str(row.get("id") or "")
                        if rid and rid not in seen:
                            seen.add(rid)
                            rows.append(KnowledgeEntry(**row))
                    if len(rows) >= bounded:
                        break
                if not rows:
                    # Legacy content-derived topics may not be represented in
                    # title metadata. Keep that expensive substring fallback
                    # exceptional; never scan content to pad an exact-title hit.
                    result = (
                        self.supabase.table("knowledge_entries").select("id,workspace_id,brand_id,content,doc_type,metadata")
                        .eq("brand_id", brand_id).eq("workspace_id", workspace_id)
                        .ilike("content", f"%{topic[:180]}%")
                        .limit(bounded).execute()
                    )
                    for row in result.data or []:
                        rid = str(row.get("id") or "")
                        if rid and rid not in seen:
                            seen.add(rid)
                            rows.append(KnowledgeEntry(**row))
            except Exception as exc:
                logger.error("Failed bounded KB topic lookup: %s", exc)
                raise RuntimeError("Scoped Knowledge Base material could not be loaded") from exc
        eligible = []
        for entry in rows:
            metadata = getattr(entry, "metadata", None)
            metadata = metadata if isinstance(metadata, dict) else {}
            if (
                str(getattr(entry, "brand_id", "") or "") != str(brand_id)
                or str(getattr(entry, "workspace_id", "") or "") != str(workspace_id)
                or metadata.get("retrieval_excluded") is True
            ):
                continue
            theme = str(metadata.get("theme") or "").strip().casefold()
            if themes and theme not in themes:
                continue
            if str(getattr(entry, "content", "") or "").strip():
                eligible.append(entry)
            if len(eligible) >= bounded:
                break
        return eligible

    def find_scripture_entries_by_references(
        self,
        brand_id: str,
        workspace_id: str,
        references: List[str],
    ) -> List[KnowledgeEntry]:
        """Fetch exact Scripture metadata references without hydrating the full index."""
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required for Scripture retrieval")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required for scoped Scripture retrieval")
        reference_values = list(dict.fromkeys(
            str(reference or "").strip()
            for reference in references
            if str(reference or "").strip()
        ))
        if not reference_values:
            return []

        if not self.supabase:
            reference_set = set(reference_values)
            return [
                entry for entry in self._in_memory.values()
                if (
                    str(getattr(entry, "brand_id", "") or "") == str(brand_id)
                    and str(getattr(entry, "workspace_id", "") or "") == str(workspace_id)
                    and str(getattr(entry, "doc_type", "") or "").casefold()
                    == "bible_passage_text"
                    and isinstance(getattr(entry, "metadata", None), dict)
                    and entry.metadata.get("source_type") == "bible_passage_text"
                    and str(entry.metadata.get("scripture_reference") or "").strip()
                    in reference_set
                )
            ]

        try:
            result = (
                self.supabase.table("knowledge_entries")
                .select("*")
                .eq("brand_id", brand_id)
                .eq("workspace_id", workspace_id)
                .eq("doc_type", "bible_passage_text")
                .eq("metadata->>source_type", "bible_passage_text")
                .in_("metadata->>scripture_reference", reference_values)
                .limit(max(100, len(reference_values) * 4))
                .execute()
            )
            return [KnowledgeEntry(**row) for row in (result.data or [])]
        except Exception as exc:
            logger.error(
                "Failed exact Scripture retrieval for brand %s in workspace %s: %s",
                brand_id, workspace_id, exc,
            )
            raise RuntimeError(
                f"Scripture entries for brand {brand_id} in workspace {workspace_id} could not be loaded"
            ) from exc


    def find_scripture_entries_by_terms(
        self,
        brand_id: str,
        workspace_id: str,
        terms: List[str],
        limit: int = 250,
    ) -> List[KnowledgeEntry]:
        """Return bounded, tenant-scoped WEB verse candidates.

        Search is pushed into Postgres instead of hydrating the complete
        31k+ verse corpus into the process-local TF-IDF index. The caller
        ranks this small candidate set and applies the exact WEB integrity
        gate before using any passage as context.
        """
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required for Scripture retrieval")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required for scoped Scripture retrieval")

        clean_terms = []
        for value in terms or []:
            term = re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()
            if len(term) >= 3 and term not in clean_terms:
                clean_terms.append(term)
        clean_terms = clean_terms[:12]
        if not clean_terms:
            return []
        bounded_limit = min(500, max(1, int(limit)))

        def eligible(entry: KnowledgeEntry) -> bool:
            metadata = getattr(entry, "metadata", None)
            return (
                str(getattr(entry, "brand_id", "") or "") == str(brand_id)
                and str(getattr(entry, "workspace_id", "") or "") == str(workspace_id)
                and str(getattr(entry, "doc_type", "") or "").casefold()
                == "bible_passage_text"
                and isinstance(metadata, dict)
                and metadata.get("source_type") == "bible_passage_text"
                and metadata.get("retrieval_excluded") is not True
                and any(term in str(getattr(entry, "content", "") or "").casefold() for term in clean_terms)
            )

        if not self.supabase:
            return [entry for entry in self._in_memory.values() if eligible(entry)][:bounded_limit]

        try:
            # Terms are alphanumeric, so they cannot inject PostgREST filter syntax.
            filters = ",".join(f"content.ilike.*{term}*" for term in clean_terms)
            result = (
                self.supabase.table("knowledge_entries")
                .select("*")
                .eq("brand_id", brand_id)
                .eq("workspace_id", workspace_id)
                .eq("doc_type", "bible_passage_text")
                .eq("metadata->>source_type", "bible_passage_text")
                .or_(filters)
                .limit(bounded_limit)
                .execute()
            )
            return [
                entry for entry in (KnowledgeEntry(**row) for row in (result.data or []))
                if eligible(entry)
            ]
        except Exception as exc:
            logger.error(
                "Failed bounded Scripture search for brand %s in workspace %s: %s",
                brand_id, workspace_id, exc,
            )
            raise RuntimeError(
                f"Scripture candidates for brand {brand_id} in workspace {workspace_id} could not be loaded"
            ) from exc

    def find_by_workspace(self, workspace_id: str) -> List[KnowledgeEntry]:
        if not self.supabase:
            return [k for k in self._in_memory.values() if k.workspace_id == workspace_id]
        try:
            res = self.supabase.table('knowledge_entries').select('*').eq('workspace_id', workspace_id).execute()
            return [KnowledgeEntry(**row) for row in (res.data or [])]
        except Exception as e:
            logger.error("Failed to find knowledge entries by workspace %s: %s", workspace_id, e)
            raise RuntimeError(
                f"Knowledge entries for workspace {workspace_id} could not be loaded"
            ) from e
