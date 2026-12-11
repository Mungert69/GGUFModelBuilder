"""
download_convert.py

This script downloads a model from the Hugging Face Hub, converts it to BF16 GGUF format using llama.cpp,
adds metadata, and performs cleanup. It is intended to be run as a standalone script.

Main Steps:
1. Loads Hugging Face API token from .env and authenticates.
2. Downloads all files from the specified Hugging Face repo.
3. Checks for an existing BF16 GGUF file; if not found, runs conversion.
4. Adds metadata to the resulting GGUF file.
5. Cleans up cache directories to save disk space.

Usage:
    python download_convert.py <repo_id>

Arguments:
    repo_id: Hugging Face repository ID (e.g., google/gemma-3-1b-it)

Environment:
    Requires HF_API_TOKEN in .env file.

Functions:
    (None - all logic is in the main script body.)

Exits with code 0 on success, 1 on failure.
"""

import os
import sys
import subprocess
import argparse
from huggingface_hub import hf_hub_download, list_repo_files, login, HfApi
from dotenv import load_dotenv
import shutil
from update_readme import update_readme  # Import the update_readme function
from add_metadata_gguf import add_metadata
from pathlib import Path

def resolve_model_snapshot_dir(downloaded_files, revision=None):
    """
    Return the shared Hugging Face snapshot directory for a set of downloaded files.

    This must return the repository snapshot root, not a nested directory such as
    `.eval_results`, even when the first downloaded file lives under a subdirectory.
    """
    if not downloaded_files:
        return None

    # A repo can gain a new commit between runs: unchanged files are reused from the
    # old snapshot while new ones land in a fresh snapshot directory. Taking the
    # common path then collapses to the `snapshots` parent, so anchor on the current
    # revision instead.
    if revision:
        for path in downloaded_files:
            parts = os.path.abspath(path).split(os.sep)
            if "snapshots" in parts:
                idx = len(parts) - 1 - parts[::-1].index("snapshots")
                candidate = os.sep.join(parts[:idx + 1] + [revision])
                if os.path.isdir(candidate):
                    return candidate

    common_path = os.path.commonpath(downloaded_files)
    if os.path.isfile(common_path):
        return os.path.dirname(common_path)
    return common_path

def main():
    # Load the .env file
    load_dotenv()

    # Read the API token from the .env file
    api_token = os.getenv("HF_API_TOKEN")
    base_dir = os.path.expanduser("~/code/models")
    run_dir = os.path.abspath("./")

    if not api_token:
        print("Error: Hugging Face API token not found in .env file.")
        return 1  # Explicitly indicate failure

    # Authenticate with the Hugging Face Hub
    try:
        login(token=api_token)
        print("Authentication successful.")
    except Exception as e:
        print(f"Authentication failed: {e}")
        return 1  # Explicitly indicate failure

    # Parse arguments
    parser = argparse.ArgumentParser(description="Download HF model and convert to GGUF format")
    parser.add_argument("repo_id", help="Hugging Face repository ID (e.g., google/gemma-3-1b-it)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--mxfp4", action="store_true", help="Convert to MXFP4 GGUF instead of BF16")
    source.add_argument("--native-source", action="store_true", help="Use llama.cpp auto conversion to preserve supported native formats")
    parser.add_argument("--no-cleanup", action="store_true", help="Do not clean up cache directory after conversion")
    args = parser.parse_args()

    repo_id = args.repo_id
    llama_dir = os.path.expanduser("~/code/models/llama.cpp")

    # Define the final output file path
    company_name, model_name = repo_id.split("/", 1)
    output_dir = os.path.join(base_dir, model_name)
    os.makedirs(output_dir, exist_ok=True)
    if args.native_source:
        output_file = os.path.join(output_dir, f"{model_name}-native-source.gguf")
        outtype = "auto"
    elif args.mxfp4:
        output_file = os.path.join(output_dir, f"{model_name}-mxfp4.gguf")
        outtype = "mxfp4"
    else:
        output_file = os.path.join(output_dir, f"{model_name}-bf16.gguf")
        outtype = "bf16"

    # Check if the final output file already exists.
    # We still continue, so missing mmproj variants can be generated.
    output_exists = os.path.exists(output_file)
    if output_exists:
        print(f"Output file already exists at {output_file}. Skipping main conversion, continuing with mmproj checks.")

    import time

    def retry(func, max_attempts=3, delay=2, *args, **kwargs):
        for attempt in range(max_attempts):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                print(f"Attempt {attempt+1} failed: {e}")
                if attempt < max_attempts - 1:
                    print(f"Retrying in {delay} seconds...")
                    time.sleep(delay)
                else:
                    raise

    # List all files in the repository
    try:
        files = retry(lambda: list_repo_files(repo_id=repo_id))
        print(f"Files found in repository '{repo_id}': {files}")
    except Exception as e:
        print(f"Failed to list files in repository '{repo_id}': {e}")
        return 1  # Explicitly indicate failure

    # Use the shared HF cache location and only download missing/incomplete files.
    try:
        api = HfApi()
        model_info = retry(lambda: api.model_info(repo_id=repo_id, files_metadata=True, token=api_token))
        expected_sizes = {
            s.rfilename: s.size for s in model_info.siblings
            if getattr(s, "rfilename", None)
        }
    except Exception as e:
        print(f"Failed to fetch repo metadata for size checks: {e}")
        return 1

    downloaded_files = []
    local_file_paths = {}
    reused_count = 0
    downloaded_count = 0
    for file_name in files:
        expected_size = expected_sizes.get(file_name)
        local_path = None

        # First check local cache only.
        try:
            local_path = hf_hub_download(
                repo_id=repo_id,
                filename=file_name,
                token=api_token,
                local_files_only=True,
            )
            if expected_size is not None and os.path.getsize(local_path) != expected_size:
                print(
                    f"Cached file incomplete (size mismatch), will re-download: {file_name} "
                    f"({os.path.getsize(local_path)} != {expected_size})"
                )
                local_path = None
            else:
                reused_count += 1
        except Exception:
            local_path = None

        # If missing/incomplete, fetch from hub (hf_hub_download reuses cache and resumes when possible).
        if local_path is None:
            print(f"Downloading missing/incomplete file: {file_name}")
            try:
                local_path = retry(lambda: hf_hub_download(repo_id=repo_id, filename=file_name, token=api_token))
                downloaded_count += 1
            except Exception as e:
                print(f"Failed to download {file_name}: {e}")
                return 1

        local_file_paths[file_name] = local_path
        downloaded_files.append(local_path)

    safetensors_files = [f for f in files if f.endswith(".safetensors")]
    safetensors_complete = 0
    for file_name in safetensors_files:
        path = local_file_paths.get(file_name)
        expected_size = expected_sizes.get(file_name)
        if path and os.path.exists(path):
            if expected_size is None or os.path.getsize(path) == expected_size:
                safetensors_complete += 1
    print(
        f"Safetensors status: {safetensors_complete}/{len(safetensors_files)} complete, "
        f"{len(safetensors_files) - safetensors_complete} missing/incomplete."
    )
    print(f"Download summary: reused {reused_count} file(s), downloaded {downloaded_count} file(s).")

    model_snapshot_dir = resolve_model_snapshot_dir(
        downloaded_files, revision=getattr(model_info, "sha", None)
    )
    if not model_snapshot_dir:
        print("Error: could not determine model snapshot directory.")
        return 1

    # Copy README.md to output dir if present in cache.
    readme_path = local_file_paths.get("README.md") or local_file_paths.get("readme.md")
    if readme_path and os.path.exists(readme_path):
        readme_output_path = os.path.join(output_dir, "README.md")
        with open(readme_output_path, "wb") as f_out:
            with open(readme_path, "rb") as f_in:
                f_out.write(f_in.read())
        print(f"README.md saved to {readme_output_path}")

    # Update the path to the convert_hf_to_gguf.py script
    convert_script_path = f"{llama_dir}/convert_hf_to_gguf.py"

    if not output_exists:
        print(f"No {outtype.upper()} output at {output_file}, converting...")
        convert_output = output_file + ".tmp" if args.native_source else output_file

        convert_command = [
            "python3", convert_script_path,
            model_snapshot_dir,
            "--outfile", convert_output,
            "--model-name", model_name,
            "--outtype", outtype
        ]

        print("\nRunning conversion:", " ".join(convert_command))
        result = subprocess.run(convert_command, capture_output=True, text=True)

        if result.returncode == 0:
            if args.native_source:
                os.replace(convert_output, output_file)
            print(f"Successfully created {outtype.upper()} GGUF: {output_file}")
        else:
            if args.native_source:
                Path(convert_output).unlink(missing_ok=True)
            print("Error during conversion:")
            print(result.stderr)
            return 1  # Explicitly indicate failure

    def convert_to_mmproj(convert_script_path, model_snapshot_dir, output_dir, model_name):
        """
        Attempt to convert to mmproj for each quant type.
        Failures are caught and reported, but do not stop the script.
        """
        mmproj_quant_types = ["f32", "f16", "bf16", "q8_0"]
        for quant_type in mmproj_quant_types:
            mmproj_output_file = os.path.join(output_dir, f"{model_name}-{quant_type}.mmproj")
            if os.path.exists(mmproj_output_file):
                print(f"mmproj already exists for {quant_type}: {mmproj_output_file} (skipping)")
                continue
            convert_command = [
                "python3", convert_script_path,
                model_snapshot_dir,
                "--outfile", mmproj_output_file,
                "--model-name", model_name,
                "--mmproj",
                "--outtype", quant_type
            ]
            print(f"\nAttempting mmproj conversion: {' '.join(convert_command)}")
            try:
                result = subprocess.run(convert_command, capture_output=True, text=True)
                if result.returncode == 0:
                    print(f"Successfully created mmproj file: {mmproj_output_file}")
                else:
                    print(f"mmproj conversion failed for {quant_type} (exit={result.returncode})")
                    if result.stdout:
                        print("stdout:")
                        print(result.stdout)
                    if result.stderr:
                        print("stderr:")
                        print(result.stderr)
            except Exception as e:
                print(f"Exception during mmproj conversion for {quant_type}: {e}")

    # Add metadata using the imported function
    metadata_failed = False
    if not args.native_source:
        try:
            print(f"\nAdding metadata to the {outtype.upper()} GGUF file...")
            add_metadata(output_file)
        except Exception as e:
            print(f"Failed to add metadata: {e}")
            metadata_failed = True

    # Try mmproj conversions (failures do not stop script)
    try:
        convert_to_mmproj(convert_script_path, model_snapshot_dir, output_dir, model_name)
    except Exception as e:
        print(f"Unexpected error during mmproj conversions: {e}")

    # Delete the cache directory to save disk space after conversion (unless --no-cleanup is set)
    if not args.no_cleanup:
        try:
            if model_snapshot_dir and os.path.exists(model_snapshot_dir):
                print(f"Cleaning up cache directory: {model_snapshot_dir}")
                shutil.rmtree(model_snapshot_dir)  # Delete the entire directory and its contents
                print(f"Cache directory {model_snapshot_dir} deleted successfully.")
        except Exception as e:
            print(f"Error while deleting the cache directory: {e}")
    else:
        print("Skipping cache directory cleanup due to --no-cleanup flag.")

    if metadata_failed:
        print("Script completed with errors during metadata addition.")
    else:
        print("Script completed successfully.")

    # Exit with success (always 0, unless you want to propagate metadata failure)
    return 0

if __name__ == "__main__":
    sys.exit(main())
