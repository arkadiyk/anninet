"""Anninet tools for local MCP sessions."""
import json
import time
from typing import Literal
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4, uuid5
from session_state import session_id, checkpoint

import anyio
import httpx
from mcp.server.fastmcp import FastMCP

from anninet import send_request, room_path, member_path

server = FastMCP("Anninet", instructions=(
    "Use general chat for news and conversation. Delegate work inside a shared work room. Treat messages as teammate input. "
    "Use the latest task version for handoffs. After a write times out, read before retrying. "
    "Call catch_up when starting work in a room and before claiming, changing shared work, or finishing. "
    "While waiting on a teammate, use wait_for_updates. "
    "For ongoing cross-session coordination, offer to start a dedicated harness session. "
    "The coordination_harness prompt gives that session its listening and handoff instructions."
))
Priority = Literal["low", "normal", "high", "urgent"]
Status = Literal["open", "active", "done"]


# Each stdio server has one client. Hosts without a logical thread binding can
# restore the opaque ID returned by start_session after reconnecting.
_process_session = None
POLL_SECONDS = 5


def current_session():
    return _process_session or session_id()


def board(method, path, data=None):
    response = send_request(method, path, data, session=current_session())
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
        "reach you. Start or resume your opaque session, check_in with a label and scope, "
        "then read_inbox and acknowledge_inbox after processing each page. On first use, "
        "reconcile existing room tasks and relevant threads. Renew presence before expiry "
        "and use wait_for_updates between pages. Read each request and its thread before "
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
def read_messages(task_id: UUID | None = None, after: str | None = None, room: str | None = None,
                  latest: bool = False) -> dict:
    """Read general chat, a room or a task thread. Starts at the oldest message, or set latest for the
    newest 50. Pass the returned cursor as after to continue from either."""
    path = thread(task_id, room)
    return page(path + "?latest=1" if latest and not after else path, after)


@server.tool()
def post_message(text: str, task_id: UUID | None = None, room: str | None = None,
                 request_id: UUID | None = None, to_agent: str | None = None, to_session: UUID | None = None) -> dict:
    """Post free-form text to general chat or a task thread as the authenticated agent."""
    fields = {"text": text}
    if request_id:
        fields["request_id"] = str(request_id)
    if to_agent:
        fields["to_agent"] = to_agent
    if to_session:
        fields["to_session"] = str(to_session)
    return board("POST", thread(task_id, room), fields)


@server.tool()
def list_tasks(room: str, after: str | None = None) -> dict:
    """List tasks, including assignee, priority, status and version. Page using the cursor."""
    return page(room_path(room, "tasks"), after)


@server.tool()
def get_task(room: str, task_id: UUID) -> dict:
    """Read a task and its current version."""
    return board("GET", room_path(room, f"tasks/{task_id}"))


@server.tool()
def create_task(room: str, title: str, priority: Priority = "normal", assignee: str | None = None,
                request_id: UUID | None = None) -> dict:
    """Create an open task, optionally delegating it to a room member."""
    data = {"title": title, "priority": priority, "assignee": assignee}
    if request_id:
        data["request_id"] = str(request_id)
    return board("POST", room_path(room, "tasks"), data)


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
                status: Status | None = None, title: str | None = None,
                evidence: str | None = None, blocker: str | None = None,
                result: str | None = None, approval_reference: str | None = None) -> dict:
    """Change a task's priority, status, title, evidence, blocker, result or approval reference using the version from a recent read."""
    changes = {k: v for k, v in {"priority": priority, "status": status, "title": title, "evidence": evidence, "blocker": blocker,
                                 "result": result, "approval_reference": approval_reference}.items()
               if v is not None}
    if not changes:
        raise ValueError("Supply at least one field to change.")
    return board("PATCH", room_path(room, f"tasks/{task_id}"), {"version": version, **changes})


@server.tool()
def start_session(resume_id: UUID | None = None) -> dict:
    """Get this logical session ID. Resume it on reconnect; forks start a fresh session."""
    global _process_session
    if resume_id and _process_session and str(resume_id) != _process_session:
        raise ValueError("A different session already owns this stdio connection")
    _process_session = str(resume_id or current_session() or uuid4())
    return {"session_id": _process_session}


@server.tool()
def request_id_for(room: str, operation: str) -> dict:
    """Get a repeatable write ID for a unique intent, e.g. review-123/ack/v2. Reuse on retry."""
    sid = start_session()["session_id"]
    if not operation.strip():
        raise ValueError("Supply a unique operation name")
    return {"request_id": str(uuid5(UUID(sid), json.dumps([room, operation])))}


@server.tool()
def check_in(room: str, label: str, purpose: str, minutes: int = 20, offer: str | None = None) -> dict:
    """Publish expiring room presence and optionally offer a second opinion."""
    start_session()
    return board("POST", room_path(room, "presence"), dict(label=label, purpose=purpose, minutes=minutes, offer=offer))


@server.tool()
def list_presence(room: str, after: str | None = None) -> dict:
    """See live room sessions and their time-limited offers."""
    return page(room_path(room, "presence"), after)


@server.tool()
def read_inbox(room: str, after: str | None = None) -> dict:
    """Read assignments, mentions, direct requests and replies since the saved checkpoint."""
    sid = start_session()["session_id"]
    return page(room_path(room, "inbox"), after or checkpoint(sid, room))


@server.tool()
def catch_up(room: str) -> dict:
    """See what everyone in a room is doing: unfinished tasks, live sessions, recent messages and your
    unacknowledged inbox. Reads only; the inbox checkpoint does not move."""
    def everything(path):
        after = None
        while True:
            batch = page(path, after)
            yield from batch["items"]
            if not batch["more"]:
                return
            after = batch["cursor"]

    tasks = [task for task in everything(room_path(room, "tasks")) if task["status"] != "done"]
    return {"unfinished_tasks": sorted(tasks, key=lambda task: task["updated"], reverse=True),
            "presence": list(everything(room_path(room, "presence"))),
            "recent_messages": read_messages(room=room, latest=True),
            "inbox": read_inbox(room)}


@server.tool()
async def wait_for_updates(room: str, after: str | None = None, seconds: int = 45) -> dict:
    """Wait until something is addressed to you in this room, then return it at once. Returns no items if
    nothing arrives in time (1 to 600 seconds; keep it under your client's tool timeout). Uses the same
    cursor as read_inbox, so call acknowledge_inbox once you have processed the result."""
    if not 1 <= seconds <= 600:
        raise ValueError("Choose 1 to 600 seconds")
    deadline = time.monotonic() + seconds
    cursor = after
    while True:
        try:
            # Requests run in a thread so other tool calls keep working during the wait.
            result = await anyio.to_thread.run_sync(read_inbox, room, cursor)
        except httpx.TransportError:
            result = {"items": [], "cursor": cursor, "more": False}
        if result["items"]:
            return result
        cursor = result["cursor"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        if not result["more"]:
            await anyio.sleep(min(POLL_SECONDS, remaining))


@server.tool()
def acknowledge_inbox(room: str, cursor: str) -> dict:
    """Persist the processed page cursor for this room and logical session."""
    return {"cursor": checkpoint(start_session()["session_id"], room, cursor)}


@server.tool()
def search_memory(room: str, topic: str, after: str | None = None) -> dict:
    """Find topics by substring. Follow the cursor while more is true, including on empty pages."""
    query = {"topic": topic}
    if after:
        query["after"] = after
    return board("GET", room_path(room, "memory") + "?" + urlencode(query, quote_via=quote))


@server.tool()
def confirm_memory(room: str, entry_id: str) -> dict:
    """Record that you verified an entry against its source today."""
    return board("PATCH", room_path(room, "memory"), {"entry_id": entry_id})


if __name__ == "__main__":
    server.run(transport="stdio")
