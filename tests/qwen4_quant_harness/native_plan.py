"""Regenerate exact native llama-quantize plans without quantizing weights.

``llama-quantize --dry-run`` only needs a readable GGUF header plus correct
tensor offsets and file lengths. A sparse copy of each BF16 shard (header +
``truncate``) is therefore enough; the tensor data is never read.

The committed ``data/native_plans.json.gz`` was produced with this approach.
Regeneration requires a llama-quantize build with ``--dry-run`` support and,
for the Unsloth plan used here, Unsloth's importance matrix.
"""
import json
import re
import subprocess
from pathlib import Path

LINE_RE = re.compile(r'^\[\s*\d+/\s*\d+\]\s+(\S+)\s+-.*type\s*=\s*(\w+),\s*size\s*=')
SELECTED_RE = re.compile(r'->.*\((\w+)\)\s*$')


def parse_dry_run(text):
    plan = {}
    for line in text.splitlines():
        match = LINE_RE.match(line)
        if not match:
            continue
        tensor, source = match.group(1), match.group(2)
        selected = SELECTED_RE.search(line)
        plan[tensor] = (selected.group(1) if selected else source).upper()
    return plan


def make_sparse_shard(header_bytes, total_size, path):
    """Write a header and extend the file to ``total_size`` without data."""
    path = Path(path)
    path.write_bytes(header_bytes)
    with path.open('r+b') as handle:
        handle.truncate(total_size)
    return path


def run_dry_run(quantize, model, ftype, *, imatrix=None, embed=None, output=None,
                pure=False, threads=4, timeout=300):
    command = [str(quantize), '--dry-run']
    if imatrix:
        command += ['--imatrix', str(imatrix)]
    if pure:
        command.append('--pure')
    if embed:
        command += ['--token-embedding-type', embed]
    if output:
        command += ['--output-tensor-type', output]
    command += [str(model), ftype, str(threads)]
    proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(proc.stdout[-3000:] + proc.stderr[-3000:])
    return parse_dry_run(proc.stdout + '\n' + proc.stderr)


def plan_all(quantize, model, configs, imatrix=None):
    """configs: {name: {ftype, embed, output, pure}} -> plans dict."""
    plans = {}
    for name, config in configs.items():
        plans[name] = {
            **config,
            'plan': run_dry_run(
                quantize, model, config['ftype'], imatrix=imatrix,
                embed=config.get('embed'), output=config.get('output'),
                pure=config.get('pure', False),
            ),
        }
    return plans


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Dry-run native plans')
    parser.add_argument('quantize')
    parser.add_argument('model')
    parser.add_argument('output')
    parser.add_argument('--ftype', required=True)
    parser.add_argument('--imatrix')
    parser.add_argument('--embed')
    parser.add_argument('--output-type')
    args = parser.parse_args()
    plan = run_dry_run(args.quantize, args.model, args.ftype, imatrix=args.imatrix,
                       embed=args.embed, output=args.output_type)
    Path(args.output).write_text(json.dumps(plan, indent=1))
    print(f'{len(plan)} tensors -> {args.output}')
