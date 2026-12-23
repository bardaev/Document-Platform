"""OLE (doc/xls/ppt) macro detection via directory inspection (FILE_SECURITY.md §4).

olefile reads the compound-file directory, not full streams. Macro presence is
a warn flag by default (macros are never executed by converters); strict mode
can block via policy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import olefile


@dataclass
class OleVerdict:
    flags: list[str] = field(default_factory=list)
    macro: bool = False
    suspicious: bool = False


def check_ole(path: Path) -> OleVerdict:
    verdict = OleVerdict()
    try:
        with olefile.OleFileIO(str(path)) as ole:
            entries = ["/".join(part).lower() for part in ole.listdir()]
            for entry in entries:
                if "vba" in entry or "_vba_project" in entry:
                    verdict.macro = True
                    verdict.flags.append("macro_project")
                    break
            if any("macros" in e for e in entries):
                verdict.macro = True
                verdict.flags.append("macro_storage")
    except OSError:
        verdict.flags.append("corrupt_ole")
        verdict.suspicious = True
    return verdict
