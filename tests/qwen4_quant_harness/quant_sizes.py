"""GGML quantisation block sizes used for size/bpw comparisons.

Values mirror llama.cpp's GGML_QUANT_SIZES. Keeping them local makes the
harness independent of a llama.cpp checkout.
"""

# type name -> (block elements, bytes per block)
QUANT_SIZES = {
    "F32": (1, 4),
    "F16": (1, 2),
    "Q4_0": (32, 18),
    "Q4_1": (32, 20),
    "Q5_0": (32, 22),
    "Q5_1": (32, 24),
    "Q8_0": (32, 34),
    "Q8_1": (32, 36),
    "Q2_K": (256, 84),
    "Q3_K": (256, 110),
    "Q4_K": (256, 144),
    "Q5_K": (256, 176),
    "Q6_K": (256, 210),
    "Q8_K": (256, 292),
    "IQ2_XXS": (256, 66),
    "IQ2_XS": (256, 74),
    "IQ3_XXS": (256, 98),
    "IQ1_S": (256, 50),
    "IQ4_NL": (32, 18),
    "IQ3_S": (256, 110),
    "IQ2_S": (256, 82),
    "IQ4_XS": (256, 136),
    "I8": (1, 1),
    "I16": (1, 2),
    "I32": (1, 4),
    "I64": (1, 8),
    "F64": (1, 8),
    "IQ1_M": (256, 56),
    "BF16": (1, 2),
    "TQ1_0": (256, 54),
    "TQ2_0": (256, 66),
    "MXFP4": (32, 17),
    "NVFP4": (64, 36),
    "Q1_0": (128, 18),
    "Q2_0": (64, 18),
    "F8_E4M3": (1, 1),
}

# Some llama.cpp tensor names use the alias Q4_K_M/Q5_K_M/Q6_K_M. The GGUF
# type ordinals are the same as Q4_K/Q5_K/Q6_K, so normalise before lookup.
ALIASES = {
    "Q2_K_S": "Q2_K", "Q2_K_M": "Q2_K",
    "Q3_K_S": "Q3_K", "Q3_K_M": "Q3_K", "Q3_K_L": "Q3_K",
    "Q4_K_S": "Q4_K", "Q4_K_M": "Q4_K",
    "Q5_K_S": "Q5_K", "Q5_K_M": "Q5_K",
    "Q6_K_S": "Q6_K", "Q6_K_M": "Q6_K",
    "IQ2_M": "IQ2_S", "IQ3_M": "IQ3_S", "IQ3_XS": "IQ3_XXS",
}


def sizes(type_name):
    name = type_name.upper()
    return QUANT_SIZES[ALIASES.get(name, name)]


def nbytes(shape, type_name):
    n = 1
    for d in shape:
        n *= d
    block, byte = sizes(type_name)
    return n * byte / block
