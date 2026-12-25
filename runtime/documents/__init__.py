"""Project Documents: package safety, catalog, search, Skill sync and export, and the lesson lifecycle.

The logic behind `scripts/catalog_documents.py`, `search_documents.py`, `sync_documents.py`, `export_documents.py`
and `lessons.py` (migration unit P3); those scripts are thin CLIs over these modules. This layer imports only
`system`, `storage` and `contracts`; services of higher layers (lesson capture) are passed in by the caller.
"""
