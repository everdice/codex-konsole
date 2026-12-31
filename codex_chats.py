"""Постоянный интерфейс Codex для Konsole, работающий через App Server."""

import base64
import curses
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from rich.cells import cell_len, chop_cells, set_cell_size, split_graphemes
from rich.console import Console
from rich.text import Text


class Server:
    """Чтение событий не блокирует ввод. Обработчики выполняются в потоке curses."""

    def __init__(self):
        self.events = queue.Queue()
        self.pending = {}
        self.number = 0
        env = os.environ.copy()
        profile = Path.home() / ".config/codex-konsole/github.gitconfig"
        if profile.is_file():
            # Только дочерний сервер этого интерфейса получает настройки GitHub.
            settings = [
                ("credential.https://github.com.helper", ""),
                ("credential.https://github.com.helper", str(Path.home() / ".local/bin/codex-github")),
                ("includeIf.hasconfig:remote.*.url:https://github.com/**.path", str(profile)),
            ]
            start = int(env.get("GIT_CONFIG_COUNT") or 0)
            for i, (key, value) in enumerate(settings, start):
                env[f"GIT_CONFIG_KEY_{i}"] = key
                env[f"GIT_CONFIG_VALUE_{i}"] = value
            env["GIT_CONFIG_COUNT"] = str(start + len(settings))
        self.process = subprocess.Popen(
            ["codex", "app-server", "--stdio"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, env=env,
        )
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            for line in self.process.stdout:
                self.events.put(json.loads(line))
        except (OSError, ValueError) as error:
            self.events.put({"error": {"message": str(error)}})
        finally:
            self.events.put(None)

    def send(self, **packet):
        self.process.stdin.write(json.dumps(packet, ensure_ascii=False).encode() + b"\n")
        self.process.stdin.flush()

    def call(self, method, params, done, failed):
        self.number += 1
        self.pending[self.number] = (done, failed)
        self.send(method=method, params=params, id=self.number)

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait()


def clean(value):
    return " ".join((value or "").split())


def group(when):
    age = (datetime.now().date() - when.date()).days
    if age <= 0:
        return "Сегодня"
    if age == 1:
        return "Вчера"
    if age < 7:
        return "Последние 7 дней"
    if age < 30:
        return "Последние 30 дней"
    return when.strftime("%m.%Y")


@dataclass
class Editor:
    text: str = ""
    pos: int = 0

    def insert(self, text):
        self.text = self.text[:self.pos] + text + self.text[self.pos:]
        self.pos += len(text)

    def key(self, key):
        if key == curses.KEY_LEFT:
            self.pos = max(0, self.pos - 1)
        elif key == curses.KEY_RIGHT:
            self.pos = min(len(self.text), self.pos + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            self.pos = 0
        elif key in (curses.KEY_END, "\x05"):
            self.pos = len(self.text)
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b") and self.pos:
            self.pos -= 1
            self.text = self.text[:self.pos] + self.text[self.pos + 1:]
        elif key == curses.KEY_DC:
            self.text = self.text[:self.pos] + self.text[self.pos + 1:]
        elif key == "\x15":
            self.text, self.pos = "", 0
        elif key == "\n":
            self.insert("\n")
        elif isinstance(key, str) and key.isprintable():
            self.insert(key)


@dataclass
class Chat:
    id: str = ""
    name: str = ""
    preview: str = ""
    cwd: str = field(default_factory=os.getcwd)
    updated: int = 0
    model: str = ""
    turns: dict = field(default_factory=dict)
    draft: Editor = field(default_factory=Editor)
    images: list = field(default_factory=list)
    attached: bool = False
    loading: bool = False
    sending: bool = False
    cursor: str | None = None
    active: str = ""
    scroll: int = 0
    error: str = ""
    unread: bool = False

    @property
    def title(self):
        return self.name or self.preview or ("Без названия" if self.id else "Новый чат")

    def update(self, info):
        self.name = clean(info.get("name"))
        self.preview = clean(info.get("preview")) or self.preview
        self.cwd = info["cwd"]
        self.updated = info["updatedAt"]
        self.model = info.get("model") or self.model

    def item(self, turn_id, item):
        turn = self.turns.setdefault(turn_id, {})
        turn[item["id"]] = item

    def finish(self, turn):
        if self.active == turn["id"]:
            self.active = ""
        if turn.get("error"):
            self.error = turn["error"]["message"]
        if turn["status"] == "interrupted":
            self.item(turn["id"], {"type": "notice", "id": "stopped", "text": "Остановлено"})


class Workspace:
    def __init__(self, server):
        self.server = server
        self.chats = {"": Chat()}
        self.chat = self.chats[""]
        self.search = Editor()
        self.focus_list = True
        self.selection = ""
        self.offset = 0
        self.sidebar = True
        self.details = False
        self.help = False
        self.requests = {}
        self.answer = Editor()
        self.answers = {}
        self.request_scroll = 0
        self.notice = ""
        self.confirm = None
        self.ready = False
        self.offline = False
        self.listing = False
        self.exit_args = None
        self.running = True
        client = {"name": "konsole_chats", "title": "Konsole Chats", "version": "2.0"}
        server.call("initialize", {"clientInfo": client}, self.initialized, self.disconnect)

    def initialized(self, result):
        self.server.send(method="initialized", params={})
        self.ready = True
        self.refresh()

    def disconnect(self, message):
        self.offline = True
        self.ready = False
        self.requests.clear()
        self.server.pending.clear()
        for chat in self.chats.values():
            chat.loading = chat.sending = False
            chat.active = ""
        self.notice = message + " · F4 обычный Codex"

    def refresh(self, cursor=None):
        if not self.ready or (self.listing and not cursor):
            return
        self.listing = True

        def loaded(page):
            for info in page["data"]:
                if info["id"] not in self.chats:
                    self.chats[info["id"]] = Chat(info["id"])
                chat = self.chats[info["id"]]
                chat.update(info)
            self.listing = False
            if page.get("nextCursor"):
                self.refresh(page["nextCursor"])

        def failed(message):
            self.listing = False
            self.notice = message

        self.server.call("thread/list", {
            "limit": 100, "sortKey": "updated_at", "cursor": cursor,
            "sourceKinds": ["cli", "vscode", "appServer"],
        }, loaded, failed)

    def matches(self):
        needle = self.search.text.casefold()
        ids = [c.id for c in sorted(self.chats.values(), key=lambda c: -c.updated)
               if c.id and needle in (c.title + " " + c.preview).casefold()]
        if not needle:
            ids.insert(0, "")
        if self.selection not in ids:
            self.selection = ids[0] if ids else None
        return ids

    def open(self, chat):
        self.chat = chat
        self.selection = chat.id
        self.focus_list = False
        chat.unread = False
        self.help = False
        if chat.id and not chat.turns and not chat.loading and self.ready:
            self.history(chat)

    def history(self, chat):
        chat.loading = True
        chat.error = ""

        def loaded(page):
            older = {}
            for turn in reversed(page["data"]):
                items = {item["id"]: item for item in turn["items"]}
                if turn["status"] == "interrupted":
                    items["stopped"] = {"type": "notice", "text": "Остановлено"}
                if turn.get("error"):
                    items["error"] = {"type": "notice", "text": turn["error"]["message"]}
                older[turn["id"]] = items
            chat.turns = older | chat.turns
            chat.cursor = page.get("nextCursor")
            chat.loading = False

        def failed(message):
            chat.loading = False
            chat.error = message

        self.server.call("thread/turns/list", {
            "threadId": chat.id, "limit": 15, "itemsView": "full",
            "sortDirection": "desc", "cursor": chat.cursor,
        }, loaded, failed)

    def submit(self):
        chat = self.chat
        text = chat.draft.text.strip()
        if chat.sending or chat.loading or not self.ready:
            return
        if text.startswith("/") and self.command(text):
            return
        if not (text or chat.images):
            return
        parts = list(chat.images)
        if text:
            parts.append({"type": "text", "text": text})
        chat.sending = True
        chat.error = ""
        chat.scroll = 0

        def failed(message):
            chat.sending = False
            chat.error = message

        def sent(result):
            chat.sending = False
            chat.draft = Editor()
            chat.images.clear()
            chat.updated = int(time.time())
            if not chat.preview:
                chat.preview = clean(text) or "Изображение"
            if "turn" in result and result["turn"]["status"] == "inProgress":
                chat.active = result["turn"]["id"]

        def start_turn():
            params = {"threadId": chat.id, "input": parts}
            if chat.active:
                params["expectedTurnId"] = chat.active
                self.server.call("turn/steer", params, sent, failed)
            else:
                self.server.call("turn/start", params, sent, failed)

        def attached(result):
            info = result["thread"]
            if not chat.id:
                chat.id = info["id"]
                self.chats[chat.id] = chat
                self.chats[""] = Chat()
                if self.chat is chat:
                    self.selection = chat.id
            chat.update(info)
            chat.model = result["model"]
            chat.attached = True
            start_turn()

        if chat.attached:
            start_turn()
        elif chat.id:
            self.server.call("thread/resume", {"threadId": chat.id, "excludeTurns": True},
                             attached, failed)
        else:
            self.server.call("thread/start", {"cwd": chat.cwd}, attached, failed)

    def stop(self):
        chat = self.chat
        if chat.active and self.ready:
            self.server.call("turn/interrupt", {"threadId": chat.id, "turnId": chat.active},
                             lambda _: None, lambda error: setattr(chat, "error", error))

    def command(self, text):
        name, _, arg = text.partition(" ")
        arg = arg.strip()
        chat = self.chat
        if name not in COMMANDS:
            if re.fullmatch(r"/[\w-]+", name):
                self.notice = "F1 команды · F4 открыть обычный Codex"
                return True
            return False
        if name == "/rename" and not chat.id:
            self.notice = "Сначала отправьте сообщение в новом чате"
            return True
        if name in COMMAND_ARGS and not arg:
            self.notice = f"{name} {COMMAND_ARGS[name]}"
            return True
        if name == "/rename":
            self.server.call("thread/name/set", {"threadId": chat.id, "name": arg},
                             lambda _: setattr(chat, "name", arg),
                             lambda error: setattr(chat, "error", error))
        elif name == "/image":
            path = Path(arg).expanduser()
            if not path.is_absolute():
                path = Path(chat.cwd) / path
            if not path.is_file():
                self.notice = "Файл не найден"
                return True
            chat.images.append({"type": "localImage", "path": str(path.absolute())})
        chat.draft = Editor()
        if name == "/new":
            self.new()
        elif name == "/resume":
            self.focus_list = True
        elif name == "/help":
            self.help = True
        elif name == "/stop":
            self.stop()
        elif name in ("/native", "/quit"):
            self.leave(name == "/native")
        return True

    def new(self):
        self.search = Editor()
        self.open(self.chats[""])

    def leave(self, native):
        if self.ready and any(c.active or c.sending for c in self.chats.values()):
            self.notice = "Есть активная задача · Остановите её или дождитесь ответа"
            return
        if any(c.images or c.draft.text for c in self.chats.values()) and self.confirm != native:
            self.confirm = native
            self.notice = "Черновики будут потеряны · Повторите " + ("F4" if native else "Ctrl+Q")
            return
        if native:
            cid = self.selection if self.focus_list else self.chat.id
            self.exit_args = ["resume", cid] if cid else []
        self.running = False

    def poll(self):
        changed = False
        for _ in range(150):
            try:
                packet = self.server.events.get_nowait()
            except queue.Empty:
                break
            changed = True
            if packet is None:
                self.disconnect("Связь с Codex прервана")
                break
            if "method" in packet:
                if "id" in packet:
                    self.request(packet)
                else:
                    self.event(packet["method"], packet.get("params") or {})
            elif packet.get("id") in self.server.pending:
                done, failed = self.server.pending.pop(packet["id"])
                if "error" in packet:
                    failed(packet["error"]["message"])
                else:
                    done(packet["result"])
            elif "error" in packet:
                self.notice = packet["error"]["message"]
        return changed

    def event(self, method, p):
        if method == "serverRequest/resolved":
            self.remove_request(p["requestId"])
            return
        chat = self.chats.get(p.get("threadId"))
        if not chat:
            return
        if method == "thread/name/updated":
            chat.name = clean(p.get("threadName"))
        elif method == "thread/closed":
            chat.attached = False
            chat.active = ""
        elif method == "turn/started":
            chat.active = p["turn"]["id"]
            chat.error = ""
        elif method == "turn/completed":
            chat.finish(p["turn"])
            chat.unread = chat is not self.chat
        elif method == "error":
            chat.error = p["error"]["message"]
        elif method in ("item/started", "item/completed"):
            chat.item(p["turnId"], p["item"])
        elif method in ("item/agentMessage/delta", "item/plan/delta"):
            kind = "plan" if method == "item/plan/delta" else "agentMessage"
            items = chat.turns.setdefault(p["turnId"], {})
            item = items.setdefault(p["itemId"], {"type": kind, "text": ""})
            item["text"] += p["delta"]

    def request(self, packet):
        method = packet["method"]
        if method == "item/tool/requestUserInput" and not packet["params"].get("questions"):
            self.server.send(id=packet["id"], result={"answers": {}})
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                        "item/permissions/requestApproval", "item/tool/requestUserInput",
                        "mcpServer/elicitation/request"):
            self.requests[packet["id"]] = packet
            self.help = False
            self.confirm = None
        else:
            self.server.send(id=packet["id"], error={"code": -32601, "message": "Unsupported request"})
            self.notice = f"Для {method} нужен обычный Codex · F4"

    def remove_request(self, number):
        if number == next(iter(self.requests), None):
            self.answer = Editor()
            self.answers = {}
            self.request_scroll = 0
        self.requests.pop(number, None)

    def respond(self, accept):
        packet = next(iter(self.requests.values()))
        p = packet["params"]
        if packet["method"] == "item/tool/requestUserInput":
            if accept:
                question = p["questions"][len(self.answers)]
                value = self.answer.text.strip()
                options = question.get("options") or []
                if not value:
                    return
                if value in [str(i + 1) for i in range(len(options))]:
                    value = options[int(value) - 1]["label"]
                self.answers[question["id"]] = {"answers": [value]}
                if len(self.answers) < len(p["questions"]):
                    self.answer = Editor()
                    self.request_scroll = 0
                    return
            result = {"answers": self.answers if accept else {}}
        elif packet["method"] == "mcpServer/elicitation/request":
            result = {"action": "accept" if accept else "decline"}
            if accept and p["mode"] != "url":
                try:
                    content = json.loads(self.answer.text or "{}")
                except ValueError:
                    content = None
                if not isinstance(content, dict):
                    self.notice = "Ответ должен быть объектом JSON · F8 отклонить"
                    return
                result["content"] = content
        elif packet["method"] == "item/permissions/requestApproval":
            result = {"permissions": p["permissions"] if accept else {}, "scope": "turn"}
        else:
            result = {"decision": "accept" if accept else "decline"}
        self.server.send(id=packet["id"], result=result)
        self.remove_request(packet["id"])


CONSOLE = Console()
ENTER = ("\r", curses.KEY_ENTER)
COMMANDS = {
    "/new": "Новый чат",
    "/resume": "Выбрать чат",
    "/rename": "Переименовать чат",
    "/image": "Прикрепить изображение",
    "/stop": "Остановить ответ",
    "/help": "Справка",
    "/native": "Открыть обычный Codex",
    "/quit": "Выйти",
}
COMMAND_ARGS = {"/rename": "название", "/image": "путь к файлу"}
HELP = """Управление

/         Команды в начале сообщения
↑↓        Выбрать команду
Tab       Вставить выбранную команду
Enter     Выполнить или перейти к аргументу
Esc       Закрыть подсказки

Tab       Перейти между чатами и вводом
Ctrl+F    Поиск по названию и первому сообщению
Ctrl+B    Скрыть или вернуть список
Ctrl+N    Новый чат
F2        Скопировать последний ответ
F3        Показать команды и изменения
F4        Перейти в обычный Codex с этим чатом
F5        Обновить список чатов

Enter     Отправить сообщение или уточнение
Ctrl+J    Новая строка
Ctrl+V    Вставить снимок из буфера обмена
Ctrl+U    Очистить поле
PgUp/Dn   Прокрутка истории
Esc       Вернуться или остановить ответ
Ctrl+Q    Выйти

Вставка текста в Konsole — Ctrl+Shift+V.
Выделите фрагмент мышью и отпустите кнопку, чтобы скопировать.
Щелчок по ссылке копирует адрес. [Копировать] копирует ответ или код.
Для выделения средствами Konsole зажмите Shift и нажмите Ctrl+Shift+C.\n\n""" + "\n".join(
    f"{name:<9} {description}" for name, description in COMMANDS.items()
)


def printable(text):
    return "".join(c if c.isprintable() or c == "\n" else " " for c in text.expandtabs(4))


@lru_cache(maxsize=384)
def wrap(text, width):
    return [line.plain for line in Text(printable(text)).wrap(CONSOLE, width)]


@dataclass
class ChatLine:
    text: str
    style: int = 0
    before: str = "\n"
    copy: str = ""
    links: tuple = ()


@lru_cache(maxsize=384)
def chat_lines(text, width, style):
    # Сохраняем реальные переводы строк и адреса до переноса по ширине окна.
    rows = []
    for source in printable(text).split("\n"):
        urls = []
        for match in re.finditer(r"https?://[^\s<>`\]]+", source):
            url = match.group().rstrip(".,;:!?»\"'")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1]
            urls.append((match.start(), match.start() + len(url), url))
        end = 0
        for i, part in enumerate(wrap(source, width)):
            start = source.find(part, end)
            if start < 0:
                start = end
            row = ChatLine(part, style, source[end:start] if i else "\n")
            end = start + len(part)
            row.links = tuple((max(0, a - start), min(b, end) - start, url)
                              for a, b, url in urls if a < end and b > start)
            rows.append(row)
    return rows


def copy_text(text):
    # В KDE передаём текст напрямую менеджеру буфера, без аргументов командной строки.
    try:
        from gi.repository import Gio, GLib
    except ImportError:
        pass
    else:
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            bus.call_sync("org.kde.klipper", "/klipper", "org.kde.klipper.klipper",
                          "setClipboardContents", GLib.Variant("(s)", (text,)), None,
                          Gio.DBusCallFlags.NONE, 1500, None)
            return True
        except GLib.Error:
            pass
    try:
        subprocess.run(["xclip", "-selection", "clipboard", "-in", "-target", "UTF8_STRING"],
                       input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=3)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def messages(chat, details):
    for items in chat.turns.values():
        actions = []
        for item in items.values():
            kind = item["type"]
            if kind in ("userMessage", "agentMessage", "plan", "notice"):
                if actions:
                    yield "action", f"Действий · {len(actions)}   {actions[-1]}"
                    actions.clear()
                if kind == "userMessage":
                    body = "\n".join(part.get("text") or part.get("name") or
                                     "▧ Изображение" for part in item["content"])
                    yield "user", body
                elif kind == "notice":
                    yield "notice", item["text"]
                elif kind == "plan":
                    yield "plan", item["text"]
                else:
                    body = item["text"]
                    for question in item.get("questions") or []:
                        body += "\n" + question["title"]
                        for i, option in enumerate(question.get("options") or [], 1):
                            body += f"\n{i}. {option}"
                    if body:
                        yield "progress" if item.get("phase") == "commentary" else "agent", body
                continue
            if kind == "commandExecution":
                action = "$ " + item["command"]
                if details and item.get("aggregatedOutput"):
                    action += "\n" + item["aggregatedOutput"]
            elif kind == "fileChange":
                action = "\n".join("Δ " + c["path"] + ("\n" + c["diff"] if details else "")
                                   for c in item["changes"])
            elif kind == "webSearch":
                action = "Поиск · " + item["query"]
            elif kind in ("mcpToolCall", "dynamicToolCall", "collabAgentToolCall"):
                action = "Инструмент · " + item["tool"]
            elif kind == "imageGeneration":
                action = item.get("savedPath") or "Генерация изображения"
            else:
                continue
            if details or item.get("status") == "failed":
                yield "notice" if item.get("status") == "failed" else "action", action
            else:
                actions.append(clean(action))
        if actions:
            yield "action", f"Действий · {len(actions)}   {actions[-1]}"
    if chat.error:
        yield "notice", chat.error


class Interface(Workspace):
    def __init__(self, screen, server):
        super().__init__(server)
        self.screen = screen
        curses.raw()
        curses.nonl()
        curses.curs_set(0)
        curses.set_escdelay(30)
        curses.mouseinterval(0)
        curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON1_RELEASED |
                         curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED | curses.REPORT_MOUSE_POSITION)
        curses.use_default_colors()
        palette = [(8, -1), (12, -1), (14, -1), (15, -1), (0, 12), (10, -1), (11, -1), (13, -1)]
        if curses.COLORS >= 256:
            palette = [(245, -1), (111, -1), (80, -1), (255, -1), (159, 24),
                       (114, -1), (215, -1), (183, -1)]
        for n, (fg, bg) in enumerate(palette, 1):
            curses.init_pair(n, fg, bg)
        (self.dim, self.blue, self.cyan, self.white, self.selected,
         self.green, self.amber, self.purple) = map(curses.color_pair, range(1, 9))
        self.clicks = {}
        self.visible = {}
        self.copy_targets = []
        self.drag = None
        self.last_answer = ""
        self.command_rows = {}
        self.command_index = 0
        self.command_input = None
        self.split = 0
        self.page = 5
        self.scroll_max = 0
        self.help_scroll = 0
        self.preview_started = 0
        self.fade = []
        if curses.COLORS >= 256:
            for n, shade in enumerate((242, 245, 248, 251, 254), 9):
                curses.init_pair(n, shade, -1)
                self.fade.append(curses.color_pair(n))
        self.screen.timeout(50)

    def put(self, y, x, text, width, style=0):
        width = min(width, self.w - x - 1)
        if width <= 0 or y < 0 or y >= self.h:
            return
        text = printable(text).replace("\n", " ")
        if cell_len(text) > width:
            text = set_cell_size(text, width - 1) + "…"
        self.screen.addstr(y, x, text, style)

    def frame(self, y, x, height, width, label, style):
        self.put(y, x, "╭" + "─" * (width - 2) + "╮", width, style)
        for row in range(y + 1, y + height - 1):
            self.put(row, x, "│", 1, style)
            self.put(row, x + width - 1, "│", 1, style)
        self.put(y + height - 1, x, "╰" + "─" * (width - 2) + "╯", width, style)
        self.put(y, x + 3, f" {label} ", width - 6, style | curses.A_BOLD)

    def draw_list(self, width):
        ids = self.matches()
        color = self.blue if self.focus_list else self.dim
        self.frame(0, 1, 3, width, "Поиск", color)
        query = self.search.text
        if self.focus_list:
            query = query[:self.search.pos] + "▏" + query[self.search.pos:]
        self.put(1, 3, query[-(width - 4):] if self.search.text else "Ctrl+F  Найти чат…",
                 width - 4, self.white if self.search.text else self.dim)
        self.frame(3, 1, self.h - 5, width, f"Чаты · {len(ids) - int(not self.search.text)}", color)
        lines = []
        previous = None
        focus = 0
        for cid in ids:
            chat = self.chats[cid]
            if cid:
                label = group(datetime.fromtimestamp(chat.updated))
                if label != previous:
                    lines.append((None, label))
                    previous = label
            if cid == self.selection:
                focus = len(lines)
            icon = "＋" if not cid else "●" if chat.active else "◆" if chat.unread else (
                "›" if chat is self.chat else " ")
            lines.append((cid, icon + " " + chat.title))
        if not ids:
            lines.append((None, "Ничего не найдено"))
        visible = self.h - 7
        self.offset = max(0, min(self.offset, focus, len(lines) - visible))
        self.offset = max(self.offset, focus - visible + 1)
        for y, (cid, line) in enumerate(lines[self.offset:self.offset + visible], 4):
            if cid is None:
                self.put(y, 3, line, width - 4, self.dim | curses.A_BOLD)
                continue
            self.clicks[y] = cid
            chat = self.chats[cid]
            style = self.cyan if not cid or chat.active or chat.unread else self.white
            if self.selection == cid and self.focus_list:
                style = self.selected | curses.A_BOLD
                self.put(y, 2, " " * (width - 2), width - 2, style)
            elif chat is self.chat:
                style = self.blue | curses.A_BOLD
            self.put(y, 3, line, width - 4, style)

    def preview(self):
        if self.focus_list and self.selection != self.chat.id:
            return self.chats.get(self.selection)
        return None

    def draw_preview(self, chat, x, width):
        inner = width - 6
        self.frame(0, x, self.h - 2, width, "Codex", self.dim)
        stamp = datetime.fromtimestamp(chat.updated).strftime("%d.%m.%Y  ·  %H:%M") if chat.id else "Текущая папка"
        self.put(2, x + 3, stamp, inner, self.cyan)
        step = int((time.monotonic() - self.preview_started) / 0.035)
        style = self.fade[step] if step < len(self.fade) else self.white
        self.put(4, x + 3, chat.title, inner, style | curses.A_BOLD)
        body = chat.preview or "Нажмите Enter, чтобы начать диалог."
        for y, line in enumerate(wrap(body, inner)[:self.h - 12], 6):
            self.put(y, x + 3, line, inner, style)
        self.put(self.h - 6, x + 3, chat.cwd, inner, self.dim)
        self.put(self.h - 5, x + 3, "Enter  Открыть   ·   Tab  Вернуться", inner, self.blue)

    def transcript(self, width):
        chat = self.chat
        colors = {"agent": ("Codex", self.cyan), "user": ("Вы", self.blue),
                  "progress": ("Ход работы", self.dim), "plan": ("План", self.purple),
                  "notice": ("Внимание", self.amber)}
        lines = []
        if chat.loading or chat.cursor:
            lines.append(ChatLine("Загрузка истории…" if chat.loading else "↑ PgUp · Более ранние сообщения", self.dim))
        for kind, body in messages(chat, self.details):
            if kind == "action":
                if self.details:
                    lines.extend(chat_lines(body, width, self.dim))
                else:
                    text = printable(body).replace("\n", " ")
                    if cell_len(text) > width:
                        text = set_cell_size(text, width - 1) + "…"
                    lines.append(ChatLine(text, self.dim))
                continue
            title, style = colors[kind]
            if lines:
                lines.append(ChatLine(""))
            lines.append(ChatLine(title, style | curses.A_BOLD, copy=body))
            if kind != "agent":
                lines.extend(chat_lines(body, width, style if kind in ("notice", "progress") else 0))
                continue
            self.last_answer = body
            fence = ""
            code = []
            for line in body.split("\n"):
                if fence:
                    if line.strip() == fence:
                        header.copy = "\n".join(code)
                        lines.append(ChatLine("─", self.dim))
                        fence = ""
                    else:
                        code.append(line)
                        lines.extend(chat_lines(line, width, self.green))
                elif line.startswith(("```", "~~~")):
                    fence = line[:3]
                    code = []
                    header = ChatLine("─ " + line[3:], self.dim)
                    lines.append(header)
                elif line.startswith("#"):
                    lines.extend(chat_lines(line.lstrip("# "), width, self.white | curses.A_BOLD))
                else:
                    lines.extend(chat_lines(line, width, 0))
        if not lines:
            lines = [ChatLine("Чем займёмся?", self.white | curses.A_BOLD),
                     ChatLine(""), ChatLine("Введите сообщение или выберите чат слева.", self.dim),
                     ChatLine("Ctrl+V  Добавить изображение", self.dim),
                     ChatLine("F1      Все команды", self.dim)]
        return lines

    def suggestions(self):
        draft = self.chat.draft
        if self.focus_list or self.chat.sending or self.requests or self.help:
            return []
        current = (self.chat.id, draft.text, draft.pos)
        if current != self.command_input:
            self.command_input = current
            self.command_index = 0
        prefix = draft.text.lstrip()
        if self.command_index is None or draft.pos != len(draft.text) or not prefix.startswith("/"):
            return []
        return [name for name in COMMANDS if name.startswith(prefix)]

    def select_command(self, name, execute=False):
        text = name + (" " if name in COMMAND_ARGS else "")
        self.chat.draft = Editor(text, len(text))
        self.command_input = (self.chat.id, text, len(text))
        self.command_index = None
        if name in COMMAND_ARGS:
            self.notice = f"{name} {COMMAND_ARGS[name]}"
        elif execute:
            self.submit()

    def draw_commands(self, options, top, x, width):
        # Оставляем заголовок чата и прокручиваем список в низком окне.
        count = min(len(options), top - 6)
        first = max(0, self.command_index - count + 1)
        y = top - count - 2
        label = f"─ Команды · {self.command_index + 1}/{len(options)} "
        self.put(y, x, label.ljust(width, "─"), width, self.blue)
        for i, name in enumerate(options[first:first + count], first):
            y += 1
            self.command_rows[y] = name
            chosen = i == self.command_index
            if chosen:
                self.put(y, x, " " * width, width, self.selected)
            self.put(y, x, ("› " if chosen else "  ") + name, 10,
                     (self.selected if chosen else self.cyan) | curses.A_BOLD)
            self.put(y, x + 11, COMMANDS[name], width - 11, self.selected if chosen else self.white)

    def draw_chat(self, x, width):
        chat = self.chat
        inner = width - 6
        draft = chat.draft
        text = draft.text
        if not self.focus_list:
            text = text[:draft.pos] + "▏" + text[draft.pos:]
        rows = [part for line in text.split("\n") for part in (chop_cells(line, inner) or [""])]
        cursor = next((i for i, row in enumerate(rows) if "▏" in row), len(rows) - 1)
        count = min(len(rows), min(5, self.h - 11))
        start = max(0, cursor + 1 - count)
        top = self.h - count - 4
        color = self.dim if self.focus_list else self.blue
        self.frame(0, x, top, width, chat.title, color)
        path = chat.cwd
        if path == str(Path.home()) or path.startswith(str(Path.home()) + "/"):
            path = "~" + path[len(str(Path.home())):]
        self.put(1, x + 3, "  ·  ".join(filter(None, (path, chat.model))), inner, self.dim)
        lines = self.transcript(inner)
        self.page = top - 4
        options = self.suggestions()
        if options:
            self.draw_commands(options, top, x + 3, inner)
            self.page -= len(self.command_rows) + 1
        self.scroll_max = max(0, len(lines) - self.page)
        chat.scroll = min(self.scroll_max, chat.scroll)
        first = self.scroll_max - chat.scroll
        self.text_x = x + 3
        self.text_width = inner
        self.visible = dict(enumerate(lines[first:first + self.page], 3))
        self.draw_rows()
        if chat.scroll:
            self.put(top - 1, x + 3, f" ↓ {chat.scroll} · End ", width - 6, self.cyan)
        label = "Сообщение"
        if chat.sending:
            label = "Отправляю…"
        elif chat.active:
            spinner = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(time.monotonic() * 10) % 10]
            label = f"{spinner} Работаю · " + ("Ctrl+C стоп" if options else "Esc стоп")
        if chat.images:
            label += f"  ▧ {len(chat.images)}"
        self.frame(top, x, count + 2, width, label, color)
        if not draft.text:
            rows = ["Напишите сообщение…" if self.focus_list else "▏ Напишите сообщение…"]
        for y, row in enumerate(rows[start:start + count], top + 1):
            self.put(y, x + 3, row, inner, self.white if draft.text else self.dim)

    def draw_rows(self):
        self.copy_targets.clear()
        for y, row in self.visible.items():
            width = self.text_width
            if row.copy:
                button = "[Копировать]"
                bx = self.text_x + width - len(button)
                self.put(y, bx, button, len(button), self.cyan)
                self.copy_targets.append((y, bx, bx + len(button), row.copy))
                width -= len(button) + 1
            self.put(y, self.text_x, row.text, width, row.style)
            for a, b, url in row.links:
                lx = self.text_x + cell_len(row.text[:a])
                size = cell_len(row.text[a:b])
                self.put(y, lx, row.text[a:b], size, self.blue | curses.A_UNDERLINE)
                self.copy_targets.append((y, lx, lx + size, url))

    def dialog(self):
        title, body, footer = "Справка", HELP, "Esc закрыть · ↑↓ прокрутка"
        response = None
        if self.requests:
            packet = next(iter(self.requests.values()))
            p = packet["params"]
            chat = self.chats.get(p["threadId"], self.chat)
            title = "Запрос · " + chat.title
            if packet["method"] == "mcpServer/elicitation/request":
                title = "MCP · " + p["serverName"] + " · " + chat.title
                body = p["message"] + "\n\n"
                if p["mode"] == "url":
                    body += p["url"]
                    footer = "F7 подтвердить выполнение · F8 отклонить"
                else:
                    body += json.dumps(p["requestedSchema"], ensure_ascii=False, indent=2)
                    response = self.answer.text
                    footer = self.notice or "Ответ в JSON · F7 отправить · F8 отклонить"
            elif packet["method"] == "item/tool/requestUserInput":
                question = p["questions"][len(self.answers)]
                body = question["question"]
                for i, opt in enumerate(question.get("options") or [], 1):
                    body += f"\n\n{i}. {opt['label']}\n{opt['description']}"
                footer = "F7 ответить · F8 пропустить · Введите текст или номер"
                response = "•" * len(self.answer.text) if question.get("isSecret") else self.answer.text
            else:
                footer = "F7 разрешить · F8 отклонить · ↑↓ прокрутка"
                body = (p.get("reason") or "") + "\n"
                if packet["method"] == "item/permissions/requestApproval":
                    body += "\nРазрешение до конца текущего задания\n"
                for key in ("cwd", "command", "grantRoot", "networkApprovalContext", "permissions"):
                    if p.get(key):
                        body += "\n" + key + "\n" + json.dumps(p[key], ensure_ascii=False, indent=2)
                if packet["method"] == "item/fileChange/requestApproval":
                    item = chat.turns.get(p["turnId"], {}).get(p["itemId"], {})
                    body += "\nИзменение файлов\n"
                    for change in item.get("changes", []):
                        body += change["path"] + "\n" + change["diff"] + "\n"
        self.frame(0, 1, self.h - 2, self.w - 2, title, self.amber if self.requests else self.blue)
        lines = wrap(body, self.w - 8)
        self.page = self.h - (7 if response is not None else 5)
        offset = self.request_scroll if self.requests else self.help_scroll
        self.scroll_max = max(0, len(lines) - self.page)
        offset = max(0, min(offset, self.scroll_max))
        for y, line in enumerate(lines[offset:offset + self.page], 1):
            self.put(y, 4, line, self.w - 8)
        if response is not None:
            self.put(self.h - 5, 4, "› " + response[-(self.w - 12):] + "▏", self.w - 8, self.cyan)
        if self.scroll_max:
            self.put(self.h - 3, 4, f" {offset + 1}–{offset + self.page} / {len(lines)} ", self.w - 8, self.dim)
        self.put(self.h - 2, 2, footer, self.w - 4, self.amber if self.requests else self.dim)

    def draw(self):
        # Во время выделения сервер продолжает отвечать, но текст под мышью не сдвигается.
        if self.drag and not self.requests and self.screen.getmaxyx() == (self.h, self.w):
            self.draw_rows()
            self.selection_text(highlight=True)
            self.screen.refresh()
            return
        self.drag = None
        self.h, self.w = self.screen.getmaxyx()
        self.screen.erase()
        self.clicks.clear()
        self.visible.clear()
        self.copy_targets.clear()
        self.last_answer = ""
        self.command_rows.clear()
        if self.h < 14 or self.w < 36:
            self.put(0, 0, "Увеличьте окно до 36 × 14", self.w - 1, self.dim)
        elif self.requests or self.help:
            self.dialog()
        else:
            self.split = min(42, self.w // 3) if self.w >= 78 and self.sidebar else 0
            if self.split or self.focus_list:
                self.draw_list(self.split or self.w - 2)
            if self.split or not self.focus_list:
                x = self.split + 2 if self.split else 1
                preview = self.preview()
                if preview:
                    self.draw_preview(preview, x, self.w - x - 1)
                else:
                    self.draw_chat(x, self.w - x - 1)
            hint = "↑↓ Выбор  Enter Открыть  Tab Ввод  Ctrl+N Новый  F1 Помощь"
            if not self.focus_list:
                hint = "F2 Копировать ответ  Enter Отправить  Tab Чаты  Ctrl+N Новый  F1 Помощь"
            if self.command_rows:
                hint = "↑↓ Выбор  Tab Вставить  Enter Выбрать  Esc Закрыть"
            if not self.ready and not self.offline:
                hint = "Подключение к Codex…"
            elif self.listing:
                hint = "Загрузка чатов…"
            self.put(self.h - 2, 2, self.notice or hint, self.w - 4, self.amber if self.notice else self.dim)
        self.screen.refresh()

    def scroll(self, delta):
        if self.requests:
            self.request_scroll = max(0, min(self.scroll_max, self.request_scroll - delta))
        elif self.help:
            self.help_scroll = max(0, min(self.scroll_max, self.help_scroll - delta))
        elif not self.preview():
            chat = self.chat
            chat.scroll = max(0, min(self.scroll_max, chat.scroll + delta))
            if delta > 0 and chat.scroll == self.scroll_max and chat.cursor and not chat.loading and self.ready:
                self.history(chat)

    def move(self, delta):
        ids = self.matches()
        if ids:
            self.selection = ids[max(0, min(len(ids) - 1, ids.index(self.selection) + delta))]
            self.preview_started = time.monotonic()

    def copy(self, text):
        text = "".join(c for c in text if c in "\t\n" or ord(c) >= 32 and not 127 <= ord(c) < 160)
        if not text:
            self.notice = "Откройте чат с ответом для копирования"
        elif copy_text(text):
            self.notice = "Скопировано в буфер обмена"
        else:
            self.notice = "Буфер недоступен · Shift + выделение мышью, затем Ctrl+Shift+C"

    def selection_text(self, highlight=False):
        (y1, x1), (y2, x2) = sorted(self.drag)
        parts = []
        for y, row in self.visible.items():
            if not y1 <= y <= y2:
                continue
            if y != y1:
                parts.append(row.before)
            # Координаты мыши измеряются в ячейках, а один символ может занимать две.
            x = self.text_x
            for start, end, size in split_graphemes(row.text)[0]:
                if (y != y1 or x + size > x1) and (y != y2 or x <= x2):
                    part = row.text[start:end]
                    parts.append(part)
                    if highlight and size:
                        self.put(y, x, part, size, self.selected)
                x += size
        return "".join(parts)

    def mouse(self):
        _, x, y, _, button = curses.getmouse()
        on_list = not (self.requests or self.help) and (
            x <= self.split if self.split else self.focus_list)
        click = bool(button & curses.BUTTON1_RELEASED)
        if self.drag:
            start, _ = self.drag
            self.drag = (start, (y, x))
            if not click:
                return
            text = self.selection_text() if start != (y, x) else ""
            self.drag = None
            if text:
                self.copy(text)
                return
        if button & curses.BUTTON1_PRESSED:
            if y in self.visible and x >= self.text_x:
                self.drag = ((y, x), (y, x))
            return
        if click:
            for row, left, right, value in self.copy_targets:
                if row == y and left <= x < right:
                    self.copy(value)
                    return
        if not on_list and y in self.command_rows:
            if click:
                self.select_command(self.command_rows[y])
            elif button & (curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED):
                delta = -1 if button & curses.BUTTON4_PRESSED else 1
                self.command_index = (self.command_index + delta) % len(self.suggestions())
            return
        if button & (curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED):
            delta = 1 if button & curses.BUTTON4_PRESSED else -1
            if on_list:
                self.focus_list = True
                self.move(-delta)
            else:
                self.scroll(delta * 3)
        elif click and not (self.requests or self.help):
            if on_list and y in self.clicks:
                self.open(self.chats[self.clicks[y]])
            elif not on_list and self.preview():
                self.open(self.preview())
            else:
                self.focus_list = on_list

    def clipboard(self):
        try:
            image = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o", "-t", "image/png"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            image = b""
        if image.startswith(b"\x89PNG\r\n\x1a\n"):
            url = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
            self.chat.images.append({"type": "image", "url": url})
            self.notice = "Снимок добавлен · Backspace в пустом поле удаляет вложение"
        else:
            self.notice = "Нет PNG в буфере · /image путь к файлу · Ctrl+Shift+V для текста"

    def paste(self):
        # Konsole оборачивает вставку в ESC [ 200 ~ … ESC [ 201 ~.
        # Переносы из буфера всегда остаются частью текста.
        self.screen.keypad(False)
        self.screen.timeout(100)
        try:
            for expected in "[200~":
                char = self.screen.get_wch()
                if char != expected:
                    curses.unget_wch(char)
                    return False
            self.screen.timeout(1500)
            chars = []
            while True:
                char = self.screen.get_wch()
                if isinstance(char, str):
                    chars.append(char)
                if char == "~" and "".join(chars[-6:]) == "\x1b[201~":
                    break
            value = printable("".join(chars[:-6]).replace("\r\n", "\n").replace("\r", "\n"))
            if self.requests:
                if self.accepts_text():
                    self.answer.insert(value)
            elif not self.help:
                if self.focus_list:
                    self.search.insert(clean(value))
                elif not self.chat.sending:
                    self.chat.draft.insert(value)
            return True
        except curses.error:
            if expected == "~":
                self.notice = "Вставка прервана"
                return True
            return False
        finally:
            self.screen.keypad(True)
            self.screen.timeout(50)

    def accepts_text(self):
        packet = next(iter(self.requests.values()))
        return packet["method"] == "item/tool/requestUserInput" or (
            packet["method"] == "mcpServer/elicitation/request" and packet["params"]["mode"] != "url")

    def key(self, key):
        if key != curses.KEY_MOUSE:
            self.drag = None
        if key not in ("\x11", "\x04", "\x03", curses.KEY_F4):
            self.confirm = None
        if not self.offline:
            self.notice = ""
        if key == "\x1b" and self.paste():
            return
        if key == curses.KEY_RESIZE:
            return
        if self.h < 14 or self.w < 36:
            if not self.requests and key in ("\x11", "\x04", "\x03"):
                self.leave(False)
            return
        if key == curses.KEY_MOUSE:
            self.mouse()
            return
        if key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
            self.scroll(self.page if key == curses.KEY_PPAGE else -self.page)
            return
        if self.requests or self.help:
            if key in (curses.KEY_UP, curses.KEY_DOWN):
                self.scroll(1 if key == curses.KEY_UP else -1)
            elif self.requests:
                if key in (curses.KEY_F7, curses.KEY_F8):
                    self.respond(key == curses.KEY_F7)
                elif self.accepts_text():
                    self.answer.key(key)
            elif key in ("\x1b", curses.KEY_F1, "\x03", "\x11"):
                self.help = False
            return
        options = self.suggestions()
        if options and key in (curses.KEY_UP, curses.KEY_DOWN):
            delta = -1 if key == curses.KEY_UP else 1
            self.command_index = (self.command_index + delta) % len(options)
        elif options and (key in ENTER or key == "\t"):
            self.select_command(options[self.command_index], execute=key in ENTER)
        elif options and key == "\x1b":
            self.command_index = None
        elif key in ("\x11", "\x04", curses.KEY_F4):
            self.leave(key == curses.KEY_F4)
        elif key == "\x03":
            if self.chat.active:
                self.stop()
            else:
                self.leave(False)
        elif key == curses.KEY_F1:
            self.help_scroll = 0
            self.help = True
        elif key == curses.KEY_F2:
            self.copy(self.last_answer)
        elif key == curses.KEY_F3:
            self.details = not self.details
        elif key == curses.KEY_F5:
            self.refresh()
        elif key == "\x0e":
            self.new()
        elif key == "\x02":
            self.sidebar = not self.sidebar
            self.focus_list = False
        elif key == "\x06":
            self.focus_list = self.sidebar = True
        elif key == "\t":
            self.focus_list = not self.focus_list
            self.selection = self.chat.id
        elif self.focus_list:
            if key in ENTER and self.selection is not None:
                self.open(self.chats[self.selection])
            elif key == "\x1b":
                if self.search.text:
                    self.search = Editor()
                    self.selection = self.chat.id
                else:
                    self.focus_list = False
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                self.move(-1 if key == curses.KEY_UP else 1)
            elif key != "\n":
                self.search.key(key)
        elif key == "\x1b":
            if self.chat.active:
                self.stop()
            else:
                self.focus_list = True
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            self.scroll(1 if key == curses.KEY_UP else -1)
        elif key == curses.KEY_END and self.chat.scroll:
            self.chat.scroll = 0
        elif key in ENTER:
            self.submit()
        elif not self.chat.sending:
            if key == "\x16":
                self.clipboard()
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b") and not self.chat.draft.text and self.chat.images:
                self.chat.images.pop()
            else:
                self.chat.draft.key(key)

    def run(self):
        dirty = True
        last = 0
        while self.running:
            try:
                dirty = self.poll() or dirty
            except OSError as error:
                self.disconnect(str(error))
            now = time.monotonic()
            if dirty or (self.chat.active and now - last >= 0.1) or now - self.preview_started < 0.23:
                self.draw()
                dirty = False
                last = now
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            try:
                self.key(key)
            except OSError as error:
                self.disconnect(str(error))
            dirty = True
        return self.exit_args


def main(screen):
    if not curses.has_colors() or curses.COLORS < 16:
        return ["resume"]
    server = Server()
    try:
        ui = Interface(screen, server)
        sys.stdout.write("\x1b[?2004h\x1b[?1002h")
        sys.stdout.flush()
        return ui.run()
    finally:
        sys.stdout.write("\x1b[?1002l\x1b[?2004l")
        sys.stdout.flush()
        curses.nl()
        curses.noraw()
        server.close()


if __name__ == "__main__":
    try:
        args = curses.wrapper(main)
    except KeyboardInterrupt:
        args = None
    if args is not None:
        os.execvp("codex", ["codex", *args])
