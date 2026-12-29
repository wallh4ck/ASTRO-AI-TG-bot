"""Terminal UI helpers for the installer wizard.

All input goes through this class so tests can drive the whole wizard with
a StringIO "stdin" and capture everything printed.
"""

from __future__ import annotations

import getpass
import sys
from typing import TextIO


class NonInteractiveError(Exception):
    """A required prompt was reached in --non-interactive mode."""


class UI:
    def __init__(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        interactive: bool = True,
    ) -> None:
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.interactive = interactive

    def say(self, text: str = "") -> None:
        print(text, file=self.stdout)

    def _readline(self) -> str:
        line = self.stdin.readline()
        if line == "":
            raise EOFError("unexpected end of input")
        return line.rstrip("\n")

    def ask(self, prompt: str, default: str | None = None) -> str:
        if not self.interactive:
            if default is not None:
                self.say(f"{prompt} [{default}]")
                return default
            raise NonInteractiveError(f"required input missing: {prompt}")
        suffix = f" [{default}]" if default is not None else ""
        # input() would bypass injectable streams; read directly instead
        self.say(f"{prompt}{suffix}:")
        answer = self._readline().strip()
        if answer == "" and default is not None:
            return default
        return answer

    def ask_secret(self, prompt: str) -> str:
        """Hidden input on a real terminal; plain read when stdin is piped."""
        if self.interactive and self.stdin.isatty():
            return getpass.getpass(f"{prompt}: ")
        self.say(f"{prompt}: (input hidden on a real terminal)")
        return self._readline().strip()

    def confirm(self, prompt: str, default: bool = False) -> bool:
        hint = "Y/n" if default else "y/N"
        answer = self.ask(f"{prompt} ({hint})")
        if answer == "":
            return default
        return answer.lower().startswith("y")
