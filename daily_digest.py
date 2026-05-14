#!/usr/bin/env python3
"""
daily_digest.py — ежедневный мониторинг тендеров goszakup.gov.kz
с отправкой сводки в Telegram.
"""

import os
import re
import time
import json
import urllib.request
import urllib.error
import subprocess
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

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
# Парсер таблицы объявлений (regex-based)
#
# Реальная структура таблицы на goszakup.gov.kz (7 колонок):
#   TD[0]: <strong>numberAnno</strong> + <small><b>Лотов:</b> N</small>
#   TD[1]: <a href="/ru/announce/index/{id}">nameRu</a>
#          + <small><b>Организатор:</b> customerNameRu</small>
#   TD[2]: tradeMethod
#   TD[3]: startDate  (дата<br>время)
#   TD[4]: endDate    (дата<br>время)
#   TD[5]: <strong>totalSum</strong>
#   TD[6]: status
# ---------------------------------------------------------------------------

def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", _strip_tags(s)).strip()


def _clean_br(s: str) -> str:
    """Replace <br> with space before stripping tags (for date+time cells)."""
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", _strip_tags(s)).strip()


def parse_announce_table(html: str) -> list[dict]:
    """Extract announce rows from goszakup HTML; returns list of dicts."""
    rows: list[dict] = []

    tr_re = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
    td_re = re.compile(r"<td\b[^>]*>(.*?)</td>", re.DOTALL | re.IGNORECASE)
    link_re = re.compile(
        r'<a\b[^>]*href="(/ru/announce/index/(\d+))"[^>]*>(.*?)</a>',
        re.DOTALL | re.IGNORECASE,
    )

    for tr_m in tr_re.finditer(html):
        tr_html = tr_m.group(1)

        link_m = link_re.search(tr_html)
        if not link_m:
            continue

        href   = link_m.group(1)
        ann_id = link_m.group(2)
        name   = _clean(link_m.group(3))

        tds = td_re.findall(tr_html)
        if len(tds) < 7:
            continue

        # TD[0]: number + lots
        num_m = re.search(r"<strong[^>]*>(.*?)</strong>", tds[0], re.IGNORECASE | re.DOTALL)
        number = _clean(num_m.group(1)) if num_m else _clean(tds[0])
        lots_m = re.search(r"Лотов:\s*</b>\s*(\d+)", tds[0], re.IGNORECASE)
        count_lots = int(lots_m.group(1)) if lots_m else 0

        # TD[1]: customer name
        cust_m = re.search(
            r"<b>\s*Организатор:\s*</b>\s*(.*?)(?:<br|</small>)",
            tds[1], re.DOTALL | re.IGNORECASE,
        )
        customer = _clean(cust_m.group(1)) if cust_m else ""

        # TD[5]: total sum — strip all whitespace and commas
        total_raw = _strip_tags(tds[5])
        total = re.sub(r"[\s\xa0 ,]", "", total_raw).strip()

        rows.append({
            "id":             ann_id,
            "numberAnno":     number,
            "countLots":      count_lots,
            "nameRu":         name,
            "customerNameRu": customer,
            "tradeMethod":    _clean(tds[2]),
            "startDate":      _clean_br(tds[3]),
            "endDate":        _clean_br(tds[4]),
            "totalSum":       total,
            "status":         _clean(tds[6]),
            "announceUrl":    BASE_URL + href,
        })

    return rows


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def fetch_page(url: str, attempt: int = 1) -> str:
    """Загружает страницу; при 5xx/таймауте — одна повторная попытка."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; tender-watch/1.0)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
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
        clean = re.sub(r"[^\d.]", "", s)
        val = float(clean)
        return f"{val:,.0f}".replace(",", " ")  # thin space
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

        rows = parse_announce_table(html)

        if not rows:
            if page_num == 1:
                debug_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug.html")
                with open(debug_path, "w", encoding="utf-8") as f:
                    f.write(html[:2000])
                send_telegram(
                    "⚠ Не удалось распарсить страницу goszakup."
                    " Возможно, изменилась структура сайта."
                )
            break

        total_processed += len(rows)

        for row in rows:
            sd = parse_date(row.get("startDate", ""))
            if sd and window_from <= sd < window_to:
                all_rows.append(row)

        last_date = parse_date(rows[-1].get("startDate", ""))
        if last_date is None or last_date < window_from:
            break

        if page_num == MAX_PAGES:
            truncated = True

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

    if "отменен" in status:
        return None

    if "канцелярские товары" in name_lower:
        has_other = (
            match_keywords(name_lower, CONSTRUCTION_KEYWORDS)
            or match_keywords(name_lower, DIGITAL_KEYWORDS)
            or match_keywords(name_lower, OFFICE_KEYWORDS)
        )
        if not has_other:
            return None

    if match_keywords(name_lower, CONSTRUCTION_KEYWORDS):
        return "construction"

    if match_keywords(name_lower, DIGITAL_KEYWORDS):
        return "digital"

    office_hits = match_keywords(name_lower, OFFICE_KEYWORDS)
    if office_hits:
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

    blocks = [b for b in [construction_block, office_block, digital_block, closing_block] if b]

    messages: list[str] = []
    current = header
    for block in blocks:
        candidate = current + "\n\n" + block
        if len(candidate) > MAX_MSG_LEN:
            messages.append(current)
            current = block
        else:
            current = candidate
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

    print("Загрузка страниц goszakup…")
    rows, total_processed, pages_read, truncated = collect_tenders(window_from, window_to)
    print(f"  В окне: {len(rows)} объявлений (страниц прочитано: {pages_read})")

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

    commit_date = now.strftime("%Y-%m-%d")
    commit_msg = f"routine: daily run {commit_date}"
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    subprocess.run(["git", "-C", repo_dir, "add", "last_run.txt"], check=False)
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
