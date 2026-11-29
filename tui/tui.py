"""The full-screen Linux terminal interface."""

from collections import deque
import curses
from datetime import datetime
from itertools import chain, islice
import re
import unicodedata

from spd_dump import ANSI


TABS = (("fdl", "FDL2"), ("logs", "日志"), ("cradle", "摇篮"), ("shell", "Shell"))
PAGES = tuple(page for page, _ in TABS)
TAB_ROW = 1
ENTER = ("\n", "\r", curses.KEY_ENTER)
MIN_COLUMNS, MIN_ROWS = 28, 12
CLICK_BUTTONS = curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED
WHEEL_UP = curses.BUTTON4_PRESSED
WHEEL_DOWN = getattr(curses, "BUTTON5_PRESSED", 0)
# Python 3.9 can omit button 5 with ncurses' five-bit button masks.
if not WHEEL_DOWN and WHEEL_UP == curses.BUTTON1_PRESSED << 15:
    WHEEL_DOWN = WHEEL_UP << 5
WHEEL_LINES = 3
KEY_SEQUENCE = re.compile(r"\x1b\[([0-9;]*)([A-Za-z~])\Z")
KEY_POLL_MS = 50
ARROWS = {"A": curses.KEY_UP, "B": curses.KEY_DOWN, "C": curses.KEY_RIGHT, "D": curses.KEY_LEFT,
          "H": curses.KEY_HOME, "F": curses.KEY_END}
TILDE_KEYS = {"1": curses.KEY_HOME, "4": curses.KEY_END, "5": curses.KEY_PPAGE,
              "6": curses.KEY_NPAGE, "7": curses.KEY_HOME, "8": curses.KEY_END}
MODIFIED_KEYS = {b"kLFT3": "previous_tab", b"kRIT3": "next_tab", b"kPRV3": "page_up",
                 b"kPRV5": "page_up", b"kPRV7": "page_up", b"kNXT3": "page_down",
                 b"kNXT5": "page_down", b"kNXT7": "page_down"}


def read_key(window):
    key = window.get_wch()
    if key != "\x1b":
        return MODIFIED_KEYS.get(curses.keyname(key), key) if isinstance(key, int) else key
    # Some phone terminals send normal CSI cursor keys even in keypad mode.
    window.timeout(0)
    try:
        try:
            next_key = window.get_wch()
        except curses.error:
            return key
        if next_key in (curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_PPAGE, curses.KEY_NPAGE):
            return {curses.KEY_LEFT: "previous_tab", curses.KEY_RIGHT: "next_tab",
                    curses.KEY_PPAGE: "page_up", curses.KEY_NPAGE: "page_down"}[next_key]
        if next_key != "[":
            if isinstance(next_key, str):
                curses.unget_wch(next_key)
            else:
                curses.ungetch(next_key)
            return key
        sequence = "\x1b["
        for _ in range(12):
            suffix = window.get_wch()
            if not isinstance(suffix, str):
                curses.ungetch(suffix)
                break
            sequence += suffix
            if match := KEY_SEQUENCE.fullmatch(sequence):
                arguments, final = match.groups()
                if arguments == "1;3" and final in "CD":
                    return "previous_tab" if final == "D" else "next_tab"
                if final == "~":
                    return TILDE_KEYS.get(arguments.split(";")[0], curses.KEY_RESIZE)
                return ARROWS.get(final, curses.KEY_RESIZE)
            if suffix not in "0123456789;":
                break
        return curses.KEY_RESIZE
    except curses.error:
        return key
    finally:
        window.timeout(KEY_POLL_MS)


def width(char):
    if unicodedata.combining(char) or unicodedata.category(char) in {"Mn", "Me"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def clip(text, limit):
    used = 0
    for index, char in enumerate(text):
        used += width(char)
        if used > limit:
            return text[:index]
    return text


def display(text):
    text = ANSI.sub("", str(text)).replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    return "".join(char for char in text if char == "\n" or char.isprintable())


def wrap_line(line, columns):
    start = used = 0
    for index, char in enumerate(line):
        cells = width(char)
        if used + cells > columns and index > start:
            yield line[start:index]
            start, used = index, 0
        used += cells
    yield line[start:]


class Transcript:
    def __init__(self):
        self.lines = deque(maxlen=4000)
        self.tail = ""
        self.offset = 0
        self._at_top = False

    def append(self, text, *, new_session=False):
        text = display(text)
        if not text:
            return
        if new_session and self.tail:
            text = "\n" + text
        previous_tail = bool(self.tail)
        *lines, self.tail = (self.tail + text).split("\n")
        self.tail = self.tail[-65536:]
        self.lines.extend(line[-65536:] for line in lines)
        if self.offset or self._at_top:
            self.scroll(len(lines) + bool(self.tail) - previous_tail)

    @property
    def browsing(self):
        return self.offset > 0 or self._at_top

    def follow(self):
        self.offset = 0
        self._at_top = False

    def scroll(self, delta):
        end = max(0, len(self.lines) + bool(self.tail) - 1)
        self.offset = max(0, min(end, self.offset + delta))
        if delta > 0 and end == 0:
            self._at_top = True
        elif delta < 0:
            self._at_top = False

    def visible(self, height, columns):
        if height <= 0 or columns <= 0:
            return []
        if self.browsing:
            # Reserve a full screen of wrapped rows at the start of history.
            rows = []
            history = chain(self.lines, (self.tail,) if self.tail else ())
            for index, line in enumerate(history):
                rows.extend(islice(wrap_line(line, columns), height - len(rows)))
                if len(rows) == height:
                    max_offset = len(self.lines) + bool(self.tail) - index - 1
                    if self._at_top or self.offset >= max_offset:
                        self.offset = max_offset
                        self._at_top = True
                        return rows
                    break
            else:
                self.follow()
                return rows

        history = chain((self.tail,) if self.tail else (), reversed(self.lines))
        rows = []
        for line in islice(history, self.offset, None):
            # Keep the right end of long lines visible when following the output.
            rows.extend(reversed(list(wrap_line(line, columns))))
            if len(rows) >= height:
                break
        return list(reversed(rows[:height]))


class Editor:
    def __init__(self):
        self.line = ""
        self.cursor = 0
        self.history = deque(maxlen=100)
        self.index = 0
        self.draft = ""

    def replace(self, value):
        self.line, self.cursor = value, len(value)

    def submitted(self):
        if not self.history or self.line != self.history[-1]:
            self.history.append(self.line)
        self.index = len(self.history)
        self.draft = ""
        self.replace("")

    def key(self, key):
        if key == curses.KEY_LEFT:
            self.cursor = max(0, self.cursor - 1)
        elif key == curses.KEY_RIGHT:
            self.cursor = min(len(self.line), self.cursor + 1)
        elif key == curses.KEY_HOME:
            self.cursor = 0
        elif key == curses.KEY_END:
            self.cursor = len(self.line)
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            end = len(self.history)
            if self.index == end:
                self.draft = self.line
            delta = -1 if key == curses.KEY_UP else 1
            self.index = min(end, max(0, self.index + delta))
            self.replace(self.draft if self.index == end else self.history[self.index])
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f") and self.cursor:
            self.line = self.line[:self.cursor - 1] + self.line[self.cursor:]
            self.cursor -= 1
        elif key == curses.KEY_DC:
            self.line = self.line[:self.cursor] + self.line[self.cursor + 1:]
        elif key == "\x15":  # Ctrl+U
            self.replace("")
        elif isinstance(key, str) and key.isprintable():
            self.line = self.line[:self.cursor] + key + self.line[self.cursor:]
            self.cursor += 1

    def viewport(self, columns):
        start = self.cursor
        used = 0
        while start and used + width(self.line[start - 1]) < columns:
            start -= 1
            used += width(self.line[start])
        return self.line[start:], used


class TesterTui:
    def __init__(self, window, session, mode, *, demo=False):
        self.window, self.session, self.mode, self.demo = window, session, mode, demo
        self.page = "fdl"
        self.editing = False
        self.exit_selected = False
        self.cradle_selection = "pet"
        self.click_targets = []
        self.logs = {name: Transcript() for name in ("fdl", "logs", "shell")}
        self.editors = {name: Editor() for name in ("fdl", "shell")}
        self.status = "准备连接"
        self.notice = ""
        self.archive = ""
        self.flash_ready = self.shell_ready = self.cradle_ready = False
        self.shell_seen_ready = False
        self.shell_state = "等待 U2S Shell"
        self.file_state = ""
        self.cradle_state = "等待摇篮驱动确认续期"
        self.last_pet = None
        self.shell_request = None
        self.cursor_visible = None
        window.keypad(True)
        window.timeout(KEY_POLL_MS)
        mouse_mask, _ = curses.mousemask(CLICK_BUTTONS | WHEEL_UP | WHEEL_DOWN)
        self.mouse_enabled = bool(mouse_mask & CLICK_BUTTONS)
        self.accent = curses.A_BOLD
        self.good = curses.A_BOLD
        if curses.has_colors():
            try:
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_CYAN, -1)
                curses.init_pair(2, curses.COLOR_GREEN, -1)
                self.accent |= curses.color_pair(1)
                self.good |= curses.color_pair(2)
            except curses.error:
                pass

    def call(self, method, *args):
        try:
            result = getattr(self.session, method)(*args)
        except (OSError, RuntimeError, ValueError) as error:
            self.notice = str(error)
            return False
        self.notice = "当前连接状态无法执行此操作" if result is False else ""
        return result

    def show_page(self, page):
        self.page = page
        self.editing = False

    def change_phase(self, page):
        self.show_page(page)
        self.cradle_selection = "pet"
        self.flash_ready = self.shell_ready = self.cradle_ready = False
        self.shell_seen_ready = False
        self.shell_state = "等待 U2S Shell"
        self.file_state = ""
        self.cradle_state = "等待摇篮驱动确认续期"
        self.last_pet = self.shell_request = None

    def apply(self, kind, data):
        message = data.get("text", data.get("message", ""))
        state = data.get("state")
        if kind == "flash_state":
            if state == "connecting":
                self.change_phase("fdl")
            self.flash_ready = state == "ready"
            retries = data.get("retries")
            self.status = f"{message} · 重试 {retries} 次" if retries else message
            if data.get("trace") or state == "error":
                self.logs["fdl"].append(f"[连接] {message}\n", new_session=True)
        elif kind == "flash_command":
            self.status = "等待 spd_dump 退出后接管日志" if data.get("reboot") else "spd_dump 执行中"
        elif kind == "flash_output":
            self.logs["fdl"].append(message)
        elif kind == "u2s_state":
            if state == "waiting":
                self.change_phase("logs")
                self.archive = ""
            elif state in {"disconnected", "error", "stopped"}:
                self.shell_ready = self.cradle_ready = False
                self.file_state = ""
            self.archive = data.get("path", self.archive)
            self.status = message
        elif kind == "u2s_log":
            self.logs["logs"].append(message)
        elif kind == "cradle_state":
            self.cradle_ready = data["ready"] and state != "rebooting"
            if not self.cradle_ready:
                self.cradle_selection = "pet"
            self.cradle_state = message
        elif kind == "cradle_pet":
            self.last_pet = datetime.fromtimestamp(data["ack_at"]).strftime("%H:%M:%S")
        elif kind == "shell_state":
            self.shell_ready = data["ready"]
            self.shell_state = message
            if self.shell_ready and not self.shell_seen_ready:
                self.shell_seen_ready = True
                if self.page != "shell" and not self.exit_selected:
                    self.show_page("shell")
            if state in {"ready", "rebooting"}:
                self.status = message
        elif kind == "shell_output":
            self.logs["shell"].append(message, new_session=data.get("new_session", False))
        elif kind == "file_transfer":
            self.file_state = message if state == "progress" else ""
            if state != "progress":
                self.logs["shell"].append(f"\n[文件] {message}\n")
                if state == "error":
                    self.notice = message
        elif kind == "error":
            self.status = message

    def draw_text(self, row, column, value, attr=0):
        _, columns = self.window.getmaxyx()
        text = clip(display(value).replace("\n", " "), columns - column - 1)
        if text:
            self.window.addstr(row, column, text, attr)
        return sum(map(width, text))

    def draw_control(self, row, column, label, attr, action):
        end = column + self.draw_text(row, column, label, attr)
        if action is not None and self.mouse_enabled:
            self.click_targets.append((row, range(column, end), action))
        return end

    def draw_cradle(self, action_row):
        self.draw_text(5, 1, self.cradle_state, self.good if self.cradle_ready else 0)
        if self.last_pet:
            self.draw_text(6, 1, f"最近续期  {self.last_pet}")
        if self.session.auto_pet:
            self.draw_text(7, 1, "续期间隔  5 秒")
        auto = "开启" if self.session.auto_pet else "关闭"
        selected = self.cradle_selection == "pet"
        end = self.draw_control(action_row, 1, f"[自动摇晃 {auto}]",
                                self.accent | (curses.A_REVERSE if selected else 0), "pet")
        attr = self.accent | (0 if selected else curses.A_REVERSE)
        self.draw_control(action_row, end + 1, "[手动重启]", attr if self.cradle_ready else curses.A_DIM,
                          "reboot" if self.cradle_ready else None)

    def draw_command(self, row, columns, editor, ready):
        label = "[发送]"
        send_column = columns - 1 - sum(map(width, label))
        prompt = "> " if self.editing else "/ "
        offset = 1 + self.draw_text(row, 1, prompt, self.accent)
        available = send_column - offset - 1
        text, insert_at = editor.viewport(available)
        if not self.editing and not editor.line:
            text = "输入命令"
        self.draw_text(row, offset, clip(text, available), 0 if self.editing else curses.A_DIM)
        if self.mouse_enabled:
            self.click_targets.append((row, range(1, send_column - 1), "edit"))
        enabled = ready and bool(editor.line.strip())
        self.draw_control(row, send_column, label, self.accent if enabled else curses.A_DIM,
                          "send" if enabled else None)
        return (row, offset + insert_at) if self.editing else None

    def draw_footer(self, row):
        column = 0
        for label, action in (("[上翻]", "page_up"), ("[下翻]", "page_down")):
            enabled = self.page in self.logs
            column = 1 + self.draw_control(row, column, label, self.accent if enabled else curses.A_DIM,
                                           action if enabled else None)
        _, columns = self.window.getmaxyx()
        attr = self.accent | (curses.A_REVERSE if self.exit_selected else 0)
        self.draw_control(row, columns - 7, "[退出]", attr, "quit")

    def draw(self):
        rows, columns = self.window.getmaxyx()
        self.window.erase()
        self.click_targets.clear()
        editor = self.editors.get(self.page)
        cursor = None
        if rows < MIN_ROWS or columns < MIN_COLUMNS:
            self.draw_text(0, 0, f"请将终端放大到 {MIN_COLUMNS}×{MIN_ROWS}")
        else:
            title = " SPRD-U2S-TESTER   " + ("演示" if self.demo else "VP19")
            self.window.addstr(0, 0, " " * (columns - 1), curses.A_REVERSE)
            self.draw_text(0, 0, title, curses.A_REVERSE | curses.A_BOLD)
            col = 1
            for name, label in TABS:
                attr = self.accent | curses.A_REVERSE if name == self.page else 0
                col = self.draw_control(TAB_ROW, col, f" {label} ", attr, name)
            self.draw_text(2, 1, self.status, curses.A_BOLD)
            self.window.hline(3, 1, curses.ACS_HLINE, columns - 2)
            action_row = rows - 3
            if self.page == "cradle":
                self.draw_cradle(action_row)
                hint = "↑/↓ 选择  Enter 执行"
            else:
                log = self.logs[self.page]
                start = 4
                ready = self.flash_ready
                if self.page == "logs" and self.archive:
                    self.draw_text(start, 1, f"存档  {self.archive}", self.accent)
                    start += 1
                if self.page == "shell":
                    pending = self.shell_request is not None and not self.shell_request.done()
                    ready = self.shell_ready and not pending
                    info = "命令执行中" if pending else self.shell_state
                    self.draw_text(start, 1, self.file_state or info, self.good if ready else 0)
                    start += 1
                for row, line in enumerate(log.visible(action_row - start, columns - 2), start):
                    self.draw_text(row, 1, line)
                if editor is not None:
                    cursor = self.draw_command(action_row, columns, editor, ready)
                elif log.browsing:
                    self.draw_text(action_row, 1, "End 到最新", self.accent)
                if self.editing:
                    hint = "Esc 导航  Enter 发送"
                elif editor is not None:
                    hint = "/ 输入  ←/→ 切页"
                else:
                    hint = "←/→ 切页  PgUp/PgDn 翻阅"
            if self.exit_selected:
                hint = "Enter 退出  Esc 返回"
            self.draw_text(rows - 2, 1, self.notice or hint, curses.A_DIM if not self.notice else 0)
            self.draw_footer(rows - 1)
        if bool(cursor) != self.cursor_visible:
            try:
                curses.curs_set(int(bool(cursor)))
            except curses.error:
                pass
            self.cursor_visible = bool(cursor)
        if cursor is not None:
            self.window.move(*cursor)
        self.window.refresh()

    def handle_mouse(self):
        try:
            _, column, row, _, buttons = curses.getmouse()
        except curses.error:
            return
        rows, columns = self.window.getmaxyx()
        if rows < MIN_ROWS or columns < MIN_COLUMNS or not (0 <= row < rows and 0 <= column < columns):
            return
        if buttons & (WHEEL_UP | WHEEL_DOWN) and self.page in self.logs:
            self.logs[self.page].scroll(WHEEL_LINES if buttons & WHEEL_UP else -WHEEL_LINES)
        elif buttons & CLICK_BUTTONS:
            for target_row, target_columns, action in self.click_targets:
                if row == target_row and column in target_columns:
                    self.exit_selected = False
                    return self.activate(action)

    def send_command(self):
        editor = self.editors[self.page]
        if not editor.line.strip():
            return
        if self.page == "shell" and editor.line.split(None, 1)[0] in {":put", ":get"}:
            if self.call("send_file", editor.line):
                self.logs["shell"].follow()
                editor.submitted()
            return
        if self.page == "shell" and self.shell_request is not None and not self.shell_request.done():
            self.notice = ""
            return
        method = "send_fdl" if self.page == "fdl" else "send_shell"
        result = self.call(method, editor.line)
        if result:
            if self.page == "shell":
                self.shell_request = result
            else:
                self.flash_ready = False
            self.logs[self.page].follow()
            editor.submitted()

    def activate(self, action):
        if action in PAGES:
            self.show_page(action)
        elif action in ("previous_tab", "next_tab"):
            self.step_page(-1 if action == "previous_tab" else 1)
        elif action == "edit":
            self.editing = True
        elif action == "send":
            self.send_command()
        elif action == "pet":
            self.cradle_selection = "pet"
            self.call("set_auto_pet", not self.session.auto_pet)
        elif action == "reboot" and self.cradle_ready:
            self.cradle_selection = "reboot"
            self.call("reboot")
        elif action in ("page_up", "page_down") and self.page in self.logs:
            lines = max(1, self.window.getmaxyx()[0] - 9)
            self.logs[self.page].scroll(lines if action == "page_up" else -lines)
        return action == "quit"

    def step_page(self, delta):
        self.show_page(PAGES[(PAGES.index(self.page) + delta) % len(PAGES)])

    def handle(self, key):
        if key == curses.KEY_MOUSE:
            return self.handle_mouse()
        if key == curses.KEY_F10:
            return True
        if key == "\x1b":
            if self.editing:
                self.editing = False
            else:
                self.exit_selected = not self.exit_selected
            self.notice = ""
            return
        if self.exit_selected:
            return key in ENTER
        if key in ("previous_tab", "next_tab", "page_up", "page_down"):
            return self.activate(key)
        if key == "\t" or key == curses.KEY_BTAB:
            self.step_page(1 if key == "\t" else -1)
        elif key in (curses.KEY_F1, curses.KEY_F2, curses.KEY_F3, curses.KEY_F4):
            self.show_page(PAGES[key - curses.KEY_F1])
        elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
            self.activate("page_up" if key == curses.KEY_PPAGE else "page_down")
        elif self.editing:
            if key in ENTER:
                self.send_command()
            else:
                self.editors[self.page].key(key)
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            self.step_page(-1 if key == curses.KEY_LEFT else 1)
        elif self.page == "cradle":
            if key in (curses.KEY_UP, curses.KEY_HOME):
                self.cradle_selection = "pet"
            elif key in (curses.KEY_DOWN, curses.KEY_END) and self.cradle_ready:
                self.cradle_selection = "reboot"
            elif key in ENTER:
                self.activate(self.cradle_selection)
            elif key in ("a", "A", "r", "R"):
                self.activate("pet" if key.lower() == "a" else "reboot")
        elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_HOME, curses.KEY_END, "\x0c"):
            log = self.logs[self.page]
            if key in (curses.KEY_END, "\x0c"):
                log.follow()
            else:
                delta = len(log.lines) + 1 if key == curses.KEY_HOME else (1 if key == curses.KEY_UP else -1)
                log.scroll(delta)
        elif self.page in self.editors:
            if key == "/" or key in ENTER:
                self.editing = True
            elif isinstance(key, str) and key.isprintable():
                self.editing = True
                self.editors[self.page].key(key)

    def run(self):
        self.call("start", self.mode)
        dirty = True
        while True:
            for kind, data in self.session.events():
                self.apply(kind, data)
                dirty = True
            if self.shell_request is not None and self.shell_request.done():
                self.shell_request = None
                dirty = True
            if dirty:
                try:
                    self.draw()
                except curses.error:
                    # A resize can invalidate coordinates during a draw.
                    pass
                dirty = False
            try:
                key = read_key(self.window)
            except curses.error:
                continue
            if self.handle(key):
                return
            dirty = True
