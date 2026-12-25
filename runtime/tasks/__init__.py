"""The tasks layer. Modules moved into sub-packages keep their old import names (D4, unit P12)."""
from system.moved import alias

alias(__name__, {name: f"tasks.records.{name}" for name in (
    "history", "operation_records", "progress", "plan_receipt", "revisions", "supervision")})
