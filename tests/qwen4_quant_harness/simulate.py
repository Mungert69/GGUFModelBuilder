"""Simulate the converter's tensor-type plan against Unsloth UD GGUF headers.

The harness never quantizes model data. It combines:

* a compact inventory of the BF16 source GGUF (tensor names, types, shapes),
* a compact inventory of each Unsloth UD variant (ground truth),
* exact native llama-quantize plans produced by ``--dry-run`` on sparse
  BF16 shards (cached in ``data/native_plans.json.gz``).

It then runs the real ``process_quantization`` from ``model-converter`` and
compares the resulting per-tensor types with Unsloth.
"""
import gzip
import json
import math
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CONVERTER = REPO / 'model-converter'
sys.path.insert(0, str(CONVERTER))

import tensor_list_builder as tlb  # noqa: E402

from quant_sizes import nbytes  # noqa: E402

# preset -> (converter target type, Unsloth variant directory)
PRESETS = {
    'iq1_s': ('IQ1_S', 'IQ1_S'),
    'iq1_m': ('IQ1_M', 'IQ1_M'),
    'iq2_xxs': ('IQ2_XXS', 'IQ2_XXS'),
    'iq2_xs': ('IQ2_XS', 'IQ2_XS'),
    'iq2_s': ('IQ2_S', 'IQ2_S'),
    'iq2_m': ('IQ2_M', 'IQ2_M'),
    'iq3_xxs': ('IQ3_XXS', 'IQ3_XXS'),
    'iq3_s': ('IQ3_S', 'IQ3_S'),
    'iq4_nl': ('IQ4_NL', 'IQ4_NL'),
    'iq4_xs': ('IQ4_XS', 'IQ4_XS'),
    'q2_k_m': ('Q2_K', 'Q2_K_XL'),
    'q3_k_m': ('Q3_K', 'Q3_K_XL'),
    'q4_k_m': ('Q4_K', 'Q4_K_XL'),
    'q4_k_s': ('Q4_K_S', 'Q4_K_S'),
    'q5_k_m': ('Q5_K', 'Q5_K_XL'),
    'q5_k_s': ('Q5_K_S', 'Q5_K_S'),
    'q6_k_m': ('Q6_K', 'Q6_K_XL'),
    'q8_0': ('Q8_0', 'Q8_K_XL'),
}


def _load_gz(name):
    with gzip.open(HERE / 'data' / f'{name}.json.gz', 'rt') as f:
        return json.load(f)


class Data:
    def __init__(self):
        self.bf16 = _load_gz('bf16_inventory')['tensors']
        self.ud = _load_gz('ud_inventory')
        self.native = _load_gz('native_plans')
        self.source = {}
        self.shapes = {}
        for t in self.bf16:
            name = t['name'].removesuffix('.weight')
            self.source[name] = t['type']
            self.shapes[name] = tuple(t['dims'])
        self.max_layer = max(
            int(m.group(1)) for n in self.source if (m := re.search(r'blk\.(\d+)\.', n))
        )
        # Feed the source inventory to the converter instead of shelling out
        # to get_gguf_tensor_info.py.
        tlb.get_current_quant_types = lambda _: (
            {n: f'{t} (0)' for n, t in self.source.items()},
            self.max_layer,
            self.shapes,
        )


def _apply_overrides(base, override_str):
    plan = dict(base)
    args = shlex.split(override_str)
    patterns = []
    for arg in args[1::2]:
        pattern, typ = arg.rsplit('=', 1)
        patterns.append((re.compile(pattern), typ.upper()))
    for name in plan:
        for pattern, typ in patterns:
            if pattern.fullmatch(name):
                plan[name] = typ
                break
    return plan, patterns


def role(name):
    match = re.search(r'blk\.\d+\.(.+)', name)
    return match.group(1) if match else name


def simulate(shared_rules, moe_rules, presets=None, modes=('normal', 'moe-mixed'),
             data=None):
    """Return {(preset, mode): metrics} for the given rule files."""
    data = data or Data()
    # process_quantization resolves the rule files for a quant mode relative to
    # tensor_list_builder.__file__. Stage the evaluated rule sets under every
    # mode filename in a temporary directory so alternative rule sets can be
    # scored without editing the production module or files.
    staging = Path(tempfile.mkdtemp(prefix='qwen4-rules-'))
    shutil.copy(moe_rules, staging / 'quant_rules_moe_mixed.json')
    shutil.copy(moe_rules, staging / 'quant_rules_moe_mixed_v2.json')
    shutil.copy(shared_rules, staging / 'quant_rules_mixed_v2.json')
    tlb.__file__ = str(staging / 'tensor_list_builder.py')

    results = {}
    try:
        for preset in (presets or PRESETS):
            target, variant = PRESETS[preset]
            actual = {t['name']: t['type'] for t in data.ud[variant]['tensors']}
            shape_map = {t['name']: tuple(t['dims']) for t in data.ud[variant]['tensors']}
            base = data.native[preset]['plan']
            for mode in modes:
                try:
                    overrides = tlb.process_quantization(
                        'unused', str(shared_rules), target, is_moe=True,
                        native_types=base, quant_mode=mode,
                    )
                except Exception as exc:  # pragma: no cover - surfaced in reports
                    results[(preset, mode)] = {'error': repr(exc)}
                    continue
                plan, patterns = _apply_overrides(base, overrides)
                diffs = [(n, plan.get(n, a), a) for n, a in actual.items()
                         if plan.get(n, a) != a]
                total_bytes = sum(nbytes(shape_map[n], plan.get(n, actual[n]))
                                  for n in actual)
                actual_bytes = sum(nbytes(shape_map[n], actual[n]) for n in actual)
                n_params = sum(math.prod(shape_map[n]) for n in actual)
                results[(preset, mode)] = {
                    'preset': preset,
                    'mode': mode,
                    'target': target,
                    'unsloth': variant,
                    'n_overrides': len(patterns),
                    'n_diff': len(diffs),
                    'bytes': total_bytes,
                    'actual_bytes': actual_bytes,
                    'size_ratio': total_bytes / actual_bytes,
                    'bpw': total_bytes * 8 / n_params,
                    'diffs': diffs,
                }
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return results


def summarize(results):
    rows = []
    for (preset, mode), value in results.items():
        if 'error' in value:
            rows.append((preset, mode, None, None, None, None))
            continue
        rows.append((preset, mode, value['n_overrides'], value['n_diff'],
                     value['size_ratio'], value['bpw']))
    return rows


def diff_roles(result, top=8):
    import collections
    counts = collections.Counter()
    example = {}
    for name, ours, theirs in result['diffs']:
        key = (role(name), ours, theirs)
        counts[key] += 1
        example.setdefault(key, name)
    return [(key, count, example[key]) for key, count in counts.most_common(top)]
