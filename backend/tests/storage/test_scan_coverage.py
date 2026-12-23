"""Coverage of scan branches: image formats, OLE, ZIP nesting, XML, clamd client."""

from __future__ import annotations

import socket
import struct
import threading
import zipfile
from pathlib import Path

import pytest

from app.storage.scan import image_checks, ole_checks, signatures, xml_checks, zip_checks
from app.storage.scan.clamav import ClamdInstreamClient, ClamdUnavailable
from app.storage.scan.structural import scan_file


def _jpeg(path: Path, width: int, height: int) -> Path:
    sof = struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", height, width)
    sof += b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    path.write_bytes(b"\xff\xd8\xff\xc0" + sof + b"\xff\xd9")
    return path


def _webp(path: Path, fourcc: bytes, width: int, height: int) -> Path:
    if fourcc == b"VP8 ":
        payload = b"\x00\x00\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", width, height)
    elif fourcc == b"VP8L":
        bits = (width - 1) | ((height - 1) << 14)
        payload = b"\x2f" + struct.pack("<I", bits)
    else:  # VP8X
        payload = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little")
        payload += (height - 1).to_bytes(3, "little")
    body = fourcc + struct.pack("<I", len(payload)) + payload
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + b"WEBP" + body)
    return path


def _tiff(path: Path, width: int, height: int, big_endian: bool = False) -> Path:
    order = ">" if big_endian else "<"
    magic = b"MM\x00\x2a" if big_endian else b"II\x2a\x00"
    ifd = struct.pack(order + "H", 2)
    for tag, value in ((256, width), (257, height)):
        ifd += struct.pack(order + "HHI", tag, 3, 1)
        ifd += struct.pack(order + "H", value) + b"\x00\x00"
    ifd += struct.pack(order + "I", 0)
    path.write_bytes(magic + struct.pack(order + "I", 8) + ifd)
    return path


def _minimal_ole(path: Path, stream_name: str = "VBA") -> Path:
    """Minimal valid CFB (v3, 512-byte sectors) with one directory entry."""
    fat = struct.pack("<II", 0xFFFFFFFD, 0xFFFFFFFE) + b"\x00" * 504
    name_utf16 = stream_name.encode("utf-16-le") + b"\x00\x00"
    entry = bytearray(128)
    entry[0 : len(name_utf16)] = name_utf16
    struct.pack_into("<H", entry, 64, len(name_utf16))
    entry[66] = 2  # stream
    struct.pack_into("<i", entry, 68, -1)  # left
    struct.pack_into("<i", entry, 72, -1)  # right
    struct.pack_into("<i", entry, 76, -1)  # child
    struct.pack_into("<I", entry, 116, 0xFFFFFFFE)  # start sector
    root = bytearray(128)
    root_name = "Root Entry".encode("utf-16-le") + b"\x00\x00"
    root[0 : len(root_name)] = root_name
    struct.pack_into("<H", root, 64, len(root_name))
    root[66] = 5
    struct.pack_into("<i", root, 68, -1)
    struct.pack_into("<i", root, 72, -1)
    struct.pack_into("<i", root, 76, 1)
    struct.pack_into("<I", root, 116, 0xFFFFFFFE)
    directory = bytes(root) + bytes(entry) + b"\x00" * 256
    header = bytearray(512)
    header[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<H", header, 24, 0x003E)
    struct.pack_into("<H", header, 26, 3)
    struct.pack_into("<H", header, 28, 0xFFFE)
    struct.pack_into("<H", header, 30, 9)
    struct.pack_into("<H", header, 32, 6)
    struct.pack_into("<I", header, 44, 1)  # num FAT sectors
    struct.pack_into("<I", header, 48, 1)  # first dir sector
    struct.pack_into("<I", header, 56, 4096)
    struct.pack_into("<I", header, 60, 0xFFFFFFFE)
    struct.pack_into("<I", header, 64, 0)
    struct.pack_into("<I", header, 68, 0xFFFFFFFE)
    struct.pack_into("<I", header, 72, 0)
    struct.pack_into("<I", header, 76, 0)  # DIFAT[0] = FAT sector 0
    for i in range(1, 109):
        struct.pack_into("<I", header, 76 + 4 * i, 0xFFFFFFFF)
    path.write_bytes(bytes(header) + fat + directory)
    return path


def test_jpeg_dimensions_and_bomb(tmp_path: Path) -> None:
    ok = image_checks.check_image(_jpeg(tmp_path / "ok.jpg", 640, 480), "jpeg")
    assert (ok.width, ok.height) == (640, 480) and not ok.block
    bomb = image_checks.check_image(_jpeg(tmp_path / "bomb.jpg", 20000, 20000), "jpeg")
    assert bomb.block and "pixel_bomb" in bomb.flags


def test_webp_variants(tmp_path: Path) -> None:
    for fourcc in (b"VP8 ", b"VP8L", b"VP8X"):
        v = image_checks.check_image(
            _webp(tmp_path / f"{fourcc.strip().decode()}.webp", fourcc, 100, 50), "webp"
        )
        assert (v.width, v.height) == (100, 50), fourcc


def test_tiff_both_endians(tmp_path: Path) -> None:
    for big in (False, True):
        v = image_checks.check_image(_tiff(tmp_path / f"t{big}.tif", 300, 200, big), "tiff")
        assert (v.width, v.height) == (300, 200)


def test_gif_frame_bomb(tmp_path: Path) -> None:
    gif = tmp_path / "anim.gif"
    gif.write_bytes(b"GIF89a" + struct.pack("<HH", 10, 10) + b"\x00\x00\x00" + b"\x2c" * 1500)
    v = image_checks.check_image(gif, "gif")
    assert v.suspicious and "too_many_frames" in v.flags


def test_bmp_dimensions(tmp_path: Path) -> None:
    bmp = tmp_path / "img.bmp"
    bmp.write_bytes(b"BM" + b"\x00" * 16 + struct.pack("<ii", 320, 240))
    v = image_checks.check_image(bmp, "bmp")
    assert (v.width, v.height) == (320, 240)


def test_ole_macro_and_corrupt(tmp_path: Path) -> None:
    macro = ole_checks.check_ole(_minimal_ole(tmp_path / "doc.doc", "VBA"))
    assert macro.macro and "macro_project" in macro.flags
    clean = ole_checks.check_ole(_minimal_ole(tmp_path / "plain.doc", "WordDocument"))
    assert not clean.macro
    corrupt = tmp_path / "corrupt.doc"
    corrupt.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100)
    assert ole_checks.check_ole(corrupt).suspicious


def test_zip_deep_nesting_and_entry_count(tmp_path: Path) -> None:
    inner = tmp_path / "l4.zip"
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("a.txt", b"a")
    for depth in range(4):
        outer = tmp_path / f"l{3 - depth}.zip"
        with zipfile.ZipFile(outer, "w") as z:
            z.write(inner, inner.name)
        inner = outer
    verdict = zip_checks.check_zip(inner, inner.stat().st_size)
    assert verdict.suspicious and any("deep_nesting" in f for f in verdict.flags)
    many = tmp_path / "many.zip"
    with zipfile.ZipFile(many, "w") as z:
        for i in range(10_001):
            z.writestr(f"f{i}.txt", b"x")
    verdict = zip_checks.check_zip(many, many.stat().st_size)
    assert verdict.suspicious and "too_many_entries" in verdict.flags


def test_zip_corrupt(tmp_path: Path) -> None:
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"PK\x03\x04" + b"\x00" * 50)
    verdict = zip_checks.check_zip(bad, 54)
    assert verdict.block and "corrupt_zip" in verdict.flags


def test_xml_html_svg_branches(tmp_path: Path) -> None:
    html = tmp_path / "page.html"
    html.write_text("<html><body><script>alert(1)</script></body></html>")
    v = xml_checks.check_xml(html, "html")
    assert v.suspicious and any("active_html" in f for f in v.flags)
    svg_event = tmp_path / "event.svg"
    svg_event.write_text('<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>')
    v = xml_checks.check_xml(svg_event, "svg")
    assert v.block and "svg_event_handler" in v.flags
    svg_ext = tmp_path / "ext.svg"
    svg_ext.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><image href="http://evil/x"/></svg>'
    )
    v = xml_checks.check_xml(svg_ext, "svg")
    assert v.suspicious
    malformed = tmp_path / "bad.svg"
    malformed.write_text("<svg><unclosed>")
    assert xml_checks.check_xml(malformed, "svg").suspicious
    big = tmp_path / "big.svg"
    big.write_text("<svg>" + "x" * (10 * 1024 * 1024 + 1) + "</svg>")
    assert "xml_too_large_to_inspect" in xml_checks.check_xml(big, "svg").flags


def test_signature_table_breadth(tmp_path: Path) -> None:
    cases = {
        "img.png": b"\x89PNG\r\n\x1a\n",
        "img.jpg": b"\xff\xd8\xff\xe0",
        "img.gif": b"GIF89a",
        "img.tif": b"II\x2a\x00",
        "img.bmp": b"BM",
        "doc.rtf": b"{\\rtf1",
        "doc.doc": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
        "evil.elf": b"\x7fELF",
        "evil.exe": b"MZ",
    }
    for name, magic in cases.items():
        p = tmp_path / name
        p.write_bytes(magic + b"\x00" * 32)
        match = signatures.detect_signature(p)
        assert match is not None, name
    assert signatures.detect_signature(tmp_path / "evil.elf").executable  # type: ignore[union-attr]
    webp = tmp_path / "img.webp"
    webp.write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    assert signatures.detect_signature(webp).format_key == "webp"  # type: ignore[union-attr]
    odf = tmp_path / "doc.odt"
    with zipfile.ZipFile(odf, "w") as z:
        z.writestr("mimetype", b"application/vnd.oasis.opendocument.text")
    assert signatures.zip_container_subtype(["mimetype", "content.xml"]) == "odf"
    assert signatures.zip_container_subtype(["mimetype", "META-INF/container.xml"]) == "epub"
    assert signatures.zip_container_subtype(["[Content_Types].xml", "xl/workbook.xml"]) == "xlsx"


class _FakeClamd(threading.Thread):
    def __init__(self, response: bytes) -> None:
        super().__init__(daemon=True)
        self.response = response
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]

    def run(self) -> None:
        conn, _ = self.sock.accept()
        with conn:
            # recv(64) could swallow chunk bytes coalesced with the command
            # on loopback; read exactly the protocol fields instead.
            if len(self._recv_exact(conn, len(b"zINSTREAM\0"))) < len(b"zINSTREAM\0"):
                return
            while True:
                length_bytes = self._recv_exact(conn, 4)
                if len(length_bytes) < 4:
                    break
                length = struct.unpack(">I", length_bytes)[0]
                if length == 0:
                    break
                remaining = length
                while remaining > 0:
                    part = conn.recv(remaining)
                    if not part:
                        break
                    remaining -= len(part)
            conn.sendall(self.response)
        self.sock.close()

    @staticmethod
    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        data = b""
        while len(data) < n:
            part = conn.recv(n - len(data))
            if not part:
                break
            data += part
        return data


def test_clamd_instream_clean_infected_error(tmp_path: Path) -> None:
    payload = tmp_path / "sample.bin"
    payload.write_bytes(b"sample content" * 100)
    for response, expected in (
        (b"stream: OK", "clean"),
        (b"stream: Eicar-Test-Signature FOUND", "infected"),
        (b"ERROR: something went wrong", "error"),
    ):
        server = _FakeClamd(response)
        server.start()
        client = ClamdInstreamClient("127.0.0.1", server.port, timeout=10)
        result = client.scan_file(payload)
        server.join(timeout=10)
        assert result.status == expected, response
        if expected == "infected":
            assert result.threat == "Eicar-Test-Signature"


def test_clamd_unavailable_error(tmp_path: Path) -> None:
    payload = tmp_path / "sample.bin"
    payload.write_bytes(b"x")
    client = ClamdInstreamClient("127.0.0.1", 1, timeout=2)  # closed port
    assert client.scan_file(payload).status == "error"
    assert ClamdUnavailable().scan_file(payload).status == "error"


def test_pdf_oversized_json_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.storage.scan import pdf_checks
    from tests.storage import fixtures

    monkeypatch.setattr(pdf_checks, "MAX_JSON_BYTES", 10)

    # Isolate from the real qpdf binary (absent on CI runners): fake the
    # process so stdout exceeds the patched cap and the size branch fires.
    class _FakeStdout:
        def read(self, size: int) -> bytes:
            return b"x" * size

    class _FakePopen:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.stdout = _FakeStdout()
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(pdf_checks.shutil, "which", lambda name: "/usr/bin/qpdf")
    monkeypatch.setattr(pdf_checks.subprocess, "Popen", _FakePopen)
    pdf = tmp_path / "ok.pdf"
    pdf.write_bytes(fixtures.MINIMAL_PDF)
    verdict = pdf_checks.check_pdf(pdf)
    assert verdict.suspicious and "pdf_too_complex" in verdict.flags


def test_structural_html_warn_and_scanner_error(tmp_path: Path) -> None:
    from app.storage.scan.clamav import ClamavResult

    html = tmp_path / "page.html"
    html.write_text("<html><script>x</script></html>")
    report = scan_file(html, clamav_mode="off")
    assert report.structural_verdict == "warn"
    assert report.ready_allowed

    class ErrScanner:
        def scan_file(self, path: Path) -> ClamavResult:
            return ClamavResult(status="error", detail="timeout")

    png = tmp_path / "i.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    report = scan_file(png, clamav_mode="on", scanner=ErrScanner())
    assert report.scan_status == "error" and not report.ready_allowed
