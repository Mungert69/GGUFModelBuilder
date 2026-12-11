#!/usr/bin/env python3
"""Merge split GGUF shards without buffering whole tensors in memory.

``llama-gguf-split --merge`` resizes a single read buffer to the largest tensor
(38 GiB for Qwen4's ``per_layer_token_embd``), so it aborts with ``std::bad_alloc``
on hosts with modest RAM. This tool reproduces the merge layout described by the
GGUF spec: copy the metadata from the first shard, drop the ``split.*`` keys,
recompute the tensor offsets, then stream tensor bytes in small chunks.

Usage:
    python merge_gguf_split.py FIRST_SHARD OUTPUT.gguf
    python merge_gguf_split.py --shards a-00001-of-00004.gguf ... OUTPUT.gguf
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import struct
import sys
import time
from pathlib import Path

import numpy as np

import gguf
from gguf import GGUFReader, GGUFWriter, GGUFValueType
from gguf.quants import quant_shape_to_byte_shape

SPLIT_KEYS = {"split.no", "split.count", "split.tensors.count"}
HEADER_SKIP_KEYS = SPLIT_KEYS | {"GGUF.version", "GGUF.tensor_count", "GGUF.kv_count"}
CHUNK_SIZE = 8 << 20
# n_kv lives at file offset 16 in the GGUF header (magic, version, n_tensors, n_kv).
N_KV_OFFSET = 16

# Types gguf-py maps directly from a numpy dtype. Everything else (BF16 and the
# block-quantized types) is described with its raw GGML type and a byte shape.
NON_QUANT_DTYPES = {
    gguf.GGMLQuantizationType.F16: np.float16,
    gguf.GGMLQuantizationType.F32: np.float32,
    gguf.GGMLQuantizationType.F64: np.float64,
    gguf.GGMLQuantizationType.I8: np.int8,
    gguf.GGMLQuantizationType.I16: np.int16,
    gguf.GGMLQuantizationType.I32: np.int32,
    gguf.GGMLQuantizationType.I64: np.int64,
}


def shard_paths(first_shard: str) -> list[str]:
    """Return the ordered shard paths implied by a ``-NNNNN-of-MMMMM.gguf`` name."""
    pattern = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$")
    match = pattern.match(os.path.basename(first_shard))
    if not match:
        raise ValueError(f"Not a split GGUF name: {first_shard}")
    prefix, index, count = match.group(1), int(match.group(2)), int(match.group(3))
    directory = os.path.dirname(os.path.abspath(first_shard))
    paths = [
        os.path.join(directory, f"{prefix}-{i:05d}-of-{count:05d}.gguf")
        for i in range(1, count + 1)
    ]
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        raise FileNotFoundError(f"Missing shard(s): {missing}")
    return paths


def _field_type(field) -> tuple[GGUFValueType, GGUFValueType | None]:
    value_type = GGUFValueType(field.types[0])
    sub_type = GGUFValueType(field.types[1]) if value_type is GGUFValueType.ARRAY else None
    return value_type, sub_type


def _validate_shards(readers: list[GGUFReader]) -> None:
    expected = len(readers)
    for index, reader in enumerate(readers):
        count = reader.fields.get("split.count")
        number = reader.fields.get("split.no")
        if count is None or number is None:
            continue  # Not produced by llama-gguf-split; trust the given order.
        if int(count.contents()) != expected:
            raise ValueError(f"Shard {index + 1} reports split.count={count.contents()}, expected {expected}")
        if int(number.contents()) != index:
            raise ValueError(f"Shard {index + 1} reports split.no={number.contents()}")


def merge_shards(shard_paths_list: list[str], output_path: str) -> int:
    """Merge shards into ``output_path``. Returns the number of tensors written."""
    if os.path.exists(output_path):
        raise FileExistsError(f"Refusing to overwrite existing file: {output_path}")

    readers = [GGUFReader(path) for path in shard_paths_list]
    _validate_shards(readers)

    first = readers[0]
    arch_field = first.fields.get("general.architecture")
    arch = str(arch_field.contents()) if arch_field is not None else ""
    alignment_field = first.fields.get("general.alignment")
    alignment = int(alignment_field.contents()) if alignment_field is not None else gguf.GGUF_DEFAULT_ALIGNMENT

    writer = GGUFWriter(output_path, arch, use_temp_file=False)
    writer.data_alignment = alignment
    if not arch:
        # Avoid persisting an empty architecture for metadata-only files (e.g. imatrix).
        writer.kv_data[0].pop(gguf.Keys.General.ARCHITECTURE, None)

    for key, field in first.fields.items():
        if key in HEADER_SKIP_KEYS or key in writer.kv_data[0]:
            continue
        value_type, sub_type = _field_type(field)
        writer.add_key_value(key, field.contents(), value_type, sub_type)

    tensor_count = 0
    for reader in readers:
        for tensor in reader.tensors:
            # GGUFReader.shape is in file (storage) order; GGUFWriter expects
            # the logical ggml order, i.e. ne[0] last in the file.
            ne_shape = tuple(int(d) for d in reversed(tuple(tensor.shape)))
            dtype = NON_QUANT_DTYPES.get(tensor.tensor_type)
            if dtype is not None:
                writer.add_tensor_info(tensor.name, ne_shape, dtype, tensor.n_bytes)
            else:
                byte_shape = quant_shape_to_byte_shape(ne_shape, tensor.tensor_type)
                writer.add_tensor_info(
                    tensor.name, byte_shape, np.uint8, tensor.n_bytes, raw_dtype=tensor.tensor_type
                )
            tensor_count += 1
    if tensor_count == 0:
        raise ValueError("No tensors found in the given shards")

    writer.write_header_to_file()
    # GGUFWriter always injects split markers; a merged file must not carry them.
    for key in SPLIT_KEYS:
        writer.kv_data[0].pop(key, None)
    with open(output_path, "r+b") as handle:
        handle.seek(N_KV_OFFSET)
        handle.write(struct.pack("<Q", len(writer.kv_data[0])))
    writer.write_kv_data_to_file()
    writer.write_ti_data_to_file()
    writer.write_padding(writer.fout[0], writer.fout[0].tell())

    start = time.time()
    written = 0
    for shard_index, (reader, path) in enumerate(zip(readers, shard_paths_list), start=1):
        with open(path, "rb") as source:
            for tensor in reader.tensors:
                source.seek(tensor.data_offset)
                remaining = tensor.n_bytes
                while remaining:
                    chunk = source.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise IOError(f"Unexpected end of {path} while reading {tensor.name}")
                    writer.fout[0].write(chunk)
                    remaining -= len(chunk)
                writer.write_padding(writer.fout[0], writer.fout[0].tell())
                written += tensor.n_bytes
        elapsed = time.time() - start
        print(
            f"  shard {shard_index}/{len(readers)}: {written / 2**30:.2f} GiB copied "
            f"({written / max(elapsed, 1e-9) / 2**20:.0f} MiB/s)",
            flush=True,
        )

    writer.close()

    expected = sum(t.n_bytes for r in readers for t in r.tensors)
    actual = os.path.getsize(output_path)
    if written != expected:
        raise IOError(f"Copied {written} bytes, expected {expected}")
    print(f"Merged {tensor_count} tensors ({expected / 2**30:.2f} GiB) into {output_path}")
    print(f"Output size: {actual} bytes")
    return tensor_count


def _hash_range(path: str, offset: int, n_bytes: int, chunk_size: int = CHUNK_SIZE) -> str:
    """SHA-256 of a byte range, read in chunks so huge tensors never load at once."""
    import hashlib

    digest = hashlib.sha256()
    remaining = n_bytes
    with open(path, "rb") as handle:
        handle.seek(offset)
        while remaining:
            chunk = handle.read(min(chunk_size, remaining))
            if not chunk:
                raise IOError(f"Unexpected end of {path} at offset {offset + n_bytes - remaining}")
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def verify_merged(shard_paths_list: list[str], merged_path: str, samples: int = 4) -> None:
    """Check that the merged file exposes the same tensors and identical bytes."""
    readers = [GGUFReader(p) for p in shard_paths_list]
    sources = [(path, reader) for path, reader in zip(shard_paths_list, readers)]
    merged = GGUFReader(merged_path)

    source_tensors = [(path, t) for path, r in sources for t in r.tensors]
    if len(merged.tensors) != len(source_tensors):
        raise ValueError(f"Tensor count mismatch: {len(merged.tensors)} != {len(source_tensors)}")
    for (path, source), target in zip(source_tensors, merged.tensors):
        if (source.name, int(source.n_bytes), tuple(source.data.shape)) != (
            target.name, int(target.n_bytes), tuple(target.data.shape)
        ):
            raise ValueError(
                f"Tensor metadata mismatch: {source.name} {tuple(source.data.shape)} vs "
                f"{target.name} {tuple(target.data.shape)}"
            )
        if source.tensor_type != target.tensor_type:
            raise ValueError(f"Tensor type mismatch for {source.name}")

    total = len(source_tensors)
    indexes = sorted({0, 1, total // 2, total - 2, total - 1, *range(samples)})
    for index in [i for i in indexes if 0 <= i < total]:
        path, source = source_tensors[index]
        target = merged.tensors[index]
        if _hash_range(path, source.data_offset, int(source.n_bytes)) != _hash_range(
            merged_path, target.data_offset, int(target.n_bytes)
        ):
            raise ValueError(f"Data mismatch for tensor {source.name}")
    print(f"Verified {len(merged.tensors)} tensors; sampled data hashes match")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("first_shard", help="First shard, e.g. model-00001-of-00004.gguf")
    parser.add_argument("output", help="Merged output path")
    parser.add_argument("--shards", nargs="+", default=None, help="Explicit shard paths in order")
    parser.add_argument("--verify", action="store_true", help="Verify tensor metadata and sampled data after merging")
    args = parser.parse_args(argv)

    paths = args.shards if args.shards else shard_paths(args.first_shard)
    if len(paths) < 2:
        raise ValueError("Need at least two shards to merge")
    print(f"Merging {len(paths)} shards into {args.output}")
    merge_shards(list(paths), args.output)
    if args.verify:
        verify_merged(list(paths), args.output)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
