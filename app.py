# -*- coding: utf-8 -*-
# CardHero Connect — VK бот для карточной игры «Берсерк»
# Возможности: поиск карт, визуализация колод, конкурс «Угадай карту» (ротация 3 типов подсказок)
# Рейтинг чата сбрасывается 1-го числа каждого месяца автоматически.

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
import requests
from requests.exceptions import ReadTimeout as RequestsReadTimeout
from urllib3.exceptions import ReadTimeoutError as Urllib3ReadTimeoutError
import threading
from flask import Flask
import os
import io
import time
import re
import json
import random
import traceback
import datetime
import sys
import base64
import zlib
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from urllib.parse import urljoin
from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import math
import hashlib
import shutil
from requests.adapters import HTTPAdapter

app = Flask(__name__)

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def healthcheck(path):
    """Отвечает 200 OK на любые веб-пинги Render / health-check."""
    return "CardHero Connect — бот активен", 200

# ==================== НАСТРОЙКИ ====================
VK_TOKEN = os.environ.get("VK_TOKEN", "")
GROUP_ID = int(os.environ.get("GROUP_ID", 202318207))
OWNER_ID = int(os.environ.get("OWNER_ID", 0))
ADMIN_VK_ID = int(os.environ.get("ADMIN_VK_ID", OWNER_ID or 0))
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_OWNER_ID = int(os.environ.get("TELEGRAM_OWNER_ID", 0) or 0)
VK_SESSION = None
TG_BOT_ID = None
TG_BOT_USERNAME = ""
TG_FILE_CACHE = {}

ELEMENT_CACHE_FILE   = "element_cache.json"
BOT_DATA_FILE        = "bot_data.json"          # единый снимок: scores + state + meta
CONTESTS_FILE        = "contests.json"          # legacy (миграция)
SCORES_FILE          = "chat_scores.json"       # legacy (миграция)
CONTEST_FILE         = "contest_state.json"     # legacy (миграция)
CONTEST_CHATS_FILE   = "contest_chats.json"
CLUE_INDEX_FILE      = "clue_index.json"
MOSCOW_OFFSET = datetime.timedelta(hours=3)

# GitHub Gist — облачный бэкап состояния (таблица лидеров, викторины, флаг сброса)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GIST_ID = os.environ.get("GIST_ID", "").strip()
GIST_FILENAME = "bot_data.json"
GIST_DEBOUNCE_SEC = 2.5
GIST_HTTP_TIMEOUT = 8

CLUE_TYPES = ["blur", "text", "fragment"]
CONTEST_FIRST_REWARD = 25       # первому угадавшему
CONTEST_FOLLOWER_REWARD = 5     # угадавшим в течение 2 минут после первого
CONTEST_REVEAL_DELAY_SEC = 120  # задержка раскрытия карты после первого ответа
COMMAND_SCORE = 5               # за полезные команды (!бго, !колода, …)
COMMAND_SCORE_DAILY_LIMIT = 3   # макс. начислений за команды в сутки на участника
BASE_CONTEST_REWARD = CONTEST_FIRST_REWARD  # совместимость со старым полем reward
HINT_INTERVAL_SEC = 1800  # подсказки каждые 30 минут
# Доля стороны карты / сила blur: старт и первые 2 подсказки слабые, дальше легче
BLUR_CROP_RATIOS = [0.15, 0.15, 0.22, 0.34, 0.48, 0.62, 0.75]
FRAGMENT_CROP_RATIOS = [0.14, 0.14, 0.20, 0.32, 0.45, 0.58, 0.72]
TEXT_REVEAL_RATIOS = [0.08, 0.10, 0.18, 0.32, 0.50, 0.70, 0.92]
# Радиус GaussianBlur по уровню подсказки (сильнее на старте)
BLUR_RADII = [30, 26, 20, 14, 10, 7, 4]
# После обрезки прозрачных полей дополнительно отступаем внутрь рамки карты
CONTEST_FRAME_INSET = 0.08
# Метаданные открываются по одному, чтобы первая подсказка была слабой
TEXT_TYPE_FROM_LEVEL = 1     # 1-я подсказка: только тип
TEXT_ELEMENT_FROM_LEVEL = 2  # 2-я: + стихия
TEXT_COST_FROM_LEVEL = 3     # 3-я: + стоимость

ELEMENT_NAMES_RU = {
    'les': 'Лес', 'stepi': 'Степи', 'gory': 'Горы',
    'boloto': 'Болото', 'tma': 'Тьма', 'nejtraly': 'Нейтралы',
}
TYPE_NAMES_RU = {
    'creature': 'Существо', 'spell': 'Заклинание',
    'equipment': 'Экипировка', 'hero': 'Герой',
}
CARD_TYPE_ALIASES = {
    'unit': 'creature',
    'creature': 'creature',
    'spell': 'spell',
    'weapon': 'equipment',
    'equipment': 'equipment',
    'hero': 'hero',
}

# Watchdog: мягкий контроль зависания long poll (без убийства на обычных ReadTimeout)
HEARTBEAT_TIMEOUT = 300  # секунд без heartbeat = рестарт
_last_heartbeat = time.time()
_heartbeat_lock = threading.Lock()

def update_heartbeat():
    global _last_heartbeat
    with _heartbeat_lock:
        _last_heartbeat = time.time()

def get_heartbeat_age():
    with _heartbeat_lock:
        return time.time() - _last_heartbeat

def watchdog_loop():
    """Фоновый поток: если long poll реально завис (нет heartbeat), перезапуск процесса."""
    while True:
        time.sleep(15)
        age = get_heartbeat_age()
        if age > HEARTBEAT_TIMEOUT:
            print(f"[WATCHDOG] Long poll завис (heartbeat {age:.0f}с) — принудительный рестарт процесса", flush=True)
            os._exit(1)
def rnd_id():
    return random.randint(0, 2**31)

def to_chat_key(value, default_platform='vk'):
    """Единый ключ чата: vk:<peer_id> или tg:<chat_id>. Старые VK id без префикса → vk:."""
    if value is None:
        return None
    if isinstance(value, int):
        return f"tg:{value}" if value < 0 else f"{default_platform}:{value}"
    s = str(value).strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith("vk:") or low.startswith("tg:"):
        platform, raw = s.split(":", 1)
        return f"{platform.lower()}:{raw.strip()}"
    if re.fullmatch(r"-?\d+", s):
        if s.startswith("-"):
            return f"tg:{s}"
        return f"{default_platform}:{s}"
    return None

def split_chat_key(chat_key):
    key = to_chat_key(chat_key) or str(chat_key or "")
    if key.startswith("tg:"):
        return "tg", key[3:]
    if key.startswith("vk:"):
        return "vk", key[3:]
    return "vk", key

def chat_platform(chat_key):
    return split_chat_key(chat_key)[0]

def _migrate_chat_map(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        out[to_chat_key(key) or str(key)] = value
    return out

class BotSession:
    """Обёртка отправки: один handle_message для ВК и Telegram."""
    def __init__(self, platform, vk_session=None):
        self.platform = platform
        self.vk_session = vk_session

    def method(self, name, params=None):
        params = params or {}
        if name == 'messages.send':
            return bot_send(
                params.get('peer_id'),
                params.get('message') or '',
                attachment=params.get('attachment'),
            )
        if name == 'users.get':
            if self.platform == 'tg':
                return []
            if not self.vk_session:
                return []
            return self.vk_session.method(name, params)
        if self.vk_session:
            return self.vk_session.method(name, params)
        raise RuntimeError(f"Метод {name} недоступен для {self.platform}")

def tg_api(method, data=None, files=None, timeout=35):
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN не задан")
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    if files:
        res = requests.post(url, data=data or {}, files=files, timeout=timeout)
    else:
        res = requests.post(url, json=data or {}, timeout=timeout)
    payload = {}
    try:
        payload = res.json()
    except Exception:
        payload = {}
    if res.status_code != 200 or not payload.get('ok'):
        desc = payload.get('description') or res.text[:240]
        raise RuntimeError(f"Telegram {method}: {desc}")
    return payload.get('result')

def tg_send_text(chat_id, text):
    text = str(text or '')
    if not text.strip():
        text = ' '
    # Telegram режет сообщения длиннее 4096 символов
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [' ']
    last = None
    for chunk in chunks:
        last = tg_api('sendMessage', {
            'chat_id': chat_id,
            'text': chunk,
            'disable_web_page_preview': True,
        })
    return last

def tg_send_photo(chat_id, img_bytes, caption='', filename='image.jpg'):
    caption = str(caption or '')
    extra_text = ''
    if len(caption) > 1024:
        extra_text = caption
        caption = ''
    cache_key = hashlib.sha1(img_bytes or b'').hexdigest()
    cached_id = TG_FILE_CACHE.get(cache_key)
    data = {'chat_id': str(chat_id)}
    if caption.strip():
        data['caption'] = caption
    if cached_id:
        data['photo'] = cached_id
        result = tg_api('sendPhoto', data)
    else:
        result = tg_api(
            'sendPhoto',
            data=data,
            files={'photo': (filename, img_bytes, 'image/jpeg')},
            timeout=60,
        )
        try:
            photos = (result or {}).get('photo') or []
            if photos:
                TG_FILE_CACHE[cache_key] = photos[-1].get('file_id')
        except Exception:
            pass
    if extra_text:
        tg_send_text(chat_id, extra_text)
    return result

def bot_send(chat_key, message, attachment=None, photo_bytes=None, filename='image.jpg'):
    platform, raw_id = split_chat_key(chat_key)
    if platform == 'tg':
        if photo_bytes:
            return tg_send_photo(raw_id, photo_bytes, message or '', filename)
        if isinstance(attachment, (bytes, bytearray)):
            return tg_send_photo(raw_id, attachment, message or '', filename)
        return tg_send_text(raw_id, message or '')
    if not VK_SESSION:
        raise RuntimeError("VK сессия ещё не создана")
    payload = {
        'peer_id': int(raw_id),
        'message': '' if message is None else str(message),
        'random_id': rnd_id(),
    }
    if attachment and not isinstance(attachment, (bytes, bytearray)):
        payload['attachment'] = attachment
    return VK_SESSION.method('messages.send', payload)

TG_SLASH_COMMANDS = {
    'start': '!команды',
    'help': '!команды',
    'commands': '!команды',
    'команды': '!команды',
    'помощь': '!помощь',
    'бот': '!бот',
    'bgo': '!бго',
    'бго': '!бго',
    'koloda': '!колода',
    'колода': '!колода',
    'deck': '!deck',
    'info': '!инфо',
    'инфо': '!инфо',
    'promo': '!промокоды',
    'promocodes': '!промокоды',
    'промокоды': '!промокоды',
    'промо': '!промо',
    'top': '!топ',
    'топ': '!топ',
    'contest': '!конкурс',
    'конкурс': '!конкурс',
    'cache': '!кэш',
    'кэш': '!кэш',
}

def normalize_telegram_text(text):
    text = (text or '').strip()
    if not text.startswith('/'):
        return text
    first, *rest = text.split(None, 1)
    cmd = first[1:]
    if '@' in cmd:
        cmd = cmd.split('@', 1)[0]
    mapped = TG_SLASH_COMMANDS.get(cmd.lower())
    if not mapped:
        return text
    arg = rest[0] if rest else ''
    return (mapped + (' ' + arg if arg else '')).strip()

def moscow_now():
    return datetime.datetime.utcnow() + MOSCOW_OFFSET
# ====================================================

RULES = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'j', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'h', 'ц': 'cz', 'ч': 'ch', 'ш': 'sh', 'щ': 'shh',
    'ы': 'y', 'э': 'e', 'ю': 'yu', 'я': 'ya', 'ь': '', 'ъ': ''
}

API_ELEMENT_MAP = {
    'forest': 'les', 'steppe': 'stepi', 'mountains': 'gory', 'mountain': 'gory',
    'swamp': 'boloto', 'darkness': 'tma', 'dark': 'tma',
    'nejtraly': 'nejtraly', 'neutral': 'nejtraly',
    'лес': 'les', 'степи': 'stepi', 'степь': 'stepi', 'горы': 'gory',
    'болото': 'boloto', 'тьма': 'tma', 'нейтральные': 'nejtraly', 'нейтрал': 'nejtraly',
}

BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36',
    'Accept': 'application/json',
    'Accept-Language': 'ru-RU,ru;q=0.9',
}

# Официальный бинарный формат колоды BHD1 (как decodeDeck в dekbilder)
BH_SIGNATURE = b'BHD1'
BH_ID_HIGH = 0x08005000
PUBLIC_DECKS_URL = "https://ep-ccg.ru/wp-json/berserk/v1/decks/public"
BERSERK_DATA_URL = "https://ep-ccg.ru/wp-json/berserk/v1/data"
BERSERK_MAPPINGS_URL = "https://ep-ccg.ru/wp-json/berserk/v1/mappings"
DECK_VIEW_URL = "https://ep-ccg.ru/koloda/?deck_id={}"
PUBLIC_DECKS_TTL = 5 * 60  # кэш публичных колод, сек
GAME_DB_TTL = 30 * 60      # кэш базы карт/героев, сек

ATTACHMENT_CACHE = {}
CARD_IMAGE_CACHE = {}
CARD_JPEG_CACHE = {}
CARD_META_CACHE = {}
DECK_JPEG_CACHE = {}
DECK_ATTACHMENT_CACHE = {}
IMAGE_URL_CACHE = {}
SITE_FILES_INDEX = []
INDEX_LOCK = threading.Lock()
CACHE_LOCK = threading.Lock()
USER_NAME_CACHE = {}
_TITLE_CATALOG = []
_TITLE_CATALOG_LOCK = threading.Lock()

CACHE_DIR = os.environ.get("BOT_CACHE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bot_cache"))
CARD_IMAGE_CACHE_MAX = 250
IMAGE_URL_CACHE_MAX = 180
DECK_JPEG_CACHE_MAX = 40

HTTP_TIMEOUT = 8
HTTP_RETRIES = 2
IMAGE_CACHE_CHECK_SEC = 24 * 3600
GAME_DB_DISK = os.path.join(CACHE_DIR, "game_data.json")
MAPPINGS_DISK = os.path.join(CACHE_DIR, "mappings.json")
PUBLIC_DECKS_DISK = os.path.join(CACHE_DIR, "public_decks.json")
_DISK_BOOTSTRAPPED = False

def http_get(url, retries=None, **kwargs):
    """GET с коротким таймаутом и парой быстрых повторов."""
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    kwargs.setdefault("headers", BROWSER_HEADERS)
    attempts = HTTP_RETRIES if retries is None else int(retries)
    last_err = None
    for i in range(max(0, attempts) + 1):
        try:
            return requests.get(url, **kwargs)
        except Exception as e:
            last_err = e
            if i < attempts:
                time.sleep(0.35 * (i + 1))
    raise last_err

def _json_disk_path_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)

def _json_disk_path_read(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def disk_cache_meta_path(kind, key):
    return _cache_path(kind, key) + ".meta"

def disk_cache_put_with_meta(kind, key, data, url="", headers=None):
    disk_cache_put(kind, key, data)
    headers = headers or {}
    meta = {
        "url": url or str(key),
        "etag": headers.get("ETag") or headers.get("etag") or "",
        "length": len(data or b""),
        "saved_at": time.time(),
    }
    try:
        with open(disk_cache_meta_path(kind, key), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
    except Exception:
        pass


def _cache_path(kind, key):
    digest = hashlib.sha1(str(key).encode("utf-8")).hexdigest()
    folder = os.path.join(CACHE_DIR, kind)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, digest)

def disk_cache_get(kind, key):
    path = _cache_path(kind, key)
    try:
        if os.path.isfile(path):
            with open(path, "rb") as f:
                data = f.read()
            return data or None
    except Exception:
        return None
    return None

def disk_cache_put(kind, key, data):
    if not data:
        return
    path = _cache_path(kind, key)
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[DISK CACHE ERROR] {kind}: {e}", flush=True)

def clear_image_caches(reason="manual"):
    """Сброс картинок/вложений после баланс-патча. Базу карт на диске оставляем."""
    with CACHE_LOCK:
        ATTACHMENT_CACHE.clear()
        CARD_IMAGE_CACHE.clear()
        CARD_JPEG_CACHE.clear()
        CARD_META_CACHE.clear()
        DECK_JPEG_CACHE.clear()
        DECK_ATTACHMENT_CACHE.clear()
        IMAGE_URL_CACHE.clear()
    for kind in ("card", "jpeg", "img", "deck"):
        folder = os.path.join(CACHE_DIR, kind)
        try:
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)
        except Exception as e:
            print(f"[CACHE CLEAR ERROR] {kind}: {e}", flush=True)
    print(f"[CACHE] изображения сброшены ({reason})", flush=True)

def _cache_put_limited(cache, key, value, limit):
    cache[key] = value
    extra = len(cache) - int(limit)
    if extra > 0:
        for old in list(cache.keys())[:extra]:
            cache.pop(old, None)


# Ожидание выбора карты номером после нечёткого поиска: "peer:user" -> {command, titles, query, expires_at}
PENDING_CARD_CHOICES = {}
PENDING_CHOICE_TTL = 120
_pending_choice_lock = threading.Lock()

_GAME_DB = {
    'heroes': {},      # primary game_id -> hero
    'cards': {},       # primary game_id -> card
    'by_title': {},    # title.lower() -> entity
    'by_norm': {},     # normalize_card_query(title) -> entity
    'by_wp_id': {},    # str(wp_id) -> entity
    'lookup': {},      # любой ключ (hex/LE/crc32/slug/id) -> entity
    'loaded_at': 0,
}
_PUBLIC_DECKS_CACHE = {'items': [], 'loaded_at': 0}
_GAME_DB_LOCK = threading.Lock()
_PUBLIC_DECKS_LOCK = threading.Lock()
_GAME_DB_REFRESHING = False
_PUBLIC_DECKS_REFRESHING = False
_GAME_DB_REFRESH_LOCK = threading.Lock()
_PUBLIC_DECKS_REFRESH_LOCK = threading.Lock()
_GAME_DB_LOAD_LOCK = threading.Lock()
_ELEMENT_CACHE_SAVED_AT = 0

# ==================== КЭШ И СОСТОЯНИЕ ====================

def load_json(filename, default):
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            return json.load(f)
    except:
        return default

def save_json(filename, data):
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[SAVE ERROR] {filename}: {e}", flush=True)

# ==================== ОБЛАЧНОЕ СОСТОЯНИЕ (GitHub Gist + local bot_data.json) ====================

_state_lock = threading.Lock()
_gist_sync_lock = threading.Lock()
_gist_dirty = False
_gist_last_push = 0.0
_gist_worker_started = False
_BOT_STATE_SOURCE = 'empty'

def _normalize_contest_chats(raw):
    """Список чатов конкурса → уникальные ключи vk:<id> / tg:<id>."""
    out, seen = [], set()
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        cid = to_chat_key(item)
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append(cid)
    return out

def _normalize_info_links(raw):
    """Список полезных ссылок: [{title, url}, ...]."""
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, dict):
            title = str(item.get('title') or item.get('name') or '').strip()
            url = str(item.get('url') or item.get('link') or '').strip()
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            title, url = str(item[0]).strip(), str(item[1]).strip()
        elif isinstance(item, str) and '|' in item:
            title, url = [x.strip() for x in item.split('|', 1)]
        else:
            continue
        if title and url:
            out.append({'title': title, 'url': url})
    return out

def _normalize_promocodes(raw):
    """Список промокодов: [{text}, ...]."""
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, dict):
            text = str(item.get('text') or item.get('code') or '').strip()
        else:
            text = str(item or '').strip()
        if text:
            out.append({'text': text})
    return out

def _normalize_bot_state(data):
    """Единая схема: scores, state, meta, contest_chats, info_links, promocodes."""
    if not isinstance(data, dict):
        data = {}
    return {
        'scores': _migrate_chat_map(data.get('scores') if isinstance(data.get('scores'), dict) else {}),
        'state': _migrate_chat_map(data.get('state') if isinstance(data.get('state'), dict) else {}),
        'meta': data.get('meta') if isinstance(data.get('meta'), dict) else {},
        'contest_chats': _normalize_contest_chats(
            data.get('contest_chats', data.get('chats'))
        ),
        'info_links': _normalize_info_links(data.get('info_links')),
        'promocodes': _normalize_promocodes(data.get('promocodes')),
        'updated_at': data.get('updated_at') or moscow_now().isoformat(),
    }

def _snapshot_bot_state():
    return _normalize_bot_state({
        'scores': CHAT_SCORES,
        'state': CONTEST_STATE,
        'meta': CONTEST_META,
        'contest_chats': CONTEST_CHATS,
        'info_links': INFO_LINKS,
        'promocodes': PROMOCODES,
        'updated_at': moscow_now().isoformat(),
    })

def _gist_headers():
    return {
        'Authorization': f'token {GITHUB_TOKEN}',
        'Accept': 'application/vnd.github.v3+json',
        'Content-Type': 'application/json',
        'User-Agent': 'CardHeroConnect-VK-Bot',
    }

def _gist_api_url():
    # Корректный REST endpoint GitHub Gist API (не github.com/{id})
    return f'https://api.github.com/gists/{GIST_ID}'

def _fetch_state_from_gist():
    """GET gist → содержимое files[bot_data.json]."""
    if not (GITHUB_TOKEN and GIST_ID):
        return None
    try:
        res = requests.get(
            _gist_api_url(),
            headers=_gist_headers(),
            timeout=GIST_HTTP_TIMEOUT,
        )
        if res.status_code != 200:
            print(f"[GIST LOAD] HTTP {res.status_code}: {res.text[:200]}", flush=True)
            return None
        files = (res.json() or {}).get('files') or {}
        node = files.get(GIST_FILENAME) or {}
        content = node.get('content')
        if not content:
            # иногда большой файл отдаётся только по raw_url
            raw_url = node.get('raw_url')
            if raw_url:
                raw = requests.get(raw_url, headers=_gist_headers(), timeout=GIST_HTTP_TIMEOUT)
                if raw.status_code == 200 and raw.text:
                    content = raw.text
        if not content:
            print("[GIST LOAD] bot_data.json пуст или отсутствует в Gist", flush=True)
            return None
        data = json.loads(content)
        print("[GIST LOAD] Состояние загружено из GitHub Gist", flush=True)
        return _normalize_bot_state(data)
    except Exception as e:
        print(f"[GIST LOAD ERROR] {e}", flush=True)
        return None

def _push_state_to_gist(snapshot):
    """PATCH gist: обновляет files.bot_data.json."""
    if not (GITHUB_TOKEN and GIST_ID):
        return False
    try:
        payload = {
            'files': {
                GIST_FILENAME: {
                    'content': json.dumps(snapshot, ensure_ascii=False, indent=2),
                }
            }
        }
        res = requests.patch(
            _gist_api_url(),
            headers=_gist_headers(),
            json=payload,
            timeout=GIST_HTTP_TIMEOUT,
        )
        if res.status_code in (200, 201):
            print(f"[GIST SAVE] Синхронизировано ({snapshot.get('updated_at')})", flush=True)
            return True
        print(f"[GIST SAVE] HTTP {res.status_code}: {res.text[:240]}", flush=True)
        return False
    except Exception as e:
        print(f"[GIST SAVE ERROR] {e}", flush=True)
        return False

def _gist_flusher_loop():
    """Фоновая отправка в Gist с дебаунсом — не блокирует LongPoll."""
    global _gist_dirty, _gist_last_push
    while True:
        time.sleep(1.0)
        with _gist_sync_lock:
            if not _gist_dirty:
                continue
            if time.time() - _gist_last_push < GIST_DEBOUNCE_SEC:
                continue
            _gist_dirty = False
        try:
            with _state_lock:
                snap = _snapshot_bot_state()
            ok = _push_state_to_gist(snap)
            with _gist_sync_lock:
                _gist_last_push = time.time()
                if not ok:
                    # повторим позже
                    _gist_dirty = True
        except Exception as e:
            print(f"[GIST FLUSHER ERROR] {e}", flush=True)
            with _gist_sync_lock:
                _gist_dirty = True

def ensure_gist_worker():
    global _gist_worker_started
    if _gist_worker_started:
        return
    if not (GITHUB_TOKEN and GIST_ID):
        return
    t = threading.Thread(target=_gist_flusher_loop, name='gist-flusher', daemon=True)
    t.start()
    _gist_worker_started = True
    print("[GIST] Фоновая синхронизация запущена", flush=True)

def load_bot_state():
    """
    Приоритет:
    1) GitHub Gist (если заданы GITHUB_TOKEN + GIST_ID)
    2) локальный bot_data.json
    3) legacy contests.json / отдельные файлы
    """
    global _BOT_STATE_SOURCE
    data = None
    source = 'empty'

    if GITHUB_TOKEN and GIST_ID:
        data = _fetch_state_from_gist()
        if data:
            source = 'gist'

    if data is None:
        local = load_json(BOT_DATA_FILE, None)
        if isinstance(local, dict) and (local.get('scores') is not None or local.get('state') is not None):
            data = _normalize_bot_state(local)
            source = 'local_bot_data'

    if data is None:
        legacy = load_json(CONTESTS_FILE, None)
        if isinstance(legacy, dict) and ('state' in legacy or 'scores' in legacy or 'meta' in legacy):
            data = _normalize_bot_state(legacy)
            source = 'legacy_contests'
        else:
            data = _normalize_bot_state({
                'state': load_json(CONTEST_FILE, {}),
                'scores': load_json(SCORES_FILE, {}),
                'meta': {},
            })
            source = 'legacy_split'

    _BOT_STATE_SOURCE = source
    print(
        f"[BOT STATE] source={source}; scores={len(data['scores'])}, "
        f"quizzes={len(data['state'])}, chats={len(data.get('contest_chats') or [])}, "
        f"meta_keys={list(data['meta'].keys())}",
        flush=True,
    )
    return data

def save_bot_state(sync_gist=True, flush_now=False):
    """
    Пишет локальный bot_data.json сразу; Gist обновляет в фоне (debounce)
    или немедленно при flush_now=True (вкл/выкл конкурса).
    Не бросает исключения наружу — сбои сети не роняют LongPoll.
    """
    global _gist_dirty, _gist_last_push
    try:
        with _state_lock:
            snap = _snapshot_bot_state()
        save_json(BOT_DATA_FILE, snap)
        # Дублируем legacy-файлы для совместимости
        save_json(CONTESTS_FILE, {
            'state': snap['state'],
            'scores': snap['scores'],
            'meta': snap['meta'],
            'contest_chats': snap['contest_chats'],
        })
        save_json(CONTEST_CHATS_FILE, snap['contest_chats'])
        if sync_gist and GITHUB_TOKEN and GIST_ID:
            if flush_now:
                ok = _push_state_to_gist(snap)
                with _gist_sync_lock:
                    _gist_last_push = time.time()
                    if not ok:
                        _gist_dirty = True
                        ensure_gist_worker()
            else:
                ensure_gist_worker()
                with _gist_sync_lock:
                    _gist_dirty = True
    except Exception as e:
        print(f"[BOT STATE SAVE ERROR] {e}", flush=True)

def load_contests():
    """Совместимость: загружает единое состояние бота."""
    return load_bot_state()

def save_contests():
    """Совместимость: любое изменение прогресса → локально + Gist."""
    save_bot_state(sync_gist=True)

ELEMENT_CACHE  = load_json(ELEMENT_CACHE_FILE, {})
_contests_data = load_bot_state()
CHAT_SCORES    = _contests_data['scores']
CONTEST_STATE  = _contests_data['state']
CONTEST_META   = _contests_data.get('meta') or {}
INFO_LINKS     = list(_contests_data.get('info_links') or [])
PROMOCODES     = list(_contests_data.get('promocodes') or [])
# Чаты конкурса: приоритет Gist/bot_data → legacy contest_chats.json → env (только дополняет)
CONTEST_CHATS  = _normalize_contest_chats(_contests_data.get('contest_chats') or [])
if not CONTEST_CHATS:
    CONTEST_CHATS = _normalize_contest_chats(load_json(CONTEST_CHATS_FILE, []))
CLUE_INDEX     = load_json(CLUE_INDEX_FILE, {"index": 0})

# env CONTEST_CHATS=id1,id2 или vk:id / tg:id — только ДОБАВЛЯЕТ чаты
_env_chats = os.environ.get("CONTEST_CHATS", "")
if _env_chats:
    for c in _env_chats.split(","):
        cid = to_chat_key(c.strip())
        if cid and cid not in CONTEST_CHATS:
            CONTEST_CHATS.append(cid)

# Локальный кэш всегда; в Gist на старте пушим миграцию / актуальный список чатов
save_bot_state(sync_gist=False)
if _BOT_STATE_SOURCE.startswith('legacy') or _BOT_STATE_SOURCE == 'local_bot_data':
    if GITHUB_TOKEN and GIST_ID and (CHAT_SCORES or CONTEST_STATE or CONTEST_META or CONTEST_CHATS):
        save_bot_state(sync_gist=True)
elif _BOT_STATE_SOURCE == 'gist' and CONTEST_CHATS:
    # Список из облака уже загружен — планировщик подхватит его как есть
    pass
ensure_gist_worker()

print(
    f"[CACHE] Стихий: {len(ELEMENT_CACHE)}, Чатов в конкурсе: {len(CONTEST_CHATS)}, "
    f"инфо={len(INFO_LINKS)}, промо={len(PROMOCODES)} (source={_BOT_STATE_SOURCE})",
    flush=True,
)

# ==================== ИНДЕКС САЙТА ====================

def update_site_files_index():
    global SITE_FILES_INDEX
    try:
        res = requests.get("https://ep-ccg.ru", headers=BROWSER_HEADERS, timeout=10)
        if res.status_code == 200:
            links = re.findall(r'(?:href|src|data-src|data-lazy-src)__?="([^"]+\.webp)"', res.text, re.IGNORECASE)
            found = list(set([l.split('/')[-1] for l in links]))
            if found:
                with INDEX_LOCK:
                    SITE_FILES_INDEX = found
                print(f"Индекс обновлён! Карт: {len(SITE_FILES_INDEX)}", flush=True)
    except Exception as e:
        print(f"Ошибка индекса: {e}", flush=True)

def get_smart_filename(target_filename):
    if not SITE_FILES_INDEX:
        return target_filename
    matches = difflib.get_close_matches(target_filename, SITE_FILES_INDEX, n=1, cutoff=0.75)
    return matches[0] if matches else target_filename

def to_lat(text):
    cleaned = text.replace(" ", "-").replace("_", "-")
    return "".join(RULES.get(c, c) for c in cleaned)

def normalize_card_query(text):
    """Нормализация запроса/имени карты для нечёткого поиска."""
    t = (text or '').strip().lower().replace('ё', 'е')
    t = re.sub(r'[«»\"\'`.,!?;:()\[\]{}]', ' ', t)
    t = re.sub(r'[\s\-_/]+', ' ', t).strip()
    return t

def _rebuild_title_catalog(db=None):
    """Пересобирает кэш названий после загрузки игровой базы."""
    global _TITLE_CATALOG
    db = db or _GAME_DB
    titles = set()
    for bucket in (
        (db.get('by_title') or {}).values(),
        (db.get('heroes') or {}).values(),
        (db.get('cards') or {}).values(),
    ):
        for ent in bucket:
            title = str((ent or {}).get('title') or '').strip()
            if title:
                titles.add(title)
    catalog = sorted(titles)
    with _TITLE_CATALOG_LOCK:
        _TITLE_CATALOG = catalog
    return catalog

def get_card_title_catalog():
    """Каталог названий карт/героев из локальной базы ep-ccg."""
    with _TITLE_CATALOG_LOCK:
        if _TITLE_CATALOG:
            return list(_TITLE_CATALOG)
    try:
        db = ensure_game_db()
    except Exception:
        return []
    return _rebuild_title_catalog(db)

def _title_contains_query(query, title):
    """
    Запрос реально присутствует в названии:
    — целое слово / начало слова (≥3 букв);
    — или подстрока целиком в названии (≥3 букв).
    Короткие запросы (1–2 буквы) — только точное слово.
    """
    q = normalize_card_query(query)
    t = normalize_card_query(title)
    if not q or not t:
        return False
    tokens = t.split()
    if q in tokens:
        return True
    if len(q) < 3:
        return False
    if q in t:
        return True
    # префикс слова: «гном» → «Гном-стрелок», но не «кот» → «Кощей»
    min_prefix = min(3, len(q))
    return any(len(tok) >= len(q) and tok.startswith(q) and len(q) >= min_prefix for tok in tokens)

def _levenshtein(a, b, max_dist=3):
    """Расстояние Левенштейна с ранним выходом, если > max_dist."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    prev = list(range(la + 1))
    for i, cb in enumerate(b, 1):
        cur = [i] + [0] * la
        row_min = cur[0]
        for j, ca in enumerate(a, 1):
            ins = cur[j - 1] + 1
            delete = prev[j] + 1
            sub = prev[j - 1] + (0 if ca == cb else 1)
            cur[j] = min(ins, delete, sub)
            if cur[j] < row_min:
                row_min = cur[j]
        if row_min > max_dist:
            return max_dist + 1
        prev = cur
    return prev[la]

def _typo_max_dist(query):
    """Допустимая опечатка: 2 буквы для коротких, 3 для длинных запросов."""
    n = len(query or '')
    if n < 3:
        return 0
    if n <= 5:
        return 2
    return 3

def _typo_distance(query, title):
    """
    Мин. расстояние опечатки запроса к названию / его словам.
    0 = точное совпадение куска; None = слишком далеко.
    """
    q = normalize_card_query(query)
    t = normalize_card_query(title)
    if not q or not t:
        return None
    max_d = _typo_max_dist(q)
    if max_d <= 0:
        return 0 if q == t else None

    candidates = [t, t.replace(' ', '')]
    candidates.extend(t.split())
    best = None
    for cand in candidates:
        if not cand:
            continue
        if abs(len(cand) - len(q)) > max_d:
            continue
        # не сравниваем короткое слово с сильно более длинным токеном без порога длины
        if len(cand) >= len(q) + max_d + 1:
            continue
        d = _levenshtein(q, cand, max_dist=max_d)
        if d > max_d:
            continue
        if best is None or d < best:
            best = d
            if best == 0:
                return 0
    return best

def score_card_name(query, title):
    """
    Оценка похожести только по вхождению / опечатке 2–3 буквы.
    1.0 exact, ~0.9 substring, 0.7–0.85 typo, иначе 0.
    """
    q = normalize_card_query(query)
    t = normalize_card_query(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    if _title_contains_query(q, title):
        # чем ближе длина — тем выше
        frac = len(q) / max(len(t), 1)
        return 0.88 + 0.1 * min(frac, 1.0)
    dist = _typo_distance(q, title)
    if dist is None or dist <= 0:
        return 0.0
    max_d = _typo_max_dist(q)
    # 1 буква → ~0.85, max_d букв → ~0.70
    return 0.85 - 0.15 * ((dist - 1) / max(max_d, 1))

def fuzzy_find_cards(query, limit=8, min_score=0.70):
    """Топ карт: только вхождение слова или опечатка 2–3 буквы."""
    q = normalize_card_query(query)
    if not q:
        return []
    scored = []
    for title in get_card_title_catalog():
        s = score_card_name(q, title)
        if s >= min_score:
            scored.append((s, title))
    scored.sort(key=lambda x: (-x[0], len(x[1]), x[1]))
    out, seen = [], set()
    for s, title in scored:
        key = normalize_card_query(title)
        if key in seen:
            continue
        seen.add(key)
        out.append({'title': title, 'score': round(s, 3)})
        if len(out) >= limit:
            break
    return out

def resolve_card_query(query):
    """
    Нечёткий резолв имени карты.
    Варианты только если:
      — слово/часть есть в нескольких названиях, или
      — опечатка на 2–3 буквы.
    Возвращает:
      ('exact', 'Имя')
      ('choices', ['Имя1', 'Имя2', ...])
      ('none', ['Похожее1', ...])  # только близкие опечатки, иначе []
    """
    qn = normalize_card_query(query)
    if not qn:
        return 'none', []

    catalog = get_card_title_catalog()

    # 1) Точное имя
    for title in catalog:
        if normalize_card_query(title) == qn:
            return 'exact', title

    # 2) Запрос присутствует в названиях (гном, лучник, кощей…)
    substr_hits = []
    seen = set()
    for title in catalog:
        if not _title_contains_query(qn, title):
            continue
        key = normalize_card_query(title)
        if key in seen:
            continue
        seen.add(key)
        substr_hits.append(title)
    substr_hits.sort(key=lambda t: (normalize_card_query(t).find(qn), len(t), t))

    if len(substr_hits) >= 2:
        return 'choices', substr_hits[:12]
    if len(substr_hits) == 1:
        return 'exact', substr_hits[0]

    # 3) Опечатки 2–3 буквы (без широкого fuzzy)
    typos = []
    seen = set()
    for title in catalog:
        dist = _typo_distance(qn, title)
        if dist is None or dist <= 0:
            continue
        key = normalize_card_query(title)
        if key in seen:
            continue
        seen.add(key)
        typos.append((dist, title))
    typos.sort(key=lambda x: (x[0], len(x[1]), x[1]))

    if not typos:
        return 'none', []

    best_d = typos[0][0]
    same = [t for d, t in typos if d == best_d]
    if len(same) == 1 and best_d <= 2:
        return 'exact', same[0]
    # несколько одинаково близких или правка на 3 буквы — дать выбрать
    return 'choices', [t for _, t in typos[:8]]

def _pending_choice_key(peer_id, user_id):
    return f"{peer_id}:{user_id or 0}"

def set_pending_card_choice(peer_id, user_id, command, titles, query=''):
    key = _pending_choice_key(peer_id, user_id)
    with _pending_choice_lock:
        PENDING_CARD_CHOICES[key] = {
            'command': command,
            'titles': list(titles),
            'query': query or '',
            'expires_at': time.time() + PENDING_CHOICE_TTL,
        }

def clear_pending_card_choice(peer_id, user_id):
    with _pending_choice_lock:
        PENDING_CARD_CHOICES.pop(_pending_choice_key(peer_id, user_id), None)

def get_pending_card_choice(peer_id, user_id):
    key = _pending_choice_key(peer_id, user_id)
    with _pending_choice_lock:
        data = PENDING_CARD_CHOICES.get(key)
        if not data:
            return None
        if time.time() > float(data.get('expires_at') or 0):
            PENDING_CARD_CHOICES.pop(key, None)
            return None
        return dict(data)

def send_resolved_card(vk_session, peer_id, chosen_command, card_name_ru, card_query=None):
    """Отправляет картинку карты по уже выбранному имени."""
    card_query = card_query or card_name_ru
    card_name_norm = normalize_card_query(card_name_ru)
    query_norm = normalize_card_query(card_query)
    cache_key = f"{chosen_command}_{card_name_norm}"
    cache_key_query = f"{chosen_command}_{query_norm}"
    game_title = "Берсерк Герои"
    response_msg = f"🃏 [{game_title}] Карта: {card_name_ru}\n\nБаза карт: ep-ccg.ru"
    if query_norm != card_name_norm:
        response_msg = (
            f"🃏 [{game_title}] Карта: {card_name_ru}\n"
            f"(по запросу «{card_query}»)\n\nБаза карт: ep-ccg.ru"
        )

    cached = ATTACHMENT_CACHE.get(cache_key) or ATTACHMENT_CACHE.get(cache_key_query)
    if cached and chat_platform(peer_id) == 'vk':
        vk_session.method('messages.send', {
            'peer_id': peer_id, 'message': response_msg,
            'attachment': cached, 'random_id': rnd_id()
        })
        return True

    jpeg_key = card_name_norm
    with CACHE_LOCK:
        card_jpeg = CARD_JPEG_CACHE.get(jpeg_key)
    if not card_jpeg:
        card_jpeg = disk_cache_get('jpeg', jpeg_key)
        if card_jpeg:
            with CACHE_LOCK:
                CARD_JPEG_CACHE[jpeg_key] = card_jpeg

    photo_content = None
    full_filename = "api"
    if not card_jpeg:
        try:
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': f"🔎 Ищу карту «{card_name_ru}»…",
                'random_id': rnd_id(),
            })
        except Exception:
            pass
        photo_content, _ = download_card_image_fast(card_name_ru)
        if not photo_content:
            ent = _lookup_game_card_by_title(card_name_ru)
            has_db_image = bool(ent and str(ent.get('image') or '').strip())
            if not has_db_image:
                cleaned_text = card_name_norm.replace(" ", "-")
                card_name_lat = to_lat(cleaned_text)
                prefix = "bgo-"
                ideal_filename = prefix + card_name_lat + ".webp"
                headers = {'User-Agent': 'Mozilla/5.0'}
                photo_content = _try_fetch_filename(ideal_filename, headers)
                if not photo_content:
                    smart_filename = get_smart_filename(ideal_filename)
                    if smart_filename != ideal_filename:
                        photo_content = _try_fetch_filename(smart_filename, headers)
                    full_filename = smart_filename
                else:
                    full_filename = ideal_filename

    if card_jpeg or photo_content:
        try:
            if not card_jpeg:
                card_jpeg = prepare_card_square_jpeg(photo_content)
                with CACHE_LOCK:
                    CARD_JPEG_CACHE[jpeg_key] = card_jpeg
                disk_cache_put('jpeg', jpeg_key, card_jpeg)
            if chat_platform(peer_id) == 'tg':
                bot_send(peer_id, response_msg, photo_bytes=card_jpeg, filename='card.jpg')
                return True
            attachment = upload_and_get_attachment(vk_session, card_jpeg, 'card.jpg', peer_id)
            ATTACHMENT_CACHE[cache_key] = attachment
            ATTACHMENT_CACHE[cache_key_query] = attachment
            vk_session.method('messages.send', {
                'peer_id': peer_id, 'message': response_msg,
                'attachment': attachment, 'random_id': rnd_id()
            })
            return True
        except Exception as e:
            print(f"[CARD ERROR] {e}", flush=True)
            traceback.print_exc()
            vk_session.method('messages.send', {
                'peer_id': peer_id, 'message': f"Ошибка: {e}", 'random_id': rnd_id()
            })
            return False

    alts = fuzzy_find_cards(card_query, limit=4, min_score=0.70)
    msg = f"Карта «{card_name_ru}» найдена в базе, но изображение недоступно ({full_filename})."
    other = [a['title'] for a in alts if normalize_card_query(a['title']) != card_name_norm]
    if other:
        msg += "\n\nДругие похожие:\n" + "\n".join(f"• {t}" for t in other[:3])
    vk_session.method('messages.send', {
        'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()
    })
    return False

def try_handle_card_choice_reply(vk_session, peer_id, user_id, text_clean):
    """
    Если пользователь ответил числом 1..N на список вариантов — отправить карту.
    Возвращает: False | 'handled' | 'sent' (карта успешно отправлена).
    """
    if not re.fullmatch(r'[1-9]', (text_clean or '').strip()):
        return False
    pending = get_pending_card_choice(peer_id, user_id)
    if not pending:
        return False
    idx = int(text_clean.strip()) - 1
    titles = pending.get('titles') or []
    if idx < 0 or idx >= len(titles):
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': f"Выберите номер от 1 до {len(titles)}.",
            'random_id': rnd_id(),
        })
        return 'handled'
    title = titles[idx]
    command = pending.get('command') or "!бго"
    query = pending.get('query') or title
    clear_pending_card_choice(peer_id, user_id)
    ok = send_resolved_card(vk_session, peer_id, command, title, card_query=query)
    return 'sent' if ok else 'handled'

# ==================== API-ПОИСК КАРТЫ ====================

def resolve_card_meta(card_name_ru):
    key = card_name_ru.strip().lower()
    with CACHE_LOCK:
        if key in CARD_META_CACHE:
            return CARD_META_CACHE[key]

    def _extract_card(card):
        element_key = 'nejtraly'
        for cls in card.get('class_list', []):
            m = re.match(r'mmf_element-(\w+)', cls)
            if m:
                element_key = API_ELEMENT_MAP.get(m.group(1), 'nejtraly')
                break
        slug = card.get('slug', to_lat(key))
        media_id = card.get('featured_media')
        return (slug, media_id, element_key)

    # 1. Поиск по slug — точное совпадение (надёжнее для новых карт)
    slug_candidate = to_lat(key)
    try:
        res = http_get(
            "https://ep-ccg.ru/wp-json/wp/v2/mmf_card",
            params={'slug': slug_candidate, '_fields': 'id,featured_media,title,class_list,slug'},
            headers=BROWSER_HEADERS, timeout=7
        )
        if res.status_code == 200 and res.text.strip():
            data = res.json()
            if data and isinstance(data, list) and len(data) > 0:
                result = _extract_card(data[0])
                with CACHE_LOCK:
                    CARD_META_CACHE[key] = result
                ELEMENT_CACHE[result[0]] = result[2]
                maybe_save_element_cache()
                return result
    except Exception as e:
        print(f"[META SLUG ERROR] {card_name_ru}: {e}", flush=True)

    # 2. Полнотекстовый поиск с увеличенным лимитом
    try:
        res = http_get(
            "https://ep-ccg.ru/wp-json/wp/v2/mmf_card",
            params={'search': card_name_ru, 'per_page': 50, '_fields': 'id,featured_media,title,class_list,slug'},
            headers=BROWSER_HEADERS, timeout=7
        )
        if res.status_code != 200 or not res.text.strip():
            return None
        data = res.json()
        if not data or not isinstance(data, list) or len(data) == 0:
            return None
        target = key
        card = None
        for c in data:
            if c.get('title', {}).get('rendered', '').strip().lower() == target:
                card = c
                break
        if not card:
            card = data[0]
        result = _extract_card(card)
        with CACHE_LOCK:
            CARD_META_CACHE[key] = result
        ELEMENT_CACHE[result[0]] = result[2]
        maybe_save_element_cache()
        return result
    except Exception as e:
        print(f"[META ERROR] {card_name_ru}: {e}", flush=True)
    return None

def maybe_save_element_cache():
    global _ELEMENT_CACHE_SAVED_AT
    now = time.time()
    if now - float(_ELEMENT_CACHE_SAVED_AT or 0) < 30:
        return
    _ELEMENT_CACHE_SAVED_AT = now
    save_json(ELEMENT_CACHE_FILE, ELEMENT_CACHE)

def _remember_card_image(key, img, element_key):
    result = (img, element_key or 'nejtraly')
    with CACHE_LOCK:
        _cache_put_limited(CARD_IMAGE_CACHE, key, result, CARD_IMAGE_CACHE_MAX)
    disk_cache_put('card', key, img)
    return result

def _download_game_db_image(card_name_ru):
    """
    Картинка из berserk/v1/data (основной быстрый путь).
    Возвращает (bytes, element_key) или (None, None).
    """
    ent = _lookup_game_card_by_title(card_name_ru)
    if not ent:
        return None, None
    image_url = str(ent.get('image') or '').strip()
    if not image_url:
        return None, None
    img = download_image_url(image_url)
    if not img:
        return None, None
    element_key = _element_from_list(ent.get('elements')) or 'nejtraly'
    return img, element_key

def download_card_image_fast(card_name_ru):
    key = card_name_ru.strip().lower()
    with CACHE_LOCK:
        if key in CARD_IMAGE_CACHE:
            return CARD_IMAGE_CACHE[key]
    disk = disk_cache_get('card', key)
    if disk:
        return _remember_card_image(key, disk, 'nejtraly')

    # Сначала игровая база: один URL, без WP slug/search/media
    img, elem = _download_game_db_image(card_name_ru)
    if img:
        return _remember_card_image(key, img, elem)

    # Если URL в базе есть, но сайт не ответил — не тратим время на длинный fallback
    ent = _lookup_game_card_by_title(card_name_ru)
    if ent and str(ent.get('image') or '').strip():
        return None, _element_from_list(ent.get('elements')) or 'nejtraly'

    element_key = None
    meta = resolve_card_meta(card_name_ru)
    if meta:
        slug, media_id, element_key = meta
        if media_id:
            try:
                media_res = http_get(
                    f"https://ep-ccg.ru/wp-json/wp/v2/media/{media_id}",
                    params={'_fields': 'source_url'}, headers=BROWSER_HEADERS, timeout=7,
                )
                if media_res.status_code == 200:
                    image_url = media_res.json().get('source_url')
                    img_bytes = download_image_url(image_url) if image_url else None
                    if img_bytes:
                        return _remember_card_image(key, img_bytes, element_key)
            except Exception as e:
                print(f"[IMG DOWNLOAD ERROR] {card_name_ru}: {e}", flush=True)
    return None, element_key

# ==================== СТИХИЯ КАРТЫ ====================

def get_card_element(card_name_ru):
    slug = to_lat(card_name_ru.strip().lower())
    if slug in ELEMENT_CACHE:
        return ELEMENT_CACHE[slug]
    meta = resolve_card_meta(card_name_ru)
    if meta:
        return meta[2]
    if slug not in ELEMENT_CACHE:
        ELEMENT_CACHE[slug] = 'nejtraly'
    return ELEMENT_CACHE[slug]

# ==================== ЗАГРУЗКА КАРТ (FALLBACK) ====================

POSSIBLE_PATHS = [
    "wp-content/uploads/2026/08/", "wp-content/uploads/2026/07/",
    "wp-content/uploads/2026/06/", "wp-content/uploads/2026/05/",
    "wp-content/uploads/", "wp-content/uploads/2024/06/", "wp-content/uploads/2024/05/",
]

def fetch_photo(path, full_filename, headers):
    photo_url = urljoin("https://ep-ccg.ru", f"{path.strip('/')}/{full_filename}")
    try:
        res = http_get(photo_url, headers=headers, timeout=4, retries=0)
        if res.status_code == 200:
            return res.content
    except:
        pass
    return None

def _try_fetch_filename(filename, headers):
    with ThreadPoolExecutor(max_workers=len(POSSIBLE_PATHS)) as executor:
        futures = [executor.submit(fetch_photo, path, filename, headers) for path in POSSIBLE_PATHS]
        for future in as_completed(futures):
            content = future.result()
            if content:
                return content
    return None

def download_card_image(card_name_ru, prefix="bgo-"):
    img, elem = download_card_image_fast(card_name_ru)
    if img:
        return img
    cleaned = card_name_ru.strip().lower()
    lat = to_lat(cleaned)
    ideal = prefix + lat + ".webp"
    headers = {'User-Agent': 'Mozilla/5.0'}
    content = _try_fetch_filename(ideal, headers)
    if content:
        return content
    smart = get_smart_filename(ideal)
    if smart != ideal:
        content = _try_fetch_filename(smart, headers)
        if content:
            return content
    return None

# ==================== ШРИФТ ====================

def get_font(size):
    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    for path in font_paths:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except:
                pass
    return ImageFont.load_default()

# ==================== СБОРКА ИЗОБРАЖЕНИЯ КОЛОДЫ ====================

CARD_W, CARD_H = 480, 64
COST_W, COUNT_W, BORDER_W, PADDING = 44, 64, 8, 5
HEADER_H = 80
PANEL_COLOR     = (17, 17, 17)
HEADER_COLOR    = (241, 196, 15)
SUBHEADER_COLOR = (85, 85, 85)
COUNTER_OK      = (39, 174, 96)
COUNTER_ERR     = (231, 76, 60)
TEXT_WHITE      = (255, 255, 255)
TEXT_BLACK      = (0, 0, 0)

ELEMENT_DATA = {
    'stepi':    {'color': (241, 196,  15), 'text': (0, 0, 0),     'alpha': (180, 150,   0)},
    'gory':     {'color': ( 41, 128, 185), 'text': (255,255,255), 'alpha': ( 20,  80, 160)},
    'boloto':   {'color': (168, 213, 162), 'text': (0, 0, 0),     'alpha': (100, 170, 100)},
    'les':      {'color': ( 39, 174,  96), 'text': (255,255,255), 'alpha': ( 15, 110,  50)},
    'tma':      {'color': (142,  68, 173), 'text': (255,255,255), 'alpha': ( 80, 20, 120)},
    'nejtraly': {'color': (205, 127,  50), 'text': (255,255,255), 'alpha': (130,  80,  20)},
}
DEFAULT_ELEMENT = ELEMENT_DATA['nejtraly']

def _make_gradient_overlay(width, height, elem_alpha_rgb):
    grad_line = Image.new("RGBA", (width, 1), (0, 0, 0, 0))
    for x in range(width):
        t = x / max(1, width - 1)
        if t < 0.45:
            lt = t / 0.45
            r = int(elem_alpha_rgb[0] * (1 - lt))
            g = int(elem_alpha_rgb[1] * (1 - lt))
            b = int(elem_alpha_rgb[2] * (1 - lt))
            a = int((0.93 * (1 - lt) + 0.55 * lt) * 255)
        else:
            lt = (t - 0.45) / 0.55
            r, g, b = 0, 0, 0
            a = int((0.55 * (1 - lt) + 0.05 * lt) * 255)
        grad_line.putpixel((x, 0), (r, g, b, a))
    return grad_line.resize((width, height))

def build_deck_image(hero_name, total_cards, max_cards, cards):
    font_hero    = get_font(22)
    font_counter = get_font(20)
    font_cost    = get_font(22)
    font_title   = get_font(18)
    font_count   = get_font(18)

    img_h = HEADER_H + len(cards) * (CARD_H + PADDING) + PADDING
    canvas = Image.new("RGB", (CARD_W, img_h), PANEL_COLOR)
    draw = ImageDraw.Draw(canvas)

    draw.text((14, 12), hero_name, font=font_hero, fill=HEADER_COLOR)
    counter_text = f"Карт: {total_cards} / {max_cards}"
    counter_color = COUNTER_ERR if total_cards > max_cards else (COUNTER_OK if total_cards >= 40 else SUBHEADER_COLOR)
    draw.text((14, 44), counter_text, font=font_counter, fill=counter_color)

    y = HEADER_H
    for cost, name, count, img_bytes, element_key in cards:
        row_y = y
        ed = ELEMENT_DATA.get(element_key, DEFAULT_ELEMENT)
        elem_color, elem_text = ed['color'], ed['text']
        elem_alpha_rgb = ed['alpha']

        row_bg = Image.new("RGB", (CARD_W, CARD_H), PANEL_COLOR)
        if img_bytes:
            try:
                card_img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
                zw, zh = int(card_img.width * 1.6), int(card_img.height * 1.6)
                card_img = card_img.resize((zw, zh), Image.Resampling.BILINEAR)
                left = max(0, min(zw // 2 - CARD_W // 2, zw - CARD_W))
                top  = max(0, min(int(zh * 0.30) - CARD_H // 2, zh - CARD_H))
                row_bg = card_img.crop((left, top, left + CARD_W, top + CARD_H))
            except:
                pass

        overlay = _make_gradient_overlay(CARD_W, CARD_H, elem_alpha_rgb)
        row_rgba = row_bg.convert("RGBA")
        row_rgba = Image.alpha_composite(row_rgba, overlay)
        canvas.paste(row_rgba.convert("RGB"), (0, row_y))

        draw.rectangle([0, row_y, BORDER_W, row_y + CARD_H - 1], fill=elem_color)

        cost_str = str(cost)
        bbox = draw.textbbox((0, 0), cost_str, font=font_cost)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        cost_x = BORDER_W + (COST_W - tw) // 2 - bbox[0]
        cost_y = row_y + (CARD_H - th) // 2 - bbox[1] - 1
        for dx, dy in [(-1,0),(1,0),(0,-1),(0,1),(-1,-1),(1,1),(-1,1),(1,-1)]:
            draw.text((cost_x + dx, cost_y + dy), cost_str, font=font_cost, fill=TEXT_BLACK)
        draw.text((cost_x, cost_y), cost_str, font=font_cost, fill=TEXT_WHITE)

        title_x = BORDER_W + COST_W + 4
        title_max_w = CARD_W - title_x - COUNT_W
        title = name
        if draw.textlength(title, font=font_title) > title_max_w:
            ellipsis_w = draw.textlength("…", font=font_title)
            while len(title) > 1 and draw.textlength(title, font=font_title) + ellipsis_w > title_max_w:
                title = title[:-1]
            title = title + "…"
        bbox_t = draw.textbbox((0, 0), title, font=font_title)
        title_y = row_y + (CARD_H - (bbox_t[3] - bbox_t[1])) // 2 - bbox_t[1] - 1
        draw.text((title_x + 1, title_y + 1), title, font=font_title, fill=TEXT_BLACK)
        draw.text((title_x, title_y), title, font=font_title, fill=TEXT_WHITE)

        count_x = CARD_W - COUNT_W
        draw.rectangle([count_x, row_y, CARD_W, row_y + CARD_H], fill=elem_color)
        count_str = f"{count}x"
        bbox_c = draw.textbbox((0, 0), count_str, font=font_count)
        cw, ch = bbox_c[2] - bbox_c[0], bbox_c[3] - bbox_c[1]
        cx = count_x + (COUNT_W - cw) // 2 - bbox_c[0]
        cy = row_y + (CARD_H - ch) // 2 - bbox_c[1] - 1
        draw.text((cx, cy), count_str, font=font_count, fill=elem_text)

        y += CARD_H + PADDING

    output = io.BytesIO()
    canvas.save(output, format="JPEG", quality=85)
    return output.getvalue()

# ==================== ДЕКОДИРОВАНИЕ КОЛОДЫ (BHD1 / Base64) ====================

def _element_from_list(elements):
    for el in elements or []:
        key = API_ELEMENT_MAP.get(str(el).strip().lower())
        if key:
            return key
        low = str(el).strip().lower()
        if low in ELEMENT_DATA:
            return low
    return 'nejtraly'

def _to_le_hex(hex8):
    """Как toLE() в dekbilder: перестановка байтовых пар 8-символьного hex."""
    h = re.sub(r'[^0-9a-f]', '', str(hex8 or '').lower()).zfill(8)[-8:]
    if len(h) != 8:
        return h
    return ''.join(reversed([h[i:i + 2] for i in range(0, 8, 2)]))

def _crc32_hex(value):
    """Нижний 8-символьный hex от zlib.crc32 (как возможный ключ сопоставления)."""
    return format(zlib.crc32(str(value).encode('utf-8')) & 0xFFFFFFFF, '08x')

def _entity_index_keys(entity):
    """Все ключи, по которым сущность может встретиться в BHD1 / на сайте."""
    keys = set()
    gid = str(entity.get('game_id') or '').strip().lower()
    if re.fullmatch(r'[0-9a-f]{8}', gid or ''):
        keys.add(gid)
        keys.add(_to_le_hex(gid))
        keys.add(_crc32_hex(gid))
        keys.add(_crc32_hex(gid.upper()))
    wid = entity.get('id')
    if wid is not None and str(wid).strip() != '':
        keys.add(str(wid).strip())
        keys.add(_crc32_hex(str(wid).strip()))
        try:
            keys.add(format(int(wid) & 0xFFFFFFFF, '08x'))
        except Exception:
            pass
    title = str(entity.get('title') or '').strip()
    if title:
        low = title.lower()
        keys.add(low)
        keys.add(_crc32_hex(title))
        keys.add(_crc32_hex(low))
        slug = re.sub(r'[^\wа-яё]+', '-', low, flags=re.I).strip('-')
        if slug:
            keys.add(slug)
            keys.add(_crc32_hex(slug))
        try:
            lat = to_lat(low)
            if lat:
                keys.add(lat)
                keys.add(_crc32_hex(lat))
                keys.add(lat.replace('-', ''))
                keys.add(_crc32_hex(lat.replace('-', '')))
        except Exception:
            pass
    return {k for k in keys if k}

def _register_entity(lookup, by_title, by_wp_id, entity, *, primary_map=None, overwrite=False):
    if not entity:
        return
    gid = str(entity.get('game_id') or '').strip().lower()
    if primary_map is not None and re.fullmatch(r'[0-9a-f]{8}', gid or ''):
        primary_map[gid] = entity
    title = str(entity.get('title') or '').strip().lower()
    if title and (overwrite or title not in by_title):
        by_title[title] = entity
    wid = entity.get('id')
    if wid is not None and str(wid).strip() != '':
        by_wp_id[str(wid).strip()] = entity
    for key in _entity_index_keys(entity):
        if overwrite or key not in lookup:
            lookup[key] = entity

def _load_approved_maps():
    """approvedMaps из /berserk/v1/mappings: {old_game_id_hex: wp_id} (как в dekbilder)."""
    try:
        res = http_get(BERSERK_MAPPINGS_URL, headers=BROWSER_HEADERS, timeout=8)
        if res.status_code != 200:
            raise RuntimeError(f"HTTP {res.status_code}")
        data = res.json()
        if isinstance(data, dict):
            maps = {str(k).strip().lower(): v for k, v in data.items()}
            try:
                _json_disk_path_write(MAPPINGS_DISK, maps)
            except Exception:
                pass
            return maps
    except Exception as e:
        print(f"[MAPPINGS ERROR] {e}", flush=True)
    cached = _json_disk_path_read(MAPPINGS_DISK, {})
    return cached if isinstance(cached, dict) else {}

def _enrich_aliases_from_public_decks(lookup, by_title, by_wp_id):
    """
    Старые BHD1-коды часто содержат прежние game_id героя.
    Восстанавливаем связь hero_hex → имя через публичные колоды (deck_json.heroTitle).
    """
    added = 0
    try:
        decks = fetch_public_decks()
    except Exception as e:
        print(f"[ALIAS DECKS ERROR] {e}", flush=True)
        return 0
    for d in decks or []:
        code = str(d.get('game_code') or '').strip()
        hero_title = str(((d.get('deck_json') or {}).get('heroTitle')) or '').strip()
        if not code or not hero_title:
            continue
        try:
            decoded = decode_deck_bhd1(code)
        except Exception:
            continue
        hero_gid = str(decoded.get('hero') or '').lower()
        if not re.fullmatch(r'[0-9a-f]{8}', hero_gid or ''):
            continue
        entity = by_title.get(hero_title.lower())
        if not entity:
            entity = {
                'id': d.get('hero_wp_id'),
                'title': hero_title,
                'game_id': hero_gid,
                'image': '',
                'elements': [],
                'cost': 0,
            }
            wp = d.get('hero_wp_id')
            if wp is not None and str(wp) in by_wp_id:
                base = by_wp_id[str(wp)]
                entity = dict(base)
                entity['title'] = entity.get('title') or hero_title
        # Индексируем старый hex (+ LE + crc), не затирая актуальный game_id сущности
        alias_keys = {
            hero_gid,
            _to_le_hex(hero_gid),
            _crc32_hex(hero_gid),
            _crc32_hex(hero_title),
            _crc32_hex(hero_title.lower()),
        }
        for key in alias_keys:
            if key and key not in lookup:
                lookup[key] = entity
                added += 1
        if hero_title.lower() not in by_title:
            by_title[hero_title.lower()] = entity
    return added

def _index_game_db(data, maps=None, source="net"):
    """Собирает lookup из сырого /berserk/v1/data."""
    heroes, cards, by_title, by_norm, by_wp_id, lookup = {}, {}, {}, {}, {}, {}
    for h in data.get('heroes') or []:
        _register_entity(lookup, by_title, by_wp_id, h, primary_map=heroes, overwrite=True)
    for c in data.get('cards') or []:
        _register_entity(lookup, by_title, by_wp_id, c, primary_map=cards, overwrite=False)

    maps = maps or {}
    mapped = 0
    for old_gid, wp_id in maps.items():
        ent = by_wp_id.get(str(wp_id))
        if not ent:
            continue
        for key in (str(old_gid).lower(), _to_le_hex(old_gid), _crc32_hex(old_gid)):
            if key and key not in lookup:
                lookup[key] = ent
                mapped += 1

    aliased = _enrich_aliases_from_public_decks(lookup, by_title, by_wp_id)
    for title, ent in by_title.items():
        norm = normalize_card_query(title)
        if norm and norm not in by_norm:
            by_norm[norm] = ent

    with _GAME_DB_LOCK:
        _GAME_DB['heroes'] = heroes
        _GAME_DB['cards'] = cards
        _GAME_DB['by_title'] = by_title
        _GAME_DB['by_norm'] = by_norm
        _GAME_DB['by_wp_id'] = by_wp_id
        _GAME_DB['lookup'] = lookup
        _GAME_DB['loaded_at'] = time.time()
    _rebuild_title_catalog(_GAME_DB)
    print(
        f"[GAME DB] source={source} героев={len(heroes)}, карт={len(cards)}, "
        f"lookup={len(lookup)}, maps={mapped}, aliases={aliased}",
        flush=True,
    )
    return _GAME_DB

def load_game_db_from_disk():
    data = _json_disk_path_read(GAME_DB_DISK)
    if not isinstance(data, dict) or not (data.get('heroes') or data.get('cards')):
        return None
    maps = _json_disk_path_read(MAPPINGS_DISK, {}) or {}
    return _index_game_db(data, maps=maps, source="disk")

def _load_game_db_now():
    """Скачивает и собирает игровую базу. При сбое сайта оставляет диск/память."""
    res = http_get(BERSERK_DATA_URL, headers=BROWSER_HEADERS, timeout=12, retries=2)
    res.raise_for_status()
    data = res.json()
    if not isinstance(data, dict):
        raise ValueError('Некорректный ответ базы карт')
    try:
        _json_disk_path_write(GAME_DB_DISK, data)
    except Exception as e:
        print(f"[GAME DB DISK SAVE ERROR] {e}", flush=True)
    maps = _load_approved_maps()
    return _index_game_db(data, maps=maps, source="net")

def _refresh_game_db_async():
    global _GAME_DB_REFRESHING
    with _GAME_DB_REFRESH_LOCK:
        if _GAME_DB_REFRESHING:
            return
        _GAME_DB_REFRESHING = True

    def _run():
        global _GAME_DB_REFRESHING
        try:
            _load_game_db_now()
        except Exception as e:
            print(f"[GAME DB REFRESH ERROR] {e}", flush=True)
        finally:
            with _GAME_DB_REFRESH_LOCK:
                _GAME_DB_REFRESHING = False

    threading.Thread(target=_run, daemon=True).start()

def bootstrap_disk_caches():
    """Поднимает базу и колоды с диска до сетевых запросов."""
    global _DISK_BOOTSTRAPPED
    if _DISK_BOOTSTRAPPED:
        return
    _DISK_BOOTSTRAPPED = True
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
    except Exception:
        pass
    decks = _json_disk_path_read(PUBLIC_DECKS_DISK)
    if isinstance(decks, list) and decks:
        with _PUBLIC_DECKS_LOCK:
            if not _PUBLIC_DECKS_CACHE['items']:
                _PUBLIC_DECKS_CACHE['items'] = decks
                _PUBLIC_DECKS_CACHE['loaded_at'] = time.time()
        print(f"[PUBLIC DECKS] с диска: {len(decks)}", flush=True)
    with _GAME_DB_LOCK:
        has_data = bool(_GAME_DB.get('lookup'))
    if not has_data:
        try:
            load_game_db_from_disk()
        except Exception as e:
            print(f"[GAME DB DISK LOAD ERROR] {e}", flush=True)

def ensure_game_db(force=False):
    """Локальная база героев/карт. Диск отдаём сразу, сеть обновляет в фоне."""
    bootstrap_disk_caches()
    with _GAME_DB_LOCK:
        has_data = bool(_GAME_DB.get('lookup'))
        age = time.time() - float(_GAME_DB.get('loaded_at') or 0)
    if has_data and not force:
        if age >= GAME_DB_TTL:
            _refresh_game_db_async()
        return _GAME_DB
    with _GAME_DB_LOAD_LOCK:
        with _GAME_DB_LOCK:
            has_data = bool(_GAME_DB.get('lookup'))
        if has_data and not force:
            return _GAME_DB
        try:
            return _load_game_db_now()
        except Exception as e:
            print(f"[GAME DB ERROR] {e}", flush=True)
            traceback.print_exc()
            try:
                disk_db = load_game_db_from_disk()
                if disk_db and disk_db.get('lookup'):
                    return disk_db
            except Exception:
                pass
            with _GAME_DB_LOCK:
                return dict(_GAME_DB)

def resolve_game_entity(game_id):
    """
    Поиск героя/карты по ID из BHD1.
    Пробует: raw hex, LE-перестановку байт, crc32-hex, wp_id, title/slug-алиасы.
    """
    db = ensure_game_db()
    gid = str(game_id or '').strip().lower()
    if not gid:
        return None
    lookup = db.get('lookup') or {}
    candidates = [gid]
    if re.fullmatch(r'[0-9a-f]{8}', gid):
        candidates.extend([_to_le_hex(gid), _crc32_hex(gid), _crc32_hex(gid.upper())])
    # иногда приходит числовой wp id
    candidates.append(gid.lstrip('0') or '0')
    for key in candidates:
        ent = lookup.get(key)
        if ent:
            return ent
    return (db.get('heroes') or {}).get(gid) or (db.get('cards') or {}).get(gid)

def looks_like_deck_base64(text):
    """Грубая проверка: одна строка Base64 кода колоды BHD1."""
    if not text:
        return False
    s = text.strip()
    if '\n' in s or ' ' in s:
        s = re.sub(r'\s+', '', s)
    if not (24 <= len(s) <= 1024):
        return False
    if not re.fullmatch(r'[A-Za-z0-9+/=]+', s):
        return False
    # BHD1 в Base64 почти всегда начинается с QkhEM
    return s.startswith('QkhEM') or s.startswith('QkhE')

def decode_deck_bhd1(code):
    """
    Распаковка официального кода колоды BHD1 (decodeDeck из dekbilder):
    signature 'BHD1'(4) + hero_id(uint32 LE + high 0x08005000) + count(u8)
    + N * (card_id uint32 LE + high + qty u8) + crc32(u32 LE).

    hero/card id в коде — 8 hex-символов (little-endian uint32 от game_id).
    Имя героя резолвится отдельно через resolve_game_entity() (актуальный id,
    LE-перестановка, crc32, approvedMaps и legacy-алиасы публичных колод).
    """
    trimmed = re.sub(r'\s+', '', str(code or '').strip())
    if not (24 <= len(trimmed) <= 1024):
        raise ValueError('Неверная длина кода')
    try:
        raw = base64.b64decode(trimmed)
    except Exception:
        raise ValueError('Код не является Base64')
    data = bytearray(raw)
    if len(data) < 17 or len(data) > 4 + 8 + 1 + 80 * 9 + 4:
        raise ValueError('Неверный размер данных')
    crc_pos = len(data) - 4
    stored_crc = int.from_bytes(data[crc_pos:crc_pos + 4], 'little')
    calc_crc = zlib.crc32(bytes(data[:crc_pos])) & 0xFFFFFFFF
    if stored_crc != calc_crc:
        raise ValueError('Не сходится контрольная сумма')
    if bytes(data[:4]) != BH_SIGNATURE:
        raise ValueError('Это не код колоды BHD1')

    def read_id(pos):
        low = int.from_bytes(data[pos:pos + 4], 'little')
        high = int.from_bytes(data[pos + 4:pos + 8], 'little')
        if low == 0 and high == 0:
            raise ValueError('Пустой ID карты')
        if high != BH_ID_HIGH:
            raise ValueError('Неизвестный формат ID карты')
        return f'{low:08x}', pos + 8

    pos = 4
    hero_id, pos = read_id(pos)
    count = data[pos]
    pos += 1
    if count > 80:
        raise ValueError('Слишком много карт')
    if len(data) != 13 + count * 9 + 4:
        raise ValueError('Неверный размер данных')
    entries = []
    seen = set()
    for _ in range(count):
        cid, pos = read_id(pos)
        n = data[pos]
        pos += 1
        if n < 1 or n > 10:
            raise ValueError(f'Неверное количество карты {cid}')
        if cid in seen:
            raise ValueError(f'Карта {cid} указана дважды')
        seen.add(cid)
        entries.append((cid, int(n)))
    return {
        'hero': hero_id,
        'hero_le': _to_le_hex(hero_id),
        'entries': entries,
        'code': trimmed,
    }

def download_image_url(url):
    if not url:
        return None
    with CACHE_LOCK:
        cached = IMAGE_URL_CACHE.get(url)
    if cached:
        return cached
    disk = disk_cache_get('img', url)
    if disk:
        with CACHE_LOCK:
            _cache_put_limited(IMAGE_URL_CACHE, url, disk, IMAGE_URL_CACHE_MAX)
        return disk
    try:
        res = http_get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=8, retries=2)
        if res.status_code == 200 and res.content:
            with CACHE_LOCK:
                _cache_put_limited(IMAGE_URL_CACHE, url, res.content, IMAGE_URL_CACHE_MAX)
            disk_cache_put_with_meta('img', url, res.content, url=url, headers=res.headers)
            return res.content
    except Exception as e:
        print(f"[IMG URL ERROR] {url}: {e}", flush=True)
    return None

def _meta_from_game_card(card):
    title = str((card or {}).get('title') or '???').strip() or '???'
    cost = (card or {}).get('cost')
    try:
        cost = int(cost)
    except Exception:
        cost = 0
    element = _element_from_list((card or {}).get('elements'))
    image_url = (card or {}).get('image') or ''
    return title, cost, element, image_url

def deck_entries_to_card_rows(decoded):
    """game_id + count -> строки для build_deck_image: (cost, name, count, img_bytes, element)."""
    ensure_game_db()
    hero_meta = resolve_game_entity(decoded.get('hero')) or {}
    hero_name = str(hero_meta.get('title') or '').strip()
    if not hero_name:
        # Последний шанс: LE-форма / crc уже внутри resolve; оставим читаемый fallback
        hero_name = f"Герой {decoded.get('hero')}"
        print(
            f"[DECK HERO MISS] id={decoded.get('hero')} le={decoded.get('hero_le')} "
            f"— имя не найдено в lookup",
            flush=True,
        )

    def load_one(item):
        gid, count = item
        card = resolve_game_entity(gid) or {}
        title, cost, element, image_url = _meta_from_game_card(card)
        img = download_image_url(image_url)
        if not img and title and title != '???':
            img, el2 = download_card_image_fast(title)
            if el2 and (not element or element == 'nejtraly'):
                element = el2
            if not img:
                img = download_card_image(title, prefix="bgo-")
        if not title or title == '???':
            title = f"ID {gid}"
        return cost, title, count, img, element or 'nejtraly'

    with ThreadPoolExecutor(max_workers=20) as executor:
        rows = list(executor.map(load_one, decoded['entries']))
    rows.sort(key=lambda x: (x[0], x[1]))
    total = sum(c for _, _, c, _, _ in rows)
    return hero_name, total, rows

def render_deck_image_from_base64(code):
    decoded = decode_deck_bhd1(code)
    cache_key = str(decoded.get('code') or code or '').strip()
    if cache_key:
        with CACHE_LOCK:
            cached = DECK_JPEG_CACHE.get(cache_key)
        if cached:
            return cached, '', 0, decoded
        disk = disk_cache_get('deck', cache_key)
        if disk:
            with CACHE_LOCK:
                _cache_put_limited(DECK_JPEG_CACHE, cache_key, disk, DECK_JPEG_CACHE_MAX)
            return disk, '', 0, decoded
    hero_name, total, rows = deck_entries_to_card_rows(decoded)
    if not rows:
        raise ValueError('В колоде нет карт')
    img_bytes = build_deck_image(hero_name, total, 60, rows)
    if cache_key and img_bytes:
        with CACHE_LOCK:
            _cache_put_limited(DECK_JPEG_CACHE, cache_key, img_bytes, DECK_JPEG_CACHE_MAX)
        disk_cache_put('deck', cache_key, img_bytes)
    return img_bytes, hero_name, total, decoded

def _load_public_decks_now():
    res = http_get(PUBLIC_DECKS_URL, headers=BROWSER_HEADERS, timeout=12, retries=2)
    res.raise_for_status()
    items = res.json()
    if not isinstance(items, list):
        raise ValueError('Некорректный ответ API публичных колод')
    with _PUBLIC_DECKS_LOCK:
        _PUBLIC_DECKS_CACHE['items'] = items
        _PUBLIC_DECKS_CACHE['loaded_at'] = time.time()
    try:
        _json_disk_path_write(PUBLIC_DECKS_DISK, items)
    except Exception as e:
        print(f"[PUBLIC DECKS DISK SAVE ERROR] {e}", flush=True)
    print(f"[PUBLIC DECKS] загружено {len(items)} колод", flush=True)
    return list(items)

def _refresh_public_decks_async():
    global _PUBLIC_DECKS_REFRESHING
    with _PUBLIC_DECKS_REFRESH_LOCK:
        if _PUBLIC_DECKS_REFRESHING:
            return
        _PUBLIC_DECKS_REFRESHING = True

    def _run():
        global _PUBLIC_DECKS_REFRESHING
        try:
            _load_public_decks_now()
        except Exception as e:
            print(f"[PUBLIC DECKS REFRESH ERROR] {e}", flush=True)
        finally:
            with _PUBLIC_DECKS_REFRESH_LOCK:
                _PUBLIC_DECKS_REFRESHING = False

    threading.Thread(target=_run, daemon=True).start()

def fetch_public_decks(force=False):
    bootstrap_disk_caches()
    with _PUBLIC_DECKS_LOCK:
        items = list(_PUBLIC_DECKS_CACHE['items'])
        age = time.time() - float(_PUBLIC_DECKS_CACHE['loaded_at'] or 0)
    if items and not force:
        if age >= PUBLIC_DECKS_TTL:
            _refresh_public_decks_async()
        return items
    try:
        return _load_public_decks_now()
    except Exception as e:
        print(f"[PUBLIC DECKS ERROR] {e}", flush=True)
        disk = _json_disk_path_read(PUBLIC_DECKS_DISK, [])
        if isinstance(disk, list) and disk:
            with _PUBLIC_DECKS_LOCK:
                _PUBLIC_DECKS_CACHE['items'] = disk
                _PUBLIC_DECKS_CACHE['loaded_at'] = time.time()
            return list(disk)
        raise

def find_best_public_deck(hero_query):
    """Фильтр по герою; лучшая колода: winrate ↓, число игр ↓; предпочтение с game_code."""
    q = (hero_query or '').strip().lower()
    if not q:
        return None
    decks = fetch_public_decks()
    matched = []
    for d in decks:
        hero_title = ''
        dj = d.get('deck_json') or {}
        if isinstance(dj, dict):
            hero_title = str(dj.get('heroTitle') or '')
        if q in hero_title.lower() or hero_title.lower() in q or q == hero_title.lower():
            matched.append(d)
    if not matched:
        matched = [
            d for d in decks
            if q in str(((d.get('deck_json') or {}).get('heroTitle') or '')).lower()
        ]
    if not matched:
        return None

    def sort_key(d):
        has_code = 1 if str(d.get('game_code') or '').strip() else 0
        try:
            wr = float(d.get('winrate')) if d.get('winrate') is not None else -1.0
        except Exception:
            wr = -1.0
        games = int(d.get('total_games') or 0)
        likes = int(d.get('likes') or 0)
        updated = int(d.get('updated_at') or 0)
        return (has_code, wr, games, likes, updated)

    matched.sort(key=sort_key, reverse=True)
    return matched[0]

def build_rows_from_deck_json(deck_json, hero_fallback=''):
    """Fallback: группировка карт из deck_json, если game_code пуст."""
    dj = deck_json or {}
    hero_name = str(dj.get('heroTitle') or hero_fallback or 'Колода').strip()
    cards = dj.get('cards') or []
    grouped = {}
    for c in cards:
        key = str(c.get('id') or c.get('title') or '').strip()
        if not key:
            continue
        if key not in grouped:
            grouped[key] = {
                'title': str(c.get('title') or '???'),
                'cost': c.get('cost') or 0,
                'count': 0,
                'image': c.get('image') or '',
                'elements': c.get('elements') or [],
                'game_id': str(c.get('game_id') or '').strip().lower(),
            }
        grouped[key]['count'] += 1

    def load_one(item):
        meta = item
        title = meta['title']
        try:
            cost = int(meta['cost'])
        except Exception:
            cost = 0
        element = _element_from_list(meta['elements'])
        img = download_image_url(meta['image'])
        if not img:
            img, el2 = download_card_image_fast(title)
            if el2 and (not element or element == 'nejtraly'):
                element = el2
            if not img:
                img = download_card_image(title, prefix="bgo-")
        return cost, title, meta['count'], img, element or 'nejtraly'

    with ThreadPoolExecutor(max_workers=20) as executor:
        rows = list(executor.map(load_one, grouped.values()))
    rows.sort(key=lambda x: (x[0], x[1]))
    total = sum(c for _, _, c, _, _ in rows)
    return hero_name, total, rows

def format_deck_caption(deck_obj, game_code=''):
    name = str(deck_obj.get('name') or 'Колода').strip()
    author = str(deck_obj.get('author') or '—').strip()
    is_pro = bool(deck_obj.get('is_pro') or deck_obj.get('author_is_pro'))
    pro_mark = " ✅PRO" if is_pro else ""
    deck_id = deck_obj.get('id')
    link = DECK_VIEW_URL.format(deck_id) if deck_id else "https://ep-ccg.ru/publichnye-kolody/"
    hero = str(((deck_obj.get('deck_json') or {}).get('heroTitle')) or '').strip()
    likes = int(deck_obj.get('likes') or 0)
    games = int(deck_obj.get('total_games') or 0)
    try:
        wr = deck_obj.get('winrate')
        wr_s = f"{float(wr):.0f}%" if wr is not None and wr != '' else "—"
    except Exception:
        wr_s = "—"
    lines = [
        f"🃏 {name}",
        f"🐉 Герой: {hero}" if hero else None,
        f"👤 Автор: {author}{pro_mark}",
        f"📈 Винрейт: {wr_s} · Игр: {games}",
        f"❤️ Лайков: {likes}" if likes else None,
        f"🔗 {link}",
    ]
    code = (game_code or deck_obj.get('game_code') or '').strip()
    if code:
        lines.append("")
        lines.append("📋 Код колоды:")
        lines.append(code)
    return "\n".join(x for x in lines if x is not None)

def send_deck_image(vk_session, peer_id, img_bytes, message=' '):
    if chat_platform(peer_id) == 'tg':
        bot_send(peer_id, message or ' ', photo_bytes=img_bytes, filename='deck.jpg')
        return None
    cache_key = hashlib.sha1(img_bytes or b'').hexdigest()
    with CACHE_LOCK:
        attachment = DECK_ATTACHMENT_CACHE.get(cache_key)
    if not attachment:
        attachment = upload_and_get_attachment(vk_session, img_bytes, 'deck.jpg', peer_id)
        with CACHE_LOCK:
            _cache_put_limited(DECK_ATTACHMENT_CACHE, cache_key, attachment, DECK_JPEG_CACHE_MAX)
    vk_session.method('messages.send', {
        'peer_id': peer_id,
        'message': message or ' ',
        'attachment': attachment,
        'random_id': rnd_id(),
    })
    return attachment

# ==================== ОТПРАВКА КАРТИНОК В ВК ====================

def trim_card_margins(img, padding=10):
    """Убирает внешнюю пустоту через getbbox(), сохраняя рамку с отступом padding."""
    img = img.convert("RGBA")
    w, h = img.size
    bbox = img.getbbox()
    if not bbox:
        return img
    left = max(0, bbox[0] - padding)
    top = max(0, bbox[1] - padding)
    right = min(w, bbox[2] + padding)
    bottom = min(h, bbox[3] + padding)
    return img.crop((left, top, right, bottom))

def prepare_card_square_jpeg(photo_content, max_side=800):
    """Белый квадрат со целой пропорциональной картой по центру (без растягивания)."""
    img = Image.open(io.BytesIO(photo_content))
    img = trim_card_margins(img, padding=10)
    if img.width < 2 or img.height < 2:
        raise ValueError("Карта пустая после обрезки полей")

    card_w, card_h = img.size

    # Квадратный холст: высота карты + поля, но не больше max_side
    square_side = card_h + 40
    if square_side > max_side:
        square_side = max_side
    elif square_side < 400:
        square_side = min(max_side, max(400, square_side))

    # Пропорциональный масштаб под высоту квадрата (без искажений)
    scale = square_side / card_h
    new_w = max(1, int(round(card_w * scale)))
    new_h = square_side
    # Если после масштаба карта шире квадрата — чуть уменьшаем, чтобы влезла целиком
    if new_w > square_side:
        scale = square_side / card_w
        new_w = square_side
        new_h = max(1, int(round(card_h * scale)))

    img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)

    canvas = Image.new("RGB", (square_side, square_side), (255, 255, 255))
    paste_x = (square_side - new_w) // 2
    paste_y = (square_side - new_h) // 2
    if img.mode == "RGBA":
        canvas.paste(img, (paste_x, paste_y), img)
    else:
        canvas.paste(img.convert("RGB"), (paste_x, paste_y))

    output = io.BytesIO()
    canvas.save(output, format="JPEG", quality=90)
    return output.getvalue()

def upload_and_get_attachment(vk_session, img_bytes, filename, peer_id):
    last_error = None
    _, raw_peer = split_chat_key(peer_id)
    peer_id = int(raw_peer)
    vk_api_session = getattr(vk_session, 'vk_session', None) or vk_session
    for attempt in range(5):
        try:
            up_srv = vk_api_session.method('photos.getMessagesUploadServer', {'peer_id': peer_id})
            upload_url = up_srv['response']['upload_url'] if 'response' in up_srv else up_srv['upload_url']
            upload_resp = requests.post(upload_url, files={'photo': (filename, img_bytes, 'image/jpeg')}, timeout=30).json()
            photo_val = upload_resp.get('photo')
            if not photo_val or photo_val == '[]':
                last_error = f"empty photo: {upload_resp}"
                time.sleep(2 + attempt * 2)
                continue
            save_resp = vk_api_session.method('photos.saveMessagesPhoto', {
                'photo': upload_resp.get('photo', ''), 'server': upload_resp.get('server', ''), 'hash': upload_resp.get('hash', '')
            })
            actual_data = save_resp['response'] if 'response' in save_resp else save_resp
            return f"photo{actual_data[0]['owner_id']}_{actual_data[0]['id']}"
        except Exception as e:
            last_error = str(e)
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"Upload failed: {last_error}")

# ==================== КОНКУРС «УГАДАЙ КАРТУ» ====================

def get_random_card():
    try:
        res = requests.get("https://ep-ccg.ru/wp-json/wp/v2/mmf_card",
                            params={'per_page': 1, '_fields': 'id'},
                            headers=BROWSER_HEADERS, timeout=10)
        if res.status_code != 200:
            return None
        total = int(res.headers.get('X-WP-Total', '0'))
        if total == 0:
            return None
        offset = random.randint(0, total - 1)
        res = requests.get("https://ep-ccg.ru/wp-json/wp/v2/mmf_card",
                           params={'per_page': 1, 'offset': offset,
                                   '_fields': 'id,title,featured_media,class_list,content,slug'},
                           headers=BROWSER_HEADERS, timeout=10)
        if res.status_code == 200 and res.json():
            return res.json()[0]
    except Exception as e:
        print(f"[RANDOM CARD ERROR] {e}", flush=True)
    return None

def html_to_text(html):
    """HTML карточки → обычный текст с пробелами между полями."""
    text = str(html or '')
    text = re.sub(r'(?i)<br\s*/?>', '\n', text)
    text = re.sub(r'(?i)</(?:p|div|span|li|h[1-6]|tr|td)>', '\n', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = text.replace('\xa0', ' ')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n+', '\n', text)
    return text.strip()

def parse_card_cost_from_content(html_or_text):
    """Стоимость карты из шапки описания: «🪙 10», не из текста способности."""
    text = html_to_text(html_or_text) if '<' in str(html_or_text or '') else str(html_or_text or '')
    m = re.search(r'🪙\s*(\d+)', text)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None

def strip_card_stats_header(text):
    """Убирает из текста способности стоимость/атаку/здоровье, чтобы они не путали подсказку."""
    raw = str(text or '').strip()
    if not raw:
        return ''
    cleaned = re.sub(
        r'^\s*(?:🪙\s*\d+\s*)?(?:⚔️\s*\d+\s*)?(?:❤️\s*\d+\s*)?',
        '',
        raw,
        count=1,
    )
    lines = []
    started = False
    for line in cleaned.splitlines():
        s = line.strip()
        if not started and re.fullmatch(r'(?:🪙|⚔️|❤️|\d+|\s)+', s or ''):
            continue
        if s:
            started = True
            lines.append(s)
    return "\n".join(lines).strip() or cleaned.strip()

def normalize_card_type(raw_type):
    t = str(raw_type or '').strip().lower()
    return CARD_TYPE_ALIASES.get(t, t if t in TYPE_NAMES_RU else '')

def _parse_card_type(class_list):
    for cls in class_list or []:
        m = re.match(r'mmf_(?:type|card_type)-(\w+)', str(cls), re.I)
        if m:
            mapped = normalize_card_type(m.group(1))
            if mapped:
                return mapped
        low = str(cls).lower()
        for alias, mapped in CARD_TYPE_ALIASES.items():
            if alias in low:
                return mapped
    return ''

def _lookup_game_card_by_title(card_name):
    try:
        db = ensure_game_db()
        key = (card_name or '').strip().lower()
        ent = (db.get('by_title') or {}).get(key)
        if ent:
            return ent
        return (db.get('by_norm') or {}).get(normalize_card_query(card_name)) or {}
    except Exception:
        return {}

def _contest_blur_radius(hint_level=0):
    idx = min(max(int(hint_level), 0), len(BLUR_RADII) - 1)
    return BLUR_RADII[idx]

def extract_contest_card_region(img, inset_ratio=None):
    """
    Оставляет только саму карту: срезает прозрачные поля и отступает внутрь рамки.
    """
    if inset_ratio is None:
        inset_ratio = CONTEST_FRAME_INSET
    rgba = img.convert("RGBA")
    alpha = rgba.getchannel("A")
    mask = alpha.point(lambda a: 255 if a >= 24 else 0)
    bbox = mask.getbbox() or rgba.getbbox()
    if bbox:
        rgba = rgba.crop(bbox)
    w, h = rgba.size
    inset_x = max(1, int(round(w * float(inset_ratio))))
    inset_y = max(1, int(round(h * float(inset_ratio))))
    if w > 2 * inset_x + 40 and h > 2 * inset_y + 40:
        rgba = rgba.crop((inset_x, inset_y, w - inset_x, h - inset_y))
    bg = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
    bg.alpha_composite(rgba)
    return bg.convert("RGB")

def make_contest_crop(img_bytes, clue_type, center_rel=None, size_ratio=0.12, blur_radius=None):
    """
    Кроп фрагмента только внутри рамки карты.
    size_ratio — доля min(w,h); на старте как у первой подсказки.
    center_rel — (cx, cy) в долях [0..1] относительно внутренней области карты.
    """
    try:
        card = extract_contest_card_region(Image.open(io.BytesIO(img_bytes)))
        if clue_type == "fragment":
            base = card.convert("L")
        else:
            base = card.convert("RGB")
        zw, zh = max(1, int(base.width * 2.5)), max(1, int(base.height * 2.5))
        img = base.resize((zw, zh), Image.Resampling.BILINEAR)
        if clue_type == "blur":
            radius = 30 if blur_radius is None else float(blur_radius)
            img = img.filter(ImageFilter.GaussianBlur(radius=max(1.0, radius)))

        crop_size = max(24, int(min(zw, zh) * float(size_ratio)))
        crop_size = min(crop_size, zw, zh)
        half = crop_size / 2.0

        if center_rel is None:
            cx = random.uniform(half / zw, 1.0 - half / zw)
            cy_max = min(0.60, 1.0 - half / zh)
            cy_min = half / zh
            if cy_max <= cy_min:
                cy = 0.5
            else:
                cy = random.uniform(cy_min, cy_max)
            center_rel = (round(cx, 5), round(cy, 5))
        else:
            cx, cy = float(center_rel[0]), float(center_rel[1])

        left = int(round(cx * zw - half))
        top = int(round(cy * zh - half))
        left = max(0, min(left, zw - crop_size))
        top = max(0, min(top, zh - crop_size))
        cropped = img.crop((left, top, left + crop_size, top + crop_size))
        resample = Image.Resampling.NEAREST if clue_type == "fragment" else Image.Resampling.BILINEAR
        cropped = cropped.resize((400, 400), resample)
        output = io.BytesIO()
        cropped.save(output, format="JPEG", quality=85 if clue_type == "blur" else 80)
        return output.getvalue(), center_rel
    except Exception as e:
        print(f"[CONTEST CROP ERROR] {e}", flush=True)
        return None, center_rel

def make_blur_crop(img_bytes, center_rel=None, size_ratio=0.12, blur_radius=30):
    return make_contest_crop(
        img_bytes, "blur", center_rel=center_rel, size_ratio=size_ratio, blur_radius=blur_radius,
    )

def make_fragment_crop(img_bytes, center_rel=None, size_ratio=0.11):
    return make_contest_crop(img_bytes, "fragment", center_rel=center_rel, size_ratio=size_ratio)

def _text_ability_keep(word_count, hint_level):
    """Сколько слов способности открыть: с каждой подсказкой строго больше, если текст длинный."""
    n = max(0, int(word_count or 0))
    if n <= 0:
        return 0
    ratios = TEXT_REVEAL_RATIOS
    lvl = min(max(int(hint_level or 0), 0), len(ratios) - 1)
    keep = max(1, math.ceil(n * float(ratios[lvl])))
    keep = min(keep, n)
    if lvl > 0:
        prev = _text_ability_keep(n, lvl - 1)
        # 1-я подсказка: всего +1 слово, дальше чуть щедрее
        step = 1 if lvl == 1 else 2
        keep = max(keep, min(n, prev + step))
    return keep

def mask_ability_text(card_text, card_name, reveal_ratio=0.08, hint_level=None):
    """Урезанный текст способности без имени карты."""
    text = html_to_text(card_text) if '<' in str(card_text or '') else str(card_text or '')
    text = strip_card_stats_header(text)
    text = re.sub(r'\s+', ' ', text.strip())
    if not text:
        return "███"
    if card_name:
        text = re.sub(re.escape(card_name), '???', text, flags=re.IGNORECASE)
        # маскируем отдельные слова имени
        for part in re.findall(r'[A-Za-zА-Яа-яЁё]{3,}', card_name):
            text = re.sub(re.escape(part), '???', text, flags=re.IGNORECASE)
    words = text.split()
    if not words:
        return "███"
    if hint_level is None:
        keep = max(1, math.ceil(len(words) * float(reveal_ratio)))
        keep = min(keep, len(words))
    else:
        keep = _text_ability_keep(len(words), hint_level)
    shown = []
    for i, w in enumerate(words[:keep]):
        if len(w) <= 3 or w in ('???', '—', '-'):
            shown.append(w)
        elif i % 2 == 1:
            shown.append(w[0] + '█' * max(1, len(w) - 1))
        else:
            shown.append(w)
    suffix = " …███" if keep < len(words) else ""
    return " ".join(shown) + suffix

def build_text_clue_message(state, hint_level=0, is_hourly=False):
    ratios = TEXT_REVEAL_RATIOS
    reveal = ratios[min(hint_level, len(ratios) - 1)]
    ability = mask_ability_text(
        state.get('card_text'), state.get('card_name'), reveal, hint_level=hint_level,
    )
    reward = int(state.get('reward') or CONTEST_FIRST_REWARD)
    header = "💡 Подсказка!" if is_hourly else "🎯 Угадай карту по описанию!"
    reward_line = (
        f"Награда первому сейчас: +{reward}. Затем +{CONTEST_FOLLOWER_REWARD} в течение 2 минут."
        if is_hourly else
        f"Первый — +{reward}, ещё +{CONTEST_FOLLOWER_REWARD} всем, кто угадает в следующие 2 минуты. "
        f"Карта раскроется через 2 минуты после первого ответа (или в 23:55)."
    )
    lines = [header, ""]
    lvl = int(hint_level or 0)
    show_type = lvl >= TEXT_TYPE_FROM_LEVEL
    show_element = lvl >= TEXT_ELEMENT_FROM_LEVEL
    show_cost = lvl >= TEXT_COST_FROM_LEVEL
    if is_hourly:
        opened = []
        if show_cost:
            opened.append("стоимость")
        if show_element:
            opened.append("стихия")
        if show_type:
            opened.append("тип")
        opened.append("чуть больше текста")
        lines.append("Открыто: " + ", ".join(opened) + ".")
        lines.append("")
    if show_cost:
        cost = state.get('cost')
        cost_s = str(cost) if cost is not None and cost != '' else '?'
        lines.append(f"💰 Стоимость: {cost_s}")
    if show_element:
        element = ELEMENT_NAMES_RU.get(state.get('element'), state.get('element') or '—')
        lines.append(f"🌀 Стихия: {element}")
    if show_type:
        card_type = TYPE_NAMES_RU.get(state.get('card_type'), state.get('card_type') or '—')
        lines.append(f"🏷 Тип: {card_type}")
    hidden = []
    if not show_cost:
        hidden.append("стоимость")
    if not show_element:
        hidden.append("стихия")
    if not show_type:
        hidden.append("тип")
    if hidden:
        lines.append("🔒 Ещё закрыто: " + ", ".join(hidden) + ".")
    lines.extend([
        f"📜 Способность:\n«{ability}»",
        "",
        reward_line,
    ])
    return "\n".join(lines)


def _contest_crop_ratio(clue_type, hint_level):
    table = BLUR_CROP_RATIOS if clue_type == "blur" else FRAGMENT_CROP_RATIOS
    return table[min(max(int(hint_level), 0), len(table) - 1)]

def fetch_contest_image(state):
    url = state.get('image_url')
    if url:
        img = download_image_url(url)
        if img:
            return img
    name = state.get('card_name')
    if name:
        img, _ = download_card_image_fast(name)
        if img:
            return img
        return download_card_image(name, prefix="bgo-")
    return None

def _prepare_contest_round(card, clue_type):
    """Собирает state + img_bytes для одной карты конкурса."""
    card_name = card.get('title', {}).get('rendered', '').strip()
    card_slug = card.get('slug', '')
    if not card_name:
        return None, None
    element_key = 'nejtraly'
    for cls in card.get('class_list', []):
        m = re.match(r'mmf_element-(\w+)', cls)
        if m:
            element_key = API_ELEMENT_MAP.get(m.group(1), 'nejtraly')
            break
    card_type = _parse_card_type(card.get('class_list'))
    img_bytes = None
    image_url = None
    media_id = card.get('featured_media')
    if media_id:
        try:
            media_res = requests.get(
                f"https://ep-ccg.ru/wp-json/wp/v2/media/{media_id}",
                params={'_fields': 'source_url'}, headers=BROWSER_HEADERS, timeout=7,
            )
            if media_res.status_code == 200:
                image_url = media_res.json().get('source_url')
                if image_url:
                    img_res = requests.get(image_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=10)
                    if img_res.status_code == 200:
                        img_bytes = img_res.content
        except Exception:
            pass
    content_html = card.get('content', {}).get('rendered', '')
    content_text = html_to_text(content_html)
    card_text = strip_card_stats_header(content_text)

    game_card = _lookup_game_card_by_title(card_name)
    cost = parse_card_cost_from_content(content_html)
    if cost is None:
        cost = game_card.get('cost')
        try:
            cost = int(cost) if cost is not None and cost != '' else None
        except Exception:
            cost = None
    if not card_type:
        card_type = normalize_card_type(game_card.get('type'))
    if not img_bytes and game_card.get('image'):
        image_url = game_card.get('image') or image_url
        img_bytes = download_image_url(image_url)

    started = moscow_now().isoformat()
    center_rel = None
    if clue_type in ("blur", "fragment") and img_bytes:
        ratio0 = _contest_crop_ratio(clue_type, 0)
        blur0 = _contest_blur_radius(0) if clue_type == "blur" else None
        _, center_rel = make_contest_crop(
            img_bytes, clue_type, center_rel=None, size_ratio=ratio0, blur_radius=blur0,
        )

    state = {
        'card_name': card_name,
        'card_slug': card_slug,
        'element': element_key,
        'card_type': card_type or '',
        'cost': cost,
        'card_text': card_text,
        'image_url': image_url or '',
        'started_at': started,
        'last_hint_at': started,
        'guessed': False,
        'revealed': False,
        'clue_type': clue_type,
        'reward': CONTEST_FIRST_REWARD,
        'hint_level': 0,
        'crop_cx': (center_rel[0] if center_rel else None),
        'crop_cy': (center_rel[1] if center_rel else None),
        'winners': [],
        'first_guess_at': None,
        'first_guesser_id': None,
        'first_guesser_name': None,
    }
    return state, img_bytes

def start_contest(vk_session):
    """Запускает викторину: в каждом чате — своя случайная карта."""
    global CONTEST_STATE, CLUE_INDEX
    if not CONTEST_CHATS:
        print("[CONTEST] Белый список пуст — конкурс не запущен", flush=True)
        return

    new_state = {}
    used_names = set()
    for chat_id in CONTEST_CHATS:
        card = None
        card_name = ''
        for _ in range(10):
            candidate = get_random_card()
            if not candidate:
                break
            name = (candidate.get('title', {}) or {}).get('rendered', '').strip()
            if name and name.lower() not in used_names:
                card = candidate
                card_name = name
                break
        if not card:
            card = get_random_card()
            card_name = ((card or {}).get('title', {}) or {}).get('rendered', '').strip() if card else ''
        if not card or not card_name:
            print(f"[CONTEST] Не удалось получить карту для chat={chat_id}", flush=True)
            continue

        used_names.add(card_name.lower())
        idx = CLUE_INDEX.get('index', 0) % len(CLUE_TYPES)
        clue_type = CLUE_TYPES[idx]
        CLUE_INDEX['index'] = (idx + 1) % len(CLUE_TYPES)

        state, img_bytes = _prepare_contest_round(card, clue_type)
        if not state:
            continue
        new_state[str(chat_id)] = state
        print(
            f"[CONTEST] chat={chat_id} clue={clue_type} карта=«{card_name}»",
            flush=True,
        )
        try:
            send_contest_clue(vk_session, chat_id, state, img_bytes)
        except Exception as e:
            print(f"[CONTEST SEND ERROR] chat={chat_id}: {e}", flush=True)

    save_json(CLUE_INDEX_FILE, CLUE_INDEX)
    CONTEST_STATE = new_state
    save_contests()
    if not new_state:
        print("[CONTEST] Не удалось запустить ни в одном чате", flush=True)

def send_contest_clue(vk_session, chat_id, state, img_bytes=None, is_hourly=False):
    clue_type = state.get('clue_type') or 'text'
    reward = int(state.get('reward') or CONTEST_FIRST_REWARD)
    hint_level = int(state.get('hint_level') or 0)
    reward_line = (
        f"Награда первому сейчас: +{reward}. Затем +{CONTEST_FOLLOWER_REWARD} в течение 2 минут."
        if is_hourly else
        f"Первый — +{reward}, ещё +{CONTEST_FOLLOWER_REWARD} всем, кто угадает в следующие 2 минуты."
    )

    if clue_type == "text" or not img_bytes:
        msg = build_text_clue_message(state, hint_level=hint_level, is_hourly=is_hourly)
        vk_session.method('messages.send', {
            'peer_id': chat_id, 'message': msg, 'random_id': rnd_id()
        })
        return

    center = None
    if state.get('crop_cx') is not None and state.get('crop_cy') is not None:
        center = (float(state['crop_cx']), float(state['crop_cy']))
    ratio = _contest_crop_ratio(clue_type, hint_level)
    blur_r = _contest_blur_radius(hint_level) if clue_type == "blur" else None
    crop, center = make_contest_crop(
        img_bytes, clue_type, center_rel=center, size_ratio=ratio, blur_radius=blur_r,
    )
    if center:
        state['crop_cx'], state['crop_cy'] = center[0], center[1]
    if not crop:
        msg = build_text_clue_message(state, hint_level=hint_level, is_hourly=is_hourly)
        vk_session.method('messages.send', {
            'peer_id': chat_id, 'message': msg, 'random_id': rnd_id()
        })
        return

    if clue_type == "blur":
        lead = "💡 Подсказка: чуть менее размытый / крупнее фрагмент!" if is_hourly else "🎯 Угадай карту!"
        body = (
            "На картинке — размытый фрагмент арта (подсказка)."
            if is_hourly else
            "На картинке — сильно размытый мелкий фрагмент арта."
        )
    else:
        lead = "💡 Подсказка: более крупный ч/б фрагмент!" if is_hourly else "🎯 Угадай карту!"
        body = (
            "На картинке — увеличенный чёрно-белый фрагмент арта."
            if is_hourly else
            "На картинке — очень мелкий чёрно-белый фрагмент арта."
        )
    clue_text = f"{lead}\n\n{body} Что это за карта?\n{reward_line}"
    if chat_platform(chat_id) == 'tg':
        bot_send(chat_id, clue_text, photo_bytes=crop, filename='clue.jpg')
        return
    attachment = upload_and_get_attachment(vk_session, crop, 'clue.jpg', chat_id)
    vk_session.method('messages.send', {
        'peer_id': chat_id,
        'message': clue_text,
        'attachment': attachment,
        'random_id': rnd_id(),
    })

def normalize_text(text):
    return re.sub(r'\s+', ' ', text.strip().lower())

def _contest_winners(state):
    winners = state.get('winners')
    if not isinstance(winners, list):
        winners = []
        state['winners'] = winners
    return winners

def _user_already_won(state, user_id):
    uid = str(user_id)
    return any(str(w.get('user_id')) == uid for w in _contest_winners(state))

def reveal_contest_answer(vk_session, chat_id, state, reason='delay'):
    """Публикует название и арт карты после окна догоняющих / в 23:55."""
    if state.get('revealed'):
        return
    state['revealed'] = True
    card_name = state.get('card_name') or '???'
    winners = _contest_winners(state)
    if winners:
        lines = [f"🃏 Это «{card_name}»!", ""]
        for i, w in enumerate(winners, 1):
            mark = "🥇" if i == 1 else "•"
            lines.append(f"{mark} {w.get('name', '???')} — +{w.get('reward', 0)}")
        if reason == 'timeout' and len(winners) == 1:
            lines.append("\n⏰ Окно на +5 закрыто (конец дня).")
        msg = "\n".join(lines)
    else:
        msg = f"⏰ Время вышло! Никто не угадал.\nЭто была карта «{card_name}»."
    try:
        vk_session.method('messages.send', {
            'peer_id': chat_id, 'message': msg, 'random_id': rnd_id()
        })
        img, _ = download_card_image_fast(card_name)
        if img:
            card_jpeg = prepare_card_square_jpeg(img)
            if chat_platform(chat_id) == 'tg':
                bot_send(chat_id, card_name, photo_bytes=card_jpeg, filename='card.jpg')
            else:
                attachment = upload_and_get_attachment(vk_session, card_jpeg, 'card.jpg', chat_id)
                vk_session.method('messages.send', {
                    'peer_id': chat_id, 'message': card_name,
                    'attachment': attachment, 'random_id': rnd_id()
                })
    except Exception as e:
        print(f"[CONTEST REVEAL ERROR] chat={chat_id}: {e}", flush=True)

def check_contest_answer(vk_session, peer_id, user_id, user_name, text):
    state = CONTEST_STATE.get(str(peer_id))
    if not state or state.get('revealed'):
        return False
    if normalize_text(text) != normalize_text(state.get('card_name') or ''):
        return False
    if _user_already_won(state, user_id):
        return False
    user_name = user_name or get_user_name(vk_session, user_id)

    now = moscow_now()
    winners = _contest_winners(state)

    # Первый угадавший: +25 (или удвоенная награда), карта ещё 2 минуты скрыта
    if not state.get('guessed'):
        reward = int(state.get('reward') or CONTEST_FIRST_REWARD)
        state['guessed'] = True
        state['first_guess_at'] = now.isoformat()
        state['first_guesser_id'] = user_id
        state['first_guesser_name'] = user_name
        winners.append({
            'user_id': user_id, 'name': user_name, 'reward': reward, 'place': 1,
        })
        save_contests()
        add_score(peer_id, user_id, user_name, reward)
        delay_min = max(1, CONTEST_REVEAL_DELAY_SEC // 60)
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': (
                f"🎉 {user_name} угадал(а) первым(ой)! +{reward} баллов.\n"
                f"У остальных есть {delay_min} мин., чтобы тоже написать название — "
                f"+{CONTEST_FOLLOWER_REWARD} каждому.\n"
                f"Карту покажем через {delay_min} мин."
            ),
            'random_id': rnd_id(),
        })
        return True

    # Догоняющие в окне CONTEST_REVEAL_DELAY_SEC после первого
    first_at = _parse_iso(state.get('first_guess_at'))
    if not first_at:
        return False
    if (now - first_at).total_seconds() > CONTEST_REVEAL_DELAY_SEC:
        return False

    reward = CONTEST_FOLLOWER_REWARD
    winners.append({
        'user_id': user_id, 'name': user_name, 'reward': reward, 'place': len(winners) + 1,
    })
    save_contests()
    add_score(peer_id, user_id, user_name, reward)
    vk_session.method('messages.send', {
        'peer_id': peer_id,
        'message': f"✅ {user_name} тоже угадал(а)! +{reward} баллов.",
        'random_id': rnd_id(),
    })
    return True

def _parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ts))
    except Exception:
        return None

def process_delayed_contest_reveals(vk_session):
    """Через 2 минуты после первого правильного ответа — показать карту."""
    now = moscow_now()
    changed = False
    for chat_id_str, state in list(CONTEST_STATE.items()):
        if not state or state.get('revealed') or not state.get('guessed'):
            continue
        first_at = _parse_iso(state.get('first_guess_at'))
        if not first_at:
            continue
        if (now - first_at).total_seconds() < CONTEST_REVEAL_DELAY_SEC:
            continue
        chat_id = to_chat_key(chat_id_str) or chat_id_str
        reveal_contest_answer(vk_session, chat_id, state, reason='delay')
        changed = True
        print(f"[CONTEST REVEAL] chat={chat_id} карта=«{state.get('card_name')}»", flush=True)
    if changed:
        save_contests()

def process_hourly_contest_hints(vk_session):
    """Каждые 30 мин без ответа: новая подсказка; x2 награды раз в час (каждая 2-я)."""
    now = moscow_now()
    changed = False
    for chat_id_str, state in list(CONTEST_STATE.items()):
        if not state or state.get('guessed') or state.get('revealed'):
            continue
        anchor = _parse_iso(state.get('last_hint_at')) or _parse_iso(state.get('started_at'))
        if not anchor:
            continue
        elapsed = (now - anchor).total_seconds()
        if elapsed < HINT_INTERVAL_SEC:
            continue

        state['hint_level'] = int(state.get('hint_level') or 0) + 1
        # Удвоение раз в ~час, чтобы при шаге 30 мин награда не раздувалась
        if state['hint_level'] % 2 == 0:
            state['reward'] = int(state.get('reward') or CONTEST_FIRST_REWARD) * 2
        state['last_hint_at'] = now.isoformat()
        changed = True
        chat_id = to_chat_key(chat_id_str) or chat_id_str
        try:
            img_bytes = None
            if state.get('clue_type') in ('blur', 'fragment'):
                img_bytes = fetch_contest_image(state)
            send_contest_clue(vk_session, chat_id, state, img_bytes=img_bytes, is_hourly=True)
            print(
                f"[CONTEST HINT] chat={chat_id} level={state['hint_level']} "
                f"reward={state['reward']} type={state.get('clue_type')}",
                flush=True,
            )
        except Exception as e:
            print(f"[CONTEST HINT ERROR] chat={chat_id}: {e}", flush=True)
            traceback.print_exc()
    if changed:
        save_contests()

def end_contest_timeout(vk_session):
    """23:55 — раскрыть всё, что ещё не раскрыто (с победителями или без)."""
    changed = False
    for chat_id_str, state in CONTEST_STATE.items():
        if state.get('revealed'):
            continue
        chat_id = to_chat_key(chat_id_str) or chat_id_str
        reveal_contest_answer(vk_session, chat_id, state, reason='timeout')
        changed = True
    if changed:
        save_contests()
        print("[CONTEST] Тайм-аут: ответы раскрыты", flush=True)

# ==================== УПРАВЛЕНИЕ БЕЛЫМ СПИСКОМ ЧАТОВ ====================

def is_owner(user_id, chat_key=None, platform=None):
    try:
        uid = int(user_id)
    except Exception:
        return False
    plat = platform or (chat_platform(chat_key) if chat_key is not None else 'vk')
    if plat == 'tg':
        return bool(TELEGRAM_OWNER_ID) and uid == int(TELEGRAM_OWNER_ID)
    return bool(OWNER_ID) and uid == int(OWNER_ID)

# ==================== !инфо / !промокоды ====================

def format_info_links():
    if not INFO_LINKS:
        return "ℹ️ Пока нет сохранённых ссылок.\nАдмин: !инфо + Название | https://..."
    lines = ["ℹ️ Полезные паблики и ссылки:"]
    for i, item in enumerate(INFO_LINKS, 1):
        lines.append(f"{i}. {item['title']}\n{item['url']}")
    return "\n\n".join(lines)

def format_promocodes():
    if not PROMOCODES:
        return "🎟 Сейчас нет активных промокодов.\nАдмин: !промо + текст"
    lines = ["🎟 Актуальные промокоды:\n"]
    for i, item in enumerate(PROMOCODES, 1):
        lines.append(f"{i}. {item['text']}")
    return "\n".join(lines)

def add_info_link(title, url):
    title = (title or '').strip()
    url = (url or '').strip()
    if not title or not url:
        return False, "Нужны название и ссылка.\nПример: !инфо + Берсерк | https://vk.com/..."
    if not re.match(r'^https?://', url, re.I):
        return False, "Ссылка должна начинаться с http:// или https://"
    INFO_LINKS.append({'title': title, 'url': url})
    save_bot_state(sync_gist=True, flush_now=True)
    return True, f"✅ Добавлено (#{len(INFO_LINKS)}): {title}"

def remove_info_link(index_1based):
    try:
        idx = int(index_1based) - 1
    except Exception:
        return False, "Укажите номер пункта, например: !инфо - 2"
    if idx < 0 or idx >= len(INFO_LINKS):
        return False, f"Нет пункта №{index_1based}. Сейчас в списке: {len(INFO_LINKS)}"
    removed = INFO_LINKS.pop(idx)
    save_bot_state(sync_gist=True, flush_now=True)
    return True, f"✅ Удалено: {removed['title']}"

def add_promocode(text):
    text = (text or '').strip()
    if not text:
        return False, "Укажите текст промокода.\nПример: !промо + CODE26 — скидка до 30.11"
    PROMOCODES.append({'text': text})
    save_bot_state(sync_gist=True, flush_now=True)
    return True, f"✅ Промокод добавлен (#{len(PROMOCODES)})"

def remove_promocode(index_1based):
    try:
        idx = int(index_1based) - 1
    except Exception:
        return False, "Укажите номер, например: !промо - 1"
    if idx < 0 or idx >= len(PROMOCODES):
        return False, f"Нет промокода №{index_1based}. Сейчас: {len(PROMOCODES)}"
    removed = PROMOCODES.pop(idx)
    save_bot_state(sync_gist=True, flush_now=True)
    return True, f"✅ Удалено: {removed['text']}"

def handle_info_command(vk_session, peer_id, user_id, text_clean):
    """!инфо | !инфо + Название | url | !инфо - N"""
    body = text_clean[len("!инфо"):].strip()
    if not body:
        vk_session.method('messages.send', {
            'peer_id': peer_id, 'message': format_info_links(), 'random_id': rnd_id()
        })
        return

    if not is_owner(user_id, peer_id):
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': "❌ Менять список ссылок может только владелец бота.\nСмотреть: !инфо",
            'random_id': rnd_id(),
        })
        return

    if body.startswith('+'):
        payload = body[1:].strip()
        if '|' not in payload:
            msg = "Формат: !инфо + Название | https://vk.com/..."
        else:
            title, url = [x.strip() for x in payload.split('|', 1)]
            _, msg = add_info_link(title, url)
    elif body.startswith('-'):
        _, msg = remove_info_link(body[1:].strip())
    else:
        msg = (
            "Команды:\n"
            "!инфо — список\n"
            "!инфо + Название | https://... — добавить\n"
            "!инфо - 2 — удалить пункт №2"
        )
    vk_session.method('messages.send', {
        'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()
    })

def handle_promo_command(vk_session, peer_id, user_id, text_clean, prefix):
    """!промокоды / !промо | + текст | - N"""
    body = text_clean[len(prefix):].strip()
    if not body:
        vk_session.method('messages.send', {
            'peer_id': peer_id, 'message': format_promocodes(), 'random_id': rnd_id()
        })
        return

    if not is_owner(user_id, peer_id):
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': "❌ Менять промокоды может только владелец бота.\nСмотреть: !промокоды",
            'random_id': rnd_id(),
        })
        return

    if body.startswith('+'):
        _, msg = add_promocode(body[1:].strip())
    elif body.startswith('-'):
        _, msg = remove_promocode(body[1:].strip())
    else:
        msg = (
            "Команды:\n"
            "!промокоды — список\n"
            "!промо + CODE — описание — добавить\n"
            "!промо - 1 — удалить №1"
        )
    vk_session.method('messages.send', {
        'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()
    })

def add_contest_chat(peer_id):
    chat_key = to_chat_key(peer_id)
    if chat_key and chat_key not in CONTEST_CHATS:
        CONTEST_CHATS.append(chat_key)
        save_bot_state(sync_gist=True, flush_now=True)
        print(f"[CONTEST CHATS] +{chat_key}; всего={len(CONTEST_CHATS)}", flush=True)
        return True
    return False

def remove_contest_chat(peer_id):
    chat_key = to_chat_key(peer_id) or peer_id
    if chat_key in CONTEST_CHATS:
        CONTEST_CHATS.remove(chat_key)
        CONTEST_STATE.pop(str(chat_key), None)
        save_bot_state(sync_gist=True, flush_now=True)
        print(f"[CONTEST CHATS] -{peer_id}; всего={len(CONTEST_CHATS)}", flush=True)
        return True
    return False

def show_contest_chats(vk_session, peer_id):
    if not CONTEST_CHATS:
        msg = "📋 Белый список пуст.\nНапишите «!конкурс +» в чате, чтобы добавить его."
    else:
        lines = [f"📋 Чаты в конкурсе ({len(CONTEST_CHATS)}):"]
        for i, cid in enumerate(CONTEST_CHATS, 1):
            tag = " ← этот чат" if str(cid) == str(peer_id) else ""
            lines.append(f"{i}. {cid}{tag}")
        msg = "\n".join(lines)
    vk_session.method('messages.send', {'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()})

# ==================== РЕЙТИНГ ЧАТА (С АВТОСБРОСОМ 1-ГО ЧИСЛА) ====================

def reset_chat_scores(chat_id_str, persist=True):
    if chat_id_str in CHAT_SCORES:
        for uid in list(CHAT_SCORES[chat_id_str].keys()):
            if uid != '_reset_month':
                if isinstance(CHAT_SCORES[chat_id_str][uid], dict):
                    CHAT_SCORES[chat_id_str][uid]['score'] = 0
        CHAT_SCORES[chat_id_str]['_reset_month'] = moscow_now().strftime('%Y-%m')
        if persist:
            save_contests()
        print(f"[SCORES] Рейтинг чата {chat_id_str} сброшен (1-е число)", flush=True)

def reset_all_scores(persist=True):
    if not CHAT_SCORES:
        return
    current_month = moscow_now().strftime('%Y-%m')
    for chat_id_str in list(CHAT_SCORES.keys()):
        reset_chat_scores(chat_id_str, persist=False)
    if persist:
        save_contests()
    print(f"[SCORES] Полный сброс всех рейтингов ({current_month})", flush=True)

def check_monthly_reset(chat_id_str):
    """Ленивый сброс при обращении к рейтингу; дубли месячного отчёта режет CONTEST_META."""
    current_month = moscow_now().strftime('%Y-%m')
    if chat_id_str not in CHAT_SCORES:
        CHAT_SCORES[chat_id_str] = {'_reset_month': current_month}
        return
    if CHAT_SCORES[chat_id_str].get('_reset_month') != current_month:
        # Если плановый отчёт за этот месяц ещё не ушёл — не молча обнуляем
        if CONTEST_META.get('last_monthly_report') == current_month:
            reset_chat_scores(chat_id_str)

def format_month_leaders(chat_id_str, month_label=None):
    scores = CHAT_SCORES.get(chat_id_str, {})
    entries = [
        (uid, data) for uid, data in scores.items()
        if uid != '_reset_month' and isinstance(data, dict) and int(data.get('score') or 0) > 0
    ]
    entries.sort(key=lambda x: x[1].get('score', 0), reverse=True)
    title = month_label or "прошедший месяц"
    if not entries:
        return f"📊 Итоги рейтинга за {title}:\n\nНикто не набрал очков."
    lines = [f"📊 Итоги рейтинга за {title}:\n"]
    for i, (uid, data) in enumerate(entries[:15], 1):
        medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"{i}."
        lines.append(f"{medal} {data.get('name', '???')} — {data.get('score', 0)} баллов")
    lines.append(f"\nВсего игроков с очками: {len(entries)}")
    lines.append("Рейтинг будет обнулён. Новый месяц — новый сезон!")
    return "\n".join(lines)

def process_monthly_score_reset(vk_session):
    """
    Смена месяца (Europe/Moscow): отчёт лидеров → затем сброс.
    Флаг CONTEST_META['last_monthly_report'] = 'YYYY-MM' защищает от повторов.
    """
    global CONTEST_META
    now = moscow_now()
    current_month = now.strftime('%Y-%m')
    last = CONTEST_META.get('last_monthly_report')
    if last == current_month:
        return
    # Первый запуск в середине месяца — только зафиксировать флаг, без обнуления
    if not last:
        CONTEST_META['last_monthly_report'] = current_month
        save_contests()
        return

    # Подпись прошедшего месяца
    prev = (now.replace(day=1) - datetime.timedelta(days=1))
    prev_label = prev.strftime('%m.%Y')

    chat_ids = set(str(c) for c in CONTEST_CHATS)
    chat_ids.update(str(k) for k in CHAT_SCORES.keys())
    sent_ok = True
    summaries = []

    for chat_id_str in sorted(chat_ids):
        try:
            refresh_chat_names(vk_session, chat_id_str)
        except Exception:
            pass
        msg = format_month_leaders(chat_id_str, month_label=prev_label)
        summaries.append(f"Чат {chat_id_str}:\n{msg}")
        try:
            vk_session.method('messages.send', {
                'peer_id': to_chat_key(chat_id_str) or chat_id_str,
                'message': msg,
                'random_id': rnd_id(),
            })
        except Exception as e:
            sent_ok = False
            print(f"[MONTHLY REPORT ERROR] chat={chat_id_str}: {e}", flush=True)

    if ADMIN_VK_ID:
        admin_msg = "📢 Месячный отчёт рейтингов\n\n" + "\n\n———\n\n".join(summaries[:20])
        try:
            bot_send(f"vk:{ADMIN_VK_ID}", admin_msg[:4000])
        except Exception as e:
            print(f"[MONTHLY REPORT ADMIN ERROR] {e}", flush=True)
            # ЛС админу не блокирует сброс, если чаты уже получили отчёт
    if TELEGRAM_OWNER_ID:
        admin_msg = "📢 Месячный отчёт рейтингов\n\n" + "\n\n———\n\n".join(summaries[:20])
        try:
            bot_send(f"tg:{TELEGRAM_OWNER_ID}", admin_msg[:4000])
        except Exception as e:
            print(f"[MONTHLY REPORT TG ADMIN ERROR] {e}", flush=True)

    if not sent_ok and chat_ids:
        print("[MONTHLY REPORT] Есть ошибки отправки в чаты — сброс отложен", flush=True)
        return

    reset_all_scores(persist=False)
    CONTEST_META['last_monthly_report'] = current_month
    save_contests()
    print(f"[MONTHLY RESET] Отчёт отправлен, рейтинги сброшены ({current_month})", flush=True)

def add_score(chat_id, user_id, user_name, points):
    chat_id_str = str(chat_id)
    user_id_str = str(user_id)
    check_monthly_reset(chat_id_str)
    if user_id_str not in CHAT_SCORES[chat_id_str] or not isinstance(CHAT_SCORES[chat_id_str][user_id_str], dict):
        CHAT_SCORES[chat_id_str][user_id_str] = {'name': user_name, 'score': 0}
    CHAT_SCORES[chat_id_str][user_id_str]['name'] = user_name
    CHAT_SCORES[chat_id_str][user_id_str]['score'] += points
    save_contests()

def maybe_award_command_score(vk_session, peer_id, user_id):
    """+5 за полезные команды в чатах конкурса (не больше 3 начислений в сутки)."""
    if (to_chat_key(peer_id) or peer_id) not in CONTEST_CHATS:
        return False
    if not user_id or int(user_id) <= 0:
        return False

    chat_id_str = str(peer_id)
    user_id_str = str(user_id)
    check_monthly_reset(chat_id_str)
    user_name = get_user_name(vk_session, user_id)
    if user_id_str not in CHAT_SCORES[chat_id_str] or not isinstance(CHAT_SCORES[chat_id_str][user_id_str], dict):
        CHAT_SCORES[chat_id_str][user_id_str] = {'name': user_name, 'score': 0}

    entry = CHAT_SCORES[chat_id_str][user_id_str]
    today = moscow_now().strftime('%Y-%m-%d')
    if entry.get('cmd_score_day') != today:
        entry['cmd_score_day'] = today
        entry['cmd_score_count'] = 0
    used = int(entry.get('cmd_score_count') or 0)
    if used >= COMMAND_SCORE_DAILY_LIMIT:
        return False

    entry['name'] = user_name
    entry['score'] = int(entry.get('score') or 0) + COMMAND_SCORE
    entry['cmd_score_count'] = used + 1
    save_contests()
    return True

def fetch_users_names(vk_session, user_ids):
    if not user_ids:
        return {}
    if getattr(vk_session, 'platform', 'vk') == 'tg':
        return {}
    names = {}
    try:
        result = vk_session.method('users.get', {'user_ids': ','.join(str(uid) for uid in user_ids)})
        users = result if isinstance(result, list) else result.get('response', [])
        for u in users:
            uid = str(u.get('id', ''))
            full = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
            if uid and full:
                names[uid] = full
    except Exception as e:
        print(f"[NAMES FETCH ERROR] {e}", flush=True)
    return names

def refresh_chat_names(vk_session, chat_id_str):
    if chat_platform(chat_id_str) == 'tg':
        return
    chat_data = CHAT_SCORES.get(chat_id_str, {})
    user_ids = [uid for uid in chat_data.keys() if uid != '_reset_month' and uid.isdigit()]
    if not user_ids:
        return
    vk_names_session = vk_session
    if getattr(vk_session, 'platform', 'vk') != 'vk':
        vk_names_session = BotSession('vk', VK_SESSION)
    fresh_names = fetch_users_names(vk_names_session, user_ids)
    updated = False
    for uid in user_ids:
        new_name = fresh_names.get(uid)
        if new_name and chat_data[uid].get('name') != new_name:
            chat_data[uid]['name'] = new_name
            updated = True
    if updated:
        save_contests()

def show_top(vk_session, peer_id):
    chat_id_str = str(peer_id)
    check_monthly_reset(chat_id_str)
    refresh_chat_names(vk_session, chat_id_str)
    scores = CHAT_SCORES.get(chat_id_str, {})
    entries = [(uid, data) for uid, data in scores.items() if uid != '_reset_month' and isinstance(data, dict)]
    entries.sort(key=lambda x: x[1].get('score', 0), reverse=True)

    if not entries:
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': (
                "📊 Рейтинг чата пуст.\n"
                f"«Угадай карту»: +{CONTEST_FIRST_REWARD} первому, "
                f"+{CONTEST_FOLLOWER_REWARD} за 2 минуты после него.\n"
                f"Полезные команды (!бго, !колода, !промокоды…): +{COMMAND_SCORE}, "
                f"до {COMMAND_SCORE_DAILY_LIMIT} раз в сутки."
            ),
            'random_id': rnd_id()
        })
        return

    lines = ["📊 Рейтинг чата за этот месяц:\n"]
    for i, (uid, data) in enumerate(entries[:10], 1):
        medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"{i}."
        name = data.get('name', '???')
        score = data.get('score', 0)
        lines.append(f"{medal} {name} — {score} баллов")
    lines.append(f"\nВсего игроков: {len(entries)}")
    lines.append(
        f"\nКак копить: угадай карту (+{CONTEST_FIRST_REWARD}/+{CONTEST_FOLLOWER_REWARD}), "
        f"команды боту (+{COMMAND_SCORE}, до {COMMAND_SCORE_DAILY_LIMIT}/сутки)."
    )
    lines.append("📅 Сброс рейтинга — 1-го числа каждого месяца")
    vk_session.method('messages.send', {'peer_id': peer_id, 'message': "\n".join(lines), 'random_id': rnd_id()})

# ==================== ПЛАНИРОВЩИКИ ====================

def contest_scheduler(vk_session):
    """Старт/финиш викторины, почасовые подсказки и месячный отчёт+сброс."""
    last_start = None
    last_end = None
    last_hint_tick = None
    while True:
        try:
            now = moscow_now()
            today = now.strftime('%Y-%m-%d')
            minute_key = now.strftime('%Y-%m-%d %H:%M')

            if now.hour == 20 and now.minute == 0 and last_start != today:
                last_start = today
                start_contest(vk_session)
            if now.hour == 23 and now.minute == 55 and last_end != today:
                last_end = today
                end_contest_timeout(vk_session)

            # Раз в минуту: отложенное раскрытие, подсказки, смена месяца
            if last_hint_tick != minute_key:
                last_hint_tick = minute_key
                process_delayed_contest_reveals(vk_session)
                process_hourly_contest_hints(vk_session)
                process_monthly_score_reset(vk_session)
        except Exception as e:
            print(f"[SCHEDULER ERROR] {e}", flush=True)
            traceback.print_exc()
        time.sleep(20)

def monthly_reset_scheduler(vk_session=None):
    """Совместимость: месячный сброс теперь в contest_scheduler."""
    if vk_session is None:
        return
    while True:
        try:
            process_monthly_score_reset(vk_session)
        except Exception as e:
            print(f"[MONTHLY RESET ERROR] {e}", flush=True)
        time.sleep(1800)

# ==================== ОБРАБОТКА СООБЩЕНИЙ ====================

def get_user_name(vk_session, user_id):
    uid = str(user_id or '')
    platform = getattr(vk_session, 'platform', 'vk')
    cache_key = f"{platform}:{uid}" if uid else ''
    if cache_key and cache_key in USER_NAME_CACHE:
        return USER_NAME_CACHE[cache_key]
    if uid and uid in USER_NAME_CACHE and platform == 'vk':
        return USER_NAME_CACHE[uid]
    if platform == 'tg':
        return "Игрок"
    try:
        result = vk_session.method('users.get', {'user_ids': user_id})
        users = result if isinstance(result, list) else result.get('response', [])
        if users:
            name = f"{users[0].get('first_name', '')} {users[0].get('last_name', '')}".strip()
            if uid and name:
                USER_NAME_CACHE[uid] = name
                USER_NAME_CACHE[f"vk:{uid}"] = name
            return name or "Игрок"
    except:
        pass
    return "Игрок"

def format_bot_commands():
    """Справка по всем командам бота для !команды."""
    return "\n".join([
        "📋 Команды бота Easy-Play Bot BGO",
        "",
        "🃏 Карты",
        "!бго <имя> — карта Берсерк Герои. Пример: !бго Афари",
        "Если найдено несколько карт — ответьте номером из списка.",
        "",
        "🗂 Колоды",
        "!колода <герой> — колода с лучшим винрейтом. Пример: !колода Афари",
        "!deck <код> — показать колоду по коду BHD1",
        "Можно просто прислать код колоды BHD1 без команды.",
        "",
        "ℹ️ Справка",
        "!команды — этот список",
        "В Telegram те же команды можно писать через /: /бго Афари",
        "!инфо — полезные ссылки и паблики",
        "!промокоды — актуальные промокоды",
        "!топ — рейтинг чата за месяц",
        "",
        "🎯 Конкурс «Угадай карту»",
        "Каждый день в 20:00 в чатах конкурса. Пишите название карты в чат.",
        f"Первый верный ответ: +{CONTEST_FIRST_REWARD}, кто успеет за 2 минуты: +{CONTEST_FOLLOWER_REWARD}.",
        f"Полезные команды: +{COMMAND_SCORE}, до {COMMAND_SCORE_DAILY_LIMIT} раз в сутки.",
        "",
        "🔐 Только владелец",
        "!конкурс + / !конкурс - — включить или выключить конкурс в этом чате",
        "!конкурс список — чаты с конкурсом",
        "!инфо + Название | ссылка — добавить ссылку",
        "!инфо - N — удалить ссылку №N",
        "!промо + текст — добавить промокод",
        "!промо - N — удалить промокод №N",
        "!кэш — справка по кэшу картинок",
        "!кэш сброс — сбросить кэш после баланс-патча",
    ])

def handle_message(vk_session, message_obj):
    raw_text = message_obj.get('text', '').strip()
    peer_id  = to_chat_key(message_obj.get('peer_id')) or message_obj.get('peer_id')
    user_id  = message_obj.get('from_id')
    incoming_name = (message_obj.get('user_name') or '').strip()
    if incoming_name and user_id:
        USER_NAME_CACHE[f"{chat_platform(peer_id)}:{user_id}"] = incoming_name

    text_clean = re.sub(r'\[club\d+\|@?[^\]]+\]\s*', '', raw_text).strip()
    if chat_platform(peer_id) == 'tg':
        text_clean = normalize_telegram_text(text_clean)
    text_lower = text_clean.lower()

    if text_lower in ("!команды", "!commands", "!help", "!помощь", "!бот"):
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': format_bot_commands(),
            'random_id': rnd_id(),
        })
        maybe_award_command_score(vk_session, peer_id, user_id)
        return

    if text_lower in (
        "!конкурс +", "!конкурс+", "!конкурс добавить",
        "!конкурс вкл", "!конкурс включить",
    ):
        if is_owner(user_id, peer_id):
            added = add_contest_chat(peer_id)
            msg = (
                "✅ Чат добавлен в конкурс! Каждый день в 20:00 — «Угадай карту».\n"
                "Список чатов сохранён в облако (GitHub Gist)."
                if added else
                "ℹ️ Этот чат уже в конкурсе."
            )
        else:
            msg = "❌ Только владелец бота может управлять конкурсом."
        vk_session.method('messages.send', {'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()})
        return

    if text_lower in (
        "!конкурс -", "!конкурс-", "!конкурс удалить",
        "!конкурс выкл", "!конкурс выключить",
    ):
        if is_owner(user_id, peer_id):
            removed = remove_contest_chat(peer_id)
            msg = (
                "✅ Чат удалён из конкурса. Список обновлён в облаке."
                if removed else
                "ℹ️ Этого чата не было в конкурсе."
            )
        else:
            msg = "❌ Только владелец бота может управлять конкурсом."
        vk_session.method('messages.send', {'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()})
        return

    if text_lower in ("!конкурс список", "!конкурс"):
        if is_owner(user_id, peer_id):
            show_contest_chats(vk_session, peer_id)
        else:
            vk_session.method('messages.send', {
                'peer_id': peer_id, 'message': "❌ Только владелец бота может смотреть список чатов.",
                'random_id': rnd_id()
            })
        return

    if text_lower in ("!кэш", "!кэш сброс", "!cache", "!cache reset"):
        if not is_owner(user_id, peer_id):
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': "❌ Сбрасывать кэш может только владелец бота.",
                'random_id': rnd_id(),
            })
            return
        if text_lower in ("!кэш", "!cache"):
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': (
                    "Кэш картинок ускоряет !бго / !колода.\n"
                    "После баланс-патча, когда на сайте заменили изображения, напишите:\n"
                    "!кэш сброс"
                ),
                'random_id': rnd_id(),
            })
            return
        clear_image_caches(reason="owner")
        _refresh_game_db_async()
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': "✅ Кэш картинок сброшен. Следующие запросы скачают актуальные изображения с сайта.",
            'random_id': rnd_id(),
        })
        return

    # Ответ номером на список карт после !бго
    choice_result = try_handle_card_choice_reply(vk_session, peer_id, user_id, text_clean)
    if choice_result:
        if choice_result == 'sent':
            maybe_award_command_score(vk_session, peer_id, user_id)
        return

    if text_lower == "!инфо" or text_lower.startswith("!инфо ") or text_lower.startswith("!инфо+") or text_lower.startswith("!инфо-"):
        # нормализуем "!инфо+" / "!инфо-" → с пробелом для парсера
        cmd = text_clean
        if text_lower.startswith("!инфо+") or text_lower.startswith("!инфо-"):
            cmd = "!инфо " + text_clean[len("!инфо"):].lstrip()
        handle_info_command(vk_session, peer_id, user_id, cmd)
        maybe_award_command_score(vk_session, peer_id, user_id)
        return

    if (
        text_lower == "!промокоды" or text_lower.startswith("!промокоды ")
        or text_lower == "!промо" or text_lower.startswith("!промо ")
        or text_lower.startswith("!промо+") or text_lower.startswith("!промо-")
        or text_lower.startswith("!промокоды+") or text_lower.startswith("!промокоды-")
    ):
        if text_lower.startswith("!промокоды"):
            prefix = "!промокоды"
            cmd = text_clean
            if text_lower.startswith("!промокоды+") or text_lower.startswith("!промокоды-"):
                cmd = "!промокоды " + text_clean[len("!промокоды"):].lstrip()
        else:
            prefix = "!промо"
            cmd = text_clean
            if text_lower.startswith("!промо+") or text_lower.startswith("!промо-"):
                cmd = "!промо " + text_clean[len("!промо"):].lstrip()
        handle_promo_command(vk_session, peer_id, user_id, cmd, prefix)
        maybe_award_command_score(vk_session, peer_id, user_id)
        return

    # Викторина: без баллов за обычные сообщения; имя VK берём только при верном ответе
    if peer_id in CONTEST_CHATS and user_id and int(user_id) > 0:
        if check_contest_answer(vk_session, peer_id, user_id, incoming_name or None, text_clean):
            return

    if text_lower in ("!топ", "!top"):
        show_top(vk_session, peer_id)
        return

    # !колода <Герой> — колода с лучшим винрейтом / числом игр
    if text_lower.startswith("!колода"):
        hero_query = text_clean[len("!колода"):].strip()
        if not hero_query:
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': "Использование: !колода <имя героя>\nПример: !колода Афари",
                'random_id': rnd_id(),
            })
            return
        try:
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': f"🔎 Ищу колоду «{hero_query}» с лучшим винрейтом…",
                'random_id': rnd_id(),
            })
            best = find_best_public_deck(hero_query)
            if not best:
                vk_session.method('messages.send', {
                    'peer_id': peer_id,
                    'message': f"Колоды героя «{hero_query}» не найдены на ep-ccg.ru.",
                    'random_id': rnd_id(),
                })
                return
            game_code = str(best.get('game_code') or '').strip()
            if game_code:
                img_bytes, hero_name, total, _ = render_deck_image_from_base64(game_code)
            else:
                hero_name, total, rows = build_rows_from_deck_json(best.get('deck_json') or {}, hero_query)
                if not rows:
                    raise ValueError('Пустая колода')
                img_bytes = build_deck_image(hero_name, total, 60, rows)
            caption = format_deck_caption(best, game_code)
            send_deck_image(vk_session, peer_id, img_bytes, caption)
            maybe_award_command_score(vk_session, peer_id, user_id)
        except Exception as e:
            print(f"[KOLODA ERROR] {e}", flush=True)
            traceback.print_exc()
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': f"Не удалось собрать колоду: {e}",
                'random_id': rnd_id(),
            })
        return

    # !deck <Base64> или просто валидный Base64-код колоды BHD1
    deck_code_candidate = None
    if text_lower.startswith("!deck"):
        deck_code_candidate = text_clean[5:].strip()
        if not deck_code_candidate:
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': "Использование:\n!deck <Base64-код колоды>\nили просто пришлите код колоды BHD1\n\nТакже: !колода <Герой>",
                'random_id': rnd_id(),
            })
            return
    elif looks_like_deck_base64(text_clean):
        deck_code_candidate = text_clean.strip()

    if deck_code_candidate is not None:
        try:
            img_bytes, _, _, _ = render_deck_image_from_base64(deck_code_candidate)
            # Код пользователь уже прислал — в ответе только картинка дек-листа
            send_deck_image(vk_session, peer_id, img_bytes, " ")
            maybe_award_command_score(vk_session, peer_id, user_id)
        except Exception as e:
            print(f"[DECK B64 ERROR] {e}", flush=True)
            traceback.print_exc()
            vk_session.method('messages.send', {
                'peer_id': peer_id,
                'message': f"Не удалось декодировать колоду: {e}",
                'random_id': rnd_id(),
            })
        return

    chosen_command = None
    if text_lower.startswith("!бго "):
        chosen_command = "!бго"
    if not chosen_command:
        return

    card_query = text_clean[len(chosen_command) + 1:].strip()
    if not card_query:
        vk_session.method('messages.send', {
            'peer_id': peer_id,
            'message': f"Использование: {chosen_command} <имя карты>\nПример: {chosen_command} Афари",
            'random_id': rnd_id(),
        })
        return

    status, payload = resolve_card_query(card_query)
    if status == 'choices':
        set_pending_card_choice(peer_id, user_id, chosen_command, payload, query=card_query)
        lines = [f"🔎 По запросу «{card_query}» найдено несколько карт:"]
        for i, title in enumerate(payload, 1):
            lines.append(f"{i}. {title}")
        lines.append("\nОтветьте номером, например: 1")
        lines.append(f"Или уточните: {chosen_command} <точное имя>")
        vk_session.method('messages.send', {
            'peer_id': peer_id, 'message': "\n".join(lines), 'random_id': rnd_id()
        })
        return
    if status == 'none':
        msg = f"Карта не найдена: «{card_query}»"
        if payload:
            set_pending_card_choice(peer_id, user_id, chosen_command, payload, query=card_query)
            msg += "\n\nВозможно, вы имели в виду:"
            for i, title in enumerate(payload, 1):
                msg += f"\n{i}. {title}"
            msg += "\n\nОтветьте номером, например: 1"
        vk_session.method('messages.send', {
            'peer_id': peer_id, 'message': msg, 'random_id': rnd_id()
        })
        return

    clear_pending_card_choice(peer_id, user_id)
    ok = send_resolved_card(vk_session, peer_id, chosen_command, payload, card_query=card_query)
    if ok:
        maybe_award_command_score(vk_session, peer_id, user_id)

def _safe_handle(vk_session, message_obj):
    try:
        handle_message(vk_session, message_obj)
    except Exception as e:
        print(f"[HANDLE ERROR] {e}", flush=True)
        traceback.print_exc()
        try:
            peer_id = message_obj.get('peer_id')
            if peer_id:
                vk_session.method('messages.send', {
                    'peer_id': peer_id, 'message': f"⚠️ Ошибка: {e}", 'random_id': rnd_id()
                })
        except:
            pass

# ==================== ОСНОВНОЙ БОТ ====================

def run_flask_server():
    """Фоновый Flask: отвечает на пинги Render, чтобы процесс не убивали за «тишину»."""
    port = int(os.environ.get('PORT', 5000))
    print(f"[FLASK] Health-check на 0.0.0.0:{port}", flush=True)
    app.run(host='0.0.0.0', port=port, use_reloader=False, threaded=True)

def revalidate_cached_images():
    """Раз в сутки: если файл на сайте сменился при той же ссылке — сбрасываем кэш картинок."""
    folder = os.path.join(CACHE_DIR, "img")
    if not os.path.isdir(folder):
        return
    changed = 0
    checked = 0
    try:
        names = [n for n in os.listdir(folder) if n.endswith(".meta")]
    except Exception:
        return
    for name in names:
        meta_path = os.path.join(folder, name)
        meta = _json_disk_path_read(meta_path, {}) or {}
        url = str(meta.get("url") or "").strip()
        if not url:
            continue
        checked += 1
        try:
            res = requests.head(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6, allow_redirects=True)
            if res.status_code >= 400:
                continue
            new_etag = res.headers.get("ETag") or res.headers.get("etag") or ""
            new_len = res.headers.get("Content-Length") or res.headers.get("content-length") or ""
            old_etag = str(meta.get("etag") or "")
            old_len = str(meta.get("length") or "")
            etag_changed = bool(new_etag and old_etag and new_etag != old_etag)
            len_changed = bool(new_len and old_len and str(new_len) != old_len)
            if etag_changed or len_changed:
                changed += 1
        except Exception:
            continue
    if changed:
        clear_image_caches(reason=f"daily-check:{changed}/{checked}")
    else:
        print(f"[CACHE] суточная проверка картинок: изменений нет ({checked})", flush=True)

def cache_revalidate_loop():
    while True:
        time.sleep(IMAGE_CACHE_CHECK_SEC)
        try:
            revalidate_cached_images()
        except Exception as e:
            print(f"[CACHE CHECK ERROR] {e}", flush=True)

def warmup_runtime_caches():
    """Сначала диск, затем фоновое обновление с сайта."""
    try:
        bootstrap_disk_caches()
        ensure_game_db(force=False)
        get_card_title_catalog()
        fetch_public_decks(force=False)
        _refresh_game_db_async()
        _refresh_public_decks_async()
        print("[WARMUP] база карт и публичные колоды готовы", flush=True)
    except Exception as e:
        print(f"[WARMUP ERROR] {e}", flush=True)
        traceback.print_exc()

def telegram_display_name(user):
    if not isinstance(user, dict):
        return ''
    name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
    return name or (user.get('username') or '')

def telegram_bot_was_added(message):
    members = message.get('new_chat_members') or []
    if not TG_BOT_ID:
        return False
    return any(int(m.get('id') or 0) == int(TG_BOT_ID) for m in members if isinstance(m, dict))

def handle_telegram_update(update):
    message = update.get('message') or update.get('edited_message')
    if not isinstance(message, dict):
        return
    chat = message.get('chat') or {}
    user = message.get('from') or {}
    chat_id = chat.get('id')
    user_id = user.get('id')
    if chat_id is None:
        return
    peer_id = to_chat_key(chat_id, 'tg')
    session = BotSession('tg')
    if telegram_bot_was_added(message):
        bot_send(peer_id, "Бот подключён к чату. Команды: !команды")
        return
    if user.get('is_bot'):
        return
    text = message.get('text') or message.get('caption') or ''
    if not str(text).strip():
        return
    _safe_handle(session, {
        'text': text,
        'peer_id': peer_id,
        'from_id': user_id,
        'user_name': telegram_display_name(user),
        'platform': 'tg',
    })

def run_telegram_bot():
    global TG_BOT_ID, TG_BOT_USERNAME
    if not TELEGRAM_TOKEN:
        print("[TG] TELEGRAM_TOKEN не задан — Telegram выключен", flush=True)
        return
    try:
        tg_api('deleteWebhook', {'drop_pending_updates': False})
        me = tg_api('getMe') or {}
        TG_BOT_ID = me.get('id')
        TG_BOT_USERNAME = me.get('username') or ''
        print(f"[TG] Бот @{TG_BOT_USERNAME} слушает Telegram...", flush=True)
    except Exception as e:
        print(f"[TG START ERROR] {e}", flush=True)
    if not TELEGRAM_OWNER_ID:
        print("⚠️ TELEGRAM_OWNER_ID не задан — управление конкурсом в Telegram недоступно!", flush=True)

    offset = 0
    while True:
        try:
            updates = tg_api('getUpdates', {
                'offset': offset,
                'timeout': 25,
                'allowed_updates': ['message'],
            }, timeout=40) or []
            update_heartbeat()
            for update in updates:
                try:
                    offset = max(offset, int(update.get('update_id') or 0) + 1)
                except Exception:
                    pass
                threading.Thread(target=handle_telegram_update, args=(update,), daemon=True).start()
        except (RequestsReadTimeout, Urllib3ReadTimeoutError, requests.exceptions.Timeout):
            update_heartbeat()
            continue
        except Exception as e:
            print(f"[TG LOOP ERROR] {e} — повтор через 3 сек", flush=True)
            traceback.print_exc()
            update_heartbeat()
            time.sleep(3)

def run_vk_loop(vk_session):
    bot = BotSession('vk', vk_session)
    while True:
        try:
            bot_longpoll = VkBotLongPoll(vk_session, group_id=GROUP_ID)
            print("Бот успешно запущен и слушает ВК...", flush=True)
            update_heartbeat()
            while True:
                try:
                    events = bot_longpoll.check()
                    update_heartbeat()
                    for event in events:
                        if event.type == VkBotEventType.MESSAGE_NEW:
                            raw = dict(event.obj.message)
                            raw['peer_id'] = to_chat_key(raw.get('peer_id'), 'vk')
                            raw['platform'] = 'vk'
                            threading.Thread(
                                target=_safe_handle,
                                args=(bot, raw),
                                daemon=True,
                            ).start()
                except (RequestsReadTimeout, Urllib3ReadTimeoutError, requests.exceptions.Timeout) as e:
                    # Таймаут long poll — НЕ падаем, просто продолжаем цикл
                    print(f"[LONGPOLL TIMEOUT] {type(e).__name__}: {e} — переподключение через 3 сек", flush=True)
                    update_heartbeat()
                    time.sleep(3)
                    continue
                except Exception as e:
                    print(f"[LOOP ERROR] {e} — reconnect через 3 сек", flush=True)
                    traceback.print_exc()
                    update_heartbeat()
                    time.sleep(3)
                    break  # пересоздаём VkBotLongPoll
        except (RequestsReadTimeout, Urllib3ReadTimeoutError, requests.exceptions.Timeout) as e:
            print(f"[BOT TIMEOUT] {type(e).__name__}: {e} — переподключение через 3 сек", flush=True)
            update_heartbeat()
            time.sleep(3)
        except Exception as e:
            print(f"[BOT ERROR] {e} — рестарт через 5 сек", flush=True)
            traceback.print_exc()
            update_heartbeat()
            time.sleep(5)

def run_vk_bot():
    global VK_SESSION
    bootstrap_disk_caches()
    threading.Thread(target=update_site_files_index, daemon=True).start()
    threading.Thread(target=warmup_runtime_caches, daemon=True).start()
    threading.Thread(target=cache_revalidate_loop, daemon=True).start()

    vk_session = None
    if VK_TOKEN:
        vk_session = vk_api.VkApi(token=VK_TOKEN, api_version='5.199')
        VK_SESSION = vk_session
    else:
        print("[VK] VK_TOKEN не задан — ВК выключен", flush=True)

    scheduler_session = BotSession('vk', vk_session) if vk_session else BotSession('tg')
    threading.Thread(target=contest_scheduler, args=(scheduler_session,), daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    if TELEGRAM_TOKEN:
        threading.Thread(target=run_telegram_bot, daemon=True).start()

    gist_status = "ON" if (GITHUB_TOKEN and GIST_ID) else "OFF"
    print(
        f"Планировщики: конкурс/подсказки/месячный отчёт "
        f"({len(CONTEST_CHATS)} чатов) + watchdog; "
        f"Gist sync={gist_status}; "
        f"state={len(CONTEST_STATE)}, scores={len(CHAT_SCORES)}; "
        f"vk={'ON' if VK_TOKEN else 'OFF'}, tg={'ON' if TELEGRAM_TOKEN else 'OFF'}",
        flush=True,
    )
    if VK_TOKEN and not OWNER_ID:
        print("⚠️ OWNER_ID не задан — управление конкурсом недоступно!", flush=True)

    if vk_session:
        run_vk_loop(vk_session)
        return
    if TELEGRAM_TOKEN:
        run_telegram_bot()
        return
    print("❌ Не заданы ни VK_TOKEN, ни TELEGRAM_TOKEN", flush=True)
    while True:
        update_heartbeat()
        time.sleep(30)

if __name__ == '__main__':
    # Flask в фоне (пинги Render), бот — в главном потоке
    flask_thread = threading.Thread(target=run_flask_server, daemon=True)
    flask_thread.start()
    run_vk_bot()

