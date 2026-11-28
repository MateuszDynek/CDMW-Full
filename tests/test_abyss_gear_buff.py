"""Read-only integration checks for independent BuffInfo experiments."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cdmw.core.archive_format import parse_archive_pamt
from cdmw.core.buffinfo_table import parse_equipment_buff
from cdmw.core.compact_static import read_compact_layout
from cdmw.core.iteminfo_row import parse_iteminfo_row
from cdmw.core.new_item_record import RecordError
from cdmw.core.structured_binary_editor import parse_pabgh_table
from cdmw.domain.new_item.allocation import AllocationError
from cdmw.services.abyss_gear_buff import AbyssGearBuffClone, clone_compact_buff, plan_buff_clone
from cdmw.services.abyss_gear_export import export_abyss_gear
from tests import test_abyss_gear_export as fixtures


def buff_inputs(root):
    pairs = []
    for group in ("0008", "dlc/dlc_01/0008"):
        entries = {entry.path.rsplit(".", 1)[-1]: entry
                   for entry in parse_archive_pamt(root / group / "0.pamt")
                   if "/buffinfo." in entry.path}
        pairs.append((entries["staticinfoheader"], entries["staticinfobody"]))
    return tuple(pairs)


@unittest.skipUnless(os.environ.get("CDMW_ABYSS_EXPORT_GAME_ROOT"), "requires the local 3732 install")
class AbyssGearBuffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.AbyssGearExportTests.setUpClass()
        cls.game = fixtures.AbyssGearExportTests
        cls.tables = buff_inputs(cls.game.root)
        cls.bh, cls.bb = map(fixtures.read, cls.tables[0])
        cls.spans = parse_pabgh_table(cls.bh, payload=cls.bb).row_spans(len(cls.bb))
        start, end = next((s, t) for row, s, t in cls.spans if row.row_id == 1000130)
        cls.donor = cls.bb[start:end]

    def test_identity_description_and_duplicate_id(self):
        original = parse_equipment_buff(self.donor)
        key = "BuffLevel_Passive_Myurdin_Sword_IndependentTest"
        identity = clone_compact_buff(self.donor, 1990200, key)
        edited = clone_compact_buff(self.donor, 1990200, key, "Independent test")
        first, second = map(parse_equipment_buff, (identity, edited))
        self.assertEqual(first.levels, original.levels)
        self.assertEqual(second.levels[0].description, "Independent test")
        self.assertEqual(second.levels[1:], original.levels[1:])
        self.assertEqual(first.tail, second.tail)
        with self.assertRaises(AllocationError):
            plan_buff_clone(AbyssGearBuffClone(1000130, 1000257, key, self.tables), {}, None)

    def test_compact_mp_expense_changes_only_the_reviewed_member(self):
        name = "BuffLevel_Passive_Myurdin_Sword_ResourceTest"
        control = clone_compact_buff(self.donor, 1990300, name)
        modified = clone_compact_buff(self.donor, 1990302, name, resource_amount=-10000)
        before, after = (read_compact_layout(raw, "buffinfo") for raw in (control, modified))
        span, = [m.span for m in before.members
                 if m.owner == "UseResourceStat" and m.name == "_varyStatAmount"]
        self.assertEqual(before.fields, after.fields)
        self.assertEqual(before.members, after.members)
        self.assertEqual(int.from_bytes(control[span.start:span.end], "little", signed=True), -5000)
        self.assertEqual(int.from_bytes(modified[span.start:span.end], "little", signed=True), -10000)
        self.assertEqual(parse_equipment_buff(modified).key, 1990302)
        self.assertEqual(after.data("_stringKey"), before.data("_stringKey"))
        identity = before.fields["_key"]
        expected = (control[:identity.start] + (1990302).to_bytes(4, "little")
                    + control[identity.end:span.start] + (-10000).to_bytes(8, "little", signed=True)
                    + control[span.end:])
        self.assertEqual(modified, expected)
        for invalid in (-10001, -4999, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                clone_compact_buff(self.donor, 1990302, name, resource_amount=invalid)
        start, end = next((s, t) for row, s, t in self.spans if row.row_id == 1000257)
        with self.assertRaisesRegex(RecordError, "reviewed MP expense"):
            clone_compact_buff(self.bb[start:end], 1990302, name, resource_amount=-10000)

    @patch("cdmw.services.abyss_gear_export.read_runtime_mount", return_value=None)
    def test_legacy_archive_preserves_original_buff_and_item_rows(self, _mount):
        game = self.game
        spec = AbyssGearBuffClone(1000130, 1990200, "BuffLevel_Passive_Myurdin_Sword_IndependentTest",
                                  self.tables)
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / "independent-buff"
            result = export_abyss_gear(
                game.donor, base_iteminfo=game.base, dlc_iteminfo=game.dlc, localizations=game.languages,
                game_root=game.root, destination=destination, title="Independent buff test",
                string_key="Item_Skill_AbyssGear_LandMash_IndependentTest", display_name="Independent buff test",
                preferred_key=1990201, experimental_buff_clone=spec,
            )
            files = {entry.path: fixtures.read(entry)
                     for entry in parse_archive_pamt(destination / result.group / "0.pamt")}
            for source_pair, original_body, original_spans, key in (
                (self.tables[0], self.bb, self.spans, 1990200),
                (game.base, game.body, game.spans, 1990201),
            ):
                header, body = (files[entry.path] for entry in source_pair)
                spans = parse_pabgh_table(header, payload=body).row_spans(len(body))
                self.assertEqual(spans[:-1], original_spans)
                self.assertEqual(body[:len(original_body)], original_body)
                self.assertEqual(spans[-1][0].row_id, key)
                clone = body[len(original_body):]
                if key == 1990200:
                    self.assertEqual(parse_equipment_buff(clone).levels, parse_equipment_buff(self.donor).levels)
                else:
                    self.assertEqual(parse_iteminfo_row(clone, structured=True).enchant_levels[0].equip_buffs,
                                     (1990200,))
        self.assertEqual(tuple(map(fixtures.read, self.tables[0])), (self.bh, self.bb))
        self.assertEqual(tuple(map(fixtures.read, game.base)), (game.header, game.body))
