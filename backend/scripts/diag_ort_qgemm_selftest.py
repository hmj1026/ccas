"""Issue #108 diagnostic: check ORT integer kernels against a numpy reference.

Shapes and dtypes mirror ddddocr ``common_old.onnx`` (uint8 activations,
uint8/int8 weights), whose convolutions run as ConvInteger/MatMulInteger.
Exits 1 when any kernel disagrees with the reference.

Usage: uv run --with onnx python scripts/diag_ort_qgemm_selftest.py
"""

from __future__ import annotations

import sys

import numpy as np
import onnxruntime as ort
from onnx import TensorProto, helper  # pyright: ignore[reportMissingImports]

ACT_ZERO_POINT = 113


def _run(node, feeds: dict[str, np.ndarray], out_shape: list[int]) -> np.ndarray:
    inputs = [
        helper.make_tensor_value_info(
            name,
            TensorProto.UINT8 if value.dtype == np.uint8 else TensorProto.INT8,
            value.shape,
        )
        for name, value in feeds.items()
    ]
    output = helper.make_tensor_value_info("y", TensorProto.INT32, out_shape)
    graph = helper.make_graph([node], "g", inputs, [output])
    model = helper.make_model(
        graph, opset_imports=[helper.make_opsetid("", 12)], ir_version=6
    )
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    session = ort.InferenceSession(
        model.SerializeToString(), options, providers=["CPUExecutionProvider"]
    )
    return np.asarray(session.run(None, feeds)[0])


def _check(label: str, got: np.ndarray, ref) -> bool:
    bad = int((got.astype(np.int64) != ref).sum())
    max_diff = int(np.abs(got.astype(np.int64) - ref).max())
    verdict = "OK" if bad == 0 else "MISMATCH"
    print(f"{label:34s} {verdict} bad={bad}/{ref.size} max_abs_diff={max_diff}")
    return bad == 0


def main() -> int:
    rng = np.random.default_rng(108)
    ok = True
    for wdt in (np.uint8, np.int8):
        info = np.iinfo(wdt)
        a_zero = np.array(ACT_ZERO_POINT, np.uint8)
        b_zero = np.array(info.min + 131, wdt)

        a = rng.integers(0, 256, (20, 1024), dtype=np.uint8)
        b = rng.integers(info.min, info.max + 1, (1024, 257), dtype=wdt)
        feeds = {"a": a, "b": b, "az": a_zero, "bz": b_zero}
        node = helper.make_node("MatMulInteger", list(feeds), ["y"])
        ref = (a.astype(np.int64) - ACT_ZERO_POINT) @ (b.astype(np.int64) - int(b_zero))
        got = _run(node, feeds, [20, 257])
        ok &= _check(f"MatMulInteger u8 x {wdt.__name__}", got, ref)

        x = rng.integers(0, 256, (1, 24, 32, 63), dtype=np.uint8)
        w = rng.integers(info.min, info.max + 1, (24, 24, 3, 3), dtype=wdt)
        feeds = {"x": x, "w": w, "xz": a_zero, "wz": b_zero}
        node = helper.make_node(
            "ConvInteger",
            list(feeds),
            ["y"],
            kernel_shape=[3, 3],
            pads=[1, 1, 1, 1],
        )
        padded = np.pad(
            x.astype(np.int64) - ACT_ZERO_POINT,
            ((0, 0), (0, 0), (1, 1), (1, 1)),
        )
        w_centered = w.astype(np.int64) - int(b_zero)
        ref = sum(
            np.einsum(
                "nchw,oc->nohw",
                padded[:, :, i : i + 32, j : j + 63],
                w_centered[:, :, i, j],
            )
            for i in range(3)
            for j in range(3)
        )
        got = _run(node, feeds, [1, 24, 32, 63])
        ok &= _check(f"ConvInteger 3x3 u8 x {wdt.__name__}", got, ref)

    print("SELFTEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
