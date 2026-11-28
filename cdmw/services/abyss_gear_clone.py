"""Offline ItemInfo cloning for a caller-identified Abyss Gear donor."""

from collections.abc import Iterable
from dataclasses import replace
from itertools import chain
from struct import pack

from cdmw.core.item_layout import clone_layout_item, read_item_layout
from cdmw.core.iteminfo_row import parse_iteminfo_row, rebuild_stat_block
from cdmw.core.new_item_record import RecordError
from cdmw.domain.new_item.allocation import allocate_item_key, localization_keys


def clone_abyss_gear(
    source: bytes,
    used_item_keys: Iterable[int],
    *,
    string_key: str,
    preferred_key: int | None = None,
) -> bytes:
    """Clone a legacy or compact row using the caller's occupied item keys."""
    layout = read_item_layout(source)
    if layout.generation not in ("legacy", "compact"):
        raise RecordError("Abyss Gear clone prototype requires a legacy or compact ItemInfo row.")
    source_string_key = layout.data("_stringKey")[4:].decode("utf-8")
    if not string_key.strip() or string_key == source_string_key:
        raise ValueError("The clone requires a new, non-empty StringKey.")

    item_key = allocate_item_key(
        chain(used_item_keys, (layout.integer("_key", width=4),)),
        preferred=preferred_key,
    )
    name_key, desc_key = localization_keys(item_key)
    return clone_layout_item(
        layout, key=item_key, string_key=string_key,
        name_key=name_key, desc_key=desc_key, hashes={},
    )


def swap_level_zero_buff(source: bytes, old_key: int, new_key: int) -> bytes:
    """Replace the sole level-one buff at enhancement zero in a qualified row."""
    layout = read_item_layout(source)
    row = parse_iteminfo_row(source, structured=True)
    levels = row.enchant_levels
    if (layout.generation != "compact" or not levels or levels[0].level != 0
            or levels[0].equip_buffs != (old_key,) or levels[0].equip_buff_extras != (1,)
            or old_key == new_key):
        raise RecordError("Expected a compact enhancement-zero row with the reviewed sole buff.")
    spans = [member.span for member in layout.members if member.owner == "EnchantData"
             and member.name == "_equipBuffs" and member.path == ("_enchantDataList", 0)]
    if len(spans) != 1 or source[spans[0].start:spans[0].end] != pack("<III", 1, old_key, 1):
        raise RecordError("Could not qualify the reviewed equipment buff span.")
    span = spans[0]
    updated = rebuild_stat_block(row, levels=(replace(levels[0], equip_buffs=(new_key,)), *levels[1:]))
    expected = source[:span.start] + pack("<III", 1, new_key, 1) + source[span.end:]
    if updated != expected or read_item_layout(updated).fields != layout.fields:
        raise RecordError("The equipment buff edit changed other bytes or field boundaries.")
    return updated
