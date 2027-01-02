"""One authoritative migration ordering rule.

``bootstrap_migrations.py`` and ``verify_migrations.py`` each carried their own
copy of the structure check, and the copies disagreed: bootstrap sorted by
filename, verify sorted by numeric prefix. This repository mixes two naming
conventions (``NNN_`` and ``YYYYMMDDHHMMSS_``), and for those two conventions the
sorts produce **different orders** - so verification could pass on an order the
bootstrapper would never use.

Rule: **filename order is authoritative.** It is what ``sorted(glob("*.sql"))``
yields and what an external runner does, so it is the only order reproducible
outside this repository.

Severity is the caller's decision, passed in explicitly:

* ``strict_gaps=True``  - a prefix gap is an error (from-zero bootstrap)
* ``strict_gaps=False`` - a prefix gap is a warning (released history)

Duplicates are always a warning: legacy history has 50 of them, and renaming an
applied migration is unsafe. They are reported because they make filename order
carry information the prefix does not.

This module deliberately does not touch a database. It answers one question: in
what order do these files apply, and is that order well formed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

PREFIX = re.compile(r"^(\d+)_")

#: Prefixes at or below this are the legacy sequential ``NNN_`` convention and are
#: expected to be contiguous. Larger prefixes are timestamps and are not a sequence.
CONTIGUOUS_PREFIX_CEILING = 10_000


@dataclass(frozen=True)
class StructureReport:
    files: tuple[Path, ...]
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    prefixes: tuple[int, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return not self.errors


def ordered_migrations(directory: Path) -> tuple[Path, ...]:
    """Migrations in apply order. Filename sort is the rule, not a fallback."""
    return tuple(sorted(Path(directory).glob("*.sql"), key=lambda path: path.name))


def prefix_of(path: Path) -> int | None:
    match = PREFIX.match(path.name)
    return int(match.group(1)) if match else None


def structure_report(directory: Path, *, strict_gaps: bool = False) -> StructureReport:
    directory = Path(directory)
    files = ordered_migrations(directory)
    errors: list[str] = []
    warnings: list[str] = []

    stray = [
        path.name
        for path in directory.iterdir()
        if path.is_file() and path.suffix not in (".sql", ".md")
    ]
    if stray:
        errors.append(f"Non-SQL: {stray}")

    prefixes: list[int] = []
    for path in files:
        prefix = prefix_of(path)
        if prefix is None:
            errors.append(f"Unnumbered: {path.name}")
        else:
            prefixes.append(prefix)

    duplicates = sorted({value for value in prefixes if prefixes.count(value) > 1})
    if duplicates:
        warnings.append(f"duplicate migration prefixes: {duplicates}; filename order is authoritative")

    # Contiguity is only meaningful for the legacy small-integer ``NNN_``
    # convention. Timestamp prefixes (``YYYYMMDDHHMMSS_``) are never a filled
    # sequence, and ranging from the smallest integer to the largest timestamp
    # spans trillions of values. Both scripts used to do exactly that with list
    # membership, which is why the structure gate appeared to hang.
    sequence = sorted({value for value in prefixes if value <= CONTIGUOUS_PREFIX_CEILING})
    if sequence:
        present = set(sequence)
        missing = [
            value for value in range(sequence[0], sequence[-1] + 1) if value not in present
        ]
        if missing:
            shown = missing[:20]
            suffix = "" if len(missing) == len(shown) else f" (+{len(missing) - len(shown)} more)"
            message = (
                f"migration prefix gaps: {shown}{suffix}; "
                "gaps are allowed for released migration history"
            )
            if strict_gaps:
                errors.append(message)
            else:
                warnings.append(message)

    return StructureReport(
        files=files,
        errors=tuple(errors),
        warnings=tuple(warnings),
        prefixes=tuple(prefixes),
    )
