"""AgentLoop: the per-chat answer flow (PLAN §4.1).

Flow per user message: spinner placeholder (animated star prefix while the
model thinks) → provider stream → tool calls dispatched through the Tool
Gateway into the sandbox, results fed back (max 20 iterations, 10 min) →
buffered answer → placeholder deleted → final message with the
<blockquote> footer → messages saved to history.
One generation per chat; /cancel aborts the asyncio task.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from collections import Counter
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from astro_tg.bot.cleanup import MAX_MESSAGE_LEN, send_tracked, split_with_footer, wipe_chat
from astro_tg.bot.mascot import session_start_message
from astro_tg.bot.spinner import STAR_FRAMES, random_spinner
from astro_tg.config import Config
from astro_tg.providers.base import ChatRequest, ProviderError, Usage
from astro_tg.providers.service import ProviderService
from astro_tg.sandbox.base import SandboxError
from astro_tg.storage.sessions import Session, SessionStore
from astro_tg.tools.gateway import ToolGateway, tool_definitions

log = logging.getLogger(__name__)

# Frame period for the placeholder animation: 1s keeps Telegram edit limits happy.
ANIMATION_PERIOD = 1.0

SYSTEM_PROMPT = "You are ASTRO, an agent inside ASTRO TG. Be concise and precise."

COMPACT_PROMPT = (
    "Summarize the conversation compactly, preserving key facts, decisions, "
    "file references and what the tools did (which files and commands were "
    "touched and with what outcome)"
)

INIT_PROMPT = (
    "Explore the workspace: list the files, read the key ones, then write "
    "ASTRO.md at the workspace root summarizing this project — purpose, "
    "structure, conventions and how to run things. Keep it under 200 lines."
)

# Tool-loop limits (PLAN §4.1): 20 model→tools iterations, 10 minutes total.
MAX_TOOL_ITERATIONS = 20
MAX_LOOP_SECONDS = 600.0
ASTRO_MD_CAP = 16 * 1024
# Friendly cap message (PLAN §13/§15 Phase 6): iteration and time caps share it.
LOOP_LIMIT_NOTE = (
    "\nstopped: reached the tool-call limit — try a more specific request "
    "or ask me to continue"
)
TOOL_DIGEST_CAP = 400

NOT_CONNECTED_HINT = "not connected — /login and /models"
ALREADY_WORKING = "already working — /cancel to abort"
TOO_BUSY = "busy — try again shortly"


def format_tokens_per_second(usage: Usage | None, duration: float) -> str | None:
    """Average generation speed, 1 decimal (integer once >= 10 t/s); None w/o usage."""
    if not usage or not usage.output_tokens or duration <= 0:
        return None
    tps = usage.output_tokens / duration
    return f"{tps:.0f}" if tps >= 10 else f"{tps:.1f}"


def _tool_digest(content: str) -> str:
    """One-line readable digest of a stored tool message for /compact."""
    try:
        entry = json.loads(content)
    except ValueError:
        return "tool activity: (unparsable)"
    if not isinstance(entry, dict):
        return "tool activity: (unparsable)"
    if entry.get("kind") == "calls":
        names = ", ".join(
            str(c.get("name", "?")) for c in entry.get("tool_calls", [])
        ) or "none"
        return f"tool calls requested: {names}"
    output = str(entry.get("output", ""))[:TOOL_DIGEST_CAP]
    return f"tool {entry.get('name', '?')} output: {output}"


def _decode_tool_message(content: str) -> list[dict[str, Any]]:
    """Rebuild provider-common tool messages from their stored JSON form."""
    try:
        entry = json.loads(content)
    except ValueError:
        return []
    if not isinstance(entry, dict):
        return []
    if entry.get("kind") == "calls":
        return [{
            "role": "assistant",
            "content": entry.get("text") or None,
            "tool_calls": entry.get("tool_calls", []),
        }]
    return [{
        "role": "tool",
        "tool_call_id": entry.get("tool_call_id", ""),
        "name": entry.get("name", ""),
        "content": entry.get("output", ""),
    }]


class AgentLoop:
    """One active generation per chat; the answer flow lives here."""

    def __init__(
        self,
        store: SessionStore,
        providers: ProviderService,
        tools: ToolGateway | None = None,
        config: Config | None = None,
    ) -> None:
        self.store = store
        self.providers = providers
        self.tools = tools
        self.config = config
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._animations: dict[int, asyncio.Task[None]] = {}

    # -- registry -----------------------------------------------------------------

    def is_running(self, chat_id: int) -> bool:
        task = self._tasks.get(chat_id)
        return task is not None and not task.done()

    def _too_busy(self) -> bool:
        """True when active generations reached limits.max_concurrent_agent_loops."""
        if self.config is None:
            return False
        active = sum(1 for t in self._tasks.values() if not t.done())
        return active >= max(1, self.config.limits.max_concurrent_agent_loops)

    def start(self, chat_id: int, coro: Any) -> asyncio.Task[None]:
        """Register one generation task for the chat (replaces any finished one)."""
        task = asyncio.create_task(coro)
        self._tasks[chat_id] = task
        # Only pop OUR entry: a newer task for the same chat must not be
        # evicted by an older one finishing (registry race).
        task.add_done_callback(
            lambda t: self._tasks.pop(chat_id, None) if self._tasks.get(chat_id) is t else None
        )
        return task

    def cancel(self, chat_id: int) -> bool:
        """Abort generation + animation; True if something was running.

        Does NOT wait for the tasks to finish — use cancel_and_wait() when
        the session is about to be mutated right after (that variant grabs
        the tasks BEFORE cancelling, so wait() cannot miss them).
        """
        stopped = False
        for registry in (self._tasks, self._animations):
            task = registry.pop(chat_id, None)
            if task is not None and not task.done():
                task.cancel()
                stopped = True
        return stopped

    async def cancel_and_wait(self, chat_id: int) -> bool:
        """Cancel the chat's generation + animation and WAIT for both to end.

        Both tasks are grabbed (and popped) BEFORE being cancelled, so the
        awaited tasks are exactly the ones that were cancelled — a dying
        generation can never keep running while the caller mutates or wipes
        the session (late answers into a wiped chat, FK crashes).
        """
        grabbed: list[asyncio.Task[None]] = []
        stopped = False
        for registry in (self._tasks, self._animations):
            task = registry.get(chat_id)
            if task is None:
                continue
            if registry.get(chat_id) is task:
                registry.pop(chat_id, None)
            grabbed.append(task)
            if not task.done():
                task.cancel()
                stopped = True
        if grabbed:
            await asyncio.gather(*grabbed, return_exceptions=True)
        return stopped

    async def wait(self, chat_id: int) -> None:
        """Wait for the chat's generation to finish (tests/shutdown helper)."""
        task = self._tasks.get(chat_id)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    # -- answer flow -----------------------------------------------------------------

    async def answer(
        self, bot: Bot, chat_id: int, user_id: int, text: str, record_user: bool = True
    ) -> None:
        """Full flow for one plain-text user message (PLAN §15 Phase 4)."""
        session = self.store.get_active(chat_id) or self.store.create(chat_id)
        if not session.provider or not session.model:
            await send_tracked(bot, self.store, chat_id, NOT_CONNECTED_HINT)
            return
        if self.is_running(chat_id):
            await send_tracked(bot, self.store, chat_id, ALREADY_WORKING)
            return
        if self._too_busy():
            await send_tracked(bot, self.store, chat_id, TOO_BUSY)
            return
        if record_user:
            self.store.add_message(session.id, "user", text)
        # /init sends its prompt without storing it in history
        self.start(
            chat_id,
            self._generate(
                bot, chat_id, user_id, session,
                extra_prompt=None if record_user else text,
            ),
        )

    async def init(self, bot: Bot, chat_id: int, user_id: int) -> None:
        """/init — have the model explore the workspace and write ASTRO.md."""
        await self.answer(bot, chat_id, user_id, INIT_PROMPT, record_user=False)

    async def retry(self, bot: Bot, chat_id: int, user_id: int) -> None:
        """/retry — resend the stored last user message (no history duplicate)."""
        session = self.store.get_active(chat_id)
        if session is None:
            await send_tracked(bot, self.store, chat_id, "no active session — /new")
            return
        last = self.store.last_user_message(session.id)
        if last is None:
            await send_tracked(bot, self.store, chat_id, "nothing to retry")
            return
        if self.is_running(chat_id):
            await send_tracked(bot, self.store, chat_id, ALREADY_WORKING)
            return
        if self._too_busy():
            await send_tracked(bot, self.store, chat_id, TOO_BUSY)
            return
        self.start(chat_id, self._generate(bot, chat_id, user_id, session))

    async def _generate(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        session: Session,
        extra_prompt: str | None = None,
    ) -> None:
        """Stream one answer: spinner → stream → tools → final message."""
        adapter = self.providers.build_for(user_id, session.provider or "")
        if adapter is None:
            await send_tracked(bot, self.store, chat_id, NOT_CONNECTED_HINT)
            return

        verb = random_spinner()
        placeholder = await bot.send_message(chat_id, f"{STAR_FRAMES[0]} {verb}")
        self.store.track_bot_message(chat_id, placeholder.message_id)
        stop = asyncio.Event()
        animation = asyncio.create_task(
            self._animate(bot, chat_id, placeholder.message_id, stop)
        )
        self._animations[chat_id] = animation
        animation.add_done_callback(
            lambda t: self._animations.pop(chat_id, None)
            if self._animations.get(chat_id) is t
            else None
        )

        started = time.monotonic()
        answer = ""
        usage: Usage | None = None
        limit_hit = False
        ran_tools: list[str] = []  # tool names executed in this run (failure report)
        try:
            messages = await self._request_messages(session, chat_id)
            if extra_prompt is not None:
                messages.append({"role": "user", "content": extra_prompt})
            for _iteration in range(MAX_TOOL_ITERATIONS):
                if time.monotonic() - started > MAX_LOOP_SECONDS:
                    limit_hit = True
                    break
                request = ChatRequest(
                    model=session.model or "",
                    messages=messages,
                    tools=tool_definitions() if self.tools else None,
                    effort=session.effort,
                )
                chunks: list[str] = []
                calls: list[Any] = []
                async for event in adapter.stream_chat(request):
                    if event.error:
                        raise ProviderError(event.error)
                    if event.usage:
                        usage = event.usage
                    if event.text:
                        if not chunks:
                            stop.set()  # first chunk: thinking is over, stop animating
                        chunks.append(event.text)
                    if event.tool_calls:
                        calls.extend(event.tool_calls)
                if not calls:
                    answer = "".join(chunks)
                    break
                if self.tools is None:
                    answer = "".join(chunks) or "this model asked for tools, but none are available"
                    break
                messages, answer = await self._run_tools(
                    session, chat_id, messages, "".join(chunks), calls
                )
                ran_tools.extend(c.name for c in calls)
            else:
                limit_hit = True
            if limit_hit:
                answer = (answer or "") + LOOP_LIMIT_NOTE
            duration = time.monotonic() - started
        except asyncio.CancelledError:
            stop.set()
            await self._drop_placeholder(bot, chat_id, placeholder.message_id)
            return
        except ProviderError as exc:
            stop.set()
            await self._drop_placeholder(bot, chat_id, placeholder.message_id)
            log.warning("generation failed: provider=%s duration=%.1fs",
                        session.provider, time.monotonic() - started)
            note = f"generation failed: {html.escape(str(exc))}"
            if ran_tools:
                # PLAN §13: never auto-retry a loop whose tools already ran —
                # report what executed and let the user decide (/retry).
                counts = Counter(ran_tools)
                summary = ", ".join(
                    name if count == 1 else f"{name} x{count}"
                    for name, count in counts.items()
                )
                note += (
                    f"\ntools already executed (not retried automatically): {summary}"
                    "\nuse /retry to continue with the results still in history"
                )
            await send_tracked(bot, self.store, chat_id, note)
            return
        except SandboxError as exc:
            stop.set()
            await self._drop_placeholder(bot, chat_id, placeholder.message_id)
            log.warning("generation failed: provider=%s duration=%.1fs",
                        session.provider, time.monotonic() - started)
            await send_tracked(bot, self.store, chat_id,
                               f"generation failed: {html.escape(str(exc))}")
            return
        finally:
            stop.set()
            await adapter.close()

        if limit_hit and not answer.strip():
            answer = LOOP_LIMIT_NOTE.strip()
        self.store.add_message(
            session.id,
            "assistant",
            answer,
            usage={
                "input_tokens": usage.input_tokens if usage else None,
                "output_tokens": usage.output_tokens if usage else None,
            },
        )
        await self._drop_placeholder(bot, chat_id, placeholder.message_id)
        for chunk in self._final_chunks(answer, session, usage, duration):
            await send_tracked(bot, self.store, chat_id, chunk)
        log.info("generation done: provider=%s model=%s %.1fs out_tokens=%s",
                 session.provider, session.model, duration,
                 usage.output_tokens if usage else None)

    async def _run_tools(
        self,
        session: Session,
        chat_id: int,
        messages: list[dict[str, Any]],
        text: str,
        calls: list[Any],
    ) -> tuple[list[dict[str, Any]], str]:
        """Dispatch tool calls into the sandbox, persist and feed results back."""
        assert self.tools is not None
        turn = {
            "role": "assistant",
            "content": text or None,
            "tool_calls": [
                {"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls
            ],
        }
        messages.append(turn)
        self.store.add_message(session.id, "tool", json.dumps({
            "kind": "calls", "text": text,
            "tool_calls": turn["tool_calls"],
        }))
        for call in calls:
            result = await self.tools.dispatch(chat_id, call.name, call.arguments)
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "name": call.name,
                "content": result.output,
            })
            self.store.add_message(session.id, "tool", json.dumps({
                "kind": "result",
                "tool_call_id": call.id,
                "name": call.name,
                "output": result.output,
            }))
        return messages, text

    async def _astro_md(self, chat_id: int) -> str | None:
        """/workspace/ASTRO.md content for the system prompt (16 KiB cap)."""
        if self.tools is None:
            return None
        try:
            data = await self.tools.sandbox.read_file(chat_id, "ASTRO.md")
        except SandboxError:
            return None
        return data[:ASTRO_MD_CAP].decode(errors="replace")

    async def _request_messages(
        self, session: Session, chat_id: int
    ) -> list[dict[str, Any]]:
        """System identity (+ ASTRO.md) + context-active history (post-/compact)."""
        system = SYSTEM_PROMPT
        astro = await self._astro_md(chat_id)
        if astro and astro.strip():
            system += (
                "\n\nWorkspace notes from ASTRO.md (written by a previous /init):\n"
                f"<astro-md>\n{astro}\n</astro-md>"
            )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for role, content in self.store.history(session.id, active_only=True):
            if role == "system":
                continue
            if role == "summary":
                # /compact summary: no provider accepts a "summary" role, so it
                # becomes part of the system prompt instead.
                system += f"\n\nPrevious conversation summary:\n{content}"
                messages[0] = {"role": "system", "content": system}
                continue
            if role == "tool":
                messages.extend(_decode_tool_message(content))
            else:
                messages.append({"role": role, "content": content})
        return messages

    def _final_chunks(
        self, answer: str, session: Session, usage: Usage | None, duration: float
    ) -> list[str]:
        """Escaped answer split so the <blockquote> footer is never cut.

        The BODY is split first; the footer is appended to the LAST chunk,
        whose cap is reduced by the footer length so the whole final message
        stays within Telegram's 4096-char limit.
        """
        body = html.escape(answer)
        footer = f"Astro RnD / {html.escape(session.model or '')}"
        tps = format_tokens_per_second(usage, duration)
        if tps:
            footer += f" / {tps} t/s"
        return split_with_footer(
            body, f"\n<blockquote>{footer}</blockquote>", MAX_MESSAGE_LEN
        )

    # -- placeholder animation ---------------------------------------------------------

    async def _animate(self, bot: Bot, chat_id: int, message_id: int, stop: asyncio.Event) -> None:
        """Cycle star frames before the verb, ~1s per frame, fresh verb per cycle.

        Stops on the stop event, on TelegramAPIError (keep the last frame)
        and on cancellation (together with the generation task).
        """
        verb = random_spinner()
        frame = 0
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=ANIMATION_PERIOD)
                return  # first text chunk arrived
            except TimeoutError:
                pass
            frame += 1
            if frame % len(STAR_FRAMES) == 0:
                verb = random_spinner()  # new verb after each full star cycle
            try:
                await bot.edit_message_text(
                    f"{STAR_FRAMES[frame % len(STAR_FRAMES)]} {verb}",
                    chat_id=chat_id,
                    message_id=message_id,
                )
            except TelegramAPIError:
                return  # edit rejected: keep the last frame, stop animating

    async def _drop_placeholder(self, bot: Bot, chat_id: int, message_id: int) -> None:
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramAPIError:
            pass  # already gone — not fatal
        self.store.forget_message(chat_id, message_id)

    # -- /compact ---------------------------------------------------------------------

    async def compact_now(self, bot: Bot, chat_id: int, user_id: int) -> None:
        """Schedule /compact as a managed task so /cancel covers it too."""
        if self.is_running(chat_id):
            # a second /compact must never overwrite the running task entry
            await send_tracked(bot, self.store, chat_id, ALREADY_WORKING)
            return
        if self._too_busy():
            await send_tracked(bot, self.store, chat_id, TOO_BUSY)
            return
        self.start(chat_id, self.compact(bot, chat_id, user_id))

    async def compact(self, bot: Bot, chat_id: int, user_id: int) -> None:
        """/compact — summarize history, deactivate old context, wipe chat, card."""
        session = self.store.get_active(chat_id) or self.store.create(chat_id)
        history = self.store.history(session.id, active_only=True)
        if not history:
            await send_tracked(bot, self.store, chat_id, "nothing to compact — the session is empty")
            return
        if not session.provider or not session.model:
            await send_tracked(
                bot, self.store, chat_id, "compaction needs a connected provider — /login"
            )
            return
        adapter = self.providers.build_for(user_id, session.provider)
        if adapter is None:
            await send_tracked(bot, self.store, chat_id, NOT_CONNECTED_HINT)
            return

        placeholder = await bot.send_message(chat_id, f"{STAR_FRAMES[0]} {random_spinner()}")
        self.store.track_bot_message(chat_id, placeholder.message_id)
        chunks: list[str] = []
        try:
            request = ChatRequest(
                model=session.model,
                messages=[
                    {"role": "system", "content": COMPACT_PROMPT},
                    # tool turns become readable digests so the summary covers
                    # tool activity too (Phase 6); a stored /compact summary
                    # becomes a user message (no provider accepts "summary");
                    # other roles pass through
                    *[
                        {"role": "assistant", "content": _tool_digest(content)}
                        if role == "tool"
                        else {
                            "role": "user",
                            "content": f"Previous conversation summary:\n{content}",
                        }
                        if role == "summary"
                        else {"role": role, "content": content}
                        for role, content in history
                    ],
                ],
                effort="low",
            )
            async for event in adapter.stream_chat(request):
                if event.error:
                    raise ProviderError(event.error)
                if event.text:
                    chunks.append(event.text)
        except asyncio.CancelledError:
            await self._drop_placeholder(bot, chat_id, placeholder.message_id)
            return
        except ProviderError as exc:
            await self._drop_placeholder(bot, chat_id, placeholder.message_id)
            await send_tracked(bot, self.store, chat_id,
                               f"compaction failed: {html.escape(str(exc))}")
            return
        finally:
            await adapter.close()

        summary = "".join(chunks).strip()
        self.store.deactivate_messages(session.id)
        self.store.add_message(session.id, "summary", summary, context_active=True)
        await wipe_chat(bot, self.store, chat_id)
        await send_tracked(
            bot, self.store, chat_id,
            session_start_message(session.short_id, session.model, session.effort),
        )
        await send_tracked(bot, self.store, chat_id, "session compacted")
        log.info("session compacted: session=%s summary_chars=%d", session.short_id, len(summary))
