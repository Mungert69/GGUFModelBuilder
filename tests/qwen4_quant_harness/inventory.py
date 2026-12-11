"""Build compact tensor inventories from local or remote GGUF headers.

The comparison harness ships cached inventories in ``data/``. These helpers
exist so the cache can be rebuilt without downloading tensor data.
"""
import json
import urllib.request
from pathlib import Path

from gguf_header import parse_header, inventory_from_header

HEADER_PROBE = 16 * 1024 * 1024


def fetch_range(url, start, end):
    request = urllib.request.Request(url, headers={'Range': f'bytes={start}-{end}'})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def header_from_url(url, probe=HEADER_PROBE):
    """Read and parse the header from the start of a GGUF URL.

    Retries with a larger prefix when the first probe is too small for the
    tensor-info table.
    """
    while True:
        buf = fetch_range(url, 0, probe - 1)
        try:
            return parse_header(buf)
        except Exception:
            if probe >= 512 * 1024 * 1024:
                raise
            probe *= 2


def inventory_from_urls(urls):
    """Merge the tensor tables of all shards of a split GGUF."""
    tensors = []
    for url in urls:
        header = header_from_url(url)
        tensors.extend(inventory_from_header(header)['tensors'])
    return {'n_tensors': len(tensors), 'tensors': tensors}


def write_inventory(inventory, path):
    Path(path).write_text(json.dumps(inventory, separators=(',', ':')))


def load_inventory(path):
    return json.loads(Path(path).read_text())


def variant_urls(repo, variant, n_shards=2, prefix='Qwen4-35B-A3B'):
    base = f'https://huggingface.co/{repo}/resolve/main/UD-{variant}'
    return [f'{base}/{prefix}-UD-{variant}-{i:05d}-of-{n_shards:05d}.gguf'
            for i in range(1, n_shards + 1)]


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Inventory one GGUF shard set')
    parser.add_argument('output', help='output JSON path')
    parser.add_argument('urls', nargs='+', help='GGUF shard URLs (first shard first)')
    args = parser.parse_args()
    write_inventory(inventory_from_urls(args.urls), args.output)
    print(f'wrote {args.output}')
