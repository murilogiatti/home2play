"""Bounded, read-only extraction of a Windows executable's ProductName and ProductVersion."""

from __future__ import annotations

import struct
from pathlib import Path

_MAX_RESOURCE = 128 * 1024


def _strings(resource: bytes) -> list[tuple[str, str]]:
    def block(pos: int, limit: int) -> tuple[str, str, int, int]:
        length, chars, kind = struct.unpack_from("<HHH", resource, pos)
        end = pos + length
        if length < 8 or end > limit:
            raise ValueError("invalid version resource block")
        k = pos + 6
        while k + 2 <= end and resource[k:k + 2] != b"\0\0":
            k += 2
        if k + 2 > end:
            raise ValueError("unterminated version resource name")
        key = resource[pos + 6:k].decode("utf-16-le")
        value_start = (k + 5) & ~3
        value_end = value_start + chars * (2 if kind == 1 else 1)
        if chars and value_end > end:
            raise ValueError("invalid version resource value")
        value = resource[value_start:value_end].decode("utf-16-le").rstrip("\0") if chars and kind == 1 else ""
        return key, value, (value_end + 3) & ~3, end

    def children(pos: int, limit: int) -> list[tuple[str, str, int, int]]:
        result = []
        while pos + 6 <= limit and resource[pos:pos + 2] != b"\0\0":
            child = block(pos, limit)
            result.append(child)
            pos = (child[3] + 3) & ~3
            if len(result) >= 128:
                break
        return result

    root, _value, inner, stop = block(0, len(resource))
    result = []
    if root == "VS_VERSION_INFO":
        for section, _value, tables, end in children(inner, stop):
            if section != "StringFileInfo":
                continue
            for _language, _value, values, table_end in children(tables, end):
                tags = {key: val for key, val, _, _ in children(values, table_end)}
                if tags.get("ProductName") and tags.get("ProductVersion"):
                    result.append((tags["ProductName"], tags["ProductVersion"]))
    return result


def pe_product_versions(path: Path) -> list[tuple[str, str]]:
    """Read only PE headers and the version resource; never search arbitrary binary text."""
    try:
        if path.suffix.lower() != ".exe" or path.is_symlink() or not path.is_file():
            return []
        with path.open("rb") as f:
            def read(offset: int, length: int) -> bytes:
                if offset < 0 or not 0 <= length <= _MAX_RESOURCE:
                    raise ValueError("invalid PE read")
                f.seek(offset)
                data = f.read(length)
                if len(data) != length:
                    raise ValueError("truncated PE")
                return data

            dos = read(0, 64)
            if dos[:2] != b"MZ":
                return []
            pe = struct.unpack_from("<I", dos, 60)[0]
            coff = read(pe, 24)
            section_count = struct.unpack_from("<H", coff, 6)[0]
            opt_size = struct.unpack_from("<H", coff, 20)[0]
            if coff[:4] != b"PE\0\0" or not 1 <= section_count <= 96 or opt_size > 4096:
                return []
            opt = read(pe + 24, opt_size)
            magic = struct.unpack_from("<H", opt)[0]
            dirs = {0x10B: 96, 0x20B: 112}.get(magic)
            if dirs is None or len(opt) < dirs + 24 or struct.unpack_from("<I", opt, dirs - 4)[0] < 3:
                return []
            res_rva, res_size = struct.unpack_from("<II", opt, dirs + 16)
            if res_rva <= 0 or res_size < 16:
                return []
            table = read(pe + 24 + opt_size, 40 * section_count)
            sections = [struct.unpack_from("<III", table, i * 40 + 12) for i in range(section_count)]

            def rva_read(rva: int, size: int) -> bytes:
                for start, raw_size, raw_offset in sections:
                    delta = rva - start
                    if raw_offset and 0 <= delta < raw_size and 0 <= size <= raw_size - delta:
                        return read(raw_offset + delta, size)
                raise ValueError("unmapped PE resource")

            def relative(offset: int, size: int) -> bytes:
                if offset + size > res_size:
                    raise ValueError("resource outside PE directory")
                return rva_read(res_rva + offset, size)

            def entries(offset: int) -> list[tuple[int, int]]:
                named, ids = struct.unpack_from("<HH", relative(offset, 16), 12)
                count = named + ids
                if count > 256:
                    raise ValueError("too many PE resource entries")
                return list(struct.iter_unpack("<II", relative(offset + 16, count * 8)))

            flag = 1 << 31
            resources = []
            leaves = 0
            for resource_type, directory in entries(0):
                if resource_type != 16 or not directory & flag:
                    continue
                for _resource_name, language_dir in entries(directory & ~flag)[:16]:
                    if not language_dir & flag:
                        continue
                    for _language, entry in entries(language_dir & ~flag)[:16]:
                        if entry & flag:
                            continue
                        leaves += 1
                        if leaves > 16:
                            return []  # Excessive or ambiguous resource tree: do not guess.
                        address, size = struct.unpack_from("<II", relative(entry, 16))
                        if 8 <= size <= _MAX_RESOURCE:
                            resources.extend(_strings(rva_read(address, size)))
                        if len(resources) >= 32:
                            return resources
            return resources
    except (OSError, ValueError, struct.error):
        return []
