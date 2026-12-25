"""Provider-neutral structured Interview question events."""
from __future__ import annotations

import json
import re


PROS_CONS = re.compile(
    r"^(?:Pros|Advantages|장점)\s*:\s*(.*?)\s*[;|]\s*(?:Cons|Disadvantages|단점)\s*:\s*(.+)$",
    re.IGNORECASE,
)
RECOMMENDED = re.compile(r"\s*\((?:recommended|권고)\)\s*$", re.IGNORECASE)
POSITION = re.compile(r"(?:interview[-_.])?(\d+)(?:-of-|[/_.-])(\d+)$", re.IGNORECASE)


def normalize_question(value: object) -> dict | None:
    """Return one validated interview.question event, or None for unrelated/invalid data."""
    if not isinstance(value, dict):
        return None
    identity, text = value.get("id"), value.get("text")
    current, total = value.get("current"), value.get("total")
    options = value.get("options")
    if (not isinstance(identity, str) or not identity or len(identity) > 128
            or not isinstance(text, str) or not text.strip()
            or type(current) is not int or type(total) is not int
            or current < 1 or total < current
            or not isinstance(options, list) or not 2 <= len(options) <= 3):
        return None
    normalized = []
    values = set()
    for option in options:
        if not isinstance(option, dict):
            return None
        answer, label, pros, cons = (option.get(key) for key in ("value", "label", "pros", "cons"))
        if (not all(isinstance(item, str) for item in (answer, label, pros, cons))
                or not answer or answer in values or not label.strip() or not pros.strip() or not cons.strip()):
            return None
        values.add(answer)
        normalized.append({"value": answer, "label": label.strip(), "pros": pros.strip(), "cons": cons.strip()})
    recommended = value.get("recommendedValue")
    if recommended is not None and (not isinstance(recommended, str) or recommended not in values):
        return None
    yes_no = value.get("yesNo", False)
    if type(yes_no) is not bool:
        return None
    intent = value.get("intent")
    if intent is not None:
        if (not isinstance(intent, dict) or set(intent) != {"agentId", "requestId", "questionId", "revision"}
                or intent.get("questionId") != identity
                or any(not isinstance(intent.get(key), str)
                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", intent[key])
                       for key in ("agentId", "requestId", "questionId"))
                or type(intent.get("revision")) is not int or intent["revision"] < 1):
            return None
    return {"type": "interview.question", "question": {
        "id": identity, "current": current, "total": total, "text": text.strip(),
        "options": normalized, "recommendedValue": recommended, "yesNo": yes_no,
        **({"intent": intent} if intent is not None else {}),
    }}


OPEN_TAG = "<agent-factory-interview-question>"
CLOSE_TAG = "</agent-factory-interview-question>"
_DECODER = json.JSONDecoder()


def extract_markers(text: object) -> tuple[str, list[dict]]:
    """Remove only valid markers and return their normalized events.

    A marker is the open tag, one JSON object on the same line and the close tag. A model sometimes drops the close
    tag and writes the answer right after the object (2026-12-05, run 4d9dffc4); the object alone still marks the end,
    so a valid question without its close tag is taken the same way. Invalid data stays in the text as written.
    """
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else "", []
    events = []
    parts = []
    position = 0
    while True:
        start = text.find(OPEN_TAG, position)
        if start < 0:
            break
        body = start + len(OPEN_TAG)
        try:
            value, end = _DECODER.raw_decode(text, body) if text.startswith("{", body) else (None, body)
        except ValueError:
            value, end = None, body
        event = normalize_question(value) if value is not None and "\n" not in text[body:end] else None
        if event is None:
            parts.append(text[position:body])
            position = body
            continue
        if text.startswith(CLOSE_TAG, end):
            end += len(CLOSE_TAG)
        events.append(event)
        parts.append(text[position:start])
        position = end
    parts.append(text[position:])
    cleaned = "".join(parts)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip(), events


def codex_request_events(params: object) -> list[dict]:
    """Normalize observed Codex item/tool/requestUserInput parameters."""
    if not isinstance(params, dict) or not isinstance(params.get("questions"), list):
        return []
    questions = params["questions"]
    events = []
    for index, question in enumerate(questions, 1):
        if not isinstance(question, dict) or not isinstance(question.get("options"), list):
            return []
        identity = question.get("id")
        match = POSITION.search(identity) if isinstance(identity, str) else None
        current, total = (int(match.group(1)), int(match.group(2))) if match else (index, len(questions))
        normalized_options = []
        recommended = None
        labels = []
        for option_index, option in enumerate(question["options"], 1):
            if not isinstance(option, dict):
                return []
            raw_label, description = option.get("label"), option.get("description")
            if not isinstance(raw_label, str) or not isinstance(description, str):
                return []
            is_recommended = bool(RECOMMENDED.search(raw_label))
            label = RECOMMENDED.sub("", raw_label).strip()
            detail = PROS_CONS.match(description.strip())
            if not detail:
                return []
            answer = str(option_index)
            if is_recommended:
                recommended = answer
            labels.append(label.casefold())
            normalized_options.append({"value": answer, "label": label,
                                       "pros": detail.group(1).strip(), "cons": detail.group(2).strip()})
        event = normalize_question({
            "id": identity, "current": current, "total": total, "text": question.get("question"),
            "options": normalized_options, "recommendedValue": recommended,
            "yesNo": labels == ["yes", "no"],
        })
        if event is None:
            return []
        events.append(event)
    return events
