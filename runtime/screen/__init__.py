"""Screen snapshots the extension reads (refactoring unit P8; contract in contracts/screen.py).

- `store`: the atomic, revision-checked write of one snapshot file
- `agent`, `events`, `history`, `project`, `catalog`: one writer per snapshot kind
- `publish`: the entry points' calls (`publish`, `publish_changes`, `refresh`, `history_page`)

The package ranks above `owners` (layer 9), so it may read every layer's public functions; lower layers reach
it only through the change marks of `storage.screen_changes` and the services their hosts are given.
"""
