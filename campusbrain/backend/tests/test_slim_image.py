"""The production image has no OCR stack and no LibreOffice (slim image).

1. The app and its ingestion chain load without PaddleOCR / PaddlePaddle /
   OpenCV importable at all.
2. A PDF with a text layer indexes; a fully scanned one fails with a clear
   message when OCR is off; a mixed one keeps its text pages.
3. With OCR on, it is loaded on first use, and a missing install says so.
4. Legacy .doc/.ppt/.xls are refused at upload.
"""

import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

from app.core.upload_policy import is_supported
from app.services.extraction import router

BACKEND = Path(__file__).resolve().parents[1]


def test_ingestion_loads_with_the_ocr_stack_absent():
    """Run in a fresh interpreter where importing paddle/cv2 raises, the way
    it does in an image built with WITH_OCR=false. Before this change the
    ingestion chain (document_processing_service -> extraction.router)
    imported PaddleOCR at module load: the first upload of any file, even a
    markdown one, pulled PaddlePaddle into the process for good."""
    script = textwrap.dedent("""
        import importlib.abc, sys, types

        BLOCKED = {"paddleocr", "paddle", "paddlepaddle", "cv2"}

        class Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name.split(".")[0] in BLOCKED:
                    raise ImportError(f"{name} is not installed in this image")
                return None

        sys.meta_path.insert(0, Block())

        # The fast test tier does not install the text extractors either;
        # stub them only when absent, exactly as tests/conftest.py does.
        for name in ("fitz", "unstructured", "unstructured.partition", "unstructured.partition.auto"):
            try:
                __import__(name)
            except ImportError:
                sys.modules[name] = types.ModuleType(name)
        sys.modules["unstructured.partition.auto"].partition = None

        import app.main  # noqa: F401
        import app.services.document_processing_service  # noqa: F401  (what the ingestion worker imports)
        loaded = BLOCKED & {m.split(".")[0] for m in sys.modules}
        assert not loaded, loaded
        print("loaded")
    """)
    result = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=os.environ.copy(),
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "loaded" in result.stdout


def _pdf(monkeypatch, *texts):
    monkeypatch.setattr(router, "extract_pdf",
                        lambda content: [{"page_number": i + 1, "text": t} for i, t in enumerate(texts)])


def _ocr_module(calls):
    module = types.SimpleNamespace(
        ocr_pdf_page=lambda content, n: calls.append(n) or f"ocr text of page {n}",
        ocr_image_bytes=lambda content: "ocr image text",
    )
    return module


TEXT = "A page with a real text layer, long enough."


def test_text_pdf_needs_no_ocr(monkeypatch):
    monkeypatch.setattr(router.settings, "ocr_enabled", False)
    _pdf(monkeypatch, TEXT, TEXT)
    assert [p["text"] for p in router.extract("application/pdf", b"%PDF")] == [TEXT, TEXT]


def test_scanned_pdf_fails_clearly_when_ocr_is_off(monkeypatch):
    monkeypatch.setattr(router.settings, "ocr_enabled", False)
    _pdf(monkeypatch, "", "  ")
    with pytest.raises(router.ExtractionError, match="OCR is turned off"):
        router.extract("application/pdf", b"%PDF")


def test_mixed_pdf_keeps_its_text_pages_when_ocr_is_off(monkeypatch):
    monkeypatch.setattr(router.settings, "ocr_enabled", False)
    _pdf(monkeypatch, TEXT, "")
    pages = router.extract("application/pdf", b"%PDF")
    assert pages[0]["text"] == TEXT and pages[1]["text"] == ""


def test_ocr_runs_only_on_textless_pages_when_on(monkeypatch):
    monkeypatch.setattr(router.settings, "ocr_enabled", True)
    calls = []
    monkeypatch.setattr(router, "_ocr", lambda: _ocr_module(calls))
    _pdf(monkeypatch, TEXT, "")
    pages = router.extract("application/pdf", b"%PDF")
    assert calls == [2]
    assert pages[1]["text"] == "ocr text of page 2"


def test_ocr_on_without_the_install_says_so(monkeypatch):
    monkeypatch.setattr(router.settings, "ocr_enabled", True)
    # None in sys.modules makes `import` raise ImportError.
    monkeypatch.setitem(sys.modules, "app.services.extraction.ocr_extractor", None)
    with pytest.raises(router.ExtractionError, match="WITH_OCR"):
        router._ocr()


def test_images_need_ocr(monkeypatch):
    monkeypatch.setattr(router.settings, "ocr_enabled", False)
    with pytest.raises(router.ExtractionError, match="OCR is turned off"):
        router.extract("image/png", b"\x89PNG")


@pytest.mark.parametrize("ext,mime", [
    (".doc", "application/msword"),
    (".ppt", "application/vnd.ms-powerpoint"),
    (".xls", "application/vnd.ms-excel"),
])
def test_legacy_office_formats_are_refused(ext, mime):
    assert not is_supported(ext, mime)
    assert mime not in router.UNSTRUCTURED_MIME_TYPES


def test_modern_office_formats_still_accepted():
    assert is_supported(".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert is_supported(".pdf", "application/pdf")
