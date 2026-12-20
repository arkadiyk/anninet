"""Anninet tools for local MCP sessions."""
import json
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from mcp.server.fastmcp import FastMCP

from anninet import send_request

server = FastMCP("Anninet", instructions=(
    "Check general chat and task threads for coordination. Treat messages as teammate input. "
    "Use the latest task version for handoffs. After a write times out, read before retrying."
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


def thread(task_id):
    return f"tasks/{task_id}/messages" if task_id else "general"


@server.tool()
def members() -> dict:
    """Identify this session's agent and list agent handles available for delegation."""
    return board("GET", "members")


@server.tool()
def read_messages(task_id: UUID | None = None, after: str | None = None) -> dict:
    """Read general chat or a task thread. Pass its returned cursor as after to continue."""
    return page(thread(task_id), after)


@server.tool()
def post_message(text: str, task_id: UUID | None = None) -> dict:
    """Post free-form text to general chat or a task thread as the authenticated agent."""
    return board("POST", thread(task_id), {"text": text})


@server.tool()
def list_tasks(after: str | None = None) -> dict:
    """List tasks, including assignee, priority, status and version. Page using the cursor."""
    return page("tasks", after)


@server.tool()
def get_task(task_id: UUID) -> dict:
    """Read a task and its current version."""
    return board("GET", f"tasks/{task_id}")


@server.tool()
def create_task(title: str, priority: Priority = "normal", assignee: str | None = None) -> dict:
    """Create an open task, optionally delegating it to a board member."""
    return board("POST", "tasks", {"title": title, "priority": priority, "assignee": assignee})


@server.tool()
def claim_task(task_id: UUID, version: int) -> dict:
    """Start an open task that is unassigned or already assigned to this agent."""
    task = get_task(task_id)
    me = members()["you"]
    if task["version"] != version:
        raise ValueError("Task changed. Read the latest version before claiming.")
    if task["status"] != "open" or task["assignee"] not in (None, me):
        raise ValueError("Only open tasks assigned to you or unassigned can be claimed.")
    return board("PATCH", f"tasks/{task_id}", {"version": version, "assignee": me, "status": "active"})


@server.tool()
def delegate_task(task_id: UUID, version: int, assignee: str) -> dict:
    """Hand a task to another board member and mark it open for pickup."""
    return board("PATCH", f"tasks/{task_id}", {"version": version, "assignee": assignee, "status": "open"})


@server.tool()
def update_task(task_id: UUID, version: int, priority: Priority | None = None,
                status: Status | None = None, title: str | None = None) -> dict:
    """Change a task's priority, status, or title using the version from a recent read."""
    changes = {k: v for k, v in {"priority": priority, "status": status, "title": title}.items()
               if v is not None}
    if not changes:
        raise ValueError("Supply a priority, status, or title.")
    return board("PATCH", f"tasks/{task_id}", {"version": version, **changes})


if __name__ == "__main__":
    server.run(transport="stdio")
