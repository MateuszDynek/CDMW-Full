from hashlib import sha256
import os
from pathlib import Path
import unittest

from cdmw.core.item_layout import read_item_layout
from cdmw.core.new_item_record import RecordError, text_bytes
from cdmw.core.structured_binary_editor import parse_pabgh_table
from cdmw.domain.new_item.allocation import AllocationError, localization_keys
from cdmw.services.abyss_gear_clone import clone_abyss_gear


DONOR_KEY = 1002509
CLONE_STRING_KEY = "Item_Skill_AbyssGear_LandMash_LV1_OfflineClone"
IDENTITY_FIELDS = {"_key", "_stringKey", "_itemName", "_itemDesc"}


def without_identity(layout):
    """Keep every byte outside the identity fields, including gaps between fields."""
    spans = sorted((layout.fields[name] for name in IDENTITY_FIELDS), key=lambda span: span.start)
    segments = []
    cursor = 0
    for span in spans:
        segments.append(layout.raw[cursor:span.start])
        cursor = span.end
    segments.append(layout.raw[cursor:])
    return b"".join(segments)


class AbyssGearCloneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = Path(__file__).parent / "fixtures/new_item_golden/gamedata/binary__/client/bin"
        header = (fixture / "iteminfo.pabgh").read_bytes()
        body = (fixture / "iteminfo.pabgb").read_bytes()
        spans = parse_pabgh_table(header, payload=body).row_spans(len(body))
        cls.used_item_keys = {row.row_id for row, _, _ in spans}
        start, end = next((start, end) for row, start, end in spans if row.row_id == DONOR_KEY)
        cls.donor = body[start:end]

    def test_clone_preserves_donor_and_non_identity_bytes(self):
        original = read_item_layout(self.donor)
        self.assertEqual(original.generation, "legacy")
        self.assertEqual(original.integer("_key"), DONOR_KEY)
        self.assertEqual(original.data("_stringKey")[4:], b"Item_Skill_AbyssGear_LandMash_LV1")
        self.assertEqual(original.integer("_itemType"), 74)
        self.assertEqual(original.integer("_categoryInfo"), 2501)
        self.assertEqual(original.integer("_gimmickInfo"), 18010001)

        result = clone_abyss_gear(self.donor, self.used_item_keys, string_key=CLONE_STRING_KEY)
        clone = read_item_layout(result)
        self.assertEqual(clone.generation, original.generation)
        self.assertEqual(clone.integer("_key"), 1990000)
        self.assertNotIn(clone.integer("_key"), self.used_item_keys)
        self.assertEqual(clone.data("_stringKey")[4:].decode("utf-8"), CLONE_STRING_KEY)
        name_key, desc_key = localization_keys(1990000)
        self.assertEqual(clone.data("_itemName")[13:], name_key.encode("ascii"))
        self.assertEqual(clone.data("_itemDesc")[13:], desc_key.encode("ascii"))
        self.assertNotEqual(len(result), len(self.donor))
        self.assertEqual(clone.fields.keys(), original.fields.keys())
        for field in original.fields.keys() - IDENTITY_FIELDS:
            with self.subTest(field=field):
                self.assertEqual(clone.data(field), original.data(field))
        self.assertEqual(without_identity(clone), without_identity(original))
        self.assertEqual(
            sha256(self.donor).hexdigest(),
            "5c5a33c569c376654dc9510d07a70eecc4503244f3c4b9f538c882b3d01f12a9",
        )

    def test_occupied_key_is_rejected_or_skipped(self):
        used = self.used_item_keys | {1990000}
        with self.assertRaisesRegex(AllocationError, "item key 1990000 is already used"):
            clone_abyss_gear(self.donor, used, string_key=CLONE_STRING_KEY, preferred_key=1990000)
        with self.assertRaisesRegex(AllocationError, "item key 1002509 is already used"):
            clone_abyss_gear(self.donor, (), string_key=CLONE_STRING_KEY, preferred_key=DONOR_KEY)
        result = clone_abyss_gear(self.donor, used, string_key=CLONE_STRING_KEY)
        self.assertEqual(read_item_layout(result).integer("_key"), 1990001)

    def test_incomplete_record_is_rejected(self):
        with self.assertRaisesRegex(RecordError, "Unknown or ambiguous complete ItemInfo layout"):
            clone_abyss_gear(self.donor[:-1], self.used_item_keys, string_key=CLONE_STRING_KEY)

    @unittest.skipUnless(os.environ.get("CDMW_ABYSS_COMPACT_SAMPLE"), "requires a local compact donor row")
    def test_compact_clone_preserves_bytes_with_both_string_key_lengths(self):
        source = Path(os.environ["CDMW_ABYSS_COMPACT_SAMPLE"]).read_bytes()
        original = read_item_layout(source)
        original_hash = sha256(source).digest()
        self.assertEqual(original.generation, "compact")
        used = {original.integer("_key"), 1990000}
        source_key = original.data("_stringKey")[4:].decode("utf-8")
        same_length_key = source_key[:-1] + ("Y" if source_key.endswith("X") else "X")

        for string_key in (same_length_key, source_key + "_OfflineClone"):
            with self.subTest(string_key=string_key):
                result = clone_abyss_gear(source, used, string_key=string_key)
                clone = read_item_layout(result)
                self.assertEqual(clone.generation, "compact")
                self.assertEqual(clone.integer("_key"), 1990001)
                self.assertEqual(clone.data("_stringKey"), text_bytes(string_key))
                name_key, desc_key = localization_keys(1990001)
                for field, key in (("_itemName", name_key), ("_itemDesc", desc_key)):
                    expected = original.data(field)[:5] + (1990001).to_bytes(4, "little") + text_bytes(key)
                    self.assertEqual(clone.data(field), expected)
                self.assertEqual(clone.fields.keys(), original.fields.keys())
                for field in original.fields.keys() - IDENTITY_FIELDS:
                    self.assertEqual(clone.data(field), original.data(field), field)
                self.assertEqual(without_identity(clone), without_identity(original))
                growth = sum(clone.fields[f].size - original.fields[f].size for f in IDENTITY_FIELDS)
                self.assertEqual(len(result), len(source) + growth)
                self.assertEqual(sha256(source).digest(), original_hash)
        with self.assertRaisesRegex(AllocationError, "item key 1990000 is already used"):
            clone_abyss_gear(source, used, string_key=CLONE_STRING_KEY, preferred_key=1990000)

