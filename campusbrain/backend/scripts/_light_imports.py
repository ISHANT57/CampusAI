"""Let the key-free eval scripts import the app without the extraction stack.

PDF/OCR/partitioning (PyMuPDF, PaddleOCR, cv2, unstructured) is ~1 GB of
wheels that CI does not install (see the Brain workflow). The eval corpus is
markdown, so those libraries are imported but never called. This registers
the same stubs tests/conftest.py uses, and only for a library that is NOT
installed: a real installation is never shadowed. A stub that is called
raises, so an eval that genuinely needed PDF extraction fails loudly.

Import it before anything from `app`.
"""

from __future__ import annotations

import sys
import types


class _Unavailable:
    def __init__(self, *_args, **_kwargs):
        pass

    def __getattr__(self, _name):
        return _Unavailable()

    def __call__(self, *_args, **_kwargs):
        raise RuntimeError("The extraction stack is not installed here; this eval cannot extract PDFs or images.")


def _stub(name: str, **attrs) -> None:
    if name in sys.modules:
        return
    try:
        __import__(name)
        return
    except ImportError:
        pass
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module


_stub("cv2", imread=_Unavailable(), cvtColor=_Unavailable())
_stub("numpy", array=_Unavailable(), ndarray=_Unavailable)
_stub("fitz", open=_Unavailable(), Document=_Unavailable)
_stub("paddleocr", PaddleOCR=_Unavailable)
_stub("unstructured")
_stub("unstructured.partition")
_stub("unstructured.partition.auto", partition=_Unavailable())
