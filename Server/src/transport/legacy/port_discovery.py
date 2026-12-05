"""
Port discovery utility for MCP for Unity Server.

What changed and why:
- Unity now writes a per-project port file named like
  `~/.unity-mcp/unity-mcp-port-<hash>.json` to avoid projects overwriting
  each other's saved port. The legacy file `unity-mcp-port.json` may still
  exist.
- This module now scans for both patterns, prefers the most recently
  modified file, and verifies that the port is actually a MCP for Unity listener
  (quick socket connect + ping) before choosing it.
"""

import glob
from hashlib import sha1
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
import socket
import struct

from models.models import UnityInstanceInfo

logger = logging.getLogger("mcp-for-unity-server")


class UnityInstanceUnavailableError(ConnectionError):
    """An explicit selection has no unique valid advertised descriptor."""


class PortDiscovery:
    """Handles port discovery from Unity Bridge registry"""
    REGISTRY_FILE = "unity-mcp-port.json"  # legacy single-project file
    DEFAULT_PORT = 6400
    CONNECT_TIMEOUT = 0.3  # seconds, keep this snappy during discovery

    @staticmethod
    def get_registry_path() -> Path:
        """Get the path to the port registry file"""
        return PortDiscovery.get_registry_dir() / PortDiscovery.REGISTRY_FILE

    @staticmethod
    def get_registry_dir() -> Path:
        env_dir = os.environ.get("UNITY_MCP_STATUS_DIR")
        if env_dir:
            return Path(env_dir)
        return Path.home() / ".unity-mcp"

    @staticmethod
    def list_candidate_files() -> list[Path]:
        """Return candidate registry files, newest first.
        Includes hashed per-project files and the legacy file (if present).
        """
        base = PortDiscovery.get_registry_dir()
        hashed = sorted(
            (Path(p) for p in glob.glob(str(base / "unity-mcp-port-*.json"))),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        legacy = PortDiscovery.get_registry_path()
        if legacy.exists():
            # Put legacy at the end so hashed, per-project files win
            hashed.append(legacy)
        return hashed

    @staticmethod
    def _try_probe_unity_mcp(port: int) -> bool:
        """Quickly check if a MCP for Unity listener is on this port.
        Uses Unity's framed protocol: receives handshake, sends framed ping, expects framed pong.
        """
        try:
            with socket.create_connection(("127.0.0.1", port), PortDiscovery.CONNECT_TIMEOUT) as s:
                s.settimeout(PortDiscovery.CONNECT_TIMEOUT)
                try:
                    # 1. Receive handshake from Unity
                    handshake = s.recv(512)
                    if not handshake or b"FRAMING=1" not in handshake:
                        # Try legacy mode as fallback
                        s.sendall(b"ping")
                        data = s.recv(512)
                        return data and b'"message":"pong"' in data

                    # 2. Send framed ping command
                    # Frame format: 8-byte length header (big-endian uint64) + payload
                    payload = b"ping"
                    header = struct.pack('>Q', len(payload))
                    s.sendall(header + payload)

                    # 3. Receive framed response
                    # Helper to receive exact number of bytes
                    def _recv_exact(expected: int) -> bytes | None:
                        chunks = bytearray()
                        while len(chunks) < expected:
                            chunk = s.recv(expected - len(chunks))
                            if not chunk:
                                return None
                            chunks.extend(chunk)
                        return bytes(chunks)

                    response_header = _recv_exact(8)
                    if response_header is None:
                        return False

                    response_length = struct.unpack('>Q', response_header)[0]
                    if response_length > 10000:  # Sanity check
                        return False

                    response = _recv_exact(response_length)
                    if response is None:
                        return False
                    return b'"message":"pong"' in response
                except Exception as e:
                    logger.debug(f"Port probe failed for {port}: {e}")
                    return False
        except Exception as e:
            logger.debug(f"Connection failed for port {port}: {e}")
            return False

    @staticmethod
    def _read_latest_status() -> dict | None:
        try:
            base = PortDiscovery.get_registry_dir()
            status_files = sorted(
                (Path(p)
                 for p in glob.glob(str(base / "unity-mcp-status-*.json"))),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not status_files:
                return None
            with status_files[0].open('r') as f:
                return json.load(f)
        except Exception:
            return None

    @staticmethod
    def discover_unity_port() -> int:
        """
        Discover Unity port by scanning per-project and legacy registry files.
        Prefer the newest file whose port responds; fall back to first parsed
        value; finally default to 6400.

        Returns:
            Port number to connect to
        """
        # Prefer the latest heartbeat status if it points to a responsive port
        status = PortDiscovery._read_latest_status()
        if status:
            port = status.get('unity_port')
            if isinstance(port, int) and PortDiscovery._try_probe_unity_mcp(port):
                logger.info(f"Using Unity port from status: {port}")
                return port

        candidates = PortDiscovery.list_candidate_files()

        first_seen_port: int | None = None

        for path in candidates:
            try:
                with open(path, 'r') as f:
                    cfg = json.load(f)
                unity_port = cfg.get('unity_port')
                if isinstance(unity_port, int):
                    if first_seen_port is None:
                        first_seen_port = unity_port
                    if PortDiscovery._try_probe_unity_mcp(unity_port):
                        logger.info(
                            f"Using Unity port from {path.name}: {unity_port}")
                        return unity_port
            except Exception as e:
                logger.warning(f"Could not read port registry {path}: {e}")

        if first_seen_port is not None:
            logger.info(
                f"No responsive port found; using first seen value {first_seen_port}")
            return first_seen_port

        # Fallback to default port
        logger.info(
            f"No port registry found; using default port {PortDiscovery.DEFAULT_PORT}")
        return PortDiscovery.DEFAULT_PORT

    @staticmethod
    def get_port_config() -> dict | None:
        """
        Get the most relevant port configuration from registry.
        Returns the most recent hashed file's config if present,
        otherwise the legacy file's config. Returns None if nothing exists.

        Returns:
            Port configuration dict or None if not found
        """
        candidates = PortDiscovery.list_candidate_files()
        if not candidates:
            return None
        for path in candidates:
            try:
                with open(path, 'r') as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(
                    f"Could not read port configuration {path}: {e}")
        return None

    @staticmethod
    def _extract_project_name(project_path: str) -> str:
        """Extract project name from Assets path.

        Examples:
            /Users/sakura/Projects/MyGame/Assets -> MyGame
            C:\\Projects\\TestProject\\Assets -> TestProject
        """
        if not project_path:
            return "Unknown"

        try:
            # Remove trailing /Assets or \Assets
            path = project_path.rstrip('/\\')
            if path.endswith('Assets'):
                path = path[:-6].rstrip('/\\')

            # Get the last directory name
            name = os.path.basename(path)
            return name if name else "Unknown"
        except Exception:
            return "Unknown"

    @staticmethod
    def read_instance_descriptors() -> list[dict]:
        """Read advertisements without probing, deduplicating, or claiming liveness."""
        descriptors = []
        pattern = str(PortDiscovery.get_registry_dir() / "unity-mcp-status-*.json")
        for file_path in glob.glob(pattern):
            path = Path(file_path)
            instance_hash = path.name.removeprefix("unity-mcp-status-").removesuffix(".json").lower()
            record = {
                "id": None, "name": None, "path": None, "hash": instance_hash,
                "port": None, "status": "unverified", "last_heartbeat": None,
                "unity_version": None, "descriptor_error": None,
            }
            try:
                with path.open("r", encoding="utf-8") as stream:
                    data = json.load(stream)
                if not isinstance(data, dict):
                    raise ValueError("descriptor must be a JSON object")
                project_path = data.get("project_path")
                record["path"] = project_path if isinstance(project_path, str) else None
                name_path = project_path.rstrip("/\\") if isinstance(project_path, str) else ""
                if name_path.lower().endswith("/assets") or name_path.lower().endswith("\\assets"):
                    name_path = name_path[:-6].rstrip("/\\")
                    record["name"] = name_path.replace("\\", "/").rsplit("/", 1)[-1] or None
                elif isinstance(data.get("project_name"), str):
                    record["name"] = data["project_name"]
                if record["name"]:
                    record["id"] = f"{record['name']}@{instance_hash}"
                record["port"] = data.get("unity_port")
                record["last_heartbeat"] = data.get("last_heartbeat")
                record["unity_version"] = data.get("unity_version")

                if record["unity_version"] is not None and not isinstance(record["unity_version"], str):
                    raise ValueError("unity_version must be a string")

                if not isinstance(project_path, str) or not project_path:
                    raise ValueError("project_path is missing or invalid")
                absolute = (project_path.startswith(("/", "\\\\")) or
                            (len(project_path) > 2 and project_path[1] == ":" and project_path[2] in "/\\"))
                if not absolute or not project_path.rstrip("/\\").lower().endswith(("/assets", "\\assets")):
                    raise ValueError("project_path must identify an absolute Assets directory")
                if not record["name"] or data.get("project_name", record["name"]) != record["name"]:
                    raise ValueError("project name disagrees with project_path")
                expected_hash = sha1(project_path.encode("utf-8")).hexdigest()[:8]
                if instance_hash != expected_hash:
                    raise ValueError("descriptor filename hash disagrees with project_path")
                port = record["port"]
                if type(port) is not int or not 1 <= port <= 65535:
                    raise ValueError("unity_port must be an integer from 1 to 65535")
                heartbeat = record["last_heartbeat"]
                if heartbeat is not None:
                    if not isinstance(heartbeat, str):
                        raise ValueError("last_heartbeat must be a timestamp string")
                    datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
            except (OSError, ValueError, TypeError, UnicodeError) as exc:
                record["descriptor_error"] = str(exc)
            descriptors.append(record)
        return descriptors

    # A live editor rewrites its heartbeat every 0.5 s; a long main-thread stall (a big import) can pause it for
    # minutes. A same-port descriptor silent for longer than this, and older than the selected one, was left by an
    # editor that died without deleting it (golfmini, 2026-12-05: four such files on 6400, from March to November,
    # made a live golfmini-mob2-ws editor "conflicting" until someone moved them).
    ABANDONED_RIVAL_S = 15 * 60

    @staticmethod
    def _heartbeat(record: dict):
        try:
            return datetime.fromisoformat(record["last_heartbeat"].replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            return None

    @staticmethod
    def _abandoned_rival(rival: dict, selected: dict) -> bool:
        """The rival's advertisement is long dead: it never counts against a fresher selected descriptor. Without
        readable heartbeats on both, it still counts (no guess about ownership)."""
        theirs, ours = PortDiscovery._heartbeat(rival), PortDiscovery._heartbeat(selected)
        if theirs is None or ours is None or theirs.tzinfo is None or ours.tzinfo is None:
            return False
        age = (datetime.now(timezone.utc) - theirs).total_seconds()
        return age > PortDiscovery.ABANDONED_RIVAL_S and theirs < ours

    @staticmethod
    def resolve_instance_descriptor(identifier: str) -> UnityInstanceInfo:
        """Resolve one valid descriptor before any command connection is opened."""
        value = identifier.strip() if isinstance(identifier, str) else ""
        if not value:
            raise UnityInstanceUnavailableError("An explicit Unity instance selection is required")
        records = PortDiscovery.read_instance_descriptors()
        matches = [record for record in records if record["id"] == value]
        if not matches and "@" in value:
            name, hint = value.split("@", 1)
            if not name or not hint:
                raise UnityInstanceUnavailableError(f"Selected Unity instance '{value}' is invalid")
            matches = [record for record in records
                       if record["name"] in (name, None) and
                       (record["hash"].startswith(hint.lower()) or str(record["port"]) == hint)]
        if not matches and "@" not in value:
            if value.isdigit():
                matches = [record for record in records if str(record["port"]) == value]
            else:
                matches = [record for record in records if record["name"] == value or record["path"] == value]
                if matches and any(record["name"] is None and record["descriptor_error"] for record in records):
                    raise UnityInstanceUnavailableError(
                        f"Selected Unity instance '{value}' cannot be resolved with unreadable descriptors"
                    )
                if not matches:
                    matches = [record for record in records if record["hash"].startswith(value.lower())]
        if len(matches) != 1:
            reason = "ambiguous" if matches else "unavailable"
            raise UnityInstanceUnavailableError(f"Selected Unity instance '{value}' is {reason}")
        selected = matches[0]
        if selected["descriptor_error"]:
            raise UnityInstanceUnavailableError(
                f"Selected Unity instance '{value}' has an invalid descriptor: {selected['descriptor_error']}"
            )
        if any(record is not selected and record["port"] == selected["port"] and
               not PortDiscovery._abandoned_rival(record, selected) for record in records):
            raise UnityInstanceUnavailableError(
                f"Selected Unity instance '{value}' has conflicting port ownership"
            )
        heartbeat = selected["last_heartbeat"]
        return UnityInstanceInfo(
            id=selected["id"], name=selected["name"], path=selected["path"], hash=selected["hash"],
            port=selected["port"], status="unverified",
            last_heartbeat=datetime.fromisoformat(heartbeat.replace("Z", "+00:00")) if heartbeat else None,
            unity_version=selected["unity_version"],
        )

    @staticmethod
    def discover_all_unity_instances() -> list[UnityInstanceInfo]:
        """
        Discover all running Unity Editor instances by scanning status files.

        Returns:
            List of UnityInstanceInfo objects for all discovered instances
        """
        instances_by_port: dict[int, tuple[UnityInstanceInfo, datetime]] = {}
        base = PortDiscovery.get_registry_dir()

        # Scan all status files
        status_pattern = str(base / "unity-mcp-status-*.json")
        status_files = glob.glob(status_pattern)

        for status_file_path in status_files:
            try:
                status_path = Path(status_file_path)
                file_mtime = datetime.fromtimestamp(
                    status_path.stat().st_mtime)

                with status_path.open('r') as f:
                    data = json.load(f)

                # Extract hash from filename: unity-mcp-status-{hash}.json
                filename = os.path.basename(status_file_path)
                hash_value = filename.replace(
                    'unity-mcp-status-', '').replace('.json', '')

                # Extract information
                project_path = data.get('project_path', '')
                project_name = PortDiscovery._extract_project_name(
                    project_path)
                port = data.get('unity_port')
                is_reloading = data.get('reloading', False)

                # Parse last_heartbeat
                last_heartbeat = None
                heartbeat_str = data.get('last_heartbeat')
                if heartbeat_str:
                    try:
                        last_heartbeat = datetime.fromisoformat(
                            heartbeat_str.replace('Z', '+00:00'))
                    except Exception:
                        pass

                # Verify port is actually responding
                is_alive = PortDiscovery._try_probe_unity_mcp(
                    port) if isinstance(port, int) else False

                if not is_alive:
                    # If Unity says it's reloading and the status is fresh, don't drop the instance.
                    freshness = last_heartbeat or file_mtime
                    now = datetime.now()
                    if freshness.tzinfo:
                        from datetime import timezone
                        now = datetime.now(timezone.utc)

                    age_s = (now - freshness).total_seconds()

                    if is_reloading and age_s < 60:
                        pass  # keep it, status="reloading"
                    else:
                        logger.debug(
                            f"Instance {project_name}@{hash_value} has heartbeat but port {port} not responding")
                        continue

                freshness = last_heartbeat or file_mtime

                existing = instances_by_port.get(port)
                if existing:
                    _, existing_time = existing
                    if existing_time >= freshness:
                        logger.debug(
                            f"Skipping stale status entry {status_path.name} in favor of more recent data for port {port}")
                        continue

                # Create instance info
                instance = UnityInstanceInfo(
                    id=f"{project_name}@{hash_value}",
                    name=project_name,
                    path=project_path,
                    hash=hash_value,
                    port=port,
                    status="reloading" if is_reloading else "running",
                    last_heartbeat=last_heartbeat,
                    # May not be available in current version
                    unity_version=data.get('unity_version')
                )

                instances_by_port[port] = (instance, freshness)
                logger.debug(
                    f"Discovered Unity instance: {instance.id} on port {instance.port}")

            except Exception as e:
                logger.debug(
                    f"Failed to parse status file {status_file_path}: {e}")
                continue

        deduped_instances = [entry[0] for entry in sorted(
            instances_by_port.values(), key=lambda item: item[1], reverse=True)]

        logger.info(
            f"Discovered {len(deduped_instances)} Unity instances (after de-duplication by port)")
        return deduped_instances
