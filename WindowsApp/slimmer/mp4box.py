"""Generic ISO-BMFF (MP4) box parser, trailer detector, and serializer."""
from __future__ import annotations

import dataclasses
import struct
from pathlib import Path
from typing import BinaryIO

CONTAINER_TYPES: frozenset[bytes] = frozenset(
    {
        b"moov",
        b"trak",
        b"mdia",
        b"minf",
        b"stbl",
        b"edts",
        b"udta",
        b"dinf",
        b"mvex",
    }
)

VALID_TYPE_BYTES: frozenset[int] = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 _-\xa9"
)


def is_valid_box_type(box_type: bytes) -> bool:
    return len(box_type) == 4 and all(b in VALID_TYPE_BYTES for b in box_type)


def box_type_str(box_type: bytes) -> str:
    return box_type.decode("latin-1")


@dataclasses.dataclass
class Box:
    type: bytes
    offset: int = 0
    header_size: int = 8
    size: int = 0
    payload: bytes | None = None
    children: list[Box] | None = None
    uuid_usertype: bytes | None = None
    trailing_bytes: bytes = b""
    force_large_size: bool = False
    size_zero_eof: bool = False

    @property
    def type_str(self) -> str:
        return box_type_str(self.type)

    @property
    def payload_offset(self) -> int:
        return self.offset + self.header_size

    @property
    def payload_size(self) -> int:
        return self.size - self.header_size

    def find_first(self, box_type: bytes) -> Box | None:
        if not self.children:
            return None
        for c in self.children:
            if c.type == box_type:
                return c
        return None

    def find_all(self, box_type: bytes) -> list[Box]:
        if not self.children:
            return []
        return [c for c in self.children if c.type == box_type]

    def clone(self) -> Box:
        return Box(
            type=self.type,
            offset=self.offset,
            header_size=self.header_size,
            size=self.size,
            payload=bytes(self.payload) if self.payload is not None else None,
            children=[c.clone() for c in self.children] if self.children is not None else None,
            uuid_usertype=bytes(self.uuid_usertype) if self.uuid_usertype is not None else None,
            trailing_bytes=bytes(self.trailing_bytes),
            force_large_size=self.force_large_size,
            size_zero_eof=self.size_zero_eof,
        )


@dataclasses.dataclass
class ParsedMp4:
    file_size: int
    boxes: list[Box]
    trailer_offset: int
    trailer: bytes

    def find_top(self, box_type: bytes) -> Box | None:
        for b in self.boxes:
            if b.type == box_type:
                return b
        return None


def _read_box_header(
    buf_or_fp: bytes | BinaryIO,
    offset: int,
    limit: int,
) -> tuple[bytes, int, int, bytes | None, bool, bool] | None:
    """Return `(box_type, header_size, total_size, uuid_usertype, force_large, size_zero)` or None if invalid."""
    if offset + 8 > limit:
        return None

    if isinstance(buf_or_fp, (bytes, bytearray, memoryview)):
        hdr8 = bytes(buf_or_fp[offset : offset + 8])
    else:
        buf_or_fp.seek(offset)
        hdr8 = buf_or_fp.read(8)
        if len(hdr8) < 8:
            return None

    size32, box_type = struct.unpack(">I4s", hdr8)
    if not is_valid_box_type(box_type):
        return None

    header_size = 8
    force_large = False
    size_zero = False

    if size32 == 1:
        if offset + 16 > limit:
            return None
        if isinstance(buf_or_fp, (bytes, bytearray, memoryview)):
            raw64 = bytes(buf_or_fp[offset + 8 : offset + 16])
        else:
            raw64 = buf_or_fp.read(8)
            if len(raw64) < 8:
                return None
        (total_size,) = struct.unpack(">Q", raw64)
        header_size = 16
        force_large = True
    elif size32 == 0:
        total_size = limit - offset
        size_zero = True
    else:
        total_size = size32

    uuid_usertype: bytes | None = None
    if box_type == b"uuid":
        if offset + header_size + 16 > limit:
            return None
        if isinstance(buf_or_fp, (bytes, bytearray, memoryview)):
            uuid_usertype = bytes(buf_or_fp[offset + header_size : offset + header_size + 16])
        else:
            uuid_usertype = buf_or_fp.read(16)
            if len(uuid_usertype) < 16:
                return None
        header_size += 16

    if total_size < header_size or offset + total_size > limit:
        return None

    return box_type, header_size, total_size, uuid_usertype, force_large, size_zero


def parse_children_from_bytes(
    data: bytes,
    base_offset: int = 0,
    container_types: frozenset[bytes] = CONTAINER_TYPES,
) -> tuple[list[Box], bytes]:
    """Parse child boxes inside `data`, returning `(children, trailing_bytes)`."""
    children: list[Box] = []
    pos = 0
    limit = len(data)
    while pos < limit:
        hdr = _read_box_header(data, pos, limit)
        if hdr is None:
            break
        btype, hsize, bsize, uuid_ut, force_large, size_zero = hdr
        payload_start = pos + hsize
        payload_end = pos + bsize
        raw_payload = data[payload_start:payload_end]

        if btype in container_types:
            sub_children, sub_trailing = parse_children_from_bytes(
                raw_payload, base_offset=base_offset + payload_start, container_types=container_types
            )
            box = Box(
                type=btype,
                offset=base_offset + pos,
                header_size=hsize,
                size=bsize,
                payload=None,
                children=sub_children,
                uuid_usertype=uuid_ut,
                trailing_bytes=sub_trailing,
                force_large_size=force_large,
                size_zero_eof=size_zero,
            )
        else:
            box = Box(
                type=btype,
                offset=base_offset + pos,
                header_size=hsize,
                size=bsize,
                payload=raw_payload,
                children=None,
                uuid_usertype=uuid_ut,
                force_large_size=force_large,
                size_zero_eof=size_zero,
            )
        children.append(box)
        pos += bsize

    return children, data[pos:]


def parse_box_bytes(data: bytes, base_offset: int = 0) -> Box:
    """Parse a single box (such as `moov`) from `data`."""
    hdr = _read_box_header(data, 0, len(data))
    if hdr is None:
        raise ValueError("Invalid box header at offset 0")
    btype, hsize, bsize, uuid_ut, force_large, size_zero = hdr
    if bsize != len(data):
        raise ValueError(f"Box size {bsize} != buffer length {len(data)}")
    raw_payload = data[hsize:bsize]
    if btype in CONTAINER_TYPES:
        children, trailing = parse_children_from_bytes(raw_payload, base_offset=base_offset + hsize)
        return Box(
            type=btype,
            offset=base_offset,
            header_size=hsize,
            size=bsize,
            payload=None,
            children=children,
            uuid_usertype=uuid_ut,
            trailing_bytes=trailing,
            force_large_size=force_large,
            size_zero_eof=size_zero,
        )
    return Box(
        type=btype,
        offset=base_offset,
        header_size=hsize,
        size=bsize,
        payload=raw_payload,
        children=None,
        uuid_usertype=uuid_ut,
        force_large_size=force_large,
        size_zero_eof=size_zero,
    )


def parse_mp4_file(path: Path) -> ParsedMp4:
    """Parse top-level boxes of an MP4 file without loading `mdat` into memory, and detect any trailer."""
    file_size = path.stat().st_size
    boxes: list[Box] = []
    pos = 0

    with open(path, "rb") as fp:
        while pos < file_size:
            hdr = _read_box_header(fp, pos, file_size)
            if hdr is None:
                break
            btype, hsize, bsize, uuid_ut, force_large, size_zero = hdr
            payload_size = bsize - hsize

            if btype == b"mdat":
                boxes.append(
                    Box(
                        type=btype,
                        offset=pos,
                        header_size=hsize,
                        size=bsize,
                        payload=None,
                        children=None,
                        uuid_usertype=uuid_ut,
                        force_large_size=force_large,
                        size_zero_eof=size_zero,
                    )
                )
            elif btype in CONTAINER_TYPES:
                fp.seek(pos + hsize)
                raw_payload = fp.read(payload_size)
                children, trailing = parse_children_from_bytes(raw_payload, base_offset=pos + hsize)
                boxes.append(
                    Box(
                        type=btype,
                        offset=pos,
                        header_size=hsize,
                        size=bsize,
                        payload=None,
                        children=children,
                        uuid_usertype=uuid_ut,
                        trailing_bytes=trailing,
                        force_large_size=force_large,
                        size_zero_eof=size_zero,
                    )
                )
            else:
                fp.seek(pos + hsize)
                raw_payload = fp.read(payload_size)
                boxes.append(
                    Box(
                        type=btype,
                        offset=pos,
                        header_size=hsize,
                        size=bsize,
                        payload=raw_payload,
                        children=None,
                        uuid_usertype=uuid_ut,
                        force_large_size=force_large,
                        size_zero_eof=size_zero,
                    )
                )
            pos += bsize

        trailer_offset = pos
        if trailer_offset < file_size:
            fp.seek(trailer_offset)
            trailer = fp.read(file_size - trailer_offset)
        else:
            trailer = b""

    return ParsedMp4(
        file_size=file_size,
        boxes=boxes,
        trailer_offset=trailer_offset,
        trailer=trailer,
    )


def serialize(box: Box) -> bytes:
    """Serialize a Box (recomputing sizes recursively) into bytes."""
    if box.type == b"mdat" and box.payload is None and box.children is None:
        raise ValueError("Cannot serialize mdat box whose payload was not loaded into memory")

    if box.children is not None:
        body = b"".join(serialize(c) for c in box.children) + box.trailing_bytes
    else:
        body = box.payload or b""

    uuid_bytes = box.uuid_usertype if box.type == b"uuid" else b""
    if box.type == b"uuid" and (uuid_bytes is None or len(uuid_bytes) != 16):
        raise ValueError("uuid box requires 16-byte uuid_usertype")

    base_total = 8 + len(uuid_bytes) + len(body)
    use_large = box.force_large_size or (base_total > 0xFFFFFFFF)

    if use_large:
        total_size = 16 + len(uuid_bytes) + len(body)
        header = struct.pack(">I4sQ", 1, box.type, total_size) + uuid_bytes
    elif box.size_zero_eof:
        header = struct.pack(">I4s", 0, box.type) + uuid_bytes
    else:
        total_size = base_total
        header = struct.pack(">I4s", total_size, box.type) + uuid_bytes

    return header + body


def inspect_meta_child_types(meta_box: Box) -> list[str]:
    """Inspect child box types inside an opaque `meta` box (handling both FullBox +4 offset and bare)."""
    raw = meta_box.payload or b""
    if len(raw) < 8:
        return []
    for skip in (4, 0):
        children, trailing = parse_children_from_bytes(raw[skip:], container_types=frozenset())
        if children and not trailing:
            return [c.type_str for c in children]
    children4, _ = parse_children_from_bytes(raw[4:], container_types=frozenset())
    if children4:
        return [c.type_str for c in children4]
    children0, _ = parse_children_from_bytes(raw, container_types=frozenset())
    return [c.type_str for c in children0]
