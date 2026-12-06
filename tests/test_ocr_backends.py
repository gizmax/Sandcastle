"""Tests for the OCR backend interface in engine/docparse.py.

Unit tests use fake ``paddleocr`` / ``chandra`` modules that mirror the published
APIs (paddleocr 3.8 ``PaddleOCRVL``; chandra-ocr 0.3 ``InferenceManager``), so they
run without the engines installed. The two tests at the bottom drive the real
PaddleOCR-VL-1.8 pipeline and skip cleanly unless paddleocr and the model weights
are present (see docs/design/049-ocr.md for how to run them).
"""

from __future__ import annotations

import importlib.machinery
import json
import logging
import os
import socket
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from sandcastle.engine import docparse
from sandcastle.engine.docparse import (
    OCREngineUnavailableError,
    PaddleOCRVLBackend,
    ParseResult,
    get_ocr_backend,
    parse_document,
)

pymupdf = pytest.importorskip("pymupdf")

FIXTURE = Path(__file__).parent / "fixtures" / "ocr" / "cz_invoice_scan.pdf"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class _Settings:
    """Stand-in for sandcastle.config.settings with the OCR fields."""

    def __init__(self, **kw):
        self.ocr_backend = "paddleocr-vl"
        self.ocr_model_dir = ""
        self.ocr_device = ""
        self.ocr_server_url = ""
        self.ocr_server_backend = "vllm-server"
        self.ocr_server_model = ""
        self.ocr_server_api_key = ""
        self.__dict__.update(kw)


@pytest.fixture(autouse=True)
def _clean_engine_cache():
    docparse.clear_ocr_engine_cache()
    yield
    docparse.clear_ocr_engine_cache()


def _use_settings(monkeypatch, **kw) -> _Settings:
    s = _Settings(**kw)
    monkeypatch.setattr(docparse, "_ocr_settings", lambda: s)
    return s


def _make_pdf(path: Path, pages: list[str]) -> Path:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    doc.save(str(path))
    doc.close()
    return path


class _FakePaddleResult:
    def __init__(self, markdown: str, blocks: list[dict]):
        self.markdown = {"markdown_texts": markdown, "markdown_images": {}}
        self.json = {"res": {"parsing_res_list": blocks}}


def _fake_paddleocr(monkeypatch, outputs: list[str] | None = None):
    """Install a fake ``paddleocr`` module exposing PaddleOCRVL like paddleocr 3.8."""
    mod = types.ModuleType("paddleocr")
    mod.__spec__ = importlib.machinery.ModuleSpec("paddleocr", None)
    calls = {"init": [], "predict": []}
    queue = list(outputs or [])

    class PaddleOCRVL:
        def __init__(self, **kwargs):
            calls["init"].append(kwargs)

        def predict(self, input):
            calls["predict"].append(input)
            assert Path(input).suffix == ".png" and Path(input).exists()
            md = queue.pop(0) if queue else f"page from {Path(input).name}"
            yield _FakePaddleResult(
                md,
                [
                    {
                        "block_label": "text",
                        "block_bbox": [0, 0, 10, 10],
                        "block_order": 1,
                        "block_content": md,
                    }
                ],
            )

    mod.PaddleOCRVL = PaddleOCRVL
    monkeypatch.setitem(sys.modules, "paddleocr", mod)
    return calls


# ---------------------------------------------------------------------------
# PaddleOCR-VL backend - pipeline construction (local, offline dir, server)
# ---------------------------------------------------------------------------


def test_local_mode_kwargs_pin_v18_and_keep_letterheads():
    kw = PaddleOCRVLBackend().pipeline_kwargs()
    assert kw["pipeline_version"] == "v1.8"
    # headers / footers / footnotes stay in the Markdown (letterheads, bank details)
    assert set(kw["markdown_ignore_labels"]) == {"number", "header_image", "footer_image"}
    assert "vl_rec_backend" not in kw
    assert "vl_rec_model_dir" not in kw


def test_model_dir_points_both_models_at_local_folders(tmp_path):
    (tmp_path / "PP-DocLayoutV4").mkdir()
    (tmp_path / "PaddleOCR-VL-1.8").mkdir()
    kw = PaddleOCRVLBackend(model_dir=str(tmp_path), device="cpu").pipeline_kwargs()
    assert kw["layout_detection_model_dir"] == str(tmp_path / "PP-DocLayoutV4")
    assert kw["vl_rec_model_dir"] == str(tmp_path / "PaddleOCR-VL-1.8")
    assert kw["device"] == "cpu"


def test_model_dir_missing_folder_is_actionable(tmp_path):
    (tmp_path / "PP-DocLayoutV4").mkdir()
    with pytest.raises(FileNotFoundError, match="PaddleOCR-VL-1.8"):
        PaddleOCRVLBackend(model_dir=str(tmp_path)).pipeline_kwargs()


def test_server_mode_kwargs_use_documented_vllm_client(tmp_path):
    (tmp_path / "PP-DocLayoutV4").mkdir()  # server mode needs only the layout model
    kw = PaddleOCRVLBackend(
        model_dir=str(tmp_path),
        server_url="http://gpu-box:8118/v1",
        server_api_key="k",
    ).pipeline_kwargs()
    assert kw["vl_rec_backend"] == "vllm-server"
    assert kw["vl_rec_server_url"] == "http://gpu-box:8118/v1"
    assert kw["vl_rec_api_model_name"] == "PaddleOCR-VL-1.8-0.9B"
    assert kw["vl_rec_api_key"] == "k"
    assert "vl_rec_model_dir" not in kw


def test_server_mode_rejects_unknown_backend():
    with pytest.raises(ValueError, match="OCR_SERVER_BACKEND"):
        PaddleOCRVLBackend(server_url="http://x/v1", server_backend="ollama").pipeline_kwargs()


def test_get_ocr_backend_reads_settings(monkeypatch):
    _use_settings(
        monkeypatch,
        ocr_server_url="http://h:8111/",
        ocr_server_backend="mlx-vlm-server",
        ocr_server_model="PaddlePaddle/PaddleOCR-VL-1.8",
    )
    b = get_ocr_backend("paddleocr-vl")
    assert b.mode == "server"
    kw = b.pipeline_kwargs()
    assert kw["vl_rec_backend"] == "mlx-vlm-server"
    assert kw["vl_rec_api_model_name"] == "PaddlePaddle/PaddleOCR-VL-1.8"
    with pytest.raises(ValueError):
        get_ocr_backend("tesseract")


# ---------------------------------------------------------------------------
# parse_document through the fake engine
# ---------------------------------------------------------------------------


def test_parse_markdown_one_entry_per_page(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    calls = _fake_paddleocr(monkeypatch, ["# Faktura\n\nŽluťoučký kůň", "Strana 2"])
    pdf = _make_pdf(tmp_path / "scan.pdf", ["", ""])

    result = parse_document(
        str(pdf), output_format="markdown", ocr_engine="paddleocr-vl", languages=["cs"]
    )

    assert result.text == "# Faktura\n\nŽluťoučký kůň\n\n---\n\nStrana 2"
    assert result.pages == 2
    assert result.metadata["parse_method"] == "paddleocr-vl"
    assert result.metadata["model"] == "PaddleOCR-VL-1.8"
    assert result.metadata["ocr_mode"] == "local"
    assert result.metadata["languages"] == ["cs"]
    assert len(calls["init"]) == 1
    assert len(calls["predict"]) == 2


def test_parse_page_selection_renders_only_requested_pages(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    calls = _fake_paddleocr(monkeypatch)
    pdf = _make_pdf(tmp_path / "scan.pdf", ["", "", ""])

    result = parse_document(str(pdf), ocr_engine="paddleocr-vl", pages="2-3")

    assert result.pages == 2
    assert len(calls["predict"]) == 2


def test_parse_text_format_flattens_tables(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    _fake_paddleocr(
        monkeypatch,
        [
            "## Položky\n\n<table><tr><td>Č.</td><td>Popis</td></tr>"
            "<tr><td>1</td><td>Školení &amp; doprava</td></tr></table>"
        ],
    )
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    result = parse_document(str(pdf), output_format="text", ocr_engine="paddleocr-vl")

    assert result.text == "Položky\n\nČ.\tPopis\n1\tŠkolení & doprava"
    assert result.format == "text"


def test_parse_json_format_keeps_layout_blocks(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    _fake_paddleocr(monkeypatch, ["Text"])
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    result = parse_document(str(pdf), output_format="json", ocr_engine="paddleocr-vl")

    data = json.loads(result.text)
    assert data["pages"][0]["page"] == 1
    assert data["pages"][0]["markdown"] == "Text"
    assert data["pages"][0]["blocks"][0]["label"] == "text"
    assert data["pages"][0]["blocks"][0]["bbox"] == [0, 0, 10, 10]


def test_pipeline_is_loaded_once_per_configuration(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    calls = _fake_paddleocr(monkeypatch)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    parse_document(str(pdf), ocr_engine="paddleocr-vl")
    parse_document(str(pdf), ocr_engine="paddleocr-vl")

    assert len(calls["init"]) == 1
    assert len(calls["predict"]) == 2


def test_model_source_check_is_disabled(monkeypatch, tmp_path):
    """Cached models must not trigger PaddleX's connectivity probe of Baidu/HF hosts."""
    _use_settings(monkeypatch)
    _fake_paddleocr(monkeypatch)
    monkeypatch.delenv("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", raising=False)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    parse_document(str(pdf), ocr_engine="paddleocr-vl")

    assert os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] == "True"


# ---------------------------------------------------------------------------
# Missing engine -> actionable error, never a deep ImportError traceback
# ---------------------------------------------------------------------------


def test_missing_engine_raises_with_install_command(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    monkeypatch.setitem(sys.modules, "paddleocr", None)
    monkeypatch.setattr(docparse.importlib.util, "find_spec", lambda name: None)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    with pytest.raises(OCREngineUnavailableError) as exc:
        parse_document(str(pdf), ocr_engine="paddleocr-vl")

    msg = str(exc.value)
    assert 'pip install "paddleocr[doc-parser]>=3.8,<3.9"' in msg
    assert "paddlepaddle" in msg
    assert isinstance(exc.value, ImportError)  # old `except ImportError` handlers still work


def test_import_failure_inside_engine_is_wrapped(monkeypatch, tmp_path):
    """find_spec finds paddleocr but importing it fails (e.g. paddlepaddle missing)."""
    _use_settings(monkeypatch)
    mod = types.ModuleType("paddleocr")
    mod.__spec__ = importlib.machinery.ModuleSpec("paddleocr", None)

    def _getattr(name):
        raise ImportError("No module named 'paddle'")

    mod.__getattr__ = _getattr
    monkeypatch.setitem(sys.modules, "paddleocr", mod)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    with pytest.raises(OCREngineUnavailableError, match="No module named 'paddle'.*pip install"):
        parse_document(str(pdf), ocr_engine="paddleocr-vl")


async def test_executor_reports_missing_engine_as_failed_step(monkeypatch, tmp_path):
    from sandcastle.engine.dag import ParseConfig, StepDefinition
    from sandcastle.engine.executor import RunContext, _execute_parse_step

    _use_settings(monkeypatch)
    monkeypatch.setattr(docparse.importlib.util, "find_spec", lambda name: None)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])
    step = StepDefinition(
        id="ocr", type="parse", prompt=str(pdf), parse_config=ParseConfig(ocr_engine="paddleocr-vl")
    )

    result = await _execute_parse_step(step, RunContext(run_id="r", input={}, step_outputs={}))

    assert result.status == "failed"
    assert "pip install" in result.error
    assert "Traceback" not in result.error


# ---------------------------------------------------------------------------
# auto mode
# ---------------------------------------------------------------------------


def _empty_pymupdf_result():
    return ParseResult(
        text="",
        format="markdown",
        pages=1,
        metadata={"parse_method": "pymupdf", "filename": "scan.pdf"},
    )


def test_auto_uses_configured_backend_for_scans(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    _fake_paddleocr(monkeypatch, ["Odběratel: Pražská účetní kancelář"])
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    result = parse_document(str(pdf), ocr_engine="auto")

    assert result.metadata["parse_method"] == "paddleocr-vl"
    assert "Pražská účetní kancelář" in result.text


def test_auto_ocr_true_forces_ocr_on_digital_pdf(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    calls = _fake_paddleocr(monkeypatch, ["ocr text"])
    pdf = _make_pdf(tmp_path / "digital.pdf", ["A digital page with plenty of text " * 5])

    keep = parse_document(str(pdf), ocr_engine="auto")
    forced = parse_document(str(pdf), ocr_engine="auto", ocr=True)

    assert keep.metadata["parse_method"] == "pymupdf"
    assert forced.metadata["parse_method"] == "paddleocr-vl"
    assert len(calls["predict"]) == 1


def test_auto_backend_none_keeps_pymupdf(monkeypatch, tmp_path):
    _use_settings(monkeypatch, ocr_backend="none")
    calls = _fake_paddleocr(monkeypatch)
    with (
        patch("sandcastle.engine.docparse._parse_pdf", return_value=_empty_pymupdf_result()),
        patch("sandcastle.engine.docparse._is_glm_ocr_available") as glm,
    ):
        result = parse_document(str(tmp_path / "scan.pdf"), ocr_engine="auto")

    assert result.metadata["parse_method"] == "pymupdf"
    assert calls["init"] == []
    glm.assert_not_called()


def test_auto_falls_back_to_glm_when_paddle_missing(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    monkeypatch.setattr(docparse.importlib.util, "find_spec", lambda name: None)
    glm = ParseResult(text="glm", format="markdown", pages=1, metadata={"parse_method": "glm-ocr"})
    with (
        patch("sandcastle.engine.docparse._parse_pdf", return_value=_empty_pymupdf_result()),
        patch("sandcastle.engine.docparse._is_glm_ocr_available", return_value=True),
        patch("sandcastle.engine.docparse._parse_with_glm_ocr", return_value=glm),
    ):
        result = parse_document(str(tmp_path / "scan.pdf"), ocr_engine="auto")

    assert result.metadata["parse_method"] == "glm-ocr"


def test_auto_survives_engine_failure(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    _fake_paddleocr(monkeypatch)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])
    with (
        patch.object(PaddleOCRVLBackend, "recognize", side_effect=RuntimeError("boom")),
        patch("sandcastle.engine.docparse._is_glm_ocr_available", return_value=False),
        patch(
            "sandcastle.engine.docparse._parse_with_chandra",
            side_effect=OCREngineUnavailableError("no chandra"),
        ),
    ):
        result = parse_document(str(pdf), ocr_engine="auto")

    assert result.metadata["parse_method"] == "pymupdf"


# ---------------------------------------------------------------------------
# Chandra backend (optional) - fake module with the real chandra-ocr 0.3 API
# ---------------------------------------------------------------------------


def _fake_chandra(monkeypatch):
    mod = types.ModuleType("chandra")
    mod.__spec__ = importlib.machinery.ModuleSpec("chandra", None)
    calls = {"init": [], "generate": []}

    class BatchInputItem:
        def __init__(self, image, prompt=None, prompt_type="ocr_layout"):
            self.image, self.prompt, self.prompt_type = image, prompt, prompt_type

    class BatchOutputItem:
        def __init__(self, markdown):
            self.markdown = markdown
            self.chunks = [{"label": "Text", "bbox": [1, 2, 3, 4], "content": "<p>x</p>"}]
            self.error = False

    class InferenceManager:
        def __init__(self, method="vllm"):
            calls["init"].append(method)

        def generate(self, batch, max_output_tokens=None, **kwargs):
            calls["generate"].append((batch, kwargs))
            return [BatchOutputItem(f"chandra {item.prompt_type}") for item in batch]

    def load_image(path, min_image_dim=1536):
        return f"image:{Path(path).name}"

    mod.BatchInputItem = BatchInputItem
    mod.InferenceManager = InferenceManager
    mod.load_image = load_image
    monkeypatch.setitem(sys.modules, "chandra", mod)
    return calls


def test_chandra_local_uses_hf_method(monkeypatch, tmp_path, caplog):
    _use_settings(monkeypatch)
    calls = _fake_chandra(monkeypatch)
    pdf = _make_pdf(tmp_path / "scan.pdf", ["", ""])

    with caplog.at_level(logging.WARNING, logger="sandcastle.engine.docparse"):
        result = parse_document(str(pdf), ocr_engine="chandra")

    assert calls["init"] == ["hf"]
    batch, kwargs = calls["generate"][0]
    assert batch[0].prompt_type == "ocr_layout"
    assert batch[0].image == "image:page-0001.png"
    assert kwargs == {}
    assert result.text == "chandra ocr_layout\n\n---\n\nchandra ocr_layout"
    assert result.metadata["parse_method"] == "chandra"
    assert result.metadata["model"] == "datalab-to/chandra-ocr-2"
    assert "OpenRAIL-M" in caplog.text  # licence notice on first load


def test_chandra_server_uses_vllm_method(monkeypatch, tmp_path):
    _use_settings(monkeypatch, ocr_server_url="http://gpu:8000/v1")
    calls = _fake_chandra(monkeypatch)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    result = parse_document(str(pdf), ocr_engine="chandra")

    assert calls["init"] == ["vllm"]
    _, kwargs = calls["generate"][0]
    assert kwargs == {
        "vllm_api_base": "http://gpu:8000/v1",
        "vllm_model_name": "chandra",
        "vllm_api_key": "EMPTY",
    }
    assert result.metadata["ocr_mode"] == "server"


def test_chandra_missing_is_actionable(monkeypatch, tmp_path):
    _use_settings(monkeypatch)
    monkeypatch.setattr(docparse.importlib.util, "find_spec", lambda name: None)
    pdf = _make_pdf(tmp_path / "scan.pdf", [""])

    with pytest.raises(OCREngineUnavailableError, match=r"chandra-ocr\[hf\]"):
        parse_document(str(pdf), ocr_engine="chandra")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_settings_ocr_env_vars(monkeypatch):
    from sandcastle.config import Settings

    monkeypatch.setenv("OCR_BACKEND", "Chandra")
    monkeypatch.setenv("OCR_SERVER_URL", "http://gpu:8118/v1")
    monkeypatch.setenv("OCR_SERVER_BACKEND", "mlx-vlm-server")
    monkeypatch.setenv("OCR_MODEL_DIR", "/srv/ocr-models")
    s = Settings(_env_file=None)
    assert s.ocr_backend == "chandra"
    assert s.ocr_server_url == "http://gpu:8118/v1"
    assert s.ocr_server_backend == "mlx-vlm-server"
    assert s.ocr_model_dir == "/srv/ocr-models"


def test_settings_ocr_defaults_and_fallbacks(monkeypatch):
    from sandcastle.config import Settings

    for var in ("OCR_BACKEND", "OCR_SERVER_URL", "OCR_SERVER_BACKEND", "OCR_MODEL_DIR"):
        monkeypatch.delenv(var, raising=False)
    s = Settings(_env_file=None)
    assert s.ocr_backend == "paddleocr-vl"
    assert s.ocr_server_url == ""
    monkeypatch.setenv("OCR_BACKEND", "tesseract")
    monkeypatch.setenv("OCR_SERVER_BACKEND", "ollama")
    s = Settings(_env_file=None)
    assert s.ocr_backend == "paddleocr-vl"
    assert s.ocr_server_backend == "vllm-server"


def test_ocr_server_api_key_is_redacted():
    from sandcastle.config import Settings

    s = Settings(_env_file=None, ocr_server_api_key="secret")
    assert s.safe_dump()["ocr_server_api_key"] == "***"


def test_dag_accepts_paddleocr_vl_engine():
    from sandcastle.engine.dag import parse_yaml_string, validate

    wf = parse_yaml_string("""
name: ocr
steps:
  - id: scan
    type: parse
    prompt: "@file:/tmp/scan.pdf"
    parse_config:
      ocr_engine: paddleocr-vl
""")
    assert wf.steps[0].parse_config.ocr_engine == "paddleocr-vl"
    assert not [e for e in validate(wf) if "ocr_engine" in e]


# ---------------------------------------------------------------------------
# Real engine (skipped unless paddleocr + PaddleOCR-VL-1.8 weights are present)
# ---------------------------------------------------------------------------


def _local_model_dir() -> Path | None:
    """A directory holding PP-DocLayoutV4/ and PaddleOCR-VL-1.8/ (PaddleX cache layout)."""
    candidates = [os.environ.get("OCR_MODEL_DIR", "")]
    pdx = os.environ.get("PADDLE_PDX_CACHE_HOME") or str(Path.home() / ".paddlex")
    candidates.append(str(Path(pdx) / "official_models"))
    for c in candidates:
        if c and (Path(c) / "PP-DocLayoutV4").is_dir() and (Path(c) / "PaddleOCR-VL-1.8").is_dir():
            return Path(c)
    return None


def _real_engine_ready() -> bool:
    return (
        docparse.importlib.util.find_spec("paddleocr") is not None
        and _local_model_dir() is not None
    )


real_engine = pytest.mark.skipif(
    not _real_engine_ready(),
    reason="needs paddleocr + paddlepaddle and PaddleOCR-VL-1.8 weights (OCR_MODEL_DIR or ~/.paddlex)",
)


@pytest.fixture
def no_network(monkeypatch):
    """Fail any non-loopback connection: the engine must work offline from local weights."""
    attempts: list = []
    real_connect = socket.socket.connect

    def guarded(self, addr):
        host = addr[0] if isinstance(addr, tuple) else addr
        if self.family != socket.AF_UNIX and not (
            isinstance(host, str) and (host.startswith("127.") or host in ("::1", "localhost"))
        ):
            attempts.append(addr)
            raise OSError("network disabled in this test")
        return real_connect(self, addr)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    return attempts


@real_engine
@pytest.mark.timeout(1800)
def test_real_paddleocr_vl_reads_czech_invoice_offline(monkeypatch, no_network):
    _use_settings(monkeypatch, ocr_model_dir=str(_local_model_dir()))

    result = parse_document(str(FIXTURE), output_format="markdown", ocr_engine="auto")

    assert result.metadata["parse_method"] == "paddleocr-vl"
    for phrase in ("Pražská účetní kancelář", "Celkem k úhradě", "Školení zaměstnanců"):
        assert phrase in result.text, phrase
    assert "<table" in result.text  # line items come back as a table
    assert no_network == []


class _StubVLServer(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible server standing in for vLLM serving PaddleOCR-VL-1.8."""

    requests: list = []

    def log_message(self, *args):
        pass

    def _send(self, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"object": "list", "data": [{"id": "PaddleOCR-VL-1.8-0.9B", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(
            {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
        )
        self._send(
            {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "STUB Příliš žluťoučký kůň"},
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        )


@real_engine
@pytest.mark.timeout(900)
def test_server_mode_sends_documented_openai_requests(monkeypatch, no_network):
    _StubVLServer.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubVLServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        _use_settings(
            monkeypatch,
            ocr_model_dir=str(_local_model_dir()),
            ocr_server_url=url,
            ocr_server_api_key="test-key",
        )
        result = parse_document(str(FIXTURE), ocr_engine="paddleocr-vl")
    finally:
        server.shutdown()

    reqs = _StubVLServer.requests
    assert reqs, "the PaddleOCR client never called the OCR server"
    assert {r["path"] for r in reqs} == {"/v1/chat/completions"}
    assert {r["auth"] for r in reqs} == {"Bearer test-key"}
    prompts = set()
    for r in reqs:
        body = r["body"]
        assert body["model"] == "PaddleOCR-VL-1.8-0.9B"
        content = body["messages"][-1]["content"]
        kinds = {part["type"] for part in content}
        assert "image_url" in kinds and "text" in kinds
        image = next(p for p in content if p["type"] == "image_url")["image_url"]["url"]
        assert image.startswith("data:image/")
        prompts |= {p["text"] for p in content if p["type"] == "text"}
    assert prompts & {"OCR:", "Table Recognition:"}
    assert "STUB Příliš žluťoučký kůň" in result.text
    assert result.metadata["ocr_mode"] == "server"
    assert no_network == []
