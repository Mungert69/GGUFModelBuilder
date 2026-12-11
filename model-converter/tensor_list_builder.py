import numpy as np
import argparse
import json
import sys
import os
import re
import subprocess
import shlex
from tempfile import TemporaryDirectory
from pathlib import Path

# Supported ladders (only ggml-supported canonical types)
iq_ladder = [
    "IQ1_S",
    "IQ1_M",
    "IQ2_XXS",
    "IQ2_XS",
    "IQ2_S",
    "IQ3_XXS",
    "IQ3_S",
    "IQ4_NL",
    "IQ4_XS",
]

k1_ladder = [
    "Q1_0",
    "IQ1_S",
    "IQ1_M",
    "IQ2_XXS",
    "IQ2_XS",
    "IQ2_S",
    "IQ3_XXS",
    "IQ3_S",
    "IQ4_NL",
    "IQ4_XS",
    "Q4_K_M",
    "Q5_K_M",
    "Q6_K",
    "Q8_0",
]

k_ladder = [
    "Q2_K",
    "Q3_K",
    "Q4_K",
    "Q5_K",
    "Q6_K",
    "Q8_0",
]

# Cross-family ladder for IQ overflow.
# Do not drop to Q2_K after IQ4_XS; move to higher K_M tiers.
iq_overflow_ladder = [
    "IQ1_S",
    "IQ1_M",
    "IQ2_XXS",
    "IQ2_XS",
    "IQ2_S",
    "IQ3_XXS",
    "IQ3_S",
    "IQ4_NL",
    "IQ4_XS",
    "Q4_K_M",
    "Q5_K_M",
    "Q6_K",
    "Q8_0",
]

quant_substitutions = {
    "IQ2_M": "IQ2_S",  
    "IQ3_M": "IQ3_S", 
    "IQ3_XS": "IQ3_XXS",
    "Q2_K_S": "Q2_K",
    "Q3_K_S": "Q3_K",
    "Q4_K_S": "Q4_K",
    "Q5_K_S": "Q5_K",
    "Q6_K_S": "Q6_K",
    "Q2_K_M": "Q2_K",
    "Q3_K_M": "Q3_K",
    "Q4_K_M": "Q4_K",
    "Q5_K_M": "Q5_K",
    "Q6_K_M": "Q6_K",
}

GGUF_TENSOR_INFO_TIMEOUT = int(os.getenv("GGUF_TENSOR_INFO_TIMEOUT", "300"))

# Quant modes select the rule files applied by process_quantization.
# "normal" and "moe-mixed" keep their historical rule files; "mixed-v2"
# activates the Unsloth-UD approximation rule set.
QUANT_MODES = {
    "normal": {},
    "moe-mixed": {"moe_rules": "quant_rules_moe_mixed.json"},
    "mixed-v2": {
        "shared_rules": "quant_rules_mixed_v2.json",
        "moe_rules": "quant_rules_moe_mixed_v2.json",
    },
}
MIXED_QUANT_MODES = frozenset({"moe-mixed", "mixed-v2"})


def quant_mode_rule_files(quant_mode: str) -> tuple:
    """Return (shared rules file, MoE profile file) for a quant mode.

    A ``None`` shared file means the caller-supplied ``quant_rules_file`` is
    used, which keeps existing modes unchanged.
    """
    if quant_mode not in QUANT_MODES:
        raise ValueError(f"Unknown quant mode: {quant_mode}")
    mode = QUANT_MODES[quant_mode]
    return mode.get("shared_rules"), mode.get("moe_rules", "quant_rules_moe_mixed.json")


def extract_layer_order(name: str) -> int:
    """
    Extract layer order from tensor name
    Example: 'blk.27.attn_k_norm' -> 27
    """
    match = re.search(r'blk\.(\d+)\.', name)
    return int(match.group(1)) if match else -1

def get_current_quant_types(gguf_file: str) -> tuple:
    """Read source tensor types, max layer order, and weight shapes."""
    script_path = Path(__file__).parent / "get_gguf_tensor_info.py"
    quant_types = {}
    weight_shapes = {}
    max_layer_order = -1
    try:
        with TemporaryDirectory() as directory:
            output_file = Path(directory) / "tensor-info.txt"
            subprocess.run(
                [sys.executable, str(script_path), str(Path(gguf_file).expanduser().resolve()),
                 "--include-weight-shapes", "-o", str(output_file)],
                check=True,
                timeout=GGUF_TENSOR_INFO_TIMEOUT,
            )
            with output_file.open() as f:
                for line in f:
                    entry, _, shape = line.rstrip("\n").partition("\t")
                    name, quant = entry.split("=", 1)
                    quant_types[name] = quant
                    if shape:
                        weight_shapes[name] = tuple(map(int, shape.split(",")))
                    max_layer_order = max(max_layer_order, extract_layer_order(name))
        return quant_types, max_layer_order, weight_shapes
    except Exception as e:
        print(f"Error: Failed to read quantization info for {gguf_file}")
        print(f"Details: {str(e)}")
        sys.exit(1)

def normalize_layer_order(layer_order: int, max_layer_order: int) -> float:
    """
    Normalize layer order to 0-10 range
    
    Args:
        layer_order (int): Original layer order
        max_layer_order (int): Maximum layer order in the model
    
    Returns:
        float: Normalized layer order between 0 and 10
    """
    if max_layer_order <= 0:
        return 0
    
    return min(10 * (layer_order / max_layer_order), 10)

def is_match(value, pattern):
    """Check if value matches pattern (string or array)"""
    if isinstance(pattern, (list, tuple)):
        return value in pattern
    return value == pattern

def is_layer_match(layer_name: str, pattern: str) -> bool:
    """Improved wildcard matching for layer names with dot support"""
    if '*' in pattern:
        regex_pattern = '^' + re.escape(pattern).replace(r'\*', '.*') + '$'
        return re.fullmatch(regex_pattern, layer_name) is not None
    return pattern == layer_name

def determine_quant_tier(base_quant: str,
    target_type: str,
    layer_name: str = None,
    is_moe: bool = False,
    layer_order: float = None,
    quant_rules: list = None) -> tuple:
    """
    Improved quantization tier determination with wildcards and F32 protection
    """
    # Never bump F32 layers - keep original precision
    if base_quant == "F32" and target_type != "NVFP4":
        return (base_quant, "Keeping original F32 precision", False)
    

    # Explicit tensor types let formats outside the precision ladders use
    # the same layer-name rules. First matching force_type rule wins.
    for rule in quant_rules or []:
        base_types = rule.get("base_type", [])
        if isinstance(base_types, str):
            base_types = [base_types]
        patterns = rule.get("layer_name", [])
        if isinstance(patterns, str):
            patterns = [patterns]
        if (target_type in base_types and rule.get("force_type")
                and any(is_layer_match(layer_name, pattern) for pattern in patterns)
                and ("experts" not in rule or bool(rule["experts"]) == bool(is_moe))):
            return (rule["force_type"].upper(), "Explicit type from layer rule", True)

    # Q8_0 balances size and precision for weights outside the NVFP4 rules.
    # Existing precision override rules can still protect sensitive tensors.
    if target_type == "NVFP4":
        return ("Q8_0", "NVFP4 layer not selected; use Q8_0", True)

    normalized_target = quant_substitutions.get(target_type, target_type)

    if normalized_target == "Q1_0":
        family_ladder = k1_ladder
        ladder_name = "q1"
    elif normalized_target.startswith("IQ"):
        family_ladder = iq_ladder
        ladder_name = "iq"
    else:
        family_ladder = k_ladder
        ladder_name = "k"

    try:
        target_idx = family_ladder.index(normalized_target)
    except ValueError:
        if ladder_name == "q1":
            fallback = "Q1_0"
        elif ladder_name == "iq":
            fallback = "IQ2_S"
        else:
            fallback = "Q4_K"
        target_idx = family_ladder.index(fallback)
        normalized_target = fallback
    
    default_return = (normalized_target, "No specific rule applied, using target type", False)
    
    if not quant_rules:
        return default_return
    
    total_bump = 0
    bump_reason = ""
    
    for rule in quant_rules:
        # Skip if target type doesn't match (supporting arrays)
        rule_base_types = rule.get('base_type', [])
        if isinstance(rule_base_types, str):
            rule_base_types = [rule_base_types]
        if target_type not in rule_base_types:
            continue
        
        # Skip if layer name doesn't match (with wildcard support)
        if 'layer_name' in rule:
            layer_patterns = rule['layer_name']
            if isinstance(layer_patterns, str):
                layer_patterns = [layer_patterns]
            
            layer_matched = False
            for pattern in layer_patterns:
                if is_layer_match(layer_name, pattern):
                    layer_matched = True
                    break
            
            if not layer_matched:
                continue
        
        # Apply bumps
        base_bump = rule.get('bump_experts', rule.get('bump', 0)) if is_moe else rule.get('bump', 0)
        total_bump += int(base_bump)
        
        # Layer order bumps
        if layer_order is not None and 'bump_order_low' in rule:
            bump_order_low = rule.get('bump_order_low', float('-inf'))
            bump_order_high = rule.get('bump_order_high', float('inf'))
            
            if layer_order <= bump_order_low or layer_order >= bump_order_high:
                order_bump = rule.get('bump_order_experts_val', rule.get('bump_order_val', 0)) if is_moe else rule.get('bump_order_val', 0)
                total_bump += int(order_bump)
                bump_reason += f"Layer order bump: {order_bump} "
    
    if total_bump == 0:
        return default_return
    
    new_idx = target_idx + total_bump

    if new_idx < len(family_ladder):
        bumped_type = family_ladder[new_idx]
    elif ladder_name == "iq":
        try:
            cross_start = iq_overflow_ladder.index(normalized_target)
            bumped_type = iq_overflow_ladder[min(cross_start + total_bump, len(iq_overflow_ladder) - 1)]
        except ValueError:
            bumped_type = family_ladder[-1]
    else:
        bumped_type = family_ladder[-1]

    # Ensure output is canonical / supported for --tensor-type.
    # Overflow ladder may pick *_M tiers conceptually; convert them to ggml-valid
    # tensor types before emitting args.
    bumped_type = quant_substitutions.get(bumped_type, bumped_type)

    full_reason = f"Bumped from {normalized_target} by {total_bump} levels"
    if layer_name:
        full_reason += f" for {layer_name}"
    if bump_reason:
        full_reason += f" ({bump_reason.strip()})"
    
    return bumped_type, full_reason, True

def uses_native_llama_tensor_mixing(target_type: str) -> bool:
    """
    Return True for main quant types that llama-quantize already handles with
    its own tensor-level mixing logic.

    These types should not receive extra --tensor-type overrides from this
    helper, because that would fight the native llama.cpp selection rules.
    """
    return target_type == "MXFP4_MOE"

def apply_precision_override_rule(
    tensor_name, suggested_quant, reason, bump_applied, quant_rules, precision_override,
    is_moe=None, layer_order=None
):
    """
    Checks for override_types rules and applies either:
    - precision overrides (BF16/F16), or
    - bump_all_max overrides (Q8_0).
    - force_type overrides (e.g. F32).
    Returns (suggested_quant, reason, bump_applied).
    """
    effective_override = precision_override.upper() if isinstance(precision_override, str) else None

    for rule in quant_rules:
        override_types = rule.get("override_types", [])
        if isinstance(override_types, str):
            override_types = [override_types]

        # Support wildcard override type rules.
        if "*" not in override_types and (not effective_override or effective_override not in override_types):
            continue

        # Check layer_name match (with wildcard support)
        layer_patterns = rule.get("layer_name", [])
        if isinstance(layer_patterns, str):
            layer_patterns = [layer_patterns]
        if not any(is_layer_match(tensor_name, pattern) for pattern in layer_patterns):
            continue

        # Check experts field if present
        if "experts" in rule:
            if is_moe is None or bool(is_moe) != bool(rule["experts"]):
                continue

        # Check order_low/order_high if present.
        # This uses normalized layer order (0..10), same as bump_order logic.
        if layer_order is not None and "order_low" in rule and "order_high" in rule:
            if not (rule["order_low"] <= layer_order <= rule["order_high"]):
                continue

        # Highest-priority explicit type override.
        forced_type = rule.get("force_type")
        if isinstance(forced_type, str) and forced_type.strip():
            forced_type = forced_type.strip().upper()
            return (
                forced_type,
                f"Override force_type: {forced_type} for {tensor_name} by rule",
                True,
            )

        # If requested, bump matching tensors to the maximum quantized tier.
        # Do not apply this for explicit full-precision override runs.
        if rule.get("bump_all_max", False):
            if effective_override in {"BF16", "F16"}:
                continue
            return (
                "Q8_0",
                f"Override bump_all_max: Q8_0 for {tensor_name} by rule",
                True,
            )

        # All checks passed, apply precision override if present.
        if not effective_override:
            continue
        return (
            effective_override,
            f"Override: {effective_override} for {tensor_name} by rule",
            True,
        )
    return suggested_quant, reason, bump_applied

def protective_bump_exceeds_native(suggested: str, native: str) -> bool:
    """Compare storage precision conservatively; unknown native formats win.

    This is a precision floor, not a claim about relative model accuracy.
    Equal-width native choices are retained as well.
    """
    bits = {
        'Q1_0': 1.125, 'IQ1_S': 1.5625, 'IQ1_M': 1.75,
        'IQ2_XXS': 2.0625, 'IQ2_XS': 2.3125, 'IQ2_S': 2.5625,
        'Q2_0': 2.25, 'Q2_K': 2.625, 'IQ3_XXS': 3.0625, 'Q3_K': 3.4375,
        'IQ3_S': 3.4375, 'IQ4_XS': 4.25, 'IQ4_NL': 4.5,
        'Q4_0': 4.5, 'Q4_1': 5, 'Q4_K': 4.5,
        'Q5_0': 5.5, 'Q5_1': 6, 'Q5_K': 5.5,
        'Q6_K': 6.5625, 'Q8_0': 8.5, 'Q8_1': 9,
        'TQ1_0': 1.6875, 'TQ2_0': 2.0625,
        'NVFP4': 4.5, 'MXFP4': 4.25, 'F8_E4M3': 8, 'MXFP8': 8.25,
        'F16': 16, 'BF16': 16, 'F32': 32,
    }
    suggested, native = suggested.upper(), native.upper()
    return suggested in bits and native in bits and bits[suggested] > bits[native]


def is_low_bit_preset(target_type):
    return target_type.startswith(("IQ1_", "IQ2_", "IQ3_", "Q1_", "Q2_", "Q3_", "TQ1_", "TQ2_"))


def should_preserve_small_attention(name, shape, source_type, target_type, quant_rules):
    """Protect small floating-point attention weights outside named rules."""
    if not (
        is_low_bit_preset(target_type)
        and source_type in {"F16", "BF16", "F32"}
        and re.fullmatch(r"blk\.\d+\.attn_[a-z0-9_]+", name)
        and len(shape) == 2
        and 0 < shape[0] * shape[1] < 1_000_000
    ):
        return False

    for rule in quant_rules:
        patterns = rule.get("layer_name", [])
        if isinstance(patterns, str):
            patterns = [patterns]
        if any(is_layer_match(name, pattern) for pattern in patterns):
            return False
    return True


def is_moe_mixed_edge(layer_order, max_layer_order):
    return layer_order >= 0 and (
        layer_order * 10 <= max_layer_order or layer_order * 10 >= max_layer_order * 9
    )


def moe_mixed_fused_choices(routed_weights, weight_shapes, routed_types, block_sizes, max_layer_order):
    profile = routed_types.get("fused_narrow")
    if not profile:
        return {}

    down_by_layer = {}
    for name in routed_weights:
        block, _, role = name.rpartition(".")
        fused = weight_shapes.get(block + ".ffn_gate_up_exps", ())
        if role not in {"ffn_down_exps", "ffn_down_chexps"} or len(fused) != 3:
            continue
        width = weight_shapes[name][0]
        if width % block_sizes["Q2_0"] == 0 and width % block_sizes["Q2_K"] != 0:
            down_by_layer.setdefault(extract_layer_order(name), []).append(name)

    layers = sorted(down_by_layer)
    low_count = int(len(layers) * profile["down_low_fraction"] + 0.5)
    interior = [layer for layer in layers if not is_moe_mixed_edge(layer, max_layer_order)]
    low_layers = set(interior[:low_count])
    choices = {}
    for layer in layers:
        edge = is_moe_mixed_edge(layer, max_layer_order)
        choices[f"blk.{layer}.ffn_gate_up_exps"] = profile["edge_gate_up"] if edge else profile["gate_up"]
        for name in down_by_layer[layer]:
            choices[name] = ["Q2_0"] if layer in low_layers else ["IQ4_NL"]
    return choices


def moe_mixed_gate_up_preset_choices(routed_weights, weight_shapes, mixed_rules, mixed_config,
                                     target_type, max_layer_order):
    if target_type not in mixed_config.get("gate_up_presets", []):
        return {}

    block_size = mixed_config["block_sizes"][target_type]
    return {
        name: [target_type]
        for name in routed_weights
        if mixed_rules[name.split(".", 2)[2]]["routed_role"] == "gate_up"
        and weight_shapes[name][0] % block_size == 0
        and not is_moe_mixed_edge(extract_layer_order(name), max_layer_order)
    }


def moe_mixed_tensor_type(rule, shape, source_type, routed_types, block_sizes, native_type,
                          routed_candidates=None, edge=False):
    if len(shape) != rule["rank"] or source_type not in {"F16", "BF16", "F32"}:
        return None
    if rule.get("preserve"):
        return source_type

    floor = rule.get("floor")
    if edge:
        floor = rule.get("edge_floor", floor)
    candidates = floor or routed_candidates or routed_types[rule["routed_role"]]
    compatible = next((kind for kind in candidates if shape[0] % block_sizes[kind] == 0), None)
    if edge and not routed_candidates:
        edge_type = rule.get("edge_types", {}).get(compatible)
        if edge_type and shape[0] % block_sizes[edge_type] == 0:
            compatible = edge_type
    if compatible and floor and native_type and not protective_bump_exceeds_native(compatible, native_type):
        return None
    return compatible


def imatrix_entry_sizes(imatrix_file: str) -> dict:
    """Return ``{tensor_name: value_count}`` for the importance matrix.

    llama-quantize requires each entry to hold ``ne[0] * ne[2] * ne[3]`` values
    and aborts when a matrix was generated for a different tensor layout.
    """
    import gguf

    reader = gguf.GGUFReader(imatrix_file)
    sizes = {}
    for tensor in reader.tensors:
        for suffix in (".in_sum2", ".in_sum"):
            if tensor.name.endswith(suffix):
                name = tensor.name[: -len(suffix)]
                sizes.setdefault(name, int(np.prod(tensor.shape)))
                break
    return sizes


def imatrix_tensor_names(imatrix_file: str) -> set:
    """Return the tensor names covered by an importance-matrix GGUF.

    Entries are stored as ``<tensor>.weight.{in_sum,in_sum2,counts,stats}``; the
    set is normalised to the cleaned tensor names used by the rule engine.
    """
    return {
        name[: -len(".weight")] if name.endswith(".weight") else name
        for name in imatrix_entry_sizes(imatrix_file)
    }


# llama-quantize refuses these types unless the tensor has imatrix coverage
# (see tensor_requires_imatrix in llama.cpp/src/llama-quant.cpp).
IMATRIX_REQUIRED_QUANTS = frozenset(
    {"IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ3_XXS"}
)


def force_safe_types_without_imatrix(quant_suggestions, imatrix_names, fallback="Q8_0"):
    """Downgrade imatrix-dependent types for tensors the matrix does not cover.

    Returns ``(suggestions, adjusted)`` where ``adjusted`` lists the tensors that
    were changed. Token embeddings and output tensors are exempt in llama.cpp,
    but they never receive these types here, so no special case is needed.
    """
    result = []
    adjusted = []
    for name, quant, reason in quant_suggestions:
        if quant in IMATRIX_REQUIRED_QUANTS and name not in imatrix_names:
            result.append((name, fallback, f"{reason}; no imatrix data for {quant}"))
            adjusted.append(name)
        else:
            result.append((name, quant, reason))
    return result, adjusted


def preserve_incompatible_imatrix_tensors(quant_suggestions, entry_sizes, current_quants, weight_shapes):
    """Keep the source type when the matrix was built for another tensor layout.

    llama-quantize throws when an entry's value count differs from
    ``ne[0] * ne[2] * ne[3]`` (see llama-quant.cpp). Copying the tensor instead
    of converting it skips the lookup, so the run continues with the exact
    source values. Returns ``(suggestions, preserved_names)``.
    """
    result = []
    preserved = []
    for name, quant, reason in quant_suggestions:
        source = current_quants.get(name, "").split(" (", 1)[0]
        shape = weight_shapes.get(name)
        expected = None
        if shape:
            expected = int(shape[0])
            for dim in list(shape)[2:4]:
                expected *= int(dim)
        actual = entry_sizes.get(name)
        if actual is None:
            actual = entry_sizes.get(name + ".weight")
        if source and actual is not None and expected is not None and actual != expected and quant != source:
            result.append((name, source, f"{reason}; imatrix size {actual} != {expected}, keeping {source}"))
            preserved.append(name)
        else:
            result.append((name, quant, reason))
    return result, preserved


def process_quantization(gguf_file: str, quant_rules_file: str, target_type: str, is_moe: bool = False, precision_override: str = None, native_types: dict = None, quant_mode: str = "normal", native_source: bool = False, imatrix_file: str = None):
    """
    Process quantization for a model based on JSON rules
    
    Args:
        gguf_file (str): Path to the GGUF model file
        quant_rules_file (str): Path to JSON quantization rules
        target_type (str): Target quantization type
        is_moe (bool): Whether this is a Mixture of Experts model
    """
    # Load quantization rules
    shared_rules_file, moe_rules_file = quant_mode_rule_files(quant_mode)
    if shared_rules_file:
        quant_rules_file = Path(__file__).with_name(shared_rules_file)
    mixed_mode = quant_mode in MIXED_QUANT_MODES

    with open(quant_rules_file, 'r') as f:
        quant_rules = json.load(f).get('rules', [])
    
    # Get current quantization types and max layer order
    if native_source:
        if not mixed_mode or not is_low_bit_preset(target_type):
            raise ValueError("Native MoE input requires a low-bit mixed-precision preset (moe-mixed or mixed-v2)")
        from native_moe_source import native_source_metadata
        architecture, current_quants, weight_shapes = native_source_metadata(gguf_file)
        max_layer_order = max(map(extract_layer_order, current_quants), default=-1)
    else:
        current_quants, max_layer_order, weight_shapes = get_current_quant_types(gguf_file)

    # Native llama-quantize mixing types manage tensor selection internally.
    # We must not emit extra --tensor-type overrides for them.
    if uses_native_llama_tensor_mixing(target_type):
        return ""

    mixed_rules = {}
    packed_experts = set()
    if mixed_mode and is_low_bit_preset(target_type):
        if not is_moe:
            raise ValueError("MoE mixed precision requires a Mixture of Experts model")
        with Path(__file__).with_name(moe_rules_file).open() as f:
            mixed_config = json.load(f)
        routed_types = next(
            profile for profile in mixed_config["routed_types"]
            if target_type.startswith(tuple(profile["preset_prefixes"]))
        )
        mixed_rules = {
            layer: rule for rule in mixed_config["rules"] for layer in rule["layer_name"]
        }
        routed_weights = [
            name for name, shape in weight_shapes.items()
            if len(shape) == 3 and re.fullmatch(r"blk\.\d+\..+", name)
            and "routed_role" in mixed_rules.get(name.split(".", 2)[2], {})
        ]
        if not routed_weights:
            raise ValueError("MoE mixed precision requires recognized 3D routed expert weights")
        for name in routed_weights:
            source_type = current_quants[name].split(" (", 1)[0]
            scale = name + ".scale"
            input_scale = name + ".input_scale"
            has_scale = scale in current_quants or input_scale in current_quants
            if source_type in {"F16", "BF16", "F32"} and not has_scale:
                continue
            if not native_source or source_type not in {"NVFP4", "MXFP4", "F8_E4M3", "MXFP8"}:
                raise ValueError("MoE mixed precision requires floating-point routed experts with no separate scales or a supported --native-source")
            if source_type in {"NVFP4", "F8_E4M3"} and scale not in current_quants:
                raise ValueError(f"{name} requires an F32 weight scale")
            for companion in (scale, input_scale):
                if companion in current_quants and (
                    current_quants[companion] != "F32"
                    or weight_shapes[companion] not in {(1,), (weight_shapes[name][2],)}
                ):
                    raise ValueError(f"{companion} must be F32 with one value per tensor or expert")
            packed_experts.add(name)
        if native_source and not packed_experts:
            raise ValueError("--native-source requires at least one packed routed expert weight")
        routed_choices = moe_mixed_fused_choices(
            routed_weights, weight_shapes, routed_types, mixed_config["block_sizes"], max_layer_order
        )
        routed_choices.update(moe_mixed_gate_up_preset_choices(
            routed_weights, weight_shapes, mixed_rules, mixed_config, target_type, max_layer_order
        ))
    
    # Track suggestions
    quant_suggestions = []
    
    # Process each tensor
    for name, current_quant in current_quants.items():
        source_type = current_quant.split(" (", 1)[0]
        if native_source and name in packed_experts:
            role = name.split(".", 2)[2]
            order = extract_layer_order(name)
            choice = moe_mixed_tensor_type(
                mixed_rules[role], weight_shapes[name], "BF16", routed_types, mixed_config["block_sizes"], None,
                routed_candidates=routed_choices.get(name), edge=is_moe_mixed_edge(order, max_layer_order),
            )
            # The Inkling graph consumes companion scales independently of the expert weight type.
            has_scale = name + ".scale" in current_quants or name + ".input_scale" in current_quants
            can_requantize = not has_scale or architecture in {"inkling2", "inkling2_loop"}
            if choice and can_requantize and protective_bump_exceeds_native(source_type, choice):
                quant_suggestions.append((name, choice, "Requantize native expert"))
            else:
                quant_suggestions.append((name, source_type, "Preserve native expert"))
            continue
        if native_source and (
            source_type in {"NVFP4", "MXFP4", "F8_E4M3", "MXFP8"}
            or name + ".scale" in current_quants or name + ".input_scale" in current_quants
        ):
            quant_suggestions.append((name, source_type, "Preserve native weight outside routed experts"))
            continue
        # Skip changing quant type for mxfp4
        if "mxfp4" in str(current_quant).lower() and target_type != "NVFP4":
            print(f"[DEBUG] Preserving mxfp4 quantization for tensor: {name} (current_quant={current_quant})")
            quant_suggestions.append((name, "mxfp4", "Preserve mxfp4 quantization"))
            continue

        # Extract layer order
        layer_order = extract_layer_order(name)
        
        # Normalize layer order to 0-10 range
        normalized_layer_order = normalize_layer_order(layer_order, max_layer_order)
        # Normalize target_type
        normalized_target_type = quant_substitutions.get(target_type, target_type)

        # Determine suggested quantization
        suggested_quant, reason, bump_applied = determine_quant_tier(
            base_quant=current_quant,
            target_type=normalized_target_type,
            layer_name=name,
            is_moe=is_moe,
            layer_order=normalized_layer_order,
            quant_rules=quant_rules
        )
        # A protective bump must never replace a higher native mixed type.
        # Do this before explicit precision overrides, which remain authoritative.
        if native_types is not None and bump_applied and reason.startswith('Bumped from '):
            native = native_types.get(name + '.weight', native_types.get(name))
            if native is None:
                raise ValueError(f'Native quantization plan missing tensor: {name}')
            if not protective_bump_exceeds_native(suggested_quant, native):
                suggested_quant, reason, bump_applied = native, 'Preserving native precision floor', False
        policy_type = "BF16" if native_source and source_type == "Q8_0" else source_type
        if mixed_rules:
            layer = re.fullmatch(r"blk\.\d+\.(.+)", name)
            rule = mixed_rules.get(layer[1]) if layer else None
            if rule:
                edge = is_moe_mixed_edge(layer_order, max_layer_order)
                shape = weight_shapes.get(name, ())
                block_sizes = mixed_config["block_sizes"]
                mixed_type = moe_mixed_tensor_type(
                    rule, shape, policy_type, routed_types, block_sizes, (native_types or {}).get(name + ".weight"),
                    routed_candidates=routed_choices.get(name), edge=edge,
                )
                normal_block = block_sizes.get(suggested_quant)
                keep_normal_edge = (
                    mixed_type and edge and name not in routed_choices and bump_applied
                    and reason.startswith("Bumped from ") and normal_block and shape[0] % normal_block == 0
                    and protective_bump_exceeds_native(suggested_quant, mixed_type)
                )
                if rule.get("preserve") and mixed_type:
                    mixed_type = source_type
                if mixed_type and not keep_normal_edge:
                    suggested_quant, reason, bump_applied = mixed_type, "MoE mixed precision", True

        # Apply override_types rules if precision_override is set
        suggested_quant, reason, bump_applied = apply_precision_override_rule(
            name, suggested_quant, reason, bump_applied, quant_rules, precision_override,
            is_moe=is_moe, layer_order=normalized_layer_order
        )


        
        if bump_applied:
            quant_suggestions.append((name, suggested_quant, reason))
        else:
            if should_preserve_small_attention(
                name, weight_shapes.get(name, ()), policy_type, target_type, quant_rules
            ):
                quant_suggestions.append((name, source_type, "Preserve small attention weight"))
    # Sort by layer number before printing
    def layer_sort_key(item):
        return extract_layer_order(item[0])

    quant_suggestions.sort(key=layer_sort_key)

    if imatrix_file:
        entry_sizes = imatrix_entry_sizes(imatrix_file)
        covered = {
            name[: -len(".weight")] if name.endswith(".weight") else name
            for name in entry_sizes
        }
        quant_suggestions, adjusted = force_safe_types_without_imatrix(quant_suggestions, covered)
        quant_suggestions, preserved = preserve_incompatible_imatrix_tensors(
            quant_suggestions, entry_sizes, current_quants, weight_shapes
        )
        if adjusted:
            print(
                f"⚠ {len(adjusted)} tensor(s) lack importance-matrix data; "
                f"using Q8_0 instead of an imatrix-dependent type"
            )
            if len(adjusted) <= 20:
                print("  " + ", ".join(adjusted))
            else:
                print("  " + ", ".join(adjusted[:20]) + f", ... (+{len(adjusted) - 20} more)")
        if preserved:
            print(
                f"⚠ {len(preserved)} tensor(s) have an incompatible importance-matrix shape; "
                f"keeping the source type instead of converting"
            )
            print("  " + ", ".join(preserved[:20]))

    # Print results
    print("\n=== Quantization Suggestions ===")
    #for name, quant, reason in quant_suggestions:
    #    print(f"Tensor: {name}")
    #    print(f"  Current: {current_quants[name]}")
    #    print(f"  Suggested: {quant}")
    #    print(f"  Reason: {reason}\n")
    
    # Generate tensor-type arguments
    #print("=== Suggested --tensor-type arguments (copy-ready) ===")
    # Tensor names are cleaned of .weight by the inspector. Anchor and escape
    # every regex: a rule for ffn_gate must not also select ffn_gate_inp.
    tensor_args = " ".join(
        "--tensor-type " + shlex.quote(r"^" + re.escape(name) + r"(?:\.weight)?$=" + quant)
        for name, quant, _ in quant_suggestions
    )
    return tensor_args

def main():
    parser = argparse.ArgumentParser(
        description="Determine model quantization based on JSON rules"
    )
    parser.add_argument("gguf_file", help="GGUF model file to analyze")
    parser.add_argument("quant_rules", help="JSON file with quantization rules")
    parser.add_argument("target_type", help="Target quantization type")
    parser.add_argument("--moe", action="store_true", 
                        help="Indicate if this is a Mixture of Experts model")
    parser.add_argument("--quant-mode", choices=tuple(QUANT_MODES), default="normal",
                        help="Set the tensor precision policy (mixed-v2 = Unsloth-UD approximation)")
    parser.add_argument("--native-source", action="store_true", help="Plan from a GGUF with native packed experts")
    
    args = parser.parse_args()
    
    tensor_args = process_quantization(
        gguf_file=args.gguf_file,
        quant_rules_file=args.quant_rules,
        target_type=args.target_type,
        is_moe=args.moe,
        quant_mode=args.quant_mode,
        native_source=args.native_source,
    )
    print(tensor_args)

if __name__ == "__main__":
    main()
