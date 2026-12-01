"""Read native MoE inputs and verify that quantization retains their scales."""

import re
import shlex
from functools import lru_cache
from pathlib import Path

from get_gguf_tensor_info import gguf


def read_native_source(path):
    reader = gguf.GGUFReader(path)
    split_count = reader.get_field("split.count")
    if split_count is not None and split_count.contents() > 1:
        raise ValueError("Native MoE input must be a single GGUF")
    return reader


@lru_cache(maxsize=1)
def _read_source_inventory(path, file_identity):
    reader = read_native_source(path)
    architecture = reader.get_field("general.architecture")
    if architecture is None:
        raise ValueError("Native MoE input has no general.architecture")
    types = {}
    shapes = {}
    protected = {}
    for tensor in reader.tensors:
        name = tensor.name.removesuffix(".weight")
        kind = tensor.tensor_type.name
        shape = tuple(map(int, tensor.shape))
        types[name] = kind
        shapes[name] = shape
        is_scale = tensor.name.endswith((".scale", ".input_scale"))
        if is_scale or kind in {"NVFP4", "MXFP4", "F8_E4M3", "MXFP8"}:
            protected[tensor.name] = (kind, shape, tensor.data.tobytes() if is_scale else None)
    return architecture.contents(), types, shapes, protected


def _source_inventory(path):
    path = Path(path).resolve()
    stat = path.stat()
    return _read_source_inventory(path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))


def native_source_metadata(path):
    architecture, types, shapes, _ = _source_inventory(path)
    return architecture, types, shapes


def verify_native_output(source_path, output_path, tensor_args):
    """Verify packed weight selections and exact companion data before publishing."""
    _, _, _, protected = _source_inventory(source_path)
    output = read_native_source(output_path)
    output_tensors = {tensor.name: tensor for tensor in output.tensors}
    overrides = [
        (re.compile(pattern), kind.upper())
        for pattern, kind in (arg.rsplit("=", 1) for arg in shlex.split(tensor_args)[1::2])
    ]
    for name, (source_type, shape, scale_data) in protected.items():
        actual = output_tensors.get(name)
        expected = next((kind for pattern, kind in overrides if pattern.fullmatch(name)), source_type)
        if actual is None or actual.tensor_type.name != expected or tuple(actual.shape) != shape:
            raise ValueError(f"Native MoE output has an unexpected type or shape for {name}")
        if scale_data is not None and actual.data.tobytes() != scale_data:
            raise ValueError(f"Native MoE output changed the scale data for {name}")
