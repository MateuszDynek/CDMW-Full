"""Qt workspace for browsing and exporting existing Abyss Gear."""

from functools import partial
import os
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QComboBox, QSplitter, QVBoxLayout, QWidget,
)

from cdmw.services.abyss_gear_studio import export_studio_gear, load_abyss_gear_catalogue


class _TaskSignals(QObject):
    finished = Signal(object, str)


class _Task(QRunnable):
    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.signals = _TaskSignals()

    def run(self):
        try:
            self.signals.finished.emit(self.operation(), "")
        except Exception as exc:
            self.signals.finished.emit(None, str(exc) or type(exc).__name__)


class AbyssGearStudio(QWidget):
    def __init__(self, game_folder, parent=None):
        super().__init__(parent)
        self.setObjectName("abyss_gear_studio")
        self._game_folder = game_folder
        self._catalogue = None
        self._task = None
        self._loading = False
        self._load = QPushButton(self.tr("Read game data"))
        self._load.clicked.connect(self._read)
        self._source = QLabel()
        self._source.setWordWrap(True)
        self._search = QLineEdit(placeholderText=self.tr("Search name, StringKey or ID"))
        self._search.textChanged.connect(self._filter)
        self._items = QListWidget()
        self._items.currentItemChanged.connect(self._selected)
        self._details = QLabel()
        self._details.setWordWrap(True)
        self._id = QLineEdit()
        self._string_key = QLineEdit()
        self._name = QLineEdit()
        self._mod_title = QLineEdit(placeholderText=self.tr("Use display name"))
        self._mod_author = QLineEdit(placeholderText=self.tr("Optional"))
        self._mod_version = QLineEdit("1.0.0")
        self._description = QPlainTextEdit()
        self._description.setPlaceholderText(self.tr("Leave blank to copy each donor translation"))
        self._shop = QComboBox()
        self._shop.addItem(self.tr("No shop placement"), False)
        self._format = QComboBox()
        self._format.addItem(self.tr("Legacy Archive — full archive"), "legacy_archive")
        self._format.addItem(self.tr("DMM V3 — record operations"), "dmm_v3")
        self._destination = QLineEdit()
        browse = QPushButton(self.tr("Browse…"))
        browse.clicked.connect(self._choose_destination)
        output = QHBoxLayout()
        output.addWidget(self._destination)
        output.addWidget(browse)
        self._summary = QLabel()
        self._summary.setWordWrap(True)
        self._export = QPushButton(self.tr("Export DMM package"))
        self._export.clicked.connect(self._write)
        self._status = QLabel()
        self._status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._status.setWordWrap(True)

        browser = QWidget()
        browser_layout = QVBoxLayout(browser)
        browser_layout.addWidget(self._search)
        browser_layout.addWidget(self._items)
        self._editor = QWidget()
        form = QFormLayout(self._editor)
        form.addRow(self._details)
        form.addRow(self.tr("New item ID"), self._id)
        form.addRow(self.tr("StringKey"), self._string_key)
        form.addRow(self.tr("Display name"), self._name)
        form.addRow(self.tr("Description"), self._description)
        form.addRow(self.tr("Acquisition"), self._shop)
        form.addRow(self.tr("Export format"), self._format)
        form.addRow(self.tr("Mod title"), self._mod_title)
        form.addRow(self.tr("Mod author"), self._mod_author)
        form.addRow(self.tr("Mod version"), self._mod_version)
        form.addRow(self.tr("Output parent folder"), output)
        form.addRow(self._summary)
        form.addRow(self._export)
        splitter = QSplitter()
        splitter.addWidget(browser)
        splitter.addWidget(self._editor)
        splitter.setStretchFactor(1, 2)
        layout = QVBoxLayout(self)
        layout.addWidget(self._load, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self._source)
        layout.addWidget(splitter)
        layout.addWidget(self._status)
        self._shop.currentIndexChanged.connect(self._update_summary)
        self._format.currentIndexChanged.connect(self._update_summary)
        self._id.textChanged.connect(self._update_summary)
        self._update_controls()

    def _start(self, operation, message):
        self._task = _Task(operation)
        self._task.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._status.setText(message)
        self._update_controls()
        QThreadPool.globalInstance().start(self._task)

    def _read(self):
        folder = self._game_folder().strip() or os.environ.get("CRIMSON_DESERT_DIR", "").strip()
        if not folder:
            self._status.setText(self.tr("Set the game folder in Browse Archives first."))
            return
        self._catalogue = None
        self._items.clear()
        self._source.clear()
        self._loading = True
        self._start(partial(load_abyss_gear_catalogue, Path(folder)), self.tr("Reading game data…"))

    @Slot(object, str)
    def _finished(self, result, error):
        self._task = None
        loading = self._loading
        self._loading = False
        if error:
            self._status.setText(error)
        elif loading:
            self._catalogue = result
            self._source.setText(f"{result.root}\n{result.mount_status}")
            self._shop.clear()
            self._shop.addItem(self.tr("No shop placement"), False)
            if result.shop is not None:
                self._shop.addItem(self.tr("Pailune Black Market (2003)"), True)
            self._filter()
            self._status.setText(self.tr("Loaded %n Abyss Gear record(s).", "", len(result.donors)))
        else:
            package, self._catalogue = result
            self._id.setPlaceholderText(str(self._catalogue.suggested_id))
            self._status.setText(self.tr("DMM package saved to %1").replace("%1", str(package.package_root)))
        self._update_controls()

    def _filter(self):
        self._items.clear()
        if self._catalogue is None:
            return
        query = self._search.text().strip().casefold()
        for item in self._catalogue.donors:
            if any(query in field.casefold() for field in (item.name, item.string_key, str(item.key))):
                row = QListWidgetItem(f"{item.name}  ·  {item.key}", self._items)
                row.setData(Qt.ItemDataRole.UserRole, item)
                row.setToolTip(item.string_key)
        self._items.setCurrentRow(0)

    def _donor(self):
        row = self._items.currentItem()
        return row.data(Qt.ItemDataRole.UserRole) if row else None

    def _selected(self, *_):
        donor = self._donor()
        if donor:
            details = f"{donor.string_key}\nItemType {donor.item_type}  ·  CategoryInfo {donor.category}\n{donor.layer}  ·  {donor.generation}"
            if not donor.exportable:
                details += "\n" + self.tr("This donor is available for inspection only.")
            self._details.setText(details)
            self._id.clear()
            self._id.setPlaceholderText(str(self._catalogue.suggested_id))
            self._string_key.setText(donor.string_key + "_Clone")
            self._name.setText(donor.name + " " + self.tr("Clone"))
            self._description.clear()
            self._description.setPlaceholderText(
                donor.description or self.tr("Leave blank to copy each donor translation"))
        else:
            self._details.clear()
        self._update_controls()

    def _update_controls(self):
        idle = self._task is None
        donor = self._donor()
        self._load.setEnabled(idle)
        self._search.setEnabled(idle and self._catalogue is not None)
        self._items.setEnabled(idle)
        self._editor.setEnabled(idle and donor is not None)
        self._export.setEnabled(idle and donor is not None and donor.exportable)
        self._description.setEnabled(donor is not None and donor.exportable and donor.editable_description)
        self._update_summary()

    def _update_summary(self):
        if self._catalogue is None or self._donor() is None:
            self._summary.clear()
            return
        key = self._id.text().strip() or str(self._catalogue.suggested_id)
        message = self.tr("Add ItemInfo %1 and update %2 language tables.")
        message = message.replace("%1", key).replace("%2", str(len(self._catalogue.localizations)))
        if self._shop.currentData():
            message += " " + self.tr("Append one stock line to shop 2003 through DMM.")
        if self._format.currentData() == "dmm_v3":
            message += " " + self.tr("DMM V3 applies record operations. Other mods can change the donor or reserve the same ID.")
        else:
            message += " " + self.tr("Legacy Archive ships full ItemInfo and PALOC tables. Other mods may override them.")
        self._summary.setText(message)

    def _choose_destination(self):
        directory = QFileDialog.getExistingDirectory(self, self.tr("Choose output parent folder"), self._destination.text())
        if directory:
            self._destination.setText(directory)

    def _write(self):
        donor = self._donor()
        catalogue = self._catalogue
        try:
            key = int(self._id.text().strip()) if self._id.text().strip() else None
        except ValueError:
            self._status.setText(self.tr("Enter a numeric item ID or leave it blank for automatic allocation."))
            return
        directory = self._destination.text().strip()
        string_key = self._string_key.text().strip()
        name = self._name.text().strip()
        if not directory or not string_key or not name:
            self._status.setText(self.tr("Enter a StringKey and display name, and choose an output folder."))
            return
        if any(character in string_key for character in '<>:"/\\|?*') or string_key in (".", "..") or string_key.endswith("."):
            self._status.setText(self.tr("StringKey must also be a valid package folder name."))
            return
        self._start(partial(
            export_studio_gear, catalogue, donor, destination=Path(directory) / string_key,
            string_key=string_key, display_name=name,
            description=self._description.toPlainText() or None,
            preferred_key=key, include_shop=bool(self._shop.currentData()),
            export_mode=self._format.currentData(),
            title=self._mod_title.text().strip(), author=self._mod_author.text().strip(),
            version=self._mod_version.text().strip(),
        ), self.tr("Building and checking the DMM package…"))
