#!/usr/bin/env python3
"""
upload-files.py

Upload every GGUF model file in a model working directory to the matching
quantization folder in the Hugging Face repo.

Uploads are the only destructive-looking part of the old pipeline that is now
strictly success-gated:

- the model directory is never removed;
- a file is deleted locally only after its own upload reported success, and only
  with ``--delete-uploaded``;
- the Hugging Face cache is untouched unless ``--clean-repo-cache`` is given,
  and then only this repository's cache entry is removed.

Usage:
    python upload-files.py <model_name> [--skip-file NAME ...]
                           [--delete-uploaded] [--clean-repo-cache]

Exits 0 only when every file uploaded successfully, 1 otherwise.
"""

from make_files import (
    upload_large_file,
    QUANT_CONFIGS,
    base_dir,
    api_token
)
from huggingface_hub import login
from dotenv import load_dotenv
import argparse
import os
import shutil
import sys

# Load environment and authenticate
load_dotenv()
try:
    login(token=api_token)
    print("Authentication successful.")
except Exception as e:
    print(f"Authentication failed: {e}")
    sys.exit(1)


def get_quant_name(filename):
    """Return the repo folder for a file, or None when no rule matches."""

    for config in QUANT_CONFIGS:
        if f"-{config[0]}.gguf" in filename:
            return config[0]
    if 'imatrix' in filename.lower():
        return "imatrix"
    if "bf16.gguf" in filename.lower():
        return "bf16"
    return None


def main():
    parser = argparse.ArgumentParser(description="Upload GGUF files")
    parser.add_argument("model_name", help="Base model name (e.g. watt-tool-70b)")
    parser.add_argument("--skip-file", action="append", default=[], help="Skip a working file by exact basename")
    parser.add_argument("--delete-uploaded", action="store_true", help="Delete each file locally after it uploads successfully")
    parser.add_argument("--clean-repo-cache", action="store_true", help="Remove this repository's Hugging Face cache if every upload succeeds")
    args = parser.parse_args()

    with open(os.path.join(os.path.dirname(__file__), "username"), "r") as f:
        HF_USERNAME = f.read().strip()
    model_base = args.model_name
    repo_id = f"{HF_USERNAME}/{model_base}-GGUF"
    upload_dir = os.path.join(base_dir, model_base)
    hf_cache_dir = os.path.expanduser("~/.cache/huggingface/hub/")

    if not os.path.exists(upload_dir):
        print(f"Error: Directory not found - {upload_dir}")
        return 1

    failures = []
    uploaded = []
    for filename in sorted(os.listdir(upload_dir)):
        if filename in args.skip_file:
            print(f"⏭ Skipping {filename} (--skip-file)")
            continue
        filepath = os.path.join(upload_dir, filename)
        if not os.path.isfile(filepath):
            continue

        quant_name = get_quant_name(filename)
        print(f"\n⬆ Uploading {filename}...")
        try:
            ok = bool(upload_large_file(filepath, repo_id, quant_name))
        except Exception as e:
            print(f"❌ Error uploading {filename}: {e}")
            ok = False

        if not ok:
            failures.append(filename)
            print(f"❌ Upload failed for {filename}; keeping the local file.")
            continue

        uploaded.append(filename)
        if args.delete_uploaded:
            try:
                os.remove(filepath)
                print(f"🗑 Deleted {filename} after a successful upload.")
            except Exception as e:
                print(f"⚠ Could not delete {filepath}: {e}")

    if args.clean_repo_cache and not failures:
        cache_path = os.path.join(hf_cache_dir, f"models--{repo_id.replace('/', '--')}")
        if os.path.isdir(cache_path):
            try:
                shutil.rmtree(cache_path)
                print(f"🧹 Removed HF cache for {repo_id}")
            except Exception as e:
                print(f"⚠ Cache cleanup failed for {repo_id}: {e}")

    print(f"\nUploaded {len(uploaded)} file(s); {len(failures)} failed.")
    if failures:
        print("Failed files kept locally: " + ", ".join(failures))
        return 1
    print("🎉 Upload completed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
