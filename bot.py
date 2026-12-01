from __future__ import annotations

import asyncio
import base64
from collections import deque
import html
import json
import logging
import os
import re
import sys
import time
import zlib
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

import httpx
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import EditAdminRequest
from telethon.tl.functions.messages import CheckChatInviteRequest
from telethon.tl.types import ChatAdminRights, MessageEntityTextUrl, MessageEntityUrl

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False

# Log yapılandırması
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("indirim_bot")

RECENT_LOGS: deque[str] = deque(maxlen=50)


class MemoryLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord):
        try:
            RECENT_LOGS.append(self.format(record))
        except Exception:
            pass


_mem_handler = MemoryLogHandler()
_mem_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
logger.addHandler(_mem_handler)

load_dotenv()

API_ID_RAW = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "9291811890:AAG30rr4BAG3tzopPEP9EcaLxGKY5kwyMX4").strip()
SOURCE_CHANNELS_RAW = os.getenv(
    "SOURCE_CHANNELS",
    "https://t.me/onual_firsat,https://t.me/onual_ekstra,https://t.me/TAZEFIRSAT",
).strip()
TARGET_CHAT_RAW = os.getenv("TARGET_CHAT", "https://t.me/+f96qgXNcT203OTFk").strip()
SESSION_NAME = os.getenv("SESSION_NAME", "indirim_bot").strip()

# Aynı ürün/linkin tekrar gönderilmesini engelleyen süre (saniye) - 10 dakika
DEDUP_TTL_SECONDS = int(os.getenv("DEDUP_TTL_SECONDS", "600"))
SESSION_B64 = os.getenv("SESSION_B64", "").strip()
WATCHLIST_FILE = "watchlist.json"
# Abone bazlı takip listesi: {"user_id": ["dyson", "airfryer", ...]}
USER_WATCHLISTS: dict[str, list[str]] = {}
WATCHLIST_MSG_ID: int | None = None
WATCHLIST_LOCK = asyncio.Lock()
MAX_KEYWORDS_PER_USER = 30
SUBSCRIBER_CACHE: dict[int, tuple[bool, float]] = {}
SUBSCRIBER_CACHE_TTL = 300.0
BOT_USERNAME: str = ""
BOT_START_TIME = time.time()
TOTAL_SENT_COUNT = 0


def normalize_tr_text(text: str) -> str:
    """Türkçe karakter duyarsız arama için metni küçük harfe ve ASCII benzerine çevirir."""
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    s = (text or "").translate(tr_map).lower()
    return re.sub(r"\s+", " ", s).strip()


def _parse_watchlist_data(data, owner_id: int | None = None) -> dict[str, list[str]]:
    """Hem yeni abone bazlı dict formatını hem de eski tekil list formatını (owner_id'ye aktararak) okur."""
    parsed: dict[str, list[str]] = {}
    if isinstance(data, dict):
        for uid, kws in data.items():
            if isinstance(kws, list):
                cleaned = []
                for x in kws:
                    s = str(x).strip().lower()
                    if s and s not in cleaned:
                        cleaned.append(s)
                if cleaned:
                    parsed[str(uid).strip()] = cleaned
    elif isinstance(data, list) and owner_id:
        cleaned = []
        for x in data:
            s = str(x).strip().lower()
            if s and s not in cleaned:
                cleaned.append(s)
        if cleaned:
            parsed[str(owner_id)] = cleaned
    return parsed


def load_local_watchlist(owner_id: int | None = None):
    global USER_WATCHLISTS
    if os.path.exists(WATCHLIST_FILE):
        try:
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                loaded = _parse_watchlist_data(data, owner_id)
                if loaded:
                    USER_WATCHLISTS = loaded
        except Exception:
            pass


def save_local_watchlist():
    try:
        with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
            json.dump(USER_WATCHLISTS, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


async def sync_watchlist_from_telegram(client: TelegramClient, owner_id: int | None = None):
    """Render/Koyeb yeniden başladığında Kayıtlı Mesajlar ('me') içindeki #WATCHLIST_CONFIG yedeğinden abone listelerini geri yükler."""
    global USER_WATCHLISTS, WATCHLIST_MSG_ID
    load_local_watchlist(owner_id)
    try:
        msgs = await client.get_messages("me", limit=30)
        for m in msgs:
            txt = (m.raw_text or "").strip()
            if txt.startswith("#WATCHLIST_CONFIG_Z:"):
                WATCHLIST_MSG_ID = m.id
                b64_part = txt.split("#WATCHLIST_CONFIG_Z:", 1)[1].strip()
                raw_json = zlib.decompress(base64.b64decode(b64_part)).decode("utf-8")
                loaded = json.loads(raw_json)
                USER_WATCHLISTS = _parse_watchlist_data(loaded, owner_id)
                save_local_watchlist()
                logger.info(
                    "Abone bazlı takip listesi (sıkıştırılmış) bulut yedeğinden yüklendi: %d abone",
                    len(USER_WATCHLISTS),
                )
                break
            if txt.startswith("#WATCHLIST_CONFIG:"):
                WATCHLIST_MSG_ID = m.id
                raw_json = txt.split("#WATCHLIST_CONFIG:", 1)[1].strip()
                loaded = json.loads(raw_json)
                was_legacy_list = isinstance(loaded, list)
                USER_WATCHLISTS = _parse_watchlist_data(loaded, owner_id)
                save_local_watchlist()
                logger.info(
                    "Abone bazlı takip listesi Telegram bulut yedeğinden yüklendi: %d abone",
                    len(USER_WATCHLISTS),
                )
                if was_legacy_list:
                    await persist_watchlist_to_telegram(client)
                break
    except Exception as exc:
        logger.warning("Takip listesi Telegram'dan okunurken uyarı: %s", exc)


async def persist_watchlist_to_telegram(client: TelegramClient):
    """Abone bazlı takip listesini Kayıtlı Mesajlar'da günceller (3500 karakteri aşarsa otomatik zlib sıkıştırması kullanır)."""
    global WATCHLIST_MSG_ID
    async with WATCHLIST_LOCK:
        # Boş listeli kullanıcı kayıtlarını temiz tut
        empty_uids = [uid for uid, kws in USER_WATCHLISTS.items() if not kws]
        for uid in empty_uids:
            USER_WATCHLISTS.pop(uid, None)

        save_local_watchlist()
        json_str = json.dumps(USER_WATCHLISTS, ensure_ascii=False, separators=(",", ":"))
        payload = f"#WATCHLIST_CONFIG:{json_str}"
        if len(payload) > 3500:
            compressed = base64.b64encode(zlib.compress(json_str.encode("utf-8"), level=9)).decode("ascii")
            payload = f"#WATCHLIST_CONFIG_Z:{compressed}"

        try:
            if WATCHLIST_MSG_ID:
                try:
                    await client.edit_message("me", WATCHLIST_MSG_ID, payload)
                    return
                except Exception:
                    WATCHLIST_MSG_ID = None
            sent = await client.send_message("me", payload)
            WATCHLIST_MSG_ID = sent.id
        except Exception as exc:
            logger.warning("Takip listesi Telegram'a yedeklenirken uyarı: %s", exc)


def match_subscribers_watchlist(title: str | None, raw_text: str | None = None) -> list[tuple[int, str]]:
    """Ürün başlığını tüm abonelerin kişisel takip listeleriyle karşılaştırır; eşleşen (user_id, kelime) çiftlerini döner."""
    if not USER_WATCHLISTS:
        return []
    norm_title = normalize_tr_text(title or "")
    norm_raw = normalize_tr_text((raw_text or "").splitlines()[0] if raw_text else "")
    combined = f"{norm_title} {norm_raw}".strip()
    if not combined:
        return []

    matched_users: list[tuple[int, str]] = []
    for uid_str, keywords in list(USER_WATCHLISTS.items()):
        if not keywords or not uid_str.lstrip("-").isdigit():
            continue
        for kw in keywords:
            norm_kw = normalize_tr_text(kw)
            if not norm_kw:
                continue
            kw_tokens = [t for t in norm_kw.split() if t]
            if len(kw_tokens) == 1:
                if norm_kw in combined:
                    matched_users.append((int(uid_str), kw))
                    break
            else:
                if all(t in combined for t in kw_tokens):
                    matched_users.append((int(uid_str), kw))
                    break
    return matched_users


def restore_session_from_env():
    """Bulut ortamlarında (Render/Koyeb) SESSION_B64 ortam değişkeninden .session dosyasını oluşturur."""
    session_file = f"{SESSION_NAME}.session"
    if os.path.exists(session_file) and os.path.getsize(session_file) > 0:
        return
    if not SESSION_B64:
        return
    try:
        raw_bytes = base64.b64decode(SESSION_B64)
        try:
            session_bytes = zlib.decompress(raw_bytes)
        except zlib.error:
            session_bytes = raw_bytes
        with open(session_file, "wb") as f:
            f.write(session_bytes)
        logger.info("Bulut oturum dosyası (%s) SESSION_B64 değişkeninden başarıyla oluşturuldu.", session_file)
    except Exception as exc:
        logger.error("SESSION_B64 çözülürken hata: %s", exc)


async def start_health_server():
    """Render.com ve Koyeb ücretsiz Web Service katmanı için HTTP Health Check sunucusu."""
    port = int(os.getenv("PORT", "8080"))

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            req_bytes = await asyncio.wait_for(reader.read(1024), timeout=2.0)
            req_line = req_bytes.decode("utf-8", errors="ignore").splitlines()[0] if req_bytes else ""
            if "/logs" in req_line:
                log_text = "\n".join(RECENT_LOGS) or "Henuz log yok."
                body = f"OK - Telegram Indirim Botu 7/24 Aktif\n\n--- SON LOGLAR ---\n{log_text}\n".encode("utf-8")
            else:
                body = b"OK - Telegram Indirim Botu 7/24 Aktif\n"
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain; charset=utf-8\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    try:
        server = await asyncio.start_server(handle_client, "0.0.0.0", port)
        logger.info("Bulut Health-Check HTTP sunucusu 0.0.0.0:%d portunda dinleniyor.", port)
        return server
    except Exception as exc:
        logger.warning("Health-Check portu (%d) açılamadı (yerel çalışmada normaldir): %s", port, exc)
        return None

if not API_ID_RAW or not API_HASH:
    logger.error(".env dosyasında API_ID ve API_HASH tanımlı olmalıdır!")
    sys.exit(1)

API_ID = int(API_ID_RAW)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}

# Desteklenen tüm aracı / kısaltma ve mağaza domainleri
SUPPORTED_DOMAINS = (
    "onual.com",
    "onu.al",
    "zxro.com",
    "publicis.link",
    "link.amazon",
    "amzlinks.in",
    "ty.gl",
    "app.hb.biz",
    "sl.n11.com",
    "paylaskazan.teknosa.com",
    "fenom.io",
    "tr.rdrtr.com",
    "amazon.com.tr",
    "amzn.eu",
    "amzn.to",
)

# Kanal mesajlarında görmezden gelinecek tanıtım / arama linkleri
IGNORED_DOMAINS = (
    "google.com",
    "tazefirsat.com",
    "t.me",
    "telegram.org",
    "whatsapp.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "youtube.com",
)

URL_REGEX = re.compile(
    r"https?://[^\s<>\"')]+",
    re.IGNORECASE,
)

BUTTON_HREF_RE = re.compile(
    r'<a\s+[^>]*href="([^"]+)"[^>]*id="buton"|<a\s+[^>]*id="buton"[^>]*href="([^"]+)"',
    re.IGNORECASE,
)
TITLE_RE = re.compile(
    r'<span\s+class="product-detail-title-text">([^<]+)</span>',
    re.IGNORECASE,
)
PRODUCT_IMG_RE = re.compile(
    r'<img\s+[^>]*src="([^"]+)"[^>]*class="product-detail-image"|<meta\s+property="og:image"\s+content="([^"]+)"',
    re.IGNORECASE,
)
PRICE_HTML_RE = re.compile(
    r'id="priceDisplay"[^>]*>([^<]+)</div>',
    re.IGNORECASE,
)
PRICE_HISTORY_JSON_RE = re.compile(
    r'<script\s+type="application/json"\s+id="priceHistoryData">\s*(\{.*?\})\s*</script>',
    re.IGNORECASE | re.DOTALL,
)
STAT_MIN_RE = re.compile(r'id="statMin"[^>]*>([^<]+)</span>', re.IGNORECASE)
STAT_AVG_RE = re.compile(r'id="statAverage"[^>]*>([^<]+)</span>', re.IGNORECASE)
STAT_MAX_RE = re.compile(r'id="statMax"[^>]*>([^<]+)</span>', re.IGNORECASE)
AMAZON_ASIN_RE = re.compile(
    r"(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})",
    re.IGNORECASE,
)
MSG_PRICE_RE = re.compile(
    r"(?:🏷️|💳|💰|Fiyat[:\s]*)\s*([0-9]{1,3}(?:[.,][0-9]{3})*(?:[.,][0-9]{1,2})?\s*TL)",
    re.IGNORECASE,
)
MSG_STORE_RE = re.compile(
    r"🛍️?\s*([A-Za-z0-9ğüşıöçĞÜŞİÖÇ]+)",
    re.IGNORECASE,
)
MSG_COKLU_RE = re.compile(
    r"\((\d+)\s*Adet\s*Alımda\s*([0-9]{1,3}(?:[.,][0-9]{3})*)\s*TL\)",
    re.IGNORECASE,
)
COUPON_IN_NOTE_RE = re.compile(
    r"\b([A-Z0-9]{4,20})\b(?=\s+(?:indirim\s+)?(?:kupon|kod))",
)
AVG_DISCOUNT_PCT_RE = re.compile(
    r"ortalama\s+fiyatın\s*%\s*(\d+)\s*altında",
    re.IGNORECASE,
)

# #link_x=... kampanya kısaltmaları (onual.com product.js içindeki tablo)
CAMPAIGN_LINK_CONFIGS = {
    "link_t": "https://paylaskazan.teknosa.com/teknosa-",
    "link_h": "https://app.hb.biz/",
    "link_n": "https://sl.n11.com/n/",
    "link_y": "https://ty.gl/",
    "link_m": "https://www.yukarikaydir.com/migros/",
    "link_p": "https://publicis.link/",
    "link_f": "https://fenom.io/",
    "link_a": "https://link.amazon/",
}

# Son gönderilen mesaj ve linklerin önbelleği (çift/kopya gönderimi önlemek için)
PROCESSED_EVENT_IDS: set[tuple[int, int]] = set()
RECENT_SENT_URLS: dict[str, float] = {}

# Render/Koyeb yurt dışı IP'sinde zxro.com/onual.com Cloudflare 403 döndüğünde True olur;
# sonraki mesajlarda boşa 403 beklemeyip 0 ms ile doğrudan Translate proxy'ye geçer.
ZXRO_CLOUDFLARE_BLOCKED: bool = False

# Anasayfa HTML kısa süreli (3 sn) RAM önbelleği (peş peşe gelen mesajlarda 0 ms anasayfa taraması sağlar)
CACHED_HOME_HTML: str = ""
CACHED_HOME_TS: float = 0.0

# Asla nihai mağaza linki (store_url) olarak kabul edilmeyecek aracı/kısaltma domainleri
INTERMEDIATE_DOMAINS = (
    "onual.com",
    "onu.al",
    "zxro.com",
    "translate.goog",
    "translate.google.com",
)


def is_duplicate_store_url(store_url: str, asin: str | None = None, scope: str = "channel") -> bool:
    """Aynı mağaza linkinin veya ASIN kodunun aynı hedefe (kanal veya abone DM) kısa süre içinde iki kez gönderilmesini önler."""
    now = time.monotonic()
    # Süresi dolmuş kayıtları temizle
    expired = [k for k, ts in RECENT_SENT_URLS.items() if now - ts > DEDUP_TTL_SECONDS]
    for k in expired:
        RECENT_SENT_URLS.pop(k, None)

    item_key = f"asin:{asin}" if asin else f"url:{store_url.strip().lower()}"
    key = f"{scope}|{item_key}"
    if key in RECENT_SENT_URLS:
        return True

    RECENT_SENT_URLS[key] = now
    return False


def parse_channels(raw: str) -> list[str | int]:
    channels: list[str | int] = []
    for item in raw.split(","):
        s = item.strip()
        if not s:
            continue
        if s.lstrip("-").isdigit():
            channels.append(int(s))
        else:
            s = re.sub(r"^https?://(?:www\.)?t\.me/(?:s/)?", "", s).strip("/")
            s = s.lstrip("@")
            if s and s not in channels:
                channels.append(s)
    return channels


async def resolve_target_entity(client: TelegramClient, raw_target: str):
    """Hedef kanalı (normal kullanıcı adı, ID veya https://t.me/+... gizli davet linki) çözer."""
    s = raw_target.strip()
    if s.lstrip("-").isdigit():
        return int(s)

    # Gizli kanal davet linki kontrolü: https://t.me/+XXXX veya https://t.me/joinchat/XXXX
    m_invite = re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", s)
    if m_invite:
        invite_hash = m_invite.group(1)
        try:
            invite_info = await client(CheckChatInviteRequest(hash=invite_hash))
            chat = getattr(invite_info, "chat", None)
            if chat is not None:
                logger.info("Gizli hedef kanal çözüldü: %s (ID: %s)", getattr(chat, "title", ""), chat.id)
                return chat
        except Exception as exc:
            logger.warning("CheckChatInviteRequest uyarısı (%s), get_entity deneniyor...", exc)

    return await client.get_entity(s)


def get_bot_api_chat_id(target_entity) -> str | int:
    """Telethon Channel/Chat nesnesini Telegram Bot API chat_id (-100...) formatına çevirir."""
    if isinstance(target_entity, (int, str)):
        return target_entity
    ent_id = getattr(target_entity, "id", None)
    if ent_id is None:
        return TARGET_CHAT_RAW
    # Kanal veya Supergroup ise başına -100 ekle
    if getattr(target_entity, "broadcast", False) or getattr(target_entity, "megagroup", False):
        if not str(ent_id).startswith("-100"):
            return int(f"-100{ent_id}")
    return ent_id


async def ensure_bot_is_channel_admin(client: TelegramClient, target_entity, http_client: httpx.AsyncClient):
    """@BotFather botunu hedef kanala otomatik olarak mesaj gönderme yetkili yönetici (Admin) ekler."""
    global BOT_USERNAME
    if not BOT_TOKEN:
        return
    try:
        r = await http_client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe")
        data = r.json()
        if not data.get("ok"):
            return
        bot_username = data["result"]["username"]
        BOT_USERNAME = bot_username
        if isinstance(target_entity, (int, str)):
            return
        bot_entity = await client.get_entity(bot_username)
        rights = ChatAdminRights(
            post_messages=True,
            edit_messages=True,
            delete_messages=True,
            pin_messages=True,
        )
        await client(EditAdminRequest(channel=target_entity, user_id=bot_entity, admin_rights=rights, rank="Haberci"))
        logger.info("@%s hedef kanala otomatik yönetici (Admin) olarak tanımlandı!", bot_username)
    except Exception as exc:
        logger.info("Bot yönetici kontrolü bilgisi: %s", exc)


async def is_channel_subscriber(
    http_client: httpx.AsyncClient,
    target_channel_id: int | str,
    user_id: int,
    owner_id: int,
) -> bool:
    """Kullanıcının hedef kanala (Link Takip) abone olup olmadığını kontrol eder (5 dk RAM önbellekli)."""
    if user_id == owner_id:
        return True
    if not BOT_TOKEN or not target_channel_id:
        return True

    now_m = time.monotonic()
    cached = SUBSCRIBER_CACHE.get(user_id)
    if cached and (now_m - cached[1]) < SUBSCRIBER_CACHE_TTL:
        return cached[0]

    try:
        r = await http_client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember",
            json={"chat_id": target_channel_id, "user_id": user_id},
            timeout=5.0,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("ok"):
                member = data.get("result") or {}
                status = member.get("status", "")
                is_sub = status in ("creator", "administrator", "member") or (
                    status == "restricted" and bool(member.get("is_member"))
                )
                # Abone ise 5 dk, değilse (kanala katılıp hemen tekrar deneyeceği için) 10 sn önbellekle
                ttl_offset = 0.0 if is_sub else (SUBSCRIBER_CACHE_TTL - 10.0)
                SUBSCRIBER_CACHE[user_id] = (is_sub, now_m - ttl_offset)
                return is_sub
        elif r.status_code == 400:
            # Kullanıcı kanala hiç girmemişse Telegram 400 (user not found / PARTICIPANT_ID_INVALID) döner
            SUBSCRIBER_CACHE[user_id] = (False, now_m - (SUBSCRIBER_CACHE_TTL - 10.0))
            return False
    except Exception as exc:
        logger.warning("getChatMember kontrol uyarısı (%s): %s", user_id, exc)
    return True


def parse_price_value(val: str | int | float | None) -> float | None:
    """Türkçe fiyat metnini (ör. '1.073 TL', '735', '1.250,50 TL') karşılaştırma için float değere çevirir."""
    if val is None:
        return None
    s = re.sub(r"[^\d.,]", "", str(val)).strip()
    if not s:
        return None
    if "." in s and "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif "." in s:
        if re.match(r"^\d{1,3}(\.\d{3})+$", s):
            s = s.replace(".", "")
    elif "," in s:
        if re.match(r"^\d{1,3}(,\d{3})+$", s):
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def compute_discount_pct(res: dict) -> int | None:
    """Ürünün ortalama fiyata göre indirim yüzdesini hesaplar veya mesajdaki yüzdeyi döndürür."""
    ph = res.get("price_history") or {}
    cur_val = parse_price_value(res.get("fiyat"))
    if res.get("coklu"):
        parts = str(res["coklu"]).split("-")
        if len(parts) == 2:
            coklu_val = parse_price_value(parts[1])
            if coklu_val is not None and (cur_val is None or coklu_val < cur_val):
                cur_val = coklu_val

    avg_val = parse_price_value(ph.get("avg"))
    if cur_val is not None and avg_val is not None and avg_val > cur_val and avg_val > 0:
        pct = round(((avg_val - cur_val) / avg_val) * 100)
        if pct >= 15:
            return pct

    msg_pct = res.get("avg_discount_pct")
    if isinstance(msg_pct, int) and msg_pct >= 15:
        return msg_pct
    return None


def is_at_or_below_min_price(res: dict) -> bool:
    """
    Ürünün güncel fiyatı (veya çoklu alım birim fiyatı):
    1) Genel kupon kodu duyurusuysa (SEPET1000, FIRSAT150 vb.), VEYA
    2) Mesajda '(Son 6 Ayın En Düşük Fiyatı)' veya 'Ortalama fiyatın %40+ altında' etiketi varsa, VEYA
    3) Geçmiş en düşük fiyata eşit/altındaysa (ancak mesajda açıkça '%35 altında' gibi <%40 yazıyorsa ve
       'Son 6 Ayın En Düşük Fiyatı' etiketi yoksa, yeni eklenen ürünün bugünkü fiyatının statMin sayılmasını engeller), VEYA
    4) Ortalama fiyatın >= %40 altındaysa, VEYA
    5) Fiyat geçmişi bulunamayan ürünlerde (ör. TAZEFIRSAT) kupon kodu veya sepet kampanyası açıklaması (notes) varsa
    True döner.
    """
    if res.get("is_coupon_announcement"):
        return True

    if res.get("is_tagged_lowest") or res.get("is_40pct_below_avg"):
        return True

    ph = res.get("price_history") or {}
    cur_val = parse_price_value(res.get("fiyat"))
    if res.get("coklu"):
        parts = str(res["coklu"]).split("-")
        if len(parts) == 2:
            coklu_val = parse_price_value(parts[1])
            if coklu_val is not None and (cur_val is None or coklu_val < cur_val):
                cur_val = coklu_val

    msg_avg_pct = res.get("avg_discount_pct")
    avg_val = parse_price_value(ph.get("avg"))
    if cur_val is not None and avg_val is not None and avg_val > 0:
        if ((avg_val - cur_val) / avg_val) >= 0.395:
            return True

    min_val = parse_price_value(ph.get("min"))
    if cur_val is not None and min_val is not None:
        # Eğer mesajda açıkça "Ortalama fiyatın %35 altında" gibi <%40 bir oran belirtilmişse ve
        # "Son 6 Ayın En Düşük Fiyatı" etiketi yoksa, onual.com bugünkü fiyatı tabloya yeni eklediği için
        # statMin == cur_val çıkmıştır; sadece geçmiş en düşük fiyatın kesin altındaysa (<) veya yeterli geçmiş varsa kabul et
        if isinstance(msg_avg_pct, int) and 0 < msg_avg_pct < 40:
            return cur_val < min_val
        if ph.get("count", 0) <= 2 and cur_val == min_val and avg_val is not None and cur_val > avg_val * 0.65:
            return False
        if cur_val <= min_val:
            return True

    # Yöntem 2: Fiyat geçmişi bulunamayan ürünlerde (ör. TAZEFIRSAT) altında kupon/sepet açıklaması varsa kabul et
    if min_val is None and avg_val is None:
        if res.get("notes") or res.get("kupon") or res.get("coklu"):
            return True

    return False


def format_notification_html(res: dict) -> str:
    """Telegram Bot API (HTML modu) için kompakt mesaj formatı."""
    lines: list[str] = []
    matched_kw = res.get("matched_watchlist")
    if matched_kw:
        lines.append("🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥")
        lines.append(f"🚨 <b>KİŞİSEL ALARM (#{html.escape(str(matched_kw).upper())})</b> 🚨")

    title = html.escape(res.get("title") or "İndirim Fırsatı")
    lines.append(f"🔥 <b>{title}</b>")

    if res.get("kupon"):
        lines.append(f"🎟️ <b>Kupon:</b> <code>{html.escape(str(res['kupon']))}</code>")

    for note in res.get("notes") or []:
        escaped_note = html.escape(str(note))
        escaped_note = COUPON_IN_NOTE_RE.sub(r"<code>\1</code>", escaped_note)
        lines.append(escaped_note)

    if res.get("coklu"):
        parts = str(res["coklu"]).split("-")
        if len(parts) == 2:
            lines.append(f"📦 <b>Çoklu Alım: {html.escape(parts[0])} adetx{html.escape(parts[1])} TL</b>")

    if res.get("fiyat"):
        price_str = str(res["fiyat"]).strip()
        if not price_str.upper().endswith("TL"):
            price_str = f"{price_str} TL"
        disc_pct = compute_discount_pct(res)
        pct_badge = f" (%{disc_pct} İndirim)" if disc_pct else ""
        lines.append(f"💰 <b>Fiyat: {html.escape(price_str)}{pct_badge}</b>")

    ph = res.get("price_history") or {}
    if ph.get("avg"):
        lines.append(f"📊 <b>Ortalama: {html.escape(str(ph['avg']))}</b>")
    if ph.get("min"):
        lines.append(f"⬇️ <b>En Düşük: {html.escape(str(ph['min']))}</b>")

    if ph.get("recent"):
        hist_str = " ← ".join(html.escape(str(x)) for x in ph["recent"]) + " TL"
        lines.append(f"📉 <b>Geçmiş:</b> {hist_str}")

    if res.get("store_url"):
        lines.append(f"🛍️ {html.escape(res['store_url'])}")

    return "\n".join(lines)


def get_store_display_name(store_url: str | None) -> str:
    """Mağaza URL'sinden buton üzerinde gösterilecek temiz mağaza adını döndürür."""
    if not store_url:
        return "Mağaza"
    host = urlparse(store_url).netloc.lower()
    store_map = (
        ("amazon", "Amazon"),
        ("hepsiburada", "Hepsiburada"),
        ("hb.biz", "Hepsiburada"),
        ("trendyol", "Trendyol"),
        ("ty.gl", "Trendyol"),
        ("n11", "n11"),
        ("teknosa", "Teknosa"),
        ("boyner", "Boyner"),
        ("mediamarkt", "MediaMarkt"),
        ("pazarama", "Pazarama"),
        ("migros", "Migros"),
        ("karaca", "Karaca"),
    )
    for key, label in store_map:
        if key in host:
            return label
    return "Mağaza"


def build_inline_reply_markup(res: dict) -> dict | None:
    """Mesajın altında tek tıkla mağaza uygulamasını açan geniş Inline URL butonunu oluşturur."""
    store_url = res.get("store_url")
    if not store_url or not store_url.startswith("http"):
        return None

    store_name = get_store_display_name(store_url)
    label_parts = [f"🛍️ {store_name}'da Aç"]

    if res.get("fiyat"):
        price_str = str(res["fiyat"]).strip()
        if not price_str.upper().endswith("TL"):
            price_str = f"{price_str} TL"
        disc_pct = compute_discount_pct(res)
        if disc_pct:
            label_parts.append(f"{price_str} (%{disc_pct} İndirim)")
        else:
            label_parts.append(price_str)

    btn_text = "  •  ".join(label_parts)
    return {"inline_keyboard": [[{"text": btn_text, "url": store_url}]]}


async def send_via_bot_api(
    http_client: httpx.AsyncClient,
    chat_id: str | int,
    res: dict,
    event_message=None,
    pre_downloaded_photo: bytes | None = None,
    pin_message: bool = False,
) -> int | None:
    """Bildirim düşmesi için mesajı, fotoğrafı ve mağaza butonunu @WhiteWaker_bot üzerinden gönderir; message_id döner."""
    if not BOT_TOKEN:
        return None

    caption_html = format_notification_html(res)
    reply_markup = build_inline_reply_markup(res)
    base_api = f"https://api.telegram.org/bot{BOT_TOKEN}"
    sent_msg_id: int | None = None

    # 1. Kaynak Telegram mesajından paralel indirilmiş fotoğraf bellekte hazırsa İLK olarak onu gönder!
    if pre_downloaded_photo or (event_message and getattr(event_message, "photo", None)):
        try:
            photo_bytes = pre_downloaded_photo or await event_message.download_media(bytes)
            if photo_bytes:
                form_data = {
                    "chat_id": str(chat_id),
                    "caption": caption_html,
                    "parse_mode": "HTML",
                }
                if reply_markup:
                    form_data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
                r = await http_client.post(
                    f"{base_api}/sendPhoto",
                    data=form_data,
                    files={"photo": ("product.jpg", photo_bytes, "image/jpeg")},
                    timeout=8.0,
                )
                if r.status_code == 200 and r.json().get("ok"):
                    sent_msg_id = r.json().get("result", {}).get("message_id")
        except Exception as exc:
            logger.warning("Bot API bytes sendPhoto uyarısı: %s", exc)

    # 2. Mesajda fotoğraf yoksa ürün sayfasından çekilen görsel URL'si ile sendPhoto çağır
    if sent_msg_id is None:
        image_url = res.get("image_url")
        if image_url:
            try:
                payload = {
                    "chat_id": chat_id,
                    "photo": image_url,
                    "caption": caption_html,
                    "parse_mode": "HTML",
                }
                if reply_markup:
                    payload["reply_markup"] = reply_markup
                r = await http_client.post(
                    f"{base_api}/sendPhoto",
                    json=payload,
                    timeout=6.0,
                )
                if r.status_code == 200 and r.json().get("ok"):
                    sent_msg_id = r.json().get("result", {}).get("message_id")
            except Exception as exc:
                logger.warning("Bot API URL sendPhoto uyarısı: %s", exc)

    # 3. Görsel yoksa veya yüklenemediyse metin mesajı olarak gönder (önizleme kapalı)
    if sent_msg_id is None:
        try:
            payload = {
                "chat_id": chat_id,
                "text": caption_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_markup:
                payload["reply_markup"] = reply_markup
            r = await http_client.post(
                f"{base_api}/sendMessage",
                json=payload,
                timeout=8.0,
            )
            if r.status_code == 200 and r.json().get("ok"):
                sent_msg_id = r.json().get("result", {}).get("message_id")
            else:
                logger.warning("Bot API sendMessage yanıtı: %s", r.text)
        except Exception as exc:
            logger.warning("Bot API sendMessage hatası: %s", exc)

    # Öncelikli takip ürünüyse kanalda arka planda (0 ms gecikmeyle) otomatik sabitle (Pin)
    if sent_msg_id and pin_message:
        async def _bg_pin():
            try:
                await http_client.post(
                    f"{base_api}/pinChatMessage",
                    json={
                        "chat_id": chat_id,
                        "message_id": sent_msg_id,
                        "disable_notification": False,
                    },
                    timeout=5.0,
                )
            except Exception as exc:
                logger.warning("Bot API pinChatMessage uyarısı: %s", exc)

        asyncio.create_task(_bg_pin())

    return sent_msg_id


def clean_store_url(raw_url: str) -> str:
    """Mağaza linklerindeki affiliate/takip parametrelerini (tag=, utm_, adjust_ vb.) temizler."""
    url = html.unescape(raw_url).strip()
    parsed = urlparse(url)
    host = parsed.netloc.lower()

    # 1. zxro.com/u/, tr.rdrtr.com/aff_c, adj.st (adjust_fallback / adj_fallback / adjust_redirect)
    qs = parse_qs(parsed.query)
    for redirect_param in ("url", "adjust_redirect", "adjust_fallback", "adj_fallback", "ulp", "u"):
        if redirect_param in qs and qs[redirect_param]:
            inner = unquote(qs[redirect_param][0])
            if inner.startswith("http"):
                return clean_store_url(inner)

    # 2. Amazon TR linkiyse ve ASIN içeriyorsa tertemiz https://www.amazon.com.tr/dp/ASIN döndür
    if "amazon.com.tr" in host:
        m = AMAZON_ASIN_RE.search(parsed.path)
        if m:
            asin = m.group(1).upper()
            return f"https://www.amazon.com.tr/dp/{asin}"

    # 3. Hepsiburada veya N11 arama sayfasıysa: HBCV/HBV ürün koduysa doğrudan ürün sayfasına çevir, değilse ?q=... koru
    if "hepsiburada.com" in host:
        if parsed.path.startswith("/ara") and "q" in qs and qs["q"]:
            q_val = qs["q"][0].strip()
            if re.match(r"^HB(?:CV|V)[0-9A-Z]{8,14}$", q_val, re.IGNORECASE):
                return f"https://www.hepsiburada.com/urun-p-{q_val.upper()}"
            return f"https://www.hepsiburada.com/ara?q={quote(q_val)}"
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))

    if "n11.com" in host:
        if parsed.path.startswith("/arama") and "q" in qs:
            return f"https://www.n11.com/arama?q={quote(qs['q'][0])}"
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))

    # 4. Trendyol, Teknosa, Boyner, MediaMarkt vb. mağazalarda takip parametrelerini temizle
    if any(s in host for s in ("trendyol.com", "teknosa.com", "boyner.com.tr", "mediamarkt.com.tr", "pazarama.com")):
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))

    return url


def parse_fragment_info(fragment: str) -> dict[str, str]:
    if not fragment:
        return {}
    qs = parse_qs(fragment)
    info: dict[str, str] = {}
    for key in ("fiyat", "kupon", "coklu"):
        if key in qs and qs[key]:
            info[key] = qs[key][0].strip()

    for key, prefix in CAMPAIGN_LINK_CONFIGS.items():
        if key in qs and qs[key]:
            code = qs[key][0].strip()
            if re.match(r"^[A-Za-z0-9_-]{1,30}$", code):
                info["campaign_url"] = prefix + code
    return info


def extract_amazon_asin(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    if "amazon.com.tr" not in parsed.netloc.lower():
        return None
    m = AMAZON_ASIN_RE.search(parsed.path)
    return m.group(1).upper() if m else None


def extract_price_history(html_text: str) -> dict | None:
    """onual.com HTML sayfasındaki fiyat geçmişi JSON verisini ve istatistikleri 0 ms ek gecikmeyle ayıklar."""
    if not html_text:
        return None

    m_min = STAT_MIN_RE.search(html_text)
    m_avg = STAT_AVG_RE.search(html_text)
    m_max = STAT_MAX_RE.search(html_text)

    stat_min = html.unescape(m_min.group(1)).strip() if m_min else None
    stat_avg = html.unescape(m_avg.group(1)).strip() if m_avg else None
    stat_max = html.unescape(m_max.group(1)).strip() if m_max else None

    history_items: list[dict] = []
    m_json = PRICE_HISTORY_JSON_RE.search(html_text)
    if m_json:
        try:
            data = json.loads(m_json.group(1))
            raw_list = data.get("history") or []
            if isinstance(raw_list, list):
                history_items = raw_list
        except Exception:
            pass

    if not stat_min and not stat_avg and not stat_max and not history_items:
        return None

    # Son 4 fiyat hareketini sadece rakam olarak (yeniden eskiye) formatla
    recent_prices: list[str] = []
    for item in reversed(history_items[-4:]):
        fiyat = item.get("fiyat")
        if fiyat is not None:
            try:
                p_str = f"{int(fiyat):,}".replace(",", ".")
            except Exception:
                p_str = str(fiyat)
            if not recent_prices or recent_prices[-1] != p_str:
                recent_prices.append(p_str)

    return {
        "min": stat_min,
        "avg": stat_avg,
        "max": stat_max,
        "recent": recent_prices,
        "count": len(history_items),
    }


IGNORED_PAREN_NOTES = (
    "en düşük fiyat",
    "kargo bedava",
    "ücretsiz kargo",
    "doğrulanmış satıcı",
    "adet alımda",
)


def extract_message_notes(msg_text: str) -> list[str]:
    """Telegram mesajında fiyatın yanında veya altında yer alan kupon, sepete adet ekleme vb. açıklama satırlarını ayıklar."""
    if not msg_text:
        return []
    lines = [re.sub(r"\s+", " ", line).strip() for line in msg_text.splitlines() if line.strip()]
    notes: list[str] = []
    after_price = False
    is_general_coupon_msg = not MSG_PRICE_RE.search(msg_text) and any(
        k in msg_text.lower() for k in ("indirim kodu", "kupon", "promosyon kodu")
    )

    for line in lines[1:]:
        if any(line.startswith(p) for p in ("🛍", "👉", "📣", "📂", "🔗", "💬", "📌")):
            if after_price:
                break
            continue
        lower_line = line.lower()
        if any(
            k in lower_line
            for k in (
                "firsata git",
                "fırsata git",
                "tazefirsat.com",
                "http://",
                "https://",
                "tanıtım",
                "tıklayın",
                "aşağıdaki bağlantı",
                "tarafından sağlandı",
            )
        ):
            continue
        if re.match(r"^(?:🏷️|💳|💰|Fiyat[:\s]*)\s*[0-9]", line, re.IGNORECASE):
            after_price = True
            # Fiyat satırının yanındaki parantez içi önemli uyarıyı yakala: ör. "💳 3.099 TL (İndirim son sayfada uygulanır)"
            for m_p in re.finditer(r"\(([^)]+)\)", line):
                p_txt = m_p.group(1).strip()
                if p_txt and not any(ign in p_txt.lower() for ign in IGNORED_PAREN_NOTES):
                    notes.append(f"⚠️ {p_txt}")
            continue
        if line.startswith(("⚡", "⚠", "🎟", "ℹ️", "💡", "‼️", "❗")) or after_price or is_general_coupon_msg:
            if not re.match(r"^[A-Z0-9]{4,20}$", line):
                notes.append(line)
    return notes


def extract_message_context(
    msg_text: str,
) -> tuple[str | None, str | None, list[str], str | None, str | None, str | None, bool]:
    """Telegram mesaj metninden ürün başlığını, fiyatı, ek açıklamaları, mağaza adını, çoklu alım ve kupon duyurusunu ayıklar."""
    if not msg_text:
        return None, None, [], None, None, None, False
    lines = [line.strip() for line in msg_text.splitlines() if line.strip()]
    fallback_title = None
    if lines:
        first = re.sub(r"https?://\S+", "", lines[0]).strip("🔎👉👈📣🛍️* _")
        if len(first) > 3:
            fallback_title = first

    fallback_price = None
    m_price = MSG_PRICE_RE.search(msg_text)
    if m_price:
        fallback_price = m_price.group(1).strip()

    fallback_store = None
    m_store = MSG_STORE_RE.search(msg_text)
    if m_store:
        fallback_store = slugify_tr(m_store.group(1))

    fallback_coklu = None
    m_coklu = MSG_COKLU_RE.search(msg_text)
    if m_coklu:
        fallback_coklu = f"{m_coklu.group(1)}-{m_coklu.group(2).replace('.', '')}"

    fallback_kupon = None
    m_kup = re.search(r"(?:indirim\s+kodu|kupon\s+kodu)[:\s]+([A-Z0-9]{4,20})\b", msg_text, re.IGNORECASE)
    if m_kup:
        fallback_kupon = m_kup.group(1).upper()
    elif not fallback_price:
        for l in lines[1:]:
            if re.match(r"^[A-Z0-9]{5,20}$", l) and any(c.isdigit() for c in l):
                fallback_kupon = l
                break

    is_coupon_announcement = bool(
        not fallback_price
        and (fallback_kupon or any(k in msg_text.lower() for k in ("indirim kodu", "kupon yağmuru", "promosyon kodu")))
    )

    fallback_notes = extract_message_notes(msg_text)
    return (
        fallback_title,
        fallback_price,
        fallback_notes,
        fallback_store,
        fallback_coklu,
        fallback_kupon,
        is_coupon_announcement,
    )


def slugify_tr(text: str) -> str:
    """Ürün başlığını onual.com URL slug formatına çevirir."""
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    s = (text or "").translate(tr_map).lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def to_translate_proxy_url(onual_url: str) -> str:
    """onual.com URL'sini Cloudflare ülke/veri merkezi engelini %100 aşan onual-com.translate.goog adresine çevirir."""
    p = urlparse(onual_url)
    path = p.path or "/"
    q = p.query
    tr_params = "_x_tr_sl=en&_x_tr_tl=tr&_x_tr_hl=tr"
    new_query = f"{q}&{tr_params}" if q else tr_params
    return f"https://onual-com.translate.goog{path}?{new_query}"


CARD_RE = re.compile(
    r'<a\s+href="((?:https://(?:onual-com\.translate\.goog|onual\.com)/|\./|/)?urun/[^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
CARD_STORE_RE = re.compile(
    r'class="product-store-logo-badge"\s+title="([^"]+)"',
    re.IGNORECASE,
)
SLUG_EXTRACT_RE = re.compile(r"(?:^|/)urun/([a-z0-9-]+?)(?:-p-\d+)?(?:\?|$|#)", re.IGNORECASE)


def normalize_onual_candidate_url(raw_cand_url: str) -> tuple[str, str]:
    """Hem doğrudan onual.com (urun/...) hem de translate.goog aday URL'lerini translate proxy formatına normalize eder."""
    u = html.unescape(raw_cand_url).strip()
    frag = urlparse(u).fragment
    base = u.split("#")[0]
    p = urlparse(base)
    path = p.path
    if not path.startswith("/"):
        path = "/" + path.lstrip("./")
    proxy_base = f"https://onual-com.translate.goog{path}?_x_tr_sl=en&_x_tr_tl=tr&_x_tr_hl=tr"
    return proxy_base, frag


UNIT_STOP_WORDS = {"li", "lu", "lik", "luk", "adet", "pk", "paket", "gr", "kg", "ml", "lt", "cm", "mm", "inc", "tl"}


def pick_best_onual_candidate(
    page_html: str,
    target_slug: str,
    fallback_price: str | None = None,
    fallback_store: str | None = None,
) -> tuple[str | None, str, float]:
    """
    Sayfadaki tüm ürün kartlarını marka/ilk kelime zorunluluğu, anlamlı kelime örtüşmesi,
    fiyat eşleşmesi ve mağaza bilgisine göre puanlayarak yanlış ürün seçilmesini %100 engeller.
    """
    if not page_html or not target_slug:
        return None, "", 0.0

    raw_words = [w for w in target_slug.split("-") if w]
    if not raw_words:
        return None, "", 0.0

    # Tek haneli sayıları ('2', '4') ve birim eklerini ('li', 'lu', 'gr', 'ml') filtreleyip tekilleştir
    meaningful_words: list[str] = []
    for w in raw_words:
        if len(w) >= 2 and not w.isdigit() and w not in UNIT_STOP_WORDS and w not in meaningful_words:
            meaningful_words.append(w)
    if not meaningful_words:
        meaningful_words = list(dict.fromkeys(raw_words))

    brand_word = meaningful_words[0]
    target_price_val = parse_price_value(fallback_price)
    best_url: str | None = None
    best_frag = ""
    best_score = -1.0

    for m in CARD_RE.finditer(page_html):
        raw_cand_url = m.group(1)
        card_body = m.group(2)
        proxy_base, frag = normalize_onual_candidate_url(raw_cand_url)

        m_slug = SLUG_EXTRACT_RE.search(proxy_base)
        cand_slug = m_slug.group(1).lower() if m_slug else proxy_base.lower()
        cand_words = set(cand_slug.split("-"))

        # 1. İlk anlamlı kelime (Marka/Ürün adı, örn. 'selpak', 'solo', 'delly') adayda YOKSA kesinlikle atla!
        if brand_word not in cand_words and brand_word not in cand_slug:
            continue

        matched_words = sum(1 for w in meaningful_words if w in cand_words or w in cand_slug)
        overlap_ratio = matched_words / len(meaningful_words)

        score = 0.0
        if cand_slug == target_slug or target_slug in cand_slug:
            score += 1000.0
        elif overlap_ratio < 0.6:
            # Anlamlı kelimelerin en az %60'ı uyuşmuyorsa kesinlikle atla
            continue
        score += overlap_ratio * 100.0

        # Mağaza kontrolü
        if fallback_store:
            m_st = CARD_STORE_RE.search(card_body)
            if m_st:
                card_store = slugify_tr(html.unescape(m_st.group(1)))
                if card_store and (fallback_store in card_store or card_store in fallback_store):
                    score += 200.0
                elif card_store:
                    score -= 300.0

        # Fiyat kontrolü (#fiyat=305 ile mesajdaki 305 TL eşleşiyorsa büyük puan ver)
        frag_qs = parse_qs(frag)
        cand_fiyat_list = frag_qs.get("fiyat")
        if target_price_val is not None and cand_fiyat_list:
            cand_price_val = parse_price_value(cand_fiyat_list[0])
            if cand_price_val is not None and abs(cand_price_val - target_price_val) < 1.0:
                score += 300.0

        if score > best_score:
            best_score = score
            best_url = proxy_base
            best_frag = frag

    return best_url, best_frag, best_score


async def find_onual_product_via_translate(
    fallback_title: str | None,
    httpx_client: httpx.AsyncClient,
    curl_session=None,
    fallback_price: str | None = None,
    fallback_store: str | None = None,
    skip_homepage: bool = False,
) -> tuple[str | None, str]:
    """
    Bulut sunucularda (Render/Koyeb) zxro.com 403 verdiğinde:
    - onual_ekstra mesajlarında (skip_homepage=True) anasayfayı hiç sorgulamadan doğrudan /arama?parca=1&s=1 çalıştırır (~500 ms kazanç).
    - onual_firsat mesajlarında önce 3 saniyelik RAM önbellekli anasayfayı kontrol eder, yoksa /arama'ya geçer.
    """
    global CACHED_HOME_HTML, CACHED_HOME_TS
    if not fallback_title:
        return None, ""

    target_slug = slugify_tr(fallback_title)
    if not target_slug:
        return None, ""

    async def check_homepage() -> tuple[str | None, str]:
        global CACHED_HOME_HTML, CACHED_HOME_TS
        now_m = time.monotonic()
        if CACHED_HOME_HTML and (now_m - CACHED_HOME_TS) <= 2.5:
            home_u, home_f, home_sc = pick_best_onual_candidate(
                CACHED_HOME_HTML, target_slug, fallback_price, fallback_store
            )
            if home_u and home_sc >= 60.0:
                return home_u, home_f

        # /index.php Cloudflare statik önbelleğini (cf-cache-status: HIT, 60sn gecikme) %100 bypass edip
        # cf-cache-status: DYNAMIC olarak saniyesi saniyesine canlı anasayfayı (#kupon, #link_h, #coklu ile) döndürür.
        # Sabit URL kullanıldığı için Google Translate 429 rate-limit tetiklemez!
        home_candidates = (
            ("https://onual-com.translate.goog/index.php?_x_tr_sl=en&_x_tr_tl=tr&_x_tr_hl=tr",)
            if ZXRO_CLOUDFLARE_BLOCKED
            else (
                "https://onual.com/index.php",
                "https://onual-com.translate.goog/index.php?_x_tr_sl=en&_x_tr_tl=tr&_x_tr_hl=tr",
            )
        )
        for home_url in home_candidates:
            try:
                st, _, home_html = await http_get_no_redirect(home_url, httpx_client, curl_session)
                if st == 200 and home_html:
                    CACHED_HOME_HTML = home_html
                    CACHED_HOME_TS = time.monotonic()
                    home_u, home_f, home_sc = pick_best_onual_candidate(
                        home_html, target_slug, fallback_price, fallback_store
                    )
                    if home_u and home_sc >= 60.0:
                        return home_u, home_f
            except Exception as exc:
                logger.warning("Anasayfa arama uyarısı (%s): %s", home_url, exc)
        return None, ""

    async def check_search() -> tuple[str | None, str]:
        try:
            tr_words = re.findall(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ]+", fallback_title)[:10]
            q_str = " ".join(tr_words) if tr_words else " ".join(target_slug.split("-")[:10])
            search_url = (
                f"https://onual-com.translate.goog/arama?q={quote(q_str)}&parca=1&s=1"
                "&_x_tr_sl=en&_x_tr_tl=tr&_x_tr_hl=tr"
            )
            st, _, search_html = await http_get_no_redirect(search_url, httpx_client, curl_session)
            if st == 200 and search_html:
                search_u, search_f, search_sc = pick_best_onual_candidate(
                    search_html, target_slug, fallback_price, fallback_store
                )
                if search_u and search_sc >= 60.0:
                    return search_u, search_f
        except Exception as exc:
            logger.warning("Translate parca=1&s=1 arama uyarısı: %s", exc)
        return None, ""

    if skip_homepage:
        u, f = await check_search()
        if u:
            return u, f
        return await check_homepage()

    u, f = await check_homepage()
    if u:
        return u, f
    return await check_search()


async def http_get_no_redirect(url: str, httpx_client: httpx.AsyncClient, curl_session=None):
    """Bulut (Render/Koyeb) Cloudflare ve Akamai (app.hb.biz) engellerini aşmak için önce curl_cffi (Chrome TLS), yoksa httpx kullanır."""
    global ZXRO_CLOUDFLARE_BLOCKED
    host = urlparse(url).netloc.lower()
    is_onual_or_zxro = "zxro.com" in host or "onual.com" in host or "onu.al" in host

    if curl_session is not None:
        resp = await curl_session.get(url, allow_redirects=False, timeout=6.0)
        if resp.status_code == 403:
            if is_onual_or_zxro:
                # zxro.com / onual.com 403'ü ülke (Geo-IP) engelidir; Safari ile tekrar denemek sadece ~600ms kaybettirir
                ZXRO_CLOUDFLARE_BLOCKED = True
            elif HAS_CURL_CFFI:
                async with CurlAsyncSession(
                    impersonate="safari17_0",
                    headers={"Accept-Language": "tr-TR,tr;q=0.9"},
                ) as fallback_s:
                    resp = await fallback_s.get(url, allow_redirects=False, timeout=6.0)
        return resp.status_code, resp.headers, resp.text
    resp = await httpx_client.get(url, follow_redirects=False)
    if resp.status_code == 403 and is_onual_or_zxro:
        ZXRO_CLOUDFLARE_BLOCKED = True
    return resp.status_code, resp.headers, resp.text


async def fetch_cross_onual_price_history(
    fallback_title: str | None,
    fallback_price: str | None,
    fallback_store: str | None,
    client: httpx.AsyncClient,
    curl_session=None,
) -> dict | None:
    """TAZEFIRSAT gibi doğrudan mağaza kısaltması paylaşan kanallardaki ürünün fiyat geçmişini onual.com'dan çapraz sorgular."""
    if not fallback_title:
        return None
    try:
        prod_url, _ = await find_onual_product_via_translate(
            fallback_title,
            client,
            curl_session,
            fallback_price=fallback_price,
            fallback_store=fallback_store,
        )
        if not prod_url:
            return None
        st, _, html_text = await http_get_no_redirect(prod_url, client, curl_session)
        if st == 200 and html_text:
            return extract_price_history(html_text)
    except Exception as exc:
        logger.warning("Çapraz fiyat geçmişi sorgu uyarısı: %s", exc)
    return None


async def resolve_discount_link(
    url: str,
    client: httpx.AsyncClient,
    fallback_title: str | None = None,
    fallback_price: str | None = None,
    fallback_notes: list[str] | None = None,
    fallback_store: str | None = None,
    fallback_coklu: str | None = None,
    fallback_kupon: str | None = None,
    skip_homepage: bool = False,
    curl_session=None,
) -> dict:
    t0 = time.perf_counter()
    current_url = html.unescape(url.strip())
    fragment = urlparse(current_url).fragment

    parsed_init = urlparse(current_url)
    init_host = parsed_init.netloc.lower()
    is_onual_source = any(h in init_host for h in ("onu.al", "zxro.com", "onual.com"))

    # Yöntem 1: TAZEFIRSAT vb. doğrudan mağaza linki içeren mesajlarda arka planda paralel olarak onual.com fiyat geçmişini sorgula
    cross_history_task = None
    if not is_onual_source and fallback_title:
        cross_history_task = asyncio.create_task(
            fetch_cross_onual_price_history(
                fallback_title, fallback_price, fallback_store, client, curl_session
            )
        )

    async def get_cross_ph() -> dict | None:
        if cross_history_task is None:
            return None
        try:
            return await cross_history_task
        except Exception:
            return None

    if init_host in ("onu.al", "www.onu.al"):
        current_url = f"https://zxro.com{parsed_init.path}"
    elif init_host in ("link.amazon", "www.link.amazon"):
        current_url = f"https://amzlinks.in{parsed_init.path}"

    if "amazon.com.tr" in init_host:
        cleaned = clean_store_url(current_url)
        asin = extract_amazon_asin(cleaned)
        cross_ph = await get_cross_ph()
        return {
            "input_url": url,
            "title": fallback_title,
            "store_url": cleaned,
            "fiyat": fallback_price,
            "kupon": fallback_kupon,
            "coklu": fallback_coklu,
            "notes": fallback_notes or [],
            "campaign_url": None,
            "asin": asin,
            "price_history": cross_ph,
            "amazon_cart_url": (
                f"https://www.amazon.com.tr/gp/aws/cart/add.html?ASIN.1={asin}&Quantity.1=1"
                if asin
                else None
            ),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    resp_text = ""
    parallel_campaign_task = None
    for _ in range(6):
        p_curr = urlparse(current_url)
        curr_host = p_curr.netloc.lower()

        cleaned_candidate = clean_store_url(current_url)
        if cleaned_candidate != current_url:
            asin = extract_amazon_asin(cleaned_candidate)
            frag_info = parse_fragment_info(fragment)
            cross_ph = await get_cross_ph()
            return {
                "input_url": url,
                "title": fallback_title,
                "store_url": cleaned_candidate,
                "fiyat": frag_info.get("fiyat") or fallback_price,
                "kupon": frag_info.get("kupon") or fallback_kupon,
                "coklu": frag_info.get("coklu") or fallback_coklu,
                "notes": fallback_notes or [],
                "campaign_url": frag_info.get("campaign_url"),
                "asin": asin,
                "price_history": cross_ph,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if any(
            store in curr_host
            for store in (
                "amazon.com.tr",
                "trendyol.com",
                "hepsiburada.com",
                "teknosa.com",
                "n11.com",
                "pazarama.com",
                "boyner.com.tr",
                "mediamarkt.com.tr",
            )
        ):
            cleaned_final = clean_store_url(current_url)
            asin = extract_amazon_asin(cleaned_final)
            frag_info = parse_fragment_info(fragment)
            cross_ph = await get_cross_ph()
            return {
                "input_url": url,
                "title": fallback_title,
                "store_url": cleaned_final,
                "fiyat": frag_info.get("fiyat") or fallback_price,
                "kupon": frag_info.get("kupon") or fallback_kupon,
                "coklu": frag_info.get("coklu") or fallback_coklu,
                "notes": fallback_notes or [],
                "campaign_url": frag_info.get("campaign_url"),
                "asin": asin,
                "price_history": cross_ph,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        fetch_url = current_url.split("#")[0]
        # Render/Koyeb üzerinde zxro.com Cloudflare Geo-IP engeli tespit edildiyse boşa 403 beklemeyip 0 ms ile doğrudan Translate proxy'ye geç
        if ZXRO_CLOUDFLARE_BLOCKED and ("zxro.com" in curr_host or "onu.al" in curr_host):
            status_code, headers, resp_text = 403, {}, ""
        else:
            status_code, headers, resp_text = await http_get_no_redirect(fetch_url, client, curl_session)

        # Eğer bulut sunucusu (Render/Koyeb) Türkiye dışı IP olduğu için zxro.com veya onual.com 403 dönerse:
        if status_code == 403:
            if "onual.com" in curr_host:
                proxy_u = to_translate_proxy_url(fetch_url)
                status_code, headers, resp_text = await http_get_no_redirect(proxy_u, client, curl_session)
            elif "zxro.com" in curr_host or "onu.al" in curr_host:
                proxy_prod_url, proxy_frag = await find_onual_product_via_translate(
                    fallback_title,
                    client,
                    curl_session,
                    fallback_price=fallback_price,
                    fallback_store=fallback_store,
                    skip_homepage=skip_homepage,
                )
                if proxy_prod_url:
                    if proxy_frag and not fragment:
                        fragment = proxy_frag
                    current_url = proxy_prod_url
                    # Eğer fragment içinde kampanya kısaltması (#link_h, #link_y vb.) varsa ürün sayfasıyla paralel çözmeye başla
                    early_camp = parse_fragment_info(fragment).get("campaign_url")
                    if early_camp and parallel_campaign_task is None:
                        parallel_campaign_task = asyncio.create_task(
                            http_get_no_redirect(early_camp, client, curl_session)
                        )
                    status_code, headers, resp_text = await http_get_no_redirect(
                        proxy_prod_url, client, curl_session
                    )

        if status_code in (301, 302, 303, 307, 308):
            loc = headers.get("location") or headers.get("Location")
            if not loc or "google.com/sorry" in loc:
                break
            loc_parsed = urlparse(loc)
            if loc_parsed.fragment:
                fragment = loc_parsed.fragment
            if not loc_parsed.netloc:
                base = urlparse(fetch_url)
                current_url = f"{base.scheme}://{base.netloc}{loc}"
            else:
                current_url = loc
            continue
        break

    html_text = resp_text or ""

    frag_info = parse_fragment_info(fragment)
    store_url = None
    m_btn = BUTTON_HREF_RE.search(html_text)
    if m_btn:
        raw_href = m_btn.group(1) or m_btn.group(2)
        store_url = clean_store_url(raw_href)

    # Eğer onual.com sayfasında #link_h veya #link_y gibi kampanya kısaltması varsa ve mağaza linki
    # sadece genel arama linkiyse (/ara?q=...) ya da boşsa, kampanya kısaltmasını da çözüp tam ürün linkini al!
    campaign_short = frag_info.get("campaign_url")
    if campaign_short and (not store_url or "/ara?q=" in store_url):
        try:
            if parallel_campaign_task is not None:
                c_status, c_headers, _ = await parallel_campaign_task
                parallel_campaign_task = None
            else:
                c_status, c_headers, _ = await http_get_no_redirect(campaign_short, client, curl_session)
            if c_status in (301, 302, 303, 307, 308):
                c_loc = c_headers.get("location") or c_headers.get("Location")
                if c_loc:
                    resolved_camp = clean_store_url(c_loc)
                    if resolved_camp and resolved_camp.startswith("http"):
                        store_url = resolved_camp
        except Exception:
            pass
    elif parallel_campaign_task is not None:
        parallel_campaign_task.cancel()

    if (
        not store_url
        and current_url
        and not any(d in urlparse(current_url).netloc.lower() for d in INTERMEDIATE_DOMAINS)
    ):
        store_url = clean_store_url(current_url)

    # Aracı linklerin (zxro.com, onu.al, translate.goog) çözümlenmeden mağaza linki olarak gitmesini kesin olarak engelle
    if store_url and any(d in urlparse(store_url).netloc.lower() for d in INTERMEDIATE_DOMAINS):
        store_url = None

    m_title = TITLE_RE.search(html_text)
    title = (html.unescape(m_title.group(1)).strip() if m_title else None) or fallback_title

    image_url = None
    for m_img in PRODUCT_IMG_RE.finditer(html_text):
        candidate_img = html.unescape(m_img.group(1) or m_img.group(2) or "").strip()
        if candidate_img.startswith("http"):
            image_url = candidate_img
            break

    frag_info = parse_fragment_info(fragment)
    frag_fiyat = frag_info.get("fiyat")
    # Arama sayfasından (&s=1) gelen linklerde #fiyat eski katalog fiyatı olabildiği için,
    # Telegram mesajında güncel indirimli fiyat (fallback_price) varsa ve daha düşükse (veya kullanici= yoksa) mesajdaki fiyatı esas al
    if fallback_price and (
        not frag_fiyat
        or "kullanici=" not in fragment
        or (
            parse_price_value(fallback_price) is not None
            and parse_price_value(frag_fiyat) is not None
            and parse_price_value(fallback_price) < parse_price_value(frag_fiyat)
        )
    ):
        fiyat = fallback_price
    else:
        fiyat = frag_fiyat
    if not fiyat:
        m_price = PRICE_HTML_RE.search(html_text)
        if m_price:
            fiyat = html.unescape(m_price.group(1)).strip().replace("TL", "").strip()

    asin = extract_amazon_asin(store_url) if store_url else None
    price_history = extract_price_history(html_text) or await get_cross_ph()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "input_url": url,
        "resolved_onual_url": current_url,
        "title": title,
        "image_url": image_url,
        "store_url": store_url,
        "fiyat": fiyat,
        "kupon": frag_info.get("kupon") or fallback_kupon,
        "coklu": frag_info.get("coklu") or fallback_coklu,
        "notes": fallback_notes or [],
        "campaign_url": frag_info.get("campaign_url"),
        "asin": asin,
        "price_history": price_history,
        "elapsed_ms": elapsed_ms,
    }


def is_supported_candidate_url(raw_url: str) -> bool:
    try:
        host = urlparse(raw_url).netloc.lower()
    except Exception:
        return False
    if not host:
        return False
    if any(ign in host for ign in IGNORED_DOMAINS):
        return False
    return any(d in host for d in SUPPORTED_DOMAINS)


def normalize_input_url(u: str) -> str:
    """URL karşılaştırması için sonundaki gereksiz işaretleri ve slash'ları temizler."""
    u = html.unescape(u.strip()).rstrip(".,;!)")
    return u


def extract_candidate_urls(event) -> list[str]:
    urls: list[str] = []
    seen_norm: set[str] = set()
    text = event.raw_text or ""

    def add_url(candidate: str):
        norm = normalize_input_url(candidate)
        # Hem tam URL hem de fragment'sız temel URL bazında aynı mesajda kopya olmasını engelle
        base_key = norm.split("#")[0].rstrip("/").lower()
        if is_supported_candidate_url(norm) and base_key not in seen_norm:
            seen_norm.add(base_key)
            urls.append(norm)

    # 1. Metin içindeki açık URL'ler
    for m in URL_REGEX.finditer(text):
        add_url(m.group(0))

    # 2. Gizli/formatlı link entity'leri (açık metin URL'leri zaten 1. adımda URL_REGEX ile hatasız çekiliyor)
    if event.message and event.message.entities:
        for ent in event.message.entities:
            if isinstance(ent, MessageEntityTextUrl) and ent.url:
                add_url(ent.url)

    # 3. Mesaj altı inline butonlardaki URL'ler
    if event.message and event.message.buttons:
        for row in event.message.buttons:
            for btn in row:
                btn_url = getattr(btn, "url", None)
                if btn_url:
                    add_url(btn_url)

    return urls


def format_notification_message(res: dict) -> str:
    lines: list[str] = []
    matched_kw = res.get("matched_watchlist")
    if matched_kw:
        lines.append("🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥")
        lines.append(f"🚨 **KİŞİSEL ALARM (#{str(matched_kw).upper()})** 🚨")

    title = res.get("title") or "İndirim Fırsatı"
    lines.append(f"🔥 **{title}**")

    if res.get("kupon"):
        lines.append(f"🎟️ **Kupon:** `{res['kupon']}`")

    for note in res.get("notes") or []:
        md_note = COUPON_IN_NOTE_RE.sub(r"`\1`", str(note))
        lines.append(md_note)

    if res.get("coklu"):
        parts = res["coklu"].split("-")
        if len(parts) == 2:
            lines.append(f"📦 **Çoklu Alım: {parts[0]} adetx{parts[1]} TL**")

    if res.get("fiyat"):
        price_str = str(res["fiyat"]).strip()
        if not price_str.upper().endswith("TL"):
            price_str = f"{price_str} TL"
        disc_pct = compute_discount_pct(res)
        pct_badge = f" (%{disc_pct} İndirim)" if disc_pct else ""
        lines.append(f"💰 **Fiyat: {price_str}{pct_badge}**")

    ph = res.get("price_history") or {}
    if ph.get("avg"):
        lines.append(f"📊 **Ortalama: {ph['avg']}**")
    if ph.get("min"):
        lines.append(f"⬇️ **En Düşük: {ph['min']}**")

    if ph.get("recent"):
        hist_str = " ← ".join(ph["recent"]) + " TL"
        lines.append(f"📉 **Geçmiş:** {hist_str}")

    if res.get("store_url"):
        lines.append(f"🛍️ {res['store_url']}")

    return "\n".join(lines)


async def register_bot_commands_menu(http_client: httpx.AsyncClient):
    """@WhiteWaker_bot özel sohbetinde sol alt Menu (/) butonuna tıklandığında çıkacak hazır komut menüsünü tanımlar."""
    if not BOT_TOKEN:
        return
    commands = [
        {"command": "ekle", "description": "Kişisel alarm kelimesi ekle (ör: /ekle dyson, airfryer)"},
        {"command": "sil", "description": "Kişisel alarm listesinden kelime çıkar (ör: /sil dyson)"},
        {"command": "liste", "description": "Kişisel takip ettiğiniz kelimeleri göster"},
        {"command": "temizle", "description": "Kişisel takip listenizi sıfırlayın"},
        {"command": "durum", "description": "Bot durumunu ve alarm istatistiklerinizi göster"},
        {"command": "yardim", "description": "Kişisel alarm kullanım rehberini göster"},
    ]
    try:
        # Özel sohbetlerde komut menüsünü göster, ortak kanal/grupta komut menüsünü temizle
        await http_client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/setMyCommands",
            json={"commands": commands, "scope": {"type": "all_private_chats"}},
            timeout=6.0,
        )
        await http_client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/deleteMyCommands",
            json={"scope": {"type": "all_chat_administrators"}},
            timeout=6.0,
        )
    except Exception:
        pass


async def handle_bot_command(
    text: str,
    user_id: int,
    reply_chat_id: int | str,
    owner_id: int,
    http_client: httpx.AsyncClient,
    tg_client: TelegramClient,
    source_channels: list,
):
    """Abonenin @WhiteWaker_bot özel sohbetinden (DM) gönderdiği kişisel alarm komutlarını abone bazlı işler."""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return

    parts = raw.split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd == "/start" and arg == "alarm":
        arg = ""

    uid_key = str(user_id)
    user_keywords = USER_WATCHLISTS.setdefault(uid_key, [])
    max_kw = 100 if user_id == owner_id else MAX_KEYWORDS_PER_USER
    reply_html = None

    if cmd in ("/start", "/yardim", "/help"):
        kw_str = ", ".join(f"<code>{html.escape(k)}</code>" for k in user_keywords) or "<i>Henüz kelime eklenmedi</i>"
        reply_html = (
            "🤖 <b>Kişisel İndirim Alarm Paneli</b>\n\n"
            "Eklediğiniz kelimeler <b>yalnızca size özeldir</b> (diğer aboneleri veya ortak kanalı etkilemez).\n"
            "Takip ettiğiniz ürünü içeren bir fırsat yakalandığında:\n"
            "• Kanaldaki dip fiyat filtresine takılsa bile <b>doğrudan size özel mesaj (DM)</b> olarak gönderilir.\n"
            "• Mesajın başında <b>10 alev (🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥)</b> ve <b>🚨 KİŞİSEL ALARM</b> uyarısı yer alır.\n\n"
            "📌 <b>Komutlarınız:</b>\n"
            "• <code>/ekle dyson</code> veya <code>/ekle iphone, lego, kahve makinesi</code>\n"
            "• <code>/sil lego</code> — Listenizden kelimeyi çıkarır\n"
            "• <code>/liste</code> — Kişisel alarm listenizi gösterir\n"
            "• <code>/temizle</code> — Kişisel alarm listenizi sıfırlar\n"
            "• <code>/durum</code> — İstatistikleri gösterir\n\n"
            f"🎯 <b>Kişisel Takip Listeniz ({len(user_keywords)}/{max_kw}):</b> {kw_str}"
        )

    elif cmd in ("/ekle", "/add", "/takip"):
        if not arg:
            reply_html = "⚠️ Lütfen eklenecek kelimeyi yazın.\nÖrnek: <code>/ekle dyson</code> veya <code>/ekle airfryer, stanley, lego</code>"
        else:
            new_items = [x.strip().lower() for x in re.split(r"[,;\n]+", arg) if x.strip()]
            added = []
            limit_hit = False
            for item in new_items:
                if len(item) < 2:
                    continue
                if len(user_keywords) >= max_kw:
                    limit_hit = True
                    break
                if item not in user_keywords:
                    user_keywords.append(item)
                    added.append(item)
            if added:
                await persist_watchlist_to_telegram(tg_client)
            kw_str = ", ".join(f"<code>{html.escape(k)}</code>" for k in user_keywords) or "<i>Boş</i>"
            limit_note = f"\n⚠️ <i>Maksimum {max_kw} kelime sınırına ulaşıldı.</i>" if limit_hit else ""
            if added:
                added_str = ", ".join(f"<b>{html.escape(a)}</b>" for a in added)
                reply_html = (
                    f"✅ {added_str} <b>kişisel</b> alarm listenize eklendi!{limit_note}\n"
                    f"🔔 Eşleşen fırsatlar yakalandığında yalnızca size özel mesaj (DM) olarak gönderilecek.\n\n"
                    f"🎯 <b>Listeniz ({len(user_keywords)}/{max_kw}):</b> {kw_str}"
                )
            elif limit_hit:
                reply_html = f"⚠️ Kişisel listeniz dolu ({max_kw}/{max_kw}). Yeni eklemek için önce <code>/sil kelime</code> kullanın."
            else:
                reply_html = f"ℹ️ Belirttiğiniz kelimeler zaten kişisel listenizde mevcut.\n🎯 <b>Listeniz:</b> {kw_str}"

    elif cmd in ("/sil", "/cikar", "/del", "/remove"):
        if not arg:
            reply_html = "⚠️ Lütfen silinecek kelimeyi yazın.\nÖrnek: <code>/sil dyson</code>"
        else:
            to_remove = [x.strip().lower() for x in re.split(r"[,;\n]+", arg) if x.strip()]
            removed = []
            for r_item in to_remove:
                norm_r = normalize_tr_text(r_item)
                for existing in list(user_keywords):
                    if existing == r_item or normalize_tr_text(existing) == norm_r:
                        user_keywords.remove(existing)
                        removed.append(existing)
            if removed:
                await persist_watchlist_to_telegram(tg_client)
            kw_str = ", ".join(f"<code>{html.escape(k)}</code>" for k in user_keywords) or "<i>Boş</i>"
            if removed:
                rem_str = ", ".join(f"<b>{html.escape(x)}</b>" for x in removed)
                reply_html = f"🗑️ {rem_str} kişisel listenizden çıkarıldı.\n🎯 <b>Güncel Listeniz ({len(user_keywords)}/{max_kw}):</b> {kw_str}"
            else:
                reply_html = f"⚠️ <code>{html.escape(arg)}</code> kişisel listenizde bulunamadı.\n🎯 <b>Listeniz:</b> {kw_str}"

    elif cmd in ("/liste", "/list"):
        if not user_keywords:
            reply_html = "🎯 Kişisel alarm listeniz şu an boş.\nEklemek için: <code>/ekle ürün veya marka</code>"
        else:
            items_formatted = "\n".join(f"  {i+1}. 🔔 <code>{html.escape(k)}</code>" for i, k in enumerate(user_keywords))
            reply_html = (
                f"🎯 <b>Kişisel Alarm Listeniz ({len(user_keywords)}/{max_kw} kelime):</b>\n\n"
                f"{items_formatted}\n\n"
                "<i>Silmek için:</i> <code>/sil kelime</code>"
            )

    elif cmd in ("/temizle", "/clear"):
        USER_WATCHLISTS.pop(uid_key, None)
        await persist_watchlist_to_telegram(tg_client)
        reply_html = "🗑️ Kişisel alarm listeniz tamamen temizlendi."

    elif cmd in ("/durum", "/status"):
        uptime_sec = int(time.time() - BOT_START_TIME)
        hours, rem = divmod(uptime_sec, 3600)
        mins, secs = divmod(rem, 60)
        kw_str = ", ".join(f"<code>{html.escape(k)}</code>" for k in user_keywords) or "<i>Yok</i>"
        ch_str = ", ".join(f"<code>{html.escape(str(c))}</code>" for c in source_channels)
        admin_extra = ""
        if user_id == owner_id:
            active_subs = sum(1 for v in USER_WATCHLISTS.values() if v)
            total_kws = sum(len(v) for v in USER_WATCHLISTS.values())
            admin_extra = f"\n👥 <b>Aktif Alarm Abonesi:</b> {active_subs} kişi ({total_kws} toplam kelime)"
        reply_html = (
            "🟢 <b>Bot Durumu: 7/24 Aktif</b>\n\n"
            f"⏱️ <b>Çalışma Süresi:</b> {hours} sa {mins} dk {secs} sn\n"
            f"📨 <b>Kanala Gönderilen Dip Fırsat:</b> {TOTAL_SENT_COUNT} adet\n"
            f"📡 <b>Dinlenen Kanallar:</b> {ch_str}"
            f"{admin_extra}\n"
            f"🎯 <b>Sizin Alarm Kelimeleriniz ({len(user_keywords)}/{max_kw}):</b> {kw_str}"
        )

    if reply_html:
        try:
            await http_client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": reply_chat_id,
                    "text": reply_html,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=6.0,
            )
        except Exception as exc:
            logger.warning("Komut yanıtı gönderilemedi: %s", exc)


async def poll_bot_commands(
    http_client: httpx.AsyncClient,
    tg_client: TelegramClient,
    owner_id: int,
    target_channel_id: int | str,
    source_channels: list,
):
    """@WhiteWaker_bot özel sohbetine (DM) gelen abone bazlı komutları dinler; kanal içine yazılan komutları temizleyip DM'e yönlendirir."""
    if not BOT_TOKEN:
        return
    await register_bot_commands_menu(http_client)
    offset = 0
    base_api = f"https://api.telegram.org/bot{BOT_TOKEN}"

    # İlk açılışta eski bekleyen update'lerin son offset'ini al
    try:
        r = await http_client.get(f"{base_api}/getUpdates", params={"timeout": 0}, timeout=5.0)
        if r.status_code == 200:
            items = r.json().get("result") or []
            if items:
                offset = items[-1]["update_id"] + 1
    except Exception:
        pass

    known_cmds = {
        "/start", "/yardim", "/help",
        "/ekle", "/add", "/takip",
        "/sil", "/cikar", "/del", "/remove",
        "/liste", "/list",
        "/temizle", "/clear",
        "/durum", "/status",
    }

    while True:
        try:
            r = await http_client.get(
                f"{base_api}/getUpdates",
                params={"offset": offset, "timeout": 15, "allowed_updates": json.dumps(["message", "channel_post"])},
                timeout=22.0,
            )
            if r.status_code == 200:
                data = r.json()
                for upd in data.get("result") or []:
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or upd.get("channel_post")
                    if not msg:
                        continue
                    text = (msg.get("text") or "").strip()
                    if not text.startswith("/"):
                        continue

                    cmd_base = text.split(maxsplit=1)[0].lower().split("@")[0]
                    if cmd_base not in known_cmds:
                        continue

                    chat_info = msg.get("chat") or {}
                    chat_id = chat_info.get("id")
                    chat_type = chat_info.get("type", "")
                    sender_id = (msg.get("from") or {}).get("id")
                    msg_id = msg.get("message_id")

                    # 1. Eğer bir kullanıcı/yönetici ortak kanal veya grup içine /ekle vb. yazdıysa:
                    # ortak kanalı etkileme, komut mesajını sil ve özel sohbete (DM) yönlendir!
                    if str(chat_id) == str(target_channel_id) or chat_type != "private":
                        if str(chat_id) == str(target_channel_id):
                            async def _cleanup_and_redirect(cid, mid):
                                try:
                                    if mid:
                                        await http_client.post(
                                            f"{base_api}/deleteMessage",
                                            json={"chat_id": cid, "message_id": mid},
                                            timeout=5.0,
                                        )
                                    bot_link = f"https://t.me/{BOT_USERNAME}?start=alarm" if BOT_USERNAME else None
                                    warn_payload: dict = {
                                        "chat_id": cid,
                                        "text": (
                                            "🔔 <b>Kişisel Ürün Alarmları Abone Bazlıdır!</b>\n"
                                            "Diğer aboneleri etkilemeden kendi özel takip listenizi oluşturmak için "
                                            f"lütfen bota özelden (DM) yazın: @{html.escape(BOT_USERNAME or 'WhiteWaker_bot')}"
                                        ),
                                        "parse_mode": "HTML",
                                    }
                                    if bot_link:
                                        warn_payload["reply_markup"] = {
                                            "inline_keyboard": [[{"text": "🔔 Özelden Kişisel Alarm Kur", "url": bot_link}]]
                                        }
                                    sr = await http_client.post(f"{base_api}/sendMessage", json=warn_payload, timeout=5.0)
                                    if sr.status_code == 200 and sr.json().get("ok"):
                                        warn_mid = sr.json()["result"]["message_id"]
                                        await asyncio.sleep(15)
                                        await http_client.post(
                                            f"{base_api}/deleteMessage",
                                            json={"chat_id": cid, "message_id": warn_mid},
                                            timeout=5.0,
                                        )
                                except Exception:
                                    pass

                            asyncio.create_task(_cleanup_and_redirect(chat_id, msg_id))
                        continue

                    # 2. Özel sohbetten (DM) gelen komutlar: abone kontrolü yap ve sadece o abonenin listesini güncelle
                    if not sender_id:
                        continue

                    is_sub = await is_channel_subscriber(http_client, target_channel_id, sender_id, owner_id)
                    if not is_sub:
                        join_markup = None
                        if TARGET_CHAT_RAW.startswith("http"):
                            join_markup = {
                                "inline_keyboard": [[{"text": "📢 Link Takip Kanalına Katıl", "url": TARGET_CHAT_RAW}]]
                            }
                        deny_payload: dict = {
                            "chat_id": chat_id,
                            "text": (
                                "🔒 <b>Kişisel İndirim Alarmı Sadece Kanal Abonelerine Özeldir!</b>\n\n"
                                "Kendi özel ürün takip listenizi oluşturmak için önce <b>Link Takip</b> kanalına katılın, "
                                "ardından tekrar <code>/start</code> veya <code>/ekle</code> yazın."
                            ),
                            "parse_mode": "HTML",
                        }
                        if join_markup:
                            deny_payload["reply_markup"] = join_markup
                        await http_client.post(f"{base_api}/sendMessage", json=deny_payload, timeout=6.0)
                        continue

                    await handle_bot_command(
                        text,
                        sender_id,
                        chat_id,
                        owner_id,
                        http_client,
                        tg_client,
                        source_channels,
                    )
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(3)


async def warmup_connections(http_client: httpx.AsyncClient, curl_session=None):
    """Telegram Bot API ile HTTP/2 & TLS oturumunu sürekli sıcak tutar (0 ms handshake)."""
    tg_ping_url = f"https://api.telegram.org/bot{BOT_TOKEN}/getMe" if BOT_TOKEN else "https://api.telegram.org"
    while True:
        try:
            await http_client.get(tg_ping_url)
        except Exception:
            pass
        await asyncio.sleep(45)


async def run_bot(auth_only: bool = False):
    restore_session_from_env()
    health_server = None
    if not auth_only:
        health_server = await start_health_server()

    source_channels = parse_channels(SOURCE_CHANNELS_RAW)

    limits = httpx.Limits(max_keepalive_connections=20, max_connections=40, keepalive_expiry=120.0)
    # curl_cffi kendi TLS parmak iziyle birebir uyumlu User-Agent ve sec-ch-ua başlıklarını kullanmalı (Cloudflare mismatch önlemek için)
    curl_session = (
        CurlAsyncSession(
            impersonate="chrome120",
            headers={"Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7"},
        )
        if HAS_CURL_CFFI
        else None
    )
    if HAS_CURL_CFFI:
        logger.info("curl_cffi (Chrome 120 TLS Impersonation) aktif - Cloudflare & Akamai korumaları aşılacak.")

    async with httpx.AsyncClient(headers=HEADERS, http2=True, timeout=6.0, limits=limits) as http_client:
        try:
            await asyncio.gather(
                http_client.head("https://onual.com/"),
                http_client.head("https://zxro.com/"),
                return_exceptions=True,
            )
        except Exception:
            pass

        while True:
            client = TelegramClient(
                SESSION_NAME,
                API_ID,
                API_HASH,
                connection_retries=None,
                retry_delay=2,
                auto_reconnect=True,
                request_retries=5,
            )

            try:
                await client.start()
                me = await client.get_me()
                logger.info(
                    "Telegram bağlantısı başarılı! Hesap: %s (@%s)",
                    me.first_name,
                    me.username or me.id,
                )

                if auth_only:
                    logger.info("Oturum (.session) dosyası başarıyla oluşturuldu ve doğrulandı.")
                    await client.disconnect()
                    return

                target_entity = await resolve_target_entity(client, TARGET_CHAT_RAW)
                bot_api_chat_id = get_bot_api_chat_id(target_entity)
                await ensure_bot_is_channel_admin(client, target_entity, http_client)
                await sync_watchlist_from_telegram(client, owner_id=me.id)
                logger.info(
                    "Dinlenen kanallar: %s -> Hedef Kanal: %s (Bot API Chat ID: %s) | Kayıtlı Alarm Abonesi: %d",
                    source_channels,
                    TARGET_CHAT_RAW,
                    bot_api_chat_id,
                    len(USER_WATCHLISTS),
                )

                @client.on(events.NewMessage(chats=source_channels))
                async def handler(event):
                    # Aynı Telegram mesajının birden fazla kez işlenmesini engelle
                    event_key = (event.chat_id, event.id)
                    if event_key in PROCESSED_EVENT_IDS:
                        return
                    PROCESSED_EVENT_IDS.add(event_key)
                    if len(PROCESSED_EVENT_IDS) > 1000:
                        PROCESSED_EVENT_IDS.clear()

                    raw_txt = event.raw_text or ""
                    urls = extract_candidate_urls(event)
                    if not urls:
                        return

                    (
                        fallback_title,
                        fallback_price,
                        fallback_notes,
                        fallback_store,
                        fallback_coklu,
                        fallback_kupon,
                        is_coupon_announcement,
                    ) = extract_message_context(raw_txt)
                    chat_username = (getattr(event.chat, "username", None) or "").lower()
                    is_ekstra_source = "onual_ekstra" in chat_username or "🤖" in raw_txt
                    logger.info("Yeni mesajda %d adet tekil link yakalandı: %s", len(urls), urls)

                    # Mesajda fotoğraf varsa (ör. TAZEFIRSAT) link çözümüyle aynı anda paralel olarak RAM'e indirmeye başla
                    photo_download_task = None
                    if event.message and getattr(event.message, "photo", None):
                        photo_download_task = asyncio.create_task(event.message.download_media(bytes))

                    tasks = [
                        resolve_discount_link(
                            u,
                            http_client,
                            fallback_title,
                            fallback_price,
                            fallback_notes=fallback_notes,
                            fallback_store=fallback_store,
                            fallback_coklu=fallback_coklu,
                            fallback_kupon=fallback_kupon,
                            skip_homepage=is_ekstra_source,
                            curl_session=curl_session,
                        )
                        for u in urls
                    ]
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    pre_downloaded_photo = None
                    if photo_download_task is not None:
                        try:
                            pre_downloaded_photo = await photo_download_task
                        except Exception:
                            pre_downloaded_photo = None

                    is_tagged_lowest = "en düşük fiyat" in raw_txt.lower()
                    m_avg_pct = AVG_DISCOUNT_PCT_RE.search(raw_txt)
                    avg_discount_pct = int(m_avg_pct.group(1)) if m_avg_pct else None
                    is_40pct_below_avg = bool(avg_discount_pct is not None and avg_discount_pct >= 40)

                    for u, res in zip(urls, results):
                        if isinstance(res, Exception):
                            logger.error("Link çözülürken hata (%s): %s", u, res)
                            continue
                        store_url = res.get("store_url")
                        if not store_url:
                            logger.warning("Mağaza linki bulunamadı (%s)", u)
                            continue

                        res["is_tagged_lowest"] = is_tagged_lowest
                        res["is_40pct_below_avg"] = is_40pct_below_avg
                        res["avg_discount_pct"] = avg_discount_pct
                        res["is_coupon_announcement"] = is_coupon_announcement

                        matched_subscribers = match_subscribers_watchlist(res.get("title"), raw_txt)
                        channel_eligible = is_at_or_below_min_price(res)

                        # 1. Abone bazlı kişisel DM alarmlarını arka planda (ana kanalı 0 ms geciktirmeden) sadece ilgili abonelere gönder!
                        if matched_subscribers:
                            pending_dms = [
                                (uid, kw)
                                for uid, kw in matched_subscribers
                                if not is_duplicate_store_url(store_url, res.get("asin"), scope=f"dm:{uid}")
                            ]
                            if pending_dms:
                                async def _dispatch_personal_dms(
                                    dm_targets: list[tuple[int, str]],
                                    base_res: dict,
                                    ev_msg,
                                    photo_bytes: bytes | None,
                                ):
                                    for target_uid, matched_kw in dm_targets:
                                        try:
                                            if not await is_channel_subscriber(
                                                http_client, bot_api_chat_id, target_uid, me.id
                                            ):
                                                continue
                                            dm_res = {**base_res, "matched_watchlist": matched_kw}
                                            await send_via_bot_api(
                                                http_client,
                                                target_uid,
                                                dm_res,
                                                event_message=ev_msg,
                                                pre_downloaded_photo=photo_bytes,
                                                pin_message=False,
                                            )
                                            logger.info(
                                                "Kişisel alarm DM gönderildi (Abone: %s, Kelime: %s): %s",
                                                target_uid,
                                                matched_kw,
                                                base_res.get("store_url"),
                                            )
                                        except Exception as dm_exc:
                                            logger.warning("Kişisel DM gönderim uyarısı (%s): %s", target_uid, dm_exc)

                                asyncio.create_task(
                                    _dispatch_personal_dms(pending_dms, dict(res), event.message, pre_downloaded_photo)
                                )

                        # 2. Ortak kanala SADECE genel dip fiyat / %40 ortalama altı / kupon duyurusu şartlarını sağlayanları gönder
                        if not channel_eligible:
                            ph = res.get("price_history") or {}
                            logger.info(
                                "En düşük fiyat filtresine takıldı (Fiyat: %s, En Düşük: %s): %s",
                                res.get("fiyat"),
                                ph.get("min"),
                                store_url,
                            )
                            continue

                        # Aynı ürün/mağaza linkinin veya ASIN'in ortak kanala kısa süre içinde tekrar atılmasını engelle
                        if is_duplicate_store_url(store_url, res.get("asin"), scope="channel"):
                            logger.info("Kopya ürün/link atlandı (zaten gönderildi): %s", store_url)
                            continue

                        msg_text = format_notification_message(res)
                        media_to_send = None
                        if event.message and getattr(event.message, "photo", None):
                            media_to_send = event.message.photo
                        elif res.get("image_url"):
                            media_to_send = res["image_url"]

                        async def dispatch_notification():
                            # Ortak kanala standart temiz formatta gönder (kimsenin özel alarmı kanalı sabitlemez / kirletmez)
                            sent_msg_id = await send_via_bot_api(
                                http_client,
                                bot_api_chat_id,
                                res,
                                event_message=event.message,
                                pre_downloaded_photo=pre_downloaded_photo,
                                pin_message=False,
                            )
                            if sent_msg_id is not None:
                                return

                            # Yedek: Bot kanala henüz eklenmemişse kullanıcı hesabıyla gönder
                            if media_to_send is not None:
                                try:
                                    await client.send_file(
                                        target_entity,
                                        file=media_to_send,
                                        caption=msg_text,
                                    )
                                    return
                                except Exception as img_exc:
                                    logger.warning("Görsel gönderilemedi (%s), metin olarak gönderiliyor...", img_exc)
                            await client.send_message(
                                target_entity,
                                msg_text,
                                link_preview=False,
                            )

                        try:
                            await dispatch_notification()
                            global TOTAL_SENT_COUNT
                            TOTAL_SENT_COUNT += 1
                            logger.info(
                                "Çözüldü ve hedef kanala gönderildi [%s ms]: %s",
                                res.get("elapsed_ms"),
                                store_url,
                            )
                        except FloodWaitError as e:
                            logger.warning("FloodWait: %d saniye bekleniyor...", e.seconds)
                            await asyncio.sleep(e.seconds)
                            await dispatch_notification()
                            TOTAL_SENT_COUNT += 1

                warmup_task = asyncio.create_task(warmup_connections(http_client, curl_session))
                cmd_poll_task = asyncio.create_task(
                    poll_bot_commands(http_client, client, me.id, bot_api_chat_id, source_channels)
                )
                try:
                    await client.run_until_disconnected()
                finally:
                    warmup_task.cancel()
                    cmd_poll_task.cancel()

            except (KeyboardInterrupt, SystemExit):
                logger.info("Bot kullanıcı tarafından durduruldu.")
                await client.disconnect()
                break
            except Exception as exc:
                logger.error("Bağlantı koptu veya hata oluştu: %s. 5 saniye içinde yeniden bağlanılıyor...", exc)
                try:
                    await client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(5)


if __name__ == "__main__":
    auth_only_flag = "--auth-only" in sys.argv
    try:
        asyncio.run(run_bot(auth_only=auth_only_flag))
    except KeyboardInterrupt:
        pass
