from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.storage.scan.clamav import ClamavResult
from app.storage.scan.structural import scan_file
from tests.storage import fixtures


class FakeScanner:
    def __init__(self, result: ClamavResult) -> None:
        self.result = result

    def scan_file(self, path: Path) -> ClamavResult:
        return self.result


def test_clean_png_off_mode_skipped(tmp_path: Path) -> None:
    png = fixtures.write_png(tmp_path / "img.png")
    report = scan_file(png, declared_ext="png", clamav_mode="off")
    assert report.mime == "image/png"
    assert report.scan_status == "skipped"
    assert report.ready_allowed
    assert report.clamav["status"] == "skipped"


def test_required_mode_without_scanner_fail_closed(tmp_path: Path) -> None:
    png = fixtures.write_png(tmp_path / "img.png")
    report = scan_file(png, clamav_mode="required", scanner=None)
    assert report.scan_status == "error"
    assert not report.ready_allowed


def test_required_mode_clean_scanner(tmp_path: Path) -> None:
    png = fixtures.write_png(tmp_path / "img.png")
    report = scan_file(
        png, clamav_mode="required", scanner=FakeScanner(ClamavResult(status="clean"))
    )
    assert report.scan_status == "clean"
    assert report.ready_allowed


def test_infected_scanner_blocks(tmp_path: Path) -> None:
    png = fixtures.write_png(tmp_path / "img.png")
    report = scan_file(
        png,
        clamav_mode="required",
        scanner=FakeScanner(ClamavResult(status="infected", threat="Eicar-Test-Signature")),
    )
    assert report.scan_status == "infected"
    assert not report.ready_allowed
    assert "Eicar-Test-Signature" in report.threats


def test_unknown_signature_suspicious(tmp_path: Path) -> None:
    unknown = fixtures.write_unknown(tmp_path / "blob.bin")
    report = scan_file(unknown, clamav_mode="off")
    assert report.scan_status == "suspicious"
    assert "unsupported_media_type" in report.flags
    assert not report.ready_allowed


def test_extension_mismatch_warns(tmp_path: Path) -> None:
    png = fixtures.write_png(tmp_path / "actually.png")
    report = scan_file(png, declared_ext="pdf", clamav_mode="off")
    assert report.ext_mismatch
    assert "extension_mismatch" in report.flags
    assert report.structural_verdict == "warn"


def test_zip_slip_blocked(tmp_path: Path) -> None:
    archive = fixtures.write_zip_slip(tmp_path / "slip.zip")
    report = scan_file(archive, clamav_mode="off")
    assert report.scan_status == "suspicious"
    assert "zip_slip" in report.flags
    assert not report.ready_allowed


def test_zip_bomb_blocked(tmp_path: Path) -> None:
    archive = fixtures.write_zip_bomb(tmp_path / "bomb.zip")
    report = scan_file(archive, clamav_mode="off")
    assert not report.ready_allowed
    assert any(f in report.flags for f in ("zip_bomb", "high_compression_ratio"))


def test_docm_macro_flag_warns(tmp_path: Path) -> None:
    archive = fixtures.write_docm(tmp_path / "macro.docm")
    report = scan_file(archive, declared_ext="docm", clamav_mode="off")
    assert "macro_project" in report.flags
    assert report.ready_allowed  # warn by default, macros never executed


def test_pixel_bomb_blocked(tmp_path: Path) -> None:
    png = fixtures.write_png(tmp_path / "bomb.png", width=20000, height=20000)
    report = scan_file(png, clamav_mode="off")
    assert "pixel_bomb" in report.flags
    assert not report.ready_allowed


def test_svg_script_blocked(tmp_path: Path) -> None:
    svg = fixtures.write_svg_script(tmp_path / "evil.svg")
    report = scan_file(svg, clamav_mode="off")
    assert not report.ready_allowed
    assert any("svg_active" in f for f in report.flags)


def test_svg_xxe_blocked(tmp_path: Path) -> None:
    svg = fixtures.write_svg_xxe(tmp_path / "xxe.svg")
    report = scan_file(svg, clamav_mode="off")
    assert not report.ready_allowed
    assert "xxe_or_entity_expansion" in report.flags


def test_clean_svg_passes(tmp_path: Path) -> None:
    svg = fixtures.write_clean_svg(tmp_path / "ok.svg")
    report = scan_file(svg, clamav_mode="off")
    assert report.ready_allowed


def test_corrupt_pdf_suspicious(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4\ngarbage without xref")
    report = scan_file(bad, clamav_mode="off")
    if shutil.which("qpdf"):
        assert not report.ready_allowed
        assert report.scan_status in ("suspicious", "error")
    else:
        assert report.scan_status == "error"  # fail-closed without qpdf


@pytest.mark.skipif(shutil.which("qpdf") is None, reason="qpdf not installed on host")
def test_pdf_with_javascript_suspicious(tmp_path: Path) -> None:
    pdf = tmp_path / "js.pdf"
    pdf.write_bytes(fixtures.PDF_WITH_JS)
    report = scan_file(pdf, clamav_mode="off")
    assert not report.ready_allowed
    assert any("active_content" in f for f in report.flags)


@pytest.mark.skipif(shutil.which("qpdf") is None, reason="qpdf not installed on host")
def test_clean_pdf_passes(tmp_path: Path) -> None:
    pdf = tmp_path / "ok.pdf"
    pdf.write_bytes(fixtures.MINIMAL_PDF)
    report = scan_file(pdf, clamav_mode="off")
    assert report.ready_allowed
    assert report.details["pdf"]["pages"] == 1


def test_text_passes(tmp_path: Path) -> None:
    text = fixtures.write_text(tmp_path / "note.txt")
    report = scan_file(text, declared_ext="txt", clamav_mode="off")
    assert report.ready_allowed
    assert report.mime == "text/plain"
