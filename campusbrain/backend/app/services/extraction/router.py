import logging

from app.core.config import settings
from app.services.extraction.pdf_extractor import extract_pdf
from app.services.extraction.unstructured_extractor import extract_unstructured

logger = logging.getLogger("extraction")

# Mirrors app/core/upload_policy.py's SUPPORTED_TYPES, minus PDF and images
# (those get their own branches below). partition() from unstructured.auto
# dispatches internally on content_type, so extract_unstructured() itself
# doesn't need a code change per format — only this set, which controls
# whether extract() routes a mime type there at all.
#
# The legacy binary Office formats (.doc/.ppt/.xls) are no longer accepted:
# unstructured converts them by shelling out to LibreOffice, which was most of
# a gigabyte of the image for three formats no corpus in use needed.
UNSTRUCTURED_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # .docx
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",  # .pptx
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # .xlsx
    "text/csv",
    "text/markdown",
    "text/plain",
    "application/json",
    "text/html",
    "application/xml",
    "text/xml",
}

IMAGE_MIME_TYPES = {"image/png", "image/jpeg"}

# Below this many characters, a PDF page is treated as textless (scanned) and
# re-rendered to an image for OCR instead of trusting the near-empty text layer.
OCR_TEXT_LENGTH_THRESHOLD = 20

OCR_DISABLED_MESSAGE = (
    "This file has no text layer (it looks scanned), and OCR is turned off on "
    "this server. Upload a PDF with selectable text, or enable OCR "
    "(OCR_ENABLED=true in an image built with WITH_OCR=true)."
)


class ExtractionError(Exception):
    pass


def _ocr():
    """The OCR module, imported on first use only.

    PaddleOCR pulls in PaddlePaddle and OpenCV. This file used to import them
    at module load, so the first ingestion of ANY file -- a markdown file
    included -- loaded them into the web process, where they stayed. Now a
    text-only workload never loads them, and an image built without them
    (WITH_OCR=false) still ingests."""
    if not settings.ocr_enabled:
        raise ExtractionError(OCR_DISABLED_MESSAGE)
    try:
        from app.services.extraction import ocr_extractor
    except ImportError as exc:
        raise ExtractionError(
            "OCR_ENABLED is true but this image was built without OCR (WITH_OCR=false)."
        ) from exc
    return ocr_extractor


def extract(mime_type: str, content: bytes) -> list[dict]:
    if mime_type == "application/pdf":
        pages = extract_pdf(content)
        textless = [p for p in pages if len(p["text"].strip()) < OCR_TEXT_LENGTH_THRESHOLD]
        if not textless:
            return pages
        if settings.ocr_enabled:
            ocr = _ocr()
            for page in textless:
                page["text"] = ocr.ocr_pdf_page(content, page["page_number"])
            return pages
        if len(textless) == len(pages):
            raise ExtractionError(OCR_DISABLED_MESSAGE)
        # Mixed PDF: index the pages that have text rather than failing all.
        logger.warning("ocr_disabled_skipped_pages count=%d of %d", len(textless), len(pages))
        return pages
    if mime_type in UNSTRUCTURED_MIME_TYPES:
        return extract_unstructured(content, mime_type)
    if mime_type in IMAGE_MIME_TYPES:
        return [{"page_number": 1, "text": _ocr().ocr_image_bytes(content)}]
    raise ExtractionError(f"No extractor available for mime type: {mime_type}")
