"""Context and local, verified step experience for workflow recovery."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any

from mobilerun.macro.journal import RunJournal


def redact(value: Any) -> Any:
    """Redact nested secret fields, secret actions, and password UI nodes."""
    if isinstance(value, list):
        return [redact(item) for item in value]
    if not isinstance(value, dict):
        return value
    secret_action = (
        value.get("action_type", value.get("action", value.get("type"))) == "type_secret"
    )
    marker = " ".join(
        str(value.get(key) or "") for key in ("resource_id", "class", "content_description")
    ).lower()
    password_node = value.get("password") is True or any(
        token in marker for token in ("password", "passwd", "secret", "token")
    )
    result = {}
    for key, item in value.items():
        sensitive = key.lower() in {
            "password",
            "passwd",
            "secret",
            "secret_value",
            "token",
            "api_key",
            "authorization",
        }
        if (
            sensitive
            or (secret_action and key in {"text", "value"})
            or (password_node and key in {"text", "content_description"})
        ):
            result[key] = "<redacted>"
        else:
            result[key] = redact(item)
    return result


def redact_screenshot(data: bytes, state: dict | None) -> bytes:
    """Mask identifiable credential fields before storing or sending screenshots."""
    rectangles = []
    for node in (state or {}).get("nodes", []):
        safe = redact(node)
        if safe.get("text") == "<redacted>" or safe.get("content_description") == "<redacted>":
            bounds = node.get("bounds") or {}
            if not all(key in bounds for key in ("left", "top", "right", "bottom")):
                raise ValueError("credential field lacks bounds; screenshot withheld")
            rectangles.append(tuple(bounds[key] for key in ("left", "top", "right", "bottom")))
    if not rectangles:
        return data
    from PIL import Image, ImageDraw

    image = Image.open(io.BytesIO(data)).convert("RGB")
    # UI bounds are device pixels, as are replay's driver screenshots.
    draw = ImageDraw.Draw(image)
    for rectangle in rectangles:
        draw.rectangle(rectangle, fill="black")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def step_key(action: dict) -> str:
    """Bind experience to the exact action contract, rather than its row number."""
    return hashlib.sha256(
        json.dumps(redact(action), sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()[:24]


def state_summary(state: dict, limit: int = 12) -> dict:
    """Compact page signatures for the plan/history; current and target UI stay complete."""
    nodes = state.get("nodes") or []
    useful = [
        node
        for node in nodes
        if node.get("text") or node.get("resource_id") or node.get("content_description")
    ]
    return redact(
        {
            "phone_state": state.get("phone_state") or {},
            "nodes": useful[:limit],
            "total_nodes": len(nodes),
            "omitted_nodes": max(0, len(useful) - limit),
        }
    )


def step_intent(action: dict) -> str:
    """Use authored intent first, otherwise describe the recorded target without guessing."""
    authored = (
        action.get("intent")
        or action.get("description")
        or action.get("label")
        or action.get("reason")
    )
    if authored:
        return str(authored)
    operation = action.get("action_type", action.get("type", "unknown"))
    target = action.get("selector") or {}
    if operation == "tap" and not target:
        candidates = []
        for node in (action.get("pre_state") or {}).get("nodes", []):
            bounds = node.get("bounds") or {}
            try:
                if (
                    bounds["left"] <= action["x"] <= bounds["right"]
                    and bounds["top"] <= action["y"] <= bounds["bottom"]
                ):
                    area = (bounds["right"] - bounds["left"]) * (bounds["bottom"] - bounds["top"])
                    if (
                        node.get("text")
                        or node.get("content_description")
                        or node.get("resource_id")
                    ):
                        candidates.append((area, node))
            except (KeyError, TypeError):
                continue
        if candidates:
            target = min(candidates, key=lambda candidate: candidate[0])[1]
    detail = (
        target.get("text")
        or target.get("content_description")
        or target.get("resource_id")
        or action.get("broker_name")
        or action.get("package")
        or action.get("secret_id")
    )
    return f"{operation}: {detail}" if detail else operation


def step_context(index: int, action: dict) -> dict:
    return redact(
        {
            "step_index": index,
            "step_id": action.get("id") or step_key(action),
            "intent": step_intent(redact(action)),
            "notes": action.get("notes", ""),
            "recovery_notes": action.get("recovery_notes", []),
            "action": {
                key: value
                for key, value in action.items()
                if key not in {"pre_state", "post_state"}
            },
            "expected_pre_state": state_summary(action.get("pre_state") or {}),
            "expected_post_state": state_summary(action.get("post_state") or {}),
        }
    )


class RecoveryMemory:
    """Append-only local hints; never edits or activates a workflow version."""

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None

    def for_step(self, action: dict, limit: int = 5) -> list[dict]:
        if not self.path or not self.path.exists():
            return []
        matches = []
        try:
            with self.path.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(entry, dict) and entry.get("step_key") == step_key(action):
                        matches.append(entry)
        except OSError:
            return []
        return matches[-limit:]

    def remember(self, action: dict, **experience: Any) -> dict | None:
        if not self.path:
            return None
        return RunJournal(str(self.path)).append(
            "verified_recovery_lesson", step_key=step_key(action), **redact(experience)
        )
