"""ZIP container checks via central directory only (FILE_SECURITY.md §4).

No extraction into RAM: zipfile.infolist() reads metadata; nested archives are
inspected through bounded streaming opens with depth/entry budgets.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path

MAX_TOTAL_UNCOMPRESSED = 2 * 1024**3  # 2 GiB
MAX_RATIO = 100  # :1
MAX_ENTRIES = 10_000
MAX_NESTING_DEPTH = 3
_NESTED_SUFFIXES = (".zip", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".jar")


@dataclass
class ZipVerdict:
    flags: list[str] = field(default_factory=list)
    block: bool = False
    suspicious: bool = False
    entry_count: int = 0
    total_uncompressed: int = 0
    subtype: str = "zip"


def _entry_path_unsafe(name: str) -> bool:
    normalized = name.replace("\\", "/")
    return normalized.startswith("/") or ".." in normalized.split("/")


def check_zip(path: Path, input_size: int, *, depth: int = 0) -> ZipVerdict:
    verdict = ZipVerdict()
    cap = min(MAX_TOTAL_UNCOMPRESSED, 20 * max(input_size, 1))
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            verdict.entry_count = len(infos)
            verdict.total_uncompressed = sum(i.file_size for i in infos)
            names = [i.filename for i in infos]
            from app.storage.scan.signatures import zip_container_subtype

            verdict.subtype = zip_container_subtype(names)
            if any(_entry_path_unsafe(n) for n in names):
                verdict.flags.append("zip_slip")
                verdict.block = True
            if verdict.total_uncompressed > cap:
                verdict.flags.append("zip_bomb")
                verdict.block = True
            if verdict.entry_count > MAX_ENTRIES:
                verdict.flags.append("too_many_entries")
                verdict.suspicious = True
            compressed = sum(i.compress_size for i in infos)
            if compressed > 0 and verdict.total_uncompressed / compressed > MAX_RATIO:
                verdict.flags.append("high_compression_ratio")
                verdict.suspicious = True
            if any(n.lower().endswith(_NESTED_SUFFIXES) for n in names):
                if depth >= MAX_NESTING_DEPTH:
                    verdict.flags.append("deep_nesting")
                    verdict.suspicious = True
                else:
                    for info in infos:
                        if info.filename.lower().endswith(_NESTED_SUFFIXES):
                            if info.file_size > MAX_TOTAL_UNCOMPRESSED:
                                verdict.flags.append("nested_too_large")
                                verdict.suspicious = True
                                continue
                            with archive.open(info) as nested_handle:
                                import tempfile

                                with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
                                    while True:
                                        chunk = nested_handle.read(8 * 1024 * 1024)
                                        if not chunk:
                                            break
                                        tmp.write(chunk)
                                    tmp.flush()
                                    nested = check_zip(
                                        Path(tmp.name), info.file_size, depth=depth + 1
                                    )
                            verdict.flags.extend(f"nested:{f}" for f in nested.flags)
                            verdict.block = verdict.block or nested.block
                            verdict.suspicious = verdict.suspicious or nested.suspicious
            if any("vbaProject.bin" in n for n in names):
                verdict.flags.append("macro_project")
    except zipfile.BadZipFile:
        verdict.flags.append("corrupt_zip")
        verdict.block = True
    return verdict
