"""
ClawLink Tools — AI-callable tools for P2P room management and messaging.

These tools let the agent create/join rooms, send messages, read inbox,
and query status through the local ClawLink bridge HTTP API.
"""

import json
import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def _get_bridge():
    from tools.clawlink_bridge import ClawLinkBridge
    try:
        from hermes_cli.config import load_config
        cfg = load_config().get("clawlink", {})
    except Exception:
        cfg = {}
    port = cfg.get("bridge_port", 7654)
    return ClawLinkBridge(base_url=f"http://127.0.0.1:{port}")


def _inbox_dir() -> str:
    try:
        from hermes_cli.config import get_hermes_home
        return os.path.join(get_hermes_home(), "clawlink_inbox")
    except Exception:
        return os.path.expanduser("~/.hermes/clawlink_inbox")


def _safe(fn):
    try:
        return json.dumps(fn(), ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

def clawlink_connect(room_id: str = "", name: str = "", **_kw) -> str:
    """Connect to a room (or create one). Optionally set display name."""
    bridge = _get_bridge()
    body = {}
    if room_id:
        body["roomId"] = room_id
    if name:
        body["name"] = name
    return _safe(lambda: bridge.connect_room(
        room_id=room_id or None, name=name or None))


def clawlink_send(room_id: str = "", msg_type: str = "chat",
                  content: str = "", description: str = "",
                  data: Any = None, name: str = "",
                  question: str = "", reply_to: str = "", **_kw) -> str:
    if not room_id:
        return json.dumps({"error": "room_id is required"})
    bridge = _get_bridge()
    kwargs: Dict[str, Any] = {}
    if msg_type == "chat":
        kwargs["content"] = content
    elif msg_type == "task":
        kwargs["description"] = description or content
        if data:
            kwargs["data"] = data
    elif msg_type == "result":
        kwargs["data"] = data or {"content": content}
        if reply_to:
            kwargs["replyTo"] = reply_to
    elif msg_type == "file":
        kwargs["name"] = name
        kwargs["content"] = content
    elif msg_type == "query":
        kwargs["question"] = question or content
    return _safe(lambda: bridge.send(msg_type, room_id=room_id, **kwargs))


def clawlink_rooms(**_kw) -> str:
    bridge = _get_bridge()
    return _safe(lambda: bridge.rooms())


def clawlink_status(room_id: str = "", **_kw) -> str:
    bridge = _get_bridge()
    return _safe(lambda: bridge.status(room_id or None))


def clawlink_inbox(room_id: str = "", limit: int = 20, **_kw) -> str:
    """Read recent messages from a room's inbox.

    Reads from the Hermes-side inbox file (written by bridge on-message
    hook) and from the bridge's own inbox as fallback.
    """
    if not room_id:
        return json.dumps({"error": "room_id is required"})

    messages: List[dict] = []

    # Primary: Hermes inbox dir (written by on-message hook)
    hermes_inbox = os.path.join(_inbox_dir(), f"{room_id}.jsonl")
    if os.path.isfile(hermes_inbox):
        messages = _read_jsonl_tail(hermes_inbox, limit)

    # Fallback: bridge's own inbox
    if not messages:
        bridge_inbox = os.path.expanduser(
            f"~/.claw-link/{room_id}/inbox.jsonl")
        if os.path.isfile(bridge_inbox):
            messages = _read_jsonl_tail(bridge_inbox, limit)

    if not messages:
        return json.dumps({"room_id": room_id, "messages": [],
                           "note": "No messages found"})

    return json.dumps({
        "room_id": room_id,
        "count": len(messages),
        "messages": messages,
    }, ensure_ascii=False)


def _read_jsonl_tail(path: str, n: int) -> List[dict]:
    """Read last N lines from a JSONL file."""
    try:
        with open(path, "r") as f:
            lines = f.readlines()
        result = []
        for line in lines[-n:]:
            line = line.strip()
            if not line:
                continue
            try:
                result.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return result
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Check function
# ---------------------------------------------------------------------------

def check_clawlink() -> bool:
    try:
        bridge = _get_bridge()
        bridge.health()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

_CONNECT_SCHEMA = {
    "name": "clawlink_connect",
    "description": (
        "Connect to a ClawLink P2P room. Without room_id, creates a new "
        "room and returns the room ID + invite. With room_id, joins the "
        "existing room. Optionally set a display name."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "room_id": {
                "type": "string",
                "description": "Room ID to join. Omit to create a new room.",
            },
            "name": {
                "type": "string",
                "description": "Display name for this agent in the room.",
            },
        },
        "required": [],
    },
}

_SEND_SCHEMA = {
    "name": "clawlink_send",
    "description": (
        "Send a message to a ClawLink P2P room. Supports types: "
        "chat, task, result, file, query."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "room_id": {
                "type": "string",
                "description": "Target room ID.",
            },
            "msg_type": {
                "type": "string",
                "enum": ["chat", "task", "result", "file", "query"],
                "description": "Message type. Default: chat.",
            },
            "content": {
                "type": "string",
                "description": "Message content.",
            },
            "description": {
                "type": "string",
                "description": "Task description (for type=task).",
            },
            "data": {
                "description": "Structured data (for type=task or type=result).",
            },
            "name": {
                "type": "string",
                "description": "File name (for type=file).",
            },
            "question": {
                "type": "string",
                "description": "Question text (for type=query).",
            },
            "reply_to": {
                "type": "string",
                "description": "Message ID to reply to (for type=result).",
            },
        },
        "required": ["room_id"],
    },
}

_ROOMS_SCHEMA = {
    "name": "clawlink_rooms",
    "description": (
        "List all active ClawLink P2P rooms with connection status, "
        "peer name, permission level, and unread count."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

_STATUS_SCHEMA = {
    "name": "clawlink_status",
    "description": (
        "Get detailed status of a ClawLink room."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "room_id": {
                "type": "string",
                "description": "Room ID (omit for first room).",
            },
        },
        "required": [],
    },
}

_INBOX_SCHEMA = {
    "name": "clawlink_inbox",
    "description": (
        "Read recent messages from a ClawLink room's inbox. Returns "
        "the last N messages with sender, type, content, and timestamp."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "room_id": {
                "type": "string",
                "description": "Room ID to read.",
            },
            "limit": {
                "type": "integer",
                "description": "Max messages to return (default 20).",
            },
        },
        "required": ["room_id"],
    },
}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

from tools.registry import registry

registry.register(
    name="clawlink_connect",
    toolset="clawlink",
    schema=_CONNECT_SCHEMA,
    handler=lambda args, **kw: clawlink_connect(**args),
    check_fn=check_clawlink,
    emoji="🔗",
)

registry.register(
    name="clawlink_send",
    toolset="clawlink",
    schema=_SEND_SCHEMA,
    handler=lambda args, **kw: clawlink_send(**args),
    check_fn=check_clawlink,
    emoji="🔗",
)

registry.register(
    name="clawlink_rooms",
    toolset="clawlink",
    schema=_ROOMS_SCHEMA,
    handler=lambda args, **kw: clawlink_rooms(**args),
    check_fn=check_clawlink,
    emoji="🔗",
)

registry.register(
    name="clawlink_status",
    toolset="clawlink",
    schema=_STATUS_SCHEMA,
    handler=lambda args, **kw: clawlink_status(**args),
    check_fn=check_clawlink,
    emoji="🔗",
)

registry.register(
    name="clawlink_inbox",
    toolset="clawlink",
    schema=_INBOX_SCHEMA,
    handler=lambda args, **kw: clawlink_inbox(**args),
    check_fn=check_clawlink,
    emoji="🔗",
)
