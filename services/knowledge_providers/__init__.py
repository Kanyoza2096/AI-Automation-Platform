"""Optional external knowledge providers.

The KDO native Knowledge Engine (``services/knowledge_base.py`` and
``repositories/knowledge_repository.py``) is the operational knowledge and
retrieval authority. Everything in this package is *supplemental*: it is
disabled by default, read-only, and can never replace, delay or outvote native
retrieval.

See ``docs/NOTION_KNOWLEDGE_PROVIDER.md`` for the architecture, prerequisites
and operational configuration.
"""
