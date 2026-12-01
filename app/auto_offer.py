"""Автоотправка откликов на Kwork (сентябрь 2026).

Зачем: George перестал откликаться вручную - не из-за отсутствия заказов
(за 3 недели бот прислал 28 карточек, 17 со скором >=7), а из-за
эмоциональной цены отправки в тишину. Коннекты при этом сгорают
неиспользованными (30/30 на 16.09). Бот берёт на себя первую часть воронки:
отклик уходит сам, George включается только когда заказчик ответил в личку.

Механика Kwork: мобильное API отклики отправлять НЕ умеет. Отправка идёт
через веб-сессию сайта, которая получается из мобильного токена методом
getWebAuthToken (пароль от сайта не нужен, браузер тоже).

ГЛАВНЫЙ ПРЕДОХРАНИТЕЛЬ - стек-фильтр. Проверено на живом заказе: генератор
отклика на задачу по 1С:УТ написал «я функциональный консультант с опытом
внедрений УТ 11.4 и 11.5», то есть выдумал экспертизу. При ручной отправке
George бы это не отправил, при авто - уйдёт. Поэтому отклик уходит ТОЛЬКО
на заказы из белого списка, независимо от скора.
"""

import json
import logging
import os
import re
from datetime import date, datetime

import aiohttp
from kwork import Kwork

logger = logging.getLogger(__name__)

STATE_FILE = "auto_offer.json"
DAILY_LIMIT = 3          # 30 коннектов в месяц; потолок держит квота, не этот лимит
# MIN_SCORE убран 17.09: порог теперь общий с карточкой и адаптируется
# к остатку коннектов (см. quota_status). Отдельная жёсткая планка при
# медиане 48 откликов в нише означала бы "не откликаться никогда".
MIN_SCORE = 0

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# Белый список: то, где George реально компетентен.
_STACK_OK = re.compile(
    r"\bpython\b|\bпитон\b|\bfastapi\b|\bdjango\b|\bflask\b|\baiogram\b|"
    r"\bnode\.?js\b|\bnest\w*|\btypescript\b|\breact\b|\bnext\.?js\b|"
    # Правка 20.09: боты ловятся ОДНИМ широким паттерном вместо перечисления
    # площадок. Прежние конструкции требовали, чтобы «бот» и «тг/телеграм»
    # стояли рядом и в правильном порядке, из-за чего терялись реальные GO:
    # «Создать бота автопродаж в тг» (скор 8, Haiku: «Telegram-бот класса A»)
    # и «WhatsApp-бот с ИИ» — WhatsApp вообще не был в списке.
    # Это безопасно: до стек-фильтра заказ уже прошёл hard-reject, no-code
    # детектор и скоринг, а чёрный список ниже перебивает белый.
    r"\bбот\w*|\bbot\b|чат[\s-]?бот\w*|"
    # Правка 25.09. AI-агенты и LLM - основная ниша George, но заказчики
    # часто пишут без слова «бот»: «Перестроить AI-агента в TG: router,
    # state, промпт» (25.09) и «ИИ ассистент... через telegram, ответы через
    # LLM» (24.09) ушли с «нет маркеров моего стека». Берём только термины
    # разработки: голые «нейросеть», «промпт», «ChatGPT» тянут контентные
    # заказы (картинки, тексты), их не добавляем.
    r"\bllm\b|\bopenai\b|\brag\b|system\s*prompt|"
    r"\bии[\s-]?(?:ассистент|агент)\w*|\bai[\s-]?(?:агент|agent|ассистент|assistant)\w*|"
    r"mini[\s-]?app|мини[\s-]?прил\w+|vk\s*api|long\s*poll|"
    # «парс(ер|инг|и)» - ещё и «распарсить», «спарсить»: 25.09 так ушёл
    # «Извлечь статьи из бэкапа blogspot» («либо распарсить наш блог»).
    r"\bapi\b|интеграц\w+|вебхук\w*|webhook|\bparser\b|парс(?:ер|инг|и)\w*|"
    # Правка 24.09. Заказчики сплошь пишут на бизнес-языке, без слова
    # «парсер». 23.09 потерян «Поиск аукционов по ключам на сайте
    # госзакупок»: «в поиске ЕИС по имеющему токену получать список
    # тендеров... по набору слов и минус слов, по ИНН и периоду» — это
    # чистый Python + API, но ни одного маркера из белого списка в тексте.
    r"\bеис\b|госзакуп\w*|тендер\w*|zakupki|\bтокен\w*|"
    # Та же правка, другая сторона: лучшие заказы вообще не содержат
    # технических слов. «Нужна разработка кастомная под ключ. Стек
    # предлагайте» — это идеальный заказ (бюджет не сбит, конкуренции по
    # ключевику нет), а белый список его не узнавал и он ушёл 23.09.
    # Безопасно, потому что чёрный список ниже сильнее: WordPress, Тильда,
    # Битрикс, мобилки и вёрстка отсекаются даже при слове «разработка».
    r"разработ\w+\s+(?:сайт\w*|веб|платформ\w+|сервис\w*|систем\w+|приложен\w+)|"
    r"личн\w+\s+кабинет\w*|\bплатформ\w+|стек\s+предлаг\w+|"
    r"postgres\w*|\bsql\b|баз[аыу]\s+данных|\bdocker\b|бэкенд|backend|"
    r"скрипт\w*\s+на\s+python|автоматизац\w+\s+на\s+python|"
    # Скрипты автоматизации и Excel-утилиты: та же работа (openpyxl,
    # python-docx, pandas). Без них терялись заказы вроде «Создание файла
    # для автоматической отчётности» (скор 7) и «Программа Excel в Word»
    # (скор 9) — Haiku их одобрял, стек-фильтр не узнавал.
    r"excel|эксель|xlsx?|csv|google\s*sheets|"
    r"гугл[\s-]?таблиц\w*|openpyxl|pandas|python[\s-]?docx|"
    r"скрипт\w*|утилит\w+|автоматизац\w+\s+отч[её]тн\w*|"
    r"автоматическ\w+\s+отч[её]тн\w*",
    re.IGNORECASE,
)

# «Node.js, не WordPress» описывает исключённую CMS. Убираем только
# это упоминание: требование WordPress в другой части ТЗ остаётся в силе.
_EXCLUDED_WORDPRESS = re.compile(
    r"\b(?:не[ \t]+(?:на[ \t]+)?|без[ \t]+)(?:wordpress|вордпресс[ае]?)\b",
    re.IGNORECASE,
)

# Чёрный список: чужая профессия. Перебивает белый.
_STACK_BAD = re.compile(
    r"\b1с\b|\b1c\b|битрикс\w*|\bbitrix\w*|\bwordpress\b|вордпресс\w*|"
    r"тильд\w+|\btilda\b|\bopencart\b|\bjoomla\b|\bwix\b|\bshopify\b|\bmodx\b|"
    r"вёрстк\w+|верстк\w+|фигм\w+|\bfigma\b|дизайн\w*\s+макет|"
    r"\bios\b|\bandroid\b|\bswift\b|\bkotlin\b|\bflutter\b|"
    r"консультац\w+|консультант\w*|репетитор\w*|"
    # Правка 24.09. Было просто «обучени\w+» — и 23.09 оно зарубило
    # «Разработка сайта и личного кабинета. Стек предлагайте» только потому,
    # что проект назывался «Цифровая платформа обучения и аттестации
    # сотрудников». Слово «обучение» здесь ДОМЕН, а не заказанная услуга —
    # ровно та же ошибка, что раньше с CMS. Ловим только просьбу научить.
    r"обучени[еяю]\s+(?:python|питону|программирован\w+|разработк\w+)|"
    r"обучить?\s+(?:меня|нас|сотрудник\w*|команду|персонал)|"
    r"провести\s+обучени|нужен\s+(?:преподавател\w*|наставник\w*|ментор\w*)|"
    r"настройк[аиуе]\s+(?:crm|срм|amocrm|bitrix|битрикс)|интегратор\s+\w*bitrix|"
    # No-code конструкторы ботов. Их и так ловит detect_no_code_required до
    # скоринга, но здесь последний рубеж перед отправкой от имени George —
    # дублируем. n8n намеренно НЕ включён: там бывает наша работа
    # («Развертывание шины n8n на Docker + Postgres» прошло как свой стек).
    r"\bsalebot\b|сейлбот|\bmanychat\b|менichat|\bbothelp\b|\baimylogic\b|"
    r"\bchatfuel\b|\bwazzup\b|\bтекстбэк\b|\btextback\b|"
    r"\bseo\b|\bсмм\b|\bsmm\b|таргет\w+|копирайт\w+|рерайт\w+|"
    r"\bunity\b|юнити|блендер|\bblender\b|\bphp\b|\blaravel\b",
    re.IGNORECASE,
)


# Правка 12.10: чужие языки программирования. Чёрный список их не знал, и
# белый пропускал заказ по общим словам: «Дописать утилиту на C#» прошла по
# «утилиту», «модуль на C#» - по «интеграция». На оба ушли отклики-отказы
# («C# не мой язык») - два потраченных коннекта. Режем, только если ни один
# язык George в заказе не назван: «Django или ASP.NET» остаётся.
# [cс] - заказчики пишут «с#» и кириллицей.
_FOREIGN_LANG = re.compile(
    r"(?<!\w)[cс]#|си\s*шарп|c\s*sharp|asp\.net|dotnet|\.net\s*(?:core|framework)|"
    r"(?<![\w/.])\.net\b|\bwpf\b|winforms|xamarin|blazor|"
    r"\bjava\b(?!\s*script)|(?<!\w)[cс]\+\+|\bdelphi\b|делфи|дельфи|\bvba\b|"
    r"\bgolang\b|\brust\b|\bruby\b|\bperl\b|\bscala\b|\bmatlab\b|"
    r"\barduino\b|ардуино|ассемблер\w*",
    re.IGNORECASE,
)
_MY_LANG = re.compile(
    r"\bpython\b|\bпитон\w*|\bdjango\b|\bfastapi\b|\bflask\b|\baiogram\b|"
    r"\bnode\.?js\b|\bnest\.?js\b|\btypescript\b|\bjavascript\b|\bjs\b|"
    r"\breact\b|\bnext\.?js\b",
    re.IGNORECASE,
)


def is_my_stack(title: str, description: str) -> tuple[bool, str]:
    """True если заказ в зоне реальной компетенции. Чёрный список сильнее белого."""
    text = f"{title}\n{description}"
    bad = _STACK_BAD.search(_EXCLUDED_WORDPRESS.sub(" ", text))
    if bad:
        return False, f"чужая зона: {bad.group(0)}"
    foreign = _FOREIGN_LANG.search(text)
    if foreign and not _MY_LANG.search(text):
        return False, f"чужой язык: {foreign.group(0)}"
    ok = _STACK_OK.search(text)
    if not ok:
        return False, "нет маркеров моего стека"
    return True, f"мой стек: {ok.group(0)}"


_BOT = r"(?:чат[\s-]?)?бот(?:а|у|ом|е|ы|ов|ам|ами|ах)?\b|(?:chat[\s-]?)?bots?\b"
_PLATFORM = r"(?:telegram|телеграм\w*|тг|tg|vk|вк|max|макс|whatsapp|discord)[\s-]+"
_BOT_SUBJECT = rf"(?:{_PLATFORM})?(?:{_BOT})"
_BOT_TITLE = re.compile(rf"^(?:{_BOT_SUBJECT})|\b(?:парсер\s+или|аналог)\s+(?:{_BOT_SUBJECT})", re.I)
_BOT_PURPOSE = re.compile(rf"^(?:{_BOT_SUBJECT})\s+(?:для|for)\b", re.I)
_BOT_REQUEST = re.compile(
    rf"\b(?:нужен|нужна|созда\w*|разработ\w*|написать|сдела\w*|доработ\w*|дописать|исправить|настро\w*|"
    rf"build|create|develop|fix|extend|implement)\s+(?:(?:нов\w*|прост\w*|небольш\w*|готов\w*|"
    rf"существующ\w*|аналог|a|an|the|existing|new|simple)\s+){{0,3}}(?:{_BOT_SUBJECT})", re.I,
)
_API = re.compile(r"\b(?:api|апи|webhooks?|вебхук\w*|rest|graphql)\b", re.I)
_API_REQUEST = re.compile(
    r"\b(?:созда\w*|разработ\w*|доработ\w*|написать|подключ\w*|настро\w*|реализова\w*|"
    r"build|create|develop|implement|connect|configure|fix)\s+(?:(?:a|an|the|rest|внешн\w*)[\s-]+){0,2}"
    r"(?:api|апи|webhooks?|вебхук\w*)\b", re.I,
)
_EXCHANGE = re.compile(
    r"\b(?:интеграц\w*|интегрир\w*|синхрони\w*|подключ\w*|связать|связк\w*|выгруз\w*|"
    r"обмен\w*\s+данн\w*|передач\w*\s+(?:данн\w*|заявок|заказов)|перепост\w*|автопост\w*|"
    r"integrat\w*|connect\w*|sync(?:hroni[sz]\w*)?)\b", re.I,
)
_EXCHANGE_REQUEST = re.compile(
    r"\b(?:интегрировать|синхронизировать|подключить|связать|выгружать|передавать|"
    r"integrate|sync|connect|(?:нужна|требуется)\s+(?:интеграция|синхронизация|выгрузка))\b", re.I,
)
_SYSTEM = re.compile(r"\b(?:crm|срм|erp|сайт\w*|таблиц\w*|касс\w*|магазин\w*|склад\w*|систем\w*)\b", re.I)
_SECURITY_TEST = re.compile(r"\b(?:пентест\w*|pentest\w*|security\s+test\w*)\b", re.I)
_OTHER_SERVICE = re.compile(
    r"\b(?:тестиров\w*|testing|аудит\w*|продвижени\w*|раскрутк\w*|"
    r"реклам\w*|дизайн\w*|логотип\w*|текст\w*\s+для|маркетинг\w*|презентаци\w*|"
    r"ручн\w*\s+(?:сбор|поиск|проверк\w*)|собрать\s+(?:вручную|базу|контакты)|"
    r"marketing|promot\w*|design)\b", re.I,
)


def is_priority_profile(title: str, description: str) -> bool:
    """Определяет предмет уже отобранного заказа для немедленного отклика."""
    title = title.strip()
    if _SECURITY_TEST.search(title):
        return False
    if _OTHER_SERVICE.search(title) and not (_BOT_REQUEST.match(title) or _BOT_PURPOSE.match(title)):
        return False
    # В длинном ТЗ бот или API могут быть одним пунктом разработки целой
    # платформы. Для общего заголовка судим по постановке задачи в начале.
    intro = description[:360]
    task = title + "\n" + intro
    if _BOT_TITLE.search(title) or _BOT_REQUEST.search(task) or _API_REQUEST.search(task):
        return True
    if _EXCHANGE.search(title):
        return bool(_API.search(title + "\n" + description) or _SYSTEM.search(title)
                    or _MY_LANG.search(description))
    # Для общего заголовка нужно запрошенное действие. Перечисление «склад,
    # печать, продажи и интеграции с API» в описании ERP ничего не обещает.
    exchange = _EXCHANGE if _API.search(title) else _EXCHANGE_REQUEST
    return any(_API.search(part) and exchange.search(part)
               for part in re.split(r"[!?;\n]|\.\s", intro))


def _load() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"enabled": False, "date": "", "sent_today": 0, "log": []}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {"enabled": False, "date": "", "sent_today": 0, "log": []}


def _save(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_state() -> dict:
    """Состояние с автосбросом дневного счётчика."""
    state = _load()
    today = date.today().isoformat()
    if state.get("date") != today:
        state["date"] = today
        state["sent_today"] = 0
        state["small_today"] = 0
        _save(state)
    return state


def is_auto_enabled() -> bool:
    return bool(get_state().get("enabled"))


def set_auto(enabled: bool) -> dict:
    state = get_state()
    state["enabled"] = bool(enabled)
    _save(state)
    return state


def daily_budget(remaining: int | None = None, days_left: int | None = None) -> int:
    """Сколько откликов можно потратить сегодня, исходя из остатка квоты.

    Плоские 3/день выбирали месячную квоту за десять дней. Считаем ровно:
    остаток делить на дни до пополнения, округляя вверх, но не больше
    DAILY_LIMIT. 22 коннекта на 20 дней → 2; 5 на 10 дней → 1.
    """
    if not remaining or not days_left:
        return DAILY_LIMIT
    per_day = -(-int(remaining) // max(int(days_left), 1))   # ceil
    return max(1, min(per_day, DAILY_LIMIT))


def can_send_today(remaining: int | None = None, days_left: int | None = None) -> bool:
    return get_state().get("sent_today", 0) < daily_budget(remaining, days_left)


# === Очередь: отклик через час после находки (правка 03.11, по решению George) ===
# История: сначала отклик уходил первому подошедшему заказу (лучший, пришедший
# через час, оставался без коннекта), потом было окно 8 часов, потом вечерний
# слот 21:00 МСК плюс быстрая очередь для крупных (24.09 крупные к вечеру уже
# закрывались). Замер 19.10-03.11 по readStatus: крупные через час - прочитано
# 3 из 3, мелкие сразу - 4 из 6, вечерний слот - 1 из 5. К 21:00 на заказе уже
# 100-200 откликов, и наш тонет. Поэтому обычное окно открывается
# через FAST_DELAY_MIN после находки (час - чтобы выбрать лучшего, если
# подходящие придут почти одновременно), в пределах дневного бюджета.
# Непопавшие ждут, протухшие через сутки выбрасываются.
STALE_HOURS = 24
FAST_DELAY_MIN = 60

# === Мелкая очередь (правка 02.10, по решению George) ===
# 19 автооткликов 17-30.09 - ноль ответов: медиана 70 конкурентов на заказ,
# а у George два отзыва, в толпе выбирают не его. Отзывы набираются на
# мелких заказах, пока на них мало откликов, поэтому туда отклик уходит
# сразу, без ожидания слота. Не больше SMALL_PER_DAY в день, чтобы мелочь не
# съедала коннекты крупных. Цена не выше бюджета заказа: цель - отзыв.
SMALL_PRICE = 10_000
SMALL_MAX_OFFERS = 10
SMALL_PER_DAY = 1
# Профильные боты и API идут сразу до этого порога при любом бюджете.
FAST_OFFERS_LIMIT = 20


# === Цена отклика (правка 19.10, по решению George) ===
# 35 автооткликов, 19 из них заказчик прочитал (readStatus на странице
# /offers) - и ни одного ответа. Читают, но выбирают других: у George 2
# отзыва, в категориях ботов и скриптов нет портфолио, а цена всегда была
# ровно бюджет заказчика. George решил давать ниже бюджета: 10 000 -> 8 000.
# Kwork это разрешает: в форме отклика на бюджет 10 000 допустимо от 2 000
# (customMinPrice) до 30 000. Цену теперь задаёт это правило, а не модель:
# 15.10 модель поставила 45 000 при бюджете 15 000.
PRICE_DISCOUNT_PCT = 20
PRICE_FLOOR = 500


def offer_price(budget: int | None) -> int | None:
    """Цена отклика: на PRICE_DISCOUNT_PCT ниже бюджета, круглым числом."""
    if not budget:
        return None
    p = int(budget) * (100 - PRICE_DISCOUNT_PCT) // 100
    step = 100 if p < 10_000 else 500
    return max(PRICE_FLOOR, p // step * step)


def is_small_fresh(price: int | None, offers: int | None) -> bool:
    return 0 < (price or 0) <= SMALL_PRICE and (offers or 0) < SMALL_MAX_OFFERS


def is_fresh_profile(title: str, description: str, offers: int | None) -> bool:
    return (
        type(offers) is int and 0 <= offers < FAST_OFFERS_LIMIT
        and is_priority_profile(title, description)
    )


def small_lane_open() -> bool:
    return get_state().get("small_today", 0) < SMALL_PER_DAY


def _rank(c: dict) -> tuple:
    """Чем лучше кандидат, тем больше. Скор плюс надбавка за бюджет.

    Без надбавки заказ со скором 8 за 5к обошёл бы скор 7 за 110к — ровно
    та потеря, на которую George указал.
    """
    price = c.get("price") or 0
    bonus = 2 if price >= 50_000 else (1 if price >= 20_000 else 0)
    return ((c.get("score") or 0) + bonus, price)


def enqueue(candidate: dict) -> int:
    """Положить кандидата в окно. Возвращает размер очереди."""
    state = get_state()
    queue = state.setdefault("queue", [])
    if any(str(c.get("id")) == str(candidate.get("id")) for c in queue):
        return len(queue)
    candidate["added_at"] = datetime.now().isoformat(timespec="seconds")
    queue.append(candidate)
    _save(state)
    return len(queue)


def _age_sec(candidate: dict) -> float:
    try:
        added = datetime.fromisoformat(candidate["added_at"])
    except (KeyError, ValueError):
        return float("inf")
    return (datetime.now() - added).total_seconds()


def _is_stale(candidate: dict) -> bool:
    return _age_sec(candidate) > STALE_HOURS * 3600


def ready_candidates(limit: int, attempted: set[str]) -> list[tuple[str, dict]]:
    """Профильные и мелкие заказы доступны сразу, остальные после открытия часового окна."""
    state = get_state()
    queue = state.get("queue") or []
    fresh = [c for c in queue if not _is_stale(c)]
    if len(fresh) != len(queue):
        state["queue"] = fresh
        _save(state)
    window_open = any(_age_sec(c) >= FAST_DELAY_MIN * 60 for c in fresh)
    small_available = state.get("small_today", 0) < SMALL_PER_DAY
    ready = []
    for c in fresh:
        if str(c["id"]) in attempted:
            continue
        if is_fresh_profile(c["title"], c.get("desc", ""), c.get("offers")):
            lane = "profile"
        elif small_available and c.get("small_fresh") and is_small_fresh(c["price"], c.get("offers")):
            lane = "small"
        elif window_open:
            lane = "fast"
        else:
            continue
        ready.append((lane, c))
    priority = {"profile": 2, "small": 1, "fast": 0}
    ready.sort(key=lambda item: (priority[item[0]], _rank(item[1])), reverse=True)
    return ready[:limit]


def update_queued_offers(project_id, offers: int) -> None:
    state = get_state()
    for c in state.get("queue") or []:
        if str(c["id"]) == str(project_id):
            c["offers"] = offers
            _save(state)
            return


def remove_candidate(project_id) -> bool:
    state = get_state()
    queue = state.get("queue") or []
    rest = [c for c in queue if str(c.get("id")) != str(project_id)]
    if len(rest) == len(queue):
        return False
    state["queue"] = rest
    _save(state)
    return True


def queue_size() -> int:
    return len(get_state().get("queue") or [])


def register_sent(project_id, title: str, price: int, text: str = "",
                  lane: str = "", offers_before_send: int | None = None) -> dict:
    """Записать отправку. Текст сохраняем: Telegram Bot API не даёт боту
    читать свою же историю, и без этого разобрать «почему нет ответов»
    можно только попросив George переслать сообщение вручную.
    """
    state = get_state()
    state["sent_today"] = state.get("sent_today", 0) + 1
    if lane == "small":
        state["small_today"] = state.get("small_today", 0) + 1
    state.setdefault("log", []).insert(0, {
        "id": str(project_id), "title": title[:70],
        "price": price, "at": date.today().isoformat(),
        "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "offers_before_send": offers_before_send,
        "text": text or "", "lane": lane,
    })
    state["log"] = state["log"][:50]
    _save(state)
    return state


def duration_for(price: int) -> int:
    """Срок в днях от размера бюджета. Переобещать дешевле не выйдет."""
    if price < 10_000:
        return 3
    if price < 30_000:
        return 7
    return 14


async def send_offer(
    config, project_id, description: str, price: int, title: str,
    days: int | None = None,
) -> tuple[bool, str]:
    """Отправить отклик через веб-сессию Kwork.

    Возвращает (успех, сообщение). Веб-сессия берётся из мобильного токена
    через getWebAuthToken - пароль от сайта и браузер не нужны.
    """
    kwork = Kwork(
        login=config.kw_login,
        password=config.kw_password,
        phone_last=config.kw_phone_last,
    )
    try:
        token = await kwork.token
        redirect = f"/new_offer?project={project_id}"
        resp = await kwork.api_request(
            method="post", api_method="getWebAuthToken",
            token=token, url_to_redirect=redirect,
        )
        payload = resp.get("response") or resp
        login_url = payload.get("url") if isinstance(payload, dict) else None
    except Exception as exc:
        return False, f"getWebAuthToken: {exc}"
    finally:
        await kwork.close()

    if not login_url:
        return False, "не получен login_url"

    jar = aiohttp.CookieJar(unsafe=True)
    async with aiohttp.ClientSession(cookie_jar=jar, headers={"User-Agent": UA}) as s:
        offer_page = f"https://kwork.ru/new_offer?project={project_id}"
        try:
            async with s.get(login_url, allow_redirects=True):
                pass
            async with s.get(offer_page, allow_redirects=True) as r:
                html = await r.text()
                if r.status != 200:
                    return False, f"страница отклика HTTP {r.status}"
        except Exception as exc:
            return False, f"веб-сессия: {exc}"

        csrf = next((c.value for c in jar if c.key == "csrf_user_token"), None)
        if not csrf:
            m = re.search(
                r"csrf[_-]?user[_-]?token[\"']?\s*[:=]\s*[\"']([A-Za-z0-9_\-=]{8,})",
                html, re.I,
            )
            csrf = m.group(1) if m else None
        if not csrf:
            return False, "не найден csrf_user_token"

        form = aiohttp.FormData()
        form.add_field("wantId", str(project_id))
        form.add_field("offerType", "custom")
        form.add_field("description", description)
        form.add_field("kwork_duration", str(days or duration_for(price)))
        form.add_field("kwork_price", str(price))
        form.add_field("kwork_name", (title or "Разработка")[:60])

        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": csrf,
            "Origin": "https://kwork.ru",
            "Referer": offer_page,
            "Accept": "application/json, text/plain, */*",
        }
        try:
            async with s.post(
                "https://kwork.ru/api/offer/createoffer",
                data=form, headers=headers,
            ) as r:
                body = await r.text()
                if r.status != 200:
                    return False, f"HTTP {r.status}: {body[:160]}"
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    return False, f"не JSON: {body[:160]}"
                if data.get("success"):
                    return True, "отправлен"
                return False, f"отказ Kwork: {str(data.get('error') or data)[:160]}"
        except Exception as exc:
            return False, f"POST createoffer: {exc}"
