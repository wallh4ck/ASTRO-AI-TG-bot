"""Tool Gateway: fixed tool allowlist + JSON schema validation (PLAN §4.5).

The model can only ever invoke one of the registered tools; arguments are
validated before anything reaches the sandbox, every call gets a uuid and
is logged metadata-only (tool name, exit code, duration — never command
text or file content). Results are capped before going back to the model.
"""

from __future__ import annotations

import json
import logging
import shlex
import time
import uuid
from dataclasses import dataclass
from typing import Any

from astro_tg.sandbox.base import SandboxError
from astro_tg.sandbox.manager import SandboxManager

log = logging.getLogger(__name__)

MAX_TIMEOUT = 120.0
MAX_DEPTH = 3
MAX_LIST_LIMIT = 200
# Combined stdout+stderr cap for the model context (PLAN §4.5).
MODEL_OUTPUT_CAP = 32 * 1024


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema


TOOL_DEFS: dict[str, ToolDef] = {
    t.name: t
    for t in [
        ToolDef(
            name="shell",
            description=(
                "Run a shell command in the chat's sandbox workspace. "
                "Returns stdout, stderr and the exit code."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "cwd": {"type": "string"},
                    "timeout": {"type": "number"},
                },
                "required": ["command"],
            },
        ),
        ToolDef(
            name="read_file",
            description="Read a file (path relative to the workspace).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "limit": {"type": "number"},
                },
                "required": ["path"],
            },
        ),
        ToolDef(
            name="write_file",
            description=(
                "Write a file (path relative to the workspace). "
                "overwrite=true replaces an existing file."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "overwrite": {"type": "boolean"},
                },
                "required": ["path", "content"],
            },
        ),
        ToolDef(
            name="list_files",
            description="List files under a path (relative to the workspace).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "depth": {"type": "number"},
                    "limit": {"type": "number"},
                },
                "required": ["path"],
            },
        ),
        ToolDef(
            name="make_directory",
            description="Create a directory (path relative to the workspace).",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        ),
    ]
}


def tool_definitions() -> list[dict[str, Any]]:
    """Provider-agnostic tool definitions (converted per adapter)."""
    return [
        {"name": t.name, "description": t.description, "parameters": t.parameters}
        for t in TOOL_DEFS.values()
    ]


class ToolValidationError(SandboxError):
    """Unknown tool or invalid arguments — reported to the model as text."""


@dataclass
class ToolResult:
    call_id: str
    name: str
    output: str  # capped, model-facing text


JSON_TYPE_MAP = {"string": str, "number": (int, float), "boolean": bool, "object": dict}

EXTRA_KEYS = {"limit": lambda v: isinstance(v, (int, float)) and v > 0}


def validate_arguments(name: str, arguments: dict[str, Any]) -> None:
    """Strict allowlist validation: known tool, known args, right types."""
    tool = TOOL_DEFS.get(name)
    if tool is None:
        raise ToolValidationError(f"unknown tool: {name}")
    schema = tool.parameters
    for key in arguments:
        if key not in schema["properties"]:
            raise ToolValidationError(f"unknown argument for {name}: {key}")
    for key in schema.get("required", []):
        if key not in arguments:
            raise ToolValidationError(f"missing required argument for {name}: {key}")
    for key, value in arguments.items():
        expected = schema["properties"][key].get("type")
        if expected in JSON_TYPE_MAP and not isinstance(value, JSON_TYPE_MAP[expected]):
            raise ToolValidationError(
                f"argument {name}.{key} must be {expected}, got {type(value).__name__}"
            )
        if isinstance(value, bool) and expected == "number":
            raise ToolValidationError(f"argument {name}.{key} must be a number")


def cap_output(text: str, cap: int = MODEL_OUTPUT_CAP) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + "\n[truncated]"


class ToolGateway:
    """Dispatch validated tool calls into the SandboxManager."""

    def __init__(self, sandbox: SandboxManager) -> None:
        self.sandbox = sandbox

    async def dispatch(self, chat_id: int, name: str, arguments_json: str) -> ToolResult:
        """Validate, execute, cap and log one tool call (metadata only)."""
        call_id = str(uuid.uuid4())
        started = time.monotonic()
        try:
            arguments = json.loads(arguments_json) if arguments_json.strip() else {}
        except ValueError:
            return ToolResult(call_id, name, "error: arguments are not valid JSON")
        if not isinstance(arguments, dict):
            return ToolResult(call_id, name, "error: arguments must be a JSON object")

        try:
            validate_arguments(name, arguments)
            output = await self._execute(chat_id, name, arguments)
            status = "ok"
        except ToolValidationError as exc:
            output, status = f"error: {exc}", "invalid"
        except SandboxError as exc:
            output, status = f"error: {exc}", "sandbox-error"

        duration = time.monotonic() - started
        log.info(
            "tool call: chat=%s tool=%s call=%s status=%s duration=%.1fs",
            chat_id, name, call_id, status, duration,
        )
        return ToolResult(call_id=call_id, name=name, output=cap_output(output))

    async def _execute(self, chat_id: int, name: str, args: dict[str, Any]) -> str:
        if name == "shell":
            timeout = args.get("timeout", MAX_TIMEOUT)
            try:
                timeout = min(float(timeout), MAX_TIMEOUT)
            except (TypeError, ValueError):
                timeout = MAX_TIMEOUT
            await self.sandbox.ensure(chat_id)
            result = await self.sandbox.execute(
                chat_id, str(args["command"]), args.get("cwd"), timeout=max(timeout, 1.0)
            )
            parts = [
                f"exit_code: {result.exit_code}" + (" (timed out)" if result.timed_out else ""),
            ]
            if result.stdout:
                parts.append("stdout:\n" + result.stdout.decode(errors="replace"))
            if result.stderr:
                parts.append("stderr:\n" + result.stderr.decode(errors="replace"))
            return "\n".join(parts)
        if name == "read_file":
            await self.sandbox.ensure(chat_id)
            data = await self.sandbox.read_file(chat_id, str(args["path"]))
            limit = args.get("limit")
            if isinstance(limit, (int, float)) and limit > 0:
                data = data[: int(limit)]
            return data.decode(errors="replace")
        if name == "write_file":
            if not args.get("overwrite") and await self._exists(chat_id, str(args["path"])):
                return "error: file already exists — pass overwrite=true to replace it"
            await self.sandbox.ensure(chat_id)
            await self.sandbox.write_file(
                chat_id, str(args["path"]), str(args["content"]).encode()
            )
            return f"wrote {args['path']}"
        if name == "list_files":
            await self.sandbox.ensure(chat_id)
            depth = args.get("depth", MAX_DEPTH)
            limit = args.get("limit", MAX_LIST_LIMIT)
            try:
                depth = min(max(int(depth), 1), MAX_DEPTH)
                limit = min(max(int(limit), 1), MAX_LIST_LIMIT)
            except (TypeError, ValueError):
                depth, limit = MAX_DEPTH, MAX_LIST_LIMIT
            entries = await self.sandbox.list_files(
                chat_id, str(args["path"]), depth=depth, limit=limit
            )
            return "\n".join(entries) if entries else "(empty)"
        if name == "make_directory":
            await self.sandbox.ensure(chat_id)
            await self.sandbox.execute(chat_id, f"mkdir -p {shlex.quote(str(args['path']))}")
            return f"created {args['path']}"
        raise ToolValidationError(f"unknown tool: {name}")  # pragma: no cover - guarded above

    async def _exists(self, chat_id: int, path: str) -> bool:
        try:
            await self.sandbox.read_file(chat_id, path)
            return True
        except SandboxError:
            return False
