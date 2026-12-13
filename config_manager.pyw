"""Local operator UI. The executor's two JSON files remain the source of truth."""
from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys
import hashlib
from PyQt5 import QtCore as C, QtGui as G, QtWidgets as W, QtNetwork as N

from executor_config import CONFIG_ENV, DEFAULT_CONFIG, absolute_path, parse_config
from mcp_plugin_host import (CONFIG_ENV as PLUGIN_ENV, config_path, default_plugin_data, manifest_settings,
                             parse_plugin, parse_registry, prepare_settings, read_manifest)
from mcp_session import open_session, list_all_tools
from windows_runtime import executor_processes, executor_listening, restart_executor

ROOT = Path(__file__).resolve().parent
MODES = {
    "safe": ("安全", "禁用网络、内联脚本和 Shell 扩展。"),
    "trusted": ("受信任", "允许网络访问和开发命令，保留下载与安装确认。"),
    "dangerous": ("危险", "上游会关闭多项权限保护，仅在确有必要时使用。"),
}
ACCESS = {"read_write": "读写", "read_only": "只读", "discovery": "仅发现"}
ACCESS_NAMES = {value: key for key, value in ACCESS.items()}


def read_document(path, default=None):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if default is None:
            raise
        return None, copy.deepcopy(default)
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"配置必须为 JSON 对象：{path}")
    return raw, data


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class Documents:
    def __init__(self):
        self.profile_path = Path(os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG).expanduser().absolute()
        self.profile_bytes, self.profile = read_document(self.profile_path)
        cfg = self.config()
        self.registry_path = config_path() if os.environ.get(PLUGIN_ENV) or not cfg.plugin_config else cfg.plugin_config
        self.registry_path = self.registry_path.absolute()
        self.registry_bytes, self.registry = read_document(self.registry_path, {})
        self.registry.setdefault("mcpServers", {})
        self.registry.setdefault("allowTools", {})
        self.registry.setdefault("skillRoots", [])
        self.saved_profile = copy.deepcopy(self.profile)
        self.saved_registry = copy.deepcopy(self.registry)

    def config(self):
        return parse_config(self.profile, self.profile_path)

    def writable(self):
        cfg = self.config()
        return {cfg.primary_name: cfg.primary_workspace, **cfg.workspaces["read_write"]}

    def route_for(self, path):
        """Choose the existing readable route without probing unrelated disks."""
        cfg = self.config()
        path = Path(path).absolute()
        rows = [(name, root, mode) for mode in ("read_write", "read_only") for name, root in cfg.workspaces[mode].items()]
        rows.sort(key=lambda row: -len(row[1].parts))
        for name, root, mode in rows:
            if path.is_relative_to(root):
                return (Path(name) / path.relative_to(root)).as_posix()
        if cfg.primary_workspace and path.is_relative_to(cfg.primary_workspace):
            relative = path.relative_to(cfg.primary_workspace)
            if relative.parts and relative.parts[0].casefold() in {n.casefold() for roots in cfg.workspaces.values() for n in roots}:
                return None
            return relative.as_posix()
        return None

    def validate(self):
        cfg = self.config()
        launch = self.profile["launch"]
        if cfg.primary_workspace is None or launch["permission_mode"] not in MODES:
            raise ValueError("主工作区或权限模式无效")
        if type(launch["port"]) is not int or not 1 <= launch["port"] <= 65535:
            raise ValueError("端口必须在 1–65535 之间")
        if launch.get("python"):
            absolute_path(launch["python"], "Python")
        for path in launch["exec_allow_roots"]:
            absolute_path(path, "命令附加目录")
        _, errors, roots = parse_registry(self.registry, self.registry_path.parent, self.writable())
        if errors:
            raise ValueError("\n".join(f"{name}: {error}" for name, error in errors.items()))
        if not isinstance(roots, list) or any(not isinstance(root, str) or not root.strip() for root in roots):
            raise ValueError("技能目录配置无效")

    def save(self):
        self.validate()
        changed = []
        for label, path, raw, current, saved in (
            ("执行器", self.profile_path, self.profile_bytes, self.profile, self.saved_profile),
            ("插件", self.registry_path, self.registry_bytes, self.registry, self.saved_registry),
        ):
            if current != saved:
                changed.append((label, path, current))
        if changed:
            for label, path, raw in (("执行器", self.profile_path, self.profile_bytes),
                                     ("插件", self.registry_path, self.registry_bytes)):
                disk = path.read_bytes() if path.exists() else None
                if disk != raw:
                    raise RuntimeError(f"{label}配置已被其他进程修改，请重新加载后再编辑。")
        written = []
        for label, path, current in changed:
            try:
                atomic_write(path, current)
            except OSError as exc:
                raise RuntimeError(f"保存 {label} 失败；已保存：{', '.join(written) or '无'}。\n{exc}") from exc
            if label == "执行器":
                self.profile_bytes = path.read_bytes()
                self.saved_profile = copy.deepcopy(current)
            else:
                self.registry_bytes = path.read_bytes()
                self.saved_registry = copy.deepcopy(current)
            written.append(label)
        return written

STYLE = """
QWidget { color: #21334a; font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 14px; }
QMainWindow, QDialog { background: #ffffff; }
QWidget#sidebar { background: #192d46; }
QWidget#footer { background: #f4f7fb; border-top: 1px solid #dfe6ef; }
QLabel#sideTitle { color: #ffffff; font-size: 20px; font-weight: bold; }
QLabel#pageTitle { color: #172a42; font-size: 27px; font-weight: bold; }
QLabel#section { color: #162b45; font-size: 16px; font-weight: bold; }
QLabel#muted { color: #586d86; font-size: 13px; }
QLabel#runtime { color: #e8f2ff; }
QLabel#status { color: #526982; }
QLabel#notice, QRadioButton#danger { color: #a63728; }
QPushButton { background: transparent; color: #314d70; border: 1px solid transparent;
              padding: 6px 10px; min-height: 21px; }
QPushButton:focus { border-color: #477cbd; }
QPushButton:hover { color: #1158b8; background: #edf4ff; }
QPushButton:pressed, QPushButton:open { background: #dceaff; }
QPushButton#remove:hover { color: #ac3028; background: #fff0ed; }
QPushButton:disabled { color: #929faf; }
QPushButton#primary { background: #195ec5; color: white; padding: 6px 17px; font-weight: bold; }
QPushButton#primary:hover { background: #114fae; }
QPushButton#primary:focus { border-color: #0d3166; }
QPushButton#primary:pressed, QPushButton#primary:open { background: #0b408f; }
QPushButton#primary:disabled { color: #76869a; background: #e0e7f0; }
QPushButton#nav, QPushButton#restart { color: #c6d6eb; text-align: left; padding: 12px 18px;
                                       border-left: 3px solid transparent; font-size: 15px; }
QPushButton#nav:hover, QPushButton#restart:hover { background: #233e5d; color: white; }
QPushButton#nav:checked { border-left-color: #86c5ff; color: white; background: #2a496d; font-weight: bold; }
QPushButton#nav:pressed, QPushButton#restart:pressed { background: #345981; }
QPushButton#nav:disabled, QPushButton#restart:disabled { color: #8da1ba; }
QComboBox, QSpinBox { min-height: 33px; padding: 0 8px; background: #fbfcfe; }
QComboBox:hover, QSpinBox:hover, QComboBox:focus, QSpinBox:focus { background: #edf5ff; }
QLineEdit, QPlainTextEdit, QListWidget {
    background: #fbfcfe; border: 1px solid #bdcadb; padding: 6px 10px; min-height: 21px;
    selection-background-color: #cce2ff; selection-color: #183a63; }
QPlainTextEdit { padding: 9px 11px; }
QPlainTextEdit#code, QLineEdit#path, QLabel#code { font-family: "Consolas", "Microsoft YaHei UI"; font-size: 15px; }
QLineEdit:hover, QPlainTextEdit:hover { border-color: #8095af; }
QLineEdit:focus, QPlainTextEdit:focus, QListWidget:focus { border-color: #2264c3; background: white; }
QLineEdit:disabled, QComboBox:disabled { color: #718096; background: #f3f6fb; }
QLineEdit#path { background: transparent; border: 0; color: #4d627a; padding: 3px 0; }
QComboBox QAbstractItemView, QMenu { background: white; border: 1px solid #c8d4e2;
    selection-background-color: #e3eeff; selection-color: #184478; }
QMenu::item { padding: 9px 22px; }
QMenu::item:selected { background: #e3eeff; color: #17467c; }
QMenu::item:disabled { color: #738399; }
QMenu::separator { height: 1px; background: #dfe6ef; margin: 5px 8px; }
QTableWidget { background: white; border: 0; outline: 0; }
QTableWidget::item { border-bottom: 1px solid #e6ebf2; padding: 0 10px; }
QTableWidget::item:hover { background: #f3f7fc; }
QTableWidget::item:selected { background: #e2efff; color: #154486; }
QTableWidget::item:selected:focus { border-bottom: 1px solid #4781cf; }
QHeaderView { background: #f0f4f9; }
QHeaderView::section { background: #f0f4f9; color: #4a6079; border: 0; padding: 9px 12px; font-size: 13px; }
QListWidget { padding: 2px; }
QListWidget::item { padding: 6px; }
QListWidget::item:hover { background: #eff5ff; }
QListWidget::item:selected { background: #e0ecfd; color: #184478; }
QCheckBox, QRadioButton { spacing: 8px; padding: 4px 0; }
QCheckBox::indicator, QRadioButton::indicator, QAbstractItemView::indicator { width: 16px; height: 16px; }
QScrollBar:vertical { background: transparent; width: 9px; margin: 0; }
QScrollBar:horizontal { background: transparent; height: 9px; margin: 0; }
QScrollBar::handle { background: #bdcbdc; min-height: 30px; min-width: 30px; }
QScrollBar::handle:hover { background: #879ab4; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QFrame[separator="true"] { background: #dfe6ef; }
QToolTip { color: #e9f1fc; background: #213752; border: 0; padding: 7px; }
"""


# Keep the same strokes and alignment at both standard and high display scales.
SYMBOLS = {
    "folder": "M3 7V5a1 1 0 0 1 1-1h6l2.5 3H20a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7Zm0 3h18",
    "shield": "M12 2 4 5v6c0 5 3.7 8.6 8 11 4.3-2.4 8-6 8-11V5L12 2Zm-3.5 9.5 2.5 2.6 4.7-5",
    "plugin": "M8 3v5m8-5v5M5 8h14v3a7 7 0 0 1-14 0V8Zm7 10v4",
    "book": "M12 6C9 4 5 4 2 5v14c3-1 7-1 10 1 3-2 7-2 10-1V5c-3-1-7-1-10 1v14",
    "settings": "M3 7h4m5 0h9M3 17h9m5 0h4M7 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0M12 17a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0",
    "reload": "M4 4v6h6M4 10a8.5 8.5 0 1 1 .5 5",
    "power": "M12 2v9M7 5a9 9 0 1 0 10 0",
    "search": "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6",
    "plus": "M12 4v16M4 12h16",
    "edit": "M4 16 16.5 3.5 20.5 7.5 8 20l-5 1 1-5Zm10-10 4 4",
    "remove": "M4 7h16M9 4h6M6 7l1 14h10l1-14M10 11v6m4-6v6",
}


def icon(symbol, color="#486482", gap=0):
    width = 24 + gap
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width*2}" height="48" viewBox="0 0 {width} 24">'
           f'<path fill="none" stroke="{color}" stroke-width="1.85" stroke-linecap="round" '
           f'stroke-linejoin="round" d="{SYMBOLS[symbol]}"/></svg>')
    pix = G.QPixmap()
    pix.loadFromData(svg.encode(), "SVG")
    return G.QIcon(pix)


def label(text="", style="muted"):
    w = W.QLabel(text)
    w.setTextFormat(C.Qt.PlainText)
    w.setObjectName(style)
    w.setWordWrap(True)
    return w


def button(text, action, primary=False, symbol=None):
    w = W.QPushButton(text)
    if primary:
        w.setObjectName("primary")
    if symbol:
        w.setIcon(icon(symbol, "white" if primary else "#486482", gap=5))
        w.setIconSize(C.QSize(20, 16))
    if action:
        w.clicked.connect(lambda _=False: action())
    return w


def row(*widgets):
    layout = W.QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def separator():
    w = W.QFrame()
    w.setProperty("separator", True)
    w.setFixedHeight(1)
    return w


def heading(layout, title, summary=None, *actions):
    header = row(label(title, "pageTitle"))
    header.setSpacing(16)
    if summary:
        header.addWidget(summary)
    header.addStretch()
    for action in actions:
        header.addWidget(action)
    layout.addLayout(header)
    layout.addSpacing(5)


def search_box(prompt, refresh):
    field = W.QLineEdit()
    field.setPlaceholderText(prompt)
    field.setAccessibleName(prompt)
    field.addAction(icon("search", "#7186a1"), W.QLineEdit.LeadingPosition)
    field.setClearButtonEnabled(True)
    field.setFixedWidth(268)
    field.textChanged.connect(refresh)
    return field


def table(headers, widths):
    t = W.QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setShowGrid(False)
    t.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
    t.setSelectionBehavior(W.QAbstractItemView.SelectRows)
    t.setSelectionMode(W.QAbstractItemView.SingleSelection)
    t.setWordWrap(False)
    t.setTextElideMode(C.Qt.ElideMiddle)
    t.setHorizontalScrollMode(W.QAbstractItemView.ScrollPerPixel)
    t.verticalHeader().hide()
    t.verticalHeader().setDefaultSectionSize(44)
    header = t.horizontalHeader()
    header.setHighlightSections(False)
    header.setDefaultAlignment(C.Qt.AlignLeft | C.Qt.AlignVCenter)
    header.setMinimumSectionSize(62)
    for i, width in enumerate(widths):
        t.setColumnWidth(i, width)
    header.setStretchLastSection(True)
    t.summary = label()
    t.empty = label()
    t.empty.setAlignment(C.Qt.AlignCenter)
    W.QVBoxLayout(t.viewport()).addWidget(t.empty)
    return t


def fill(t, rows, search, empty="", access=None):
    total = len(rows)
    query = search.text().strip().casefold()
    if access and access.currentIndex() > 0:
        rows = [(key, values) for key, values in rows if values[1] == access.currentText()]
    if query:
        rows = [(key, values) for key, values in rows if query in " ".join(map(str, values)).casefold()]
    # Resizing a table with a current index can select a different row.
    t.setCurrentIndex(C.QModelIndex())
    t.setRowCount(len(rows))
    for i, (key, values) in enumerate(rows):
        for j, value in enumerate(values):
            item = W.QTableWidgetItem(str(value))
            item.setToolTip(str(value))
            item.setData(C.Qt.UserRole, key)
            if j == len(values) - 1:
                font = G.QFont("Consolas")
                font.setPixelSize(15)
                item.setFont(font)
                item.setForeground(G.QColor("#485f79"))
            elif j == 1:
                color = {"读写": "#007562", "只读": "#205fc0", "仅发现": "#67778f",
                         "启用": "#007562", "停用": "#67778f"}.get(value)
                if color:
                    item.setForeground(G.QColor(color))
            t.setItem(i, j, item)
    t.summary.setText(f"{len(rows)} / {total}" if len(rows) != total else f"共 {total} 项")
    t.empty.setText("没有匹配项，请调整筛选条件" if total else empty)
    t.empty.setVisible(not rows)


def selected(t):
    items = t.selectedItems()
    return items[0].data(C.Qt.UserRole) if items else None


def selection_actions(t, *actions, protected=None):
    def update():
        key = selected(t)
        for control in actions:
            control.setEnabled(key is not None and not (key == protected and control.objectName() == "remove"))
    t.itemSelectionChanged.connect(update)
    update()
    return actions


def browse(parent, field, directory=True):
    start = field.text()
    path = (W.QFileDialog.getExistingDirectory(parent, "选择目录", start) if directory else
            W.QFileDialog.getOpenFileName(parent, "选择文件", start)[0])
    if path:
        field.setText(path)


def path_field(parent, value, directory=True):
    field = W.QLineEdit(value or "")
    container = W.QWidget()
    layout = row(field, button("浏览", lambda: browse(parent, field, directory), symbol="folder"))
    container.setLayout(layout)
    layout.setStretch(0, 1)
    return container, field


def display_path(path):
    field = W.QLineEdit(str(path))
    field.setToolTip(str(path))
    field.setReadOnly(True)
    field.setObjectName("path")
    field.setCursorPosition(0)
    return field


def textlines(field):
    return [line.strip() for line in field.toPlainText().splitlines() if line.strip()]


def checks(items, checked):
    widget = W.QListWidget()
    checked = set(checked)
    for value, description in items:
        item = W.QListWidgetItem(value)
        item.setData(C.Qt.UserRole, value)
        item.setToolTip(description or value)
        item.setFlags(item.flags() | C.Qt.ItemIsUserCheckable)
        item.setCheckState(C.Qt.Checked if value in checked else C.Qt.Unchecked)
        widget.addItem(item)
    return widget


def checked(widget):
    return [widget.item(i).data(C.Qt.UserRole) for i in range(widget.count())
            if widget.item(i).checkState() == C.Qt.Checked]


def dialog_buttons(dialog, layout):
    box = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
    box.button(W.QDialogButtonBox.Ok).setText("确定")
    box.button(W.QDialogButtonBox.Ok).setObjectName("primary")
    box.button(W.QDialogButtonBox.Cancel).setText("取消")
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    layout.addWidget(box)
    return box


def form_dialog(parent, title, fields):
    dialog = W.QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(640, 242)
    layout = W.QVBoxLayout(dialog)
    layout.setContentsMargins(26, 24, 26, 20)
    layout.setSpacing(16)
    form = W.QFormLayout()
    form.setHorizontalSpacing(22)
    form.setVerticalSpacing(13)
    for name, widget in fields:
        form.addRow(name, widget)
    layout.addLayout(form, 1)
    dialog_buttons(dialog, layout)
    return dialog


def edit_json(parent, value):
    field = W.QPlainTextEdit(json.dumps(value, ensure_ascii=False, indent=2))
    field.setObjectName("code")
    field.setLineWrapMode(W.QPlainTextEdit.NoWrap)
    dialog = form_dialog(parent, "原生连接参数", [("JSON", field)])
    dialog.resize(780, 520)
    while dialog.exec_():
        try:
            result = json.loads(field.toPlainText())
            if not isinstance(result, dict):
                raise ValueError("必须是 JSON 对象")
            return result
        except ValueError as exc:
            W.QMessageBox.warning(parent, "无效配置", str(exc))
    return None


class CatalogProbe(C.QThread):
    def __init__(self, plugin, parent):
        super().__init__(parent)
        self.plugin = plugin
        self.value = []
        self.error = ""

    def run(self):
        with tempfile.TemporaryFile() as errlog:
            async def discover():
                async with open_session(prepare_settings(self.plugin), startup_timeout=20, call_timeout=30, errlog=errlog) as session:
                    return await list_all_tools(session)
            try:
                catalog = asyncio.run(asyncio.wait_for(discover(), 35))
                self.value = [(t.name, t.description or "") for t in catalog.tools]
            except Exception as exc:
                end = errlog.seek(0, os.SEEK_END)
                errlog.seek(max(0, end - 1800))
                details = errlog.read().decode("utf-8", errors="replace").strip()
                self.error = (str(exc) or type(exc).__name__) + ("\n" + details if details else "")


class PluginDialog(W.QDialog):
    def __init__(self, parent, docs, name, raw, allowed, importing=False):
        super().__init__(parent)
        self.docs, self.original, self.raw = docs, name, copy.deepcopy(raw)
        self.importing, self.worker, self.result = importing, None, None
        self.resize(892, 680)
        self.setWindowTitle("导入 MCP 服务" if importing else "插件配置")
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.setSpacing(14)
        self.name = W.QLineEdit(name)
        self.description = W.QLineEdit(raw.get("description", ""))
        self.guide = W.QLineEdit(raw.get("guide", ""))
        container, self.data_dir = path_field(self, raw.get("pluginData", ""))
        def show_default_data():
            self.data_dir.setPlaceholderText(str(default_plugin_data(docs.registry_path.parent, self.name.text().strip())))
        self.name.textChanged.connect(show_default_data)
        show_default_data()
        self.source = display_path("")
        self.show_source()
        self.enabled = W.QCheckBox("启用插件")
        self.enabled.setChecked(raw.get("enabled", True) and (importing or bool(allowed)))
        self.exclusive = W.QCheckBox("任务独占会话")
        self.exclusive.setChecked(raw.get("exclusive", importing))
        form = W.QFormLayout()
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(9)
        name_row = row(self.name, self.enabled, self.exclusive)
        name_row.setSpacing(20)
        form.addRow("名称", name_row)
        form.addRow("描述", self.description)
        form.addRow("原生说明路径", self.guide)
        form.addRow("插件数据目录", container)
        form.addRow("服务来源", row(self.source, button("连接参数", self.edit_source, symbol="edit")))
        layout.addLayout(form)
        layout.addWidget(separator())

        self.probe_button = button("刷新工具", self.probe, symbol="reload")
        self.tools = checks([(n, "") for n in allowed], allowed)
        self.roots = checks([(n, str(p)) for n, p in docs.writable().items()], raw.get("workspaceRoots", []))
        self.notice = label("读取原生工具目录可能启动已安装的服务，不会调用业务工具。")
        self.notice.setTextFormat(C.Qt.PlainText)
        grants = W.QGridLayout()
        grants.setHorizontalSpacing(20)
        grants.setVerticalSpacing(8)
        grants.setColumnStretch(0, 3)
        grants.setColumnStretch(1, 2)
        grants.addLayout(row(label("工具授权", "section"), None, self.probe_button,
                             button("全选", lambda: self.select_tools(True)),
                             button("清空", lambda: self.select_tools(False)),
                             button("添加名称", self.add_tool)), 0, 0)
        grants.addWidget(label("工作区授权", "section"), 0, 1)
        grants.addWidget(self.tools, 1, 0)
        grants.addWidget(self.roots, 1, 1)
        grants.addWidget(self.notice, 2, 0, C.Qt.AlignTop)
        grants.addWidget(label("仅向插件传入勾选的读写目录。MCP roots 不提供系统级沙箱。"), 2, 1, C.Qt.AlignTop)
        layout.addLayout(grants, 1)
        self.buttons = dialog_buttons(self, layout)
        if importing:
            C.QTimer.singleShot(0, self.probe)

    def show_source(self):
        raw = self.raw
        value = raw.get("manifest") or raw.get("url") or raw.get("command") or "未配置"
        if raw.get("manifest"):
            value = f"{raw.get('server', self.original)}  ·  {value}"
        self.source.setText(value)
        self.source.setToolTip(value)
        self.source.setCursorPosition(0)

    def edit_source(self):
        fields = {"description", "guide", "enabled", "exclusive", "workspaceRoots", "pluginData"}
        result = edit_json(self, {k: v for k, v in self.raw.items() if k not in fields})
        if result is not None:
            self.raw = {**{k: v for k, v in self.raw.items() if k in fields}, **result}
            self.show_source()

    def select_tools(self, enabled):
        for i in range(self.tools.count()):
            self.tools.item(i).setCheckState(C.Qt.Checked if enabled else C.Qt.Unchecked)

    def add_tool(self):
        name, ok = W.QInputDialog.getText(self, "添加工具", "已知原生工具名称")
        if ok and name.strip():
            name = name.strip()
            found = self.tools.findItems(name, C.Qt.MatchExactly)
            if found:
                found[0].setCheckState(C.Qt.Checked)
            else:
                item = W.QListWidgetItem(name)
                item.setData(C.Qt.UserRole, name)
                item.setFlags(item.flags() | C.Qt.ItemIsUserCheckable)
                item.setCheckState(C.Qt.Checked)
                self.tools.addItem(item)

    def draft(self):
        raw = {**self.raw, "description": self.description.text().strip(), "guide": self.guide.text().strip(),
               "exclusive": self.exclusive.isChecked(), "workspaceRoots": checked(self.roots)}
        if self.enabled.isChecked():
            raw.pop("enabled", None)
        else:
            raw["enabled"] = False
        if self.data_dir.text().strip():
            raw["pluginData"] = self.data_dir.text().strip()
        else:
            raw.pop("pluginData", None)
        return raw

    def probe(self):
        if self.worker and self.worker.isRunning():
            return
        try:
            plugin = parse_plugin(self.name.text().strip(), self.draft(), ["catalog-probe"],
                                  self.docs.registry_path.parent, self.docs.writable())
        except Exception as exc:
            self.notice.setText(str(exc))
            return
        self.worker = CatalogProbe(plugin, self)
        self.probe_button.setEnabled(False)
        self.buttons.setEnabled(False)
        self.notice.setText("正在读取原生工具目录…")
        previous = set(checked(self.tools))
        choose_all = self.importing and self.tools.count() == 0

        def finish():
            self.probe_button.setEnabled(True)
            self.buttons.setEnabled(True)
            if self.worker.error:
                self.notice.setText("读取失败：" + self.worker.error[-1800:])
                return
            self.tools.clear()
            for name, description in self.worker.value:
                item = W.QListWidgetItem(name)
                item.setData(C.Qt.UserRole, name)
                item.setToolTip(description or name)
                item.setFlags(item.flags() | C.Qt.ItemIsUserCheckable)
                item.setCheckState(C.Qt.Checked if choose_all or name in previous else C.Qt.Unchecked)
                self.tools.addItem(item)
            self.notice.setText(f"发现 {self.tools.count()} 个原生工具。保存后应用选中的授权。")

        self.worker.finished.connect(finish)
        self.worker.start()

    def reject(self):
        if not self.worker or not self.worker.isRunning():
            super().reject()

    def accept(self):
        name, raw, allowed = self.name.text().strip(), self.draft(), checked(self.tools)
        try:
            if (self.importing or name != self.original) and name in self.docs.registry["mcpServers"]:
                raise ValueError("插件名称已存在")
            if self.enabled.isChecked() and not allowed:
                raise ValueError("请至少选择一个实际工具")
            plugin = parse_plugin(name, raw, allowed or ["catalog-probe"], self.docs.registry_path.parent, self.docs.writable())
            if self.enabled.isChecked() and plugin.settings["type"] == "manifest":
                manifest_settings(plugin)
        except Exception as exc:
            W.QMessageBox.warning(self, "无效插件配置", str(exc))
            return
        self.result = name, raw, allowed
        super().accept()


def app_icon():
    pix = G.QPixmap(64, 64)
    pix.fill(C.Qt.transparent)
    painter = G.QPainter(pix)
    painter.setRenderHint(G.QPainter.Antialiasing)
    painter.setPen(C.Qt.NoPen)
    painter.setBrush(G.QColor("#23364d"))
    painter.drawRoundedRect(2, 2, 60, 60, 11, 11)
    pen = G.QPen(G.QColor("#acd2ff"), 5.0, C.Qt.SolidLine, C.Qt.RoundCap, C.Qt.RoundJoin)
    painter.setPen(pen)
    painter.drawPolyline(G.QPolygonF([C.QPointF(18, 19), C.QPointF(32, 32), C.QPointF(18, 45)]))
    painter.drawLine(C.QPointF(36, 45), C.QPointF(48, 45))
    painter.end()
    return G.QIcon(pix)


class RuntimeJob(C.QThread):
    """Keep process identity in the worker; the UI receives only observed state."""
    def __init__(self, profile_path, parent):
        super().__init__(parent)
        self.profile_path = profile_path
        self.target = None
        self.restart = False
        self.state = "状态未确认"
        self.error = ""

    def run(self):
        self.error = ""
        if self.restart:
            try:
                self.target = restart_executor(self.profile_path)
            except Exception as exc:
                self.target = None
                self.error = str(exc)
        try:
            if self.target is None or not self.target[0].is_running():
                found = executor_processes()
                self.target = found[0] if len(found) == 1 else None
                if self.target is None:
                    self.state = "未运行" if not found else "多个进程"
                    return
            process, port = self.target
            self.state = "运行中" if executor_listening(process, port) else "尚未监听"
            if self.profile_path.stat().st_mtime > process.create_time():
                self.state += " · 待重启"
        except Exception:
            self.target = None
            self.state = "状态未确认"


class Manager(W.QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app, self.docs = app, Documents()
        self.runtime_busy = False
        self.restart_requested = False
        self.resize(1180, 760)
        self.setMinimumSize(866, 580)
        self.setWindowTitle("本地执行器")
        self.setWindowIcon(app.windowIcon())
        self.build()
        self.tray = W.QSystemTrayIcon(app.windowIcon(), self)
        menu = W.QMenu()
        self.tray_state = menu.addAction("本地执行器")
        self.tray_state.setEnabled(False)
        menu.addSeparator()
        menu.addAction("打开设置", self.show_settings)
        self.tray_restart = menu.addAction("启动 / 重启执行器", self.restart)
        menu.addSeparator()
        menu.addAction("退出管理器（服务继续运行）", self.quit_manager)
        self.tray.setContextMenu(menu)
        self.tray_menu = menu
        self.tray.activated.connect(lambda reason: self.show_settings() if reason in (W.QSystemTrayIcon.Trigger, W.QSystemTrayIcon.DoubleClick) else None)
        if W.QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self.runtime_job = RuntimeJob(self.docs.profile_path, self)
        self.runtime_job.finished.connect(self.runtime_finished)
        self.timer = C.QTimer(self)
        self.timer.timeout.connect(self.refresh_runtime)
        self.timer.start(5000)
        self.refresh_runtime()

    def build(self):
        self.profile = self.docs.profile
        central = W.QWidget()
        outer = W.QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        sidebar = W.QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(196)
        nav = W.QVBoxLayout(sidebar)
        nav.setContentsMargins(0, 30, 0, 14)
        nav.setSpacing(4)
        mark = W.QLabel()
        mark.setPixmap(self.windowIcon().pixmap(36, 36))
        brand = row(mark, label("本地执行器", "sideTitle"), None)
        brand.setContentsMargins(18, 0, 0, 0)
        nav.addLayout(brand)
        nav.addSpacing(31)
        self.pages = W.QStackedWidget()
        sections = [
            ("工作区", "folder", self.workspace_page),
            ("执行权限", "shield", self.permissions_page),
            ("MCP 插件", "plugin", self.plugin_page),
            ("技能目录", "book", self.skill_page),
            ("运行设置", "settings", self.settings_page),
        ]
        group = W.QButtonGroup(sidebar)
        for i, (name, symbol, build) in enumerate(sections):
            b = W.QPushButton(name)
            b.setObjectName("nav")
            b.setIcon(icon(symbol, "#b9d8fa", gap=11))
            b.setIconSize(C.QSize(30, 20))
            b.setCheckable(True)
            group.addButton(b, i)
            nav.addWidget(b)
            page = W.QWidget()
            layout = W.QVBoxLayout(page)
            layout.setContentsMargins(32, 28, 32, 20)
            layout.setSpacing(13)
            build(layout, name)
            self.pages.addWidget(page)
        group.idClicked.connect(self.pages.setCurrentIndex)
        group.button(0).setChecked(True)
        nav.addStretch()
        self.runtime = label("", "runtime")
        self.indicator = W.QLabel()
        self.indicator.setFixedSize(10, 10)
        state = row(self.indicator, self.runtime)
        state.setContentsMargins(27, 0, 8, 0)
        state.setSpacing(19)
        nav.addLayout(state)
        self.set_runtime("正在重启" if self.restart_requested else
                         self.runtime_job.state if hasattr(self, "runtime_job") else "检查状态…")
        self.restart_button = button("启动 / 重启", self.restart)
        self.restart_button.setObjectName("restart")
        self.restart_button.setIcon(icon("power", "#b9d8fa", gap=11))
        self.restart_button.setIconSize(C.QSize(30, 20))
        self.restart_button.setEnabled(not self.restart_requested)
        self.restart_button.setToolTip("先保存配置，再确认是否启动或重启执行器")
        nav.addWidget(self.restart_button)
        self.status = label("", "status")
        self.apply_button = button("应用设置", self.apply, True)
        footer = W.QWidget()
        footer.setObjectName("footer")
        actions = row(self.status, button("重新加载", self.reload, symbol="reload"), self.apply_button)
        actions.setStretch(0, 1)
        actions.setContentsMargins(32, 14, 32, 14)
        footer.setLayout(actions)
        main = W.QVBoxLayout()
        main.setSpacing(0)
        main.addWidget(self.pages, 1)
        main.addWidget(footer)
        outer.addWidget(sidebar)
        outer.addLayout(main, 1)
        self.setCentralWidget(central)
        self.mode.buttonToggled.connect(lambda _, checked: checked and self.update_apply())
        for signal in (self.download.toggled, self.extra_roots.textChanged,
                       self.python.textChanged, self.port.valueChanged, self.aria.textChanged,
                       self.compat.toggled, self.instructions.textChanged):
            signal.connect(self.update_apply)
        self.refresh()

    def workspace_page(self, layout, title):
        self.workspaces = table(["映射名称", "权限", "实际目录"], [232, 96])
        add = button("添加工作区", lambda: self.edit_workspace(False), True, "plus")
        grants = button("工作区授权", self.edit_grants, symbol="plugin")
        heading(layout, title, self.workspaces.summary, grants, add)
        self.search = search_box("搜索名称或目录", self.refresh_workspaces)
        self.access = W.QComboBox()
        self.access.setAccessibleName("按权限筛选")
        self.access.addItems(["全部权限", *ACCESS.values()])
        self.access.currentTextChanged.connect(self.refresh_workspaces)
        edit = button("编辑", lambda: self.edit_workspace(True), symbol="edit")
        remove = button("移除", self.remove_workspace, symbol="remove")
        remove.setObjectName("remove")
        layout.addLayout(row(self.search, self.access, None,
                             *selection_actions(self.workspaces, edit, remove, protected="primary")))
        self.workspaces.doubleClicked.connect(lambda _: self.edit_workspace(True))
        layout.addWidget(self.workspaces, 1)

    def permissions_page(self, layout, title):
        launch = self.profile["launch"]
        heading(layout, title)
        layout.addWidget(label("权限模式", "section"))
        self.mode = W.QButtonGroup(self.pages)
        if launch.get("permission_mode") not in MODES:
            warning = label("配置中的权限模式无效，请选择一种模式后再应用。", "notice")
            layout.addWidget(warning)
            self.mode.buttonToggled.connect(warning.hide)
        modes = W.QGridLayout()
        modes.setVerticalSpacing(8)
        modes.setHorizontalSpacing(24)
        for i, (key, (name, description)) in enumerate(MODES.items()):
            choice = W.QRadioButton(name)
            choice.setProperty("mode", key)
            choice.setChecked(launch.get("permission_mode") == key)
            if key == "dangerous":
                choice.setObjectName("danger")
            self.mode.addButton(choice, i)
            modes.addWidget(choice, i, 0)
            modes.addWidget(label(key, "code"), i, 1)
            modes.addWidget(label(description), i, 2)
        modes.setColumnStretch(2, 1)
        layout.addLayout(modes)
        self.download = W.QCheckBox("允许独立文件下载")
        self.download.setChecked(launch["file_download"])
        modes.addWidget(self.download, 3, 0, 1, 2)
        modes.addWidget(label("下载和安装仍需按原流程确认，OAuth 授权不变。"), 3, 2)
        layout.addWidget(separator())
        layout.addLayout(row(label("命令附加目录", "section"), None,
                             button("选择目录", lambda: self.append_directory(self.extra_roots), symbol="folder")))
        self.extra_roots = W.QPlainTextEdit("\n".join(launch.get("exec_allow_roots", [])))
        self.extra_roots.setObjectName("code")
        self.extra_roots.setPlaceholderText("每行一个绝对路径")
        layout.addWidget(self.extra_roots, 1)
        layout.addWidget(label("每行填写一个绝对路径。命令附加目录与工作区分别授权，Windows 上的这些限制不提供系统级沙箱。"))

    def plugin_page(self, layout, title):
        self.plugins = table(["插件", "状态", "工具数", "工作区授权", "连接来源"], [180, 75, 78, 153])
        add = button("添加插件", None, True, "plus")
        menu = W.QMenu(add)
        menu.addAction("导入插件目录", self.import_folder)
        menu.addAction("导入 MCP 清单", self.import_manifest)
        menu.addAction("新建连接", self.add_server)
        add.setMenu(menu)
        grants = button("工作区授权", lambda: self.edit_grants(by_plugin=True), symbol="folder")
        heading(layout, title, self.plugins.summary, grants, add)
        self.plugin_search = search_box("搜索插件、工作区或来源", self.refresh_plugins)
        edit = button("编辑权限", self.edit_plugin, symbol="edit")
        toggle = button("启停", self.toggle_plugin, symbol="power")
        remove = button("移除", self.remove_plugin, symbol="remove")
        remove.setObjectName("remove")
        layout.addLayout(row(self.plugin_search, None, *selection_actions(self.plugins, edit, toggle, remove)))

        def toggle_text():
            name = selected(self.plugins)
            registry = self.docs.registry
            if name is None:
                toggle.setText("启停")
            elif not registry["allowTools"].get(name):
                toggle.setText("授权")
            else:
                toggle.setText("停用" if registry["mcpServers"][name].get("enabled", True) else "启用")

        self.plugins.itemSelectionChanged.connect(toggle_text)
        self.plugins.doubleClicked.connect(lambda _: self.edit_plugin())
        layout.addWidget(self.plugins, 1)
        layout.addWidget(label("新导入的工具默认全部选中。停用保留工具授权，移除注册会清除授权并保留安装文件。"))

    def skill_page(self, layout, title):
        self.skills = table(["发现目录"], [])
        heading(layout, title, self.skills.summary, button("添加技能目录", self.add_skills, True, "plus"))
        self.skill_search = search_box("搜索技能目录", self.refresh_skills)
        stop = button("停止发现", self.remove_skills, symbol="remove")
        stop.setObjectName("remove")
        layout.addLayout(row(self.skill_search, None, *selection_actions(self.skills, stop)))
        layout.addWidget(self.skills, 1)
        layout.addWidget(label("执行器从这些目录的子目录读取 SKILL.md。停止发现会保留原文件。"))

    def settings_page(self, layout, title):
        launch = self.profile["launch"]
        heading(layout, title)
        python_box, self.python = path_field(self, launch.get("python"), False)
        aria_box, self.aria = path_field(self, self.profile.get("aria2_path"), False)
        self.port = W.QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(launch["port"])
        self.port.setFixedWidth(112)
        self.compat = W.QCheckBox("启用旧工作台直连工具")
        self.compat.setChecked(self.profile.get("workbench_compat", False))
        form = W.QFormLayout()
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(12)
        form.addRow("Python 解释器", python_box)
        form.addRow("aria2 下载引擎", aria_box)
        fields = row(self.port, self.compat, None)
        fields.setSpacing(25)
        form.addRow("本地端口", fields)
        layout.addLayout(form)
        layout.addWidget(separator())
        layout.addLayout(row(label("本地指令", "section"), label("每行一条"), None))
        self.instructions = W.QPlainTextEdit("\n".join(self.profile.get("instructions", [])))
        layout.addWidget(self.instructions, 1)
        paths = W.QFormLayout()
        paths.setHorizontalSpacing(18)
        for name, path in (("主配置", self.docs.profile_path), ("插件配置", self.docs.registry_path)):
            paths.addRow(name, display_path(path))
        layout.addLayout(paths)

    def workspace_rows(self):
        return [("primary", {"name": self.profile["primary_name"], "path": self.profile["primary_workspace"],
                             "access": "read_write"}), *[(i, r) for i, r in enumerate(self.profile["workspaces"])]]

    def refresh_workspaces(self, *_):
        rows = [(key, (r["name"] + (" · 主目录" if key == "primary" else ""), ACCESS[r["access"]], r["path"]))
                for key, r in self.workspace_rows()]
        fill(self.workspaces, rows, self.search, access=self.access)

    def refresh_plugins(self, *_):
        registry = self.docs.registry
        fill(self.plugins, [(name, (name, "启用" if raw.get("enabled", True) and registry["allowTools"].get(name) else "停用",
             len(registry["allowTools"].get(name, [])), ", ".join(raw.get("workspaceRoots", [])) or "无",
             raw.get("manifest") or raw.get("url") or raw.get("command") or ""))
             for name, raw in registry["mcpServers"].items()], self.plugin_search, "尚未添加 MCP 插件")

    def refresh_skills(self, *_):
        roots = self.docs.registry["skillRoots"]
        fill(self.skills, [(i, (path,)) for i, path in enumerate(roots)], self.skill_search, "尚未添加技能目录")

    def refresh(self):
        self.refresh_workspaces()
        self.refresh_plugins()
        self.refresh_skills()
        self.update_apply()

    def edit_workspace(self, editing):
        key = selected(self.workspaces) if editing else None
        if editing and key is None:
            return
        old = dict(self.workspace_rows()).get(key, {})
        name = W.QLineEdit(old.get("name", ""))
        name.setPlaceholderText("英文字母、数字、下划线或连字符")
        folder, path = path_field(self, old.get("path", ""))
        access = W.QComboBox()
        access.addItems(list(ACCESS.values()))
        access.setCurrentText(ACCESS[old.get("access", "read_only")])
        access.setEnabled(key != "primary")
        dialog = form_dialog(self, "编辑工作区" if editing else "添加工作区",
                             [("映射名称", name), ("目录", folder), ("权限", access)])
        while dialog.exec_():
            new = {**old, "name": name.text().strip(), "path": path.text().strip(), "access": ACCESS_NAMES[access.currentText()]}
            before = copy.deepcopy(self.profile)
            try:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", new["name"]):
                    raise ValueError("名称仅支持英文字母、数字、下划线与连字符")
                target = absolute_path(new["path"], "目录")
                for other, r in self.workspace_rows():
                    if other == key:
                        continue
                    parent = absolute_path(r["path"], r["name"])
                    if target == parent:
                        raise ValueError(f"目录已由 {r['name']} 映射")
                    if target.is_relative_to(parent) and list(ACCESS).index(r["access"]) <= list(ACCESS).index(new["access"]):
                        raise ValueError(f"父目录 {r['name']} 已覆盖此权限，直接使用其子路径。")
                if key == "primary":
                    self.profile.update(primary_name=new["name"], primary_workspace=new["path"])
                elif key is None:
                    self.profile["workspaces"].append(new)
                else:
                    self.profile["workspaces"][key] = new
                self.docs.config()
            except ValueError as exc:
                self.profile.clear()
                self.profile.update(before)
                W.QMessageBox.warning(self, "工作区配置无效", str(exc))
                continue
            if old and old["name"] != new["name"]:
                previous, current = old["name"], new["name"]
                def rename(path):
                    if path.casefold() == previous.casefold() or path.casefold().startswith(previous.casefold() + "/"):
                        return current + path[len(previous):]
                    return path
                registry = self.docs.registry
                for raw in registry["mcpServers"].values():
                    if "workspaceRoots" in raw:
                        raw["workspaceRoots"] = [current if n == previous else n for n in raw["workspaceRoots"]]
                    if raw.get("guide"):
                        raw["guide"] = rename(raw["guide"])
                registry["skillRoots"] = [rename(p) for p in registry["skillRoots"]]
            self.refresh()
            break

    def remove_workspace(self):
        key = selected(self.workspaces)
        if key is None or key == "primary":
            return
        name = self.profile["workspaces"][key]["name"]
        registry = self.docs.registry
        def uses(path):
            return path.casefold() == name.casefold() or path.casefold().startswith(name.casefold() + "/")
        if any(name in r.get("workspaceRoots", []) or uses(r.get("guide", "")) for r in registry["mcpServers"].values()) or any(uses(p) for p in registry["skillRoots"]):
            W.QMessageBox.information(self, "存在依赖", "请先解除使用此映射的插件授权或技能路径。")
            return
        self.profile["workspaces"].pop(key)
        self.refresh()

    def append_directory(self, field):
        path = W.QFileDialog.getExistingDirectory(self, "选择目录")
        if path:
            field.setPlainText("\n".join(dict.fromkeys([*textlines(field), path])))

    def register_skills(self, path):
        route = self.docs.route_for(path)
        if route is None:
            if W.QMessageBox.question(self, "技能目录授权", f"添加此目录的只读访问权限？\n{path}") != W.QMessageBox.Yes:
                return
            existing = self.profile["workspaces"]
            same = next((r for r in existing if Path(r["path"]) == Path(path)), None)
            if same:
                same["access"] = "read_only"
                route = same["name"]
            else:
                names = {r["name"].casefold() for r in existing} | {self.profile["primary_name"].casefold(), "primary", "mixed"}
                base = (re.sub(r"[^A-Za-z0-9_-]", "-", Path(path).parent.name) or "local") + "-skills"
                route, i = base, 2
                while route.casefold() in names:
                    route, i = f"{base}-{i}", i+1
                existing.append({"name": route, "path": str(Path(path).absolute()), "access": "read_only"})
        if route not in self.docs.registry["skillRoots"]:
            self.docs.registry["skillRoots"].append(route)
        self.refresh()

    def add_skills(self):
        path = W.QFileDialog.getExistingDirectory(self, "选择包含 SKILL.md 子目录的技能目录")
        if path:
            self.register_skills(Path(path))

    def remove_skills(self):
        key = selected(self.skills)
        if key is not None:
            self.docs.registry["skillRoots"].pop(key)
            self.refresh()

    def import_entries(self, paths, skills=None):
        entries = []
        for path in paths:
            try:
                entries.extend((path, n, r) for n, r in read_manifest(path).items()
                               if isinstance(r, dict) and ("command" in r or "url" in r))
            except Exception:
                continue
        if not entries:
            if skills:
                self.register_skills(skills)
            else:
                W.QMessageBox.information(self, "未找到服务", "未发现 MCP 清单或技能目录。")
            return
        choices = [f"{p.name}  /  {n}" for p, n, _ in entries]
        choice = 0
        if len(choices) > 1:
            value, ok = W.QInputDialog.getItem(self, "选择服务", "MCP 服务", choices, 0, False)
            if not ok:
                return
            choice = choices.index(value)
        path, name, raw = entries[choice]
        source = {"manifest": str(path), "server": name, "exclusive": True,
                  **{k: raw[k] for k in ("description", "guide") if isinstance(raw.get(k), str)}}
        if self.plugin_dialog(name, source, [], True) and skills:
            self.register_skills(skills)

    def import_folder(self):
        path = W.QFileDialog.getExistingDirectory(self, "选择已安装插件")
        if path:
            root = Path(path)
            paths = sorted(p for p in root.glob("*.json") if p.name in {".mcp.json", "mcp.json", "mcp_config.json", "mcp-servers.json"} or p.name.endswith("-mcp.json"))
            skills = root / "skills"
            self.import_entries(paths, skills if skills.is_dir() else None)

    def import_manifest(self):
        path = W.QFileDialog.getOpenFileName(self, "选择原生 MCP 清单", filter="JSON (*.json);;所有文件 (*)")[0]
        if path:
            path = Path(path)
            skills = path.parent / "skills"
            self.import_entries([path], skills if skills.is_dir() else None)

    def add_server(self):
        raw = edit_json(self, {"type": "streamable-http", "url": "http://127.0.0.1:4317/mcp"})
        if raw is not None:
            self.plugin_dialog("local-mcp", raw, [], True)

    def plugin_dialog(self, name, raw, allowed, importing=False):
        dialog = PluginDialog(self, self.docs, name, raw, allowed, importing)
        if not dialog.exec_():
            return False
        new_name, new_raw, new_allowed = dialog.result
        registry = self.docs.registry
        if not importing and name != new_name:
            registry["mcpServers"].pop(name, None)
            registry["allowTools"].pop(name, None)
        registry["mcpServers"][new_name] = new_raw
        registry["allowTools"][new_name] = new_allowed
        self.refresh()
        return True

    def edit_grants(self, by_plugin=False):
        servers = self.docs.registry["mcpServers"]
        if not servers:
            W.QMessageBox.information(self, "工作区授权", "请先在「MCP 插件」中添加插件。")
            return
        space = plugin = None
        if by_plugin:
            plugin = selected(self.plugins) or next(iter(servers))
        else:
            key = selected(self.workspaces)
            if key is not None:
                workspace = dict(self.workspace_rows())[key]
                if workspace["access"] != "read_write":
                    W.QMessageBox.information(self, "工作区授权", "请先选择读写工作区。只读和仅发现目录不能作为插件根目录。")
                    return
                space = workspace["name"]
        try:
            from workspace_grants import GrantDialog
            dialog = GrantDialog(self, self.docs, space, plugin)
        except (ImportError, TypeError, ValueError, AttributeError) as exc:
            W.QMessageBox.warning(self, "无法打开授权图", f"{exc}\n仍可在「MCP 插件 → 编辑权限」中设置根目录。")
            return
        if dialog.exec_() and dialog.current != dialog.base:
            self.refresh_plugins()
            self.update_apply()
        dialog.deleteLater()

    def edit_plugin(self):
        name = selected(self.plugins)
        if name is not None:
            registry = self.docs.registry
            self.plugin_dialog(name, registry["mcpServers"][name], registry["allowTools"].get(name, []))

    def toggle_plugin(self):
        name = selected(self.plugins)
        if name is None:
            return
        registry = self.docs.registry
        raw = registry["mcpServers"][name]
        if not registry["allowTools"].get(name):
            self.edit_plugin()
        elif raw.get("enabled", True):
            raw["enabled"] = False
        else:
            raw.pop("enabled", None)
        self.refresh()

    def remove_plugin(self):
        name = selected(self.plugins)
        if name is not None and W.QMessageBox.question(self, "移除注册", f"移除 {name} 的注册及授权？不会删除安装文件。") == W.QMessageBox.Yes:
            self.docs.registry["mcpServers"].pop(name)
            self.docs.registry["allowTools"].pop(name, None)
            self.refresh()

    def collect(self):
        launch = self.profile["launch"]
        mode = self.mode.checkedButton()
        if mode is not None:
            launch["permission_mode"] = mode.property("mode")
        launch.update(python=self.python.text().strip() or None, port=self.port.value(),
                      file_download=self.download.isChecked(), exec_allow_roots=textlines(self.extra_roots))
        self.profile.update(aria2_path=self.aria.text().strip() or None,
                            workbench_compat=self.compat.isChecked(), instructions=textlines(self.instructions))

    def changed(self):
        self.collect()
        return self.profile != self.docs.saved_profile or self.docs.registry != self.docs.saved_registry

    def update_apply(self, *_):
        changed = self.changed()
        self.apply_button.setEnabled(not self.restart_requested and changed)
        if not self.restart_requested:
            if self.profile != self.docs.saved_profile:
                self.status.setText("有未保存的修改，应用后需重启执行器")
            elif changed:
                self.status.setText("有未保存的修改，应用后在下次请求目录时生效")
            else:
                self.status.setText("配置无改动")

    def save(self):
        try:
            self.collect()
            changes = self.docs.save()
        except Exception as exc:
            self.update_apply()
            W.QMessageBox.warning(self, "保存失败", str(exc))
            return None
        self.update_apply()
        if "执行器" in changes:
            self.status.setText("主配置已保存，重启后生效")
        elif changes:
            self.status.setText("已保存，下次请求目录时生效")
        self.refresh_runtime()
        return changes

    def apply(self):
        changes = self.save()
        if changes and "执行器" in changes:
            if W.QMessageBox.question(self, "应用配置", "现在启动或重启执行器？正在运行的命令和会话会被中断。") == W.QMessageBox.Yes:
                self.launch_executor()

    def reload(self, confirm=True):
        if confirm and self.changed() and W.QMessageBox.question(self, "重新加载", "丢弃未保存的修改？") != W.QMessageBox.Yes:
            return
        try:
            self.docs = Documents()
            self.build()
            self.refresh_runtime()
            self.status.setText("已读取磁盘配置")
        except Exception as exc:
            W.QMessageBox.warning(self, "读取失败", str(exc))

    def refresh_runtime(self):
        if self.runtime_busy:
            return
        self.runtime_busy = True
        self.runtime_job.restart = self.restart_requested
        self.runtime_job.start()

    def set_runtime(self, state):
        self.runtime.setText(state)
        color = ("#65ddb4" if state == "运行中" else
                 "#97adc6" if state in ("未运行", "状态未确认", "检查状态…") else "#f9c36a")
        self.indicator.setStyleSheet(f"background: {color}; border-radius: 5px;")

    def display_runtime(self, state):
        self.set_runtime(state)
        self.tray_state.setText("本地执行器 · " + state)
        self.tray.setToolTip("本地执行器 · " + state)

    def runtime_finished(self):
        self.runtime_busy = False
        job = self.runtime_job
        if self.restart_requested and not job.restart:
            self.refresh_runtime()
            return
        if job.restart:
            self.restart_requested = False
            self.restart_button.setEnabled(True)
            self.tray_restart.setEnabled(True)
            self.update_apply()
            self.status.setText("重启失败：" + job.error if job.error else "执行器已就绪")
        self.display_runtime(job.state)

    def launch_executor(self):
        if self.restart_requested:
            return
        self.restart_requested = True
        self.restart_button.setEnabled(False)
        self.tray_restart.setEnabled(False)
        self.update_apply()
        self.status.setText("正在启动 / 重启执行器…")
        self.display_runtime("正在重启")
        self.refresh_runtime()

    def restart(self):
        if self.restart_requested:
            return
        self.show_settings()
        if self.save() is not None and W.QMessageBox.question(self, "启动 / 重启", "确定启动或重启执行器？现有命令和会话可能中断。") == W.QMessageBox.Yes:
            self.launch_executor()

    def show_settings(self):
        if not self.changed():
            try:
                if self.docs.profile_path.read_bytes() != self.docs.profile_bytes or self.docs.registry_path.read_bytes() != self.docs.registry_bytes:
                    self.reload(False)
            except OSError:
                pass
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.refresh_runtime()

    def closeEvent(self, event):
        if self.tray.isVisible():
            self.hide()
            event.ignore()
        elif self.changed() and W.QMessageBox.question(self, "退出", "丢弃未保存的修改？") != W.QMessageBox.Yes:
            event.ignore()
        else:
            event.accept()

    def quit_manager(self):
        if self.restart_requested:
            return
        if not self.changed() or W.QMessageBox.question(self, "退出管理器", "丢弃未保存的修改？执行器服务继续运行。") == W.QMessageBox.Yes:
            self.tray.hide()
            self.app.quit()


def main():
    C.QCoreApplication.setAttribute(C.Qt.AA_EnableHighDpiScaling)
    C.QCoreApplication.setAttribute(C.Qt.AA_UseHighDpiPixmaps)
    app = W.QApplication(sys.argv)
    app.setApplicationName("本地执行器")
    app.setStyle("Fusion")
    palette = G.QPalette()
    for role, color in (
        (G.QPalette.Window, "#ffffff"), (G.QPalette.WindowText, "#21334a"),
        (G.QPalette.Base, "#ffffff"), (G.QPalette.AlternateBase, "#f4f7fb"),
        (G.QPalette.Text, "#21334a"), (G.QPalette.Button, "#f0f4fa"),
        (G.QPalette.ButtonText, "#21334a"), (G.QPalette.Highlight, "#195ec5"),
        (G.QPalette.HighlightedText, "#ffffff"), (G.QPalette.ToolTipBase, "#213752"),
        (G.QPalette.ToolTipText, "#e9f1fc"), (G.QPalette.PlaceholderText, "#718096"),
    ):
        palette.setColor(role, G.QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(STYLE)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(not W.QSystemTrayIcon.isSystemTrayAvailable())
    identity = hashlib.sha256(os.path.normcase(str(Path(os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG).absolute())).encode()).hexdigest()[:16]
    name = "CodingToolsMCP.Manager." + identity
    directory = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CodingToolsMCP"
    directory.mkdir(parents=True, exist_ok=True)
    lock = C.QLockFile(str(directory / (name + ".lock")))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        if "--tray" not in sys.argv:
            socket = N.QLocalSocket()
            socket.connectToServer(name)
            socket.waitForConnected(1000)
        return
    try:
        manager = Manager(app)
        server = N.QLocalServer()
        server.setSocketOptions(N.QLocalServer.UserAccessOption)
        N.QLocalServer.removeServer(name)
        if not server.listen(name):
            raise RuntimeError(server.errorString())
        def activate():
            while server.hasPendingConnections():
                connection = server.nextPendingConnection()
                connection.disconnectFromServer()
                connection.deleteLater()
            manager.show_settings()
        server.newConnection.connect(activate)
        if "--tray" not in sys.argv or not manager.tray.isVisible():
            manager.show_settings()
        exit_code = app.exec_()
        manager.timer.stop()
        manager.runtime_job.wait()
        sys.exit(exit_code)
    except Exception as exc:
        W.QMessageBox.critical(None, "本地执行器", str(exc))
    finally:
        lock.unlock()


if __name__ == "__main__":
    main()
