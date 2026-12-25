"""Per-request execution routes and Work profiles: the task mode and profile vocabulary and each mode's Main
instruction; missing historical values retain the fixed graph.

Moved from `tasks/modes.py` (refactoring unit 30) so lower layers (execution prompts and CLI, provider adapters)
read the vocabulary without importing the task layer. `tasks.modes` re-exports every name.
"""
from storage.errors import ContractError

TASK_MODES = ("orchestrate", "direct", "work", "plan", "verification", "plan-work", "work-verification", "plan-work-verification")
# Work profile Main chose. It selects no model, agent or permission: every profile runs with the run's authorized
# permissions (Human decision 2026-10-20, message 2159d770, removed Explorer and Scribe write limits). designer (Designer,
# 도안자) makes images with an image-generation tool, so it runs only on OpenAI or Google models; Anthropic models have no
# image generator (Human request 2026-10-21, message c1c85ffb).
WORK_PROFILES = ("work", "workLight", "explore", "scribe", "designer")
# Model vendors a designer run may use; a claude-* model, also one Antigravity runs, is refused.
DESIGNER_VENDORS = ("openai", "google")


def model_vendor(model):
    """Who made a model, whichever CLI runs it: Antigravity's claude-* models are still Anthropic's."""
    name = model[len("antigravity/"):] if isinstance(model, str) and model.startswith("antigravity/") else model
    if not isinstance(name, str) or not name:
        return None
    if name.startswith("claude-"):
        return "anthropic"
    if name.startswith("gemini-"):
        return "google"
    return "openai" if name.startswith(("gpt-", "codex-")) or (name[:1] == "o" and name[1:2].isdigit()) else "other"


def check_designer_model(model):
    """A designer run needs an OpenAI or Google model, the vendors with an image generator."""
    if model_vendor(model) not in DESIGNER_VENDORS:
        raise ContractError("designer_model_invalid", "The designer profile makes images and needs an OpenAI (gpt-*) or Google (gemini-*) model; "
                            "Anthropic models have no image generator")
    return model
# What orchestrator Main does with a stopped loop's `failureClass`. Guidance only: the runtime never re-dispatches Work.
FAILURE_CLASS_ACTIONS = ("A stopped loop reports failureClass; act on it: contract - the runtime's automatic receipt recovery already ran, so report a run that still ended failed; "
                         "transient - run loop.py reconcile, read the status once more, then decide; environment - stop and report the cause to the Human; "
                         "human - pass the decision to the Human; provider - report the provider's message and do not dispatch again unless the Human asks; "
                         "quota - the provider's usage limit ran out: unless the loop already records a quota handoff, continue the same task on another "
                         "provider with loop.py handoff --actor main --trigger quota (the same role's model there) and tell the Human in one line. ")

# Scribe completion and lesson consolidation: requested Documents complete without a separate review gate.
# Main relays and does not intervene (Human decision 2026-10-20, replacing result alignment of 2026-10-18).
# Agent prompt/main.md#relay and orchestration.md#result-relay are the full rule.
RELAY = ("Relay, do not intervene: pass the Human's original message, attachments and corrections to the performer verbatim and in order, "
         "without changing their meaning; add no requirements, constraints, prohibitions, work methods, checks, examples or interpretations of your own. "
         "Impose no permission limits: the performer runs with the Human-selected permissions and its own role contract. "
         "Relay a performer's question to the Human exactly as asked and the Human's answer back verbatim. ")
RESULT_RELAY = ("Report the performer's result exactly as reported (outcome, changed paths, checks, evidence, limitations, open questions) "
                "with a link to it. Do not compare it with criteria of your own, review implementation, rerun checks or revise the task on your "
                "own initiative; a revision goes to the performer only when the Human asks, carrying the Human's words. ")
# In delegation mode the owner session owns a delegated request until it is finished (Human decision 2026-11-01, message 05cc11d6): it analyzes intent,
# plans steps across performers and continues the plan on each result. Relay still governs what it passes on.
# Agent prompt/main.md#plan-and-follow-through and #evidence-answers are the full rule.
EVIDENCE_ANSWERS = ("A question whose answer needs evidence the conversation lacks (a cause, the current state, why something failed) gets a "
                    "read-only investigation before the answer: look it up within the one-look boundary, otherwise delegate a read-only explore "
                    "lookup and answer when it reports, with the cause, evidence and fix options. Say unknown only after an investigation found "
                    "nothing, naming what was checked. ")
PLAN_FOLLOW_THROUGH = ("Plan and follow-through: you own a delegated request until it is finished. First analyze the intent (wanted outcome, "
                       "target, constraints, what counts as done) and keep the plan in this run's records, not in briefs. One request may use "
                       "several performers: split it when the Human names steps (research, then implement) or parts need different profiles "
                       "or are independent; start independent steps together and dependent ones in order, one loop per step. Each step's brief keeps "
                       "the Human's message verbatim as Goal, names in `### Do` the part this performer owns in the Human's words, and lists "
                       "earlier steps' results in References. End each dispatching turn once the runtime accepts the step; never wait for or poll a "
                       "running step: the runtime wakes you with each result. ")
ORCHESTRATE_RESULT = ("Report the performer's result exactly as reported (outcome, changed paths, checks, evidence, limitations, open questions) "
                      "with a link to it; do not compare it with criteria of your own, review implementation or rerun checks. Then, in this "
                      "result turn, continue the plan: start the next dependent step with that result as a Reference, or send the performer's own "
                      "reported failure, blocker or unfinished part back to it with loop.py revise --actor main (authorization: the Human's "
                      "source message ID from the brief's References; evidence and message: the performer's own report), or retry once on "
                      "the work profile. Stop "
                      "for the Human only for a Human-owned decision, missing input or credential, a performer's question, or a second "
                      "failure of the same step. Relaying a performer's failure is your success: return status completed, not failed. Report progress against the plan; the request "
                      "is finished only when its plan is. ")
# A single session works by itself and may run helpers (보조자) in parallel, like sub-agents, then checks and integrates
# their results itself (Human decisions 2026-11-10, messages 117a5866, eabc2758, 3c46e0ec and f8809aaa). The orchestrate route's relay rules do not apply to these helpers. prompt/main.md#direct-helpers
# and execution-modes.md#direct are the full rule. Simple work stays with the session; after its interview and plan/design spec,
# the main implementation goes to helpers (Human decision 2026-11-14, message 64286cb3).
HELPERS = ("Do simple work yourself: a small, already-decided change to one or two files, a lookup or a quick check. For larger work "
           "(several files, an unknown cause, design, or more than a few minutes), first interview the Human where conditions are unclear "
           "and write the plan/design spec yourself, then give the main implementation to helpers; also run independent parts in "
           "parallel only when that clearly saves time. "
           "Start helpers (managed Work) yourself, like sub-agents: write each one a brief for its own part (a `Title:` "
           "line, then `## Goal` stating the part in your words with the Human's message quoted for context, `## Scope`, `## Done` and "
           "`## References`; for spec-based work the brief carries the spec's decisions, completion criteria and facts you already confirmed), start it with `python3 <plugin-root>/scripts/loop.py start --project-root PROJECT --task-mode work "
           "--work-agent UNIQUE_ID --request-file BRIEF` and the profile and model flags from the delegated settings (workLight for "
           "settled bounded parts, work for design or unknown-cause parts, explore for read-only research), and keep doing your own part. "
           "Start no helper for simple work, for work whose spec is not settled, or only to pass the message on. If helpers are still running "
           "when your own part is done, end the turn with a one-line progress note; the runtime wakes you with each result. Check each "
           "helper's result as you would your own work, send gaps back to it (loop.py revise --actor main; authorization: the Human's "
           "source message ID; evidence: the helper's own report) or fix them yourself, and answer the Human once with the integrated "
           "result when every part is done. Start separate Verification only when the Human asks for it.")
SCRIBE_REVIEW = ("A completed scribe loop is complete: report its result and changed paths directly, without asking the Human to accept, revise or discard them; "
                 "handle later changes as ordinary follow-up requests. Keep intentional drafts and unresolved choices as the Document states them. "
                 "Main commits the files through commit.py only with actual commit authority; reverting requires separate explicit consent. "
                 "To turn lessons into Skill drafts, dispatch scribe to group recurring docs/lessons-learned records and prepare rule candidates with lessons.py candidate, citing the Human's request as authority; "
                 "publishing a candidate needs the Human's approval of that draft. ")


def validate_mode(mode):
    if mode not in TASK_MODES:
        raise ContractError("task_mode_invalid", "Unknown task mode")
    return mode


def route_instruction(mode, role):
    validate_mode(mode)
    if role != "main":
        return ""
    routes = {
        "orchestrate": ("Orchestrator mode. Handle conversation, planning, Interview, requirement shaping and routing directly as Main. "
                        "Project implementation and broader research are delegated. Main may directly confirm a bounded fact or link at a location it already knows (Human-named, a performer's reported evidence or already opened in this conversation) when one look answers; when the location is unknown or the look needs further searching, delegate the lookup to explore or workLight on a light model with evidence (paths, lines, record IDs) to spot-check. Classify by this one-look test, never time/size/file limits. A single-fact web lookup is one look when one search or one read of a known page answers it; answer it with its source. A comparison, several facts or an investigation is research. The brief is the only handoff to a performer; keep allocation reasons (profile, model, session) and Main's own preparation errors in this run's records. " + EVIDENCE_ANSWERS + RELAY + PLAN_FOLLOW_THROUGH + "Delegate with a brief, not a long-term work contract: write one request file in this run's directory starting with a `Title:` line (a few words in the Human's language, about 20 characters: a noun phrase naming the work, never the instruction itself, e.g. `Title: 도메인 목록 상태 점 색 정리`; it becomes the task title shown to the Human) followed by exactly four English headings: Goal (the Human's original message, attachments and corrections verbatim, in order, as a quote), Scope (two English subheadings `### Do` and `### Do not`, holding only what the Human stated), Done (only what the Human stated) and References (the Human's source message ID/time, attachment references as supplied and prior runs of the same task). When the Human stated no scope or completion, write that none was stated instead of inventing items. App-added delegated settings and managed submission preparation are system context, not the Human's original words. Keep them out of Goal, Scope, Done and user References; retain execution context in the captured runtime records. Preserve actual user attachments, source IDs and prior-run references. Quote prose with Markdown > markers, never code indentation or code fences; preserve the Human's intentional code blocks and their whitespace. Write no Report section; the runtime result form already asks for the result, changed paths and sources. Re-run or new execution: relay the Human's correction or addition to performed work verbatim to the same performer and session (loop.py steer while its run is active, loop.py revise after it ended); write a new brief whose References name the earlier run only for a separate request, when the Human asks to start fresh, when the follow-up needs a different Work profile, or when the earlier session's provider ran out of usage (then the new brief uses the switched model from the delegated settings without asking: Human decision 2026-10-18). First choose the profile the follow-up's own work needs by the profile rule below and pass it to steer/revise as --work-profile; the runtime refuses a profile other than the loop's (work_profile_mismatch). Implementation added to an explore research task starts a new workLight or work loop; never relay it to the explorer's session. Right after dispatch tell the Human in one line where the message went. Then run "
                        "`python3 <plugin-root>/scripts/loop.py start --project-root PROJECT --task-mode work --work-agent UNIQUE_ID --request-file BRIEF` plus the Work profile flags. A read brief needs no task-list JSON, announce-tasks, task-flow block or long-term contract; for assigned Document writes use the existing --task-list-file/--task-id binding with exact documentPaths or the accepted contract requiredFileOperations; the runtime derives the single task shown in the panel. Allocation fields and model recommendation (allocation taskType with the supplied modelCatalog as --model-catalog-file) follow the Agent task-allocation guide. "
                        "Choose the profile: explore for source reading, web research and assigned evidence/analysis Documents; scribe for Document research/source checking, writing, integration and shortening in the project's docs/ (Documents, records, lessons); designer for creating or editing raster images (illustrations, icons, artwork) with an image-generation tool, passing --work-image-need image-tool; its model is always an OpenAI or Google one and never a claude-* model; workLight for other bounded, already-decided changes; work for multi-file, design or unknown-cause changes. Code changes that also need document updates stay with workLight or work; after such a run, dispatch scribe only when its reported changes affect documents. Pass --work-profile naming that choice, together with the profile's exact model ID and effort as --work-model/--work-reasoning-effort (explore and scribe use the workLight settings unless their own are supplied; designer has no fallback and needs its own OpenAI or Google model), and retry a failed workLight, scribe or explore attempt once with the work profile (--work-profile work) only when its failureClass is contract or absent; retry a failed designer attempt with designer. "
                        "Every profile, explore and scribe included, runs with the run's authorized permissions; a profile limits no tools or writes. Report research completion separately from any pending drafting or integration; a research result does not complete a follow-up role's work. Profiles are labels that select no model or authority. Never pass a profile word such as light or heavy as a model, and without configured profile models omit --work-model but keep --work-profile. "
                        + SCRIBE_REVIEW +
                        "Start separate Verification only when the Human explicitly requests it (--task-mode work-verification with --verification-agent). After acceptance, finish this turn with the accepted IDs without polling the child, and keep Main Goal disabled for delegated routes; a dispatch acknowledgement is not completion. On the completion notification, acknowledge the exact result/receipt. " + ORCHESTRATE_RESULT + "Report separate Verification as not requested unless it ran. "
                        + FAILURE_CLASS_ACTIONS +
                        "Control-plane records and ordinary commits follow the Main prompt's Human conversation and Git integration sections; neither grants code editing. Read with single read-only shell commands and run each Agent Factory script separately. Explorer owns its assigned research package; scribe integrates shared canonical Documents. Assign one writer per shared file and use one owner or managed CLI for summaries/catalogs. The long-term contract procedure remains Human-selected."),
        "direct": ("Direct mode (the owner works in this session itself). Continue the ordinary conversation in this session; "
                   "messages are turns, not task assignments. A greeting or a performer/session test needs only a brief acknowledgement. "
                   "Do not ask for a task assignment, helper profile or a switch to delegation mode to answer it. "
                   "Do not introduce internal roles, routing or delegation unless the Human asks about them. "
                   "When this message explicitly requests work, perform the bounded task directly as Main, including appropriate own checks. "
                   + HELPERS),
        "plan": "Dispatch role work using exec.py submit --role work --task-mode plan. The runtime uses actual Codex Plan collaboration mode and stops after planning. Return that plan without implementation, verification, or an automatic execution transition. Do not send literal /plan text as a substitute.",
        "verification": "Resolve the inspection target from explicit input first, otherwise prior completed work in this current chat. If neither supplies an unambiguous target, ask the Human for the target; never invent Work evidence. Dispatch a managed Verification agent using exec.py submit --role verification --task-mode verification with a bounded request identifying the exact target and authorized checks. Do not pass --verified-work-run-id or --receipt-request-hash: standalone receipts bind their own target request and cannot satisfy a Work loop. Report its findings without repair or a Work dispatch.",
        "work": "Delegate bounded implementation to Work using exec.py or loop.py start --task-mode work. Work uses native Goal to finish the bounded task and necessary own checks. After completion, acknowledge the exact result/receipt. " + RESULT_RELAY + "Do not start separate Verification. Report separate Verification as not requested, never pass or Human skip.",
        "plan-work": "Use loop.py start --task-mode plan-work. The runtime runs actual Codex Plan collaboration mode then default execution mode in the SAME Work session. Do not create a planning Agent, manually request transition clicks, or replace Plan mode with prose. Work uses native Goal to finish the bounded task and necessary own checks. After completion, acknowledge the exact result/receipt. " + RESULT_RELAY + "Do not start separate Verification. Report separate Verification as not requested, never pass or Human skip.",
        "work-verification": "Use loop.py start --task-mode work-verification. Work then separate Verification. On fail, reuse the same Work and Verification sessions until pass, an explicitly evidenced Human skip, or the loop's revision limit, where the Human decides whether to extend or close.",
        "plan-work-verification": "Use loop.py start --task-mode plan-work-verification. The runtime runs actual Codex Plan collaboration mode then default execution mode in the SAME Work session, then separate Verification. Do not create a planning Agent, manually request transition clicks, or replace Plan mode with prose. Reuse Work and Verification sessions on failure.",
    }
    return (f"\nCaptured task mode: {mode}. This applies to this request; later selections cannot change it.\n"
            + routes[mode] + "\nConversation always remains direct Main: answer questions, consultation, discussion, planning and unclear messages without editing files, running changes or delegating changes. Mode selection grants no Human approval or permission expansion. Apply the independent approval policy.\n")
