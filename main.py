"""TubeSage — a friendly Windows GUI for yt-dlp, oriented at YTDLnis.

Tabs: Download | Queue | History | Settings
Error Doctor: hybrid error helper (auto Telegram+GitHub search, optional
deep search via a visible CLI agent, feedback-based knowledge base).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

from PySide6.QtCore import (QByteArray, QObject, QPoint, QSize, Qt, QThread,
                            QTimer, QUrl, Signal, QDate)
from PySide6.QtGui import (QBrush, QColor, QFont, QGradient, QIcon,
                           QLinearGradient, QPainter, QPen, QPixmap, QPolygon)
from PySide6.QtNetwork import (QNetworkAccessManager, QNetworkReply,
                               QNetworkRequest)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog,
    QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit,
    QPushButton, QStackedWidget, QTabWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget, QDateEdit,
    QHeaderView, QDoubleSpinBox, QTimeEdit, QSpinBox, QSizePolicy)
from PySide6.QtWidgets import QScrollArea

from app_paths import DATA_DIR
import downloader
import app_updater
import error_doctor
import knowledge
import ytdlp_manager as mgr
import twitch_archive
import twitch_api
from downloader import DownloadWorker, Job, MetaWorker
from twitch_archive import (ArchiveDiagnosticsWorker, ArchiveDownloadWorker,
                            LocalVodImportWorker, VodSearchWorker)

# file types the "watch now" folder-scan considers playable
MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".mp3",
              ".m4a", ".opus", ".ogg", ".wav", ".flac"}
ARCHIVE_PROGRESS_ROLE = Qt.UserRole + 2
ARCHIVE_BASE_TOOLTIP_ROLE = Qt.UserRole + 3
from error_doctor import extract_signature
from agent_launcher import detect_cli, launch_deep_search

SETTINGS_FILE = DATA_DIR / "settings.json"

DEFAULT_SETTINGS = {
    "output_dir": str(downloader.DEFAULT_OUTPUT),
    "cli_agent": "auto",
    "tg_group": error_doctor.DEFAULT_GROUP,
    "tg_topic": error_doctor.DEFAULT_TOPIC,
    "preset": "Best quality",
    "download_speed_limit_kbs": 0,
    "history": [],          # [{title, filepath, when}]
}


def load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return s


def save_settings(s: dict) -> None:
    SETTINGS_FILE.write_text(json.dumps(s, indent=2, ensure_ascii=False),
                             encoding="utf-8")


SETTINGS = load_settings()


# ----------------------------------------------------------- thumbnails ----
THUMB_CACHE = DATA_DIR / "thumb_cache"


def video_id_from_url(url: str) -> str:
    """Extract the video id from a YouTube-ish URL ('[id]' naming source)."""
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{6,})", url or "")
    return m.group(1) if m else ""


def video_id_from_path(path: str) -> str:
    """Extract the video id yt-dlp appended as '[id]' to a filename."""
    m = re.search(r"\[([\w-]{6,})\]", Path(path or "").name)
    return m.group(1) if m else ""


def placeholder_pixmap(w: int = 320, h: int = 180) -> QPixmap:
    """Dark frame with a play triangle — shown until a thumbnail loads."""
    pm = QPixmap(w, h)
    pm.fill(QColor("#1e1e1e"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("#3a3a3a"), 2))
    p.drawRoundedRect(4, 4, w - 8, h - 8, 10, 10)
    s = h // 4
    x, y = w // 2 - s // 2, h // 2 - s // 2
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#5a5a5a"))
    p.drawPolygon(QPolygon([QPoint(x, y), QPoint(x, y + s),
                            QPoint(x + s, y + s // 2)]))
    p.end()
    return pm


class ThumbCache(QObject):
    """Video thumbnails for the grid views.

    Loads https://i.ytimg.com/vi/<id>/mqdefault.jpg asynchronously via
    QtNetwork, with an in-memory dict and an on-disk cache folder so
    previously seen videos render instantly and offline.
    Non-YouTube ids (or offline machines) get a placeholder pixmap.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.mem: dict[str, QPixmap] = {}
        self._ph: QPixmap | None = None
        self.nam = QNetworkAccessManager(self)
        try:
            THUMB_CACHE.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def placeholder(self) -> QPixmap:
        if self._ph is None:
            self._ph = placeholder_pixmap()
        return self._ph

    def get(self, vid: str, cb) -> None:
        """Call cb(QPixmap) with the thumbnail for vid (async for fetches)."""
        if not vid:
            cb(self.placeholder())
            return
        pm = self.mem.get(vid)
        if pm is not None:
            cb(pm)
            return
        f = THUMB_CACHE / f"{vid}.jpg"
        if f.exists():
            pm = QPixmap(str(f))
            if not pm.isNull():
                self.mem[vid] = pm
                cb(pm)
                return
            try:
                f.unlink()
            except OSError:
                pass
        reply = self.nam.get(QNetworkRequest(
            QUrl(f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg")))
        reply.finished.connect(lambda _=False, r=reply: self._done(r, vid, cb))

    def _done(self, reply: QNetworkReply, vid: str, cb) -> None:
        ok = reply.error() == QNetworkReply.NetworkError.NoError
        data = bytes(reply.readAll())
        reply.deleteLater()
        pm = QPixmap()
        if ok and data:
            pm.loadFromData(data)
        if not pm.isNull():
            try:
                (THUMB_CACHE / f"{vid}.jpg").write_bytes(data)
            except OSError:
                pass
        else:
            pm = self.placeholder()
        self.mem[vid] = pm
        cb(pm)


# ------------------------------------------------------------ bootstrap ----
class BootstrapWorker(QThread):
    """First-run: download yt-dlp.exe (and optionally ffmpeg)."""
    step = Signal(str)
    done = Signal(bool, str)

    def __init__(self, with_ffmpeg: bool = False, parent=None):
        super().__init__(parent)
        self.with_ffmpeg = with_ffmpeg

    def run(self):
        try:
            self.step.emit("Downloading yt-dlp.exe …")
            mgr.install_ytdlp()
            self.step.emit(f"yt-dlp ready ({mgr.ytdlp_version()})")
            if self.with_ffmpeg:
                self.step.emit("Downloading ffmpeg (≈90 MB) …")
                mgr.install_ffmpeg()
                self.step.emit("ffmpeg ready")
            self.done.emit(True, "Setup complete.")
        except Exception as exc:
            self.done.emit(False, f"Setup failed: {exc}")


class AutoSearchWorker(QThread):
    """Runs the Telegram+GitHub auto search off the UI thread."""
    progress = Signal(str)
    finished_search = Signal(object)   # error_doctor.DoctorReport

    def __init__(self, error_text: str, group: str, topic: str, parent=None):
        super().__init__(parent)
        self.error_text = error_text
        self.group = group
        self.topic = topic

    def run(self):
        try:
            error_doctor.DEFAULT_GROUP = self.group
            error_doctor.DEFAULT_TOPIC = self.topic
            report = error_doctor.run_auto_search(
                self.error_text,
                progress_cb=lambda msg: self.progress.emit(msg))
        except Exception as exc:
            report = error_doctor.DoctorReport(
                error_text=self.error_text,
                signature=extract_signature(self.error_text),
                results=[error_doctor.SearchResult(
                    "github", "Search crashed", str(exc))])
        self.finished_search.emit(report)



# ------------------------------------------------------- error doctor ----
class ErrorDoctorDialog(QDialog):
    """Hybrid error helper: KB -> auto search -> CLI agent -> feedback."""

    def __init__(self, error_text: str, yt_command: str, parent=None):
        super().__init__(parent)
        self.error_text = error_text
        self.yt_command = yt_command
        self.signature = extract_signature(error_text)
        self.report: error_doctor.DoctorReport | None = None
        self.worker: AutoSearchWorker | None = None
        self.current_entry: dict | None = None

        self.setWindowTitle("TubeSage Error Doctor")
        self.resize(860, 640)
        lay = QVBoxLayout(self)

        head = QLabel("🩺 Error Doctor — find out what went wrong and how to fix it")
        head.setStyleSheet("font-size: 16px; font-weight: bold;")
        lay.addWidget(head)

        err_box = QPlainTextEdit()
        err_box.setPlainText(error_text[-2500:])
        err_box.setReadOnly(True)
        err_box.setMaximumHeight(110)
        err_box.setFont(QFont("Consolas", 9))
        lay.addWidget(QLabel("Error output:"))
        lay.addWidget(err_box)

        # KB matches
        self.kb_list = QListWidget()
        self.kb_list.setMaximumHeight(150)
        lay.addWidget(QLabel("Known solutions (community-confirmed first):"))
        lay.addWidget(self.kb_list)
        self.kb_list.itemDoubleClicked.connect(self._show_kb_solution)

        # search results
        self.results_list = QListWidget()
        self.results_list.itemDoubleClicked.connect(self._open_result)
        lay.addWidget(QLabel("Telegram (YTDLNIS group) + yt-dlp GitHub results — double-click to open:"))
        lay.addWidget(self.results_list)

        self.status = QLabel("Ready.")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)

        btns = QHBoxLayout()
        self.btn_search = QPushButton("🔍 Find a fix (Telegram + GitHub)")
        self.btn_search.clicked.connect(self.run_auto_search)
        self.btn_deep = QPushButton("🤖 Deep Search (opens AI CLI)")
        self.btn_deep.clicked.connect(self.deep_search)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.reject)
        btns.addWidget(self.btn_search)
        btns.addWidget(self.btn_deep)
        btns.addStretch(1)
        btns.addWidget(btn_close)
        lay.addLayout(btns)

        # feedback buttons for the currently shown solution
        fb_row = QHBoxLayout()
        self.btn_worked = QPushButton("✅ This fixed it")
        self.btn_failed = QPushButton("❌ Didn't help")
        self.btn_worked.clicked.connect(lambda: self._feedback(True))
        self.btn_failed.clicked.connect(lambda: self._feedback(False))
        fb_row.addWidget(self.btn_worked)
        fb_row.addWidget(self.btn_failed)
        fb_row.addStretch(1)
        lay.addLayout(fb_row)

        # poll for solutions written by the CLI agent
        self.poll = QTimer(self)
        self.poll.timeout.connect(self._import_pending)
        self.poll.start(3000)

        self._load_kb()
        self.run_auto_search()   # hybrid: auto search always runs first


    # ---------------------------------------------------------- KB -----
    def _load_kb(self):
        self.kb_list.clear()
        matches = knowledge.find_matches(self.error_text, self.signature)
        self.current_entry = None
        if not matches:
            QListWidgetItem("No known solution for this error yet.", self.kb_list)
            return
        for m in matches[:5]:
            badge = {"confirmed": "✅ confirmed", "rejected": "❌ rejected",
                     "new": "new"}.get(m["status"], m["status"])
            QListWidgetItem(
                f"[{badge}] (match {int(m['score']*100)}%, worked {m['worked']}×) "
                f"{m['signature'][:90]}  —  double-click to view",
                self.kb_list)
        self.current_entry = matches[0]
        self._show_kb_solution(self.kb_list.item(0))

    def _show_kb_solution(self, item):
        matches = knowledge.find_matches(self.error_text, self.signature)
        if not matches:
            return
        idx = self.kb_list.row(item)
        if 0 <= idx < len(matches):
            self.current_entry = matches[idx]
            self.status.setText(
                f"💡 Solution (source: {matches[idx]['source']}):\n\n"
                + matches[idx]["solution_md"][:2000])

    def _feedback(self, worked: bool):
        if not self.current_entry:
            QMessageBox.information(self, "Error Doctor",
                                    "No solution to rate yet.")
            return
        if worked:
            knowledge.mark_worked(self.current_entry["id"])
            self.status.setText("🎉 Great! Saved as a confirmed fix — it will "
                                "be offered first next time.")
        else:
            knowledge.mark_failed(self.current_entry["id"])
            self.status.setText("Noted. Try the Deep Search for a thorough "
                                "step-by-step investigation.")

    # -------------------------------------------------- auto search -----
    def run_auto_search(self):
        self.btn_search.setEnabled(False)
        self.results_list.clear()
        self.status.setText("Searching YTDLNIS Telegram group and yt-dlp GitHub issues …")
        self.worker = AutoSearchWorker(self.error_text,
                                       SETTINGS.get("tg_group", "YTDLNIS"),
                                       SETTINGS.get("tg_topic", "general"))
        self.worker.progress.connect(self.status.setText)
        self.worker.finished_search.connect(self._search_done)
        self.worker.start()

    def _search_done(self, report):
        self.report = report
        self.btn_search.setEnabled(True)
        self.results_list.clear()
        if report.queries:
            QListWidgetItem(f"Search queries used: {' | '.join(report.queries)}",
                            self.results_list)
        for r in report.results[:40]:
            icon = "💬" if r.source == "telegram" else "🐙"
            item = QListWidgetItem(f"{icon} {r.title}\n    {r.body[:180]}")
            item.setData(Qt.UserRole, r.url)
            self.results_list.addItem(item)
        self.status.setText(
            "Double-click a result to open it, or use Deep Search for a "
            "guided, thorough answer. If the AI agent writes a fix, it "
            "appears in 'Known solutions' automatically.")

    def _open_result(self, item):
        url = item.data(Qt.UserRole)
        if url:
            webbrowser.open(url)

    # -------------------------------------------------- deep search -----
    def deep_search(self):
        ok, msg = launch_deep_search(
            self.error_text, self.yt_command, self.signature,
            SETTINGS.get("cli_agent", "auto"))
        if ok:
            self.status.setText("🤖 " + msg)
        else:
            QMessageBox.warning(self, "Deep Search", msg)

    def _import_pending(self):
        try:
            imported = knowledge.import_pending()
        except Exception:
            return
        if imported:
            self._load_kb()
            self.status.setText("🤖 The AI agent finished and its solution was "
                                "imported — see 'Known solutions' above. Try the "
                                "fix, then rate it with ✅/❌.")



# ---------------------------------------------------------- main window ----
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("TubeSage — download anything with yt-dlp")
        self.resize(900, 620)
        self.jobs: dict[str, Job] = {}
        self.workers: dict[str, DownloadWorker] = {}
        self.rows: dict[str, QTreeWidgetItem] = {}
        self.grid_items: dict[str, QListWidgetItem] = {}
        self.thumbs = ThumbCache(self)
        self.bootstrap: BootstrapWorker | None = None
        self.meta_worker: MetaWorker | None = None
        self.archive_search: VodSearchWorker | None = None
        self.archive_worker: ArchiveDownloadWorker | None = None
        self.archive_diagnostics_worker: ArchiveDiagnosticsWorker | None = None
        self.archive_import_worker: LocalVodImportWorker | None = None
        self.archive_import_button: QPushButton | None = None
        self._archive_imported_count = 0
        self._archive_import_failed_count = 0
        self.twitch_auth_worker: twitch_api.DeviceAuthorizationWorker | None = None
        self.twitch_metadata_worker: twitch_api.VideoMetadataWorker | None = None
        self.update_worker: app_updater.UpdateWorker | None = None
        self._resume_after_pause = False
        self._speed_restart_jobs: set[str] = set()
        self._archive_manual_priority: dict | None = None
        self._archive_restart_pending: dict | None = None
        self._archive_checkpoint_times: dict[tuple[str, int, int], float] = {}
        self.archive_timer = QTimer(self)
        self.archive_timer.setInterval(30_000)
        self.archive_timer.timeout.connect(self._archive_tick)
        self.archive_scan_timer = QTimer(self)
        self.archive_scan_timer.setInterval(60 * 60 * 1000)
        self.archive_scan_timer.timeout.connect(self._archive_search)

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.tabs.addTab(self._build_download_tab(), "⬇ Download")
        self.tabs.addTab(self._build_queue_tab(), "📥 Queue")
        self.tabs.addTab(self._build_history_tab(), "🕘 History")
        settings_tab = self._build_settings_tab()
        self.tabs.addTab(self._build_twitch_archive_tab(), "📺 Twitch Archive")
        self.tabs.addTab(settings_tab, "⚙ Settings")
        self._restore_archive_controls()
        self._refresh_archive_table()
        self.archive_timer.start()
        if SETTINGS.get("twitch_archive", {}).get("auto_refresh", True):
            self.archive_scan_timer.start()
            if SETTINGS.get("twitch_archive", {}).get("streamer"):
                QTimer.singleShot(1500, self._archive_search)

        self.statusBar().showMessage("Ready.")
        if not mgr.ytdlp_available():
            self._bootstrap(False)
        elif not mgr.ffmpeg_available():
            self.statusBar().showMessage(
                "Tip: install ffmpeg (Settings) for merging high-quality video+audio.")

    # ------------------------------------------------------ download ----
    def _build_download_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        url_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("Paste a video / playlist / audio URL here …")
        btn_fetch = QPushButton("Preview")
        btn_fetch.clicked.connect(self.fetch_meta)
        btn_paste = QPushButton("Paste")
        btn_paste.clicked.connect(lambda: self.url_edit.paste())
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(btn_paste)
        url_row.addWidget(btn_fetch)
        lay.addLayout(url_row)

        self.meta_label = QLabel("")
        self.meta_label.setWordWrap(True)
        lay.addWidget(self.meta_label)

        form = QFormLayout()
        self.preset_combo = QComboBox()
        self.preset_combo.addItems([p[0] for p in downloader.PRESETS])
        self.preset_combo.setCurrentText(SETTINGS.get("preset", "Best quality"))
        form.addRow("Quality / format:", self.preset_combo)

        self.out_edit = QLineEdit(SETTINGS.get("output_dir", ""))
        btn_out = QPushButton("…")
        btn_out.clicked.connect(self._pick_out)
        out_row = QHBoxLayout()
        out_row.addWidget(self.out_edit, 1)
        out_row.addWidget(btn_out)
        form.addRow("Save to:", out_row)

        self.cookies_edit = QLineEdit(SETTINGS.get("cookies_file", ""))
        self.cookies_edit.setPlaceholderText("optional — cookies.txt for age-restricted / bot-checked videos")
        btn_ck = QPushButton("…")
        btn_ck.clicked.connect(self._pick_cookies)
        ck_row = QHBoxLayout()
        ck_row.addWidget(self.cookies_edit, 1)
        ck_row.addWidget(btn_ck)
        form.addRow("Cookies:", ck_row)

        self.extra_edit = QLineEdit(SETTINGS.get("extra_args", ""))
        self.extra_edit.setPlaceholderText("extra yt-dlp arguments (advanced), e.g. --proxy http://…")
        form.addRow("Extra args:", self.extra_edit)
        lay.addLayout(form)

        checks = QHBoxLayout()
        self.chk_playlist = QCheckBox("Whole playlist")
        self.chk_subs = QCheckBox("Subtitles")
        self.chk_thumb = QCheckBox("Thumbnail"); self.chk_thumb.setChecked(True)
        self.chk_meta = QCheckBox("Metadata"); self.chk_meta.setChecked(True)
        self.chk_sb = QCheckBox("Skip sponsors (SponsorBlock)")
        for c in (self.chk_playlist, self.chk_subs, self.chk_thumb,
                  self.chk_meta, self.chk_sb):
            checks.addWidget(c)
        lay.addLayout(checks)

        # dream features
        dream = QHBoxLayout()
        self.chk_watch = QCheckBox("👀 Watch while downloading")
        self.chk_watch.setChecked(bool(SETTINGS.get("watch_while", False)))
        self.chk_watch.setToolTip(
            "Start watching the video while it is still downloading.\n"
            "Uses single-file (progressive) formats when available so the file\n"
            "grows as you watch. Best with VLC/mpv; the download continues in\n"
            "the background no matter what.")
        self.chk_resume = QCheckBox("🔁 Continue failed downloads (reuse partial files)")
        self.chk_resume.setChecked(bool(SETTINGS.get("resume", False)))
        self.chk_resume.setToolTip(
            "If a download errors out, Retry reuses what was already on disk\n"
            "instead of starting over. Also grabs livestreams from the start\n"
            "(--live-from-start). Same folder + same quality = resume.")
        dream.addWidget(self.chk_watch)
        dream.addWidget(self.chk_resume)
        dream.addStretch(1)
        lay.addLayout(dream)

        dl_row = QHBoxLayout()
        btn_dl = QPushButton("⬇ Download")
        btn_dl.setStyleSheet("font-weight: bold; padding: 8px 24px;")
        btn_dl.clicked.connect(self.start_download)
        btn_doc = QPushButton("🩺 Error Doctor…")
        btn_doc.clicked.connect(lambda: self.open_doctor("", ""))
        dl_row.addWidget(btn_dl)
        dl_row.addWidget(btn_doc)
        dl_row.addStretch(1)
        lay.addLayout(dl_row)
        lay.addStretch(1)
        return w


    def _pick_out(self):
        d = QFileDialog.getExistingDirectory(self, "Choose output folder",
                                             self.out_edit.text())
        if d:
            self.out_edit.setText(d)

    def _pick_cookies(self):
        f, _ = QFileDialog.getOpenFileName(self, "Choose cookies.txt",
                                           "", "cookies.txt (*.txt);;All files (*)")
        if f:
            self.cookies_edit.setText(f)

    def fetch_meta(self):
        url = self.url_edit.text().strip()
        if not url:
            return
        self.meta_label.setText("Fetching info …")
        self.meta_worker = MetaWorker(url)
        self.meta_worker.got_meta.connect(self._meta_ok)
        self.meta_worker.meta_error.connect(self._meta_fail)
        self.meta_worker.start()

    def _meta_ok(self, info: dict):
        dur = info.get("duration") or 0
        m, s = divmod(int(dur), 60)
        self.meta_label.setText(
            f"🎬 {info.get('title', '?')}   ·   {info.get('uploader', '?')}"
            + (f"   ·   {m}:{s:02d}" if dur else ""))

    def _meta_fail(self, err: str):
        self.meta_label.setText("⚠ Could not fetch info — see Error Doctor.")
        self.open_doctor(err, "")

    def start_download(self):
        url = self.url_edit.text().strip()
        if not url:
            QMessageBox.information(self, "TubeSage", "Paste a URL first.")
            return
        job = Job(
            url=url,
            preset=self.preset_combo.currentText(),
            output_dir=self.out_edit.text().strip() or str(downloader.DEFAULT_OUTPUT),
            speed_limit_kbs=int(SETTINGS.get("download_speed_limit_kbs", 0)),
            playlist=self.chk_playlist.isChecked(),
            subtitles=self.chk_subs.isChecked(),
            embed_thumbnail=self.chk_thumb.isChecked(),
            embed_metadata=self.chk_meta.isChecked(),
            sponsorblock=self.chk_sb.isChecked(),
            cookies_file=self.cookies_edit.text().strip(),
            extra_args=self.extra_edit.text().strip(),
            watch_while=self.chk_watch.isChecked(),
            resume=self.chk_resume.isChecked(),
            title=url,
        )
        SETTINGS["watch_while"] = job.watch_while
        SETTINGS["resume"] = job.resume
        save_settings(SETTINGS)
        self._enqueue(job)
        self.tabs.setCurrentIndex(1)   # show queue


    # --------------------------------------------------------- queue ----
    def _build_queue_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.queue_stack = QStackedWidget()
        self.queue_tree = QTreeWidget()
        self.queue_tree.setHeaderLabels(
            ["Video", "Progress", "Speed", "ETA", "Status"])
        self.queue_tree.setRootIsDecorated(False)
        self.queue_tree.setColumnWidth(0, 340)
        self.queue_tree.itemDoubleClicked.connect(self._queue_double)
        self.queue_grid = QListWidget()
        self.queue_grid.setViewMode(QListWidget.IconMode)
        self.queue_grid.setIconSize(QSize(160, 90))
        self.queue_grid.setGridSize(QSize(184, 190))
        self.queue_grid.setResizeMode(QListWidget.Adjust)
        self.queue_grid.setMovement(QListWidget.Static)
        self.queue_grid.setWordWrap(True)
        self.queue_grid.setTextElideMode(Qt.ElideNone)
        self.queue_grid.itemDoubleClicked.connect(self._grid_double)
        self.queue_stack.addWidget(self.queue_tree)     # index 0: list view
        self.queue_stack.addWidget(self.queue_grid)     # index 1: thumbnails
        lay.addWidget(self.queue_stack)
        btns = QHBoxLayout()
        for label, cb in (
                ("❌ Cancel selected", self._cancel_selected),
                ("🔁 Retry selected", self._retry_selected),
                ("▶ Watch now", self._watch_selected),
                ("🩺 Find a fix (error)", self._fix_selected),
                ("📁 Open output folder", self._open_out_dir)):
            b = QPushButton(label)
            b.clicked.connect(cb)
            btns.addWidget(b)
        self.btn_queue_view = QPushButton()
        self.btn_queue_view.clicked.connect(self._toggle_queue_view)
        btns.addStretch(1)
        btns.addWidget(self.btn_queue_view)
        lay.addLayout(btns)
        self._set_queue_view(SETTINGS.get("queue_view") == "thumbs")
        return w

    def _set_queue_view(self, thumbs: bool):
        self.queue_stack.setCurrentIndex(1 if thumbs else 0)
        self.btn_queue_view.setText("☰ List" if thumbs else "▦ Thumbnails")
        self.btn_queue_view.setToolTip(
            "Switch between the list view and YTDLnis-style thumbnail cards.")
        SETTINGS["queue_view"] = "thumbs" if thumbs else "list"
        save_settings(SETTINGS)

    def _toggle_queue_view(self):
        self._set_queue_view(self.queue_stack.currentIndex() == 0)

    # -- thumbnail card helpers ------------------------------------------
    def _grid_status(self, job: Job) -> str:
        if job.state == "downloading":
            return f"{job.pct:.0f} % · {job.speed or '…'} · ETA {job.eta or '?'}"
        if job.state == "finished":
            return "finished ✔"
        if job.state == "error":
            return "ERROR — double-click for the Error Doctor"
        return job.state

    def _grid_sync(self, jid: str):
        """Keep a job's thumbnail card (title + status) up to date."""
        job = self.jobs.get(jid)
        item = self.grid_items.get(jid)
        if not job or not item:
            return
        item.setText(f"{job.title or job.url}\n{self._grid_status(job)}")
        item.setToolTip(f"{job.title}\n{job.url}\n→ {job.output_dir}")

    def _load_grid_thumb(self, jid: str):
        job = self.jobs.get(jid)
        if not job:
            return
        vid = video_id_from_url(job.url)
        self.thumbs.get(
            vid, lambda pm, jid=jid: self._grid_icon(jid, pm))

    def _grid_icon(self, jid: str, pm: QPixmap):
        item = self.grid_items.get(jid)
        if item is not None:
            item.setIcon(QIcon(pm))

    def _jid_by_grid(self, item: QListWidgetItem) -> str | None:
        for jid, it in self.grid_items.items():
            if it is item:
                return jid
        return None

    def _grid_double(self, item: QListWidgetItem):
        jid = self._jid_by_grid(item)
        job = self.jobs.get(jid) if jid else None
        if not job:
            return
        if job.state == "error":
            self.open_doctor(job.error_text, job.command)
        elif job.state in ("finished", "downloading"):
            self._open_watch(job)

    def _enqueue(self, job: Job):
        self.jobs[job.id] = job
        row = self.rows.get(job.id)
        if row is None:
            row = QTreeWidgetItem([job.title, "0 %", "", "", "queued"])
            self.queue_tree.insertTopLevelItem(0, row)
            self.rows[job.id] = row
        else:                       # retried job: reuse its existing row
            row.setText(1, "0 %")
            row.setText(2, "")
            row.setText(3, "")
            row.setText(4, "queued")
        gi = self.grid_items.get(job.id)
        if gi is None:
            gi = QListWidgetItem()
            gi.setSizeHint(QSize(184, 190))
            gi.setIcon(QIcon(self.thumbs.placeholder()))
            self.queue_grid.insertItem(0, gi)
            self.grid_items[job.id] = gi
            self._load_grid_thumb(job.id)
        self._grid_sync(job.id)
        worker = DownloadWorker(job)
        self.workers[job.id] = worker
        worker.progress.connect(self._on_progress)
        worker.state_changed.connect(self._on_state)
        worker.failed.connect(self._on_failed)
        worker.finished_ok.connect(self._on_finished)
        worker.start()
        self._refresh_speed_limit_status()

    def _on_progress(self, jid: str, pct: float, speed: str, eta: str):
        row = self.rows.get(jid)
        if row:
            row.setText(1, f"{pct:.1f} %")
            row.setText(2, speed)
            row.setText(3, eta)
        self._grid_sync(jid)
        job = self.jobs.get(jid)
        if job and job.watch_while and not job.watch_opened \
                and pct >= 2.0 and job.part_file:
            job.watch_opened = True
            self._open_watch(job)

    def _on_state(self, jid: str, state: str):
        row = self.rows.get(jid)
        job = self.jobs.get(jid)
        if row:
            if state == "downloading" and job and job.resume:
                row.setText(4, "downloading ▶ (continuing)")
            else:
                row.setText(4, state)
        if row and job and row.text(0) == job.url and job.title != job.url:
            row.setText(0, job.title)
        self._grid_sync(jid)
        self._refresh_speed_limit_status()

    def _restart_download_after_speed_limit(self, jid: str):
        if jid not in self._speed_restart_jobs:
            return
        worker = self.workers.get(jid)
        if worker and worker.isRunning():
            QTimer.singleShot(100, lambda download_id=jid:
                              self._restart_download_after_speed_limit(download_id))
            return
        self._speed_restart_jobs.discard(jid)
        job = self.jobs.get(jid)
        if not job:
            return
        job.speed_limit_kbs = int(SETTINGS.get("download_speed_limit_kbs", 0))
        job.resume = True
        job.pct = 0.0
        job.watch_opened = False
        self._enqueue(job)

    def _on_failed(self, jid: str, error_text: str):
        row = self.rows.get(jid)
        if row:
            row.setText(4, "ERROR — double-click for the Error Doctor")
        self._grid_sync(jid)
        job = self.jobs.get(jid)
        if job:
            self.open_doctor(error_text, job.command)

    def _on_finished(self, jid: str, filepath: str):
        row = self.rows.get(jid)
        if row:
            row.setText(4, "finished ✔")
        self._grid_sync(jid)
        job = self.jobs.get(jid)
        if job:
            # yt-dlp sometimes reports the pre-merge stream path (which is
            # deleted right after) — resolve to the real final file
            if not filepath or not os.path.exists(filepath):
                filepath = self._resolve_media(job)
            if filepath and os.path.exists(filepath):
                job.filepath = filepath
                import time as _t
                SETTINGS.setdefault("history", []).insert(0, {
                    "title": job.title, "filepath": filepath,
                    "url": job.url,
                    "when": _t.strftime("%Y-%m-%d %H:%M")})
                save_settings(SETTINGS)
                self._refresh_history()
        self._refresh_speed_limit_status()

    def _selected_jid(self) -> str | None:
        item = self.queue_tree.currentItem()
        for jid, row in self.rows.items():
            if row is item:
                return jid
        return None

    def _queue_double(self, item, _col):
        for jid, row in self.rows.items():
            if row is item and self.jobs[jid].state == "error":
                job = self.jobs[jid]
                self.open_doctor(job.error_text, job.command)
                return

    def _cancel_selected(self):
        jid = self._selected_jid()
        if jid and self.workers[jid].job.state == "downloading":
            self.workers[jid].cancel()

    def _retry_selected(self):
        jid = self._selected_jid()
        job = self.jobs.get(jid) if jid else None
        if job and job.state in ("error", "cancelled"):
            # re-apply the current home-screen options (keep output_dir —
            # resume only works if partial files stay in the same folder)
            job.preset = self.preset_combo.currentText()
            job.watch_while = self.chk_watch.isChecked()
            job.resume = self.chk_resume.isChecked()
            job.speed_limit_kbs = int(SETTINGS.get("download_speed_limit_kbs", 0))
            job.pct = 0.0
            job.watch_opened = False    # part_file is kept on purpose — the
            self._enqueue(job)          # stale-part recovery may need it

    def _fix_selected(self):
        jid = self._selected_jid()
        if jid and self.jobs[jid].state == "error":
            job = self.jobs[jid]
            self.open_doctor(job.error_text, job.command)

    def _open_out_dir(self):
        jid = self._selected_jid()
        d = self.jobs[jid].output_dir if jid else self.out_edit.text()
        webbrowser.open(d or str(downloader.DEFAULT_OUTPUT))

    # ---------------------------------------------- watch while downloading --
    def _watch_selected(self):
        jid = self._selected_jid()
        if jid:
            self._open_watch(self.jobs[jid])

    def _resolve_media(self, job: Job) -> str:
        """Best-effort locate a playable file for a job.

        Order: the growing .part file (watch-while), the recorded final file,
        then a scan of the output folder — newest matching media file first.
        This heals cases where the recorded path is stale (yt-dlp deletes the
        separate audio/video streams after merging, and post-processors rename
        the result).
        """
        cands: list[str] = []
        if job.part_file:
            cands += [job.part_file + ".part", job.part_file]
        if job.filepath:
            cands.append(job.filepath)
        for c in cands:
            if c and os.path.exists(c):
                return c
        try:
            entries = sorted(Path(job.output_dir).glob("*"),
                             key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return ""
        # the video id yt-dlp appends as "[id]" — from the URL
        vid = video_id_from_url(job.url)
        title = (job.title or "").strip()
        media = [p for p in entries if p.is_file()
                 and p.suffix.lower() in MEDIA_EXTS
                 and not p.name.endswith(".part")]
        for p in media:                       # best: matches id or title
            if (vid and vid in p.name) or (title and title[:40] in p.name):
                return str(p)
        if media:                             # next: newest finished media file
            return str(media[0])
        parts = [p for p in entries            # last: growing .part file
                 if p.is_file() and p.name.endswith(".part")]
        return str(parts[0]) if parts else ""

    def _open_watch(self, job: Job):
        """Open the video in a media player while it is still downloading.

        Prefers the growing .part file of the video stream; falls back to the
        finished file. The download is NOT stopped — it keeps running.
        """
        target = self._resolve_media(job)
        if not target:
            QMessageBox.information(
                self, "Watch now",
                "Nothing to watch yet — the video data appears a few seconds "
                "after the download starts. Try again in a moment.")
            return
        player = _find_player()
        try:
            if player:
                subprocess.Popen([player, target],
                                 creationflags=subprocess.DETACHED_PROCESS)
            else:
                os.startfile(target)   # no .part association — usually fails
        except OSError:
            QMessageBox.warning(
                self, "Watch now",
                "No media player found that can open a file while it is "
                "downloading.\nInstalling VLC (free) makes this work: "
                "https://www.videolan.org/")

    # ------------------------------------------------------- history ----
    def _build_history_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.history_list = QListWidget()
        self.history_list.setWordWrap(True)
        self.history_list.itemDoubleClicked.connect(self._open_history_item)
        lay.addWidget(self.history_list)
        btns = QHBoxLayout()
        b_open = QPushButton("📁 Open selected")
        b_open.clicked.connect(self._open_history_item)
        b_clr = QPushButton("🗑 Clear history")
        b_clr.clicked.connect(self._clear_history)
        self.btn_hist_view = QPushButton()
        self.btn_hist_view.clicked.connect(self._toggle_history_view)
        btns.addWidget(b_open)
        btns.addWidget(b_clr)
        btns.addStretch(1)
        btns.addWidget(self.btn_hist_view)
        lay.addLayout(btns)
        self._set_history_view(SETTINGS.get("history_view") == "thumbs")
        self._refresh_history()
        return w

    def _set_history_view(self, thumbs: bool):
        if thumbs:
            self.history_list.setViewMode(QListWidget.IconMode)
            self.history_list.setIconSize(QSize(160, 90))
            self.history_list.setGridSize(QSize(184, 210))
            self.history_list.setResizeMode(QListWidget.Adjust)
            self.history_list.setMovement(QListWidget.Static)
            self.history_list.setTextElideMode(Qt.ElideNone)
            for i in range(self.history_list.count()):
                self.history_list.item(i).setSizeHint(QSize(184, 210))
        else:
            self.history_list.setViewMode(QListWidget.ListMode)
            self.history_list.setIconSize(QSize(24, 24))
            self.history_list.setGridSize(QSize())
            for i in range(self.history_list.count()):
                self.history_list.item(i).setSizeHint(QSize())
        self.btn_hist_view.setText("☰ List" if thumbs else "▦ Thumbnails")
        self.btn_hist_view.setToolTip(
            "Switch between the list view and YTDLnis-style thumbnail cards.")
        SETTINGS["history_view"] = "thumbs" if thumbs else "list"
        save_settings(SETTINGS)

    def _toggle_history_view(self):
        self._set_history_view(
            self.history_list.viewMode() != QListWidget.IconMode)

    def _refresh_history(self):
        self.history_list.clear()
        for h in SETTINGS.get("history", []):
            item = QListWidgetItem(f"{h.get('when', '')} — {h.get('title', '')}\n"
                                   f"    {h.get('filepath', '')}",
                                   self.history_list)
            path = h.get("filepath", "")
            item.setData(Qt.UserRole, path)
            item.setToolTip(path)
            item.setIcon(QIcon(self.thumbs.placeholder()))
            vid = video_id_from_url(h.get("url", "")) \
                or video_id_from_path(path)
            if vid:
                def _set_icon(pm: QPixmap, it=item):
                    try:
                        it.setIcon(QIcon(pm))
                    except RuntimeError:
                        pass        # item was cleared meanwhile
                self.thumbs.get(vid, _set_icon)
        if self.history_list.viewMode() == QListWidget.IconMode:
            for i in range(self.history_list.count()):
                self.history_list.item(i).setSizeHint(QSize(184, 210))

    def _open_history_item(self, item=None):
        item = item or self.history_list.currentItem()
        if item:
            path = item.data(Qt.UserRole) or item.text().split("\n    ")[-1]
            if not os.path.exists(path):
                QMessageBox.information(
                    self, "Open",
                    "This file no longer exists (it may have been the "
                    "pre-merge audio/video stream that yt-dlp deletes after "
                    "merging):\n" + path)
                return
            webbrowser.open(path)

    def _clear_history(self):
        SETTINGS["history"] = []
        save_settings(SETTINGS)
        self._refresh_history()

    # ------------------------------------------------------ settings ----
    def _build_settings_tab(self) -> QWidget:
        w = QWidget()
        outer = QVBoxLayout(w)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        scroll.setWidget(body)
        outer.addWidget(scroll)

        speed = QGroupBox("Download speed restriction")
        sl = QVBoxLayout(speed)
        speed_form = QFormLayout()
        self.download_speed_limit = QSpinBox()
        self.download_speed_limit.setRange(0, 100000)
        self.download_speed_limit.setSingleStep(100)
        self.download_speed_limit.setSuffix(" KB/s (0 = unlimited)")
        self.download_speed_limit.setValue(int(SETTINGS.get("download_speed_limit_kbs", 0)))
        self.download_speed_limit.setToolTip(
            "Choose a maximum speed for TubeSage downloads. The value takes effect only "
            "after you choose one of the Apply buttons.")
        speed_form.addRow("Maximum speed:", self.download_speed_limit)
        sl.addLayout(speed_form)
        speed_actions = QHBoxLayout()
        self.speed_apply_restart_button = QPushButton("Apply and Restart")
        self.speed_apply_restart_button.setToolTip(
            "Apply this speed and restart active downloads so they use it.")
        self.speed_apply_restart_button.clicked.connect(self._apply_speed_limit_restart)
        self.speed_apply_new_button = QPushButton("Apply to next episode / VOD")
        self.speed_apply_new_button.setToolTip(
            "Keep the current episode's checkpoint jobs at their current limit, then apply this limit "
            "to the next episode or whole-VOD transfer. For a limited checkpoint episode, the "
            "configured rate is shared across all concurrent checkpoints.")
        self.speed_apply_new_button.clicked.connect(self._apply_speed_limit_for_new_downloads)
        self.speed_remove_button = QPushButton("Remove Limit")
        self.speed_remove_button.setToolTip(
            "Set the speed to unlimited and restart active downloads with no limit.")
        self.speed_remove_button.clicked.connect(self._remove_speed_limit)
        speed_actions.addWidget(self.speed_apply_restart_button)
        speed_actions.addWidget(self.speed_apply_new_button)
        speed_actions.addWidget(self.speed_remove_button)
        speed_actions.addStretch(1)
        sl.addLayout(speed_actions)
        self.speed_limit_status = QLabel()
        self.speed_limit_status.setWordWrap(True)
        self.speed_limit_status.setFixedHeight(42)
        sl.addWidget(self.speed_limit_status)
        self._refresh_speed_limit_status()
        lay.addWidget(speed)

        eng = QGroupBox("Download engine")
        el = QVBoxLayout(eng)
        self.ytdlp_label = QLabel()
        self.ffmpeg_label = QLabel()
        el.addWidget(self.ytdlp_label)
        el.addWidget(self.ffmpeg_label)
        row = QHBoxLayout()
        b_yt = QPushButton("Install / Update yt-dlp")
        b_yt.clicked.connect(lambda: self._bootstrap(False))
        b_ff = QPushButton("Install ffmpeg")
        b_ff.clicked.connect(lambda: self._bootstrap(True))
        row.addWidget(b_yt)
        row.addWidget(b_ff)
        row.addStretch(1)
        el.addLayout(row)
        lay.addWidget(eng)

        updates = QGroupBox(f"TubeSage updates · current version {app_updater.APP_VERSION}")
        ul = QHBoxLayout(updates)
        self.update_button = QPushButton("Check for updates")
        self.update_button.clicked.connect(self._check_for_updates)
        ul.addWidget(self.update_button)
        self.install_update_button = QPushButton("Install and restart")
        self.install_update_button.setVisible(False)
        self.install_update_button.clicked.connect(self._install_downloaded_update)
        ul.addWidget(self.install_update_button)
        self._pending_update_installer = ""
        self.update_status = QLabel("Updates install in your user profile and don’t need administrator approval.")
        self.update_status.setWordWrap(True)
        ul.addWidget(self.update_status, 1)
        lay.addWidget(updates)

        archive = QGroupBox("Twitch VOD archive")
        al = QVBoxLayout(archive)
        archive_form = QFormLayout()
        self.twitch_client_id = QLineEdit(SETTINGS.get("twitch_client_id", twitch_api.DEFAULT_CLIENT_ID))
        self.twitch_client_id.setPlaceholderText("Twitch application Client ID")
        self.twitch_client_id.setMaximumWidth(420)
        auth_row = QHBoxLayout()
        auth_row.addWidget(self.twitch_client_id)
        self.twitch_connect_button = QPushButton("Connect Twitch")
        self.twitch_connect_button.clicked.connect(self._twitch_connect)
        auth_row.addWidget(self.twitch_connect_button)
        self.twitch_auth_status = QLabel()
        self.twitch_auth_status.setWordWrap(True)
        auth_row.addWidget(self.twitch_auth_status, 1)
        archive_form.addRow("Twitch API:", auth_row)

        self.archive_streamer = QLineEdit()
        self.archive_streamer.setPlaceholderText("Twitch channel login, for example trimax")
        archive_form.addRow("Twitch streamer:", self.archive_streamer)

        self.archive_start = QDateEdit(QDate.currentDate())
        self.archive_start.setCalendarPopup(True)
        self.archive_start.setDisplayFormat("yyyy-MM-dd")
        archive_form.addRow("Start date (inclusive):", self.archive_start)

        end_row = QHBoxLayout()
        self.archive_range_enabled = QCheckBox("Use a fixed date range (uncheck to keep searching forward)")
        self.archive_end = QDateEdit(QDate.currentDate())
        self.archive_end.setCalendarPopup(True)
        self.archive_end.setDisplayFormat("yyyy-MM-dd")
        self.archive_end.setEnabled(False)
        self.archive_range_enabled.toggled.connect(self.archive_end.setEnabled)
        end_row.addWidget(self.archive_range_enabled)
        end_row.addWidget(self.archive_end)
        archive_form.addRow("Date range:", end_row)

        folder_row = QHBoxLayout()
        self.archive_folder = QLineEdit(str(downloader.DEFAULT_OUTPUT / "Twitch Archive"))
        self.archive_folder.setReadOnly(True)
        choose_folder = QPushButton("Browse…")
        choose_folder.clicked.connect(self._choose_archive_folder)
        folder_row.addWidget(self.archive_folder, 1)
        folder_row.addWidget(choose_folder)
        archive_form.addRow("Archive folder:", folder_row)

        window_row = QHBoxLayout()
        self.archive_start_time = QTimeEdit()
        self.archive_start_time.setDisplayFormat("HH:mm")
        self.archive_end_time = QTimeEdit()
        self.archive_end_time.setDisplayFormat("HH:mm")
        self.archive_start_time.setTime(self.archive_start_time.time().fromString("06:00", "HH:mm"))
        self.archive_end_time.setTime(self.archive_end_time.time().fromString("23:00", "HH:mm"))
        window_row.addWidget(QLabel("From"))
        window_row.addWidget(self.archive_start_time)
        window_row.addWidget(QLabel("to"))
        window_row.addWidget(self.archive_end_time)
        archive_form.addRow("Download window:", window_row)

        self.archive_window_finish = QComboBox()
        self.archive_window_finish.addItem(
            "Finish the current six-hour episode, then pause", "finish_segment")
        self.archive_window_finish.addItem(
            "Pause as soon as the window ends", "pause_now")
        self.archive_window_finish.setToolTip(
            "When the scheduled window closes, either keep downloading the active six-hour "
            "episode until it is complete, or pause immediately and resume it next window. "
            "Finishing the episode uses resumable 15-minute checkpoints; the whole-VOD "
            "download mode is used when immediate pause is selected.")
        archive_form.addRow("At download window end:", self.archive_window_finish)

        self.archive_limit = QDoubleSpinBox()
        self.archive_limit.setRange(1, 100000)
        self.archive_limit.setDecimals(0)
        self.archive_limit.setSuffix(" GB")
        self.archive_limit.setValue(500)
        archive_form.addRow("Storage allowance:", self.archive_limit)
        self.archive_auto_refresh = QCheckBox("Automatically refresh this Twitch archive every hour")
        self.archive_auto_refresh.setChecked(True)
        archive_form.addRow("Automatic search:", self.archive_auto_refresh)
        al.addLayout(archive_form)

        archive_help = QLabel(
            "Select Twitch VODs to queue downloads, or import a local video to split it into six-hour episodes. "
            "Expand a VOD to manage each episode. Finish current episode now creates a short episode "
            "from completed checkpoints and shifts the remaining episode numbers. Choose how the "
            "scheduled download window ends in the settings below. Mark Uploaded after YouTube Studio; "
            "imported originals can be deleted from their row.")
        archive_help.setWordWrap(True)
        al.addWidget(archive_help)
        selection_group = QGroupBox("1. VOD selection and downloads")
        archive_actions = QVBoxLayout(selection_group)
        selection_actions = QHBoxLayout()
        for title, callback in (("Select all", self._archive_select_all),
                                ("Clear selection", self._archive_clear_selection)):
            button = QPushButton(title)
            button.clicked.connect(callback)
            selection_actions.addWidget(button)
        find_vods = QPushButton("Find VODs now")
        find_vods.clicked.connect(self._archive_search)
        selection_actions.addWidget(find_vods)
        self.archive_import_button = QPushButton("Import downloaded VODs")
        self.archive_import_button.clicked.connect(self._archive_import_local_vods)
        self.archive_import_button.setToolTip(
            "Split local video files into six-hour episodes and add them to this list.")
        selection_actions.addWidget(self.archive_import_button)
        selection_actions.addStretch(1)
        archive_actions.addLayout(selection_actions)
        download_actions = QHBoxLayout()
        download_selected = QPushButton("Download selected")
        download_selected.clicked.connect(self._archive_download_selected)
        download_actions.addWidget(download_selected)
        self.archive_pause_button = QPushButton("Pause downloads")
        self.archive_pause_button.clicked.connect(self._archive_pause)
        download_actions.addWidget(self.archive_pause_button)
        self.archive_resume_button = QPushButton("Resume downloads")
        self.archive_resume_button.clicked.connect(self._archive_resume)
        download_actions.addWidget(self.archive_resume_button)
        self.archive_finish_button = QPushButton("Finish Early")
        self.archive_finish_button.setToolTip(
            "Create a playable short episode from the contiguous, fully downloaded 15-minute checkpoints. "
            "This also works after Pause has stopped the downloader. "
            "The remaining VOD is then renumbered and split into episodes of up to six hours. "
            "Later episodes that are already finalized or uploaded prevent this change.")
        self.archive_finish_button.clicked.connect(self._archive_finish_current_episode)
        download_actions.addWidget(self.archive_finish_button)
        retry_failed = QPushButton("Retry failed")
        retry_failed.clicked.connect(self._archive_retry_failed)
        download_actions.addWidget(retry_failed)
        self.archive_diagnostics_button = QPushButton("Check archive health")
        self.archive_diagnostics_button.setToolTip(
            "Check saved checkpoints and episode files for empty MP4 shells, incomplete media, "
            "and resume state. The report can be copied or saved for troubleshooting.")
        self.archive_diagnostics_button.clicked.connect(self._archive_diagnostics)
        download_actions.addWidget(self.archive_diagnostics_button)
        download_actions.addStretch(1)
        archive_actions.addLayout(download_actions)
        al.addWidget(selection_group)
        self.archive_current = QLabel("Current download: no segment is active.")
        self.archive_current.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.archive_current.setWordWrap(False)
        self.archive_current.setFixedHeight(24)
        self.archive_current.setMinimumWidth(0)
        self.archive_current.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        al.addWidget(self.archive_current)
        self.archive_media_progress = QLabel("Segment media downloaded: —")
        self.archive_media_progress.setFixedHeight(24)
        self.archive_media_progress.setMinimumWidth(0)
        self.archive_media_progress.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        al.addWidget(self.archive_media_progress)
        self.archive_download_speed = QLabel("Download speed: —")
        self.archive_download_speed.setFixedHeight(24)
        self.archive_download_speed.setMinimumWidth(0)
        self.archive_download_speed.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        al.addWidget(self.archive_download_speed)
        self.archive_engine_detail = QLabel("Download details: —")
        self.archive_engine_detail.setFixedHeight(24)
        self.archive_engine_detail.setMinimumWidth(0)
        self.archive_engine_detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        al.addWidget(self.archive_engine_detail)
        self.archive_status = QLabel("No Twitch archive search yet.")
        self.archive_status.setWordWrap(False)
        self.archive_status.setFixedHeight(24)
        self.archive_status.setMinimumWidth(0)
        self.archive_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        al.addWidget(self.archive_status)
        self.archive_table = QTreeWidget()
        self.archive_table.setColumnCount(5)
        self.archive_table.setHeaderLabels(["VOD / Segment", "Stream date", "Downloaded / Status",
                                            "Uploaded / Details", "Actions"])
        self.archive_table.setSelectionBehavior(QTreeWidget.SelectRows)
        self.archive_table.setSelectionMode(QTreeWidget.SingleSelection)
        self.archive_table.setEditTriggers(QTreeWidget.NoEditTriggers)
        self.archive_table.setUniformRowHeights(False)
        self.archive_table.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.archive_table.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.archive_table.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.archive_table.header().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.archive_table.header().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.archive_table.setMinimumHeight(360)
        self.archive_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.archive_table.itemChanged.connect(self._archive_item_changed)
        self.archive_table.itemDoubleClicked.connect(self._archive_open_twitch)
        al.addWidget(self.archive_table, 1)
        website_group = QGroupBox("2. Websites")
        website_buttons = QHBoxLayout(website_group)
        open_studio = QPushButton("Open YouTube Studio")
        open_studio.clicked.connect(lambda: webbrowser.open("https://studio.youtube.com/"))
        website_buttons.addWidget(open_studio)
        website_buttons.addStretch(1)
        al.addWidget(website_group)
        file_group = QGroupBox("3. VOD files")
        file_buttons = QHBoxLayout(file_group)
        open_vod = QPushButton("Open VOD source")
        open_vod.clicked.connect(self._archive_open_twitch)
        file_buttons.addWidget(open_vod)
        file_buttons.addStretch(1)
        al.addWidget(file_group)
        folder_group = QGroupBox("4. Folders")
        folder_buttons = QHBoxLayout(folder_group)
        open_folder = QPushButton("Open VOD folder")
        open_folder.clicked.connect(self._archive_open_folder)
        folder_buttons.addWidget(open_folder)
        folder_buttons.addStretch(1)
        al.addWidget(folder_group)
        lay.addWidget(archive, 1)
        self.archive_group = archive
        self.settings_body_layout = lay

        doc = QGroupBox("Error Doctor")
        dl = QFormLayout(doc)
        self.agent_combo = QComboBox()
        self.agent_combo.addItems(["auto", "codex", "cline", "opencode"])
        self.agent_combo.setCurrentText(SETTINGS.get("cli_agent", "auto"))
        dl.addRow("CLI agent for Deep Search:", self.agent_combo)
        self.tg_edit = QLineEdit(SETTINGS.get("tg_group", "YTDLNIS"))
        dl.addRow("Telegram group:", self.tg_edit)
        self.tg_topic_edit = QLineEdit(SETTINGS.get("tg_topic", "general"))
        dl.addRow("Telegram topic:", self.tg_topic_edit)
        kb = QLabel(str(knowledge.STORE))
        kb.setTextInteractionFlags(Qt.TextSelectableByMouse)
        dl.addRow("Knowledge base:", kb)
        lay.addWidget(doc)

        btn_save = QPushButton("💾 Save settings")
        btn_save.clicked.connect(self._save_all)
        lay.addWidget(btn_save)
        lay.addStretch(1)
        self._refresh_engine_labels()
        return w

    def _build_twitch_archive_tab(self) -> QWidget:
        """Move the archive panel out of Settings into its own workspace tab."""
        if getattr(self, "archive_group", None) is None:
            return QWidget()
        self.settings_body_layout.removeWidget(self.archive_group)
        self.archive_group.setParent(None)
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        scroll = QScrollArea(tab)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setWidget(self.archive_group)
        layout.addWidget(scroll, 1)
        save_button = QPushButton("Save archive settings")
        save_button.clicked.connect(self._save_all)
        layout.addWidget(save_button)
        return tab

    def _refresh_engine_labels(self):
        self.ytdlp_label.setText(f"yt-dlp: {mgr.ytdlp_version()}")
        self.ffmpeg_label.setText(
            "ffmpeg: installed ✔" if mgr.ffmpeg_available()
            else "ffmpeg: not installed (needed for high-quality merging & MP3)")

    def _save_all(self):
        SETTINGS["twitch_client_id"] = self.twitch_client_id.text().strip()
        SETTINGS["cli_agent"] = self.agent_combo.currentText()
        SETTINGS["tg_group"] = self.tg_edit.text().strip() or "YTDLNIS"
        SETTINGS["tg_topic"] = self.tg_topic_edit.text().strip() or "general"
        SETTINGS["output_dir"] = self.out_edit.text().strip()
        SETTINGS["cookies_file"] = self.cookies_edit.text().strip()
        SETTINGS["extra_args"] = self.extra_edit.text().strip()
        SETTINGS["preset"] = self.preset_combo.currentText()
        self._save_archive_settings()
        save_settings(SETTINGS)
        if self.archive_auto_refresh.isChecked():
            self.archive_scan_timer.start()
        else:
            self.archive_scan_timer.stop()
        self.statusBar().showMessage("Settings saved.", 4000)

    def _check_for_updates(self):
        if self.update_worker and self.update_worker.isRunning():
            return
        self.update_button.setEnabled(False)
        self.update_worker = app_updater.UpdateWorker(self)
        self.update_worker.progress.connect(self.update_status.setText)
        self.update_worker.up_to_date.connect(self._update_up_to_date)
        self.update_worker.downloaded.connect(self._update_downloaded)
        self.update_worker.failed.connect(self._update_failed)
        self.update_worker.finished.connect(lambda: self.update_button.setEnabled(True))
        self.update_worker.start()

    def _update_up_to_date(self, version: str):
        self.update_status.setText(f"TubeSage {version} is the latest version.")

    def _update_failed(self, error: str):
        self.update_status.setText(f"Update check failed: {error}")

    def _update_downloaded(self, installer_path: str, version: str):
        self._pending_update_installer = installer_path
        self.install_update_button.setVisible(True)
        self.update_status.setText(f"TubeSage {version} is downloaded and ready to install.")

    def _install_downloaded_update(self):
        if not self._pending_update_installer:
            return
        target_app = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Programs" / "TubeSage" / "TubeSage.exe"
        try:
            app_updater.launch_installer_after_exit(self._pending_update_installer, str(target_app))
            self.update_status.setText("Installing the update…")
            self.close()
        except Exception as exc:
            QMessageBox.warning(self, "TubeSage update", f"Could not start the installer: {exc}")

    @staticmethod
    def _speed_limit_label(value: int) -> str:
        return "Unlimited" if value <= 0 else f"{value:,} KB/s"

    def _refresh_speed_limit_status(self, message: str = ""):
        value = int(SETTINGS.get("download_speed_limit_kbs", 0))
        text = f"Configured limit for next episode/VOD: {self._speed_limit_label(value)}."
        active_limits = [int(worker.job.speed_limit_kbs)
                         for worker in self.workers.values()
                         if worker.isRunning() and worker.job.state == "downloading"]
        if self.archive_worker and self.archive_worker.isRunning():
            active_limits.append(int(self.archive_worker.speed_limit_kbs))
        if active_limits:
            limits = list(dict.fromkeys(self._speed_limit_label(limit)
                                        for limit in active_limits))
            text += f" Active download limit(s): {', '.join(limits)}."
        else:
            text += " Active download limit: none."
        self.speed_limit_status.setToolTip(message or text)
        self.speed_limit_status.setText(text)

    def _archive_progress_changed(self, message: str):
        self.archive_engine_detail.setText(message)
        self.archive_engine_detail.setToolTip(message)

    def _archive_download_speed_changed(self, value: str):
        text = f"Download speed: {value}"
        self.archive_download_speed.setText(text)
        self.archive_download_speed.setToolTip(
            "Uses yt-dlp/FFmpeg progress or checkpoint file growth where available. "
            "When those omit transfer speed, it uses receive-byte counters from "
            "the busiest network adapter while archive downloads are active. "
            "Other traffic on that adapter can contribute. This is separate "
            "from FFmpeg's FPS/media processing rate.")

    @staticmethod
    def _duration_label(seconds: float) -> str:
        total_minutes = max(0, int(seconds // 60))
        hours, minutes = divmod(total_minutes, 60)
        return f"{hours}h {minutes:02d}m"

    def _archive_segment_downloaded_seconds(self, vod: dict, segment: int,
                                            folder: Path | None = None):
        archive = self._archive_settings()
        folder = folder or twitch_archive.vod_folder(
            archive.get("output_dir", ""), vod)
        spans = twitch_archive.segment_spans(vod)
        if segment < 0 or segment >= len(spans):
            return 0, 0, 1
        segment_start, segment_finish = spans[segment]
        segment_seconds = segment_finish - segment_start
        checkpoint_total = max(
            1, (segment_seconds + twitch_archive.CHECKPOINT_SECONDS - 1)
            // twitch_archive.CHECKPOINT_SECONDS)
        done = {int(value) for value in vod.get("segments_done", [])}
        uploaded = {int(value) for value in vod.get("segments_uploaded", [])}
        files = twitch_archive.segment_files(folder, vod, segment)
        if (segment in done or segment in uploaded
                or any(not path.name.endswith((".part", ".ytdl"))
                       and twitch_archive.segment_file_is_complete(path, vod, segment)
                       for path in files)):
            return segment_seconds, segment_seconds, checkpoint_total

        workspace = twitch_archive.checkpoint_workspace(folder, segment)
        completed_ids = {
            int(match.group(1))
            for path in workspace.glob("checkpoint-*.mp4")
            if path.is_file()
            and (match := re.fullmatch(r"checkpoint-(\d+)\.mp4", path.name))
            and 0 <= int(match.group(1)) < checkpoint_total
            and twitch_archive.checkpoint_is_complete(
                path, min(twitch_archive.CHECKPOINT_SECONDS,
                          segment_seconds - int(match.group(1)) * twitch_archive.CHECKPOINT_SECONDS))
        }
        complete_seconds = len(completed_ids) * twitch_archive.CHECKPOINT_SECONDS
        active_seconds = sum(
            seconds for (vod_id, current_segment, checkpoint), seconds
            in self._archive_checkpoint_times.items()
            if str(vod.get("id")) == vod_id and segment == current_segment
            and checkpoint not in completed_ids)
        downloaded = min(segment_seconds, complete_seconds + active_seconds)
        return downloaded, segment_seconds, checkpoint_total

    def _archive_vod_downloaded_seconds(self, vod: dict) -> tuple[int, int]:
        archive = self._archive_settings()
        folder = twitch_archive.vod_folder(archive.get("output_dir", ""), vod)
        duration = max(1, int(vod.get("duration")
                          or twitch_archive.SEGMENT_SECONDS))
        count = len(twitch_archive.segment_spans(vod))
        downloaded = sum(
            self._archive_segment_downloaded_seconds(vod, segment, folder)[0]
            for segment in range(count))
        return min(duration, downloaded), duration

    def _archive_progress_brush(self, progress: float) -> QBrush:
        ratio = max(0.0, min(1.0, float(progress)))
        base = self.archive_table.palette().base().color()
        track = base.lighter(118)
        fill = QColor(55, 145, 225, 105)
        gradient = QLinearGradient(0, 0, 1, 0)
        gradient.setCoordinateMode(QGradient.ObjectBoundingMode)
        if ratio <= 0:
            gradient.setColorAt(0, track)
            gradient.setColorAt(1, track)
        elif ratio >= 1:
            gradient.setColorAt(0, fill)
            gradient.setColorAt(1, fill)
        else:
            gradient.setColorAt(0, fill)
            gradient.setColorAt(ratio, fill)
            gradient.setColorAt(min(1.0, ratio + 0.004), track)
            gradient.setColorAt(1, track)
        return QBrush(gradient)

    def _set_archive_item_progress(self, item: QTreeWidgetItem,
                                   progress: float, downloaded: int,
                                   total: int):
        ratio = max(0.0, min(1.0, progress))
        item.setData(0, ARCHIVE_PROGRESS_ROLE, ratio)
        item.setBackground(0, self._archive_progress_brush(ratio))
        base_tooltip = item.data(0, ARCHIVE_BASE_TOOLTIP_ROLE)
        if base_tooltip is None:
            base_tooltip = item.toolTip(0)
            item.setData(0, ARCHIVE_BASE_TOOLTIP_ROLE, base_tooltip)
        progress_tooltip = (
            f"Downloaded media: {self._duration_label(downloaded)} of "
            f"{self._duration_label(total)}")
        item.setToolTip(
            0, f"{base_tooltip}\n{progress_tooltip}"
            if base_tooltip else progress_tooltip)

    def _archive_update_progress_bars(self, vod: dict, segment: int | None = None):
        vod_id = str(vod.get("id", ""))
        downloaded, total = self._archive_vod_downloaded_seconds(vod)
        for row in range(self.archive_table.topLevelItemCount()):
            parent = self.archive_table.topLevelItem(row)
            if str(parent.data(0, Qt.UserRole)) != vod_id:
                continue
            self._set_archive_item_progress(parent, downloaded / total,
                                            downloaded, total)
            if segment is not None:
                for child_index in range(parent.childCount()):
                    child = parent.child(child_index)
                    if child.data(0, Qt.UserRole + 1) != segment:
                        continue
                    segment_downloaded, segment_total, _ = (
                        self._archive_segment_downloaded_seconds(vod, segment))
                    self._set_archive_item_progress(
                        child, segment_downloaded / max(1, segment_total),
                        segment_downloaded, segment_total)
                break

    def _archive_update_media_progress(self, vod: dict, segment: int):
        archive = self._archive_settings()
        folder = twitch_archive.vod_folder(archive.get("output_dir", ""), vod)
        downloaded, segment_seconds, checkpoint_total = (
            self._archive_segment_downloaded_seconds(vod, segment, folder))
        checkpoint_done = min(
            checkpoint_total,
            twitch_archive.completed_checkpoints(folder, segment, vod))
        workspace = twitch_archive.checkpoint_workspace(folder, segment)
        completed_ids = {
            int(match.group(1))
            for path in workspace.glob("checkpoint-*.mp4")
            if path.is_file()
            and (match := re.fullmatch(r"checkpoint-(\d+)\.mp4", path.name))
            and twitch_archive.checkpoint_is_complete(
                    path, min(twitch_archive.CHECKPOINT_SECONDS,
                              segment_seconds - int(match.group(1)) * twitch_archive.CHECKPOINT_SECONDS))
        }
        active_seconds = sum(
            seconds for (vod_id, current_segment, checkpoint), seconds
            in self._archive_checkpoint_times.items()
            if str(vod.get("id")) == vod_id and segment == current_segment
            and checkpoint not in completed_ids)
        status = "approx. " if active_seconds else ""
        self.archive_media_progress.setText(
            f"Segment media downloaded: {status}{self._duration_label(downloaded)} / "
            f"{self._duration_label(segment_seconds)} "
            f"({checkpoint_done}/{checkpoint_total} checkpoints complete)")
        self.archive_media_progress.setToolTip(
            "Completed checkpoints are exact. Active checkpoint media time uses FFmpeg timestamps "
            "when available, with a throughput-based estimate when FFmpeg keeps its output in a "
            "temporary file that does not grow visibly.")
        self._archive_update_progress_bars(vod, segment)

    def _archive_checkpoint_progress(self, vod_id: str, segment: int,
                                     checkpoint: int, seconds: float):
        key = (str(vod_id), int(segment), int(checkpoint))
        self._archive_checkpoint_times[key] = max(
            self._archive_checkpoint_times.get(key, 0.0), float(seconds))
        _, vod = self._archive_find_vod(vod_id)
        if vod is not None:
            self._archive_update_media_progress(vod, segment)

    def _archive_checkpoint_started(self, vod_id: str, segment: int, checkpoint: int):
        key = (str(vod_id), int(segment), int(checkpoint))
        self._archive_checkpoint_times[key] = 0.0

    def _apply_speed_limit_for_new_downloads(self):
        value = int(self.download_speed_limit.value())
        SETTINGS["download_speed_limit_kbs"] = value
        save_settings(SETTINGS)
        if self.archive_worker and self.archive_worker.isRunning():
            self.archive_worker.set_speed_limit_for_next_download(value)
        self._refresh_speed_limit_status(
            f"Will apply {self._speed_limit_label(value)} to the next episode or whole-VOD transfer.")

    def _apply_speed_limit_restart(self):
        value = int(self.download_speed_limit.value())
        SETTINGS["download_speed_limit_kbs"] = value
        save_settings(SETTINGS)
        active_jobs = [jid for jid, worker in self.workers.items()
                       if worker.isRunning() and worker.job.state == "downloading"]
        self._speed_restart_jobs.update(active_jobs)
        for jid in active_jobs:
            worker = self.workers[jid]
            worker.cancel()
            QTimer.singleShot(100, lambda download_id=jid:
                              self._restart_download_after_speed_limit(download_id))
        if self.archive_worker and self.archive_worker.isRunning():
            self._resume_after_pause = not self._archive_settings().get("paused", False)
            self.archive_worker.pause()
        if active_jobs or (self.archive_worker and self.archive_worker.isRunning()):
            message = f"Applied {self._speed_limit_label(value)}; restarting active downloads."
        else:
            message = f"Applied {self._speed_limit_label(value)} for future downloads."
        self._refresh_speed_limit_status(message)

    def _remove_speed_limit(self):
        self.download_speed_limit.setValue(0)
        self._apply_speed_limit_restart()

    # ------------------------------------------------ Twitch archive ----
    def _twitch_connect(self):
        client_id = self.twitch_client_id.text().strip()
        if not client_id:
            self.twitch_auth_status.setText("Enter the Client ID from your Twitch Developer app.")
            return
        SETTINGS["twitch_client_id"] = client_id
        save_settings(SETTINGS)
        self.twitch_connect_button.setEnabled(False)
        self.twitch_auth_status.setText("Starting Twitch authorization…")
        self.twitch_auth_worker = twitch_api.DeviceAuthorizationWorker(client_id, self)
        self.twitch_auth_worker.authorization_ready.connect(self._twitch_authorization_ready)
        self.twitch_auth_worker.status.connect(self.twitch_auth_status.setText)
        self.twitch_auth_worker.connected.connect(self._twitch_connected)
        self.twitch_auth_worker.failed.connect(self._twitch_auth_failed)
        self.twitch_auth_worker.finished.connect(lambda: self.twitch_connect_button.setEnabled(True))
        self.twitch_auth_worker.start()

    def _twitch_authorization_ready(self, url: str, code: str):
        webbrowser.open(url)
        QMessageBox.information(self, "Connect Twitch",
                                f"Twitch authorization opened in your browser.\n\n"
                                f"If prompted, enter this code:\n{code}")

    def _twitch_connected(self, refresh_token: str):
        try:
            twitch_api.save_refresh_token(twitch_api.protect_token(refresh_token))
            save_settings(SETTINGS)
            self.twitch_auth_status.setText("Connected to Twitch. Looking up stream IDs…")
            self._resolve_stream_ids()
        except Exception as exc:
            self.twitch_auth_status.setText(f"Could not securely save Twitch authorization: {exc}")

    def _twitch_auth_failed(self, error: str):
        if "invalid client" in error.lower():
            self.twitch_auth_status.setText(
                "Twitch rejected this Client ID. Copy the ID from your Twitch Developer Console and retry.")
        else:
            self.twitch_auth_status.setText(f"Twitch connection failed: {error}")

    def _resolve_stream_ids(self, allow_retry: bool = True):
        token = twitch_api.load_refresh_token()
        if not token or (self.twitch_metadata_worker and self.twitch_metadata_worker.isRunning()):
            return
        missing = [str(v.get("id")) for v in self._archive_settings().get("vods", [])
                   if v.get("id") and not v.get("stream_id")
                   and v.get("source") != "local"]
        if not missing:
            self.twitch_auth_status.setText("Connected to Twitch. Stream IDs are up to date.")
            return
        worker = twitch_api.VideoMetadataWorker(
            self.twitch_client_id.text().strip() or twitch_api.DEFAULT_CLIENT_ID, token, missing, self)
        self.twitch_metadata_worker = worker
        worker.found.connect(self._twitch_stream_ids_found)
        worker.failed.connect(lambda error: self._twitch_metadata_failed(error, allow_retry))
        worker.finished.connect(self._twitch_metadata_finished)
        worker.start()

    def _twitch_metadata_finished(self):
        self._refresh_archive_table()
        QTimer.singleShot(0, self._archive_tick)

    def _twitch_stream_ids_found(self, results: dict):
        a = self._archive_settings()
        for vod in a.get("vods", []):
            stream_id = results.get(f"v{str(vod.get('id', '')).removeprefix('v')}")
            if stream_id:
                vod["stream_id"] = stream_id
                if not (self.archive_worker and self.archive_worker.isRunning()):
                    folder = twitch_archive.vod_folder(a.get("output_dir", ""), vod)
                    twitch_archive.normalize_segment_names(folder, vod)
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self.twitch_auth_status.setText(f"Connected to Twitch. Found stream IDs for {len(results)} VODs.")
        self._refresh_archive_table()

    def _twitch_metadata_failed(self, error: str, allow_retry: bool):
        self.twitch_auth_status.setText(f"Twitch stream ID lookup failed: {error}")
        # Rotating refresh tokens can be lost only if persistence itself fails;
        # never loop immediately after an API/authentication failure.
        if self.archive_worker is None or not self.archive_worker.isRunning():
            self._archive_tick()

    def _archive_defaults(self) -> dict:
        today = QDate.currentDate()
        return {
            "streamer": "", "start_date": today.addDays(-30).toString("yyyy-MM-dd"),
            "end_date": today.toString("yyyy-MM-dd"), "date_mode": "range",
            "output_dir": str(downloader.DEFAULT_OUTPUT / "Twitch Archive"),
            "start_time": "06:00", "end_time": "23:00", "max_gb": 500,
            "window_finish": "finish_segment",
            "paused": False,
            "auto_refresh": True, "vods": [],
        }

    def _archive_settings(self) -> dict:
        state = self._archive_defaults()
        stored = SETTINGS.get("twitch_archive", {})
        state.update(stored)
        if state.get("streamer", "").strip().lower() in ("trimax", "trymax"):
            state["streamer"] = "trymacs"
        if "date_mode" not in stored:
            # The previous finder returned no dated entries. Start its first
            # successful search with the useful recent 30-day range.
            state["start_date"] = self._archive_defaults()["start_date"]
            state["end_date"] = self._archive_defaults()["end_date"]
            state["date_mode"] = "range"
        return state

    def _restore_archive_controls(self):
        a = self._archive_settings()
        for vod in a.get("vods", []):
            vod.setdefault("segments_done", [])
            vod.setdefault("segments_uploaded", [])
            folder = twitch_archive.vod_folder(a.get("output_dir", ""), vod)
            twitch_archive.migrate_legacy_segment_names(folder, vod)
            twitch_archive.normalize_segment_names(folder, vod)
            done = {int(i) for i in vod.get("segments_done", [])}
            uploaded = {int(i) for i in vod.get("segments_uploaded", [])}
            count = len(twitch_archive.segment_spans(vod))
            if vod.get("status") == "done":
                done.update(range(count))
                uploaded.update(range(count))
            partial_segments = []
            for segment in range(count):
                files = twitch_archive.segment_files(folder, vod, segment)
                checkpoint_done = twitch_archive.completed_checkpoints(folder, segment, vod)
                checkpoint_total = twitch_archive.segment_checkpoint_count(vod, segment)
                if any(not path.name.endswith((".part", ".ytdl"))
                       and twitch_archive.segment_file_is_complete(path, vod, segment)
                       for path in files):
                    done.add(segment)
                if (any(path.name.endswith(".part") for path in files)
                        or 0 < checkpoint_done < checkpoint_total):
                    partial_segments.append(segment)
            if vod.get("source") == "local":
                for segment in range(count):
                    files = twitch_archive.segment_files(folder, vod, segment)
                    if (not any(not path.name.endswith((".part", ".ytdl"))
                                and twitch_archive.segment_file_is_complete(path, vod, segment)
                                for path in files)
                            and segment not in uploaded):
                        done.discard(segment)
                if len(done) < count and vod.get("status") in ("downloaded", "done"):
                    vod["status"] = "paused"
                    vod["selected"] = False
                    vod["error"] = (
                        "An episode file is missing. Re-import the original file to replace it.")
            if partial_segments and vod.get("status") in ("downloading", "paused"):
                vod["current_segment"] = partial_segments[0]
            vod["segments_done"] = sorted(done)
            vod["segments_uploaded"] = sorted(uploaded)
            if vod.get("status") == "downloading":
                vod["status"] = "paused"
                vod["error"] = "Paused when TubeSage closed; will resume automatically"
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self.archive_streamer.setText(a.get("streamer", ""))
        defaults = self._archive_defaults()
        self.archive_start.setDate(QDate.fromString(a.get("start_date", defaults["start_date"]), "yyyy-MM-dd"))
        end = a.get("end_date", "")
        if a.get("date_mode", "range") == "range":
            self.archive_range_enabled.setChecked(True)
            self.archive_end.setDate(QDate.fromString(end or defaults["end_date"], "yyyy-MM-dd"))
        else:
            self.archive_range_enabled.setChecked(False)
            self.archive_end.setDate(QDate.fromString(end or defaults["end_date"], "yyyy-MM-dd"))
        self.archive_folder.setText(a.get("output_dir", self._archive_defaults()["output_dir"]))
        self.archive_start_time.setTime(self.archive_start_time.time().fromString(a.get("start_time", "06:00"), "HH:mm"))
        self.archive_end_time.setTime(self.archive_end_time.time().fromString(a.get("end_time", "23:00"), "HH:mm"))
        mode_index = self.archive_window_finish.findData(
            a.get("window_finish", "finish_segment"))
        self.archive_window_finish.setCurrentIndex(max(0, mode_index))
        self.archive_limit.setValue(float(a.get("max_gb", 500)))
        self._set_archive_pause_button(bool(a.get("paused", False)))
        self.archive_auto_refresh.setChecked(bool(a.get("auto_refresh", True)))
        saved_client_id = SETTINGS.get("twitch_client_id", "")
        if saved_client_id in ("", "95litvelyd4mlshypb9pakhhzm0vyh"):
            saved_client_id = twitch_api.DEFAULT_CLIENT_ID
            SETTINGS["twitch_client_id"] = saved_client_id
            save_settings(SETTINGS)
        self.twitch_client_id.setText(saved_client_id)
        self.twitch_auth_status.setText(
            "Connected to Twitch." if twitch_api.load_refresh_token()
            else "Not connected. Stream IDs are optional, but Twitch authorization enables them.")
        if twitch_api.load_refresh_token():
            QTimer.singleShot(1200, self._resolve_stream_ids)

    def _save_archive_settings(self):
        a = self._archive_settings()
        a.update({
            "streamer": self.archive_streamer.text().strip().lstrip("@"),
            "start_date": self.archive_start.date().toString("yyyy-MM-dd"),
            "end_date": self.archive_end.date().toString("yyyy-MM-dd") if self.archive_range_enabled.isChecked() else "",
            "date_mode": "range" if self.archive_range_enabled.isChecked() else "ongoing",
            "output_dir": self.archive_folder.text().strip(),
            "start_time": self.archive_start_time.time().toString("HH:mm"),
            "end_time": self.archive_end_time.time().toString("HH:mm"),
            "window_finish": self.archive_window_finish.currentData(),
            "max_gb": self.archive_limit.value(),
            "paused": self._archive_settings().get("paused", False),
            "auto_refresh": self.archive_auto_refresh.isChecked(),
        })
        if hasattr(self, "archive_table"):
            for vod in a.get("vods", []):
                if vod.get("status") == "storage-full":
                    vod["status"] = "queued"
                    vod["error"] = ""
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)

    def _choose_archive_folder(self):
        selected = QFileDialog.getExistingDirectory(self, "Choose Twitch VOD folder",
                                                    self.archive_folder.text())
        if selected:
            self.archive_folder.setText(selected)
            self._save_archive_settings()

    def _archive_import_local_vods(self):
        if self.archive_import_worker and self.archive_import_worker.isRunning():
            return
        if self.archive_worker and self.archive_worker.isRunning():
            QMessageBox.information(
                self, "Import downloaded VODs",
                "Wait until the Twitch archive download has stopped before importing local videos.")
            return
        if not mgr.ffmpeg_available():
            QMessageBox.warning(
                self, "Import downloaded VODs",
                "Install ffmpeg in Settings before importing and splitting video files.")
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, "Choose downloaded VOD files", self.archive_folder.text(),
            "Video files (*.mp4 *.mkv *.mov *.webm *.ts *.avi);;All files (*.*)")
        if not files:
            return
        existing_paths = {
            str(Path(vod.get("source_path", "")).resolve()).casefold()
            for vod in self._archive_settings().get("vods", [])
            if vod.get("source") == "local" and vod.get("source_path")
        }
        unique_files = [path for path in files
                        if str(Path(path).resolve()).casefold() not in existing_paths]
        if not unique_files:
            QMessageBox.information(
                self, "Import downloaded VODs",
                "These files are already imported in TubeSage.")
            return
        required = sum(Path(path).stat().st_size for path in unique_files
                       if Path(path).is_file())
        required_gb = required / (1024 ** 3)
        answer = QMessageBox.question(
            self, "Import downloaded VODs",
            f"TubeSage will create six-hour episode files in the archive folder and "
            f"keep the original files. This needs about {required_gb:.1f} GB of extra "
            "space while splitting. You can delete each original from its VOD row "
            "afterward. Continue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer != QMessageBox.Yes:
            return
        self._save_archive_settings()
        archive = self._archive_settings()
        self._archive_imported_count = 0
        self._archive_import_failed_count = 0
        self.archive_import_button.setEnabled(False)
        self.archive_status.setText(f"Importing {len(unique_files)} local VOD file(s)…")
        self.archive_import_worker = LocalVodImportWorker(
            unique_files, archive.get("output_dir", ""),
            float(archive.get("max_gb", 500)), self)
        self.archive_import_worker.progress.connect(self.archive_status.setText)
        self.archive_import_worker.imported.connect(self._archive_local_vod_imported)
        self.archive_import_worker.failed.connect(self._archive_local_vod_import_failed)
        self.archive_import_worker.finished.connect(self._archive_local_import_finished)
        self.archive_import_worker.start()

    def _archive_local_vod_imported(self, vod: dict):
        archive = self._archive_settings()
        archive.setdefault("vods", []).append(vod)
        archive["vods"].sort(
            key=lambda item: (str(item.get("date", "")), str(item.get("id", ""))))
        SETTINGS["twitch_archive"] = archive
        save_settings(SETTINGS)
        self._archive_imported_count += 1
        self._refresh_archive_table()

    def _archive_local_vod_import_failed(self, source: str, error: str):
        self._archive_import_failed_count += 1
        self.archive_status.setText(f"Could not import {Path(source).name}: {error}")

    def _archive_local_import_finished(self):
        if self.archive_import_button:
            self.archive_import_button.setEnabled(True)
        self.archive_status.setText(
            f"Local import finished: {self._archive_imported_count} imported, "
            f"{self._archive_import_failed_count} failed. Originals are retained "
            "until you delete them from their VOD rows.")
        self._refresh_archive_table()

    def _archive_search(self):
        if self.archive_search and self.archive_search.isRunning():
            return
        self._save_archive_settings()
        a = self._archive_settings()
        if not a["streamer"]:
            self.archive_status.setText("Enter a Twitch channel login first.")
            return
        self.archive_search = VodSearchWorker(a["streamer"], a["start_date"], a["end_date"], self)
        self.archive_search.progress.connect(self.archive_status.setText)
        self.archive_search.failed.connect(self._archive_search_failed)
        self.archive_search.found.connect(self._archive_search_finished)
        self.archive_search.start()

    def _archive_search_failed(self, error: str):
        self.archive_status.setText(f"Twitch search failed: {error}")

    def _archive_search_finished(self, found: list):
        a = self._archive_settings()
        existing = {str(v.get("id")): v for v in a.get("vods", [])}
        added = 0
        for vod in found:
            old = existing.get(str(vod["id"]))
            if old:
                is_live_now = vod.get("status") == "live"
                was_live = old.get("status") == "live"
                vod.update(old)
                if is_live_now and old.get("status") not in ("done", "downloaded"):
                    vod["status"] = "live"
                elif was_live and not is_live_now:
                    vod["status"] = "found"
                    vod["error"] = ""
            else:
                added += 1
            existing[str(vod["id"])] = vod
        a["vods"] = sorted(existing.values(), key=lambda v: (v.get("date", ""), v.get("id", "")))
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()
        if twitch_api.load_refresh_token():
            self._resolve_stream_ids()
        self.archive_status.setText(
            f"Found {len(found)} VODs in this date selection; {added} new. "
            "Selecting a VOD queues it automatically; selected VODs download in date order.")

    def _refresh_archive_table(self):
        if not hasattr(self, "archive_table"):
            return
        vods = sorted(self._archive_settings().get("vods", []),
                      key=lambda vod: (str(vod.get("date", "")), str(vod.get("id", ""))))
        vertical = self.archive_table.verticalScrollBar().value()
        horizontal = self.archive_table.horizontalScrollBar().value()
        current = self.archive_table.currentItem()
        current_id = str(current.data(0, Qt.UserRole)) if current else ""
        current_segment = current.data(0, Qt.UserRole + 1) if current else None
        expanded = {str(self.archive_table.topLevelItem(i).data(0, Qt.UserRole))
                    for i in range(self.archive_table.topLevelItemCount())
                    if self.archive_table.topLevelItem(i).isExpanded()}
        self.archive_table.clear()
        self.archive_table.blockSignals(True)
        for vod in vods:
            status = vod.get("status", "queued")
            status_label = {
                "downloaded": "Downloaded",
                "done": "Uploaded",
                "downloading": "Downloading",
                "paused": "Paused",
                "error": "Error",
                "storage-full": "Storage full",
                "live": "Live now",
                "found": "Found - select to download",
            }.get(status, "Queued")
            details = vod.get("error", "")
            if status == "downloaded":
                details = "Ready to upload in YouTube Studio"
            elif status == "done":
                details = "All segments uploaded"
            vod_id = str(vod.get("id", ""))
            stream_id = str(vod.get("stream_id", ""))
            done = {int(i) for i in vod.get("segments_done", [])}
            count = len(twitch_archive.segment_spans(vod))
            current_segment = vod.get("current_segment")
            if status in ("downloading", "paused") and isinstance(current_segment, int):
                prefix = "Downloading" if status == "downloading" else "Paused at"
                status_label = f"{prefix} E{current_segment + 1}/{count}"
            local_import = vod.get("source") == "local"
            title_label = (f"{vod.get('title', '')} · Imported ID {vod_id}"
                           if local_import else f"{vod.get('title', '')} · VOD ID {vod_id}")
            if stream_id:
                title_label += f" · Stream ID {stream_id}"
            parent = QTreeWidgetItem([title_label, str(vod.get("date", "")),
                                      status_label, f"{len(done)}/{count} segments downloaded",
                                      details or "Segments"])
            parent.setData(0, Qt.UserRole, vod_id)
            if not local_import:
                parent.setFlags(parent.flags() | Qt.ItemIsUserCheckable)
            default_selected = status in ("queued", "paused", "found")
            if not local_import:
                parent.setCheckState(0, Qt.Checked if vod.get("selected", default_selected)
                                     else Qt.Unchecked)
            parent_tooltip = (
                f"Imported file: {vod.get('source_path') or 'original deleted'}\n"
                f"Import ID {vod_id}"
                if local_import else
                f"{vod.get('url', '')}\nVOD ID {vod_id} · "
                f"Stream ID {stream_id or 'not resolved'}")
            parent.setToolTip(0, parent_tooltip)
            vod_downloaded, vod_duration = self._archive_vod_downloaded_seconds(vod)
            self._set_archive_item_progress(
                parent, vod_downloaded / vod_duration, vod_downloaded, vod_duration)
            if stream_id:
                details = f"{details} · Stream ID {stream_id}" if details else f"Stream ID {stream_id}"
                parent.setText(4, details)
            self.archive_table.addTopLevelItem(parent)
            if local_import:
                delete_original = QPushButton(
                    "Original deleted" if vod.get("source_deleted") else "Delete original")
                delete_original.setEnabled(
                    bool(vod.get("source_path")) and not vod.get("source_deleted"))
                delete_original.clicked.connect(
                    lambda _checked=False, vid=vod_id:
                    self._archive_delete_original(vid))
                delete_original.setToolTip(
                    "Delete only the imported source file; split episode files stay in TubeSage.")
                self.archive_table.setItemWidget(parent, 4, delete_original)
            folder = twitch_archive.vod_folder(self._archive_settings().get("output_dir", ""), vod)
            uploaded = {int(i) for i in vod.get("segments_uploaded", [])}
            for segment in range(count):
                files = twitch_archive.segment_files(folder, vod, segment)
                checkpoint_total = twitch_archive.segment_checkpoint_count(vod, segment)
                checkpoint_done = twitch_archive.completed_checkpoints(folder, segment, vod)
                downloaded = segment in done or any(
                    not path.name.endswith((".part", ".ytdl"))
                    and twitch_archive.segment_file_is_complete(path, vod, segment)
                    for path in files)
                if downloaded:
                    done.add(segment)
                label = f"E{segment + 1}"
                if status in ("downloading", "paused") and current_segment == segment:
                    label += " - DOWNLOADING NOW" if status == "downloading" else " - PAUSED HERE"
                    if checkpoint_done:
                        saved = checkpoint_done * twitch_archive.CHECKPOINT_SECONDS
                        hours, remainder = divmod(saved, 3600)
                        minutes = remainder // 60
                        label += (f" - {hours}h {minutes:02d}m saved "
                                  f"({checkpoint_done}/{checkpoint_total} checkpoints)")
                label += f" - {files[0].name}" if files else " - not downloaded"
                child = QTreeWidgetItem([label, "", "", "", ""])
                child.setData(0, Qt.UserRole, vod_id)
                child.setData(0, Qt.UserRole + 1, segment)
                child.setToolTip(
                    0, f"{'Import' if local_import else 'VOD'} ID {vod_id} · "
                       f"Episode {segment + 1}")
                child.setFlags(child.flags() & ~Qt.ItemIsSelectable)
                parent.addChild(child)
                segment_seconds, segment_duration, _ = (
                    self._archive_segment_downloaded_seconds(vod, segment, folder))
                self._set_archive_item_progress(
                    child, segment_seconds / max(1, segment_duration),
                    segment_seconds, segment_duration)
                downloaded_box = QCheckBox("Downloaded")
                downloaded_box.setChecked(downloaded)
                downloaded_box.setEnabled(False)
                downloaded_box.setToolTip("Checked automatically when the segment file is complete")
                downloaded_box.toggled.connect(
                    lambda checked, vid=vod_id, seg=segment: self._archive_set_segment_downloaded(
                        vid, seg, checked))
                self.archive_table.setItemWidget(child, 2, downloaded_box)
                uploaded_box = QCheckBox("Uploaded")
                uploaded_box.setChecked(segment in uploaded)
                uploaded_box.setEnabled(downloaded)
                uploaded_box.toggled.connect(
                    lambda checked, vid=vod_id, seg=segment: self._archive_set_segment_uploaded(
                        vid, seg, checked))
                self.archive_table.setItemWidget(child, 3, uploaded_box)
                actions = QWidget(self.archive_table)
                actions_layout = QHBoxLayout(actions)
                actions_layout.setContentsMargins(2, 0, 2, 0)
                next_button = QPushButton("Download next")
                next_button.setToolTip(
                    "One-time override: download this segment next. Normal selection and resume use date order.")
                next_button.setEnabled(segment not in done and segment not in uploaded)
                if local_import:
                    next_button.setEnabled(False)
                    next_button.setToolTip(
                        "This episode came from a local import and cannot be downloaded from Twitch.")
                next_button.clicked.connect(
                    lambda _checked=False, vid=vod_id, seg=segment:
                    self._archive_queue_segment(vid, seg))
                actions_layout.addWidget(next_button)
                restart_button = QPushButton("Restart from beginning")
                restart_button.setEnabled(not local_import and segment not in uploaded)
                restart_button.setToolTip(
                    "Delete this episode's partial files and checkpoints, then start this episode again from 00:00.")
                restart_button.clicked.connect(
                    lambda _checked=False, vid=vod_id, seg=segment:
                    self._archive_restart_segment(vid, seg))
                actions_layout.addWidget(restart_button)
                delete_button = QPushButton("Delete")
                active_segment = self._archive_settings().get("active_segment")
                is_active_segment = (
                    isinstance(active_segment, dict)
                    and str(active_segment.get("vod_id")) == vod_id
                    and int(active_segment.get("segment", -1)) == segment
                    and self.archive_worker is not None
                    and self.archive_worker.isRunning())
                delete_button.setEnabled(not is_active_segment)
                if is_active_segment:
                    delete_button.setToolTip(
                        "Pause or restart this active episode before deleting its files.")
                delete_button.clicked.connect(
                    lambda _checked=False, vid=vod_id, seg=segment:
                    self._archive_delete_segment(vid, seg))
                actions_layout.addWidget(delete_button)
                self.archive_table.setItemWidget(child, 4, actions)
            vod["segments_done"] = sorted(done)
            parent.setExpanded(vod_id in expanded)
        self.archive_table.blockSignals(False)
        active = next((v for v in vods if v.get("status") == "downloading"
                       and isinstance(v.get("current_segment"), int)), None)
        if active is None:
            active = next((v for v in vods if v.get("status") == "paused"
                           and isinstance(v.get("current_segment"), int)), None)
        if active:
            segment = active["current_segment"]
            total = len(twitch_archive.segment_spans(active))
            verb = "Downloading" if active.get("status") == "downloading" else "Paused at"
            self.archive_current.setText(
                f"{verb}: {active.get('title', '')} ({active.get('date', '')}) - "
                f"E{segment + 1}/{total} - "
                f"checkpoint {twitch_archive.completed_checkpoints(twitch_archive.vod_folder(self._archive_settings().get('output_dir', ''), active), segment, active)}/"
                f"{twitch_archive.segment_checkpoint_count(active, segment)} - "
                f"Twitch VOD ID {str(active.get('id', '')).removeprefix('v')}")
            self.archive_current.setToolTip(self.archive_current.text())
            self._archive_update_media_progress(active, segment)
        else:
            self.archive_current.setText("Current download: no segment is active.")
            self.archive_current.setToolTip(self.archive_current.text())
            self.archive_media_progress.setText("Segment media downloaded: —")
        if current_id:
            for row_index in range(self.archive_table.topLevelItemCount()):
                parent = self.archive_table.topLevelItem(row_index)
                if str(parent.data(0, Qt.UserRole)) != current_id:
                    continue
                target = parent
                if current_segment is not None:
                    for child_index in range(parent.childCount()):
                        candidate = parent.child(child_index)
                        if candidate.data(0, Qt.UserRole + 1) == current_segment:
                            target = candidate
                            break
                self.archive_table.setCurrentItem(target)
                break
        QTimer.singleShot(0, lambda v=vertical, h=horizontal: (
            self.archive_table.verticalScrollBar().setValue(v),
            self.archive_table.horizontalScrollBar().setValue(h)))

    def _archive_item_changed(self, item):
        if item.column() != 0 or item.parent() is not None:
            return
        vod_id = str(item.data(Qt.UserRole))
        a = self._archive_settings()
        for vod in a.get("vods", []):
            if str(vod.get("id")) == vod_id:
                vod["selected"] = item.checkState() == Qt.Checked
                if item.checkState() == Qt.Checked and vod.get("status") in (
                        "error", "storage-full"):
                    vod["status"] = "queued"
                    vod["error"] = ""
                break
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._archive_selection_changed()

    def _archive_selection_changed(self):
        a = self._archive_settings()
        self._archive_manual_priority = None
        if self.archive_worker and self.archive_worker.isRunning():
            if not a.get("paused", False):
                self._resume_after_pause = True
                self.archive_status.setText(
                    "Selection saved. The active episode will continue; selected VODs will be queued when it finishes.")
            selected_by_id = {str(vod.get("id")): bool(vod.get("selected", False))
                              for vod in a.get("vods", [])}
            for queued_vod in self.archive_worker.vods:
                vod_id = str(queued_vod.get("id", ""))
                if vod_id in selected_by_id:
                    queued_vod["selected"] = selected_by_id[vod_id]
        elif not a.get("paused", False):
            QTimer.singleShot(0, self._archive_tick)

    def _archive_download_selected(self):
        a = self._archive_settings()
        checked_ids = set()
        for row in range(self.archive_table.topLevelItemCount()):
            item = self.archive_table.topLevelItem(row)
            if item.checkState(0) == Qt.Checked:
                checked_ids.add(str(item.data(0, Qt.UserRole)))
        for vod in a.get("vods", []):
            if vod.get("source") != "local" and vod.get("status") not in (
                    "downloaded", "done", "live"):
                vod["selected"] = str(vod.get("id")) in checked_ids
                if vod["selected"] and vod.get("status") in ("error", "storage-full"):
                    vod["status"] = "queued"
                    vod["error"] = ""
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        if a.get("paused", False):
            self.archive_status.setText(
                "Selection saved. Choose Resume downloads to start the selected VODs.")
        elif self.archive_worker and self.archive_worker.isRunning():
            self._resume_after_pause = True
            selected_by_id = {str(vod.get("id")): bool(vod.get("selected", False))
                              for vod in a.get("vods", [])}
            for queued_vod in self.archive_worker.vods:
                vod_id = str(queued_vod.get("id", ""))
                if vod_id in selected_by_id:
                    queued_vod["selected"] = selected_by_id[vod_id]
            self.archive_status.setText(
                "Selection saved. Selected VODs will be queued after the active episode.")
        else:
            self._archive_tick()

    def _archive_find_vod(self, vod_id: str):
        a = self._archive_settings()
        vod = next((v for v in a.get("vods", []) if str(v.get("id")) == str(vod_id)), None)
        return a, vod

    def _archive_set_segment_downloaded(self, vod_id: str, segment: int, downloaded: bool):
        a, vod = self._archive_find_vod(vod_id)
        if not vod:
            return
        done = {int(i) for i in vod.get("segments_done", [])}
        if downloaded:
            files = twitch_archive.segment_files(twitch_archive.vod_folder(a["output_dir"], vod),
                                                 vod, segment)
            if not any(not path.name.endswith((".part", ".ytdl"))
                       and twitch_archive.segment_file_is_complete(path, vod, segment)
                       for path in files):
                QMessageBox.information(self, "TubeSage", "The completed segment file was not found.")
                self._refresh_archive_table()
                return
            done.add(segment)
        else:
            done.discard(segment)
        vod["segments_done"] = sorted(done)
        count = len(twitch_archive.segment_spans(vod))
        if all(i in done for i in range(count)):
            vod["status"] = "downloaded"
            vod["selected"] = False
            vod["error"] = ""
        elif vod.get("status") in ("downloaded", "done"):
            if vod.get("source") == "local":
                vod["status"] = "paused"
                vod["selected"] = False
                vod["error"] = "An episode is marked incomplete. Re-import the original file to create it again."
            else:
                vod["status"] = "queued"
                vod["selected"] = True
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()

    def _archive_set_segment_uploaded(self, vod_id: str, segment: int, uploaded: bool):
        a, vod = self._archive_find_vod(vod_id)
        if not vod:
            return
        segments = {int(i) for i in vod.get("segments_uploaded", [])}
        if uploaded:
            done = {int(i) for i in vod.get("segments_done", [])}
            files = twitch_archive.segment_files(twitch_archive.vod_folder(a["output_dir"], vod),
                                                 vod, segment)
            if segment not in done or not any(
                    not path.name.endswith((".part", ".ytdl")) for path in files):
                QMessageBox.information(self, "TubeSage", "Mark the completed segment as downloaded first.")
                self._refresh_archive_table()
                return
            segments.add(segment)
        else:
            segments.discard(segment)
        vod["segments_uploaded"] = sorted(segments)
        count = len(twitch_archive.segment_spans(vod))
        if all(i in segments for i in range(count)) and vod.get("status") == "downloaded":
            vod["status"] = "done"
        elif vod.get("status") == "done":
            vod["status"] = "downloaded"
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()

    def _archive_remove_segment_files(self, a: dict, vod: dict, segment: int):
        folder = twitch_archive.vod_folder(a.get("output_dir", ""), vod)
        files = twitch_archive.segment_files(folder, vod, segment)
        workspace = twitch_archive.checkpoint_workspace(folder, segment)
        errors = []
        for path in files:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
        if workspace.exists():
            try:
                shutil.rmtree(workspace)
                if not any(workspace.parent.iterdir()):
                    workspace.parent.rmdir()
            except OSError as exc:
                errors.append(f"Checkpoint data: {exc}")
        return files, workspace, errors

    def _archive_delete_segment(self, vod_id: str, segment: int):
        a, vod = self._archive_find_vod(vod_id)
        if not vod:
            return
        active = a.get("active_segment")
        if (self.archive_worker and self.archive_worker.isRunning()
                and isinstance(active, dict)
                and str(active.get("vod_id")) == str(vod_id)
                and int(active.get("segment", -1)) == int(segment)):
            QMessageBox.information(
                self, "TubeSage",
                "This episode is currently being written. Use Restart from beginning, or pause downloads, before deleting it.")
            return
        folder = twitch_archive.vod_folder(a.get("output_dir", ""), vod)
        files = twitch_archive.segment_files(folder, vod, segment)
        workspace = twitch_archive.checkpoint_workspace(folder, segment)
        if not files and not workspace.exists():
            return
        summary = [path.name for path in files]
        if workspace.exists():
            summary.append(f"Checkpoint data: {workspace}")
        confirm = QMessageBox.question(self, "Delete segment files?",
                                       "Permanently delete these files?\n\n" +
                                       "\n".join(summary))
        if confirm != QMessageBox.Yes:
            return
        _files, _workspace, errors = self._archive_remove_segment_files(a, vod, segment)
        if errors:
            QMessageBox.warning(self, "TubeSage", "Some files could not be deleted:\n\n"
                                + "\n".join(errors))
            return
        done = {int(i) for i in vod.get("segments_done", [])}
        uploaded = {int(i) for i in vod.get("segments_uploaded", [])}
        if segment not in uploaded:
            done.discard(segment)
            vod["segments_done"] = sorted(done)
        if vod.get("status") in ("downloaded", "done") and segment not in uploaded:
            if vod.get("source") == "local":
                vod["status"] = "paused"
                vod["selected"] = False
                vod["error"] = "An episode was deleted. Re-import the original file to create it again."
            else:
                vod["status"] = "queued"
                vod["selected"] = True
        for key in ("active_segment",):
            priority = a.get(key)
            if (isinstance(priority, dict) and str(priority.get("vod_id")) == str(vod_id)
                    and int(priority.get("segment", -1)) == int(segment)):
                a.pop(key, None)
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()

    def _archive_restart_segment(self, vod_id: str, segment: int):
        if self._archive_restart_pending:
            return
        a, vod = self._archive_find_vod(vod_id)
        if not vod or vod.get("source") == "local":
            return
        if int(segment) in {int(value) for value in vod.get("segments_uploaded", [])}:
            QMessageBox.information(
                self, "TubeSage",
                "This episode is marked as uploaded. Delete it if you only want to remove the local file.")
            return
        folder = twitch_archive.vod_folder(a.get("output_dir", ""), vod)
        files = twitch_archive.segment_files(folder, vod, segment)
        workspace = twitch_archive.checkpoint_workspace(folder, segment)
        summary = [path.name for path in files]
        if workspace.exists():
            summary.extend(path.name for path in workspace.iterdir() if path.is_file())
        detail = "\n".join(summary) if summary else "No existing episode files; this queues a fresh download."
        answer = QMessageBox.question(
            self, "Restart episode from the beginning?",
            f"TubeSage will delete only Episode {segment + 1}'s files and checkpoints, "
            f"then download it again from the beginning.\n\n{detail}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        pending = {"vod_id": str(vod_id), "segment": int(segment)}
        if self.archive_worker and self.archive_worker.isRunning():
            self._archive_restart_pending = pending
            self._resume_after_pause = False
            self.archive_status.setText(
                f"Stopping archive workers safely before restarting E{segment + 1} from the beginning…")
            self.archive_worker.pause()
            return
        self._archive_apply_restart(pending)

    def _archive_apply_restart(self, pending: dict):
        vod_id = str(pending["vod_id"])
        segment = int(pending["segment"])
        a, vod = self._archive_find_vod(vod_id)
        if not vod:
            return
        _files, _workspace, errors = self._archive_remove_segment_files(a, vod, segment)
        if errors:
            vod["status"] = "error"
            vod["selected"] = False
            vod["error"] = "Could not clear the episode before restart: " + "; ".join(errors)
            QMessageBox.warning(self, "TubeSage", vod["error"])
        else:
            done = {int(value) for value in vod.get("segments_done", [])}
            done.discard(segment)
            vod["segments_done"] = sorted(done)
            uploaded = {int(value) for value in vod.get("segments_uploaded", [])}
            uploaded.discard(segment)
            vod["segments_uploaded"] = sorted(uploaded)
            vod["status"] = "queued"
            vod["selected"] = True
            vod["error"] = ""
            vod.pop("current_segment", None)
            self._archive_manual_priority = {"vod_id": vod_id, "segment": segment}
            self._archive_checkpoint_times = {
                key: value for key, value in self._archive_checkpoint_times.items()
                if key[:2] != (vod_id, segment)
            }
            self.archive_status.setText(
                f"E{segment + 1} cleared. It will restart from the beginning.")
        active = a.get("active_segment")
        if isinstance(active, dict):
            a.pop("active_segment", None)
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()
        if not errors and not a.get("paused", False):
            QTimer.singleShot(0, self._archive_tick)

    def _archive_set_selection(self, selected: bool):
        a = self._archive_settings()
        for vod in a.get("vods", []):
            if (vod.get("source") != "local"
                    and vod.get("status") not in ("downloaded", "done", "live")):
                vod["selected"] = selected
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()
        self._archive_selection_changed()

    def _archive_select_all(self):
        self._archive_set_selection(True)

    def _archive_clear_selection(self):
        self._archive_set_selection(False)

    def _selected_archive_vod(self):
        item = self.archive_table.currentItem()
        if item is None:
            return None
        if item.parent() is not None:
            item = item.parent()
        vod_id = item.data(0, Qt.UserRole)
        return next((v for v in self._archive_settings().get("vods", [])
                     if str(v.get("id")) == str(vod_id)), None)

    def _archive_open_twitch(self, *_args):
        vod = self._selected_archive_vod()
        if not vod:
            return
        if vod.get("source") == "local":
            source = Path(vod.get("source_path", ""))
            if source.is_file():
                os.startfile(str(source))
            else:
                QMessageBox.information(
                    self, "TubeSage", "The original file was deleted or moved. Open the VOD folder to view its episodes.")
        elif vod.get("url"):
            webbrowser.open(vod["url"])

    def _archive_delete_original(self, vod_id: str):
        _archive, vod = self._archive_find_vod(vod_id)
        if not vod or vod.get("source") != "local":
            return
        source = Path(vod.get("source_path", ""))
        if not source.is_file():
            vod["source_path"] = ""
            vod["source_deleted"] = True
            SETTINGS["twitch_archive"] = _archive
            save_settings(SETTINGS)
            self._refresh_archive_table()
            QMessageBox.information(self, "TubeSage", "The original file is already unavailable.")
            return
        answer = QMessageBox.question(
            self, "Delete original VOD?",
            f"Permanently delete this original file? The split episodes in TubeSage "
            f"will be kept.\n\n{source}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        try:
            source.unlink()
        except OSError as exc:
            QMessageBox.warning(self, "TubeSage", f"Could not delete the original file: {exc}")
            return
        vod["source_path"] = ""
        vod["source_deleted"] = True
        SETTINGS["twitch_archive"] = _archive
        save_settings(SETTINGS)
        self._refresh_archive_table()
        self.archive_status.setText(
            f"Deleted the original file; {vod.get('title', 'The VOD')} episode files remain.")

    def _archive_open_folder(self):
        vod = self._selected_archive_vod()
        if not vod:
            return
        folder = twitch_archive.vod_folder(self.archive_folder.text(), vod)
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(str(folder))

    def _archive_retry_failed(self):
        for vod in self._archive_settings().get("vods", []):
            if vod.get("status") == "error" and vod.get("source") != "local":
                vod["status"] = "queued"
                vod["selected"] = True
                vod["error"] = ""
        self._save_archive_settings()
        self._refresh_archive_table()
        self._archive_selection_changed()

    def _archive_queue_segment(self, vod_id: str, segment: int):
        a, vod = self._archive_find_vod(vod_id)
        if not vod:
            return
        done = {int(i) for i in vod.get("segments_done", [])}
        uploaded = {int(i) for i in vod.get("segments_uploaded", [])}
        if segment in done or segment in uploaded:
            return
        self._archive_manual_priority = {"vod_id": str(vod_id), "segment": int(segment)}
        vod["selected"] = True
        if vod.get("status") in ("found", "error", "storage-full", "live"):
            vod["status"] = "queued"
            vod["error"] = ""
        a["paused"] = False
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._set_archive_pause_button(False)
        self.archive_status.setText(f"Queued E{segment + 1} as the next segment.")
        if self.archive_worker and self.archive_worker.isRunning():
            self._resume_after_pause = True
            self.archive_worker.pause()
        else:
            self._archive_tick()

    def _archive_finish_current_episode(self):
        if self.archive_worker and self.archive_worker.isRunning():
            if self.archive_worker.finish_current_episode():
                self.archive_finish_button.setEnabled(False)
                self.archive_status.setText(
                    "Stopping checkpoint downloads and assembling the complete saved part.")
            else:
                self.archive_status.setText(
                    "The active episode is already being assembled or cannot be safely changed.")
            return
        a = self._archive_settings()
        active = a.get("active_segment")
        vod_id = str(active.get("vod_id", "")) if isinstance(active, dict) else ""
        _archive, vod = self._archive_find_vod(vod_id) if vod_id else (a, None)
        if vod is None:
            vod = next((item for item in a.get("vods", [])
                        if item.get("selected") and item.get("current_segment") is not None
                        and item.get("status") in ("paused", "error", "queued")), None)
            if vod:
                vod_id = str(vod.get("id", ""))
        if not vod:
            self.archive_status.setText(
                "No paused episode with saved checkpoints is available to finish.")
            return
        segment = (int(active.get("segment", vod.get("current_segment", 0)))
                   if isinstance(active, dict) and str(active.get("vod_id")) == vod_id
                   else int(vod.get("current_segment", 0)))
        vod["selected"] = True
        self._resume_after_pause = False
        self.archive_worker = ArchiveDownloadWorker(
            [dict(vod)], a["output_dir"], a["start_time"], a["end_time"],
            float(a["max_gb"]), int(SETTINGS.get("download_speed_limit_kbs", 0)),
            str(a.get("window_finish", "finish_segment")), self,
            finish_only=(vod_id, segment))
        self._connect_archive_worker(self.archive_worker)
        self.archive_finish_button.setEnabled(False)
        self.archive_status.setText(
            f"Validating saved checkpoints and finishing E{segment + 1}.")
        self.archive_worker.start()

    def _archive_diagnostics(self):
        if (self.archive_diagnostics_worker
                and self.archive_diagnostics_worker.isRunning()):
            return
        a = self._archive_settings()
        active = a.get("active_segment")
        relevant = [vod for vod in a.get("vods", [])
                    if vod.get("selected") or vod.get("status") in
                    ("downloading", "paused", "error")]
        if not relevant:
            QMessageBox.information(self, "Archive health", "There are no selected archive VODs to inspect.")
            return
        self.archive_diagnostics_button.setEnabled(False)
        self.archive_status.setText("Checking saved archive files...")
        self.archive_diagnostics_worker = ArchiveDiagnosticsWorker(
            [dict(vod) for vod in relevant], a.get("output_dir", ""),
            bool(a.get("paused", False)), active,
            int(SETTINGS.get("download_speed_limit_kbs", 0)),
            (str(a.get("start_time", "")), str(a.get("end_time", ""))), self)
        self.archive_diagnostics_worker.progress.connect(self.archive_status.setText)
        self.archive_diagnostics_worker.report_ready.connect(self._show_archive_diagnostics)
        self.archive_diagnostics_worker.finished.connect(
            lambda: self.archive_diagnostics_button.setEnabled(True))
        self.archive_diagnostics_worker.start()

    def _show_archive_diagnostics(self, report: str):
        dialog = QDialog(self)
        dialog.setWindowTitle("TubeSage archive health report")
        dialog.resize(760, 560)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(report)
        layout.addWidget(text)
        buttons = QHBoxLayout()
        copy = QPushButton("Copy report")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(report))
        buttons.addWidget(copy)
        save = QPushButton("Save report...")
        save.clicked.connect(lambda: self._save_archive_diagnostics(report))
        buttons.addWidget(save)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        dialog.exec()

    def _save_archive_diagnostics(self, report: str):
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save archive health report", "TubeSage-archive-health.txt",
            "Text files (*.txt)")
        if not path:
            return
        try:
            Path(path).write_text(report, encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Archive health", f"Could not save report: {exc}")

    def _connect_archive_worker(self, worker: ArchiveDownloadWorker):
        worker.progress.connect(self._archive_progress_changed)
        worker.download_speed.connect(self._archive_download_speed_changed)
        worker.checkpoint_started.connect(self._archive_checkpoint_started)
        worker.checkpoint_progress.connect(self._archive_checkpoint_progress)
        worker.segment_started.connect(self._archive_segment_started)
        worker.changed.connect(self._archive_state_changed)
        worker.segment_done.connect(self._archive_segment_done)
        worker.segment_rebased.connect(self._archive_segment_rebased)
        worker.stopped.connect(self._archive_worker_stopped)
        worker.finished.connect(self._archive_worker_finished)

    def _archive_segment_rebased(self, vod_id: str, plan: dict):
        a, vod = self._archive_find_vod(vod_id)
        if not vod:
            return
        vod.update(plan)
        vod["status"] = "paused"
        vod["selected"] = True
        vod["error"] = ""
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self.archive_status.setText(
            f"Finished a short episode at {twitch_archive.format_timestamp(plan['cutoff'])}; "
            "later episodes were renumbered and the remaining VOD will be split into six-hour episodes.")
        self._refresh_archive_table()

    def _archive_tick(self):
        if self.archive_worker and self.archive_worker.isRunning():
            return
        if self.twitch_metadata_worker and self.twitch_metadata_worker.isRunning():
            return
        a = self._archive_settings()
        if a.get("paused", False):
            return
        archive_vods = sorted(a.get("vods", []),
                              key=lambda vod: (str(vod.get("date", "")),
                                              str(vod.get("id", ""))))
        pending = []
        changed = a.pop("next_segment", None) is not None
        for vod in archive_vods:
            if vod.get("source") == "local":
                continue
            if not vod.get("selected", vod.get("status") in ("queued", "paused")):
                continue
            if vod.get("status") == "live":
                continue
            if vod.get("status") == "error":
                self.archive_status.setText(
                    f"{vod.get('title', 'A selected VOD')} has an error. Retry it before later VODs can start.")
                break
            count = len(twitch_archive.segment_spans(vod))
            complete = {int(i) for i in vod.get("segments_uploaded", [])
                        if 0 <= int(i) < count}
            folder = twitch_archive.vod_folder(a.get("output_dir", ""), vod)
            for segment in range(count):
                files = twitch_archive.segment_files(folder, vod, segment)
                if any(not path.name.endswith((".part", ".ytdl"))
                       and twitch_archive.segment_file_is_complete(path, vod, segment)
                       for path in files):
                    complete.add(segment)
            normalized = sorted(complete)
            if normalized != sorted(int(i) for i in vod.get("segments_done", [])):
                vod["segments_done"] = normalized
                changed = True
            if len(complete.intersection(range(count))) >= count:
                vod["selected"] = False
                vod["status"] = ("done" if all(
                    i in set(int(s) for s in vod.get("segments_uploaded", []))
                    for i in range(count)) else "downloaded")
                changed = True
                continue
            pending.append(dict(vod))
        if changed:
            SETTINGS["twitch_archive"] = a
            save_settings(SETTINGS)
            self._refresh_archive_table()
        if not pending:
            return
        priority = self._archive_manual_priority
        priority_vod = next((vod for vod in pending
                             if isinstance(priority, dict)
                             and str(vod.get("id")) == str(priority.get("vod_id"))), None)
        if priority_vod and isinstance(priority.get("segment"), int):
            priority_vod["priority_segment"] = int(priority["segment"])
            pending.sort(key=lambda vod: str(vod.get("id")) != str(priority["vod_id"]))
        self._save_archive_settings()
        a = self._archive_settings()
        self.archive_worker = ArchiveDownloadWorker(
            pending, a["output_dir"], a["start_time"], a["end_time"],
            float(a["max_gb"]), int(SETTINGS.get("download_speed_limit_kbs", 0)),
            str(a.get("window_finish", "finish_segment")), self)
        self._connect_archive_worker(self.archive_worker)
        self.archive_worker.start()
        self._refresh_speed_limit_status()

    def _set_archive_pause_button(self, paused: bool):
        self.archive_pause_button.setEnabled(not paused)
        self.archive_resume_button.setEnabled(paused)

    def _archive_pause(self):
        a = self._archive_settings()
        a["paused"] = True
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._set_archive_pause_button(True)
        if self.archive_worker and self.archive_worker.isRunning():
            self.archive_worker.pause()
        else:
            self.archive_status.setText("Downloads paused. Choose Resume downloads to continue.")

    def _archive_resume(self):
        a = self._archive_settings()
        a["paused"] = False
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._set_archive_pause_button(False)
        self.archive_status.setText("Downloads resumed.")
        if self.archive_worker and self.archive_worker.isRunning():
            self._resume_after_pause = True
        else:
            self._archive_tick()

    def _archive_worker_stopped(self):
        self.archive_finish_button.setEnabled(True)
        if self._archive_settings().get("paused", False):
            self.archive_status.setText("Downloads paused. Choose Resume downloads to continue.")

    def _archive_worker_finished(self):
        self.archive_finish_button.setEnabled(True)
        self._rename_stream_id_segments()
        self._refresh_speed_limit_status()
        if not self.archive_worker or not self.archive_worker.isRunning():
            self.archive_download_speed.setText("Download speed: —")
            self.archive_engine_detail.setText("Download details: —")
        if self._archive_restart_pending:
            pending = self._archive_restart_pending
            self._archive_restart_pending = None
            self._resume_after_pause = False
            self._archive_apply_restart(pending)
            return
        if self._resume_after_pause and not self._archive_settings().get("paused", False):
            self._resume_after_pause = False
            QTimer.singleShot(0, self._archive_tick)
        elif (self.archive_worker and self.archive_worker.finish_completed
              and not self._archive_settings().get("paused", False)):
            QTimer.singleShot(0, self._archive_tick)

    def _rename_stream_id_segments(self):
        a = self._archive_settings()
        for vod in a.get("vods", []):
            twitch_archive.normalize_segment_names(
                twitch_archive.vod_folder(a.get("output_dir", ""), vod), vod)

    def _archive_segment_done(self, vod_id: str, segment: int):
        self._archive_checkpoint_times = {
            key: value for key, value in self._archive_checkpoint_times.items()
            if key[:2] != (str(vod_id), int(segment))
        }
        a = self._archive_settings()
        for vod in a.get("vods", []):
            if str(vod.get("id")) == str(vod_id):
                done = set(vod.get("segments_done", []))
                done.add(int(segment))
                vod["segments_done"] = sorted(done)
                if vod.get("current_segment") == int(segment):
                    vod.pop("current_segment", None)
                priority = self._archive_manual_priority
                if (isinstance(priority, dict) and str(priority.get("vod_id")) == str(vod_id)
                        and int(priority.get("segment", -1)) == int(segment)):
                    self._archive_manual_priority = None
                active = a.get("active_segment")
                if (isinstance(active, dict) and str(active.get("vod_id")) == str(vod_id)
                        and int(active.get("segment", -1)) == int(segment)):
                    a.pop("active_segment", None)
                break
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()

    def _archive_segment_started(self, vod_id: str, segment: int, total: int):
        a = self._archive_settings()
        priority = self._archive_manual_priority
        if (isinstance(priority, dict) and str(priority.get("vod_id")) == str(vod_id)
                and int(priority.get("segment", -1)) == int(segment)):
            self._archive_manual_priority = None
        a["active_segment"] = {"vod_id": str(vod_id), "segment": int(segment)}
        for vod in a.get("vods", []):
            if str(vod.get("id")) == str(vod_id):
                vod["current_segment"] = int(segment)
                vod["status"] = "downloading"
                break
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()

    def _archive_state_changed(self, vod_id: str, state: str, detail: str):
        a = self._archive_settings()
        for vod in a.get("vods", []):
            if str(vod.get("id")) == str(vod_id):
                vod["status"] = state
                vod["error"] = detail if state in ("error", "storage-full") else ""
                if state in ("downloaded", "done", "live"):
                    vod["selected"] = False
                break
        SETTINGS["twitch_archive"] = a
        save_settings(SETTINGS)
        self._refresh_archive_table()

    def closeEvent(self, event):
        if self.archive_import_worker and self.archive_import_worker.isRunning():
            QMessageBox.information(
                self, "Import in progress",
                "Let the local VOD import finish before closing TubeSage. The original file is safe to keep using.")
            event.ignore()
            return
        if self.archive_worker and self.archive_worker.isRunning():
            self.archive_worker.cancel()
            self.archive_worker.wait(5000)
        if self.archive_search and self.archive_search.isRunning():
            self.archive_search.cancel()
            self.archive_search.wait(5000)
        self._save_archive_settings()
        event.accept()

    # ------------------------------------------------------ bootstrap ----
    def _bootstrap(self, with_ffmpeg: bool):
        self.statusBar().showMessage("Downloading engine …")
        self.bootstrap = BootstrapWorker(with_ffmpeg)
        self.bootstrap.step.connect(self.statusBar().showMessage)
        self.bootstrap.done.connect(self._bootstrap_done)
        self.bootstrap.start()

    def _bootstrap_done(self, ok: bool, msg: str):
        self.statusBar().showMessage(msg, 6000)
        self._refresh_engine_labels()
        if not ok:
            QMessageBox.warning(self, "TubeSage", msg)

    # -------------------------------------------------------- doctor ----
    def open_doctor(self, error_text: str, yt_command: str):
        dlg = ErrorDoctorDialog(error_text or "(no error text — describe "
                                "what went wrong)", yt_command, self)
        dlg.exec()

# --------------------------------------------------------------- main ----
def _find_player() -> str | None:
    """A media player that tolerates half-written files (VLC/mpv are ideal)."""
    for name in ("vlc", "mpv"):
        p = shutil.which(name)
        if p:
            return p
    for c in (r"C:\Program Files\VideoLAN\VLC\vlc.exe",
              r"C:\Program Files\MPV\mpv.exe",
              r"C:\Program Files (x86)\Windows Media Player\wmplayer.exe",
              r"C:\Program Files\Windows Media Player\wmplayer.exe"):
        if os.path.exists(c):
            return c
    return None


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("TubeSage")
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())






