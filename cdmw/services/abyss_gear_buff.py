"""Experimental, byte-checked compact BuffInfo cloning for Abyss Gear."""

from dataclasses import dataclass

from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.buffinfo_table import encode_equipment_buff, parse_equipment_buff
from cdmw.core.compact_static import read_compact_layout
from cdmw.core.item_layout import replace_layout_fields
from cdmw.core.new_item_record import RecordError, text_bytes
from cdmw.core.structured_binary_editor import append_table_rows, parse_pabgh_table
from cdmw.domain.archives.mutation import ArchivePatchRequest
from cdmw.domain.new_item.allocation import allocate_item_key
from cdmw.models import ArchiveEntry


@dataclass(frozen=True)
class AbyssGearBuffClone:
    donor_key: int
    new_key: int
    string_key: str
    tables: tuple[tuple[ArchiveEntry, ArchiveEntry], ...]
    description: str | None = None
    resource_amount: int | None = None


def _change_mp_expense(layout, levels, amount):
    """Qualify the reviewed tag-114 MP expense before replacing its eight-byte value."""
    if type(amount) is not int or not -10000 <= amount <= -5000:
        raise ValueError("The resource experiment accepts integers from -10000 to -5000.")
    if [(entry.level, entry.kind) for entry in levels] != [(1, 17), (1, 114)]:
        raise RecordError("Expected the reviewed level-one BuffData variants.")
    members = [member for member in layout.members if member.owner == "UseResourceStat"]
    path = ("_buffDataList", 1, "_data", 0)
    expected = {"_statType": (1, 3), "_statusInfo": (4, 1000027), "_isRegen": (1, 0),
                "_varyStatAmount": (8, -5000), "_increaseStatusInfo": (4, 1000063),
                "_decreaseStatusInfo": (4, 1000046)}
    actual = {member.name: (member.span.size, int.from_bytes(
        layout.raw[member.span.start:member.span.end], "little", signed=member.name == "_varyStatAmount"))
              for member in members if member.path == path}
    if len(members) != len(expected) or actual != expected:
        raise RecordError("The BuffData does not match the reviewed MP expense.")
    span = next(member.span for member in members if member.name == "_varyStatAmount")
    encoded = amount.to_bytes(span.size, "little", signed=True)
    raw = layout.raw[:span.start] + encoded + layout.raw[span.end:]
    updated = read_compact_layout(raw, "buffinfo")
    if updated.fields != layout.fields or updated.members != layout.members:
        raise RecordError("The resource edit changed BuffInfo field boundaries.")
    return updated


def clone_compact_buff(source: bytes, new_key: int, string_key: str, description=None, *, resource_amount=None) -> bytes:
    layout = read_compact_layout(source, "buffinfo")
    original = parse_equipment_buff(source)
    if encode_equipment_buff(original) != source:
        raise RecordError("The BuffInfo donor does not round-trip.")
    if not 0 < new_key <= 0xFFFFFFFF or new_key == original.key:
        raise RecordError("The BuffInfo clone requires a different u32 key.")
    if not string_key.strip() or string_key.casefold() == original.name.casefold():
        raise RecordError("The BuffInfo clone requires a different StringKey.")
    clone = replace_layout_fields(layout, {"_key": new_key.to_bytes(4, "little"),
                                          "_stringKey": text_bytes(string_key)})
    if description is not None and resource_amount is not None:
        raise ValueError("Choose either a BuffData resource edit or a description edit.")
    if description is not None:
        matches = [member.span for member in clone.members if member.owner == "BuffData"
                   and member.name == "_description" and member.path == ("_buffDataList", 0, "_data")]
        if len(matches) != 1 or (original.levels[0].level, original.levels[0].kind) != (1, 17):
            raise RecordError("The reviewed level-one BuffData description is unavailable.")
        span = matches[0]
        text = text_bytes(description)
        expected = clone.raw[:span.start] + text + clone.raw[span.end:]
        qualified = read_compact_layout(expected, "buffinfo")
        updated = next((member.span for member in qualified.members
                        if member.owner == "BuffData" and member.name == "_description"
                        and member.path == ("_buffDataList", 0, "_data")), None)
        if updated is None or (updated.start, updated.end) != (span.start, span.start + len(text)):
            raise RecordError("BuffInfo description failed span validation.")
        clone = qualified
    if resource_amount is not None:
        clone = _change_mp_expense(clone, original.levels, resource_amount)
    result = parse_equipment_buff(clone.raw)
    if result.key != new_key or result.name != string_key or encode_equipment_buff(result) != clone.raw:
        raise RecordError("The BuffInfo clone failed identity or round-trip validation.")
    if description is None and resource_amount is None and result.levels != original.levels:
        raise RecordError("The BuffInfo clone changed the donor's BuffData.")
    if description is not None and result.levels[0].description != description:
        raise RecordError("The BuffInfo clone did not retain the requested description.")
    return clone.raw


def plan_buff_clone(spec, originals, mount):
    if not spec.tables:
        raise ValueError("Base BuffInfo is required.")
    occupied = set()
    for index, (header, body) in enumerate(spec.tables):
        stem = header.path.removesuffix(".staticinfoheader")
        name = stem.rsplit("/", 1)[-1]
        valid_name = name == "buffinfo" if index == 0 else name.startswith("buffinfo.dlc_")
        if (not valid_name or header.path != stem + ".staticinfoheader"
                or body.path != stem + ".staticinfobody" or header.pamt_path != body.pamt_path):
            raise ValueError(f"Invalid BuffInfo pair: {header.path}, {body.path}")
        for entry in (header, body):
            if entry.path in originals:
                raise ValueError(f"Duplicate source path: {entry.path}")
            originals[entry.path] = bytes(read_archive_entry_data(entry)[0])
        h, b = originals[header.path], originals[body.path]
        spans = parse_pabgh_table(h, payload=b).row_spans(len(b))
        occupied.update(row.row_id for row, _, _ in spans)
        if text_bytes(spec.string_key) in b:
            raise ValueError("The new BuffInfo StringKey is already present.")
        matches = [b[start:end] for row, start, end in spans if row.row_id == spec.donor_key]
        if index == 0 and len(matches) == 1:
            donor = matches[0]
            before = spans
        elif index == 0 or matches:
            raise ValueError("The BuffInfo donor is missing, ambiguous or shadowed by DLC.")
        if mount and any(entry.path.casefold() in mount.files for entry in (header, body)):
            mounted_h, mounted_b = (mount.files[entry.path.casefold()].source.read_bytes()
                                    if entry.path.casefold() in mount.files else originals[entry.path]
                                    for entry in (header, body))
            mounted_spans = parse_pabgh_table(mounted_h, payload=mounted_b).row_spans(len(mounted_b))
            occupied.update(row.row_id for row, _, _ in mounted_spans)
            matched = [mounted_b[start:end] for row, start, end in mounted_spans if row.row_id == spec.donor_key]
            if (index == 0 and matched != [donor]) or (index != 0 and matched):
                raise ValueError("Mounted BuffInfo changes or shadows the reviewed donor.")
            if text_bytes(spec.string_key) in mounted_b:
                raise ValueError("The new BuffInfo StringKey is already mounted.")
    key = allocate_item_key(occupied, preferred=spec.new_key)
    clone = clone_compact_buff(donor, key, spec.string_key, spec.description, resource_amount=spec.resource_amount)
    if not parse_equipment_buff(clone).supports(1):
        raise ValueError("The cloned BuffInfo does not support the referenced level.")
    header, body = spec.tables[0]
    source = originals[body.path]
    payload, directory = append_table_rows(source, originals[header.path], [clone])
    spans = parse_pabgh_table(directory, payload=payload).row_spans(len(payload))
    if (spans[:-1] != before or payload[:len(source)] != source
            or spans[-1][0].row_id != key or payload[len(source):] != clone):
        raise ValueError("The BuffInfo append changed an existing record or offset.")
    return ArchivePatchRequest(header, directory), ArchivePatchRequest(body, payload)
