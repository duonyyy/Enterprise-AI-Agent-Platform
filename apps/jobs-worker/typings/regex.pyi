"""Minimal regex==2026.9.29 interface, exercised against the real adapter."""

from collections.abc import Iterator

VERSION1: int

class Match:
    def end(self) -> int: ...

class Pattern:
    def finditer(self, string: str, *, pos: int = 0, endpos: int = ...) -> Iterator[Match]: ...

def compile(pattern: str, flags: int = 0) -> Pattern: ...
