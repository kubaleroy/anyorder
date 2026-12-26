"""What a run produces. The plugin and the CLI build these; reports only read them."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Finding:
    """A test or script that passes normally and fails when some sites are shuffled."""

    target: str  # pytest node id, or the script's command line
    culprits: list[dict[str, Any]]  # SiteStats.to_dict(), the minimal set, usually one
    error: str  # last line of the failure, e.g. "AssertionError: assert ['b', 'a'] == ..."
    failure: str = ""  # full failure text
    seed: int = 0
    strategy: str = "random"
    confirmed: bool = True  # the culprits alone fail it, and an unshuffled rerun passes
    repro: str = ""  # shell command that reproduces it
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Finding":
        return cls(**data)


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    checked: int = 0  # targets rerun with shuffling
    untouched: int = 0  # targets that met no result of unspecified order
    skipped: dict[str, str] = field(default_factory=dict)  # target -> why it wasn't checked
    sites: list[dict[str, Any]] = field(default_factory=list)  # every site seen, merged by key

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, **asdict(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Report":
        data = {k: v for k, v in data.items() if k != "version"}
        data["findings"] = [Finding.from_dict(f) for f in data.get("findings", [])]
        return cls(**data)
