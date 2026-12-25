"""Old import names of the `owners` package, for processes started before the package moved (2026-12-22).

A run worker or loop driver keeps the module names it was started with and loads some of them only at the end of its
run (`runs.host.LAZY_MODULES`, `loop.py` SERVICES). The names below load the very same modules, so such a process
finishes its run after the plugin files changed under it. Nothing in the plugin imports this package.
"""
from system.moved import alias

alias(__name__, {
    "control_center": "owners.control_center",
    "directs": "owners.directs",
    "owners": "owners",
    "owners.reservations": "owners.reservations",
    "performers": "owners",
    "performers.outbox": "owners.outbox",
    "queue": "owners.queue",
    "queue.sends": "owners.queue.sends",
    "records": "owners.former_conductor",
    "reports": "owners.reports",
    "reservations": "owners.reservations",
    "rooms": "owners.rooms",
    "team": "owners.team",
    "work_units": "owners.work_units",
})
