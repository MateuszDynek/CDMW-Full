"""Lossless codec for the verified player PAPROJ layout in Crimson Desert 2.06."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from struct import Struct, iter_unpack

_U8 = Struct("<B")
_U16 = Struct("<H")
_U32 = Struct("<I")
_RECORD_HEADER = Struct("<BI")
_RECORD_PAYLOAD_SIZES = {0: 3658, 4: 1141, 5: 3658, 7: 1000, 10: 59}
_FRAME_ARRAY_COUNT = 8
_FRAME_REFERENCE_SIZE = 20
_FRAME_OFFSET_IN_REFERENCE = 8
_FRAME_EVENT_HEADER_SIZE = 12
_EFFECT_SLOTS = (1169, 1371, 1573, 1775, 1977)
_WRITABLE_EFFECT_SLOTS = (0, 1, 2)
NO_EFFECT = 0xFFFF
WOUND_SOURCE_KEY = 0x200A817A
REFERENCE_SHA256 = "14bdf6fddffd650b8df3d06f4c3460f948695bf840886957680dd3de080c6a51"

# Independent byte checks pinned to REFERENCE_SHA256. See the phase 4O.4 report.
_NATIVE_ROWS_END = 623007
_NATIVE_WOUND_START = 474120
_NATIVE_WOUND_END = 478108
_NATIVE_WOUND_EFFECT_OFFSET = 1174
_NATIVE_EFFECT_NAMES = 624253
_NATIVE_FRAME_DATA = 633288


class ProjectileInfoError(ValueError):
    """Invalid PAPROJ data or an unsupported layout or edit."""


class ProjectileAppendBlocked(ProjectileInfoError):
    """The input is outside the independently verified append layout."""


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    def take(self, size: int, label: str) -> bytes:
        end = self.position + size
        if end > len(self.data):
            raise ProjectileInfoError(f"Truncated {label} at 0x{self.position:X}")
        result = self.data[self.position:end]
        self.position = end
        return result

    def scalar(self, layout: Struct, label: str) -> int:
        return layout.unpack(self.take(layout.size, label))[0]

    def zero_block(self, size: int) -> bytes:
        raw = self.take(size, "section boundary")
        if any(raw):
            raise ProjectileInfoError(f"Unsupported section boundary at 0x{self.position - size:X}")
        return raw

    def names(self) -> tuple[str, ...]:
        names = []
        for _ in range(self.scalar(_U16, "name count")):
            raw = self.take(self.scalar(_U8, "name length"), "name")
            if not raw.endswith(b"\0") or b"\0" in raw[:-1] or not raw.isascii():
                raise ProjectileInfoError(f"Unsupported name encoding at 0x{self.position - len(raw):X}")
            names.append(raw[:-1].decode("ascii"))
        return tuple(names)


def _encode_names(names: tuple[str, ...]) -> bytes:
    entries = []
    for name in names:
        raw = name.encode("ascii") + b"\0"
        entries.append(_U8.pack(len(raw)) + raw)
    return _U16.pack(len(names)) + b"".join(entries)


@dataclass(frozen=True, slots=True)
class ProjectileRecord:
    offset: int
    kind: int
    payload: bytes
    frames: tuple[bytes, ...]
    opaque_tail: bytes
    extra_entries: bytes | None

    @property
    def key(self) -> int:
        return _U32.unpack_from(self.payload)[0]

    @property
    def effect_indices(self) -> tuple[int, ...]:
        if self.kind not in (0, 5):
            return ()
        return tuple(_U16.unpack_from(self.payload, offset)[0] for offset in _EFFECT_SLOTS)

    @property
    def frame_offsets(self) -> tuple[int, ...]:
        return tuple(
            _U32.unpack_from(array, at + _FRAME_OFFSET_IN_REFERENCE)[0] * 4
            for array in self.frames
            for at in range(0, len(array), _FRAME_REFERENCE_SIZE)
        )

    def to_bytes(self) -> bytes:
        frames = b"".join(_U8.pack(len(array) // _FRAME_REFERENCE_SIZE) + array for array in self.frames)
        extra = b""
        if self.extra_entries is not None:
            extra = _U32.pack(len(self.extra_entries) // 12) + self.extra_entries
        return _RECORD_HEADER.pack(self.kind, len(self.payload)) + self.payload + frames + self.opaque_tail + extra


def _read_record(reader: _Reader) -> ProjectileRecord:
    start = reader.position
    kind, size = _RECORD_HEADER.unpack(reader.take(_RECORD_HEADER.size, "record header"))
    if _RECORD_PAYLOAD_SIZES.get(kind) != size:
        raise ProjectileInfoError(f"Unsupported record layout ({kind}, {size}) at 0x{start:X}")
    payload = reader.take(size, "fixed record payload")
    frames = tuple(
        reader.take(reader.scalar(_U8, "frame reference count") * _FRAME_REFERENCE_SIZE, "frame references")
        for _ in range(_FRAME_ARRAY_COUNT)
    )
    opaque_tail = reader.take(73 if kind == 10 else 77, "record tail")
    extra = None
    if kind == 10:
        extra = reader.take(reader.scalar(_U32, "extra record count") * 12, "extra records")
    return ProjectileRecord(start, kind, payload, frames, opaque_tail, extra)


@dataclass(frozen=True, slots=True)
class ProjectileInfo:
    records: tuple[ProjectileRecord, ...]
    sound_names: tuple[str, ...]
    effect_names: tuple[str, ...]
    frame_data: bytes
    condition_data: bytes
    condition_indices: tuple[int, ...]
    _before_names: bytes
    _after_names: bytes

    @classmethod
    def from_bytes(cls, data: bytes) -> ProjectileInfo:
        reader = _Reader(data)
        # The leading word is zero in this layout. Its version semantics are unverified.
        leading_word = reader.scalar(_U32, "leading word")
        if leading_word != 0:
            raise ProjectileInfoError(f"Unsupported leading word: 0x{leading_word:X}")
        count = reader.scalar(_U32, "projectile count")
        records = tuple(_read_record(reader) for _ in range(count))
        if len({record.key for record in records}) != count:
            raise ProjectileInfoError("Duplicate projectile key")
        before_names = reader.zero_block(6)
        sound_names = reader.names()
        effect_names = reader.names()
        after_names = reader.zero_block(10)
        frame_data = reader.take(reader.scalar(_U32, "frame data size"), "frame data")
        condition_data = reader.take(reader.scalar(_U32, "condition data size"), "condition data")
        indices_raw = reader.take(reader.scalar(_U32, "condition index count") * _U16.size, "condition indices")
        indices = tuple(index for index, in iter_unpack("<H", indices_raw))
        if reader.position != len(data):
            raise ProjectileInfoError(f"Unexpected trailing data at 0x{reader.position:X}")
        if len(frame_data) % _U32.size or len(condition_data) % _U32.size:
            raise ProjectileInfoError("Unaligned frame or condition data size")
        if any((index + 1) * _U32.size > len(condition_data) for index in indices):
            raise ProjectileInfoError("Condition index outside condition data")
        for record in records:
            if any(offset + _FRAME_EVENT_HEADER_SIZE > len(frame_data) for offset in record.frame_offsets):
                raise ProjectileInfoError(f"Frame offset outside frame data in 0x{record.key:08X}")
            if any(index != NO_EFFECT and index >= len(effect_names) for index in record.effect_indices):
                raise ProjectileInfoError(f"Effect index outside name table in 0x{record.key:08X}")
        return cls(records, sound_names, effect_names, frame_data, condition_data, indices, before_names, after_names)

    def to_bytes(self) -> bytes:
        return b"".join((
            _U32.pack(0), _U32.pack(len(self.records)),
            *(record.to_bytes() for record in self.records),
            self._before_names, _encode_names(self.sound_names), _encode_names(self.effect_names), self._after_names,
            _U32.pack(len(self.frame_data)), self.frame_data,
            _U32.pack(len(self.condition_data)), self.condition_data,
            _U32.pack(len(self.condition_indices)),
            b"".join(_U16.pack(index) for index in self.condition_indices),
        ))

    def record(self, key: int) -> ProjectileRecord:
        for record in self.records:
            if record.key == key:
                return record
        raise ProjectileInfoError(f"Unknown projectile key: 0x{key:08X}")

    def check_key_available(self, key: int) -> None:
        """Check the player table only. Availability does not register a key in the game."""
        if not 0 <= key <= 0xFFFFFFFF:
            raise ProjectileInfoError("Projectile key must be a u32")
        if any(record.key == key for record in self.records):
            raise ProjectileInfoError(f"Projectile key collision: 0x{key:08X}")

    def effect_name(self, index: int) -> str | None:
        if index == NO_EFFECT:
            return None
        if not 0 <= index < len(self.effect_names):
            raise ProjectileInfoError(f"Effect index outside name table: {index}")
        return self.effect_names[index]

    def with_record_effect(self, record: ProjectileRecord, slot: int, index: int) -> ProjectileRecord:
        """Return a detached record with one existing effect index replaced in-place."""
        if not record.effect_indices or slot not in _WRITABLE_EFFECT_SLOTS:
            raise ProjectileInfoError(f"Unsupported effect slot {slot} for kind {record.kind}")
        self.effect_name(index)
        payload = bytearray(record.payload)
        _U16.pack_into(payload, _EFFECT_SLOTS[slot], index)
        return replace(record, payload=bytes(payload))

    def with_effect(self, key: int, slot: int, index: int) -> ProjectileInfo:
        """Edit a single fixed-width reference, preserving table size and all other records."""
        record = self.record(key)
        updated = self.with_record_effect(record, slot, index)
        return replace(self, records=tuple(updated if row is record else row for row in self.records))


def _require_wound_reference(original: bytes) -> None:
    if sha256(original).hexdigest() != REFERENCE_SHA256:
        raise ProjectileAppendBlocked("Appending is verified offline only for the unmodified 2.06 player PAPROJ")


def clone_wound_offline(original: bytes, new_key: int) -> bytes:
    """Append one Wound record with slot 0 set to 106. The key is an offline test ID."""
    _require_wound_reference(original)
    table = ProjectileInfo.from_bytes(original)
    table.check_key_available(new_key)
    donor = table.with_record_effect(table.record(WOUND_SOURCE_KEY), 0, 106)
    new_offset = sum(len(record.to_bytes()) for record in table.records) + 8
    clone = replace(donor, offset=new_offset, payload=_U32.pack(new_key) + donor.payload[4:])
    result = replace(table, records=(*table.records, clone)).to_bytes()
    verify_wound_clone(original, result, new_key)
    return result


def verify_wound_clone(original: bytes, result: bytes, new_key: int, *,
                       marker_index: int | None = None) -> dict[str, int | bool]:
    """Check a byte splice independently of the record codec, then parse the result."""
    _require_wound_reference(original)
    if not 0 <= new_key <= 0xFFFFFFFF:
        raise ProjectileInfoError("Projectile key must be a u32")
    if marker_index is not None and not 0 <= marker_index < 202:
        raise ProjectileInfoError("Marker must be an existing effect index in the native name table")
    added_size = _NATIVE_WOUND_END - _NATIVE_WOUND_START
    clone_end = _NATIVE_ROWS_END + added_size
    if added_size % 4 or len(result) != len(original) + added_size:
        raise ProjectileInfoError("Invalid append length or dword alignment")
    if result[:4] != original[:4] or _U32.unpack_from(result, 4)[0] != 165:
        raise ProjectileInfoError("Expected 165 records and the original leading word")
    if result[8:_NATIVE_ROWS_END] != original[8:_NATIVE_ROWS_END]:
        raise ProjectileInfoError("Original record bytes changed")
    if result[clone_end:] != original[_NATIVE_ROWS_END:]:
        raise ProjectileInfoError("Post-record data changed")

    # Compare a direct native slice, without using serialization of the donor.
    raw_donor = original[_NATIVE_WOUND_START:_NATIVE_WOUND_END]
    raw_clone = result[_NATIVE_ROWS_END:clone_end]
    expected = bytearray(raw_donor)
    _U32.pack_into(expected, 5, new_key)
    trail_indices = (106, 104, 104) if marker_index is None else (marker_index,) * 3
    for offset, index in zip((_NATIVE_WOUND_EFFECT_OFFSET, 1376, 1578), trail_indices):
        _U16.pack_into(expected, offset, index)
    if raw_clone != expected:
        raise ProjectileInfoError("Clone differs outside its key and requested effect slots, or is at the wrong boundary")

    # Locate the existing dictionary by its first name, independent of the codec.
    first_effect = b"fx_object_projectile_a__arrow1.action.effect\0"
    dictionary = _U16.pack(202) + _U8.pack(len(first_effect)) + first_effect
    effect_table_at = _NATIVE_EFFECT_NAMES + added_size
    if result.find(dictionary) != effect_table_at or result.count(dictionary) != 1:
        raise ProjectileInfoError("Unexpected location or duplicate signature of the effect table")
    frame_data_at = _NATIVE_FRAME_DATA + added_size
    if _U32.unpack_from(result, frame_data_at - 4)[0] != 118092:
        raise ProjectileInfoError("Unexpected size of the relocated frame buffer")

    table = ProjectileInfo.from_bytes(result)
    clone = table.record(new_key)
    donor = table.record(WOUND_SOURCE_KEY)
    if clone.offset != _NATIVE_ROWS_END or len(table.records) != 165:
        raise ProjectileInfoError("Parsed clone boundary or key directory differs from the raw append")
    if clone.frame_offsets != donor.frame_offsets or clone.effect_indices != (*trail_indices, NO_EFFECT, 105):
        raise ProjectileInfoError("Clone frame references or effect indices changed unexpectedly")
    if table.effect_name(106) != "fx_trail_shot_b__trail5_end.action.effect":
        raise ProjectileInfoError("Unexpected name at the clone's effect index")
    return {
        "record_count": len(table.records),
        "unique_key_count": len({record.key for record in table.records}),
        "original_records_byte_identical": True,
        "post_record_data_byte_identical": True,
        "clone_start": clone.offset,
        "clone_end": clone_end,
        "offset_delta": added_size,
        "effect_table_offset": effect_table_at,
        "frame_data_offset": frame_data_at,
    }
