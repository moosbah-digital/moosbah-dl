"""
حماية من SSRF والاستخدام كبروكسي مفتوح — خدمة moosbah-dl (FastAPI + yt-dlp).

الفكرة:
1) قبل أي استدعاء لـyt-dlp، نتحقق من اللينك اللي جاي من المستخدم:
   - http/https بس، من غير يوزر/باسورد في اللينك.
   - ممنوع أي IP مكتوب مباشرة في اللينك.
   - الدومين لازم يكون من المنصات المدعومة (قائمة سماح).
   - بنحوّل الدومين لعناوين IP ونتأكد إن كل العناوين عامة (مش داخلية/loopback/link-local/reserved).
2) أي خطأ بيترجع للمستخدم برسالة عامة، والتفاصيل الحقيقية تتكتب في اللوج على السيرفر بس.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

# المنصات المدعومة فعلًا في الأداة (يوتيوب متوقف حاليًا حسب الصفحة)
ALLOWED_HOSTS = (
    "tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "facebook.com", "fb.watch", "fb.com",
    "instagram.com", "instagr.am",
    # "youtube.com", "youtu.be",  # شيل التعليق لما يوتيوب يرجع
)

MAX_URL_LENGTH = 2048

GENERIC_MESSAGES = {
    "bad": "اللينك مش صحيح",
    "unsupported": "الموقع ده مش مدعوم",
    "internal": "اللينك مش مسموح",
    "unresolved": "مش قادر أوصل للموقع ده",
}


class BadURL(ValueError):
    """لينك مرفوض — الرسالة آمنة تترجع للمستخدم."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _host_allowed(host: str, allowlist=ALLOWED_HOSTS) -> bool:
    host = host.rstrip(".").lower()
    return any(host == h or host.endswith("." + h) for h in allowlist)


def validate_url(raw: str, *, allowlist=ALLOWED_HOSTS, max_length: int = MAX_URL_LENGTH) -> str:
    """يرجّع لينك منظّف وآمن، أو يرمي BadURL."""
    if not isinstance(raw, str):
        raise BadURL(GENERIC_MESSAGES["bad"])
    raw = raw.strip()
    if not raw or len(raw) > max_length:
        raise BadURL(GENERIC_MESSAGES["bad"])

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise BadURL(GENERIC_MESSAGES["bad"])
    if parts.username or parts.password:
        raise BadURL(GENERIC_MESSAGES["bad"])

    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BadURL(GENERIC_MESSAGES["bad"])

    # 1) ممنوع IP مكتوب في اللينك (v4 أو v6)
    try:
        ipaddress.ip_address(host)
        raise BadURL(GENERIC_MESSAGES["internal"])
    except ValueError:
        pass

    # 2) قائمة السماح
    if allowlist is not None and not _host_allowed(host, allowlist):
        raise BadURL(GENERIC_MESSAGES["unsupported"])

    # 3) تحويل الدومين والتأكد إن كل العناوين عامة
    port = parts.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        raise BadURL(GENERIC_MESSAGES["unresolved"])

    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            raise BadURL(GENERIC_MESSAGES["internal"])
        if not ip.is_global:  # يستثني private / loopback / link-local / reserved / multicast
            raise BadURL(GENERIC_MESSAGES["internal"])

    # 4) نرجّع اللينك مبني من الأجزاء اللي اتفحصت (من غير fragment)
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


# ---------- حدود الحجم والوقت والتحميل المتزامن ----------

# أقصى حجم ملف مسموح (ميجا)
MAX_FILESIZE_MB = 200

# أقصى مدة لطلب واحد (ثانية)
SOCKET_TIMEOUT = 25

# عدد التحميلات اللي تشتغل في نفس الوقت على السيرفر
MAX_CONCURRENT_DOWNLOADS = 2


def ydl_options(base: dict | None = None) -> dict:
    """خيارات yt-dlp الآمنة — استخدمها في كل استدعاء."""
    opts = dict(base or {})
    opts.setdefault("socket_timeout", SOCKET_TIMEOUT)
    opts.setdefault("retries", 2)
    opts.setdefault("max_filesize", MAX_FILESIZE_MB * 1024 * 1024)
    opts.setdefault("noplaylist", True)
    opts.setdefault("nocheckcertificate", False)
    opts.setdefault("quiet", True)
    opts.setdefault("no_warnings", True)
    opts.setdefault("cachedir", False)
    return opts


def assert_public_host(raw: str, *, max_length: int = MAX_URL_LENGTH) -> str:
    """فحص لينك نهائي (بعد الـredirect أو بعد استخراج رابط الميديا) بدون قائمة سماح:
    لازم يكون http/https، من غير يوزر/باسورد، وكل عناوين الـIP بتاعته عامة."""
    if not isinstance(raw, str):
        raise BadURL(GENERIC_MESSAGES["bad"])
    raw = raw.strip()
    if not raw or len(raw) > max_length:
        raise BadURL(GENERIC_MESSAGES["bad"])
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise BadURL(GENERIC_MESSAGES["bad"])
    if parts.username or parts.password:
        raise BadURL(GENERIC_MESSAGES["bad"])
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BadURL(GENERIC_MESSAGES["bad"])
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise BadURL(GENERIC_MESSAGES["internal"])
        return raw
    except ValueError:
        pass
    port = parts.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        raise BadURL(GENERIC_MESSAGES["unresolved"])
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise BadURL(GENERIC_MESSAGES["internal"])
    return raw
