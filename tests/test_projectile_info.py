import hashlib
import os
import struct
import unittest
from pathlib import Path

from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.archive_format import parse_archive_pamt
from cdmw.core.projectile_info import (
    ProjectileAppendBlocked,
    ProjectileInfo,
    ProjectileInfoError,
    clone_wound_offline,
    verify_wound_clone,
)

WOUND_PRIMARY = 0x200A817A
WOUND_SECONDARY = 0x7472A49F
ORIGINAL_SHA256 = "14bdf6fddffd650b8df3d06f4c3460f948695bf840886957680dd3de080c6a51"
OFFLINE_KEY = 0x47455453


class ProjectileLayoutTests(unittest.TestCase):
    def test_reject_unsupported_header_and_record_layout(self):
        with self.assertRaisesRegex(ProjectileInfoError, "Unsupported leading word"):
            ProjectileInfo.from_bytes(struct.pack("<II", 1, 0))
        with self.assertRaisesRegex(ProjectileInfoError, "Unsupported record layout"):
            ProjectileInfo.from_bytes(struct.pack("<IIBI", 0, 1, 0, 3659))

    def test_append_blocks_an_unqualified_source_layout(self):
        with self.assertRaisesRegex(ProjectileAppendBlocked, "unmodified 2.06 player"):
            clone_wound_offline(struct.pack("<II", 1, 0), OFFLINE_KEY)


class ProjectileReferenceFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        game_root = os.environ.get("CDMW_PAPROJ_TEST_GAME")
        if not game_root:
            raise unittest.SkipTest("Set CDMW_PAPROJ_TEST_GAME to validate the installed reference build")
        entry, = (
            entry for entry in parse_archive_pamt(Path(game_root) / "0010" / "0.pamt")
            if entry.basename.lower() == "projectileinfo_pc.paproj"
        )
        cls.original = read_archive_entry_data(entry)[0]
        cls.table = ProjectileInfo.from_bytes(cls.original)

    def test_player_paproj_roundtrip(self):
        self.assertEqual(len(self.original), 754916)
        self.assertEqual(hashlib.sha256(self.original).hexdigest(), ORIGINAL_SHA256)
        encoded = self.table.to_bytes()
        self.assertEqual(encoded, self.original)
        self.assertEqual(ProjectileInfo.from_bytes(encoded), self.table)
        self.assertEqual(len(self.table.records), 164)
        self.assertEqual(len({row.key for row in self.table.records}), 164)
        self.assertEqual(len(self.table.sound_names), 34)
        self.assertEqual(len(self.table.effect_names), 202)
        self.assertEqual(len(self.table.frame_data), 118092)
        self.assertEqual(len(self.table.condition_indices), 1196)

    def test_wound_rows_and_effect_names(self):
        for key, start, end, frames in (
            (WOUND_PRIMARY, 474120, 478108, 12),
            (WOUND_SECONDARY, 478108, 482136, 14),
        ):
            with self.subTest(key=key):
                record = self.table.record(key)
                self.assertEqual(record.kind, 0)
                self.assertEqual(record.offset, start)
                self.assertEqual(record.to_bytes(), self.original[start:end])
                self.assertEqual(len(record.frame_offsets), frames)
                self.assertEqual(record.effect_indices, (104, 104, 104, 65535, 105))
        self.assertEqual(self.table.effect_name(104), "fx_trail_shot_b__trail5.action.effect")
        self.assertEqual(self.table.effect_name(105), "fx_antumbra_exp_c__projectile1.action.effect")
        self.assertIsNone(self.table.effect_name(65535))

    def test_collision_and_key_range(self):
        with self.assertRaisesRegex(ProjectileInfoError, "collision.*7472A49F"):
            self.table.check_key_available(WOUND_SECONDARY)
        with self.assertRaisesRegex(ProjectileInfoError, "u32"):
            self.table.check_key_available(0x100000000)

    def test_detached_record_preserves_donor_and_other_effects(self):
        donor = self.table.record(WOUND_PRIMARY)
        detached = self.table.with_record_effect(donor, 0, 106)
        self.assertIsNot(detached, donor)
        self.assertEqual(detached.key, donor.key)
        self.assertEqual(detached.effect_indices, (106, 104, 104, 65535, 105))
        self.assertEqual(self.table.effect_name(detached.effect_indices[0]), "fx_trail_shot_b__trail5_end.action.effect")
        raw = donor.to_bytes()
        self.assertEqual(detached.to_bytes(), raw[:1174] + bytes([106]) + raw[1175:])
        self.assertEqual(self.table.to_bytes(), self.original)

    def test_single_slot_edit_preserves_indices_and_offsets_on_reparse(self):
        encoded = self.table.with_effect(WOUND_PRIMARY, 0, 106).to_bytes()
        changed = self.table.record(WOUND_PRIMARY).offset + 1174
        self.assertEqual(encoded, self.original[:changed] + bytes([106]) + self.original[changed + 1:])
        reparsed = ProjectileInfo.from_bytes(encoded)
        self.assertEqual(reparsed.record(WOUND_PRIMARY).effect_indices[0], 106)
        self.assertEqual(reparsed.record(WOUND_PRIMARY).frame_offsets, self.table.record(WOUND_PRIMARY).frame_offsets)
        self.assertEqual(
            [r for r in reparsed.records if r.key != WOUND_PRIMARY],
            [r for r in self.table.records if r.key != WOUND_PRIMARY],
        )
        self.assertEqual(reparsed.effect_names, self.table.effect_names)
        self.assertEqual(reparsed.frame_data, self.table.frame_data)
        self.assertEqual(reparsed.condition_indices, self.table.condition_indices)

    def test_reject_unknown_effect_index_and_unverified_slot(self):
        with self.assertRaisesRegex(ProjectileInfoError, "outside name table"):
            self.table.with_effect(WOUND_PRIMARY, 0, len(self.table.effect_names))
        with self.assertRaisesRegex(ProjectileInfoError, "Unsupported effect slot"):
            self.table.with_effect(WOUND_PRIMARY, 3, 106)

    def test_reject_truncation(self):
        for size in (3, 474130, -1):
            with self.subTest(size=size), self.assertRaisesRegex(ProjectileInfoError, "Truncated"):
                ProjectileInfo.from_bytes(self.original[:size])

    def test_reject_duplicate_key_and_dangling_effect(self):
        changed = bytearray(self.original)
        struct.pack_into("<I", changed, 478113, WOUND_PRIMARY)
        with self.assertRaisesRegex(ProjectileInfoError, "Duplicate projectile key"):
            ProjectileInfo.from_bytes(bytes(changed))
        changed = bytearray(self.original)
        struct.pack_into("<H", changed, 475294, 202)
        with self.assertRaisesRegex(ProjectileInfoError, "Effect index outside name table"):
            ProjectileInfo.from_bytes(bytes(changed))

    def test_reject_frame_and_condition_offsets_outside_their_buffers(self):
        changed = bytearray(self.original)
        first_frame_reference = 474120 + 5 + 3658 + 1
        struct.pack_into("<I", changed, first_frame_reference + 8, 118092 // 4)
        with self.assertRaisesRegex(ProjectileInfoError, "Frame offset outside frame data"):
            ProjectileInfo.from_bytes(bytes(changed))
        changed = bytearray(self.original)
        struct.pack_into("<H", changed, len(changed) - 2, 1136 // 4)
        with self.assertRaisesRegex(ProjectileInfoError, "Condition index outside condition data"):
            ProjectileInfo.from_bytes(bytes(changed))

    def test_append_and_validate_without_rebuilding_native_regions(self):
        result = clone_wound_offline(self.original, OFFLINE_KEY)
        self.assertEqual(len(result), 758904)
        self.assertEqual(result[:8], bytes.fromhex("00 00 00 00 A5 00 00 00"))
        self.assertEqual(result[8:623007], self.original[8:623007])
        self.assertEqual(result[626995:], self.original[623007:])
        self.assertEqual(result[623012:623016], struct.pack("<I", OFFLINE_KEY))
        self.assertEqual(result[624181:624183], bytes.fromhex("6A 00"))
        audit = verify_wound_clone(self.original, result, OFFLINE_KEY)
        self.assertEqual(audit["unique_key_count"], 165)
        self.assertEqual(audit["effect_table_offset"], 628241)
        self.assertEqual(audit["frame_data_offset"], 637276)
        reparsed = ProjectileInfo.from_bytes(result)
        self.assertEqual(reparsed.records[:164], self.table.records)
        self.assertEqual(reparsed.effect_names, self.table.effect_names)
        clone = reparsed.record(OFFLINE_KEY)
        self.assertEqual(clone.effect_indices, (106, 104, 104, 65535, 105))
        for offset in clone.frame_offsets:
            self.assertEqual(result[637276 + offset:637288 + offset], self.original[633288 + offset:633300 + offset])
        self.assertEqual(reparsed.to_bytes(), result)

    def test_append_refuses_collision_and_does_not_change_original(self):
        with self.assertRaisesRegex(ProjectileInfoError, "Projectile key collision"):
            clone_wound_offline(self.original, WOUND_SECONDARY)
        self.assertEqual(self.table.to_bytes(), self.original)

    def test_three_marker_slots_preserve_every_other_byte(self):
        baseline = clone_wound_offline(self.original, OFFLINE_KEY)
        table = ProjectileInfo.from_bytes(baseline)
        for slot in range(3):
            table = table.with_effect(OFFLINE_KEY, slot, 96)
        marked = table.to_bytes()
        expected = bytearray(baseline)
        for offset in (624181, 624383, 624585):
            struct.pack_into("<H", expected, offset, 96)
        self.assertEqual(marked, bytes(expected))
        self.assertEqual(table.record(OFFLINE_KEY).effect_indices, (96, 96, 96, 65535, 105))
        self.assertEqual(table.effect_name(96), "fx_object_projectile_b__arrow1.action.effect")
        self.assertEqual(verify_wound_clone(self.original, marked, OFFLINE_KEY, marker_index=96)["record_count"], 165)
        with self.assertRaisesRegex(ProjectileInfoError, "Clone differs"):
            verify_wound_clone(self.original, baseline, OFFLINE_KEY, marker_index=96)
        with self.assertRaisesRegex(ProjectileInfoError, "existing effect index"):
            verify_wound_clone(self.original, marked, OFFLINE_KEY, marker_index=0xFFFF)

    def test_verify_rejects_bad_count_preservation_indices_and_truncation(self):
        result = clone_wound_offline(self.original, OFFLINE_KEY)
        for offset, message in (
            (4, "Expected 165"),
            (474120, "Original record bytes changed"),
            (624181, "Clone differs"),
            (628241, "Post-record data changed"),
        ):
            with self.subTest(offset=offset), self.assertRaisesRegex(ProjectileInfoError, message):
                changed = bytearray(result)
                changed[offset] ^= 1
                verify_wound_clone(self.original, bytes(changed), OFFLINE_KEY)
        with self.assertRaisesRegex(ProjectileInfoError, "Invalid append length"):
            verify_wound_clone(self.original, result[:-1], OFFLINE_KEY)
