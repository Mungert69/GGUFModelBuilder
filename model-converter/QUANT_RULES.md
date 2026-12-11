# Tensor precision rules

`quant_rules.json` matches the cleaned GGUF tensor names (without `.weight`),
not the original Hugging Face module names. Rules select precision; llama.cpp
still decides whether a tensor is eligible and whether its shape supports it.
Generated tensor expressions are escaped and anchored to avoid prefix matches.

## Run controls

Both entry points accept these flags; `model_converter.py` forwards them to
`make_files.py`.

- `--quants iq2_xs,iq2_xxs` produces only the named presets. An explicit name
  bypasses the model-size heuristic, so a low-bit preset that would normally be
  skipped as "too aggressive" can still be forced. Names are validated against
  `quant_configs.json`.
- `--private` keeps the repository private. This is now the default, so a run
  never changes visibility unless asked to.
- `--publish` explicitly makes the repository public after a fully successful
  run. It conflicts with `--private`. Nothing is published without it.
- `--no-upload` keeps everything local: no repository is created, no files are
  uploaded, and completed quants and the importance matrix stay on disk.

```bash
# Two high-compression quants, private repo, Qwen4-UD-style rules, for review
python model_converter.py --single owner/model --quant-mode mixed-v2 --private --quants iq2_xs,iq2_xxs

# Fully local smoke test
python model_converter.py --single owner/model --quant-mode mixed-v2 --no-upload --quants iq2_xs

# Only after review: publish an existing private repository
python model_converter.py --single owner/model --quant-mode mixed-v2 --publish --quants iq2_xs,iq2_xxs
```

### Higher presets in mixed mode

Without `--quants`, a mixed-v2 run stays on low-bit presets, where the Unsloth-UD
per-expert profiles are defined. An explicit `--quants` may name any configured
preset (for example `q4_0,q5_0`); those runs still receive the shared floor
rules, while routed experts keep the preset's own type.

The floors follow the K-quant treatment:

| preset | per-layer / token embedding | SSM, hyperconnection, attention |
|---|---|---|
| `q4_0`, `q4_1` | IQ4_NL | Q8_0 |
| `q5_0`, `q5_1` | Q5_1 (PLE) / Q6_K (token) | Q8_0 |
| `q4_k*` | IQ4_NL | Q8_0 |
| `q5_k*` | Q5_1 / Q6_K | Q8_0 |

`blk.40.*` stays Q4_K, `ple_conv1d`/`ple_key`/`ple_value` stay BF16, and
`ssm_beta_alpha` stays F32 in every preset.

## Importance-matrix coverage

`IQ1_*`, `IQ2_XXS`, `IQ2_XS`, `IQ2_S` and `IQ3_XXS` require per-tensor
statistics from the importance matrix. When a downloaded matrix does not cover a
tensor, `llama-quantize` aborts *after* hours of work
(`Missing importance matrix for tensor ... in a very low-bit quantization`).

Two protections apply:

- A rule forces the model's nextn/MTP block (`blk.40.*`) to `Q4_K` in
  `quant_rules.json` and `quant_rules_mixed_v2.json`. The published matrix for
  Qwen4-35B-A3B covers 633 tensors but none of `blk.40`.
- `process_quantization` receives the matrix path and downgrades any remaining
  tensor whose suggested type needs statistics the matrix lacks. The run prints
  each adjustment instead of failing at the last tensor.
- An entry can exist but describe a different tensor layout. `llama-quantize`
  then aborts (`imatrix size N is different from tensor size M`). The converter
  compares each entry against `ne[0] * ne[2] * ne[3]` and keeps the source type
  for that tensor instead of converting it; `ple_conv1d` on Qwen4 is this case,
  so it stays BF16 (the rule also keeps it at source precision).

## Failure handling

A run only reports success when at least one quant was produced and nothing
failed. Failed quants, a missing repository, or a failed imatrix/README upload
make `make_files.py` exit nonzero, so the catalog keeps the model resumable
instead of marking it converted and deleting the working files.

`upload-files.py` never removes the model directory and never wipes the shared
Hugging Face cache. It deletes a file locally only after that file's own upload
succeeded (`--delete-uploaded`) and removes only this repository's cache entry
(`--clean-repo-cache`). The BF16/native-source working GGUF is skipped: splitting
it needs a 105 GiB buffer.

## Merging split sources

`merge_gguf_split.py` merges shard files with a streaming copy instead of the
single-buffer approach in `llama-gguf-split --merge`, which aborts with
`std::bad_alloc` when the largest tensor (38 GiB for Qwen4's per-layer
embedding) exceeds available RAM.

```bash
python merge_gguf_split.py model-00001-of-00004.gguf model-bf16.gguf --verify
```

## MoE mixed precision

Select the mode for one MoE conversion with
`python model_converter.py --single owner/model --quant-mode moe-mixed`.
For an existing floating-point GGUF input, use
`python make_files.py owner/model --is_moe --quant-mode moe-mixed`.

The mode builds the low-bit presets available in `quant_configs.json` with an
importance matrix. It uses the same filenames and Hugging Face paths as
`normal` mode, so a successful upload replaces an existing file at that path.
The default `normal` mode uses the existing quantization rules and preset selection.

[The MoE rule set](quant_rules_moe_mixed.json) assigns routed expert types by
preset and row width. Main attention starts at Q5_K, attention gates at Q6_K,
and SSM outputs, shared experts, and the named hyperconnection projections at
Q8_0. Higher native choices are retained when the quantizer supplies a native
plan. Named hyperconnection inject and PLE weights keep their input type.

The first and last 10% of block order receive additional protection. Main
attention there starts at Q6_K, and a stronger compatible normal-rule bump
can still apply. For fused MoE layers whose down width fits Q2_0 but excludes
K-quants, the two- and three-bit presets mix Q2_0 and IQ4_NL. The Q2_0 quota
goes to the earliest eligible interior blocks. Edge blocks use IQ4_NL down
weights and a higher gate/up type. This allocation is a rule of thumb based
on model layout and block order.

For Q1_0, TQ1_0, and TQ2_0, every compatible interior routed gate/up weight
uses the preset type. Edge blocks use the preset family's gate/up rules.

By default the mode expects floating-point routed expert weights without separate
scale tensors. To import a model with native packed experts, use
`python model_converter.py --single owner/model --quant-mode moe-mixed --native-source`.
This uses llama.cpp's `--outtype auto` and expects a converter and quantizer
that support the architecture. For Inkling this retains native NVFP4 and decodes
the MXFP8 blocks during import.

An existing single-file native GGUF can be placed at
`~/code/models/<model>/<model>-native-source.gguf` and used with
`python make_files.py owner/model --is_moe --quant-mode moe-mixed --native-source`.
The planner copies a packed expert when its storage precision already fits the
chosen rule. It requantizes to a smaller compatible type only when the source
needs no separate scales or the architecture supports those scales on the new
type. The scaled requantization path is enabled for Inkling. Companion scale
tensors are checked against the source before upload. A locally generated
importance matrix uses the native GGUF directly.

## Unsloth-UD approximation

`--quant-mode mixed-v2` is an opt-in policy for models quantized from a
floating-point GGUF. It leaves `normal` and `moe-mixed` behaviour untouched and
selects two dedicated files instead:

- [`quant_rules_mixed_v2.json`](quant_rules_mixed_v2.json) for the shared rules,
- [`quant_rules_moe_mixed_v2.json`](quant_rules_moe_mixed_v2.json)
  for the low-bit MoE profiles.

```bash
python model_converter.py --single owner/model --quant-mode mixed-v2
python make_files.py owner/model --is_moe --quant-mode mixed-v2
```

The mode builds the same low-bit preset list as `moe-mixed`, uses the same
output filenames, requires `--single`, rejects `--mxfp4`, and supports
`--native-source`. Differences from `moe-mixed`:

- Router `ffn_gate_inp_shexp` stays F32 instead of Q8_0, and
  `ssm_beta_alpha` uses Q8_0 instead of F32.
- Shared experts, hyperconnection up/inject projections, SSM output, fused
  `attn_qkv_gate`, and main attention get per-preset role floors instead of
  static Q8_0 starts.
- Embeddings follow the same split as Unsloth: `per_layer_token_embd` uses
  IQ4_NL/Q5_1/Q8_0, `token_embd` uses IQ4_NL/Q6_K/Q8_0, `ple_key` and
  `ple_value` stay BF16, and `ple_conv1d` stays F16.
- Q4_K/Q5_K/Q6_K/IQ4_NL/IQ4_XS presets get the corresponding Q8_0 protection
  for embeddings, SSM, attention, and the named projections from the shared
  file when those presets are planned.

`tests/qwen4_quant_harness/REPORT.md` compares the mode with
`unsloth/Qwen4-35B-A3B-GGUF` UD quants: 65-99% fewer per-tensor type
differences than `moe-mixed` (excluding UD-Q8_K_XL) with size ratios between
0.96 and 1.07. Remaining differences are mostly Unsloth's per-layer expert
bands, which the rule schema cannot express.

## Native precision floor

For mixed presets, the converter first runs the selected llama-quantize binary
with `--dry-run`, using the same preset, importance matrix, and embedding/output
settings. Protective ladder bumps are emitted only when their storage precision
exceeds the native choice. For example, an edge-layer Q5_K suggestion no longer
replaces a native Q6_K FFN down projection. Equal-width and unknown native formats
retain the native choice; bit width is a conservative ordering, not an accuracy
measurement. Explicit `force_type` and F16/BF16/F32 overrides remain authoritative.

Pure presets have no native mixing to preserve and skip this step. NVFP4 and
MXFP4_MOE retain their existing paths. A failed or unreadable native dry run stops
the mixed conversion rather than silently applying potentially lower precision.
This requires a llama-quantize build with `--dry-run` support. The values below
describe rule suggestions; final mixed-preset choices can be higher.

## NVFP4 selection

NVFP4 selects standard attention `attn_q`, `attn_k`, `attn_v`, `attn_qkv`,
and `attn_output`, together with dense FFN, routed/shared/chunked experts, and
fused expert gate/up weights. This applies to dense and MoE models.

Other eligible weights default to Q8_0, including embeddings, the LM head,
low-rank attention variants, fused `attn_qkv_gate`, and recurrent projections.
Existing explicit precision overrides still apply. Selecting NVFP4 weights
does not change the runtime KV-cache format or enable an FP4 attention kernel.
Tensor names alone cannot distinguish every hybrid architecture that reuses
standard attention names; model-level accuracy remains to be evaluated.

## Added coverage

| New tensor names | Policy |
| --- | --- |
| `ffn_gate_up_exps` | Inherit gate/up expert bumps once per matching rule, including layer-order adjustments and opt-in full-precision overrides. |
| `ffn_gate_chexps`, `ffn_up_chexps`, `ffn_down_chexps` | Inherit the corresponding routed expert policy, not the shared expert policy. |
| `attn_qkv_gate` | Q8_0 for NVFP4; otherwise inherit fused QKV policy; a fused tensor cannot use separate precision for its QKV and gate slices. |
| `shortconv.in_proj`, `shortconv.out_proj` | Inherit existing SSM input/output projection policy. |
| `time_mix_key`, `time_mix_value`, `time_mix_output` | Q8_0 for NVFP4; otherwise use attention key/value/output rules as a role-based starting policy. |
| `channel_mix_key`, `channel_mix_value` | Use FFN up/down rules for non-NVFP4 presets. Keep the existing Q8_0 default for NVFP4 until evaluated. |
| `ssm_x`, `ssm_dt`, `ssm_f_a`, `ssm_f_b`, `ssm_g_a`, `ssm_g_b` | Q8_0 for quantized presets; existing opt-in F16/BF16 mode may override this. |
| `attn_gate` | Q8_0 for NVFP4; otherwise inherit attention value/QKV bumps based on the main quant and layer order, subject to the native precision floor. |
| `time_mix_receptance`, `time_mix_gate` | Inherit `time_mix_value` bumps; retain Q8_0 for NVFP4 and existing full-precision overrides. |
| `channel_mix_receptance` | Inherit `channel_mix_value` bumps; retain Q8_0 for NVFP4 and existing full-precision overrides. |
| `ffn_gate_inp_shexp` | Same Q8_0 control/gate policy. |
| `ssm_beta_alpha` | Extend the existing `ssm_alpha` / `ssm_beta` F32 exception to the fused control projection. |

This transfers the current bump values to equivalent roles, rather than adding
an independently tuned bit width for every architecture. In particular, no
extra expert bump is accumulated twice just because a tensor fuses gate and up.

For example, at an edge layer (normalized order 0), with `is_moe=True`:

| Base preset | Fused gate/up experts | Chunked down experts | SSM dt control |
| --- | --- | --- | --- |
| Q1_0 | IQ1_M | IQ2_XS | Q8_0 |
| IQ2_XS | IQ3_XXS | IQ3_XXS | Q8_0 |
| IQ3_S | IQ4_NL | IQ4_XS | Q8_0 |
| Q2_K | Q3_K | Q3_K | Q8_0 |
| Q3_K | Q4_K | Q4_K | Q8_0 |
| Q4_K | Q5_K | Q5_K | Q8_0 |
| Q5_K | Q6_K | Q6_K | Q8_0 |
| Q6_K | Native base handling | Native base handling | Q8_0 |
| Q8_0 | Native base handling | Native base handling | Q8_0 |
| NVFP4 | NVFP4 | NVFP4 | Q8_0 |

Middle-layer results differ according to the existing layer-order rules.
Legacy Q4_0/Q4_1/Q5_0/Q5_1 presets retain native treatment of large projections,
with the new Q8_0 control/gate exceptions. No ladder bumps are invented for
those families. Full-precision F16/BF16 presets are not in the Q8_0 rule.
`MXFP4_MOE` continues to delegate mixing to llama.cpp and bypasses these rules.

## Evidence and limits

The tensor roles and exclusions were checked against the installed llama.cpp
source and upstream:

- [GGUF tensor definitions](https://github.com/ggml-org/llama.cpp/blob/master/gguf-py/gguf/constants.py)
- [Gate/up fusion during conversion](https://github.com/ggml-org/llama.cpp/blob/master/conversion/base.py)
- [Chunked expert graph](https://github.com/ggml-org/llama.cpp/blob/master/src/models/grovemoe.cpp)
- [Quantizer eligibility and precision selection](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-quant.cpp)

Llama.cpp already excludes norms, small SSM/short-convolution kernels, routing
tables, and several RWKV control tensors. Those exclusions remain authoritative;
a rule does not force an otherwise ineligible tensor to become quantized.

The Q8_0 control rule and projection analogies are conservative engineering
choices, not measured per-model optima. The tests verify rule selection,
boundaries, expert flags, exact tensor matching, and override precedence.
Perplexity/task evaluations on actual model families are still needed before
calling these settings quality-validated. Unknown architectures are not covered
merely because their names match a familiar suffix.
