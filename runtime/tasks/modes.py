"""Work Goal options of a request. The task mode and profile vocabulary lives in `contracts/modes.py`
(refactoring unit 30); its names stay importable from here."""
import re
from storage.errors import ContractError
from contracts.modes import (  # noqa: F401 - re-exported under the historical `tasks.modes` names
    TASK_MODES, WORK_PROFILES, DESIGNER_VENDORS, model_vendor, check_designer_model, FAILURE_CLASS_ACTIONS, RELAY,
    RESULT_RELAY, EVIDENCE_ANSWERS, PLAN_FOLLOW_THROUGH, ORCHESTRATE_RESULT, HELPERS, SCRIBE_REVIEW, validate_mode,
    route_instruction,
)


# A step brief quotes the Human's whole message as Goal and names this performer's part in `### Do`. Codex completes
# a native Goal on the model's own judgment of the objective: without this note an explorer that had reported its
# research kept continuing because the quoted implementation step was not done (observed 2026-11-07, 154 turns).
STEP_GOAL = ("\nThis Goal is complete when the brief's `### Do` part and its Done section are met. The quoted Goal is the "
             "Human's whole message; its other steps belong to other performers, so do not wait for or perform them.")


def work_goal_options(options, request_text):
    """Bind Goal to this Work request, leaving plan-only read-only and finite."""
    options = dict(options)
    if options.get("taskMode") == "plan":
        if options.get("goalMode") is True:
            raise ContractError("goal_role_invalid", "Plan-only cannot execute a Goal")
        options["goalMode"] = False
        return options
    if options.get("goalMode") is False:
        raise ContractError("goal_required", "Work execution requires native Goal support")
    options["goalMode"] = True
    step = STEP_GOAL if re.search(r"^### Do[ \t]*$", request_text, re.M) else ""
    options.setdefault("goalObjective", request_text + step if len(request_text + step) <= 4000 else
                       "Complete this run's bounded request supplied in the developer instructions, "
                       "including necessary own checks and the exact result/receipt contract. "
                       "Repair in-scope implementation and check failures and rerun affected checks until they pass. "
                       "Preserve progress and stop only for cancellation, an unavailable external prerequisite, "
                       "exhausted provider limits or a required unresolved Human decision." + step)
    return options
