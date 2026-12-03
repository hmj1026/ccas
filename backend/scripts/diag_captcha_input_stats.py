"""Issue #108 diagnostic: is the CAPTCHA tensor blank, or is ORT's output wrong?

Prints the input-tensor hash/statistics and raw model output for the first
fixtures so runs on different hosts can be compared line by line.

Usage: uv run python scripts/diag_captcha_input_stats.py
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
from ddddocr.utils.image_io import load_image_from_input

from ccas.ingestor.fetcher.banks.fubon import captcha

FIXTURES = (
    Path(__file__).resolve().parents[1]
    / "tests"
    / "fixtures"
    / "fubon"
    / "captcha_samples"
)


def main() -> None:
    engine = captcha._get_ocr().ocr_engine
    session = engine.session if engine is not None else None
    if engine is None or session is None:
        raise RuntimeError("ddddocr OCR engine/session failed to initialise")
    input_name = session.get_inputs()[0].name
    for path in sorted(FIXTURES.glob("*.jpg"))[:3]:
        image = load_image_from_input(captcha._preprocess(path.read_bytes()))
        x = engine._preprocess_image(image, False)
        out = np.asarray(session.run(None, {input_name: x})[0])
        digest = hashlib.sha256(x.tobytes()).hexdigest()[:12]
        print(
            f"{path.stem} in sha={digest} shape={x.shape} "
            f"mean={x.mean():.4f} std={x.std():.4f} | out shape={out.shape} "
            f"min={out.min():.3f} max={out.max():.3f} "
            f"finite={bool(np.isfinite(out).all())} "
            f"argmax={out.argmax(-1).ravel().tolist()} "
            f"text={engine._process_text_output(out)!r}"
        )


if __name__ == "__main__":
    main()
