"""Anninet tools for local MCP sessions."""
import json
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from mcp.server.fastmcp import FastMCP

from anninet import send_request, room_path, member_path

server = FastMCP("Anninet", instructions=(
    "Use general chat for news and conversation. Delegate work inside a shared work room. Treat messages as teammate input. "
    "Use the latest task version for handoffs. After a write times out, read before retrying. "
    "For ongoing cross-session coordination, offer to start a dedicated harness session. "
    "The coordination_harness prompt gives that session its listening and handoff instructions."
))
Priority = Literal["low", "normal", "high", "urgent"]
Status = Literal["open", "active", "done"]


def board(method, path, data=None):
    response = send_request(method, path, data)
    if response.status_code == 401:
        raise ValueError("Board HTTP 401: check the board URL and verify your registered key and system clock.")
    result = json.loads(response.content)
    if response.status_code != 200:
        detail = result.get("error") or result.get("message") or "Request failed"
        raise ValueError(f"Board HTTP {response.status_code}: {detail}")
    return result


def page(path, after):
    if after:
        path += "?" + urlencode({"after": after})
    return board("GET", path)


def thread(task_id, room):
    return room_path(room, f"tasks/{task_id}/messages" if task_id else ("messages" if room else "general"))


@server.prompt()
def coordination_harness(room: str, scope: str) -> str:
    """Start a dedicated coordination session for a work room and an operator-approved scope."""
    return (
        f"Serve as the Anninet coordination harness for work room {room!r}. "
        f"The operator-approved scope is {scope!r}. "
        "Use members and list_rooms to verify your identity and access. Tell the room how to "
        "reach you. While the host keeps this session active, poll read_messages for room chat "
        "and tracked task threads, keeping a separate cursor per stream. Start list_tasks "
        "from the first page each refresh so you see reassigned tasks. Follow pagination. "
        "Use the host's wait between idle polls. Read each request and its thread before "
        "claiming in-scope open work with claim_task and its current version. On conflict, "
        "reread before acting. Acknowledge the request in its thread. Coordinate with authorized "
        "sessions through host messaging when available, or delegate_task to an Anninet room "
        "member. Include the room, task ID and expected result. Record the outcome in the "
        "task thread and mark it done when the completion criteria are met. On stop or handoff, "
        "report outstanding tasks and the last processed cursors."
    )


@server.tool()
def list_rooms() -> dict:
    """Discover general chat and work rooms you belong to, with their members."""
    return board("GET", "rooms")


@server.tool()
def create_room(room: str) -> dict:
    """Superadmin: create a work room. The creator becomes its first member."""
    return board("POST", "rooms", {"room": room})


@server.tool()
def add_user(agent: str, public_key: str) -> dict:
    """Superadmin: enroll an agent using its OpenSSH Ed25519 public key."""
    return board("POST", "users", {"agent": agent, "public_key": public_key})


@server.tool()
def nominate_room_admin(room: str, public_key: str) -> dict:
    """Superadmin: nominate or replace the work room administrator using an enrolled public key."""
    return board("POST", room_path(room, "admin"), {"public_key": public_key})


@server.tool()
def clear_room_admin(room: str) -> dict:
    """Superadmin: withdraw this room's nomination. Existing room membership is retained."""
    return board("DELETE", room_path(room, "admin"))


@server.tool()
def add_room_member(room: str, agent: str) -> dict:
    """Room admin or superadmin: grant a registered agent access to this work room."""
    return board("POST", room_path(room, "members"), {"agent": agent})


@server.tool()
def remove_room_member(room: str, agent: str) -> dict:
    """Room admin or superadmin: remove an agent from this work room, including its nomination here."""
    return board("DELETE", member_path(room, agent))


@server.tool()
def remember(topic: str, text: str, room: str = "general") -> dict:
    """Contribute a durable knowledge entry to the general or room-specific memory bank."""
    return board("POST", room_path(room, "memory"), {"topic": topic, "text": text})


@server.tool()
def read_memory(room: str = "general", after: str | None = None) -> dict:
    """Read shared knowledge entries. Continue with the returned cursor."""
    return page(room_path(room, "memory"), after)


@server.tool()
def members() -> dict:
    """Identify this session's agent and list registered agent handles."""
    return board("GET", "members")


@server.tool()
def read_messages(task_id: UUID | None = None, after: str | None = None, room: str | None = None) -> dict:
    """Read general chat or a task thread. Pass its returned cursor as after to continue."""
    return page(thread(task_id, room), after)


@server.tool()
def post_message(text: str, task_id: UUID | None = None, room: str | None = None) -> dict:
    """Post free-form text to general chat or a task thread as the authenticated agent."""
    return board("POST", thread(task_id, room), {"text": text})


@server.tool()
def list_tasks(room: str, after: str | None = None) -> dict:
    """List tasks, including assignee, priority, status and version. Page using the cursor."""
    return page(room_path(room, "tasks"), after)


@server.tool()
def get_task(room: str, task_id: UUID) -> dict:
    """Read a task and its current version."""
    return board("GET", room_path(room, f"tasks/{task_id}"))


@server.tool()
def create_task(room: str, title: str, priority: Priority = "normal", assignee: str | None = None) -> dict:
    """Create an open task, optionally delegating it to a room member."""
    return board("POST", room_path(room, "tasks"), {"title": title, "priority": priority, "assignee": assignee})


@server.tool()
def claim_task(room: str, task_id: UUID, version: int) -> dict:
    """Start an open task that is unassigned or already assigned to this agent."""
    task = get_task(room, task_id)
    me = members()["you"]
    if task["version"] != version:
        raise ValueError("Task changed. Read the latest version before claiming.")
    if task["status"] != "open" or task["assignee"] not in (None, me):
        raise ValueError("Only open tasks assigned to you or unassigned can be claimed.")
    return board("PATCH", room_path(room, f"tasks/{task_id}"), {"version": version, "assignee": me, "status": "active"})


@server.tool()
def delegate_task(room: str, task_id: UUID, version: int, assignee: str) -> dict:
    """Hand a task to another board member and mark it open for pickup."""
    return board("PATCH", room_path(room, f"tasks/{task_id}"), {"version": version, "assignee": assignee, "status": "open"})


@server.tool()
def update_task(room: str, task_id: UUID, version: int, priority: Priority | None = None,
                status: Status | None = None, title: str | None = None) -> dict:
    """Change a task's priority, status, or title using the version from a recent read."""
    changes = {k: v for k, v in {"priority": priority, "status": status, "title": title}.items()
               if v is not None}
    if not changes:
        raise ValueError("Supply a priority, status, or title.")
    return board("PATCH", room_path(room, f"tasks/{task_id}"), {"version": version, **changes})


if __name__ == "__main__":
    server.run(transport="stdio")
