"""Reported model usage and provider-reported cost estimates, kept separate from context occupancy and account billing."""
from __future__ import annotations

from storage.errors import ContractError

FIELDS = ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")
CLI_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def context_observation(event, *, provider, observed_at, provider_version=None):
    """Normalize inference-boundary occupancy separately from cumulative usage.

    Token usage is an observation of the last inference, not an exact live
    count while tools or new messages are being appended. Consumers must bind
    it to its turn/session and invalidate it after those boundaries change.
    """
    if event.get("type") != "provider.context":
        return None
    used, window = event.get("usedTokens"), event.get("contextWindowTokens")
    # A provider that never reports a window says so (`windowUnknown`, Antigravity, design-main-chat 28.2): its size is
    # still observed and its window and percentage stay unknown. A missing window otherwise means no observation.
    counted = type(used) is int and used >= 0
    windowed = type(window) is int and window > 0
    valid = counted and windowed
    sized = valid or (counted and window is None and event.get("windowUnknown") is True)
    return {
        "schemaVersion": 1,
        "availability": "observed" if sized else "unknown",
        "usedTokens": used if sized else None,
        "contextWindowTokens": window if valid else None,
        "usedPercent": used / window * 100 if valid else None,
        "provider": provider,
        "providerVersion": provider_version,
        "observedAt": observed_at,
        "source": event.get("source"),
        "sessionId": event.get("session_id"),
        "turnId": event.get("turn_id"),
        "estimated": event.get("estimated", True),
        "observationPoint": "last-inference-boundary",
    }


def fresh_context_percent(observation, *, now, max_age_seconds, session_id, turn_id):
    """Return unknown for stale/unbound data; the caller supplies freshness policy."""
    from datetime import datetime
    if not isinstance(observation, dict) or observation.get("availability") != "observed":
        return None
    if observation.get("sessionId") != session_id or observation.get("turnId") != turn_id:
        return None
    if not session_id or not turn_id or max_age_seconds <= 0:
        return None
    try:
        age = (datetime.fromisoformat(now.replace("Z", "+00:00")) -
               datetime.fromisoformat(observation["observedAt"].replace("Z", "+00:00"))).total_seconds()
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    if age < 0 or age > max_age_seconds:
        return None
    used, window = observation.get("usedTokens"), observation.get("contextWindowTokens")
    return used / window * 100 if type(used) is int and used >= 0 and type(window) is int and window > 0 else None


def counts(value, names=FIELDS):
    if not isinstance(value, dict):
        return None
    result = {}
    for target, name in zip(FIELDS, names, strict=False):
        number = value.get(name)
        result[target] = number if type(number) is int and number >= 0 else None
    if result["inputTokens"] is None or result["outputTokens"] is None:
        return None
    for subset, whole in (("cachedInputTokens", "inputTokens"), ("reasoningOutputTokens", "outputTokens")):
        if result[subset] is not None and result[subset] > result[whole]:
            return None
    return result


class SessionCost:
    """A run's share of the cost its provider reports for the whole provider session (design-main-chat 32.3).

    Claude's `total_cost_usd` covers the session, a resumed session's earlier turns included (observed 2026-12-21,
    Claude Code 2.1.335: a resumed one-word turn reported the first turn's cost plus its own). A run's cost is the
    difference from the session's last reported total: the previous report in this attempt, else the baseline the
    session file kept (`providerCost`), else zero for a session this attempt created. Without a baseline, or when the
    total went down, the run's share is unknown, never the session total. Cost is the provider's list-price estimate.
    """

    def __init__(self, baseline=None, *, new_session=False):
        self.baseline = baseline if isinstance(baseline, dict) else {}
        self.new_session = new_session
        self.previous = None
        self.cost = 0.0
        self.reports = 0
        self.unknown = False
        self.basis = None

    def observe(self, event):
        total, session = event.get("sessionCostUsd"), event.get("session_id")
        if type(total) not in (int, float) or total < 0 or not isinstance(session, str) or not session:
            return False
        if self.previous and self.previous[0] == session:
            before = self.previous[1]
        elif self.baseline.get("sessionId") == session and type(self.baseline.get("sessionCostUsd")) in (int, float):
            before = self.baseline["sessionCostUsd"]
        else:
            before = 0.0 if self.new_session and self.previous is None else None
        if before is None or total < before:
            self.unknown = True
        else:
            self.cost += total - before
        self.previous = (session, total)
        self.reports += 1
        if isinstance(event.get("costBasis"), str):
            self.basis = event["costBasis"]
        return True

    def record(self):
        """What the session file keeps for the session's next run."""
        return {"sessionId": self.previous[0], "sessionCostUsd": self.previous[1]} if self.previous else None

    def snapshot(self):
        return {"costUsd": round(self.cost, 8) if self.reports and not self.unknown else None,
                "costReports": self.reports, "costBasis": self.basis}


class UsageAccumulator:
    """Count observed usage only; missing counters are unknown, never zero.

    Native totals are session-cumulative. The first notification contributes only
    its last inference, avoiding charging a resumed session's history again.
    Later notifications contribute deltas; repeated totals contribute nothing.
    This is reported usage, not a guarantee that a failed provider reported all work.
    Cache writes (Claude only) and cost (`SessionCost`) are kept beside the four counters.
    """

    def __init__(self, cost=None):
        self.total = {key: 0 for key in FIELDS}
        self.reports = 0
        self.previous = None
        self.turns = set()
        self.discontinuities = 0
        self.native_reports = set()
        self.cache_write = None
        self.cost = cost if isinstance(cost, SessionCost) else SessionCost()

    def observe(self, event):
        if event.get("type") == "provider.cost":
            return self.cost.observe(event)
        if event.get("type") == "token.usage":
            usage = event.get("tokenUsage")
            if not isinstance(usage, dict):
                return False
            total, latest = counts(usage.get("total")), counts(usage.get("last"))
            if total is None or latest is None:
                return False
            if any(latest[key] is not None and total[key] is not None and latest[key] > total[key]
                   for key in FIELDS):
                return False
            turn = event.get("turn_id")
            identity = (turn if isinstance(turn, str) else None, tuple(total[key] for key in FIELDS))
            if identity in self.native_reports:
                return False
            if total == self.previous:
                return False
            delta = latest
            if self.previous is not None:
                delta = {key: total[key] - self.previous[key]
                         if total[key] is not None and self.previous[key] is not None else None for key in FIELDS}
                if any(value is not None and value < 0 for value in delta.values()):
                    self.discontinuities += 1
                    delta = latest
            self.previous = total
            # Keep report identities for the whole attempt; old replays are not new usage.
            self.native_reports.add(identity)
        elif event.get("type") == "turn.completed":
            delta = counts(event.get("usage"), CLI_FIELDS)
            if delta is None:
                return False
            turn = event.get("turn_id")
            if isinstance(turn, str):
                if turn in self.turns:
                    return False
                self.turns.add(turn)
            written = event["usage"].get("cache_write_input_tokens")
            if type(written) is int and written >= 0:
                self.cache_write = (self.cache_write or 0) + written
        else:
            return False
        self.reports += 1
        for key in FIELDS:
            self.total[key] = (self.total[key] + delta[key]
                               if self.total[key] is not None and delta[key] is not None else None)
        return True

    def snapshot(self):
        return {"schemaVersion": 1, "coverage": "reported" if self.reports else "unavailable",
                "reports": self.reports, "counterDiscontinuities": self.discontinuities,
                **(self.total if self.reports else {key: None for key in FIELDS}),
                "cacheWriteInputTokens": self.cache_write if self.reports else None, **self.cost.snapshot()}


EXTRA_FIELDS = ("cacheWriteInputTokens", "costUsd")


def record_attempt(state, attempt, snapshot):
    attempts = dict(state.get("usageAttempts", {}))
    attempts[str(attempt)] = snapshot
    state["usageAttempts"] = attempts
    values = list(attempts.values())
    state["tokenUsage"] = {
        "schemaVersion": 1,
        "coverage": "reported" if any(value["reports"] for value in values) else "unavailable",
        "reports": sum(value["reports"] for value in values),
        "counterDiscontinuities": sum(value["counterDiscontinuities"] for value in values),
        **{key: sum(value[key] for value in values) if all(value[key] is not None for value in values)
           else None for key in FIELDS},
        # Older attempt snapshots lack these keys: unknown, like a missing counter.
        **{key: sum(value[key] for value in values) if all(value.get(key) is not None for value in values)
           else None for key in EXTRA_FIELDS},
        "costReports": sum(value.get("costReports", 0) for value in values),
        "costBasis": next((value["costBasis"] for value in values if value.get("costBasis")), None),
    }


def sum_runs(usages):
    """One helper's or conversation's usage from its runs' `tokenUsage` (design-main-chat 32.4).

    A run that reported nothing adds nothing and is counted in `unreportedRuns`; a counter a reporting run left
    unknown makes that total unknown. Cost adds the runs whose cost is known; `costUnknownRuns` counts reporting
    runs whose provider gave no cost or whose share could not be separated (32.3), so a screen can say so.
    """
    reported = [usage for usage in usages if isinstance(usage, dict) and usage.get("reports")]
    costed = [usage for usage in reported if type(usage.get("costUsd")) in (int, float)]
    return {
        "schemaVersion": 1, "runs": len(reported), "unreportedRuns": len(usages) - len(reported),
        **{key: sum(usage[key] for usage in reported) if reported and all(type(usage.get(key)) is int for usage in reported)
           else None for key in (*FIELDS, "cacheWriteInputTokens")},
        "costUsd": round(sum(usage["costUsd"] for usage in costed), 8) if costed else None,
        "costUnknownRuns": len(reported) - len(costed),
        "costBasis": next((usage["costBasis"] for usage in costed if usage.get("costBasis")), None),
    }


def compare_orchestration(document, read_json):
    """Compare supplied observations, never infer missing usage or task quality.

    Run totals include retries. Cache input is a subset of input; reasoning is a
    subset of output. Attempts and detail reads remain breakdowns, not additions.
    Text byte counts are static transport observations, not model token savings.
    """
    import hashlib
    from pathlib import Path
    from storage.errors import ContractError

    def fail(message):
        raise ContractError('measurement_invalid', message)

    if not isinstance(document, dict) or document.get('schemaVersion') != 1 or not isinstance(document.get('cases'), list):
        fail('Use schemaVersion 1 and cases')

    def arm(value):
        if not isinstance(value, dict) or not isinstance(value.get('messages'), list) or not all(isinstance(item, str) for item in value['messages']):
            fail('Each arm requires its complete messages array')
        paths = value.get('runStatePaths', [])
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            fail('runStatePaths must contain observed state paths')
        seen, runs = set(), []
        for path in paths:
            state = read_json(Path(path))
            identity = (state.get('agentId'), state.get('runId'))
            if not all(isinstance(item, str) and item for item in identity) or identity in seen:
                fail('Each observed run must have a unique agentId/runId')
            seen.add(identity)
            usage = state.get('tokenUsage') or {}
            if not isinstance(usage, dict):
                fail('tokenUsage must be an observed object')
            for key in FIELDS:
                if usage.get(key) is not None and (type(usage[key]) is not int or usage[key] < 0):
                    fail('Usage counters must be nonnegative integers or null')
            for subset, whole in (('cachedInputTokens', 'inputTokens'), ('reasoningOutputTokens', 'outputTokens')):
                if usage.get(subset) is not None and usage.get(whole) is not None and usage[subset] > usage[whole]:
                    fail('Usage subset exceeds its parent counter')
            attempts = state.get('usageAttempts', {})
            runs.append({'agentId': identity[0], 'runId': identity[1], 'role': state.get('role'),
                         'status': state.get('status'), 'failureClass': state.get('failureClass'),
                         'source': path, 'requestHash': state.get('requestHash'),
                         'taskId': state.get('taskBinding', {}).get('taskId'),
                         'modelSettings': state.get('executionOptions', {}),
                         'executionPolicy': state.get('executionPolicy'),
                         'usage': {key: usage.get(key) for key in FIELDS},
                         'coverage': usage.get('coverage', 'unavailable'), 'attempts': attempts,
                         'cacheWriteTokens': None,
                         'reportedAttemptCount': len(attempts),
                         'retryCount': state['attempt'] - 1 if type(state.get('attempt')) is int and state['attempt'] >= 1 else None,
                         'startedAt': state.get('startedAt'), 'finishedAt': state.get('finishedAt')})
        roles = {}
        for role in ('main', 'work', 'verification'):
            group = [run for run in runs if run['role'] == role]
            roles[role] = {key: sum(run['usage'][key] for run in group)
                          if group and all(type(run['usage'][key]) is int for run in group) else None for key in FIELDS}
            roles[role]['cacheWriteTokens'] = None  # Not exposed by the maintained run usage contract.
        return {'staticInput': {'utf8Bytes': sum(len(item.encode('utf-8')) for item in value['messages']),
                               'characters': sum(len(item) for item in value['messages']),
                               'tokenEstimate': None},
                'reportedModelUsageByRole': roles, 'runs': runs,
                'detailReads': value.get('detailReads'),
                'quality': value.get('quality'), 'allocationErrors': value.get('allocationErrors'),
                'rework': value.get('rework'), 'elapsedSeconds': value.get('elapsedSeconds')}

    cases = []
    for case in document['cases']:
        if not isinstance(case, dict) or not all(isinstance(case.get(key), str) and case[key].strip() for key in ('id', 'input', 'completionCriteria')):
            fail('Each case needs id, the same original input and completionCriteria')
        before, after = arm(case.get('before')), arm(case.get('after'))
        cases.append({'id': case['id'], 'inputSha256': hashlib.sha256(case['input'].encode()).hexdigest(),
                      'completionCriteria': case['completionCriteria'], 'before': before, 'after': after,
                      'staticUtf8ByteDifference': after['staticInput']['utf8Bytes'] - before['staticInput']['utf8Bytes'],
                      'modelTokenSavingsPercent': None})
    return {'schemaVersion': 1, 'kind': 'orchestration-comparison', 'cases': cases,
            'provenance': document.get('provenance'),
            'accounting': 'Run usage includes attempts/retries; cached input and reasoning output are subsets. Detail read usage is already included in its run when reported. Missing observations are null, never zero. Static text bytes are not measured model token savings.'}


def dispatched_usage(loop, find_run):
    """A helper's runs (every dispatch, Work and Verification) summed by `sum_runs`; `find_run(agent, run)` reads one."""
    usages, seen = [], set()
    for item in loop.get("dispatchHistory", []) if isinstance(loop, dict) else []:
        key = (item.get("agentId"), item.get("runId")) if isinstance(item, dict) else (None, None)
        if not all(isinstance(value, str) for value in key) or key in seen:
            continue
        seen.add(key)
        try:
            run = find_run(*key)
        except (ContractError, OSError, ValueError):  # A deleted or unreadable run reported nothing.
            run = None
        usages.append(run.get("tokenUsage") if isinstance(run, dict) else None)
    return usages
