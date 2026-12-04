import hashlib
import os
from pathlib import Path
import struct
import unittest

from cdmw.core import action_chart_binary as chart
from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.archive_format import parse_archive_pamt


NEW_KEY = 0x47455453
NATIVE_KEY = 0x200A817A
PAYLOAD_START = 1269948
PAYLOAD_SIZE = 308
BUFFER_END = 1513488
BUFFER_SIZE_FIELD = 1232792
REFERENCE_FIELD = 498966
EXPECTED_OWNERS = (
    317, 318, 319, 320, 321, 322, 323, 324, 325, 326, 589, 590, 592, 593, 594, 600,
    603, 604, 607, 608, 611, 612, 615, 616, 849,
)


class ProjectileChartSizeTests(unittest.TestCase):
    def test_event_widths_are_selected_by_layout(self):
        newer = struct.pack("<H", 58) + bytes(58) + struct.pack("<H", 102) + bytes(26)
        older = struct.pack("<H", 58) + bytes(62) + struct.pack("<H", 102) + bytes(22)
        for raw, layout_2_06, second_offset in ((newer, True, 60), (older, False, 64)):
            with self.subTest(layout_2_06=layout_2_06):
                span = chart.ChartSpan("synthetic event buffer", 0, len(raw))
                data = chart.walk_frame_events(raw, span, layout_2_06=layout_2_06)
                self.assertEqual([(event.kind, event.offset) for event in data], [(58, 0), (102, second_offset)])
                with self.assertRaises(chart.ActionChartError):
                    chart.walk_frame_events(raw, span, layout_2_06=not layout_2_06)


class ProjectileWeaponChartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = os.environ.get("CDMW_PAAC_TEST_GAME")
        if not root:
            raise unittest.SkipTest("Set CDMW_PAAC_TEST_GAME for the installed reference charts")
        wanted = {f"{name}_upper.paac" for name in ("sword", "twohandsword", "dualweapon")}
        cls.files = {
            entry.basename: read_archive_entry_data(entry)[0]
            for entry in parse_archive_pamt(Path(root) / "0010" / "0.pamt")
            if entry.basename in wanted
            and "upperaction/1_pc/1_phm/" in entry.path.replace("\\", "/").lower()
        }
        cls.native = cls.files["sword_upper.paac"]
        cls.parsed = chart.decode_projectile_chart(cls.native)

    def test_weapon_corpus_roundtrips(self):
        self.assertEqual(len(self.files), 3)
        self.assertEqual(hashlib.sha256(self.native).hexdigest(),
                         "82ca235275c8d791b93281ddf1465482470f0bcd4067a538047462015cc99616")
        for file, original in self.files.items():
            with self.subTest(file=file):
                self.assertEqual(chart.roundtrip_projectile_chart(original), original)

    def test_same_key_is_a_no_op_even_when_shared(self):
        self.assertEqual(chart.retarget_projectile_event(self.native, 589, 51, NATIVE_KEY), self.native)

    def test_explicit_shared_edit_only_changes_the_key(self):
        result = chart.retarget_projectile_event(self.native, 589, 51, NEW_KEY, isolate=False)
        self.assertEqual(
            result, self.native[:PAYLOAD_START + 12] + struct.pack("<I", NEW_KEY) + self.native[PAYLOAD_START + 16:]
        )
        after = chart.decode_projectile_chart(result)
        self.assertEqual(after, self.parsed)
        self.assertEqual(chart.event_users(after, after.animations[589].events[51]), EXPECTED_OWNERS)

    def test_copy_retargets_one_reference_and_keeps_donor_and_suffix(self):
        result = chart.retarget_projectile_event(self.native, 589, 51, NEW_KEY)
        self.assertEqual(len(result), len(self.native) + PAYLOAD_SIZE)
        head = bytearray(result[:BUFFER_END])
        struct.pack_into("<I", head, REFERENCE_FIELD, 9288)
        struct.pack_into("<I", head, BUFFER_SIZE_FIELD, 280692)
        self.assertEqual(bytes(head), self.native[:BUFFER_END])
        self.assertEqual(result[BUFFER_END + PAYLOAD_SIZE:], self.native[BUFFER_END:])
        original_event = self.native[PAYLOAD_START:PAYLOAD_START + PAYLOAD_SIZE]
        copied_event = result[BUFFER_END:BUFFER_END + PAYLOAD_SIZE]
        self.assertEqual(copied_event, original_event[:12] + struct.pack("<I", NEW_KEY) + original_event[16:])
        after = chart.decode_projectile_chart(result)
        self.assertEqual(chart.event_users(after, after.animations[589].events[51]), (589,))
        donor = after.animations[317].events[53]
        self.assertEqual(chart.event_users(after, donor), tuple(i for i in EXPECTED_OWNERS if i != 589))
        self.assertEqual(chart.roundtrip_projectile_chart(result), result)

    def test_rejects_invalid_field_and_event_type(self):
        child = next(i for i, ref in enumerate(self.parsed.animations[589].events)
                     if chart.frame_event_at(self.parsed, self.native, ref).kind != 7)
        with self.assertRaisesRegex(chart.ActionChartError, "unsigned 32-bit"):
            chart.retarget_projectile_event(self.native, 589, 51, -1)
        with self.assertRaisesRegex(chart.ActionChartError, "not Projectile"):
            chart.retarget_projectile_event(self.native, 589, child, NEW_KEY)
        with self.assertRaisesRegex(chart.ActionChartError, "no frame event"):
            chart.retarget_projectile_event(self.native, 589, -1, NEW_KEY)

    def test_rejects_unqualified_buffer_and_truncated_chart(self):
        unknown = self.native[:PAYLOAD_START] + b"\xFE\xFF" + self.native[PAYLOAD_START + 2:]
        with self.assertRaisesRegex(chart.ActionChartError, "unqualified frame event buffer"):
            chart.retarget_projectile_event(unknown, 589, 51, NEW_KEY)
        with self.assertRaises(chart.ActionChartError):
            chart.retarget_projectile_event(self.native[:-1], 589, 51, NEW_KEY)

    def test_rejects_legacy_section_layout_and_out_of_range_condition(self):
        start = next(span.offset for span in self.parsed.spans if span.name == "CountInfo")
        legacy = self.native[:start] + bytes(22) + self.native[start:]
        self.assertEqual(chart.decode_action_chart(legacy).array_layout, "2.05")
        with self.assertRaises(chart.ActionChartError):
            chart.retarget_projectile_event(legacy, 589, 51, NEW_KEY)
        invalid = self.native[:PAYLOAD_START + 2] + b"\xFF\xFF" + self.native[PAYLOAD_START + 4:]
        with self.assertRaisesRegex(chart.ActionChartError, "condition span"):
            chart.retarget_projectile_event(invalid, 589, 51, NEW_KEY)

    def test_append_wound_family_preserves_payload_prefix_and_schedule(self):
        original = self.files["twohandsword_upper.paac"]
        native = chart.decode_projectile_chart(original)
        source = (89, 90, 91, 93, 94, 95)
        edited = chart.clone_wound_projectile_events(original, 1245, source,
            source_token=0x5DAB7783, target_token=0x47545320)
        self.assertEqual(edited, chart.roundtrip_projectile_chart(edited))
        self.assertEqual(len(edited) - len(original), 2042)
        decoded = chart.decode_projectile_chart(edited)
        after = decoded.animations[1245].events
        before = native.animations[1245].events
        self.assertEqual(tuple(ref.begin for ref in after), tuple(sorted(ref.begin for ref in after)))
        self.assertEqual(len(after), len(before) + 6)
        old = native.frame_event_buffer
        new = decoded.frame_event_buffer
        self.assertEqual(original[old.offset:old.offset + old.size], edited[new.offset:new.offset + old.size])
        for index, new_ref in zip(source, after[96:102], strict=True):
            old_ref = before[index]
            self.assertEqual((new_ref.begin, new_ref.end, new_ref.condition),
                             (old_ref.begin, old_ref.end, old_ref.condition))
            self.assertEqual(chart.event_users(decoded, new_ref), (1245,))
        self.assertEqual(len(chart.walk_chart_frame_events(decoded, edited)),
                         len(chart.walk_chart_frame_events(native, original)) + 6)

    def test_append_wound_family_rejects_wrong_source_and_repeat(self):
        original = self.files["twohandsword_upper.paac"]
        source = (89, 90, 91, 93, 94, 95)
        tokens = dict(source_token=0x5DAB7783, target_token=0x47545320)
        with self.assertRaisesRegex(chart.ActionChartError, "distinct"):
            chart.clone_wound_projectile_events(original, 1245, (89,) * 6, **tokens)
        with self.assertRaisesRegex(chart.ActionChartError, "not Projectile"):
            chart.clone_wound_projectile_events(original, 1245, (89, 90, 91, 92, 93, 94), **tokens)
        with self.assertRaises(chart.ActionChartError):
            chart.clone_wound_projectile_events(original[:-1], 1245, source, **tokens)
        candidate = chart.clone_wound_projectile_events(original, 1245, source, **tokens)
        with self.assertRaisesRegex(chart.ActionChartError, "already has a condition"):
            chart.clone_wound_projectile_events(candidate, 1245, source, **tokens)

    def test_append_wound_family_rejects_invalid_condition_graph(self):
        original = self.files["twohandsword_upper.paac"]
        native = chart.decode_projectile_chart(original)
        spans = {span.name: span for span in native.spans}
        source = (89, 90, 91, 93, 94, 95)
        tokens = dict(source_token=0x5DAB7783, target_token=0x47545320)
        bad = bytearray(original)
        struct.pack_into("<H", bad, spans["conditionInstanceArray indices"].offset, 0xFFFF)
        with self.assertRaisesRegex(chart.ActionChartError, "outside the bytecode"):
            chart.clone_wound_projectile_events(bad, 1245, source, **tokens)
        bad = bytearray(original)
        struct.pack_into("<I", bad, spans["conditionInstanceArray bytecode"].offset + 4 * 1199, 0xABCDEF12)
        with self.assertRaisesRegex(chart.ActionChartError, "Unsupported Wound condition term"):
            chart.clone_wound_projectile_events(bad, 1245, source, **tokens)
