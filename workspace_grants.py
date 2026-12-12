"""Edit workspaceRoots for one local settings transaction. No file or network I/O."""
from __future__ import annotations

from functools import lru_cache
from math import cos, sin, pi

import numpy as np
from PyQt5 import QtCore as C, QtGui as G, QtWidgets as W
from PyQt5.QtCore import Qt, QRectF as R, QPointF as P
from PyQt5.QtSvg import QSvgRenderer


PATHS = {
    "swap": "M3 7h17l-4-4M21 17H4l4 4",
    "back": "M10 5l-7 7 7 7M3 12h18",
    "search": "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6",
    "undo": "M8 4 3 9l5 5M3 9h11a6 6 0 0 1 0 12h-4",
    "redo": "M16 4l5 5-5 5M21 9H10a6 6 0 0 0 0 12h4",
    "compare": "M9 4H3v16h6M15 4h6v16h-6 M12 2v20",
    "plus": "M5 12h14 M12 5v14",
    "check": "M5 12l5 5 9-10",
    "arrow": "M3 12h18m-6-6 6 6-6 6",
}


@lru_cache(None)
def symbol(name, color):
    return QSvgRenderer((f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
                         f'<path d="{PATHS[name]}" stroke="{color}" stroke-width="1.7" '
                         'fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>').encode())


def glyph(p, name, x, y, size, color):
    symbol(name, color).render(p, R(x-size/2, y-size/2, size, size))


Q = G.QColor
CTR = Qt.AlignCenter
LEFT = Qt.AlignLeft | Qt.AlignVCenter
RIGHT = Qt.AlignRight | Qt.AlignVCenter
MON = 'Cascadia Mono'
SER = 'Georgia'
FACE = 'Noto Serif SC'
BOLD = 'Noto Sans SC'
INK = '#193f38'
CREAM = '#f7f2e4'
RED = '#aa392a'
DARK = '#0d101a'
WARM = '#ffbf8a'


@lru_cache(120)
def face(px, family, strong=False, space=0):
    f = G.QFont()
    f.setFamilies([family, FACE if family == SER else BOLD, "Segoe UI", "Microsoft YaHei UI"])
    f.setPixelSize(px)
    if strong:
        f.setWeight(G.QFont.Bold)
    if space:
        f.setLetterSpacing(G.QFont.AbsoluteSpacing, space)
    return f


def label(p, s, x, y, w, color, px=16, family=BOLD, bold=False, align=LEFT, space=0):
    f = face(px, family, bold, space)
    p.setFont(f)
    fm = p.fontMetrics()
    if bold and px > 14 and fm.horizontalAdvance(s) > w:
        px = max(14, int(px * (w-2) / fm.horizontalAdvance(s)))
        p.setFont(face(px, family, bold, space))
        fm = p.fontMetrics()
    if fm.horizontalAdvance(s) > w:
        s = fm.elidedText(s, Qt.ElideMiddle, int(w))
    p.setPen(Q(color))
    p.drawText(R(x, y-px, w, 2*px), align | Qt.TextSingleLine, s)


def rule(p, x, y, X, Y, c, w=1):
    p.setPen(G.QPen(Q(c), w, Qt.SolidLine, Qt.FlatCap))
    p.drawLine(P(x, y), P(X, Y))


def fill(p, x, y, w, h, c):
    p.fillRect(R(x, y, w, h), Q(c))


def outline(p, c, w, inner=None):
    p.setPen(G.QPen(Q(c), w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin) if c else Qt.NoPen)
    p.setBrush(Q(inner) if inner else Qt.NoBrush)


def poly(p, ps, inner, c=None, w=1):
    outline(p, c, w, inner)
    p.drawPolygon(G.QPolygonF([P(*a) for a in ps]))


def oval(p, x, y, a, b, c=None, w=1, inner=None):
    outline(p, c, w, inner)
    p.drawEllipse(P(x, y), a, b)


def mix(a, b, t):
    return G.QColor(*(round(x+(y-x)*t) for x, y in zip(Q(a).getRgb(), Q(b).getRgb())))


def mark(p, x, y, c):
    p.save()
    p.translate(x, y)
    for i in range(4):
        poly(p, [(2, -1), (2, -16), (14, -16), (14, -10)], c)
        p.rotate(90)
    p.restore()


def strands(p, x, y, c, alpha=1.):
    q = G.QPolygonF(len(x))
    a = q.data()
    # Fill the Qt-owned array of QPointF doubles in one pass per strand.
    a.setsize(2*np.dtype(np.float64).itemsize*len(x))
    v = np.frombuffer(a, dtype=np.float64).reshape((-1, 2))
    v[:, 0] = x
    v[:, 1] = y
    p.setOpacity(alpha)
    ink = G.QPen(c if isinstance(c, G.QBrush) else Q(c), 1, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    ink.setCosmetic(True)
    p.setPen(ink)
    p.setBrush(Qt.NoBrush)
    p.drawPolyline(q)
    p.setOpacity(1.)


class GrantDialog(W.QDialog):
    """Keep only edit history until the user returns to the manager's draft."""

    PAGE = 9

    def __init__(self, parent, docs, space=None, plugin=None):
        super().__init__(parent)
        self.setWindowTitle("工作区授权 · 本地执行器")
        self.setMinimumSize(930, 600)
        screen = parent.screen().availableGeometry()
        scale = min(1.07, (screen.width() - 44) / 1240, (screen.height() - 84) / 800)
        self.resize(round(1240 * scale), round(800 * scale))
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.servers = docs.registry["mcpServers"]
        self.tools = docs.registry["allowTools"]
        self.paths = docs.writable()
        self.spaces, self.plugins = tuple(self.paths), tuple(self.servers)
        self.base = frozenset((s, name) for name, raw in self.servers.items()
                              for s in raw.get("workspaceRoots", ()) if s in self.paths)
        self.history = [self.base]
        self.step = 0
        self.inverse = plugin is not None
        self.space = space if space in self.paths else self.spaces[0]
        self.plugin = plugin if plugin in self.servers else self.plugins[0]
        self.mode = 1
        self.compare = False
        self.areas, self.lifts, self.tips = {}, {}, {}
        self.back = []
        self.hold = self.pressed = self.focus_key = self.effect = None
        self.animation = C.QVariantAnimation(self)
        self.animation.setEasingCurve(C.QEasingCurve.OutCubic)
        self.animation.valueChanged.connect(self.frame)
        self.phase = 1.
        self.motion = W.QApplication.isEffectEnabled(Qt.UI_AnimateMenu)
        for action, keys in {"undo":
            ["Ctrl+Z"], "redo": ["Ctrl+Shift+Z", "Ctrl+Y"],
                             "back": ["Alt+Left"], "find": ["Ctrl+F"], "done": ["Ctrl+Return"],
                             "mode0": ["Ctrl+1"], "mode1": ["Ctrl+2"]}.items():
            for key in keys:
                W.QShortcut(G.QKeySequence(key), self, activated=lambda a=action: self.command((a,)))

    @property
    def current(self):
        return self.history[self.step]

    @property
    def shown(self):
        return self.base if self.compare else self.current

    @property
    def subject(self):
        return self.plugin if self.inverse else self.space

    @property
    def partner(self):
        return self.space if self.inverse else self.plugin

    def names(self, targets):
        return self.plugins if self.inverse != targets else self.spaces

    def pair(self, name):
        return (name, self.plugin) if self.inverse else (self.space, name)

    def detail(self, name, is_plugin):
        if not is_plugin:
            return str(self.paths[name])
        count = len(self.tools.get(name, ()))
        active = self.servers[name].get("enabled", True) and count
        return f"{count} 个工具" + ("" if active else " · 插件已停用")

    def status(self, k):
        live = k in self.shown
        if live != (k in self.base):
            state = "新增" if live else "移除"
        else:
            state = "已选" if live else "未选"
        name = k[1]
        disabled = not self.servers[name].get("enabled", True) or not self.tools.get(name)
        return state + (" · 停用" if disabled and not self.inverse else "")

    def page(self, targets):
        names = self.names(targets)
        index = names.index(self.partner if targets else self.subject)
        start = index // self.PAGE * self.PAGE
        return names[start:start + self.PAGE]

    def total(self):
        names = self.names(True)
        return sum(self.pair(n) in self.shown for n in names), len(names)

    def accept(self):
        # Preserve the original order, extra fields and untouched registrations.
        for name in {p for s, p in self.base ^ self.current}:
            raw = self.servers[name]
            old = raw.get("workspaceRoots", [])
            keep = [s for s in old if s not in self.paths or (s, name) in self.current]
            keep.extend(s for s in self.spaces if s not in old and (s, name) in self.current)
            raw["workspaceRoots"] = keep
        super().accept()

    def reject(self):
        if self.hold or self.pressed:
            self.cancel_press()
            return
        if self.current != self.base:
            choice = W.QMessageBox.question(self, "退出授权编辑", "放弃本次授权修改？", defaultButton=W.QMessageBox.No)
            if choice != W.QMessageBox.Yes:
                return
        super().reject()

    def navigate(self, inverse, name, other=None):
        state = (self.inverse, self.space, self.plugin)
        self.inverse = inverse
        if inverse:
            self.plugin, self.space = name, other or self.space
        else:
            self.space, self.plugin = name, other or self.plugin
        if state != (self.inverse, self.space, self.plugin):
            self.back.append(state)
        self.stop()
        self.focus_key = None
        self.update()

    def frame(self, value):
        self.phase = value
        self.update()

    def stop(self):
        self.animation.stop()
        self.effect = None

    def move(self, index):
        if not 0 <= index < len(self.history):
            return
        before = self.current
        self.step = index
        diff = before ^ self.current
        if len(diff) == 1:
            k = next(iter(diff))
            self.ease(k, self.phase if self.effect == k else float(k in before))
        else:
            self.stop()
        self.update()

    def record(self, links):
        self.history[self.step + 1:] = [links]
        self.move(self.step + 1)

    def ease(self, k, start):
        self.stop()
        target = float(k in self.current)
        if not self.motion or abs(start - target) < .01 or k[1 if self.inverse else 0] != self.subject:
            return
        self.effect = k
        self.animation.setDuration(max(100, round(abs(start - target) * (340, 395)[self.mode])))
        self.animation.setStartValue(start)
        self.animation.setEndValue(target)
        self.phase = start
        self.animation.start()

    def progress(self, k):
        return self.phase if self.effect == k and not self.compare else float(k in self.shown)

    def command(self, key):
        if self.compare or not key:
            return
        op, *args = key
        if self.hold:
            self.cancel_press()
            if op == "back":
                return
        if op.startswith("mode"):
            self.mode = int(op[-1])
            self.stop()
        elif op in ("toggle", "lift"):
            self.space, self.plugin = args
            self.record(self.current ^ {tuple(args)})
        elif op == "go":
            self.navigate(*args)
        elif op == "flip":
            choices = [n for n in self.names(True) if self.pair(n) in self.current]
            name = self.partner if not choices or self.partner in choices else choices[0]
            self.navigate(not self.inverse, name, self.subject)
        elif op == "page":
            targets, index = args
            name = self.names(targets)[index]
            if targets:
                self.navigate(self.inverse, self.subject, name)
            else:
                self.navigate(self.inverse, name)
        elif op == "undo":
            self.move(self.step - 1)
        elif op == "redo":
            self.move(self.step + 1)
        elif op == "find":
            self.find()
        elif op == "done":
            self.accept()
        elif op == "changes":
            self.changes()
        elif op == "back" and self.back:
            self.inverse, self.space, self.plugin = self.back.pop()
            self.stop()
        self.update()

    def action(self, key, x, y, width, height, tip=""):
        self.areas[key] = R(x, y, width, height)
        if tip:
            self.tips[key] = tip

    def hit(self, point):
        pos = self.transform.inverted()[0].map(P(point))
        return next((k for k, rect in reversed(self.areas.items()) if rect.contains(pos)), None)

    def event(self, e):
        if e.type() == C.QEvent.ToolTip:
            tip = self.tips.get(self.hit(e.pos()))
            if tip and not self.hold:
                W.QToolTip.showText(e.globalPos(), tip, self)
            else:
                W.QToolTip.hideText()
            return True
        return super().event(e)

    def cancel_press(self):
        self.pressed = self.hold = None
        self.stop()
        self.compare = False
        self.unsetCursor()
        self.update()

    def mouseMoveEvent(self, e):
        if self.hold:
            k, pt, travel, start = self.hold
            drag = self.transform.inverted()[0].map(P(e.pos()))-pt
            if self.effect == k or drag.manhattanLength() > 5:
                self.effect = k
                self.phase = max(0., min(1., start-P.dotProduct(drag, travel)/P.dotProduct(travel, travel)))
                self.setCursor(Qt.ClosedHandCursor)
                self.update()
            return
        key = self.hit(e.pos())
        self.setCursor(Qt.PointingHandCursor if key else Qt.ArrowCursor)
        if self.pressed and not self.areas.get(self.pressed, R()).contains(self.transform.inverted()[0].map(P(e.pos()))):
            if self.pressed[0] == 'compare':
                self.compare = False
            self.pressed = None
            self.update()

    def mousePressEvent(self, e):
        self.focus_key = None
        if e.button() != Qt.LeftButton or self.compare:
            return
        self.pressed = self.hit(e.pos())
        if self.pressed == ('compare',):
            self.compare = True
        elif self.pressed in self.lifts:
            k = self.pressed[1:]
            self.stop()
            self.hold = (k, self.transform.inverted()[0].map(P(e.pos())), self.lifts[self.pressed], float(k in self.current))
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        key, self.pressed = self.pressed, None
        if self.hold:
            k, _, _, start = self.hold
            self.mouseMoveEvent(e)
            self.hold = None
            self.setCursor(Qt.PointingHandCursor if self.hit(e.pos()) else Qt.ArrowCursor)
            if self.effect == k:
                if abs(self.phase-start) >= .48 and self.rect().contains(e.pos()):
                    self.command(('toggle', *k))
                else:
                    self.ease(k, self.phase)
            elif key and key == self.hit(e.pos()):
                self.command(('toggle', *k))
            self.update()
            return
        if key == ('compare',):
            self.compare = False
        elif key and key == self.hit(e.pos()):
            self.command(key)
        self.update()

    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key_Escape and (self.hold or self.pressed):
            self.cancel_press()
            return
        if self.hold:
            return
        if k == Qt.Key_Space and not e.isAutoRepeat():
            self.compare = True
            self.update()
        elif k in (Qt.Key_Return, Qt.Key_Enter) and not e.isAutoRepeat():
            self.command(self.focus_key)
        elif k in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Down, Qt.Key_Up) and self.areas and not self.compare:
            if self.focus_key not in self.areas:
                self.focus_key = ('toggle', self.space, self.plugin)
            else:
                s = self.areas[self.focus_key].center()
                horiz = k in (Qt.Key_Left, Qt.Key_Right)
                direction = 1 if k in (Qt.Key_Right, Qt.Key_Down) else -1
                choices = []
                for key, r in self.areas.items():
                    d = r.center()-s
                    dx, dy = (d.x(), d.y()) if horiz else (d.y(), d.x())
                    if dx*direction > 4:
                        choices.append((abs(dx)+3*abs(dy), key))
                if choices:
                    self.focus_key = min(choices)[1]
            self.update()
        else: super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self.compare = False
            self.update()

    def focusOutEvent(self, e):
        self.focus_key = None
        self.cancel_press()

    def paintEvent(self, e):
        p = G.QPainter(self)
        p.setRenderHints(G.QPainter.Antialiasing | G.QPainter.TextAntialiasing | G.QPainter.SmoothPixmapTransform)
        self.areas.clear()
        self.lifts.clear()
        self.tips.clear()
        scale = min(self.width()/1240, self.height()/800)
        paper = (CREAM, DARK)[self.mode]
        fill(p, 0, 0, self.width(), self.height(), paper)
        p.translate((self.width()-1240*scale)/2, (self.height()-800*scale)/2)
        p.scale(scale, scale)
        self.transform = p.transform()
        self.extra = (self.width()/scale-1240)/2
        self.dy = (self.height()/scale-800)/2
        (self.rose, self.wave)[self.mode](p)
        self.controls(p)
        if self.focus_key in self.areas:
            p.setPen(G.QPen(Q(RED if self.mode == 0 else '#ffbc50'), 2, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRect(self.areas[self.focus_key])
        p.end()

    def controls(self, p):
        i = self.mode
        c = (INK, '#ede7dc')[i]
        active = (RED, WARM)[i]
        muted = ('#716951', '#b0b0bf')[i]
        mark(p, 48, 44, active)
        label(p, "工作区授权", 78, 43, 185, c, 21, FACE if not i else BOLD, True, space=2)
        for j, name in enumerate(("印纹", "弦光")):
            x = 870+128*j
            color = active if i == j else c
            if i == j:
                oval(p, x-16, 44, 4, 4, inner=color)
            label(p, name, x, 43, 64, color, 17, FACE if not i else BOLD, i == j, space=2)
            label(p, '0'+str(j+1), x+51, 45, 35, color, 12, MON)
            self.action(('mode'+str(j),), x-25, 17, 111, 54, f'{name}   Ctrl+{j+1}')
        label(p, '完成', 1153, 43, 53, active, 17, BOLD, True, CTR)
        glyph(p, 'check', 1139, 44, 21, active)
        self.action(('done',), 1112, 17, 106, 54, '将本次改动带回设置页。点击「应用设置」后保存。  Ctrl+Enter')
        if self.back:
            glyph(p, 'back', 583, 44, 20, c)
            label(p, '返回', 602, 43, 55, c, 15)
            self.action(('back',), 560, 20, 92, 48)
        glyph(p, 'search', 719, 44, 20, c)
        label(p, '查找', 739, 43, 60, c, 15)
        self.action(('find',), 697, 20, 94, 48, '查找工作区、路径或插件   Ctrl+F')
        text = ('向外牵引或向内收回', '上提接入，下拉断开')[i] + '。点圆点切换，点名称反查'
        if self.hold and self.hold[0] == self.effect:
            text = '松开切换授权' if abs(self.phase-self.hold[3]) >= .48 else '继续拖动切换授权，Esc 取消'
        if self.compare:
            text = '正在对比原始授权，松开返回'
        label(p, text, 35, 764, 470, c, 15)
        for j, (name, avail) in enumerate([('undo', self.step > 0), ('redo', self.step+1 < len(self.history))]):
            x = 785+j*53
            glyph(p, name, x, 765, 21, c if avail else mix(c, (CREAM, DARK)[i], .68).name())
            if avail:
                self.action((name,), x-23, 742, 46, 46, '重做  Ctrl+Y' if j else '撤销  Ctrl+Z')
        glyph(p, 'compare', 908, 765, 20, c)
        label(p, '松开返回' if self.compare else '按住对比', 930, 764, 72, c, 15)
        label(p, 'Space', 1001, 766, 64, muted, 14, MON)
        self.action(('compare',), 890, 742, 168, 46)
        label(p, '改动  '+str(len(self.current ^ self.base)).zfill(2), 1099, 764, 99, active, 16, BOLD, True, RIGHT)
        self.pager(p, True, 586, 765, c)
        if self.current != self.base:
            self.action(('changes',), 1090, 742, 116, 46)

    def endpoint(self, p, name, x, y, clr, light):
        k = self.pair(name)
        live = k in self.shown
        key = ('toggle', *k)
        core = (CREAM, DARK)[self.mode]
        if self.hold and self.hold[0] == k:
            live = self.progress(k) > .5
        a = 10 if self.pressed == key else 12
        oval(p, x, y, a+3, a+3, inner=core)
        oval(p, x, y, a, a, clr if live else light, 1.4, clr if live else core)
        glyph(p, 'check' if live else 'plus', x, y, a*1.48, core if live else light)
        self.action(key, x-22, y-22, 44, 44, f'{k[0]}  ↔  {k[1]}  ·  '+('取消选择' if live else '选择根目录'))

    def axis(self, p, x, y, c, s, serif):
        label(p, '插件' if self.inverse else '工作区', x, y, 90, c, 17, FACE if serif else BOLD, True, space=2)
        glyph(p, 'swap', x+(64 if self.inverse else 85), y, 18, s)
        self.action(('flip',), x-6, y-25, 114, 50, '切换工作区和插件的查看方向')
        self.pager(p, False, 110 if serif else 260, 668 if serif else 609, c)

    def pager(self, p, targets, x, y, color):
        names = self.names(targets)
        if len(names) <= self.PAGE:
            return
        index = names.index(self.partner if targets else self.subject) // self.PAGE
        pages = (len(names) + self.PAGE - 1) // self.PAGE
        label(p, f"{index + 1} / {pages}", x-40, y, 80, color, 15, MON, align=CTR)
        for d, symbol in ((-1, "back"), (1, "arrow")):
            if 0 <= index + d < pages:
                glyph(p, symbol, x + d*60, y, 19, color)
                self.action(("page", targets, (index+d)*self.PAGE), x+d*60-20, y-20, 40, 40)

    def link_name(self, p, name, x, y, width, color, size, family, align, state_color):
        label(p, name, x, y, width, color, size, family, True, align)
        label(p, self.status(self.pair(name)), x, y+25, width, state_color, 14,
              BOLD if self.mode else FACE, align = align)
        self.action(("go", not self.inverse, name, self.subject), x, y-21, width, 64,
                    f"{name}  ·  {self.detail(name, not self.inverse)}")

    def changes(self):
        menu = W.QMenu(self)
        for space, plugin in sorted(self.current ^ self.base):
            op = "新增" if (space, plugin) in self.current else "移除"
            menu.addAction(f"{op}    {space}  →  {plugin}",
                           lambda checked = False, s = space, n = plugin: self.navigate(False, s, n))
        menu.addSeparator()
        menu.addAction("还原本次修改", lambda: self.record(self.base))
        point = self.transform.map(P(1190, 738)).toPoint()
        menu.exec_(self.mapToGlobal(point - C.QPoint(menu.sizeHint().width(), menu.sizeHint().height())))
        menu.deleteLater()

    def find(self):
        dialog = W.QDialog(self)
        dialog.setWindowTitle("查找工作区或插件")
        dialog.resize(620, 460)
        box = W.QVBoxLayout(dialog)
        box.setContentsMargins(20, 20, 20, 18)
        field = W.QLineEdit()
        field.setPlaceholderText("工作区名称、路径或插件名")
        field.setClearButtonEnabled(True)
        box.addWidget(field)
        result = W.QListWidget()
        box.addWidget(result)
        box.addWidget(W.QLabel("仅读写工作区可用作插件根目录。MCP roots 不提供系统级沙箱。"))

        def populate():
            result.clear()
            for is_plugin, names in enumerate((self.spaces, self.plugins)):
                for name in names:
                    detail = self.detail(name, is_plugin)
                    if field.text().strip().casefold() in f"{name} {detail}".casefold():
                        prefix = "插件" if is_plugin else "目录"
                        item = W.QListWidgetItem(f"{prefix}    {name}     {detail}", result)
                        item.setData(Qt.UserRole, (bool(is_plugin), name))
            result.setCurrentRow(0)

        field.textChanged.connect(populate)
        field.returnPressed.connect(lambda: result.currentItem() and dialog.accept())
        result.itemActivated.connect(dialog.accept)
        populate()
        if dialog.exec_() and result.currentItem():
            self.navigate(*result.currentItem().data(Qt.UserRole))
        dialog.deleteLater()

    def rose(self, p):
        cx, cy = 749, 399
        accent = '#ad3722'
        subtle = '#726b55'
        pts = self.page(True)
        items = self.page(False)
        dim = len(pts)
        start = pi+.13 if dim%4 == 0 else pi
        angles = [start+j*2*pi/dim for j in range(dim)]
        keys = [self.pair(n) for n in pts]
        act = tuple(self.progress(k) for k in keys)
        p.save()
        p.translate(cx, cy)
        theta = np.linspace(-pi, pi, 1161)
        u, v = np.cos(theta), np.sin(theta)
        weight = np.zeros_like(theta)
        for a, val in zip(angles, act):
            if val > 0:
                d = np.angle(np.exp(1j*(theta-a)))
                weight += val*np.cos(np.minimum(abs(d)*dim*.5, pi/2))**2
        z = (theta-start)*dim
        for j in range(44):
            t = j/43
            r = 158+29*t+14*np.cos(2*z+5*t)+10*np.sin(3*z-5*t)
            r += weight*(32+45*t+9*np.cos(2*z-t*5))
            strands(p, r*u, r*v, '#bb0b685d', .78)
        for j in range(29):
            t = j/28
            r = 155+14*t+9*np.cos(3*z-6*t)+6*np.sin(2*z+4*t)
            r += weight*(10+72*t)
            strands(p, r*u, r*v, '#ca23534c', .72)
        for j in range(22):
            t = j/21
            r = 173+20*t+13*np.sin(2*z+6*t)+8*np.cos(3*z-t*5)+56*weight
            strands(p, r*u, r*v, '#c48b682b', .61)
        oval(p, 0, 0, 138, 138, inner=CREAM)
        for r, w, c in ((132, .9, '#949169'), (134, .5, '#b08d52'), (137, 1.4, INK)):
            oval(p, 0, 0, r, r, c, w)
        for i in range(120):
            a = i*pi/60
            r = 127 if i%5 else 123
            rule(p, r*cos(a), r*sin(a), 130*cos(a), 130*sin(a), '#ac9865', .8)
        for i, angle in enumerate(angles):
            co, si = cos(angle), sin(angle)
            k = keys[i]
            target = 287
            x, y = target*co, target*si
            color = accent if k in self.base ^ self.shown else INK
            rule(p, (184+62*act[i])*co, (184+62*act[i])*si, x, y, color if k in self.shown else '#a49f8b', 1.3 if k in self.shown else .9)
        p.restore()
        for j, n in enumerate(pts):
            a = angles[j]
            r = 287
            px, py = cx+r*cos(a), cy+r*sin(a)
            k = keys[j]
            c = accent if k in self.base ^ self.shown else INK
            self.endpoint(p, n, px, py, c, subtle)
            self.lifts[('toggle', *k)] = P(-76*cos(a), -76*sin(a))
            sx = cos(a)
            ax = abs(sx)
            tx = px+(1 if sx > 0 else -1)*25
            ty = py if ax > .75 else py+(1 if sin(a) > 0 else -1)*13
            align = LEFT if sx > 0 else RIGHT
            width = 141 if ax > .75 else 149
            lx = tx if align == LEFT else tx-width
            self.link_name(p, n, lx, ty-5, width, INK, 21 if len(n) <= 11 else 17, SER, align,
                           accent if k in self.base ^ self.shown else subtle)
        cur = self.subject
        count, total = self.total()
        label(p, 'M C P   /   '+str(self.names(False).index(cur)+1).zfill(2), cx-90, cy-77, 180, subtle, 13, MON, False, CTR)
        label(p, cur, cx-113, cy-29, 226, INK, 34, SER, True, CTR)
        label(p, self.detail(cur, self.inverse), cx-119, cy+6, 238, subtle, 14, MON, False, CTR)
        rule(p, cx-28, cy+36, cx+28, cy+36, accent, 1.5)
        label(p, f'已选  {count}  /  {total}', cx-92, cy+67, 184, INK, 16, FACE, True, CTR)
        self.action(('flip', 'center'), cx-114, cy-65, 228, 132, cur+' · '+self.detail(cur, self.inverse))
        self.axis(p, 49, 126, INK, accent, True)
        radius = 550
        line_angles = np.linspace(pi-.51, pi+.51, 126)
        for offset, color in [(0, '#b8ad8b'), (6, '#d9ceb2')]:
            strands(p, cx+(radius+offset)*np.cos(line_angles), cy+(radius+offset)*np.sin(line_angles), color, .95)
        for i, n in enumerate(items):
            a = pi+.42-(i*.84/(len(items)-1)) if len(items) > 1 else pi
            x = cx+radius*cos(a)
            y = cy+radius*sin(a)
            sel = n == cur
            ink = accent if sel else INK
            oval(p, x, y, 6 if sel else 3, 6 if sel else 3, ink, 1.3, ink if sel else CREAM)
            if sel:
                oval(p, x, y, 10, 10, ink, .7)
            label(p, n, x-191, y-1, 168, ink, 23 if sel else 18, SER, sel, RIGHT)
            self.action(('go', self.inverse, n), x-195, y-24, 210, 48, n+' · '+self.detail(n, self.inverse))
        if len(self.names(False)) <= self.PAGE:
            label(p, '完成后回到设置页应用', 42, 667, 222, subtle, 14, FACE, space=1)

    def wave(self, p):
        fg = '#f8f1ec'
        cream = '#ffe1b0'
        quiet = '#bcbcd4'
        cur = self.subject
        items = self.page(False)
        pts = self.page(True)
        keys = [self.pair(t) for t in pts]
        act = np.array([self.progress(k) for k in keys])
        count, total = self.total()
        xs = np.linspace(107, 1133, len(pts)) if len(pts) > 1 else np.array([620.])
        width = min(300, xs[1]-xs[0]) if len(pts) > 1 else 300
        ys = 320+37*np.cos(xs/227-.18)+17*np.cos(xs/132-1)
        left = -self.extra-1
        right = 1241+self.extra
        x = np.linspace(left-90, right+90, 650)
        g = G.QRadialGradient(656, 422, 785)
        g.setColorAt(0, Q('#162339'))
        g.setColorAt(.63, Q('#101629'))
        g.setColorAt(1, Q('#0b0d17'))
        p.fillRect(R(left, -self.dy, right-left, 801+2*self.dy), g)
        level = 450+34*np.sin(x/171+.7)-19*np.cos(x/88)
        y0 = level.copy()
        fade = 0*x+1
        for j, c in enumerate(xs):
            u = (x-c)/width
            k = np.where(abs(u) < 1, np.cos(u*pi/2)**2, 0)*act[j]
            y0 += (ys[j]-level)*k
            fade *= 1-.92*k
        p.save()
        p.setCompositionMode(G.QPainter.CompositionMode_Plus)
        grad = G.QLinearGradient(0, 0, 1240, 0)
        for pos, color in [(0, '#7569fd'), (.21, '#2396ae'), (.32, '#53f0d2'), (.51, '#405ccd'), (.62, '#8e64ec'), (.79, '#fa6951'), (.91, '#d9a573'), (1, '#612693')]:
            grad.setColorAt(pos, Q(color))
        brush = G.QBrush(grad)
        for j in range(84):
            t = j/83
            a = t*pi*2
            sway = (t-.5)*np.sin(x/171+3.1)*112+np.sin(x/120+a)*42+14*np.sin(2*a+x/110)+18*np.cos(x/50+2*t)
            yy = y0+sway*fade+(t-.32)*86*fade
            xx = x+(t-.5)*(24+66*np.sin(x/80))*fade
            strands(p, xx, yy, brush, .67 if j%5 else .92)
        for j in range(41):
            t = j/40
            yy = y0+fade*(31*np.sin(x/77+1.5+t*2)-50*np.cos(x/163+2.3*t)+6*np.cos(x/69+8*t))+8*(1-fade)
            strands(p, x, yy, brush, .51)
        for j in range(14):
            t = j/13
            yy = y0+fade*(6*np.sin(x/35)+36*np.cos(x/127+t*3.1)+t*41)-5
            strands(p, x, yy, brush, .5)
        p.restore()
        for j, n in enumerate(pts):
            k = keys[j]
            px = xs[j]
            py = ys[j]
            live = k in self.shown
            color = WARM if k in self.base ^ self.shown else '#7de2d6'
            stop = float(np.interp(px, x, y0))
            if stop > py+14:
                rule(p, px, py+13, px, stop, '#8194bb', .85)
                oval(p, px, stop, 5, 5, '#f6f5ed', 1.5, DARK)
            self.endpoint(p, n, px, py, color, quiet)
            dy = float(np.interp(px, x, level))-py
            self.lifts[('toggle', *k)] = P(0, dy)
            if stop > py+14:
                self.action(('lift', *k), px-21, stop-21, 42, 42)
                self.lifts[('lift', *k)] = P(0, dy)
            room = min(width-7, 2*min(px, 1240-px)-23)
            size = 23 if len(n) <= 11 and width > 165 else 17
            self.link_name(p, n, px-room/2, py-63, room, fg, size, 'Segoe UI', CTR,
                           color if k in self.base ^ self.shown or live else quiet)
        label(p, cur, 35, 126, 740, fg, 66, 'Gotham', True)
        label(p, self.detail(cur, self.inverse), 40, 187, 630, quiet, 16, MON)
        label(p, '已选', 950, 128, 115, quiet, 16, BOLD, False, RIGHT)
        label(p, str(count).zfill(2), 1078, 128, 70, cream, 38, MON, True, CTR)
        label(p, '/ '+str(total).zfill(2), 1148, 129, 68, quiet, 20, MON)
        self.action(('flip', 'center'), 34, 87, 595, 109, cur+' · '+self.detail(cur, self.inverse))
        self.axis(p, 40, 609, fg, WARM, False)
        label(p, '完成后回到设置页应用', 930, 608, 276, quiet, 14, align=RIGHT, space=1)
        arc = 646+25*np.sin(x/1240*pi)
        strands(p, x, arc, '#635e74', .9)
        # Make room for long aliases without shifting a label after selection.
        metrics = G.QFontMetrics(face(17, 'Segoe UI', True))
        spans = np.array([min(204, metrics.horizontalAdvance(n)+26) for n in items], dtype=float)
        budget = 1172
        spans *= min(1, budget / spans.sum())
        spans += (budget - spans.sum()) / len(items)
        left_edge = 34
        for n, span in zip(items, spans):
            xx = left_edge + span/2
            left_edge += span
            yy = 646+25*sin(xx/1240*pi)
            flag = cur == n
            col = cream if flag else '#ccc9d8'
            oval(p, xx, yy, 5 if flag else 2.5, 5 if flag else 2.5, col, 1, col if flag else DARK)
            if flag:
                oval(p, xx, yy, 10, 10, col, 1)
            label(p, n, xx-span/2+5, yy+28, span-10, col, 17 if flag else 16, 'Segoe UI', flag, CTR)
            self.action(('go', self.inverse, n), xx-span*.49, yy-16, span*.98, 65, n+' · '+self.detail(n, self.inverse))
