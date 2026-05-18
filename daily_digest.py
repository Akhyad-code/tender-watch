#!/usr/bin/env python3
"""
daily_digest.py — ежедневный мониторинг тендеров goszakup.gov.kz
с отправкой сводки в Telegram.
"""

import os
import re
import sys
import time
import json
import urllib.request
import urllib.error
import urllib.parse
import subprocess
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from html.parser import HTMLParser

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

TZ = ZoneInfo("Asia/Almaty")
BASE_URL = "https://goszakup.gov.kz"
ANNOUNCE_URL = BASE_URL + "/ru/search/announce"
MAX_PAGES = 30
PAGE_SIZE = 100
PAUSE_BETWEEN_PAGES = 0.5      # сек
PAUSE_BETWEEN_MESSAGES = 0.3   # сек
RETRY_GOSZAKUP_DELAY = 5       # сек
RETRY_TELEGRAM_DELAY = 2       # сек
MAX_MSG_LEN = 4000

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# ---------------------------------------------------------------------------
# Ключевые слова (из search-config.md)
# ---------------------------------------------------------------------------

CONSTRUCTION_KEYWORDS = [
    "строительство", "реконструкция", "ремонт", "отделка", "отделочные",
    "капитальный ремонт", "текущий ремонт", "монтаж", "демонтаж",
    "смр", "благоустройство", "кровля", "фасад", "потолок", "перегородки",
    "гипсокартон", "штукатурка", "шпаклевка", "покраска", "окрасочные",
    "напольные покрытия", "ламинат", "линолеум", "плитка", "керамогранит",
    "двери", "окна", "остекление", "инженерные сети", "отопление",
    "вентиляция", "кондиционирование", "водоснабжение", "канализация",
    "электромонтаж", "электроосвещение", "слаботочные", "реечный",
    "подвесной потолок", "армстронг", "грильято", "подрядные работы",
]

OFFICE_KEYWORDS = [
    "мфу", "многофункциональное устройство", "принтер", "сканер",
    "копир", "копировальный", "ксерокс", "плоттер", "шредер",
    "картридж", "тонер", "оргтехника",
]

DIGITAL_KEYWORDS = [
    "ноутбук", "лэптоп", "компьютер", "моноблок", "рабочая станция",
    "сервер", "серверное оборудование", "схд", "система хранения",
    "монитор", "дисплей", "планшет", "смартфон", "телефон",
    "проектор", "интерактивная доска", "видеостена",
    "ибп", "источник бесперебойного питания", "источники питания",
    "сетевое оборудование", "коммутатор", "маршрутизатор", "точка доступа",
    "видеоконференцсвязь", "вкс", "ip-камера", "видеонаблюдение",
    "веб-камера", "гарнитура", "периферия",
]

CONSUMABLE_ONLY_KEYWORDS = {"картридж", "тонер", "бумага"}

# ---------------------------------------------------------------------------
# HTML-парсер таблицы объявлений
# ---------------------------------------------------------------------------

class AnnounceTableParser(HTMLParser):
    """Парсит HTML-страницу goszakup и извлекает строки таблицы объявлений."""

    # HTML void elements — не имеют закрывающего тега
    VOID_TAGS = frozenset([
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    ])

    def __init__(self):
        super().__init__()
        self.rows: list[dict] = []
        self._tbody_opens = 0   # how many top-level <tbody> have been entered
        self._tbody_depth = 0   # current <tbody> nesting depth
        self._in_tbody = False
        self._in_tr = False
        self._in_td = False
        self._td_nest = 0
        self._td_index = 0
        self._current_row: dict = {}
        self._td_buf = ""
        self._href = ""
        self._link_text = ""
        self._in_announce_a = False

    # -- helpers -------------------------------------------------------------

    def _flush_td(self):
        text = re.sub(r"\s+", " ", self._td_buf).strip()
        self._process_td(self._td_index, text, self._href, self._link_text)
        self._td_buf = ""
        self._href = ""
        self._link_text = ""
        self._in_announce_a = False
        self._td_index += 1

    def _process_td(self, idx: int, text: str, href: str, link_text: str):
        row = self._current_row
        if idx == 0:
            # Column 0: <strong>numberAnno</strong> … <small>Лотов: N</small>
            m_num = re.search(r"([\w\d][\w\d\-]*)", text)
            row["numberAnno"] = m_num.group(1).strip() if m_num else ""
            m_lots = re.search(r"Лотов\s*:?\s*(\d+)", text)
            row["countLots"] = int(m_lots.group(1)) if m_lots else 0
        elif idx == 1:
            # Column 1: <a href="/ru/announce/index/{id}">nameRu</a>
            #            <small>Организатор: customerNameRu</small>
            if href:
                m = re.search(r"/ru/announce/index/(\d+)", href)
                if m:
                    row["id"] = m.group(1)
                    row["announceUrl"] = BASE_URL + href
            row["nameRu"] = link_text.strip() if link_text else ""
            m_cust = re.search(r"Организатор\s*:\s*(.+)", text)
            row["customerNameRu"] = m_cust.group(1).strip() if m_cust else ""
        elif idx == 2:
            row["tradeMethod"] = text
        elif idx == 3:
            row["startDate"] = text
        elif idx == 4:
            row["endDate"] = text
        elif idx == 5:
            row["totalSum"] = re.sub(r"[\s,\xa0\u00a0\u202f]", "", text)
        elif idx == 6:
            row["status"] = text
    # -- SAX callbacks -------------------------------------------------------

    def handle_starttag(self, tag: str, attrs):
        attrs_dict = dict(attrs)

        if tag == "tbody":
            self._tbody_depth += 1
            if self._tbody_depth == 1:  # top-level tbody
                self._tbody_opens += 1
                if self._tbody_opens == 2:
                    self._in_tbody = True
            return

        if not self._in_tbody:
            return

        if tag == "tr" and self._tbody_depth == 1 and self._tbody_opens == 2:
            self._in_tr = True
            self._current_row = {}
            self._td_index = 0
            return

        if not self._in_tr:
            return

        if tag in ("td", "th"):
            if self._in_td:
                # Вложенный <td> — считаем для правильного закрытия
                self._td_nest += 1
            else:
                self._in_td = True
                self._td_nest = 0
                self._td_buf = ""
                self._href = ""
                self._link_text = ""
                self._in_announce_a = False
            return

        if not self._in_td:
            return

        if tag == "br":
            self._td_buf += " "
            return

        if tag == "a":
            href = attrs_dict.get("href", "")
            if "/ru/announce/index/" in href and not self._href:
                self._href = href
                self._in_announce_a = True

    def handle_endtag(self, tag: str):
        if tag == "tbody":
            if self._tbody_depth == 1 and self._tbody_opens == 2:
                self._in_tbody = False
                self._in_tr = False
                self._in_td = False
            self._tbody_depth = max(0, self._tbody_depth - 1)
            return

        if not self._in_tbody:
            return

        if tag == "tr":
            if self._in_tr:
                self._in_tr = False
                if self._current_row.get("id"):
                    self.rows.append(self._current_row)
            return

        if tag in ("td", "th") and self._in_td:
            if self._td_nest > 0:
                self._td_nest -= 1
            else:
                self._in_td = False
                self._flush_td()
            return

        if tag == "a" and self._in_announce_a:
            self._in_announce_a = False

    def handle_data(self, data: str):
        if self._in_td:
            self._td_buf += data
            if self._in_announce_a:
                self._link_text += data

    def handle_entityref(self, name: str):
        mapping = {"nbsp": " ", "amp": "&", "lt": "<", "gt": ">", "quot": '"'}
        ch = mapping.get(name, "")
        if self._in_td and ch:
            self._td_buf += ch
            if self._in_announce_a:
                self._link_text += ch

    def handle_charref(self, name: str):
        if self._in_td:
            try:
                ch = chr(int(name[1:], 16) if name.startswith("x") else int(name))
                self._td_buf += ch
                if self._in_announce_a:
                    self._link_text += ch
            except ValueError:
                pass


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def fetch_page(url: str, attempt: int = 1) -> str:
    """Загружает страницу; при 5xx/таймауте — одна повторная попытка."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            # Try to detect encoding
            content_type = resp.headers.get("Content-Type", "")
            m = re.search(r"charset=([\w-]+)", content_type)
            encoding = m.group(1) if m else "utf-8"
            try:
                return raw.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                return raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code >= 500 and attempt == 1:
            print(f"  HTTP {e.code} на {url}, повтор через {RETRY_GOSZAKUP_DELAY}s…")
            time.sleep(RETRY_GOSZAKUP_DELAY)
            return fetch_page(url, attempt=2)
        raise
    except (urllib.error.URLError, TimeoutError) as e:
        if attempt == 1:
            print(f"  Ошибка сети {e} на {url}, повтор через {RETRY_GOSZAKUP_DELAY}s…")
            time.sleep(RETRY_GOSZAKUP_DELAY)
            return fetch_page(url, attempt=2)
        raise


def parse_date(s: str) -> datetime | None:
    """Разбирает дату из таблицы (YYYY-MM-DD HH:MM:SS или схожие форматы)."""
    s = s.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M",
                "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_sum(s: str) -> str:
    """Форматирует сумму с разделителями тысяч."""
    try:
        # Убираем всё нецифровое, кроме точки
        clean = re.sub(r"[^\d.]", "", s)
        val = float(clean)
        return f"{val:,.0f}".replace(",", " ")  # narrow no-break space
    except ValueError:
        return s


def fmt_enddate(s: str) -> str:
    """DD.MM HH:MM"""
    dt = parse_date(s)
    if dt:
        return dt.strftime("%d.%m %H:%M")
    return s


# ---------------------------------------------------------------------------
# Сбор данных
# ---------------------------------------------------------------------------

def collect_tenders(window_from: datetime, window_to: datetime):
    """
    Загружает страницы goszakup, возвращает:
      (all_rows_in_window, total_processed, pages_read, truncated)
    """
    all_rows: list[dict] = []
    seen_ids: set[str] = set()
    total_processed = 0
    truncated = False

    for page_num in range(1, MAX_PAGES + 1):
        url = f"{ANNOUNCE_URL}?count_record={PAGE_SIZE}&page={page_num}"
        print(f"  Страница {page_num}: {url}")

        try:
            html = fetch_page(url)
        except Exception as exc:
            send_telegram(
                f"❌ Ошибка goszakup: страница {page_num} недоступна ({exc})."
                " Сводка может быть неполной."
            )
            return all_rows, total_processed, page_num - 1, True

        parser = AnnounceTableParser()
        parser.feed(html)
        rows = parser.rows

        if not rows:
            # Таблица пустая или структура изменилась
            if page_num == 1:
                # Сохраним debug.html
                debug_path = os.path.join(os.path.dirname(__file__), "debug.html")
                with open(debug_path, "w", encoding="utf-8") as f:
                    f.write(html[:2000])
                send_telegram(
                    "⚠ Не удалось распарсить страницу goszakup."
                    " Возможно, изменилась структура сайта."
                )
            break

        total_processed += len(rows)

        # Фильтрация по окну (с дедупликацией по ID)
        for row in rows:
            rid = row.get("id", "")
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            sd = parse_date(row.get("startDate", ""))
            if sd and window_from <= sd < window_to:
                all_rows.append(row)

        # Страница прочитана — проверяем, достигли ли потолка
        if page_num == MAX_PAGES:
            truncated = True
            break

        time.sleep(PAUSE_BETWEEN_PAGES)

    return all_rows, total_processed, page_num, truncated


# ---------------------------------------------------------------------------
# Категоризация
# ---------------------------------------------------------------------------

def match_keywords(name_lower: str, keywords: list[str]) -> list[str]:
    return [kw for kw in keywords if kw in name_lower]


def categorize(row: dict) -> str | None:
    name_lower = row.get("nameRu", "").lower()
    status = row.get("status", "").lower()

    # Исключение: отменено
    if "отменен" in status:
        return None

    # Исключение: канцелярские товары без других ключей
    if "канцелярские товары" in name_lower:
        has_other = (
            match_keywords(name_lower, CONSTRUCTION_KEYWORDS)
            or match_keywords(name_lower, DIGITAL_KEYWORDS)
            or match_keywords(name_lower, OFFICE_KEYWORDS)
        )
        if not has_other:
            return None

    # Приоритет: Строительство → Цифровая техника → Оргтехника
    if match_keywords(name_lower, CONSTRUCTION_KEYWORDS):
        return "construction"

    if match_keywords(name_lower, DIGITAL_KEYWORDS):
        return "digital"

    office_hits = match_keywords(name_lower, OFFICE_KEYWORDS)
    if office_hits:
        # Исключение расходников: бюджет < 100 000 и только {картридж, тонер, бумага}
        try:
            total = float(re.sub(r"[^\d.]", "", row.get("totalSum", "0") or "0"))
        except ValueError:
            total = 0
        only_consumables = set(office_hits).issubset(CONSUMABLE_ONLY_KEYWORDS)
        if only_consumables and total < 100_000:
            return None
        return "office"

    return None


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def send_telegram(text: str, attempt: int = 1) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TELEGRAM disabled — BOT_TOKEN or CHAT_ID not set]")
        print(text)
        return True

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode()

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception as exc:
        if attempt == 1:
            print(f"  Telegram ошибка: {exc}, повтор через {RETRY_TELEGRAM_DELAY}s…")
            time.sleep(RETRY_TELEGRAM_DELAY)
            return send_telegram(text, attempt=2)
        print(f"  Telegram окончательная ошибка: {exc}")
        return False


def send_messages(parts: list[str]):
    for i, part in enumerate(parts):
        send_telegram(part)
        if i < len(parts) - 1:
            time.sleep(PAUSE_BETWEEN_MESSAGES)


# ---------------------------------------------------------------------------
# Формирование сообщения
# ---------------------------------------------------------------------------

def build_category_block(
    label: str,
    icon: str,
    rows: list[dict],
    now: datetime,
) -> str:
    if not rows:
        return ""
    lines = [f"<b>{icon} {label} — {len(rows)}</b>"]
    deadline_48h = now + timedelta(hours=48)
    for i, row in enumerate(rows, 1):
        name = html_escape(row.get("nameRu", "—"))
        customer = html_escape(row.get("customerNameRu", "—"))
        total = fmt_sum(row.get("totalSum", ""))
        method = html_escape(row.get("tradeMethod", "—"))
        end = fmt_enddate(row.get("endDate", ""))
        status = html_escape(row.get("status", "—"))
        link = row.get("announceUrl", "")
        lines.append(
            f"{i}. <b>{name}</b>\n"
            f"   Заказчик: {customer}\n"
            f"   Сумма: {total} ₸\n"
            f"   Способ: {method}\n"
            f"   Подача до: {end}\n"
            f"   Статус: {status}\n"
            f'   <a href="{link}">Открыть</a>'
        )
    return "\n".join(lines)


def build_messages(
    date_label: str,
    window_from: datetime,
    window_to: datetime,
    construction: list[dict],
    digital: list[dict],
    office: list[dict],
    total_processed: int,
    total_relevant: int,
    truncated: bool,
    now: datetime,
) -> list[str]:
    header = (
        f"<b>📋 Тендеры на {date_label}</b>\n"
        f"Период: вчера 00:00 — сегодня 00:00 (Asia/Almaty)"
    )
    if truncated:
        header += "\n⚠ Выборка усечена: достигнут лимит 30 страниц."

    construction_block = build_category_block("Строительство", "🏗", construction, now)
    office_block = build_category_block("Оргтехника", "🖨", office, now)
    digital_block = build_category_block("Цифровая техника", "💻", digital, now)

    # Закрываются в ближайшие 48 часов
    deadline_48h = now + timedelta(hours=48)
    closing_soon = []
    for row in construction + digital + office:
        ed = parse_date(row.get("endDate", ""))
        if ed and now <= ed <= deadline_48h:
            closing_soon.append(row)

    closing_block = ""
    if closing_soon:
        lines = ["<b>⚠ Закрываются в ближайшие 48 часов</b>"]
        for row in closing_soon:
            name = html_escape(row.get("nameRu", "—"))
            end = fmt_enddate(row.get("endDate", ""))
            lines.append(f"- {name} ({end})")
        closing_block = "\n".join(lines)

    footer = f"Всего обработано {total_processed}, релевантных {total_relevant}."

    # Собираем блоки
    blocks = [b for b in [construction_block, office_block, digital_block, closing_block] if b]

    # Нарезаем на сообщения по 4000 символов
    messages: list[str] = []
    current = header
    for block in blocks:
        candidate = current + "\n\n" + block
        if len(candidate) > MAX_MSG_LEN:
            messages.append(current)
            current = block
        else:
            current = candidate
    # footer
    candidate = current + "\n\n" + footer
    if len(candidate) > MAX_MSG_LEN:
        messages.append(current)
        messages.append(footer)
    else:
        messages.append(candidate)

    return messages


# ---------------------------------------------------------------------------
# Главная функция
# ---------------------------------------------------------------------------

def main():
    now = datetime.now(tz=TZ)
    window_to = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_from = window_to - timedelta(days=1)
    date_label = window_to.strftime("%d.%m.%Y")

    print(f"Окно: {window_from} — {window_to}")

    # Шаг 3: сбор
    print("Загрузка страниц goszakup…")
    rows, total_processed, pages_read, truncated = collect_tenders(window_from, window_to)
    print(f"  В окне: {len(rows)} объявлений (страниц прочитано: {pages_read})")

    # Шаг 4–5: категоризация и сортировка
    construction, digital, office = [], [], []
    for row in rows:
        cat = categorize(row)
        if cat == "construction":
            construction.append(row)
        elif cat == "digital":
            digital.append(row)
        elif cat == "office":
            office.append(row)

    def sort_key(r):
        try:
            return -float(re.sub(r"[^\d.]", "", r.get("totalSum", "0") or "0"))
        except ValueError:
            return 0

    construction.sort(key=sort_key)
    digital.sort(key=sort_key)
    office.sort(key=sort_key)

    total_relevant = len(construction) + len(digital) + len(office)
    print(f"  Строительство: {len(construction)}, Цифровая: {len(digital)}, Оргтехника: {len(office)}")

    # Шаг 6–7: отправка
    if total_relevant == 0:
        send_messages([
            f"Сегодня релевантных тендеров не найдено. Всего проверено: {total_processed}."
        ])
    else:
        msgs = build_messages(
            date_label, window_from, window_to,
            construction, digital, office,
            total_processed, total_relevant, truncated, now,
        )
        send_messages(msgs)

    # Шаг «в самом конце»: last_run.txt + коммит
    last_run_line = (
        f"{now.strftime('%Y-%m-%d %H:%M')} Asia/Almaty | "
        f"обработано {total_processed} | "
        f"релевантных {total_relevant} | "
        f"страниц прочитано {pages_read}"
    )
    last_run_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_run.txt")
    with open(last_run_path, "w", encoding="utf-8") as f:
        f.write(last_run_line + "\n")
    print(f"last_run.txt: {last_run_line}")

    # Git commit
    commit_date = now.strftime("%Y-%m-%d")
    commit_msg = f"routine: daily run {commit_date}"
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    subprocess.run(["git", "-C", repo_dir, "add", "last_run.txt"], check=False)
    # Добавим debug.html если был создан
    debug_path = os.path.join(repo_dir, "debug.html")
    if os.path.exists(debug_path):
        subprocess.run(["git", "-C", repo_dir, "add", "debug.html"], check=False)
    result = subprocess.run(
        ["git", "-C", repo_dir, "commit", "-m", commit_msg],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        print(f"Git commit: {commit_msg}")
    else:
        print(f"Git commit skipped: {result.stderr.strip()}")


if __name__ == "__main__":
    main()
