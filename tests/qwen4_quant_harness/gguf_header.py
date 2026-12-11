"""Minimal GGUF header reader used by the Qwen4 quant comparison harness.

Only the header (metadata + tensor infos) is parsed, so callers can read a
prefix of a remote shard instead of downloading multi-GB files.
"""
import struct

U8, I8, U16, I16, U32, I32, F32, BOOL, STR, ARRAY, U64, I64, F64 = range(13)
SCALAR_SIZE = {U8: 1, I8: 1, U16: 2, I16: 2, U32: 4, I32: 4, F32: 4,
               BOOL: 1, U64: 8, I64: 8, F64: 8}
SCALAR_FMT = {U8: '<B', I8: '<b', U16: '<H', I16: '<h', U32: '<I', I32: '<i',
              F32: '<f', BOOL: '<?', U64: '<Q', I64: '<q', F64: '<d'}


def _read_scalar(buf, off, typ):
    return struct.unpack_from(SCALAR_FMT[typ], buf, off)[0], off + SCALAR_SIZE[typ]


def _read_string(buf, off):
    n, off = struct.unpack_from('<Q', buf, off)[0], off + 8
    return buf[off:off + n].decode('utf-8', errors='replace'), off + n


def _read_value(buf, off, typ):
    if typ == STR:
        return _read_string(buf, off)
    if typ == ARRAY:
        atype, off = struct.unpack_from('<I', buf, off)[0], off + 4
        n, off = struct.unpack_from('<Q', buf, off)[0], off + 8
        vals = []
        for _ in range(n):
            v, off = _read_value(buf, off, atype)
            vals.append(v)
        return vals, off
    return _read_scalar(buf, off, typ)


def parse_header(buf):
    """Parse a GGUF byte buffer that contains the complete header."""
    if buf[:4] != b'GGUF':
        raise ValueError('not a GGUF file')
    off = 4
    version, off = struct.unpack_from('<I', buf, off)[0], off + 4
    n_tensors, n_kv = struct.unpack_from('<QQ', buf, off)
    off += 16
    kv, kv_order = {}, []
    for _ in range(n_kv):
        key, off = _read_string(buf, off)
        typ, off = struct.unpack_from('<I', buf, off)[0], off + 4
        val, off = _read_value(buf, off, typ)
        kv[key] = (typ, val)
        kv_order.append(key)
    tensors = []
    for _ in range(n_tensors):
        name, off = _read_string(buf, off)
        nd, off = struct.unpack_from('<I', buf, off)[0], off + 4
        dims = struct.unpack_from('<' + 'Q' * nd, buf, off)
        off += 8 * nd
        typ, off = struct.unpack_from('<I', buf, off)[0], off + 4
        data_off, off = struct.unpack_from('<Q', buf, off)[0], off + 8
        tensors.append({'name': name, 'dims': list(dims), 'type': typ,
                        'data_offset': data_off})
    return {'version': version, 'n_tensors': n_tensors, 'n_kv': n_kv,
            'kv': kv, 'kv_order': kv_order, 'tensors': tensors, 'header_end': off}


def inventory_from_header(header):
    """Compact {name: {type, dims}} inventory from a parsed header."""
    return {
        'n_tensors': header['n_tensors'],
        'tensors': [
            {'name': t['name'], 'type': t['type'], 'dims': t['dims']}
            for t in header['tensors']
        ],
    }
