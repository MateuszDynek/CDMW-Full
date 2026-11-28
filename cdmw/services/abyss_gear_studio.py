"""Read-only catalogue and export workflow for Abyss Gear Studio."""

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.archive_format import discover_pamt_files, parse_archive_pamt
from cdmw.core.item_layout import read_item_layout
from cdmw.core.item_sources import resolve_item_data_sources
from cdmw.core.iteminfo_row import parse_iteminfo_row
from cdmw.core.paloc_format import parse_paloc
from cdmw.core.structured_binary_editor import parse_pabgh_table
from cdmw.domain.new_item.allocation import allocate_item_key, localization_keys
from cdmw.models import ArchiveEntry
from cdmw.services.abyss_gear_export import AbyssGearShop, export_abyss_gear
from cdmw.services.dmm_dlc_tables import _stores
from cdmw.services.dmm_runtime_mount import read_runtime_mount
from cdmw.services.independent_item_package import shipped_group


_BUILD_HASH = "dc926e35fefb8e61c16ea783b12b713e30dfacd9fe91ceba3be7688a200c3886"
_GEAR_PREFIXES = (b"Item_Skill_AbyssGear_", b"Item_Stat_AbyssGear_")
_BUILD = "1.0.0.3732"


@dataclass(frozen=True)
class AbyssGearDonor:
    key: int
    string_key: str
    name: str
    description: str
    item_type: int
    category: int
    generation: str
    layer: str
    raw: bytes
    editable_description: bool

    @property
    def exportable(self):
        return self.layer == "iteminfo" and self.generation in ("legacy", "compact")


@dataclass(frozen=True)
class AbyssGearCatalogue:
    root: Path
    donors: tuple[AbyssGearDonor, ...]
    item_tables: tuple[tuple[ArchiveEntry, ArchiveEntry], ...]
    localizations: tuple[ArchiveEntry, ...]
    used_keys: frozenset[int]
    mount_status: str
    shop: AbyssGearShop | None

    @property
    def suggested_id(self):
        return allocate_item_key(self.used_keys)


def _verify_build(root):
    version = root / "meta/0.paver"
    if not version.is_file() or sha256(version.read_bytes()).hexdigest() != _BUILD_HASH:
        raise ValueError(f"Abyss Gear export is qualified for game build {_BUILD}. Select that game folder.")


def _read(entry):
    return bytes(read_archive_entry_data(entry)[0])


def _layers(tables, name):
    return tuple((stem, (header, body)) for stem, (body, header) in sorted(tables.items())
                 if stem == name or stem.startswith(name + ".dlc_"))


def _mounted_keys(root, layers):
    mount = read_runtime_mount(root)
    if mount is None or not mount.serving:
        return set(), "Active mod IDs could not be verified. Check the DMM profile before mounting."
    occupied = set()
    overrides = False
    for _, (header, body) in layers:
        copies = [mount.files.get(entry.path.casefold()) for entry in (header, body)]
        overrides |= any(copies)
        if any(copies):
            h, b = (copy.source.read_bytes() if copy else _read(entry)
                    for copy, entry in zip(copies, (header, body), strict=True))
            occupied.update(row.row_id for row in parse_pabgh_table(h, payload=b).rows)
    status = ("Mounted DMM overrides ItemInfo. Check load order before mounting this package."
              if overrides else "No ItemInfo override in the current DMM manifest.")
    return occupied, status + " Other enabled mods may be absent from the manifest."


def _verified_shop(tables):
    layers = _layers(tables, "storeinfo")
    if not layers or layers[0][0] != "storeinfo":
        return None
    pairs = tuple(pair for _, pair in layers)
    rows = [_stores(_read(body), _read(header)) for header, body in pairs]
    shop = rows[0].get(2003)
    if not shop or shop.name != "Store_Pai_BlackMarket" or any(2003 in table for table in rows[1:]):
        return None
    stock = [line for line in shop.entries_for(1002848) if line.is_buyable]
    if len(stock) != 1 or stock[0].count != 1 or stock[0].requirement_item_key is not None:
        return None
    return AbyssGearShop(2003, 1002848, pairs[0], pairs[1:])


def load_abyss_gear_catalogue(game_root: Path) -> AbyssGearCatalogue:
    root = game_root.resolve(strict=True)
    _verify_build(root)
    indexes = [path for path in discover_pamt_files(root) if shipped_group(path)]
    entries = (entry for path in indexes for entry in parse_archive_pamt(path))
    sources = resolve_item_data_sources(entries, pamt_paths=indexes, read_entry=_read)
    layers = _layers(sources.tables, "iteminfo")
    if not layers or layers[0][0] != "iteminfo" or "eng" not in sources.localizations:
        raise ValueError("The game archive catalogue is missing base ItemInfo or English item text.")
    text = parse_paloc(_read(sources.localizations["eng"])).index()
    donors = {}
    used = set()
    for stem, (header, body) in layers:
        payload = _read(body)
        for row, start, end in parse_pabgh_table(_read(header), payload=payload).row_spans(len(payload)):
            key = row.row_id
            used.add(key)
            donors.pop(key, None)
            raw = payload[start:end]
            if not any(prefix in raw for prefix in _GEAR_PREFIXES):
                continue
            layout = read_item_layout(raw)
            string_key = layout.data("_stringKey")[4:]
            category = layout.integer("_categoryInfo")
            if category != 2501 or not string_key.startswith(_GEAR_PREFIXES):
                continue
            name, desc = (text.get(value) for value in localization_keys(key))
            donors[key] = AbyssGearDonor(
                key, string_key.decode(), name.text if name else string_key.decode(),
                desc.text if desc else "", layout.integer("_itemType"), category, layout.generation,
                stem, raw, layout.data("_itemDesc").startswith(b"\x07\x71\0\0\0"),
            )
    mounted, status = _mounted_keys(root, layers)
    return AbyssGearCatalogue(root, tuple(sorted(donors.values(), key=lambda item: (item.name.casefold(), item.key))),
                              tuple(pair for _, pair in layers), tuple(sources.localizations.values()),
                              frozenset(used | mounted), status, _verified_shop(sources.tables))


def export_studio_gear(catalogue, donor, *, destination, string_key, display_name,
                       description, preferred_key, include_shop, export_mode="legacy_archive",
                       title="", author="", version="1.0.0"):
    if donor not in catalogue.donors or not donor.exportable:
        raise ValueError("Select a supported base ItemInfo donor.")
    if include_shop and catalogue.shop is None:
        raise ValueError("The verified shop is unavailable.")
    if include_shop and not parse_iteminfo_row(donor.raw, structured=True).price_list:
        raise ValueError("The donor has no ItemInfo price list for the shop.")
    if not string_key.strip() or not display_name.strip():
        raise ValueError("StringKey and display name are required.")
    if any(item.string_key.casefold() == string_key.casefold() for item in catalogue.donors):
        raise ValueError("That StringKey already belongs to an Abyss Gear.")
    _verify_build(catalogue.root)
    layers = tuple((header.path, (header, body)) for header, body in catalogue.item_tables)
    mounted, _ = _mounted_keys(catalogue.root, layers)
    occupied = catalogue.used_keys | mounted
    item_key = allocate_item_key(occupied, preferred=preferred_key)
    result = export_abyss_gear(
        donor.raw, base_iteminfo=catalogue.item_tables[0], dlc_iteminfo=catalogue.item_tables[1:],
        localizations=catalogue.localizations, game_root=catalogue.root, destination=destination,
        string_key=string_key, display_name=display_name, title=title or display_name,
        description=description, preferred_key=item_key, reserved_keys=occupied,
        shop=catalogue.shop if include_shop else None,
        export_mode=export_mode,
        author=author, version=version,
    )
    return result, replace(catalogue, used_keys=frozenset(occupied | {item_key}))
