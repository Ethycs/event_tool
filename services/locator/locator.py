"""SAM locator: where on an image is the thing a short phrase names?

A small HTTP service on loopback around the image detector of Meta's SAM 3.1.
It is given an image and noun phrases ("checkbox", "logo") and answers with
boxes and scores for each. That is all the model does: it returns no text, it
does not read, and a sentence gets nothing (measured 2026-12-08 on a
screenshot of a bot check: "checkbox" found the box within a pixel of the
position measured by hand; "text", "verify you are human" and a descriptive
sentence found nothing). Which box is the right one is the caller's decision.

    GET  /healthz   {"ok", "loaded", "device", "cuda_available", "checkpoint"}
    POST /locate    {"image": <base64 PNG or JPEG>, "prompts": [..], "threshold": 0.5}
                 -> {"size": [w, h], "device", "seconds": {..},
                     "found": {prompt: [{"score", "box": [x1, y1, x2, y2]}, ..]}}

Boxes are in the image's own pixels, best score first. Errors are
``{"error": code, "detail": text}`` with 400 for a bad request and 500 for a
failure here.

**The model is loaded for a request and dropped after ``--idle`` seconds
without one.** It is 3.3 GB of weights wanted for a minute a night, on a
workstation whose 8 GB GPU other work shares.

**Device.** CUDA when PyTorch can use it, else the CPU. Measured on this
workstation's CPU: 10 s to load, 24 s to encode a 945x700 image, 2.6 s a
prompt. Upstream assumes CUDA in three places even when told otherwise;
:func:`_run_without_cuda` covers them. The model assembly is the one
mobile_automate worked out for the 3.1 checkpoint (``experiments/
person_presence.py`` there): the detector alone, float32, no tracker.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import gc
import io
import json
import logging
import os
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

logger = logging.getLogger("locator")

#: Detections under this score are never returned, whatever a request asks.
FLOOR = 0.3
MAX_BODY = 24 * 1024 * 1024
MAX_PROMPTS = 8
MAX_PROMPT_CHARS = 80


class BadRequest(ValueError):
    """The request cannot be served as sent."""


def _run_without_cuda(torch) -> None:
    """Make upstream's CUDA-only spots work on the CPU. Process-wide, once.

    Two caches are filled with tensors created on ``"cuda"`` whatever device
    the model is built for, and one tensor is pinned for a transfer that does
    not happen. Without CUDA each of them raises.
    """
    if getattr(torch, "_locator_cpu", False):
        return

    def on_cpu(make):
        def made(*args, **kwargs):
            if kwargs.get("device") == "cuda":
                kwargs["device"] = "cpu"
            return make(*args, **kwargs)
        return made

    torch.zeros = on_cpu(torch.zeros)
    torch.arange = on_cpu(torch.arange)
    torch.Tensor.pin_memory = lambda self, *args, **kwargs: self
    torch._locator_cpu = True


def _float32_mlp(mlp, x):
    # Upstream's fused addmm forces bfloat16, which neither the CPU path nor
    # a Pascal GPU has. Same layers and activation, without the conversion.
    x = mlp.drop1(mlp.act(mlp.fc1(x)))
    return mlp.drop2(mlp.fc2(mlp.norm(x)))


def _build(checkpoint: Path, device: str):
    """The 3.1 image detector with ``checkpoint``'s weights, on ``device``."""
    import torch
    from sam3 import model_builder as builder
    from sam3.model.sam3_image_processor import Sam3Processor
    from sam3.model.sam3_multiplex_detector import Sam3MultiplexDetector
    from sam3.model.vitdet import Mlp

    vocabulary = str(files("sam3").joinpath("assets/bpe_simple_vocab_16e6.txt.gz"))
    backbone = builder.SAM3VLBackboneTri(
        scalp=0,
        visual=builder._create_multiplex_tri_backbone(use_fa3=False),
        text=builder._create_text_encoder(vocabulary),
    )
    backbone.forward_image = partial(
        backbone.forward_image, need_interactive_out=False, need_propagation_out=False,
    )
    model = Sam3MultiplexDetector(
        num_feature_levels=1, backbone=backbone,
        transformer=builder._create_sam3_transformer(use_fa3=False),
        segmentation_head=builder._create_segmentation_head(use_fa3=False),
        semantic_segmentation_head=None,
        input_geometry_encoder=builder._create_geometry_encoder(),
        use_early_fusion=True, use_dot_prod_scoring=True,
        dot_prod_scoring=builder._create_dot_product_scoring(),
        supervise_joint_box_scores=True, is_multiplex=True,
    )
    weights = torch.load(checkpoint, map_location="cpu", weights_only=True, mmap=True)
    weights = weights.get("model", weights)
    state = {key.removeprefix("detector."): value for key, value in weights.items()
             if key.startswith("detector.")}
    missing = model.load_state_dict(state, strict=False, assign=True).missing_keys
    if missing:
        # Upstream only prints these. A partly random model must not answer.
        raise RuntimeError(f"the checkpoint lacks {len(missing)} detector weights")
    del weights, state
    for module in model.modules():
        if isinstance(module, Mlp):
            module.forward = partial(_float32_mlp, module)
    model.requires_grad_(False).eval().to(device)
    return Sam3Processor(model, resolution=1008, device=device, confidence_threshold=FLOOR)


class Locator:
    """One detector, loaded on demand, one request at a time."""

    def __init__(self, checkpoint: Path, idle_s: float):
        self.checkpoint = checkpoint
        self.idle_s = idle_s
        self.device: str | None = None
        self._processor = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        threading.Thread(target=self._reap, name="locator-idle", daemon=True).start()

    @property
    def loaded(self) -> bool:
        return self._processor is not None

    @staticmethod
    def cuda_available() -> bool:
        import torch

        return bool(torch.cuda.is_available())

    def _load(self) -> float:
        import torch

        started = time.monotonic()
        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cpu":
            _run_without_cuda(torch)
        self._processor = _build(self.checkpoint, device)
        self.device = device
        took = time.monotonic() - started
        logger.info("model loaded on %s in %.1fs", device, took)
        return took

    def _unload(self) -> None:
        import torch

        self._processor = None
        gc.collect()
        if self.device == "cuda":
            torch.cuda.empty_cache()
        logger.info("model dropped after %.0fs idle", self.idle_s)

    def _reap(self) -> None:
        while True:
            time.sleep(5)
            with self._lock:
                if self.loaded and time.monotonic() - self._last_used > self.idle_s:
                    self._unload()

    def locate(self, image, prompts: list[str], threshold: float) -> dict:
        """Boxes for each prompt on ``image`` (a PIL image), best first."""
        with self._lock:
            seconds = {"load": round(self._load(), 2) if not self.loaded else 0.0}
            processor = self._processor
            try:
                started = time.monotonic()
                # A PIL image: upstream misreads the size of an array.
                state = processor.set_image(image)
                seconds["encode"] = round(time.monotonic() - started, 2)
                started = time.monotonic()
                found = {}
                for prompt in prompts:
                    processor.reset_all_prompts(state)
                    state = processor.set_text_prompt(prompt, state=state)
                    scores = state["scores"].detach().float().cpu().tolist()
                    boxes = state["boxes"].detach().float().cpu().tolist()
                    hits = [
                        {"score": round(score, 3), "box": [round(v, 1) for v in box]}
                        for score, box in zip(scores, boxes) if score >= threshold
                    ]
                    found[prompt] = sorted(hits, key=lambda hit: -hit["score"])
                seconds["prompts"] = round(time.monotonic() - started, 2)
            finally:
                self._last_used = time.monotonic()
            return {"size": list(image.size), "device": self.device,
                    "seconds": seconds, "found": found}


def parse_request(body: bytes):
    """``(image, prompts, threshold)`` from a ``/locate`` body, or :class:`BadRequest`."""
    from PIL import Image, UnidentifiedImageError

    try:
        request = json.loads(body)
    except ValueError:
        raise BadRequest("the body is not JSON") from None
    if not isinstance(request, dict):
        raise BadRequest("the body must be a JSON object")
    prompts = request.get("prompts")
    if (not isinstance(prompts, list) or not 1 <= len(prompts) <= MAX_PROMPTS
            or not all(isinstance(p, str) and 0 < len(p.strip()) <= MAX_PROMPT_CHARS
                       for p in prompts)):
        raise BadRequest(
            f"prompts must be 1 to {MAX_PROMPTS} phrases of at most {MAX_PROMPT_CHARS} characters"
        )
    threshold = request.get("threshold", 0.5)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) \
            or not FLOOR <= threshold < 1:
        raise BadRequest(f"threshold must be a number from {FLOOR} to below 1")
    try:
        raw = base64.b64decode(request.get("image") or "", validate=True)
        image = Image.open(io.BytesIO(raw))
        image.load()
    except (binascii.Error, TypeError, UnidentifiedImageError, OSError):
        raise BadRequest("image must be a base64 PNG or JPEG") from None
    return image.convert("RGB"), [p.strip() for p in prompts], float(threshold)


def handler_for(locator: Locator):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 — http.server's name
            if self.path != "/healthz":
                return self._send(404, {"error": "not_found", "detail": self.path})
            return self._send(200, {
                "ok": True, "loaded": locator.loaded, "device": locator.device,
                "cuda_available": locator.cuda_available(),
                "checkpoint": locator.checkpoint.name,
            })

        def do_POST(self):  # noqa: N802 — http.server's name
            if self.path != "/locate":
                return self._send(404, {"error": "not_found", "detail": self.path})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= MAX_BODY:
                    raise BadRequest(f"the body must be 1 to {MAX_BODY} bytes")
                image, prompts, threshold = parse_request(self.rfile.read(length))
            except BadRequest as e:
                return self._send(400, {"error": "bad_request", "detail": str(e)})
            try:
                result = locator.locate(image, prompts, threshold)
            except Exception as e:  # noqa: BLE001 — the caller gets a reason, the log the rest
                logger.exception("locate failed")
                return self._send(500, {"error": "locate_failed",
                                        "detail": f"{type(e).__name__}: {e}"[:300]})
            logger.info("%s on %s: %s; %s", prompts, result["device"],
                        {p: len(h) for p, h in result["found"].items()}, result["seconds"])
            return self._send(200, result)

        def log_message(self, *_args):  # the lines above say more
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4012)
    parser.add_argument("--idle", type=float, default=120.0,
                        help="seconds without a request before the model is dropped")
    parser.add_argument("--checkpoint", default=os.environ.get("SAM_LOCATOR_CHECKPOINT", ""),
                        help="the SAM 3.1 checkpoint (or SAM_LOCATOR_CHECKPOINT)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    checkpoint = Path(args.checkpoint)
    if not checkpoint.is_file():
        parser.error(f"no SAM 3.1 checkpoint at {str(checkpoint)!r}")
    locator = Locator(checkpoint, args.idle)
    logger.info("listening on %s:%d; cuda available: %s", args.host, args.port,
                locator.cuda_available())
    ThreadingHTTPServer((args.host, args.port), handler_for(locator)).serve_forever()


if __name__ == "__main__":
    main()
