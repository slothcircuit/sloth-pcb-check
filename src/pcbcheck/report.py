"""Collect results and print them. Exit code is non-zero when anything failed."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

OK, WARN, FAIL = "OK", "WARN", "FAIL"


@dataclass
class Result:
    level: str
    section: str
    message: str


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)

    def check(self, ok: bool, section: str, message: str) -> bool:
        self.results.append(Result(OK if ok else FAIL, section, message))
        return ok

    def warn(self, section: str, message: str):
        self.results.append(Result(WARN, section, message))

    def count(self, level: str) -> int:
        return sum(1 for r in self.results if r.level == level)

    @property
    def failed(self) -> bool:
        return self.count(FAIL) > 0

    def print(self, verbose: bool = True, file=sys.stdout):
        order = {OK: 0, WARN: 1, FAIL: 2}
        for r in sorted(self.results, key=lambda r: order[r.level]):
            if r.level != OK or verbose:
                print(f"{r.level:<4} [{r.section}] {r.message}", file=file)
        print(f"\npassed {self.count(OK)}, warnings {self.count(WARN)}, failed {self.count(FAIL)}", file=file)

    def exit(self):
        sys.exit(1 if self.failed else 0)
