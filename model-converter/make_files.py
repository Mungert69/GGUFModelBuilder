"""
make_files.py

Automates the quantization, chunking, and uploading of GGUF models to Hugging Face Hub.

Main Features:
- Loads quantization configurations from JSON.
- Authenticates with Hugging Face Hub.
- Downloads or generates imatrix files for quantization.
- Applies quantization with fallback logic for compatibility.
- Splits large GGUF files with GGUF-native sharding for Hugging Face uploads.
- Uploads files and chunks to Hugging Face, creating repos as needed.
- Updates README.md with quantization and model details.

Key Functions:
- quantize_model: Orchestrates quantization and upload for a model.
- split_file_standard: Splits large GGUF files into native GGUF shards.
- upload_large_file: Handles chunked upload for large files.
- download_imatrix: Downloads or generates imatrix files for quantization.
- filter_quant_configs: Filters quantization configs based on model size.
- update_readme: Updates README.md with quantization and model info.

Usage:
    python make_files.py <company/model_name> [--allow-requantize] [--is_moe]

Dependencies:
- huggingface_hub
- dotenv
- update_readme.py
- tensor_list_builder.py
- quant_configs.json, quant_rules.json

Environment:
- Requires HF_API_TOKEN in .env file for Hugging Face authentication.

Author: Mungert
"""

import sys
import os
# Load username from file
with open(os.path.join(os.path.dirname(__file__), "username"), "r") as f:
    HF_USERNAME = f.read().strip()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
print("sys.path:", sys.path)
print("Parent dir contents:", os.listdir(os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))))

import json
import re
import math
import traceback
import subprocess
import argparse
import urllib.request
from update_readme import update_readme  # Importing the update_readme function
from tensor_list_builder import MIXED_QUANT_MODES, QUANT_MODES, is_low_bit_preset, process_quantization
import shutil
from huggingface_hub import HfApi, login
from dotenv import load_dotenv
from pathlib import Path
import multiprocessing
import shlex

    # Redis progress tracking
from redis_utils import init_redis_catalog
REDIS_HOST = os.getenv("REDIS_HOST", "redis.readyforquantum.com")
REDIS_PORT = int(os.getenv("REDIS_PORT", "46379"))
REDIS_USER = os.getenv("REDIS_USER", "admin")
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD")
catalog = init_redis_catalog(
    host=REDIS_HOST,
    port=REDIS_PORT,
    password=REDIS_PASSWORD,
    user=REDIS_USER,
    ssl=True
)

threads = multiprocessing.cpu_count()

base_dir = os.path.expanduser("~/code/models")
run_dir = os.path.abspath("./")
quant_rules_path=os.path.abspath("./quant_rules.json")
# Load the .env file
load_dotenv()

# Read the API token from the .env file
api_token = os.getenv("HF_API_TOKEN")

if not api_token:
    print("Error: Hugging Face API token not found in .env file.")
    exit()

# Authenticate with the Hugging Face Hub
try:
    login(token=api_token)
    print("Authentication successful.")
except Exception as e:
    print(f"Authentication failed: {e}")
    exit()

# Initialize Hugging Face API
api = HfApi()

IMATRIX_BASE_URL = "https://huggingface.co/bartowski/"

# Load QUANT_CONFIGS from JSON file
quant_file = Path("quant_configs.json")
if quant_file.exists():
    with quant_file.open("r") as file:
        quant_data = json.load(file)
else:
    print(f"Error: Quantization config file '{quant_file}' not found.")
    exit()

# Convert each configuration dictionary to a tuple with the same structure as before
QUANT_CONFIGS = [
    (
        item["name"],
        item["type"],
        item["embed_type"],
        item["output_type"],
        item["use_imatrix"],
        item["use_pure"]
    )
    for item in quant_data
]

# Print loaded configurations
print("Loaded QUANT_CONFIGS:")
for config in QUANT_CONFIGS:
    print(config)

QUANT_BIT_LEVELS = {
    # Effective bits-per-weight approximations for filtering/ordering
    "Q1_0": 1.125,
    "IQ1_S": 1.6, "IQ1_M": 1.75,
    "IQ2_XXS": 2.1, "IQ2_XS": 2.3, "IQ2_S": 2.6, "IQ2_M": 2.6,
    "Q2_K": 2.6, "Q2_K_S": 2.6, "Q2_K_M": 2.6,
    "IQ3_XXS": 3.1, "IQ3_XS": 3.1, "IQ3_S": 3.4, "IQ3_M": 3.4,
    "Q3_K": 3.3, "Q3_K_S": 3.3, "Q3_K_M": 3.3,
    "IQ4_NL": 3.8, "IQ4_XS": 4.5,
    "Q4_K": 4.5, "Q4_K_S": 4.5, "Q4_K_M": 4.5, "Q4_0": 4.0, "Q4_1": 4.0,
    "MXFP4_MOE": 4.0, "NVFP4": 4.5,
    "Q5_K": 5.5, "Q5_K_S": 5.5, "Q5_K_M": 5.5, "Q5_0": 5.0, "Q5_1": 5.0,
    "Q6_K": 6.6, "Q8_0": 8.0, "F16": 16.0, "BF16": 16.0
}
def get_standard_chunk_name(base_name, quant_type, part_num, total_parts):
    """Generate HF-standard chunk names with validation"""
    # Clean the base name by removing existing quantization suffixes
    clean_base = re.sub(r'-(f16|bf16|q[0-9]_[kmls]|iq\d_\w+)$', '', base_name, flags=re.IGNORECASE)
    
    # Validate and convert part numbers
    try:
        part_num = int(part_num)
        total_parts = int(total_parts)
    except (ValueError, TypeError):
        raise ValueError("Part numbers must be integers")
    
    return f"{clean_base}-{quant_type}-{part_num:05d}-of-{total_parts:05d}.gguf"


def llama_cpp_env(binary):
    """Load shared libraries beside the selected tool before system copies."""
    env = os.environ.copy()
    if sys.platform.startswith("linux"):
        resolved = shutil.which(str(binary)) or str(binary)
        library_dir = str(Path(resolved).resolve().parent)
        existing = env.get("LD_LIBRARY_PATH")
        env["LD_LIBRARY_PATH"] = (
            os.pathsep.join([library_dir, existing]) if existing else library_dir
        )
    return env


def _find_gguf_split_binary():
    """Locate llama-gguf-split binary, preferring explicit override."""
    # Explicit override for custom installs.
    env_bin = os.getenv("GGUF_SPLIT_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    # PATH lookup for standard installs.
    path_bin = shutil.which("llama-gguf-split")
    if path_bin:
        return path_bin

    # Common local build locations for this project.
    candidates = [
        os.path.expanduser("~/code/models/llama.cpp/build/bin/llama-gguf-split"),
        "/home/mahadeva/code/models/llama.cpp/build/bin/llama-gguf-split",
        os.path.expanduser("~/code/llama.cpp/build/bin/llama-gguf-split"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    return None


def _split_size_arg(chunk_size_bytes):
    """
    Convert byte target into llama-gguf-split size argument.
    Uses a 5% safety margin to stay below host upload limits.
    """
    safe_chunk_size = max(1, int(chunk_size_bytes * 0.95))
    if safe_chunk_size >= 1_000_000_000:
        return f"{max(1, safe_chunk_size // 1_000_000_000)}G"
    return f"{max(1, safe_chunk_size // 1_000_000)}M"


def _split_file_standard_legacy_bytes(file_path, quant_type, chunk_size):
    """Legacy byte chunking fallback for non-GGUF files."""
    file_name = os.path.basename(file_path)
    base_name = file_name.replace('.gguf', '')
    
    # Initialize variables
    chunk_paths = []
    part_num = 1
    read_size = 1 * 1024**3  # 1GB read buffer
    safe_chunk_size = int(chunk_size * 0.95)  # 5% safety buffer

    try:
        # First pass to determine total chunks needed
        with open(file_path, 'rb') as f:
            total_size = os.path.getsize(file_path)
            total_parts = math.ceil(total_size / safe_chunk_size)
        
        # Second pass for actual splitting
        with open(file_path, 'rb') as f:
            for current_part in range(1, total_parts + 1):
                chunk_name = get_standard_chunk_name(base_name, quant_type, current_part, total_parts)
                chunk_path = os.path.join(os.path.dirname(file_path), chunk_name)
                
                bytes_written = 0
                with open(chunk_path, 'wb') as chunk_file:
                    while bytes_written < safe_chunk_size:
                        data = f.read(min(read_size, safe_chunk_size - bytes_written))
                        if not data:
                            break
                        chunk_file.write(data)
                        bytes_written += len(data)
                
                chunk_paths.append(chunk_path)
                
                # Check if we've reached EOF
                if bytes_written < safe_chunk_size:
                    break
        
        return chunk_paths

    except Exception as e:
        # Cleanup any partial files
        for chunk in chunk_paths:
            try:
                os.remove(chunk)
            except:
                pass
        raise RuntimeError(f"Failed to split file: {str(e)}")


def split_file_standard(file_path, quant_type, chunk_size=45*1024**3):
    """
    Split large files for HF upload.
    - GGUF: use llama-gguf-split for native GGUF shards.
    - Non-GGUF: fallback to legacy byte chunking.
    """
    # Keep signature parity; quant_type is currently only used for legacy naming.
    _ = quant_type
    input_path = Path(file_path)

    if not input_path.exists():
        raise RuntimeError(f"Input file not found: {file_path}")

    # Native GGUF splitting is required for public model shards.
    if input_path.suffix.lower() == ".gguf":
        split_bin = _find_gguf_split_binary()
        if not split_bin:
            raise RuntimeError(
                "llama-gguf-split not found. Set GGUF_SPLIT_BIN or install/build llama.cpp tools."
            )

        # Expected output naming: <prefix>-00001-of-000NN.gguf
        stem = input_path.stem
        split_pattern = re.compile(rf"^{re.escape(stem)}-\d{{5}}-of-\d{{5}}\.gguf$")
        existing = [
            p for p in input_path.parent.iterdir()
            if p.is_file() and split_pattern.match(p.name)
        ]

        # Remove stale shards from previous failed runs to avoid mixing old/new parts.
        for old_part in existing:
            try:
                old_part.unlink()
            except Exception:
                pass

        size_arg = _split_size_arg(chunk_size)
        cmd = [
            split_bin,
            "--split",
            "--split-max-size", size_arg,
            str(input_path),
            str(input_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                text=True,
                env=llama_cpp_env(cmd[0]),
            )
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "").strip()
            stdout = (e.stdout or "").strip()
            details = "\n".join(x for x in [stdout, stderr] if x)
            raise RuntimeError(f"GGUF split failed for {file_path}.\n{details}") from e

        chunks = sorted(
            str(p) for p in input_path.parent.iterdir()
            if p.is_file() and split_pattern.match(p.name)
        )
        if not chunks:
            details = "\n".join(x for x in [proc.stdout.strip(), proc.stderr.strip()] if x)
            raise RuntimeError(
                f"GGUF split produced no shard files for {file_path}. Command output:\n{details}"
            )
        return chunks

    # Non-GGUF fallback (rare; keeps previous behavior for arbitrary large assets).
    print(f"⚠ Non-GGUF large file; using legacy byte chunking: {file_path}")
    return _split_file_standard_legacy_bytes(file_path, quant_type, chunk_size)

def upload_file_to_hf(file_path, repo_id, create_dir=False, quant_name=None):
    """Robust uploader with explicit folder control"""
    try:
        filename = os.path.basename(file_path)
        
        if create_dir:
            if not quant_name:
                raise ValueError("quant_name required when create_dir=True")
            # Standardize folder naming
            folder_name = quant_name.lower().strip().replace("_", "-")
            path_in_repo = f"{folder_name}/{filename}".replace("\\", "/")
        else:
            path_in_repo = filename

        api.upload_file(
            path_or_fileobj=file_path,
            path_in_repo=path_in_repo,
            repo_id=repo_id,
            token=api_token,
        )
        return True
    except Exception as e:
        print(f"❌ Error uploading {filename}: {str(e)}")
        return False


def upload_large_file(file_path, repo_id, quant_name):
    """Enhanced large file handler - directory only for chunked uploads"""
    try:
        file_size = os.path.getsize(file_path)
        print(f"\n📦 Processing: {os.path.basename(file_path)} ({file_size / 1024**3:.2f}GB)")
        
        if file_size <= 49.5 * 1024**3:
            print("🔼 Uploading file directly (no chunking)")
            return upload_file_to_hf(file_path, repo_id)

        # Large file chunking
        print("🔪 Splitting large file...")
        chunks = split_file_standard(file_path, quant_name)
        for chunk in chunks:
            if not upload_file_to_hf(chunk, repo_id, create_dir=True, quant_name=quant_name):
                raise RuntimeError(f"Chunk upload failed: {chunk}")
            os.remove(chunk)
        return True
    except Exception as e:
        print(f"❌ Error during upload: {e}")
        return False

def get_model_size(base_name):
    """Enhanced model size extraction from name with better pattern matching"""
    import re
    
    # Common patterns in model names
    patterns = [
        r'(\d+\.?\d*)\s*([bm])b?',  # Matches "7b", "1.5b", "350m"
        r'-(\d+)([bm])-',           # Matches "-7b-", "-350m-"
        r'_(\d+)([bm])_',           # Matches "_7b_", "_350m_"
        r'(\d+)([bm])\D',           # Matches "7b-", "350m_"
        r'(\d+)([bm])$',            # Matches "7b", "350m" at end
    ]
    
    for pattern in patterns:
        match = re.search(pattern, base_name, re.IGNORECASE)
        if match:
            size = float(match.group(1))
            size_unit = match.group(2).lower()
            if size_unit == 'b':  # Billion
                return int(size * 1e9)
            elif size_unit == 'm':  # Million
                return int(size * 1e6)
    
    print(f"⚠ Couldn't determine model size from name: {base_name}")
    return None

def filter_quant_configs(base_name, configs, model_id=None):
    """Filter quantization configs based on model size, adding TQ quants if 'TriLM' is in the name."""
    model_size = get_model_size(base_name)
    entry = None
    if model_id:
        entry = catalog.get_model(model_id)
    is_moe_model = bool(entry.get("is_moe", False)) if entry else False

    if not model_size and entry:
        try:
            parameters = float(entry.get("parameters", 0) or 0)
        except Exception:
            parameters = 0
        if parameters > 0:
            model_size = parameters
            print(f"ℹ️ Using catalog parameters={model_size/1e9:.2f}B for {model_id}")

    if not model_size:
        print("⚠ Couldn't determine model size from name or catalog. Using all quantizations.")
        return configs

    effective_size = model_size
    if entry:
        try:
            is_moe = bool(entry.get("is_moe", False))
            expert_size = float(entry.get("expert_param_size", 0) or 0)
            no_experts = float(entry.get("no_experts", 0) or 0)

            name_expert_size = None
            if is_moe:
                # Heuristic: parse "-A3B-" / "-a21b-" in the base name for per-expert size
                m = re.search(r"-a(\d+(?:\.\d+)?)b-", base_name, re.IGNORECASE)
                if m:
                    name_expert_size = float(m.group(1)) * 1e9

                if expert_size > 0:
                    effective_size = expert_size
                    print(f"ℹ️ Using expert_param_size={effective_size/1e9:.2f}B from catalog for {model_id}")
                elif no_experts > 0 and model_size > 0:
                    effective_size = model_size / no_experts
                    print(f"ℹ️ Using per-expert size {effective_size/1e9:.2f}B from no_experts={no_experts} for {model_id}")
                elif name_expert_size:
                    effective_size = name_expert_size
                    print(f"ℹ️ Using name-derived expert size {effective_size/1e9:.2f}B from pattern in {base_name}")
        except Exception:
            pass

    # For tiny models, avoid 1–2 bpw entirely. Allow 2.x on mid-size, 1.x only on big.
    min_bits = 3.0 if effective_size < 3e9 else (   # <4B effective: start at ~3 bpw
                2.3 if effective_size < 10e9 else   # 4-10B effective: allow 2.x bpw
                1.0)                                 # 10B+ effective: allow all

    filtered = []
    for config in configs:
        quant_type = config[1]
        bits = QUANT_BIT_LEVELS.get(quant_type, 16)

        if (
            bits >= min_bits
            and (not quant_type.startswith("TQ") or "TriLM" in base_name)
            and (quant_type != "MXFP4_MOE" or is_moe_model)
        ):
            filtered.append(config)
        else:
            print(f"⚠ Skipping {quant_type} ({bits}bit) for {base_name} "
                f"(effective {effective_size/1e9:.1f}B) - too aggressive")

    return filtered

def build_imatrix_urls(company_name, model_name):
    """Build possible URLs for the imatrix file using the company name and model name."""
    company_name_parts = company_name.split("-")
    first_part_company_name_cap = company_name_parts[0].capitalize()
    model_name_parts = model_name.split("-")
    if model_name_parts[0] == first_part_company_name_cap:
        model_name_corrected = "-".join(model_name_parts[1:])
    else:
        model_name_corrected = model_name
    model_name_1 = f"{first_part_company_name_cap}-{model_name_corrected}"
    model_name_2 = f"{company_name}_{model_name}"
    return [
        f"{IMATRIX_BASE_URL}{model_name}-GGUF/resolve/main/{model_name}-imatrix.gguf",
        f"{IMATRIX_BASE_URL}{model_name_1}-GGUF/resolve/main/{model_name_1}-imatrix.gguf",
        f"{IMATRIX_BASE_URL}{model_name_2}-GGUF/resolve/main/{model_name_2}-imatrix.gguf"
    ]

def download_imatrix(input_dir, company_name, model_name, force_new=False, input_model=None):
    """Download or generate the imatrix file and upload it to Hugging Face Hub."""
    parent_dir = os.path.abspath(os.path.join(input_dir, os.pardir))  # This properly gets parent
    imatrix_dir = os.path.join(parent_dir, "imatrix-files")
    imatrix_file_copy = os.path.join(imatrix_dir, f"{model_name}-imatrix.gguf")
    imatrix_file = os.path.join(input_dir, f"{model_name}-imatrix.gguf")

    def usable_imatrix(path):
        """Reject empty files left behind by an interrupted download/generation."""
        return os.path.isfile(path) and os.path.getsize(path) > 0
    
    if not force_new and usable_imatrix(imatrix_file_copy):
        print(f"Found existing imatrix file in 'imatrix-files' directory: {imatrix_file_copy}")
        shutil.copy(imatrix_file_copy, imatrix_file)
        print(f"Copied imatrix file to model's folder: {imatrix_file}")
        return imatrix_file
    
    if force_new or not usable_imatrix(imatrix_file):
        if force_new:
            print(f"Forcing local generation of a new imatrix: {imatrix_file}")
            urls = []
        else:
            print(f"{imatrix_file} not found. Attempting to download...")
            urls = build_imatrix_urls(company_name, model_name)
        downloaded = False
        download_tmp = f"{imatrix_file}.download"
        for url in urls:
            try:
                print(f"Trying: {url}")
                if os.path.exists(download_tmp):
                    os.remove(download_tmp)
                urllib.request.urlretrieve(url, download_tmp)
                if not usable_imatrix(download_tmp):
                    raise RuntimeError("downloaded imatrix is empty")
                os.replace(download_tmp, imatrix_file)
                print(f"Successfully downloaded imatrix from {url}")
                downloaded = True
                break
            except Exception as e:
                print(f"Failed to download from {url}: {e}")
                if os.path.exists(download_tmp):
                    os.remove(download_tmp)

        if not downloaded:
            if not force_new:
                print("All download attempts failed. Generating imatrix locally...")
            model_path = input_model or os.path.join(input_dir, f"{model_name}-bf16.gguf")
            if not os.path.exists(model_path):
                raise FileNotFoundError(f"Cannot generate imatrix: {model_path} not found")
            imatrix_train_set = f"{run_dir}/imatrix-train-set"
            generate_tmp = f"{imatrix_file}.generate"
            if os.path.exists(generate_tmp):
                os.remove(generate_tmp)
            command = [
                f"{base_dir}/llama.cpp/llama-imatrix",
                "-m", model_path,
                "-f", imatrix_train_set,
                "-o", generate_tmp,
                "--threads", str(threads)
            ]
            print("Running:", " ".join(command))
            result = subprocess.run(
                command, capture_output=True, text=True, env=llama_cpp_env(command[0])
            )
            if result.returncode != 0:
                print("Error generating imatrix:")
                print(result.stderr)
                if os.path.exists(generate_tmp):
                    os.remove(generate_tmp)
                raise RuntimeError("Failed to generate imatrix file")
            else:
                if not usable_imatrix(generate_tmp):
                    raise RuntimeError("Generated imatrix file is empty or missing")
                os.replace(generate_tmp, imatrix_file)
                print("Successfully generated imatrix file")
                os.makedirs(imatrix_dir, exist_ok=True)
                shutil.copy(imatrix_file, imatrix_file_copy)
                print(f"Saved a copy of the imatrix file to: {imatrix_file_copy}")
    
    else:
        print(f"{imatrix_file} already exists. Skipping download.")
    
    return imatrix_file

GENERATED_README_MARKER = "<!--Begin Original Model Card-->"


def ensure_source_readme(output_dir, model_id):
    """Fetch the upstream model card when conversion was skipped.

    A pre-existing BF16 GGUF (recovery, resume, or a rerun) bypasses
    ``download_convert.py``, which is what normally copies the source README
    into the working directory. ``update_readme`` needs that card as its base.

    A card that already contains the generated-model marker is refreshed from
    upstream: ``update_readme`` inserts its sections before the original card,
    so reusing an already-generated file would duplicate them.
    """
    readme_path = os.path.join(output_dir, "README.md")
    if not model_id:
        return readme_path
    if os.path.exists(readme_path):
        with open(readme_path, "r", errors="replace") as handle:
            if GENERATED_README_MARKER not in handle.read():
                return readme_path
    url = f"https://huggingface.co/{model_id}/raw/main/README.md"
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            content = response.read()
        if content:
            with open(readme_path, "wb") as handle:
                handle.write(content)
            print(f"Downloaded source README for {model_id}")
    except Exception as e:
        print(f"⚠ Could not fetch source README for {model_id}: {e}")
    return readme_path


def set_repo_visibility(repo_id, private, api_token):
    """Switch repository visibility across huggingface_hub versions.

    ``update_repo_visibility`` was replaced by ``update_repo_settings`` in
    huggingface_hub 2.x; support both so publishing works on either.
    """
    api = HfApi()
    if hasattr(api, "update_repo_settings"):
        api.update_repo_settings(repo_id=repo_id, private=private, token=api_token)
    else:
        api.update_repo_visibility(repo_id=repo_id, private=private, token=api_token)


def resolve_visibility(private, publish):
    """Return the repository visibility a run must end with.

    Publishing is opt-in. Without an explicit ``--publish`` the repository stays
    (or is created) private, so a default run can never make files public.
    """
    if private and publish:
        raise ValueError("--private and --publish are mutually exclusive")
    return "public" if publish else "private"


def create_repo_if_not_exists(repo_id, api_token, private=False):
    """Check if the repository exists, and create it if it doesn't.

    Prints the repository's actual visibility and warns if a private run targets
    an existing public repository, so uploads are never silently public.
    """
    api = HfApi()
    try:
        api.create_repo(repo_id, exist_ok=True, private=private, token=api_token)
        try:
            info = api.repo_info(repo_id, token=api_token)
            actual_private = bool(getattr(info, "private", False))
        except Exception:
            actual_private = None
        if actual_private is None:
            print(f"Repository {repo_id} is ready (visibility unknown).")
        elif private and not actual_private:
            print(f"⚠ Repository {repo_id} already exists as PUBLIC; uploaded files will be public.")
        else:
            print(f"Repository {repo_id} is ready ({'private' if actual_private else 'public'}).")
        return True
    except Exception as e:
        print(f"Error creating repository: {e}")
        return False

def needs_compatibility_check(quant_type, tensor_type, embed_type):
    """Determine if we need to check compatibility for Q5_K/Q6_K tensor/embed types"""
    return (tensor_type in ["Q5_K", "Q6_K"] or 
            embed_type in ["Q5_K", "Q6_K"])

def quantize_with_fallback(model_path, output_path, quant_type, tensor_type=None, embed_type=None, 
                        use_imatrix=None, use_pure=False, allow_requantize=False, is_moe=False, precision_override=None,
                        quant_mode="normal", native_source=False):
    """Perform quantization with automatic fallback for Q5_K/Q6_K tensor/embed types"""
    temp_output = f"{output_path}.tmp"
    tensor_args = process_quantization(
        gguf_file=model_path,
        quant_rules_file=quant_rules_path,
        target_type=quant_type,
        is_moe=is_moe,
        precision_override=precision_override,
        quant_mode=quant_mode,
        native_source=native_source,
        imatrix_file=use_imatrix,
    )
    print(f"is_moe is {is_moe} using tensor args : {tensor_args}")

    def run_quantization(t_type, e_type):
        """Helper function to run quantization with specific types"""
        print(f"trying with quants embedding {e_type} output {t_type} quant type {quant_type}")
        command = [f"{base_dir}/llama.cpp/llama-quantize"]
        if allow_requantize or native_source:
            command.append("--allow-requantize")
        if use_imatrix:
            command.extend(["--imatrix", use_imatrix])
        if use_pure:
            command.append("--pure")
        if t_type and e_type:
            command.extend(["--output-tensor-type", t_type])
            command.extend(["--token-embedding-type", e_type])
        # NVFP4 is a ggml tensor type, not a llama file-type preset.
        # Q8_0 supplies the base file type; explicit overrides select NVFP4.
        cli_quant_type = "Q8_0" if quant_type == "NVFP4" else quant_type
        effective_tensor_args = tensor_args
        if tensor_args and not use_pure and quant_type not in {"NVFP4", "MXFP4_MOE", "F16", "BF16", "F32"}:
            # Ask this exact binary for native choices, with the same imatrix,
            # embedding/output flags and preset. Never duplicate its heuristics.
            dry_command = command + ["--dry-run", model_path, temp_output, cli_quant_type, str(threads)]
            plan = subprocess.run(dry_command, capture_output=True, text=False,
                                  env=llama_cpp_env(command[0]))
            if plan.returncode != 0:
                return plan
            plan_text = (plan.stdout or b'') + b'\n' + (plan.stderr or b'')
            native_types = {}
            for line in plan_text.decode('utf-8', errors='replace').splitlines():
                match = re.match(r'^\[\s*\d+/\s*\d+\]\s+(\S+)\s+-.*type\s*=\s*(\w+),\s*size\s*=', line)
                if match:
                    selected = re.search(r'->.*\((\w+)\)\s*$', line)
                    native_types[match[1]] = selected[1] if selected else match[2]
            if not native_types:
                raise RuntimeError('Cannot read native quantization dry-run plan; refusing unsafe precision overrides')
            effective_tensor_args = process_quantization(
                gguf_file=model_path, quant_rules_file=quant_rules_path,
                target_type=quant_type, is_moe=is_moe,
                precision_override=precision_override, native_types=native_types, quant_mode=quant_mode,
                native_source=native_source, imatrix_file=use_imatrix)
        command.extend(shlex.split(effective_tensor_args))
        command.extend([model_path, temp_output, cli_quant_type])
        command.append(str(threads))
        print(f"Running command {command}")

        result = subprocess.run(
            command, capture_output=True, text=False, env=llama_cpp_env(command[0])
        )
        if result.stdout:
            try:
                print("Output:", result.stdout.decode("utf-8"))
            except UnicodeDecodeError:
                print("Output (non-UTF8):", result.stdout.decode("utf-8", errors="replace"))
        if result.stderr:
            try:
                print("Errors:", result.stderr.decode("utf-8"))
            except UnicodeDecodeError:
                print("Errors (non-UTF8):", result.stderr.decode("utf-8", errors="replace"))
        if native_source and result.returncode == 0:
            from native_moe_source import verify_native_output
            try:
                verify_native_output(model_path, temp_output, effective_tensor_args)
            except Exception:
                Path(temp_output).unlink(missing_ok=True)
                raise
        return result

    # First try with original types
    if not needs_compatibility_check(quant_type, tensor_type, embed_type):
        result = run_quantization(tensor_type, embed_type)
        if result.returncode == 0:
            os.rename(temp_output, output_path)
            return True
        print(f"⚠ Quantization failed with unexpected error:")
        print(result.stderr)
        return False

    # Try with original Q5_K/Q6_K types first
    result = run_quantization(tensor_type, embed_type)
    if result.returncode == 0:
        os.rename(temp_output, output_path)
        return True
    
    # If failed, try with Q5_1 fallback for tensor/embed types
    print(f"⚠ Q5_K/Q6_K tensor/embed types not compatible, falling back to Q5_1")
    adjusted_tensor = tensor_type if tensor_type not in ["Q5_K", "Q6_K"] else "Q5_1"
    adjusted_embed = embed_type if embed_type not in ["Q5_K", "Q6_K"] else "Q5_1"
    
    result = run_quantization(adjusted_tensor, adjusted_embed)
    if result.returncode == 0:
        os.rename(temp_output, output_path)
        return True
    
    print(f"❌ Quantization failed even with fallback:")
    print(result.stderr)
    try:
        os.remove(temp_output)
    except:
        pass
    return False

def select_quant_configs(all_configs, quants):
    """Return the explicitly requested quant configs, preserving config order.

    Explicit names bypass the model-size heuristic so low-bit presets can be
    forced even when they are normally considered too aggressive for a model.
    Raises ValueError for unknown names or an empty selection.
    """
    if not quants:
        return list(all_configs)
    wanted = [q.strip().lower() for q in quants if q and q.strip()]
    names = [cfg[0].lower() for cfg in all_configs]
    unknown = [q for q in wanted if q not in names]
    if unknown:
        raise ValueError(f"Unknown quant(s) {unknown}; available: {names}")
    wanted_set = set(wanted)
    selected = [cfg for cfg in all_configs if cfg[0].lower() in wanted_set]
    if not selected:
        raise ValueError("--quants selected no quantization configs")
    return selected


def select_mixed_configs(all_configs, quants):
    """Preset selection for a mixed-precision run.

    Without explicit names, only low-bit presets run (the UD profiles apply
    there). With ``--quants``, any configured preset may be requested; the
    shared floor rules still apply to it.
    """
    usable = [
        (suffix, quant_type, output_type, embed_type, True, use_pure)
        for suffix, quant_type, output_type, embed_type, _, use_pure in all_configs
    ]
    if quants:
        return select_quant_configs(usable, quants)
    return [cfg for cfg in usable if is_low_bit_preset(cfg[1])]


def quantize_model(input_model, company_name, base_name, allow_requantize=False, is_moe=False, resume_quant=None, force_new_imatrix=False, quant_mode="normal", native_source=False, no_upload=False, private=False, publish=False, quants=None):
    """Quantize the model and upload files following HF standards, with progress tracking.

    When no_upload is True, quantization runs fully locally: no repository is
    created, nothing is uploaded, and completed quants/imatrix are kept on disk.
    The repository is created private and left private unless ``publish`` is set;
    publishing is always an explicit opt-in.
    When quants is set, only the named quantization configs are produced.
    """
    # Setup paths and directories
    input_dir = os.path.dirname(input_model)
    output_dir = input_dir
    model_id = f"{company_name}/{base_name}" if company_name else base_name
    mixed_mode = quant_mode in MIXED_QUANT_MODES
    if native_source and not mixed_mode:
        raise ValueError("--native-source requires --quant-mode moe-mixed or mixed-v2")
    if not os.path.isfile(input_model):
        raise FileNotFoundError(f"Input GGUF not found: {input_model}")
    if mixed_mode:
        if not is_moe:
            raise ValueError("MoE mixed precision requires a Mixture of Experts model")
        # Default mixed runs stay on low-bit presets. An explicit --quants may
        # name a higher preset (Q4_0, Q5_0, ...): it still gets the shared floor
        # rules, while the routed per-expert profiles only apply where defined.
        filtered_configs = select_mixed_configs(QUANT_CONFIGS, quants)
        if not filtered_configs:
            raise ValueError("MoE mixed precision requires at least one preset in quant_configs.json")
        if native_source:
            # Validate the input before generating the importance matrix.
            process_quantization(input_model, quant_rules_path, filtered_configs[0][1],
                                 is_moe=True, quant_mode=quant_mode, native_source=True)
    # On a resumed conversion, retain the last completed quant while ensuring the
    # imatrix exists. Otherwise a stop during imatrix recovery would replace useful
    # resume state with the sentinel value "imatrix".
    if company_name is not None and base_name is not None and not resume_quant:
        catalog.set_quant_progress(f"{company_name}/{base_name}", "imatrix")

    imatrix_file = download_imatrix(
        input_dir, company_name, base_name, force_new=force_new_imatrix, input_model=input_model
    )
    repo_id = f"{HF_USERNAME}/{base_name}-GGUF"

    os.makedirs(output_dir, exist_ok=True)

    if quants:
        # Explicit selection wins over the size heuristic: the user asked for
        # these quants, so produce them even if they are normally considered
        # "too aggressive" for the model's effective size.
        if not mixed_mode:
            filtered_configs = select_quant_configs(QUANT_CONFIGS, quants)
        print(f"🎯 Restricted to requested quant(s): {', '.join(cfg[0] for cfg in filtered_configs)}")
    elif not mixed_mode:
        filtered_configs = filter_quant_configs(base_name, QUANT_CONFIGS, model_id=model_id)

    print(f"🏗 Selected {len(filtered_configs)} quantizations for {base_name}")

    # Progress tracking: determine where to resume
    # Keep resume markers separate even though both modes publish the same paths.
    # Old mixed markers refer to suffixed files and must be rebuilt too.
    progress_prefix = f"{quant_mode}:native:" if native_source else f"{quant_mode}:" if mixed_mode else ""
    quant_names = [progress_prefix + cfg[0] for cfg in filtered_configs]
    start_idx = 0
    # Ignore "imatrix" as a valid resume_quant
    if resume_quant == "imatrix":
        print("Resume quant is 'imatrix', which is not a quantization config. Starting from the beginning.")
    elif resume_quant and resume_quant in quant_names:
        start_idx = quant_names.index(resume_quant) + 1
        if start_idx >= len(quant_names):
            print(f"All quantizations completed for this model. Will upload imatrix and update README if needed.")
    elif resume_quant:
        print(f"Warning: resume_quant '{resume_quant}' not found in quant list. Will start from beginning.")

    # Initialize repo tracking
    repo_created = False
    # Track if we've created any IQ1/IQ2 files
    has_iq1_iq2_files = False
    # Track per-quant results so the pipeline never reports success for a run
    # that produced nothing or silently dropped a requested quant.
    succeeded_quants = []
    failed_quants = []
    failed_uploads = []

    # Process each quantization config, resuming if needed
    print(f"[DEBUG] quantize_model: model_id={company_name}/{base_name}, quant_names={quant_names}, start_idx={start_idx}")
    for idx, (suffix, quant_type, tensor_type, embed_type, use_imatrix, use_pure) in enumerate(filtered_configs):
        if idx < start_idx:
            print(f"Skipping quant {suffix} (already completed or before resume point)")
            continue
        try:
            output_file = f"{base_name}-{suffix}.gguf"
            output_path = os.path.join(output_dir, output_file)    
            print(f"\n🏗 Processing {output_file}...")
            # Determine precision override for process_quantization
            precision_override = None
            if "bf16" in suffix.lower():
                precision_override = "BF16"
            elif "f16" in suffix.lower():
                precision_override = "F16"

            success = quantize_with_fallback(
                input_model,
                output_path,
                quant_type,
                tensor_type=tensor_type,
                embed_type=embed_type,
                use_imatrix=imatrix_file if use_imatrix else None,
                use_pure=use_pure,
                allow_requantize=allow_requantize,
                is_moe=is_moe,
                precision_override=precision_override,
                quant_mode=quant_mode,
                native_source=native_source,
            )

            if not success:
                if mixed_mode:
                    raise RuntimeError(f"Quantization failed for {suffix}")
                print(f"[DEBUG] Quantization failed for {suffix}")
                failed_quants.append(suffix)
                continue

            print(f"Successfully created {output_file} in {output_dir}")
            succeeded_quants.append(suffix)

            # Check if this is an IQ1/IQ2 file
            if not has_iq1_iq2_files and any(quant_type.startswith(prefix) for prefix in ['IQ1', 'IQ2']):
                has_iq1_iq2_files = True

            # Create repo on first successful quantization
            if not no_upload and not repo_created:
                if create_repo_if_not_exists(
                    repo_id, api_token, private=(resolve_visibility(private, publish) == "private")
                ):
                    repo_created = True
                else:
                    if mixed_mode:
                        raise RuntimeError(f"Failed to create {repo_id}")
                    print("Failed to create repository. Aborting further uploads.")
                    break

            # Handle file upload with standardized large file support
            if no_upload:
                print(f"Skipping upload of {output_file} (--no-upload); keeping local file.")
            elif repo_created:
                # Pass the suffix (name) as the folder name
                if upload_large_file(output_path, repo_id, suffix):
                    print(f"Uploaded {output_file} successfully.")
                    try:
                        os.remove(output_path)
                        print(f"Deleted {output_file} to free space.")
                    except Exception as e:
                        print(f"Warning: Could not delete {output_file}: {e}")
                else:
                    if mixed_mode:
                        raise RuntimeError(f"Failed to upload {output_file}. The local file was kept.")
                    print(f"Failed to upload {output_file}. Keeping local file.")
                    failed_uploads.append(output_file)

            # Update quant progress in Redis after each successful quant
            catalog.set_quant_progress(f"{company_name}/{base_name}", quant_names[idx])
            print(f"[DEBUG] Set quant progress: model_id={company_name}/{base_name}, quant={quant_names[idx]}")

            # Update quantizations field in the model catalog
            model_id = f"{company_name}/{base_name}"
            model_entry = catalog.get_model(model_id)
            if model_entry:
                quantizations = model_entry.get("quantizations", [])
                if suffix not in quantizations:
                    quantizations.append(suffix)
                    catalog.update_model_field(model_id, "quantizations", quantizations)
        except Exception as e:
            print(f"❌ Exception during quantization for {suffix}: {e}")
            traceback.print_exc()
            failed_quants.append(suffix)
            # Log error to model catalog (in-memory and Redis)
            model_id = f"{company_name}/{base_name}"
            model_entry = catalog.get_model(model_id)
            if model_entry:
                error_log = model_entry.get("error_log", [])
                error_log.append(f"Quantization {suffix} failed: {str(e)}")
                # Update in-memory for this run (not strictly needed, but for clarity)
                model_entry["error_log"] = error_log
                # Persist to Redis
                catalog.update_model_field(model_id, "error_log", error_log)
            if mixed_mode:
                raise
            continue

    # Upload imatrix file only when a real repository exists.
    imatrix_uploaded = True
    if no_upload:
        print("Skipping imatrix/README upload and repo visibility update (--no-upload).")
    elif not repo_created:
        print("Skipping imatrix upload: no repository was created.")
    elif os.path.exists(imatrix_file):
        # Use "imatrix" as the folder name
        if upload_large_file(imatrix_file, repo_id, "imatrix"):
            print(f"Uploaded {os.path.basename(imatrix_file)} successfully.")
            try:
                os.remove(imatrix_file)
                print(f"Deleted {os.path.basename(imatrix_file)} to free space.")
            except Exception as e:
                print(f"Warning: Could not delete {imatrix_file}: {e}")
        else:
            imatrix_uploaded = False
            print(f"Failed to upload {os.path.basename(imatrix_file)}. Keeping local file.")

    # Update README after all files are processed, but only for a repo that
    # actually exists. Otherwise the upload would 404 and publish a README that
    # claims files the repo does not contain.
    readme_uploaded = True
    if no_upload or not repo_created:
        if not no_upload:
            print("Skipping README upload: no repository was created.")
    else:
        try:
            print("\n📝 Updating README.md...")
            ensure_source_readme(output_dir, f"{company_name}/{base_name}")
            update_readme(input_dir, base_name, add_iquant_txt=has_iq1_iq2_files)
            readme_path = os.path.join(output_dir, "README.md")
            readme_uploaded = bool(upload_large_file(readme_path, repo_id, "readme"))
            if not readme_uploaded:
                print("⚠ Failed to upload README.md.")
            # If everything succeeded, publish the repo unless it is
            # intentionally kept private for review.
            elif resolve_visibility(private, publish) == "private":
                print(f"Keeping repository {repo_id} private; pass --publish to make it public.")
            else:
                try:
                    print(f"Setting repository {repo_id} to public...")
                    set_repo_visibility(repo_id, private=False, api_token=api_token)
                    print(f"Repository {repo_id} is now public.")
                except Exception as e:
                    print(f"⚠ Failed to set repository public: {e}")
        except Exception as e:
            readme_uploaded = False
            print(f"⚠ Failed to update README: {e}")

    # A run only counts as successful if it produced at least one quant and no
    # quant (or required upload) failed. Partial results must be retried, not
    # published and deleted.
    problems = []
    if not succeeded_quants:
        problems.append("no quantization succeeded")
    if failed_quants:
        problems.append(f"failed quant(s): {', '.join(failed_quants)}")
    if failed_uploads:
        problems.append(f"failed upload(s): {', '.join(failed_uploads)}")
    if not no_upload:
        if not repo_created:
            problems.append("no repository was created")
        if not imatrix_uploaded:
            problems.append("imatrix upload failed")
        if not readme_uploaded:
            problems.append("README upload failed")

    if problems:
        print(f"\n❌ Quantization run incomplete: {'; '.join(problems)}")
        return False

    print(f"\n✅ Quantization complete: {', '.join(succeeded_quants)}")
    return True

def main():
    global threads
    parser = argparse.ArgumentParser(description="Automate GGUF model quantization")
    parser.add_argument("model_id", help="Full Hugging Face model ID (e.g., 'company/model')")
    parser.add_argument("--allow-requantize", action="store_true", help="Allow requantization of already quantized models")
    parser.add_argument("--is_moe", action="store_true", help="The model is a MOE model")
    parser.add_argument("--quant-mode", choices=tuple(QUANT_MODES), default="normal",
                        help="Set the tensor precision policy (mixed-v2 = Unsloth-UD approximation)")
    parser.add_argument("--native-source", action="store_true", help="Use the local native-source GGUF for a mixed-precision mode")
    parser.add_argument("--resume_quant", type=str, default=None, help="Resume after this completed quant (mixed markers start with <quant-mode>: or <quant-mode>:native:)")
    parser.add_argument("--force-new-imatrix", action="store_true", help="Generate a new imatrix locally instead of using a cached or downloaded one")
    parser.add_argument("--threads", type=int, default=None, help="Number of threads to use (default: half of CPU cores)")
    parser.add_argument("--no-upload", action="store_true", help="Keep everything local: do not create a repo or upload any files")
    parser.add_argument("--private", action="store_true", help="Keep the repo private (default; conflicts with --publish)")
    parser.add_argument("--publish", action="store_true", help="Make the repo public after a fully successful run (opt-in)")
    parser.add_argument("--quants", default=None, help="Comma-separated quant names to produce (e.g. iq2_xs,iq2_m)")

    args = parser.parse_args()

    if args.threads is not None:
        threads = args.threads
    else:
        threads = multiprocessing.cpu_count()


    if "/" not in args.model_id:
        print("Error: Model ID must be in the format 'company_name/model_name'.")
        exit(1)

    # Fail before any work if the visibility request is contradictory.
    try:
        resolve_visibility(args.private, args.publish)
    except ValueError as exc:
        print(f"Error: {exc}")
        raise SystemExit(2)

    company_name, model_name = args.model_id.split("/", 1)
    model_dir = os.path.join(base_dir, model_name)
    allow_requantize = args.allow_requantize
    source_suffix = "native-source" if args.native_source else "bf16"
    succeeded = quantize_model(
        os.path.join(model_dir, f"{model_name}-{source_suffix}.gguf"),
        company_name,
        model_name,
        allow_requantize,
        args.is_moe,
        args.resume_quant,
        args.force_new_imatrix,
        quant_mode=args.quant_mode,
        native_source=args.native_source,
        no_upload=args.no_upload,
        private=args.private,
        publish=args.publish,
        quants=args.quants.split(",") if args.quants else None,
    )
    if not succeeded:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
