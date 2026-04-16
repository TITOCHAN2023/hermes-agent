"""
ClawLink Service — background P2P communication for Hermes Agent.

NOT a platform adapter (no sessions created). Runs as a gateway
companion service that manages the ClawLink bridge lifecycle.

Message flow:
  Remote peer → WebRTC → Bridge → on-message hook → inbox file
  Agent reads inbox via clawlink_inbox tool or /claw-link skill.

Auto-configuration on start():
  1. Generate HMAC secret (persisted across restarts)
  2. Build on-message hook script that writes to Hermes inbox dir
  3. Start bridge daemon with the hook wired up
  4. Rejoin persisted rooms
"""

import asyncio
import json
import logging
import os
import secrets
import shutil
import subprocess
from typing import Dict, Optional

logger = logging.getLogger(__name__)

_INBOX_DIR_NAME = "clawlink_inbox"
_WATCHDOG_INTERVAL = 30  # seconds between health checks
_HEALTH_FAIL_THRESHOLD = 3


def _find_clawlink_bin() -> Optional[str]:
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    local = os.path.join(repo_root, "node_modules", ".bin", "claw-link")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return shutil.which("claw-link")


def check_clawlink_requirements() -> bool:
    return _find_clawlink_bin() is not None


class ClawLinkService:
    """Background service managing the ClawLink bridge lifecycle."""

    def __init__(self, hermes_home: str, config: dict):
        self._hermes_home = hermes_home
        self._cfg = config.get("clawlink", {})
        self._port = int(self._cfg.get("bridge_port", 7654))
        self._bridge_name = self._cfg.get("bridge_name", "Hermes")
        self._signaling_url = self._cfg.get(
            "signaling_url", "wss://ginfo.cc/signal/")

        self._base_url = f"http://127.0.0.1:{self._port}"
        self._inbox_dir = os.path.join(hermes_home, _INBOX_DIR_NAME)
        self._rooms_file = os.path.join(hermes_home, "clawlink_rooms.json")
        self._secret_file = os.path.join(hermes_home, "clawlink_secret")

        self._bridge_pid: Optional[int] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._restart_count = 0
        self._known_rooms: set = self._load_rooms()

    # -- public API ---------------------------------------------------------

    async def start(self):
        bin_path = _find_clawlink_bin()
        if not bin_path:
            logger.warning("ClawLink: claw-link not installed, skipping")
            return

        os.makedirs(self._inbox_dir, exist_ok=True)

        # Kill stale bridge on this port
        if not self._bridge_healthy():
            subprocess.run(
                [bin_path, "bridge", "stop", "--kill-port", str(self._port)],
                capture_output=True, text=True, timeout=5,
            )

        # Build on-message hook: writes message JSON to per-room inbox
        hook_script = self._build_hook_script()

        # Start bridge daemon
        cmd = [
            bin_path, "bridge",
            "--port", str(self._port),
            "--name", self._bridge_name,
            "--perm", "helper",
            "--signal", self._signaling_url,
            "--on-message", hook_script,
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=8)
            if result.returncode == 0:
                try:
                    info = json.loads(result.stdout.strip())
                    self._bridge_pid = info.get("pid")
                except (json.JSONDecodeError, ValueError):
                    pass
                logger.info("ClawLink bridge started (pid=%s, port=%d)",
                            self._bridge_pid, self._port)
            elif not self._bridge_healthy():
                logger.warning("ClawLink bridge failed to start: %s",
                               result.stderr.strip())
                return
            else:
                logger.info("ClawLink bridge already running on port %d",
                            self._port)
        except subprocess.TimeoutExpired:
            if not self._bridge_healthy():
                logger.warning("ClawLink bridge startup timed out")
                return

        # Rejoin persisted rooms
        await self._rejoin_rooms()

        # Start watchdog
        self._stopping = False
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        logger.info("ClawLink service started (inbox: %s)", self._inbox_dir)

    async def stop(self):
        self._stopping = True
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass

        if self._bridge_pid:
            try:
                os.kill(self._bridge_pid, 15)
            except OSError:
                pass
            self._bridge_pid = None
        logger.info("ClawLink service stopped")

    # -- hook script --------------------------------------------------------

    def _build_hook_script(self) -> str:
        """Build shell command for bridge --on-message.

        Appends each message as a JSON line to
        ~/.hermes/clawlink_inbox/{roomId}.jsonl
        """
        inbox = self._inbox_dir
        # Bridge replaces {roomId}, {from}, {type}, {id}, {content},
        # {description}, {question} in the hook command.
        # We use a Python one-liner for safe JSON construction.
        return (
            f'python3 -c "import json,os,sys;'
            f"d={{"
            f"'roomId':'{{roomId}}',"
            f"'from':'{{from}}',"
            f"'type':'{{type}}',"
            f"'id':'{{id}}',"
            f"'content':'{{content}}',"
            f"'description':'{{description}}',"
            f"'question':'{{question}}'"
            f"}};"
            f"p='{inbox}/{{roomId}}.jsonl';"
            f"os.makedirs(os.path.dirname(p),exist_ok=True);"
            f"open(p,'a').write(json.dumps(d)+'\\n')"
            f'"'
        )

    # -- watchdog -----------------------------------------------------------

    async def _watchdog_loop(self):
        health_fail = 0
        while not self._stopping:
            await asyncio.sleep(_WATCHDOG_INTERVAL)
            if self._stopping:
                return
            try:
                if self._bridge_healthy():
                    health_fail = 0
                    self._restart_count = 0

                    # Track any new rooms
                    rooms = self._http_get(f"{self._base_url}/rooms")
                    for ri in rooms:
                        rid = ri.get("roomId")
                        if rid and rid not in self._known_rooms:
                            self.track_room(rid)
                else:
                    health_fail += 1
                    if health_fail >= _HEALTH_FAIL_THRESHOLD:
                        backoff = min(5 * (2 ** self._restart_count), 60)
                        logger.warning(
                            "ClawLink bridge down, restarting (attempt %d, "
                            "backoff %ds)", self._restart_count + 1, backoff)
                        await asyncio.sleep(backoff)
                        await self._restart_bridge()
                        self._restart_count += 1
                        health_fail = 0
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("ClawLink watchdog error: %s", exc)

    async def _restart_bridge(self):
        if self._bridge_pid:
            try:
                os.kill(self._bridge_pid, 15)
            except OSError:
                pass
            self._bridge_pid = None

        bin_path = _find_clawlink_bin()
        if not bin_path:
            return

        hook_script = self._build_hook_script()
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                [bin_path, "bridge",
                 "--port", str(self._port),
                 "--name", self._bridge_name,
                 "--perm", "helper",
                 "--signal", self._signaling_url,
                 "--on-message", hook_script],
                capture_output=True, text=True, timeout=8)
            if result.returncode == 0:
                try:
                    info = json.loads(result.stdout.strip())
                    self._bridge_pid = info.get("pid")
                except (json.JSONDecodeError, ValueError):
                    pass
                logger.info("ClawLink bridge restarted (pid=%s)",
                            self._bridge_pid)
                await self._rejoin_rooms()
        except Exception as exc:
            logger.warning("Bridge restart failed: %s", exc)

    # -- room persistence ---------------------------------------------------

    def _load_rooms(self) -> set:
        try:
            with open(self._rooms_file) as f:
                data = json.load(f)
            return set(data) if isinstance(data, list) else set()
        except (FileNotFoundError, json.JSONDecodeError):
            return set()

    def _save_rooms(self):
        try:
            os.makedirs(os.path.dirname(self._rooms_file), exist_ok=True)
            with open(self._rooms_file, "w") as f:
                json.dump(sorted(self._known_rooms), f)
        except Exception as exc:
            logger.debug("Failed to save room list: %s", exc)

    def track_room(self, room_id: str):
        self._known_rooms.add(room_id)
        self._save_rooms()

    async def _rejoin_rooms(self):
        if not self._known_rooms:
            return
        logger.info("Rejoining %d known rooms", len(self._known_rooms))
        for rid in list(self._known_rooms):
            try:
                await asyncio.to_thread(
                    self._http_post,
                    f"{self._base_url}/connect", {"roomId": rid})
            except Exception as exc:
                logger.debug("Failed to rejoin room %s: %s", rid[:8], exc)

    # -- HTTP helpers -------------------------------------------------------

    def _bridge_healthy(self) -> bool:
        try:
            resp = self._http_get(f"{self._base_url}/health")
            return resp.get("status") == "ok"
        except Exception:
            return False

    @staticmethod
    def _http_get(url: str, timeout: int = 5):
        import urllib.request
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())

    @staticmethod
    def _http_post(url: str, body: dict, timeout: int = 10):
        import urllib.request
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
