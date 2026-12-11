# Qwen4 quant rule harness

Simulated comparison of this repository's tensor-type rules against
[`unsloth/Qwen4-35B-A3B-GGUF`](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF)
UD quants, using `Qwen/Qwen4-35B-A3B` as the architecture source.

No model is quantized. The harness combines:

1. a compact inventory of the BF16 source header (names, types, shapes),
2. a compact inventory of each Unsloth UD header (ground truth),
3. exact native `llama-quantize --dry-run` plans for each preset.

It then calls the real `model-converter/tensor_list_builder.process_quantization`
and compares the resulting per-tensor types with Unsloth.

## Run

```bash
./venv/bin/python tests/qwen4_quant_harness/run.py
./venv/bin/python tests/qwen4_quant_harness/run.py --roles --presets q4_k_m,q5_k_m,q6_k_m
./venv/bin/python tests/qwen4_quant_harness/run.py --production --write-report
```

* `--shared` / `--moe` select rule files. Defaults are
  `model-converter/quant_rules_mixed_v2.json` and
  `model-converter/quant_rules_moe_mixed_v2.json`.
* `--mode` defaults to `mixed-v2`, the Unsloth-UD approximation mode.
* `--production` also scores `model-converter/quant_rules.json` +
  `quant_rules_moe_mixed.json` in `moe-mixed` mode, so the report shows
  before/after.
* `--write-report` regenerates `REPORT.md`.

The evaluated rule files are staged under every mode filename
(`quant_rules_moe_mixed.json`, `quant_rules_moe_mixed_v2.json`,
`quant_rules_mixed_v2.json`) in a temporary directory, so the production
module and files are never modified.

## Files

| File | Purpose |
| --- | --- |
| `run.py` | CLI and report writer |
| `simulate.py` | Loads cached data and runs the converter's planner |
| `gguf_header.py` | Minimal GGUF header parser |
| `inventory.py` | Rebuild inventories from local/remote headers |
| `native_plan.py` | Regenerate native plans with `llama-quantize --dry-run` |
| `quant_sizes.py` | GGML block sizes for size/bpw maths |
| `data/*.json.gz` | Cached compact inventories and native plans |
| `REPORT.md` | Generated before/after comparison |

## Cached data

| File | Contents |
| --- | --- |
| `bf16_inventory.json.gz` | BF16 source tensor names/types/shapes |
| `ud_inventory.json.gz` | All 18 Unsloth UD variants |
| `native_plans.json.gz` | Native llama.cpp plan per preset |

The native plans were produced from sparse BF16 shards (header plus
`truncate`) with Unsloth's importance matrix. `native_plan.py` contains the
parser and runner if they need to be rebuilt.

## Known limits

* Routed expert types are compared at the tensor level; Unsloth applies
  arbitrary per-layer bands (for example `Q4_K` for blocks 0-23 and `Q5_K`
  for 24-40). The rule schema selects one candidate per preset and cannot
  express those bands without code changes.
* `UD-Q8_K_XL` deliberately keeps many tensors at BF16. A Q8_0 build cannot
  reproduce that without changing the preset/embedding configuration.
* Size ratios compare stored bytes using ggml block sizes; they are not
  perplexity measurements.
