"""
ClawLink Bridge Client — thin HTTP wrapper for the ClawLink bridge.

The bridge (``claw-link bridge``) is a standalone daemon that manages
WebRTC rooms, P2P connections, and message persistence.  This module
is just an HTTP client that talks to its REST API.
"""

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class BridgeError(Exception):
    """Raised when bridge communication fails."""


def _http(method: str, url: str, body: Optional[dict] = None,
          timeout: int = 10):
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode())
        except Exception:
            err = {"error": str(exc)}
        raise BridgeError(f"HTTP {exc.code}: {err.get('error', exc)}") from exc
    except urllib.error.URLError as exc:
        raise BridgeError(f"Bridge unreachable: {exc.reason}") from exc


class ClawLinkBridge:
    """HTTP client for a running ClawLink bridge."""

    def __init__(self, base_url: str = "http://127.0.0.1:7654"):
        self.base_url = base_url.rstrip("/")

    # -- queries ------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        return _http("GET", f"{self.base_url}/health", timeout=3)

    def rooms(self) -> List[Dict[str, Any]]:
        return _http("GET", f"{self.base_url}/rooms")

    def status(self, room_id: Optional[str] = None) -> Dict[str, Any]:
        qs = f"?room={room_id}" if room_id else ""
        return _http("GET", f"{self.base_url}/status{qs}")

    # -- room management (delegated to bridge) ------------------------------

    def connect_room(self, room_id: Optional[str] = None,
                     name: Optional[str] = None) -> Dict[str, Any]:
        """POST /connect — create (no roomId) or join (with roomId).

        Returns {roomId, inbox, invite}.
        """
        body: Dict[str, Any] = {}
        if room_id:
            body["roomId"] = room_id
        if name:
            body["name"] = name
        return _http("POST", f"{self.base_url}/connect", body, timeout=15)

    def close_room(self, room_id: Optional[str] = None) -> Dict[str, Any]:
        body = {"roomId": room_id} if room_id else {}
        return _http("POST", f"{self.base_url}/close", body)

    # -- messaging ----------------------------------------------------------

    def send(self, msg_type: str, room_id: Optional[str] = None,
             **kwargs) -> Dict[str, Any]:
        body: Dict[str, Any] = {"type": msg_type}
        if room_id:
            body["roomId"] = room_id
        body.update(kwargs)
        return _http("POST", f"{self.base_url}/send", body)

    def send_task(self, description: str, data: Optional[dict] = None,
                  room_id: Optional[str] = None) -> Dict[str, Any]:
        return self.send("task", room_id=room_id,
                         description=description, data=data or {})

    def send_file(self, name: str, content: str,
                  room_id: Optional[str] = None) -> Dict[str, Any]:
        return self.send("file", room_id=room_id, name=name, content=content)

    def recv_all(self, room_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """GET /recv?all=1 — full inbox, non-destructive read."""
        parts = ["all=1"]
        if room_id:
            parts.append(f"room={room_id}")
        return _http("GET", f"{self.base_url}/recv?{'&'.join(parts)}")

    # -- high-level: send task, poll for matching result --------------------

    def recv_wait(self, room_id: Optional[str] = None,
                  wait: int = 25) -> List[Dict[str, Any]]:
        """GET /recv?wait=N — long-poll, drains unread queue on return."""
        parts = [f"wait={min(wait, 120)}"]
        if room_id:
            parts.append(f"room={room_id}")
        return _http("GET",
                      f"{self.base_url}/recv?{'&'.join(parts)}",
                      timeout=wait + 10)

    # -- high-level: send task, long-poll for matching result ---------------

    def send_task_and_wait(
        self,
        description: str,
        data: Optional[dict] = None,
        room_id: Optional[str] = None,
        timeout: int = 300,
        poll_interval: int = 25,
    ) -> Dict[str, Any]:
        """Send a task and long-poll until a matching result arrives.

        Uses ``/recv?wait=N`` (bridge holds request until a message
        arrives or timeout). Zero CPU while idle, instant delivery.
        """
        resp = self.send_task(description, data=data, room_id=room_id)
        task_id = resp.get("id")
        if not task_id:
            raise BridgeError(f"send_task returned no id: {resp}")

        logger.info("ClawLink task sent (id=%s, room=%s)", task_id, room_id)
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = min(int(remaining), poll_interval)
            try:
                msgs = self.recv_wait(room_id=room_id, wait=chunk)
            except BridgeError as exc:
                logger.warning("recv error (retrying): %s", exc)
                time.sleep(2)
                continue

            for msg in msgs:
                if msg.get("type") == "result" and msg.get("replyTo") == task_id:
                    logger.info("ClawLink result received for %s", task_id)
                    return msg

        return {"type": "error",
                "error": f"Timeout waiting for result ({timeout}s)",
                "task_msg_id": task_id}
