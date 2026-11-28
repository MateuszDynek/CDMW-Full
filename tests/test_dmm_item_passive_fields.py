"""Regression checks for the V3 adapter's equipment passive list."""

from pathlib import Path
import struct
import unittest

from cdmw.core.compact_static import field_bytes, field_payload
from cdmw.core.dmm_item_fields import item_patches
from cdmw.core.item_layout import read_item_layout, replace_layout_fields
from cdmw.core.new_item_record import RecordError
from cdmw.services.abyss_gear_clone import clone_abyss_gear
from tests import test_abyss_gear_clone as fixtures


FIELD = "_equipPassiveSkillList"


class DmmItemPassiveFieldsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.AbyssGearCloneTests.setUpClass()
        cls.legacy = fixtures.AbyssGearCloneTests.donor

    def test_legacy_empty_and_nonempty(self):
        self.check_passive_list(self.legacy, "legacy")

    def test_truncated_record_refuses(self):
        with self.assertRaises(RecordError):
            item_patches(self.legacy, self.legacy[:-1])

    def check_passive_list(self, raw, generation):
        source = read_item_layout(raw)
        self.assertEqual(source.generation, generation)
        self.assertIn(field_payload(source, FIELD), (None, bytes(4)))
        self.assertEqual(item_patches(raw, raw), [])

        # The declared list is a u32 count followed by u32 key/level pairs.
        nonempty = replace_layout_fields(source, {FIELD: field_bytes(source, FIELD, struct.pack("<III", 1, 600001, 42))})
        self.assertEqual(item_patches(raw, nonempty.raw), [
            {"path": "equip_passive_skill_list", "new": [{"skill": 600001, "level": 42}]},
        ])
        self.assertEqual(item_patches(nonempty.raw, raw), [
            {"path": "equip_passive_skill_list", "new": []},
        ])
        for name in source.fields.keys() - {FIELD}:
            self.assertEqual(source.data(name), nonempty.data(name), name)
        over_cap = replace_layout_fields(source, {
            FIELD: field_bytes(source, FIELD, struct.pack("<I", 5) + struct.pack("<II", 600001, 42) * 5),
        })
        with self.assertRaisesRegex(RecordError, "at most four"):
            item_patches(over_cap.raw, over_cap.raw)

    def test_real_compact_landmash(self):
        import os
        sample = os.environ.get("CDMW_ABYSS_COMPACT_SAMPLE")
        if not sample:
            self.skipTest("requires the local compact donor sample")
        raw = Path(sample).read_bytes()
        self.assertIsNone(field_payload(read_item_layout(raw), FIELD))
        self.check_passive_list(raw, "compact")
        clone = clone_abyss_gear(raw, (), preferred_key=1990000, string_key="LandMash_V3_Test")
        patches = {patch["path"]: patch["new"] for patch in item_patches(raw, clone)}
        self.assertEqual(set(patches), {"string_key", "item_name", "item_desc"})
        self.assertEqual(patches["string_key"], "LandMash_V3_Test")
        for field, tag in (("item_name", 0x70), ("item_desc", 0x71)):
            key = (1990000 << 32) | tag
            self.assertEqual(patches[field], {"category": 7, "index": key, "default": str(key)})
        self.assertEqual(fixtures.without_identity(read_item_layout(raw)),
                         fixtures.without_identity(read_item_layout(clone)))
