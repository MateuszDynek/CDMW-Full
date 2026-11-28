"""Build a standalone DMM overlay for one verified Abyss Gear donor."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.archive_format import parse_archive_pamt
from cdmw.core.atomic_file import atomic_publish_directory
from cdmw.core.dmm_item_fields import item_patches
from cdmw.core.item_layout import read_item_layout
from cdmw.core.item_sources import item_localization_language
from cdmw.core.mod_compatibility import capture_patch_compatibility
from cdmw.core.mod_export_history import retain_dmm_history
from cdmw.core.paloc_format import add_localization_entries, encode_paloc, entries_like, parse_paloc
from cdmw.core.storeinfo_table import apply_store_row, insert_stock_entry
from cdmw.core.structured_binary_editor import append_table_rows, parse_pabgh_table
from cdmw.domain.archives.mutation import ArchivePatchRequest
from cdmw.domain.new_item.allocation import allocate_item_key, localization_keys
from cdmw.domain.new_item.spec import NewItemSpec
from cdmw.models import ArchiveEntry
from cdmw.services.abyss_gear_buff import AbyssGearBuffClone, plan_buff_clone
from cdmw.services.abyss_gear_clone import clone_abyss_gear, swap_level_zero_buff
from cdmw.services.dmm_dlc_tables import _stores, plan_for_dmm
from cdmw.services.dmm_item_export import _clone, localization_intents
from cdmw.services.dmm_runtime_mount import read_runtime_mount
from cdmw.services.dmm_send import OPERATIONS_FILE, write_operations
from cdmw.services.new_item_overlay_export import OverlayModExport, export_overlay_mod
from cdmw.services.new_item_planning import NewItemPlan


def _mounted_item_keys(mount, pairs, donor, donor_key, originals):
    occupied = set()
    for index, (header, body) in enumerate(pairs):
        if not any(entry.path.casefold() in mount.files for entry in (header, body)):
            continue
        h, b = (mount.files[entry.path.casefold()].source.read_bytes()
                if entry.path.casefold() in mount.files else originals[entry.path]
                for entry in (header, body))
        found = False
        for row, start, end in parse_pabgh_table(h, payload=b).row_spans(len(b)):
            occupied.add(row.row_id)
            if row.row_id == donor_key:
                if b[start:end] != donor:
                    raise ValueError(f"Mounted DMM changes donor {donor_key}; the reviewed donor no longer matches.")
                found = True
        if index == 0 and not found:
            raise ValueError(f"Mounted base ItemInfo is missing donor {donor_key}.")
    return occupied


def _write_v3(staged, title, author, version, targets):
    staged.mkdir()
    info = {"title": title, "author": author, "version": version,
            "description": "Adds one Abyss Gear clone through DMM V3."}
    document = {"format": 3, "modinfo": info, "targets": targets}
    for name, content in (("mod.field.json", document), ("modinfo.json", info)):
        path = staged / name
        path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if json.loads(path.read_text(encoding="utf-8")) != content:
            raise ValueError(f"DMM V3 metadata failed round-trip validation: {name}")
    return OverlayModExport(staged, "", 0, 0, (), ("mod.field.json", "modinfo.json"), False)


@dataclass(frozen=True)
class AbyssGearShop:
    """A verified base shop and an existing buyable stock line to copy."""

    store_key: int
    stock_item_key: int
    base_storeinfo: tuple[ArchiveEntry, ArchiveEntry]
    dlc_storeinfo: Sequence[tuple[ArchiveEntry, ArchiveEntry]] = ()


def _plan_shop(shop, item_key, originals):
    for index, (header, body) in enumerate((shop.base_storeinfo, *shop.dlc_storeinfo)):
        stem = header.path.removesuffix(".staticinfoheader")
        name = stem.rsplit("/", 1)[-1]
        valid_name = name == "storeinfo" if index == 0 else name.startswith("storeinfo.dlc_")
        if (not valid_name or header.path != stem + ".staticinfoheader"
                or body.path != stem + ".staticinfobody" or header.pamt_path != body.pamt_path):
            raise ValueError(f"Invalid StoreInfo pair: {header.path}, {body.path}")
        for entry in (header, body):
            originals[entry.path] = bytes(read_archive_entry_data(entry)[0])
        rows = _stores(originals[body.path], originals[header.path])
        if index:
            if shop.store_key in rows:
                raise ValueError(f"Shop {shop.store_key} is shadowed by {body.path}.")
        else:
            base = rows.get(shop.store_key)
    if base is None:
        raise ValueError(f"Shop {shop.store_key} is absent from base StoreInfo.")
    templates = [stock for stock in base.entries_for(shop.stock_item_key) if stock.is_buyable]
    if len(templates) != 1:
        raise ValueError("The shop must have exactly one buyable line for the stock template.")
    updated = insert_stock_entry(base, item_key, template=templates[0], position=len(base.entries))
    header, body = shop.base_storeinfo
    payload, directory = apply_store_row(originals[body.path], originals[header.path], updated)
    return ArchivePatchRequest(header, directory), ArchivePatchRequest(body, payload)


def export_abyss_gear(
    donor: bytes,
    *,
    base_iteminfo: tuple[ArchiveEntry, ArchiveEntry],
    dlc_iteminfo: Sequence[tuple[ArchiveEntry, ArchiveEntry]],
    localizations: Sequence[ArchiveEntry],
    game_root: Path,
    destination: Path,
    string_key: str,
    display_name: str,
    title: str,
    preferred_key: int | None = None,
    reserved_keys: Iterable[int] = (),
    shop: AbyssGearShop | None = None,
    description: str | None = None,
    export_mode: str = "legacy_archive",
    author: str = "",
    version: str = "1.0.0",
    experimental_buff_swap: tuple[int, int] | None = None,
    experimental_buff_clone: AbyssGearBuffClone | None = None,
) -> OverlayModExport:
    """Export from caller-selected base/DLC (header, body) pairs and PALOC entries.

    The caller supplies all active DLC layers and any known mod reservations.
    This route exports a base donor and preserves its references. A supplied
    shop adds one DMM stock operation using the reviewed line's conditions.
    """
    destination = destination.resolve()
    game_root = game_root.resolve(strict=True)
    if destination.is_relative_to(game_root):
        raise ValueError("The DMM output must be outside the game installation.")
    if destination.exists():
        raise FileExistsError(destination)
    if not localizations or not display_name.strip():
        raise ValueError("The clone requires localization tables and a display name.")
    title, author, version = title.strip(), author.strip(), version.strip()
    if not title or not version:
        raise ValueError("The DMM package requires a title and version.")
    if export_mode not in ("legacy_archive", "dmm_v3"):
        raise ValueError(f"Unknown Abyss Gear export mode: {export_mode}")
    v3 = export_mode == "dmm_v3"
    if experimental_buff_swap is not None and experimental_buff_clone is not None:
        raise ValueError("Choose either an existing buff or an independent buff clone.")
    buff_experiment = experimental_buff_swap is not None or experimental_buff_clone is not None
    if v3 and buff_experiment:
        raise ValueError("The experimental compact buff swap requires Legacy Archive.")
    mount = read_runtime_mount(game_root) if v3 or buff_experiment else None
    if mount is not None and not mount.serving:
        mount = None

    layout = read_item_layout(donor)
    donor_key = layout.integer("_key")
    originals: dict[str, bytes] = {}
    reserved = set(reserved_keys)
    base_spans = ()
    source_pairs = (base_iteminfo, *dlc_iteminfo)
    for index, (header, body) in enumerate(source_pairs):
        stem, _, suffix = header.path.rpartition(".")
        body_suffix = {"pabgh": "pabgb", "staticinfoheader": "staticinfobody"}.get(suffix)
        name = stem.rsplit("/", 1)[-1]
        valid_name = name == "iteminfo" if index == 0 else name.startswith("iteminfo.dlc_")
        if not body_suffix or not valid_name or body.path != f"{stem}.{body_suffix}" or header.pamt_path != body.pamt_path:
            raise ValueError(f"Invalid ItemInfo pair: {header.path}, {body.path}")
        for entry in (header, body):
            if entry.path in originals:
                raise ValueError(f"Duplicate source path: {entry.path}")
            originals[entry.path] = bytes(read_archive_entry_data(entry)[0])
        payload = originals[body.path]
        spans = parse_pabgh_table(originals[header.path], payload=payload).row_spans(len(payload))
        keys = {row.row_id for row, _, _ in spans}
        reserved.update(keys)
        if index == 0:
            base_spans = spans
            if [payload[start:end] for row, start, end in spans if row.row_id == donor_key] != [donor]:
                raise ValueError(f"Donor {donor_key} does not match the base ItemInfo record.")
        elif donor_key in keys:
            raise ValueError(f"Donor {donor_key} is shadowed by {body.path}.")

    if mount is not None:
        reserved.update(_mounted_item_keys(mount, source_pairs, donor, donor_key, originals))
    new_key = allocate_item_key(reserved, preferred=preferred_key)
    clone = clone_abyss_gear(donor, reserved, preferred_key=new_key, string_key=string_key)
    if experimental_buff_swap is not None:
        clone = swap_level_zero_buff(clone, *experimental_buff_swap)
    buff_patches = ()
    if experimental_buff_clone is not None:
        buff_patches = plan_buff_clone(experimental_buff_clone, originals, mount)
        source_pairs += experimental_buff_clone.tables
        clone = swap_level_zero_buff(clone, experimental_buff_clone.donor_key, experimental_buff_clone.new_key)
    header, body = base_iteminfo
    clone_layout = read_item_layout(clone)
    if clone_layout.integer("_key") != new_key:
        raise ValueError("The cloned ItemInfo identity failed validation.")
    patches, v3_targets = list(buff_patches), []
    if v3:
        identity = item_patches(donor, clone)
        expected = {"string_key", "item_name"}
        if clone_layout.data("_itemDesc") != layout.data("_itemDesc"):
            expected.add("item_desc")
        if {patch["path"] for patch in identity} != expected:
            raise ValueError("DMM V3 clone did not produce the expected identity patches.")
        v3_targets.append({"file": "iteminfo.pabgb", "intents": [_clone(donor_key, new_key, identity)]})
    else:
        base_payload = originals[body.path]
        payload, directory = append_table_rows(base_payload, originals[header.path], [clone])
        spans = parse_pabgh_table(directory, payload=payload).row_spans(len(payload))
        if spans[:-1] != base_spans or not payload.startswith(base_payload):
            raise ValueError("ItemInfo append changed an existing record or offset.")
        row, start, end = spans[-1]
        if row.row_id != new_key or payload[start:end] != clone:
            raise ValueError("The appended ItemInfo record failed validation.")
        patches.extend((ArchivePatchRequest(header, directory), ArchivePatchRequest(body, payload)))
    old_name, old_desc = localization_keys(donor_key)
    name_key, desc_key = localization_keys(new_key)
    owned_desc = layout.data("_itemDesc").startswith(b"\x07\x71\0\0\0")
    if description is not None and not owned_desc:
        raise ValueError("This donor does not have an editable owned description.")
    languages = set()
    for entry in localizations:
        language = item_localization_language(entry.path)
        if not language or language in languages:
            raise ValueError(f"Invalid or duplicate item localization: {entry.path}")
        languages.add(language)
        originals[entry.path] = original = bytes(read_archive_entry_data(entry)[0])
        table = parse_paloc(original, name=entry.path)
        additions = entries_like(table, old_name, {name_key: display_name})
        if owned_desc:
            source_description = table.index().get(old_desc)
            if source_description is None:
                raise ValueError(f"Donor description {old_desc} is absent from {entry.path}.")
            additions += entries_like(table, old_desc, {
                desc_key: source_description.text if description is None else description,
            })
        updated = add_localization_entries(table, additions)
        if v3:
            mounted = mount.files.get(entry.path.casefold()) if mount else None
            if mounted:
                mounted_keys = parse_paloc(mounted.source.read_bytes(), name=entry.path).index()
                if any(record.key in mounted_keys for record in additions):
                    raise ValueError(f"Mounted DMM localization already uses clone keys in {entry.path}.")
            v3_targets.append({"file": f"localizationstring_{language}.paloc",
                               "intents": localization_intents(table, updated, {new_key})})
            continue
        content = encode_paloc(updated)
        result = parse_paloc(content, name=entry.path)
        new_keys = {record.key for record in additions}
        if (tuple(record for record in result.entries if record.key not in new_keys) != table.entries
                or tuple(record for record in result.entries if record.key in new_keys) != additions):
            raise ValueError(f"Localization failed round-trip validation: {entry.path}")
        patches.append(ArchivePatchRequest(entry, content))

    if shop is not None:
        patches.extend(_plan_shop(shop, new_key, originals))
        source_pairs += (shop.base_storeinfo, *shop.dlc_storeinfo)

    spec = NewItemSpec(donor_key, string_key, item_key=new_key, name_key=name_key,
                       desc_key=desc_key if owned_desc else None)
    plan = NewItemPlan(
        spec=spec, patches=tuple(patches), additions=(),
        loose_files={patch.entry.path: patch.payload_data for patch in patches},
        new_paths=(), summary_lines=(), warnings=(), manifest={"iteminfo": {"item_key": new_key}},
    )
    targets = []
    if shop is not None:
        plan, targets = plan_for_dmm(plan, originals.get)
        if len(targets) != 1 or len(targets[0]["intents"]) != 1:
            raise ValueError("Shop placement did not produce exactly one DMM operation.")
    files = plan.loose_files
    dependencies = tuple({"path": path, "sha256": sha256(data).hexdigest()}
                         for path, data in originals.items() if path not in files)
    compatibility = None if v3 else capture_patch_compatibility(
        plan.patches, game_root=game_root, read_entry=lambda entry: originals[entry.path],
        dependencies=dependencies,
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".cdmw-abyss-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "package"
        if v3:
            result = _write_v3(staged, title, author, version, v3_targets + targets)
        else:
            result = export_overlay_mod(plan, staged, title=title, game_root=game_root,
                                        compatibility=compatibility, author=author, version=version)
            entries = parse_archive_pamt(staged / result.group / "0.pamt")
            actual = {entry.path: bytes(read_archive_entry_data(entry)[0]) for entry in entries}
            manifest = json.loads((staged / "manifest.json").read_text(encoding="utf-8"))
            if (len(entries) != len(files) or actual != files or manifest["overrides"] != sorted(files)
                    or manifest["archive_group"] != result.group):
                raise ValueError("DMM archive or manifest failed round-trip validation.")
            if targets:
                write_operations(staged, title, targets, owned_items=(new_key,))
                operations = json.loads((staged / OPERATIONS_FILE).read_text(encoding="utf-8"))
                if operations["format"] != 3 or operations["targets"] != targets:
                    raise ValueError("DMM shop operation failed round-trip validation.")
        source_entries = [entry for pair in source_pairs for entry in pair]
        for entry in (*source_entries, *localizations):
            if bytes(read_archive_entry_data(entry)[0]) != originals[entry.path]:
                raise ValueError(f"Source changed during export: {entry.path}")
        removed = () if v3 else retain_dmm_history(staged)
        atomic_publish_directory(staged, destination, replace_existing=False)
    return replace(
        result, package_root=destination, mount_list_written=False,
        metadata_files=tuple(name for name in result.metadata_files if name not in removed)
        + ((OPERATIONS_FILE,) if targets and not v3 else ()),
    )
