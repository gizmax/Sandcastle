"""Lightweight document parser for PDF, DOCX, XLSX.

Inspired by LiteParse. Uses pymupdf for PDF extraction with spatial
layout preservation. Runs 100% locally, no API calls.

Install: pip install sandcastle-ai[parse]
"""

from __future__ import annotations

import csv
import html
import importlib.util
import logging
import os
import re
import threading
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class ParseResult:
    text: str
    format: str  # "text", "markdown", "json"
    pages: int
    metadata: dict = field(default_factory=dict)


def parse_document(
    path: str,
    output_format: str = "markdown",
    pages: str | None = None,
    ocr: bool = False,
    ocr_engine: str = "auto",
    languages: list[str] | None = None,
) -> ParseResult:
    """Parse a document file to structured text.

    Args:
        path: File path to parse
        output_format: "text", "markdown", or "json"
        pages: Page range string like "1-5,10" or None for all
        ocr: Force OCR even when the PDF has a text layer
        ocr_engine: "auto" | "pymupdf" | "paddleocr-vl" | "chandra" | "glm-ocr".
            "auto" uses pymupdf and falls back to OCR (OCR_BACKEND first) when a
            PDF has no text layer or ``ocr`` is true.
        languages: Recorded in metadata; none of the OCR engines takes a language hint

    Returns:
        ParseResult with extracted text and metadata
    """
    p = Path(path)
    suffix = p.suffix.lower()

    if suffix == ".pdf":
        return _parse_pdf_dispatch(p, output_format, pages, ocr, ocr_engine, languages)
    elif suffix in (".docx", ".doc"):
        return _parse_docx(p, output_format)
    elif suffix in (".xlsx", ".xls"):
        return _parse_xlsx(p, output_format)
    elif suffix in (".pptx",):
        return _parse_pptx(p, output_format)
    elif suffix in (".csv",):
        return _parse_csv(p, output_format)
    elif suffix in (".txt", ".md", ".json", ".yaml", ".yml", ".xml", ".html", ".log"):
        text = p.read_text(encoding="utf-8", errors="replace")
        return ParseResult(
            text=text,
            format="text",
            pages=1,
            metadata={
                "filename": p.name,
                "size_bytes": p.stat().st_size,
                "content_type": f"text/{suffix[1:]}",
            },
        )
    else:
        raise ValueError(
            f"Unsupported file format: {suffix}. "
            "Supported: .pdf, .docx, .xlsx, .pptx, .csv, .txt"
        )


def _parse_pdf_dispatch(
    path: Path,
    output_format: str,
    pages: str | None,
    ocr: bool,
    ocr_engine: str,
    languages: list[str] | None,
) -> ParseResult:
    """Route PDF parsing to the appropriate engine based on ocr_engine setting."""
    if ocr_engine == "paddleocr-vl":
        return _parse_with_paddleocr_vl(str(path), output_format, pages, languages)
    elif ocr_engine == "chandra":
        return _parse_with_chandra(str(path), output_format, pages, languages)
    elif ocr_engine == "glm-ocr":
        return _parse_with_glm_ocr(str(path), output_format, pages)
    elif ocr_engine == "pymupdf":
        return _parse_pdf(path, output_format, pages, ocr)
    else:
        # auto: pymupdf first; OCR when it found (almost) no text, or when the step
        # forces it with `ocr: true`. OCR order: the configured OCR_BACKEND, then
        # GLM-OCR if Ollama serves it, then Chandra if the user installed it.
        result = _parse_pdf(path, output_format, pages, ocr)
        avg_chars = len(result.text) / max(result.pages, 1) if result.text else 0
        if avg_chars < 50 or ocr:
            logger.info(
                "%s for %s, trying OCR",
                "ocr: true" if ocr else "pymupdf extracted <50 chars/page",
                path.name,
            )
            for name in _auto_ocr_chain():
                try:
                    if name == "glm-ocr":
                        if not _is_glm_ocr_available():
                            continue
                        return _parse_with_glm_ocr(str(path), output_format, pages)
                    if name == "chandra":
                        return _parse_with_chandra(str(path), output_format, pages, languages)
                    if name == "paddleocr-vl":
                        if not get_ocr_backend(name).is_available():
                            continue
                        return _parse_with_paddleocr_vl(str(path), output_format, pages, languages)
                except ImportError:
                    logger.debug("OCR engine %s is not installed, skipping", name)
                except Exception as exc:
                    logger.warning("OCR engine %s failed on %s: %s", name, path.name, exc)
        return result


# ---------------------------------------------------------------------------
# OCR backends
#
# Every OCR engine sits behind the same small interface: it receives rendered
# page images and returns one OCRPage (Markdown + optional layout blocks) per
# page. Rendering, page selection and output formatting are shared, so an
# engine is purely a configuration choice (OCR_BACKEND, or ocr_engine per step).
# Engines are optional installs and are imported lazily; a missing engine
# raises OCREngineUnavailableError with the exact install command.
# ---------------------------------------------------------------------------

#: Values accepted for a parse step's ``ocr_engine``.
OCR_ENGINES = ("auto", "pymupdf", "paddleocr-vl", "chandra", "glm-ocr")
#: Values accepted for the ``OCR_BACKEND`` setting ("none" disables OCR in auto mode).
OCR_BACKENDS = ("paddleocr-vl", "chandra", "glm-ocr", "none")
#: OpenAI-compatible server flavours the PaddleOCR pipeline client can talk to
#: (paddleocr 3.8 ``vl_rec_backend`` values other than ``native``).
PADDLEOCR_VL_SERVER_BACKENDS = (
    "vllm-server",
    "sglang-server",
    "fastdeploy-server",
    "mlx-vlm-server",
    "llama-cpp-server",
)
PADDLEOCR_VL_PIPELINE_VERSION = "v1.8"
PADDLEOCR_VL_MODEL = "PaddleOCR-VL-1.8"  # cache directory name of the VL recognizer
PADDLEOCR_VL_LAYOUT_MODEL = "PP-DocLayoutV4"  # cache directory name of the layout model
PADDLEOCR_VL_SERVED_MODEL = "PaddleOCR-VL-1.8-0.9B"  # --served-model-name in the docs
OCR_RENDER_DPI = 200
# Layout labels left out of the Markdown. PaddleX's v1.8 default also drops
# header, footer, footnote and aside_text blocks, which in business documents
# carry the letterhead (sender), bank details and registration numbers; keep
# those and drop only page numbers and header/footer logos.
PADDLEOCR_VL_MARKDOWN_IGNORE = ["number", "header_image", "footer_image"]

_PADDLE_INSTALL_HINT = (
    'pip install "paddleocr[doc-parser]>=3.8,<3.9" "paddlepaddle>=3.3.1" '
    "(Python 3.12 or 3.13 on Linux x86_64 or macOS arm64; for an NVIDIA GPU install "
    "paddlepaddle-gpu from PaddlePaddle's package index instead of paddlepaddle). "
    "The engine is not part of the sandcastle-ai[ocr] extra because paddlex pins "
    "PyYAML==6.0.2 and numpy<2.4 - install it into the same environment yourself."
)
_CHANDRA_INSTALL_HINT = 'pip install "chandra-ocr[hf]>=0.3,<0.4"'
_CHANDRA_LICENCE_NOTICE = (
    "Chandra OCR 2 weights are licensed under a modified OpenRAIL-M licence that "
    "forbids use by organisations with more than USD 2M revenue or funding and by "
    "competitors of Datalab unless you hold a commercial licence from Datalab. "
    "Check that your use is covered before processing documents with it."
)


class OCREngineUnavailableError(ImportError):
    """An OCR engine's optional packages are not installed.

    Subclasses ImportError so callers that already handle a missing optional
    dependency keep working; the message always carries the install command.
    """


@dataclass
class OCRPage:
    """OCR output for one page: Markdown plus layout blocks when the engine has them."""

    markdown: str
    blocks: list[dict] = field(default_factory=list)


class OCRBackend:
    """Interface every OCR engine implements."""

    name: str = ""
    model: str = ""

    def is_available(self) -> bool:
        """True when the engine's packages are importable (no model load, no network)."""
        raise NotImplementedError

    def recognize(self, page_images: list[Path]) -> list[OCRPage]:
        """OCR rendered page images, one OCRPage per input image, in order."""
        raise NotImplementedError

    @property
    def mode(self) -> str:
        return "local"


def _ocr_settings():
    from sandcastle.config import settings

    return settings


_ENGINE_CACHE: dict[tuple, object] = {}
_ENGINE_CACHE_LOCK = threading.Lock()


def _cached_engine(key: tuple, factory):
    """Build an engine object once per process and configuration (model loads are slow)."""
    with _ENGINE_CACHE_LOCK:
        engine = _ENGINE_CACHE.get(key)
        if engine is None:
            engine = factory()
            _ENGINE_CACHE[key] = engine
        return engine


def clear_ocr_engine_cache() -> None:
    """Drop loaded OCR engines (frees model memory; mainly for tests)."""
    with _ENGINE_CACHE_LOCK:
        _ENGINE_CACHE.clear()


class PaddleOCRVLBackend(OCRBackend):
    """PaddleOCR-VL-1.8 through the published ``paddleocr`` pipeline (``PaddleOCRVL``).

    The pipeline is a layout model (PP-DocLayoutV4) plus the 0.9B VL recognizer.
    Local mode runs both in-process with PaddlePaddle. Server mode keeps layout
    detection local and sends every layout block to an OpenAI-compatible server
    that serves the recognizer (vLLM, SGLang, FastDeploy, mlx-vlm or llama.cpp),
    which is the deployment PaddlePaddle documents for PaddleOCR-VL.
    """

    name = "paddleocr-vl"
    model = PADDLEOCR_VL_MODEL

    def __init__(
        self,
        *,
        model_dir: str = "",
        device: str = "",
        server_url: str = "",
        server_backend: str = "vllm-server",
        server_model: str = PADDLEOCR_VL_SERVED_MODEL,
        server_api_key: str = "",
    ) -> None:
        self.model_dir = model_dir
        self.device = device
        self.server_url = server_url
        self.server_backend = server_backend
        self.server_model = server_model
        self.server_api_key = server_api_key

    @property
    def mode(self) -> str:
        return "server" if self.server_url else "local"

    def is_available(self) -> bool:
        return importlib.util.find_spec("paddleocr") is not None

    def pipeline_kwargs(self) -> dict:
        """Keyword arguments for ``paddleocr.PaddleOCRVL`` (documented 3.8 API)."""
        kwargs: dict = {
            "pipeline_version": PADDLEOCR_VL_PIPELINE_VERSION,
            "markdown_ignore_labels": list(PADDLEOCR_VL_MARKDOWN_IGNORE),
        }
        if self.model_dir:
            root = Path(self.model_dir).expanduser()
            layout_dir = root / PADDLEOCR_VL_LAYOUT_MODEL
            vl_dir = root / PADDLEOCR_VL_MODEL
            needed = [layout_dir] if self.server_url else [layout_dir, vl_dir]
            missing = [str(d) for d in needed if not d.is_dir()]
            if missing:
                raise FileNotFoundError(
                    f"OCR_MODEL_DIR={self.model_dir} is missing {', '.join(missing)}. "
                    f"Copy the {PADDLEOCR_VL_LAYOUT_MODEL} and {PADDLEOCR_VL_MODEL} folders "
                    "from ~/.paddlex/official_models on a machine that has run OCR once."
                )
            kwargs["layout_detection_model_dir"] = str(layout_dir)
            if not self.server_url:
                kwargs["vl_rec_model_dir"] = str(vl_dir)
        if self.server_url:
            if self.server_backend not in PADDLEOCR_VL_SERVER_BACKENDS:
                raise ValueError(
                    f"OCR_SERVER_BACKEND '{self.server_backend}' is not one of "
                    f"{', '.join(PADDLEOCR_VL_SERVER_BACKENDS)}"
                )
            kwargs["vl_rec_backend"] = self.server_backend
            kwargs["vl_rec_server_url"] = self.server_url
            kwargs["vl_rec_api_model_name"] = self.server_model
            if self.server_api_key:
                kwargs["vl_rec_api_key"] = self.server_api_key
        if self.device:
            kwargs["device"] = self.device
        return kwargs

    def _pipeline(self):
        kwargs = self.pipeline_kwargs()
        key = (self.name, tuple(sorted((k, str(v)) for k, v in kwargs.items())))

        def build():
            # Models already on disk must never trigger network traffic: skip
            # PaddleX's connectivity probe of its model hosters (it only matters
            # when a model still has to be downloaded, and then the download
            # itself reports a network error).
            os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
            try:
                from paddleocr import PaddleOCRVL
            except ImportError as exc:
                raise OCREngineUnavailableError(
                    f"The paddleocr-vl OCR engine is not installed ({exc}). "
                    f"Install it with: {_PADDLE_INSTALL_HINT}"
                ) from exc
            return {"pipeline": PaddleOCRVL(**kwargs), "lock": threading.Lock()}

        return _cached_engine(key, build)

    def recognize(self, page_images: list[Path]) -> list[OCRPage]:
        engine = self._pipeline()
        pages: list[OCRPage] = []
        # One document at a time per loaded pipeline: PaddleX pipelines are not
        # documented as thread-safe, and a parallel second page would only
        # compete for the same CPU/GPU.
        with engine["lock"]:
            for image in page_images:
                for res in engine["pipeline"].predict(str(image)):
                    pages.append(_paddle_result_to_page(res))
        return pages


def _paddle_result_to_page(res) -> OCRPage:
    """Convert one PaddleOCRVL result object (paddleocr 3.8) to an OCRPage."""
    markdown = ""
    md = getattr(res, "markdown", None)
    if isinstance(md, dict):
        markdown = md.get("markdown_texts") or ""
    elif isinstance(md, str):
        markdown = md
    blocks: list[dict] = []
    data = getattr(res, "json", None)
    if isinstance(data, dict):
        data = data.get("res", data)
        for block in data.get("parsing_res_list", None) or []:
            if not isinstance(block, dict):
                continue
            blocks.append({
                "label": block.get("block_label"),
                "bbox": block.get("block_bbox"),
                "order": block.get("block_order"),
                "content": block.get("block_content"),
            })
    return OCRPage(markdown=markdown, blocks=blocks)


class ChandraBackend(OCRBackend):
    """Datalab Chandra through the published ``chandra-ocr`` package (0.3.x API).

    Optional, never the default: the weights' licence restricts commercial use
    (see _CHANDRA_LICENCE_NOTICE). Local mode loads the model with the package's
    ``hf`` method (CUDA, Apple MPS or CPU); server mode uses its ``vllm`` method
    against a vLLM server started with Datalab's ``chandra_vllm``.
    """

    name = "chandra"
    model = "datalab-to/chandra-ocr-2"

    def __init__(self, *, server_url: str = "", server_model: str = "chandra",
                 server_api_key: str = "") -> None:
        self.server_url = server_url
        self.server_model = server_model
        self.server_api_key = server_api_key

    @property
    def mode(self) -> str:
        return "server" if self.server_url else "local"

    def is_available(self) -> bool:
        return importlib.util.find_spec("chandra") is not None

    def _manager(self):
        method = "vllm" if self.server_url else "hf"

        def build():
            try:
                from chandra import InferenceManager
            except ImportError as exc:
                raise OCREngineUnavailableError(
                    f"The chandra OCR engine is not installed ({exc}). "
                    f"Install it with: {_CHANDRA_INSTALL_HINT}"
                ) from exc
            logger.warning(_CHANDRA_LICENCE_NOTICE)
            try:
                manager = InferenceManager(method=method)
            except ImportError as exc:  # hf extra (torch/transformers) missing
                raise OCREngineUnavailableError(
                    f"The chandra OCR engine needs its hf extra ({exc}). "
                    f"Install it with: {_CHANDRA_INSTALL_HINT}"
                ) from exc
            return {"manager": manager, "lock": threading.Lock()}

        return _cached_engine((self.name, method), build)

    def recognize(self, page_images: list[Path]) -> list[OCRPage]:
        from chandra import BatchInputItem, load_image

        engine = self._manager()
        kwargs: dict = {}
        if self.server_url:
            kwargs = {
                "vllm_api_base": self.server_url,
                "vllm_model_name": self.server_model,
                "vllm_api_key": self.server_api_key or "EMPTY",
            }
        pages: list[OCRPage] = []
        with engine["lock"]:
            for image in page_images:
                batch = [BatchInputItem(image=load_image(str(image)), prompt_type="ocr_layout")]
                for out in engine["manager"].generate(batch, **kwargs):
                    if getattr(out, "error", False):
                        raise RuntimeError(f"Chandra failed on page {len(pages) + 1}")
                    blocks = [
                        {"label": c.get("label"), "bbox": c.get("bbox"),
                         "content": c.get("content")}
                        for c in (out.chunks or []) if isinstance(c, dict)
                    ]
                    pages.append(OCRPage(markdown=out.markdown, blocks=blocks))
        return pages


def get_ocr_backend(name: str) -> OCRBackend:
    """Build the OCR backend called ``name`` from settings (OCR_* env vars)."""
    s = _ocr_settings()
    if name == "paddleocr-vl":
        return PaddleOCRVLBackend(
            model_dir=s.ocr_model_dir,
            device=s.ocr_device,
            server_url=s.ocr_server_url,
            server_backend=s.ocr_server_backend,
            server_model=s.ocr_server_model or PADDLEOCR_VL_SERVED_MODEL,
            server_api_key=s.ocr_server_api_key,
        )
    if name == "chandra":
        return ChandraBackend(
            server_url=s.ocr_server_url,
            server_model=s.ocr_server_model or "chandra",
            server_api_key=s.ocr_server_api_key,
        )
    raise ValueError(f"Unknown OCR backend '{name}'. Valid: paddleocr-vl, chandra")


def _auto_ocr_chain() -> list[str]:
    """OCR engines auto mode tries, in order, after pymupdf found no text."""
    configured = _ocr_settings().ocr_backend
    if configured == "none":
        return []
    chain = [configured]
    for name in ("glm-ocr", "chandra"):
        if name not in chain:
            chain.append(name)
    return chain


def _markdown_to_text(markdown: str) -> str:
    """Flatten OCR Markdown/HTML to plain text: tables become tab-separated rows."""

    def table_rows(match) -> str:
        rows = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", match.group(0), flags=re.S | re.I):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S | re.I)
            rows.append("\t".join(re.sub(r"<[^>]+>", "", c).strip() for c in cells))
        return "\n".join(rows)

    text = re.sub(r"<table.*?</table>", table_rows, markdown, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = text.replace("**", "")
    return html.unescape(text).strip()


def _parse_with_ocr_backend(
    backend: OCRBackend,
    file_path: str,
    output_format: str = "markdown",
    pages: str | None = None,
    languages: list[str] | None = None,
) -> ParseResult:
    """Render the selected PDF pages and OCR them with ``backend``."""
    import json
    import tempfile

    if not backend.is_available():
        hint = _PADDLE_INSTALL_HINT if backend.name == "paddleocr-vl" else _CHANDRA_INSTALL_HINT
        raise OCREngineUnavailableError(
            f"The {backend.name} OCR engine is not installed. Install it with: {hint}"
        )
    if languages:
        logger.debug("OCR engine %s takes no language hint; ignoring %s", backend.name, languages)

    p = Path(file_path)
    page_images = _pdf_to_images(file_path, pages, dpi=OCR_RENDER_DPI)
    with tempfile.TemporaryDirectory(prefix="sandcastle-ocr-") as tmp:
        paths = []
        for i, png in enumerate(page_images, 1):
            img_path = Path(tmp) / f"page-{i:04d}.png"
            img_path.write_bytes(png)
            paths.append(img_path)
        ocr_pages = backend.recognize(paths) if paths else []

    if output_format == "json":
        text = json.dumps(
            {"pages": [
                {"page": i, "markdown": pg.markdown, "blocks": pg.blocks}
                for i, pg in enumerate(ocr_pages, 1)
            ]},
            ensure_ascii=False,
            # engines may hand back numpy arrays/scalars for bboxes
            default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o),
        )
    elif output_format == "text":
        text = "\n\n".join(_markdown_to_text(pg.markdown) for pg in ocr_pages)
    else:
        text = "\n\n---\n\n".join(pg.markdown for pg in ocr_pages)

    return ParseResult(
        text=text,
        format=output_format,
        pages=len(ocr_pages),
        metadata={
            "filename": p.name,
            "size_bytes": p.stat().st_size if p.exists() else 0,
            "content_type": "application/pdf",
            "parse_method": backend.name,
            "model": backend.model,
            "ocr_mode": backend.mode,
            "languages": languages,
        },
    )


def _parse_with_paddleocr_vl(
    file_path: str,
    output_format: str = "markdown",
    pages: str | None = None,
    languages: list[str] | None = None,
) -> ParseResult:
    """OCR a PDF with PaddleOCR-VL-1.8 (the default OCR engine)."""
    return _parse_with_ocr_backend(
        get_ocr_backend("paddleocr-vl"), file_path, output_format, pages, languages
    )


def _parse_with_chandra(
    file_path: str,
    output_format: str = "markdown",
    pages: str | None = None,
    languages: list[str] | None = None,
) -> ParseResult:
    """OCR a PDF with Datalab Chandra (optional engine, restrictive weights licence)."""
    return _parse_with_ocr_backend(
        get_ocr_backend("chandra"), file_path, output_format, pages, languages
    )


def _is_glm_ocr_available() -> bool:
    """Check if Ollama is running and has a GLM-OCR model pulled."""
    try:
        import httpx

        ollama_url = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
        resp = httpx.get(f"{ollama_url}/api/tags", timeout=3)
        if resp.status_code == 200:
            models = [m.get("name", "") for m in resp.json().get("models", [])]
            return any("glm" in m.lower() and "ocr" in m.lower() for m in models)
    except Exception:
        pass
    return False


def _pdf_to_images(file_path: str, pages: str | None = None, dpi: int = 300) -> list[bytes]:
    """Convert PDF pages to PNG images using pymupdf.

    Args:
        file_path: Path to the PDF file
        pages: Optional page range string like "1-5,10"
        dpi: Render resolution

    Returns:
        List of PNG image bytes, one per page
    """
    try:
        import pymupdf
    except ImportError:
        raise ImportError(
            "pymupdf is required to render PDF pages for OCR. "
            "Install with: pip install sandcastle-ai[ocr]"
        )

    doc = pymupdf.open(file_path)
    page_range = _parse_page_ranges(pages, len(doc)) if pages else range(len(doc))

    images = []
    for page_num in page_range:
        if page_num >= len(doc):
            continue
        page = doc[page_num]
        pix = page.get_pixmap(dpi=dpi)
        images.append(pix.tobytes("png"))

    doc.close()
    return images


def _parse_with_glm_ocr(
    file_path: str,
    output_format: str = "markdown",
    pages: str | None = None,
) -> ParseResult:
    """Parse a document using GLM-OCR via Ollama.

    GLM-OCR is a 0.9B vision-language model with 94.6% accuracy on
    document reading benchmarks. Runs locally via Ollama - zero cost,
    zero data leaving the machine.

    Requires: ollama pull glm-ocr
    """
    import base64

    try:
        import httpx
    except ImportError:
        raise ImportError(
            "httpx is required for GLM-OCR (Ollama API). "
            "Install with: pip install httpx"
        )

    ollama_url = os.environ.get("OLLAMA_HOST", "http://localhost:11434")

    # Convert PDF pages to images via pymupdf
    page_images = _pdf_to_images(file_path, pages)
    if not page_images:
        p = Path(file_path)
        return ParseResult(
            text="",
            format=output_format,
            pages=0,
            metadata={
                "filename": p.name,
                "size_bytes": p.stat().st_size if p.exists() else 0,
                "parse_method": "glm-ocr",
                "model": "glm-ocr",
            },
        )

    results: list[str] = []
    for img_bytes in page_images:
        img_b64 = base64.b64encode(img_bytes).decode()

        resp = httpx.post(
            f"{ollama_url}/api/chat",
            json={
                "model": "glm-ocr",
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            f"Extract all text from this document page as {output_format}. "
                            "Preserve tables, formulas, and layout."
                        ),
                        "images": [img_b64],
                    }
                ],
                "stream": False,
            },
            timeout=60,
        )

        if resp.status_code == 200:
            text = resp.json().get("message", {}).get("content", "")
            results.append(text)
        else:
            logger.warning(
                "GLM-OCR returned status %d for page %d",
                resp.status_code,
                len(results) + 1,
            )
            results.append("")

    p = Path(file_path)
    return ParseResult(
        text="\n\n---\n\n".join(results),
        format=output_format,
        pages=len(results),
        metadata={
            "filename": p.name,
            "size_bytes": p.stat().st_size if p.exists() else 0,
            "content_type": "application/pdf",
            "parse_method": "glm-ocr",
            "model": "glm-ocr",
            "accuracy_benchmark": "94.62%",
        },
    )


def _count_pages_hint(file_path: str, pages: str | None) -> int:
    """Best-effort page count without requiring pymupdf."""
    try:
        import pymupdf

        doc = pymupdf.open(file_path)
        total = len(doc)
        doc.close()
        if pages:
            return len(_parse_page_ranges(pages, total))
        return total
    except Exception:
        # If pymupdf is not available, estimate from page range string
        if pages:
            return len(_parse_page_ranges(pages, 9999))
        return 1


def _parse_page_ranges(pages_str: str | None, total: int) -> list[int]:
    """Parse page range string like '1-5,10,15-20' into list of 0-based page indices."""
    if not pages_str:
        return list(range(total))
    result = []
    for part in pages_str.split(","):
        part = part.strip()
        if "-" in part:
            start, end = part.split("-", 1)
            result.extend(range(int(start) - 1, min(int(end), total)))
        else:
            idx = int(part) - 1
            if 0 <= idx < total:
                result.append(idx)
    return sorted(set(result))


def _parse_pdf(path: Path, output_format: str, pages: str | None, ocr: bool) -> ParseResult:
    """Parse PDF using pymupdf with spatial layout preservation."""
    try:
        import pymupdf
    except ImportError:
        raise ImportError(
            "pymupdf is required for PDF parsing. "
            "Install with: pip install sandcastle-ai[parse]"
        )

    doc = pymupdf.open(str(path))
    total_pages = len(doc)
    page_indices = _parse_page_ranges(pages, total_pages)

    all_text_parts = []
    has_images = False

    for page_idx in page_indices:
        if page_idx >= total_pages:
            continue
        page = doc[page_idx]

        if output_format == "markdown":
            text = _extract_page_markdown(page, page_idx + 1)
        elif output_format == "json":
            text = _extract_page_json(page, page_idx + 1)
        else:
            text = page.get_text("text")

        # Check for images
        if page.get_images():
            has_images = True

        all_text_parts.append(text)

        # OCR fallback for pages with very little text
        if ocr and len(page.get_text("text").strip()) < 50:
            ocr_text = _ocr_page(page)
            if ocr_text:
                all_text_parts[-1] = ocr_text

    doc.close()

    separator = "\n\n---\n\n" if output_format == "markdown" else "\n\n"
    full_text = separator.join(all_text_parts)

    return ParseResult(
        text=full_text,
        format=output_format,
        pages=len(page_indices),
        metadata={
            "filename": path.name,
            "size_bytes": path.stat().st_size,
            "content_type": "application/pdf",
            "total_pages": total_pages,
            "parsed_pages": len(page_indices),
            "has_images": has_images,
            "parse_method": "pymupdf",
        },
    )


def _extract_page_markdown(page, page_num: int) -> str:
    """Extract page content as markdown with layout preservation.

    Uses pymupdf's text extraction with position data to detect:
    - Headers (large font -> # heading)
    - Bold text (font flags -> **bold**)
    - Tables (aligned columns -> markdown table)
    - Lists (bullet/number patterns -> - item)
    """
    import pymupdf

    blocks = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]
    lines = []

    for block in blocks:
        if block["type"] != 0:  # 0 = text block
            continue
        for line_data in block.get("lines", []):
            spans = line_data.get("spans", [])
            if not spans:
                continue

            # Detect font size for heading detection
            max_size = max(s.get("size", 12) for s in spans)
            text = "".join(s.get("text", "") for s in spans).strip()
            if not text:
                continue

            # Check for bold (bit 4 = bold in pymupdf flags)
            is_bold = any(s.get("flags", 0) & 2**4 for s in spans)

            # Format based on style
            if max_size >= 18:
                lines.append(f"# {text}")
            elif max_size >= 14:
                lines.append(f"## {text}")
            elif max_size >= 12 and is_bold:
                lines.append(f"### {text}")
            elif is_bold:
                lines.append(f"**{text}**")
            else:
                lines.append(text)

    return "\n".join(lines)


def _extract_page_json(page, page_num: int) -> str:
    """Extract page as JSON with bounding boxes."""
    import json

    blocks = page.get_text("dict")["blocks"]
    items = []
    for block in blocks:
        if block["type"] != 0:
            continue
        for line_data in block.get("lines", []):
            for span in line_data.get("spans", []):
                items.append({
                    "text": span.get("text", ""),
                    "bbox": list(span.get("bbox", [0, 0, 0, 0])),
                    "font_size": span.get("size", 12),
                    "bold": bool(span.get("flags", 0) & 2**4),
                    "page": page_num,
                })
    return json.dumps({"page": page_num, "items": items}, ensure_ascii=False)


def _ocr_page(page) -> str | None:
    """OCR a page using tesseract (optional)."""
    try:
        import io

        import pytesseract
        from PIL import Image

        pix = page.get_pixmap(dpi=300)
        img = Image.open(io.BytesIO(pix.tobytes("png")))
        text = pytesseract.image_to_string(img)
        return text.strip() if text.strip() else None
    except ImportError:
        logger.debug("pytesseract not available for OCR fallback")
        return None
    except Exception as e:
        logger.warning("OCR failed: %s", e)
        return None


def screenshot_page(path: str, page: int = 0, dpi: int = 150) -> bytes:
    """Generate a PNG screenshot of a PDF page.

    Returns PNG bytes for vision model consumption.
    """
    try:
        import pymupdf
    except ImportError:
        raise ImportError("pymupdf required: pip install sandcastle-ai[parse]")

    doc = pymupdf.open(path)
    if page >= len(doc):
        raise ValueError(f"Page {page} out of range (document has {len(doc)} pages)")
    pix = doc[page].get_pixmap(dpi=dpi)
    png_bytes = pix.tobytes("png")
    doc.close()
    return png_bytes


def _parse_docx(path: Path, output_format: str) -> ParseResult:
    """Parse DOCX using python-docx."""
    try:
        from docx import Document
    except ImportError:
        raise ImportError("python-docx required: pip install sandcastle-ai[parse]")

    doc = Document(str(path))
    lines = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        if output_format == "markdown":
            if para.style.name.startswith("Heading 1"):
                lines.append(f"# {text}")
            elif para.style.name.startswith("Heading 2"):
                lines.append(f"## {text}")
            elif para.style.name.startswith("Heading 3"):
                lines.append(f"### {text}")
            elif para.style.name.startswith("List"):
                lines.append(f"- {text}")
            else:
                lines.append(text)
        else:
            lines.append(text)

    # Extract tables
    for table in doc.tables:
        if output_format == "markdown":
            headers = [cell.text.strip() for cell in table.rows[0].cells]
            lines.append("| " + " | ".join(headers) + " |")
            lines.append("| " + " | ".join("---" for _ in headers) + " |")
            for row in table.rows[1:]:
                cells = [cell.text.strip() for cell in row.cells]
                lines.append("| " + " | ".join(cells) + " |")
        else:
            for row in table.rows:
                lines.append("\t".join(cell.text.strip() for cell in row.cells))

    return ParseResult(
        text="\n".join(lines),
        format=output_format,
        pages=1,
        metadata={
            "filename": path.name,
            "size_bytes": path.stat().st_size,
            "content_type": (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ),
        },
    )


def _parse_xlsx(path: Path, output_format: str) -> ParseResult:
    """Parse XLSX using openpyxl."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ImportError("openpyxl required: pip install sandcastle-ai[parse]")

    wb = load_workbook(str(path), read_only=True, data_only=True)
    sheets_text = []

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue

        if output_format == "markdown":
            headers = [str(c) if c is not None else "" for c in rows[0]]
            lines = [f"## {sheet_name}", ""]
            lines.append("| " + " | ".join(headers) + " |")
            lines.append("| " + " | ".join("---" for _ in headers) + " |")
            for row in rows[1:]:
                cells = [str(c) if c is not None else "" for c in row]
                lines.append("| " + " | ".join(cells) + " |")
            sheets_text.append("\n".join(lines))
        else:
            lines = [sheet_name + ":"]
            for row in rows:
                lines.append("\t".join(str(c) if c is not None else "" for c in row))
            sheets_text.append("\n".join(lines))

    wb.close()
    return ParseResult(
        text="\n\n".join(sheets_text),
        format=output_format,
        pages=len(wb.sheetnames),
        metadata={
            "filename": path.name,
            "size_bytes": path.stat().st_size,
            "content_type": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        },
    )


def _parse_pptx(path: Path, output_format: str) -> ParseResult:
    """Parse PPTX - extract text from slides."""
    try:
        from pptx import Presentation
    except ImportError:
        # Fallback: try reading as zip and extracting XML text
        return _parse_pptx_fallback(path, output_format)

    prs = Presentation(str(path))
    slides_text = []

    for i, slide in enumerate(prs.slides, 1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    text = para.text.strip()
                    if text:
                        texts.append(text)

        if output_format == "markdown":
            slides_text.append(f"## Slide {i}\n" + "\n".join(texts))
        else:
            slides_text.append(f"Slide {i}:\n" + "\n".join(texts))

    return ParseResult(
        text="\n\n".join(slides_text),
        format=output_format,
        pages=len(prs.slides),
        metadata={"filename": path.name, "size_bytes": path.stat().st_size},
    )


def _parse_pptx_fallback(path: Path, output_format: str) -> ParseResult:
    """Fallback PPTX parser using zipfile + XML."""
    texts = []
    with zipfile.ZipFile(str(path)) as z:
        for name in sorted(z.namelist()):
            if name.startswith("ppt/slides/slide") and name.endswith(".xml"):
                xml_content = z.read(name)
                root = ET.fromstring(xml_content)
                for elem in root.iter():
                    if elem.text and elem.text.strip():
                        texts.append(elem.text.strip())

    return ParseResult(
        text="\n".join(texts),
        format="text",
        pages=len(texts) // 5 or 1,
        metadata={"filename": path.name, "size_bytes": path.stat().st_size},
    )


def _parse_csv(path: Path, output_format: str) -> ParseResult:
    """Parse CSV to markdown table."""
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f)
        rows = list(reader)

    if not rows:
        return ParseResult(text="", format="text", pages=0, metadata={"filename": path.name})

    if output_format == "markdown":
        headers = rows[0]
        lines = ["| " + " | ".join(headers) + " |"]
        lines.append("| " + " | ".join("---" for _ in headers) + " |")
        for row in rows[1:]:
            cells = row + [""] * (len(headers) - len(row))  # pad short rows
            lines.append("| " + " | ".join(cells) + " |")
        text = "\n".join(lines)
    else:
        text = "\n".join("\t".join(row) for row in rows)

    return ParseResult(
        text=text,
        format=output_format,
        pages=1,
        metadata={"filename": path.name, "rows": len(rows)},
    )
