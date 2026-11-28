"""Focused offline export checks using a locally installed, read-only donor."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.archive_format import parse_archive_pamt
from cdmw.core.item_layout import read_item_layout
from cdmw.core.iteminfo_row import parse_iteminfo_row
from cdmw.core.new_item_record import RecordError
from cdmw.core.item_sources import item_localization_language
from cdmw.core.mod_compatibility import read_compatibility
from cdmw.core.paloc_format import parse_paloc
from cdmw.core.structured_binary_editor import parse_pabgh_table
from cdmw.domain.new_item.allocation import AllocationError, localization_keys
from cdmw.services.abyss_gear_clone import clone_abyss_gear, swap_level_zero_buff
from cdmw.services.abyss_gear_export import AbyssGearShop, export_abyss_gear
from cdmw.services.dmm_dlc_tables import _stores
from cdmw.services.dmm_mod_base import DmmOperationsError, OPERATIONS_FILE, fold_operations


CLONE_ID = 1990000
STRING_KEY = "Item_Skill_AbyssGear_LandMash_LV1_OfflineClone"
DISPLAY_NAME = "LandMash Clone Test"
TITLE = "Abyss Gear - LandMash Clone Test"


def export_inputs(root):
    """Select the archives confirmed for build 1.0.0.3732."""
    pairs = []
    for group in ("0008", "dlc/dlc_01/0008"):
        entries = {entry.path.rsplit(".", 1)[-1]: entry
                   for entry in parse_archive_pamt(root / group / "0.pamt")
                   if "/iteminfo." in entry.path}
        pairs.append((entries["staticinfoheader"], entries["staticinfobody"]))
    localizations = [entry for group in range(19, 34)
                     for entry in parse_archive_pamt(root / f"{group:04}" / "0.pamt")
                     if item_localization_language(entry.path)]
    return pairs[0], pairs[1:], localizations


def read(entry):
    return bytes(read_archive_entry_data(entry)[0])


def shop_inputs(root):
    pairs = []
    for group in ("0008", "dlc/dlc_01/0008"):
        entries = {entry.path.rsplit(".", 1)[-1]: entry
                   for entry in parse_archive_pamt(root / group / "0.pamt")
                   if "/storeinfo." in entry.path}
        pairs.append((entries["staticinfoheader"], entries["staticinfobody"]))
    return AbyssGearShop(2003, 1002848, pairs[0], tuple(pairs[1:]))


@unittest.skipUnless(os.environ.get("CDMW_ABYSS_EXPORT_GAME_ROOT"), "requires the local 3732 install")
class AbyssGearExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["CDMW_ABYSS_EXPORT_GAME_ROOT"])
        cls.base, cls.dlc, cls.languages = export_inputs(cls.root)
        cls.header, cls.body = map(read, cls.base)
        cls.spans = parse_pabgh_table(cls.header, payload=cls.body).row_spans(len(cls.body))
        start, end = next((start, end) for row, start, end in cls.spans if row.row_id == 1002509)
        cls.donor = cls.body[start:end]

    def write_package(self, destination, **kwargs):
        return export_abyss_gear(
            self.donor, base_iteminfo=self.base, dlc_iteminfo=self.dlc,
            localizations=self.languages, game_root=self.root, destination=destination,
            string_key=STRING_KEY, display_name=DISPLAY_NAME, title=TITLE,
            preferred_key=CLONE_ID, **kwargs,
        )

    def test_offline_archive_and_localizations_round_trip(self):
        sources = (*self.base, *self.dlc[0], *self.languages)
        originals = {entry.path: read(entry) for entry in sources}
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / TITLE
            result = self.write_package(destination)
            package = {entry.path: read(entry)
                       for entry in parse_archive_pamt(destination / result.group / "0.pamt")}
            expected = {entry.path for entry in (*self.base, *self.languages)}
            self.assertEqual(set(package), expected)
            manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["overrides"], sorted(expected))
            self.assertEqual(manifest["archive_group"], "0036")
            self.assertEqual(manifest["manager_targets"], ["dmm"])
            self.assertFalse((destination / "meta" / "0.papgt").exists())
            self.assertFalse((destination / OPERATIONS_FILE).exists())
            compatibility = read_compatibility(destination)
            self.assertIsNotNone(compatibility)
            self.assertEqual({row["path"] for row in compatibility.dependencies},
                             {entry.path for entry in self.dlc[0]})

            header, body = (package[entry.path] for entry in self.base)
            spans = parse_pabgh_table(header, payload=body).row_spans(len(body))
            self.assertEqual(spans[:-1], self.spans)
            row, start, end = spans[-1]
            self.assertEqual((row.row_id, start, end), (CLONE_ID, len(self.body), len(body)))
            self.assertEqual(body[:start], self.body)
            self.assertEqual(sum(row.row_id == CLONE_ID for row, _, _ in spans), 1)
            dlc_header, dlc_body = (originals[entry.path] for entry in self.dlc[0])
            self.assertFalse(any(row.row_id == CLONE_ID for row in parse_pabgh_table(dlc_header, payload=dlc_body).rows))
            clone = read_item_layout(body[start:end])
            self.assertEqual(clone.generation, "compact")
            self.assertEqual(clone.integer("_key"), CLONE_ID)
            self.assertEqual(clone.data("_stringKey")[4:].decode(), STRING_KEY)

            name_key, desc_key = localization_keys(CLONE_ID)
            _, donor_desc = localization_keys(1002509)
            for entry in self.languages:
                original = parse_paloc(originals[entry.path])
                output = parse_paloc(package[entry.path])
                localized = output.index()
                self.assertEqual(localized[name_key].text, DISPLAY_NAME)
                self.assertEqual(localized[desc_key].text, original.index()[donor_desc].text)
                self.assertEqual(tuple(record for record in output.entries
                                       if record.key not in (name_key, desc_key)), original.entries)
            self.assertEqual({entry.path: read(entry) for entry in sources}, originals)

    def test_reserved_id_is_refused_without_publishing(self):
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / TITLE
            with self.assertRaisesRegex(AllocationError, "item key 1990000 is already used"):
                self.write_package(destination, reserved_keys={CLONE_ID}, shop=shop_inputs(self.root))
            self.assertFalse(destination.exists())

    def test_experimental_buff_swap_changes_only_the_qualified_pair(self):
        key = 1990100
        control = clone_abyss_gear(self.donor, (), preferred_key=key, string_key=STRING_KEY)
        edited = swap_level_zero_buff(control, 1000130, 1000257)
        before = parse_iteminfo_row(control, structured=True).enchant_levels
        after = parse_iteminfo_row(edited, structured=True).enchant_levels
        self.assertEqual((before[0].equip_buffs, before[0].equip_buff_extras), ((1000130,), (1,)))
        self.assertEqual((after[0].equip_buffs, after[0].equip_buff_extras), ((1000257,), (1,)))
        self.assertEqual(before[1:], after[1:])
        first, second = map(read_item_layout, (control, edited))
        self.assertEqual(first.fields, second.fields)
        self.assertEqual({field for field in first.fields if first.data(field) != second.data(field)},
                         {"_enchantDataList"})
        self.assertEqual(sum(a != b for a, b in zip(control, edited, strict=True)), 2)
        with self.assertRaisesRegex(RecordError, "reviewed sole buff"):
            swap_level_zero_buff(control, 1000142, 1000257)
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / TITLE
            result = export_abyss_gear(
                self.donor, base_iteminfo=self.base, dlc_iteminfo=self.dlc, localizations=self.languages,
                game_root=self.root, destination=destination, title=TITLE, string_key=STRING_KEY,
                display_name=DISPLAY_NAME, preferred_key=key, experimental_buff_swap=(1000130, 1000257),
            )
            files = {entry.path: read(entry)
                     for entry in parse_archive_pamt(destination / result.group / "0.pamt")}
            header, body = (files[entry.path] for entry in self.base)
            spans = parse_pabgh_table(header, payload=body).row_spans(len(body))
            self.assertEqual(spans[:-1], self.spans)
            self.assertEqual(body[:len(self.body)], self.body)
            row, start, end = spans[-1]
            self.assertEqual(row.row_id, key)
            self.assertEqual(body[start:end], edited)
            self.assertEqual(tuple(map(read, self.base)), (self.header, self.body))

    @patch("cdmw.services.abyss_gear_export.read_runtime_mount", return_value=None)
    def test_v3_exports_only_clone_localization_and_optional_stock_intents(self, _mount):
        shop = shop_inputs(self.root)
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / TITLE
            result = self.write_package(destination, shop=shop, export_mode="dmm_v3",
                                        author="Test author", version="2.3.4")
            self.assertEqual(set(result.metadata_files), {p.name for p in destination.iterdir()})
            self.assertEqual(set(result.metadata_files), {"mod.field.json", "modinfo.json"})
            doc = json.loads((destination / "mod.field.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["format"], 3)
            self.assertEqual(json.loads((destination / "modinfo.json").read_text(encoding="utf-8")), doc["modinfo"])
            self.assertEqual(doc["modinfo"], {
                "title": TITLE, "author": "Test author", "version": "2.3.4",
                "description": "Adds one Abyss Gear clone through DMM V3.",
            })
            targets = {target["file"]: target["intents"] for target in doc["targets"]}
            self.assertEqual(len(targets), len(doc["targets"]))
            clone, = targets.pop("iteminfo.pabgb")
            self.assertEqual((clone["op"], clone["source_key"], clone["new_key"]), ("clone_record", 1002509, CLONE_ID))
            patches = {patch["path"]: patch["new"] for patch in clone["patches"]}
            self.assertEqual(len(clone["patches"]), 3)
            name, desc = localization_keys(CLONE_ID)
            self.assertEqual(patches, {
                "string_key": STRING_KEY,
                "item_name": {"category": 7, "index": int(name), "default": name},
                "item_desc": {"category": 7, "index": int(desc), "default": desc},
            })
            stock, = targets.pop("storeinfo.pabgb")
            self.assertEqual((stock["op"], stock["key"], stock["field"]), ("array_append", 2003, "stock_data_list"))
            self.assertEqual(stock["new"]["value"]["payload"], {"type": "Disc0", "body": CLONE_ID})
            self.assertEqual(set(targets), {f"localizationstring_{item_localization_language(e.path)}.paloc"
                                           for e in self.languages})
            for records in targets.values():
                self.assertEqual([(i["op"], i["entry"], i["field"]) for i in records],
                                 [("new_record", name, "value"), ("new_record", desc, "value")])
                self.assertEqual(records[0]["new"], DISPLAY_NAME)
            with self.assertRaises(AllocationError):
                self.write_package(Path(temporary) / "collision", reserved_keys={CLONE_ID}, export_mode="dmm_v3")
            self.assertFalse((Path(temporary) / "collision").exists())

    def test_shop_package_adds_one_stock_line_and_preserves_the_original(self):
        shop = shop_inputs(self.root)
        h, b = shop.base_storeinfo
        original_body, original_header = read(b), read(h)
        original = _stores(original_body, original_header)
        pair = SimpleNamespace(payload_entry=b, header_entry=h, payload=original_body, header=original_header)
        snapshot = SimpleNamespace(rows={row.row_id for row, _, _ in self.spans},
                                   row_sources={"storeinfo": {shop.store_key: pair}})
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / TITLE
            result = self.write_package(destination, shop=shop)
            package = {entry.path: read(entry)
                       for entry in parse_archive_pamt(destination / result.group / "0.pamt")}
            self.assertEqual(set(package), {entry.path for entry in (*self.base, *self.languages)})
            manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["overrides"], sorted(package))
            self.assertIn(OPERATIONS_FILE, result.metadata_files)
            operations = json.loads((destination / OPERATIONS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(operations["format"], 3)
            target, = operations["targets"]
            self.assertEqual(target["file"], "storeinfo.pabgb")
            intent, = target["intents"]
            self.assertEqual((intent["op"], intent["key"], intent["field"]),
                             ("array_append", shop.store_key, "stock_data_list"))
            self.assertEqual(intent["new"]["value"]["raw_q"], CLONE_ID)
            patched = fold_operations(snapshot, {}, operations["targets"])
            body, header = patched[b.path], patched[h.path]
            stores = _stores(body, header)
            before, after = original[shop.store_key], stores[shop.store_key]
            self.assertEqual(after.name, "Store_Pai_BlackMarket")
            self.assertEqual(after.entries[:-1], before.entries)
            stock, = after.entries_for(CLONE_ID)
            self.assertTrue(stock.is_buyable)
            self.assertEqual(stock.count, 1)
            self.assertIsNone(stock.requirement_item_key)
            self.assertEqual({k: v.raw for k, v in stores.items() if k != shop.store_key},
                             {k: v.raw for k, v in original.items() if k != shop.store_key})
            with self.assertRaisesRegex(DmmOperationsError, "already stocks item 1990000"):
                duplicate_pair = SimpleNamespace(payload_entry=b, header_entry=h, payload=body, header=header)
                snapshot.row_sources["storeinfo"][shop.store_key] = duplicate_pair
                fold_operations(snapshot, {}, operations["targets"])
            header, body = (package[entry.path] for entry in self.base)
            spans = parse_pabgh_table(header, payload=body).row_spans(len(body))
            self.assertEqual(spans[-1][0].row_id, CLONE_ID)
            self.assertEqual(body[:len(self.body)], self.body)
        self.assertEqual((read(b), read(h)), (original_body, original_header))
        self.assertEqual(tuple(map(read, self.base)), (self.header, self.body))
