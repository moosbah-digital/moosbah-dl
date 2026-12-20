"""Rate limit بسيط في الذاكرة (مناسب لنسخة واحدة على Render)."""
import time
from collections import defaultdict, deque

from fastapi import Request, HTTPException

WINDOW_SECONDS = 60
LIMITS = {
    "/api/info": 10,      # 10 طلبات في الدقيقة لكل IP
    "/api/download": 3,   # 3 تحميلات في الدقيقة لكل IP
}
_hits: dict[tuple[str, str], deque] = defaultdict(deque)


def client_ip(request: Request) -> str:
    # Render خلف Cloudflare
    for header in ("cf-connecting-ip", "x-real-ip"):
        value = request.headers.get(header)
        if value:
            return value.strip()
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(request: Request, path: str) -> None:
    limit = LIMITS.get(path)
    if not limit:
        return
    key = (client_ip(request), path)
    now = time.monotonic()
    bucket = _hits[key]
    while bucket and now - bucket[0] > WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="كترت الطلبات — استنى شوية وجرب تاني")
    bucket.append(now)
