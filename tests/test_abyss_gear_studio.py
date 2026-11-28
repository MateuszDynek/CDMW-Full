"""Offline smoke test for the Abyss Gear Studio vertical workflow."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from cdmw.core.archive_extraction import read_archive_entry_data
from cdmw.core.archive_format import parse_archive_pamt
from cdmw.core.paloc_format import parse_paloc
from cdmw.domain.new_item.allocation import localization_keys
from cdmw.ui.abyss_gear_studio import AbyssGearStudio
from cdmw.ui.shell.compact.registry import compact_tool_spec


@unittest.skipUnless(os.environ.get("CDMW_ABYSS_EXPORT_GAME_ROOT"), "requires the local 3732 install")
class AbyssGearStudioTest(unittest.TestCase):
    def test_async_browse_and_export(self):
        app = QApplication.instance() or QApplication([])
        self.assertEqual(compact_tool_spec("abyss_gear_studio").category, "Assets")
        widget = AbyssGearStudio(lambda: os.environ["CDMW_ABYSS_EXPORT_GAME_ROOT"])
        self.addCleanup(widget.close)
        widget._load.click()
        self.assertFalse(widget._export.isEnabled())
        self.wait_for_task(widget)
        self.assertIsNotNone(widget._catalogue, widget._status.text())
        widget._search.setText("1002509")
        self.assertEqual(widget._items.count(), 1)
        self.assertEqual(widget._donor().string_key, "Item_Skill_AbyssGear_LandMash_LV1")
        widget._search.setText(widget._donor().name)
        self.assertGreaterEqual(widget._items.count(), 1)
        widget._search.setText("item_skill_abyssgear_landmash_lv1")
        self.assertEqual(widget._donor().key, 1002509)
        self.assertTrue(widget._export.isEnabled())
        self.assertEqual(widget._shop.count(), 2)
        self.assertEqual(widget._format.currentData(), "legacy_archive")
        widget._format.setCurrentIndex(1)
        self.assertEqual(widget._format.currentData(), "dmm_v3")
        self.assertIn("record operations", widget._summary.text())
        widget._format.setCurrentIndex(0)

        with TemporaryDirectory() as directory:
            widget._destination.setText(directory)
            widget._string_key.setText("Item_Skill_AbyssGear_LandMash_StudioSmoke")
            widget._name.setText("LandMash Studio Smoke")
            widget._description.setPlainText("Studio smoke test description")
            widget._shop.setCurrentIndex(1)
            widget._id.setText("1002509")
            widget._export.click()
            self.wait_for_task(widget)
            self.assertIn("already used", widget._status.text())
            self.assertFalse(list(Path(directory).iterdir()))
            widget._id.clear()
            allocated = widget._catalogue.suggested_id
            widget._export.click()
            self.wait_for_task(widget)
            output = Path(directory) / widget._string_key.text()
            self.assertTrue((output / "0036" / "0.pamt").is_file(), widget._status.text())
            self.assertTrue((output / "CDMW items - shops and groups.json").is_file())
            entry = next(entry for entry in parse_archive_pamt(output / "0036" / "0.pamt")
                         if entry.path.endswith("/eng/item.paloc"))
            localized = parse_paloc(read_archive_entry_data(entry)[0]).index()
            self.assertIn(allocated, widget._catalogue.used_keys)
            self.assertNotEqual(allocated, widget._catalogue.suggested_id)
            name, description = localization_keys(allocated)
            self.assertEqual(localized[name].text, "LandMash Studio Smoke")
            self.assertEqual(localized[description].text, "Studio smoke test description")
        app.processEvents()

    def wait_for_task(self, widget):
        loop = QEventLoop()
        poll = QTimer()
        poll.setInterval(20)
        poll.timeout.connect(lambda: loop.quit() if widget._task is None else None)
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        poll.start()
        timeout.start(60000)
        loop.exec()
        self.assertIsNone(widget._task, widget._status.text())
