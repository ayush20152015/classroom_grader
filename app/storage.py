"""Where uploaded and downloaded files live.

Files are addressed by a key such as "submissions/<cw>/<sub>/pages/01_p1.jpg".
- local:    keys are paths under STORAGE_DIR (development, tests, one machine).
- supabase: keys are objects in a private Supabase Storage bucket, so any
            server or worker can read what another one wrote (stateless app).
"""

import logging
import mimetypes
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import httpx

from app.config import get_settings


class FileMissing(FileNotFoundError):
    pass


def safe_key(key: str) -> str:
    """A storage key Supabase accepts: each part of the path reduced to letters, digits,
    '.', '-' and '_'. Students' file names often hold characters it rejects (':' or the
    narrow no-break space phone scanners put before "PM")."""
    parts = []
    for part in key.split("/"):
        part = unicodedata.normalize("NFKD", part).encode("ascii", "ignore").decode()
        part = re.sub(r"_+(?=\.)", "", re.sub(r"[^A-Za-z0-9._-]+", "_", part)).strip("_") or "file"
        parts.append(part)
    return "/".join(parts)


class LocalStore:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, key: str) -> Path:
        p = Path(key)
        # Older rows stored full paths; accept those as they are.
        return p if p.is_absolute() or p.exists() else self.root / key

    def put(self, key: str, data: bytes, content_type: str | None = None) -> str:
        key = safe_key(key)
        p = self.root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return key

    def get(self, key: str) -> bytes:
        p = self._path(key)
        if not p.exists():
            raise FileMissing(key)
        return p.read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def size(self, key: str) -> int | None:
        p = self._path(key)
        return p.stat().st_size if p.exists() else None

    def delete(self, keys: list[str]) -> None:
        for k in keys:
            p = self._path(k)
            if p.exists():
                p.unlink()


class SupabaseStore:
    def __init__(self, url: str, service_key: str, bucket: str, transport: httpx.BaseTransport | None = None):
        # Accept the URL however Supabase shows it (".../rest/v1/" included).
        root = url.strip().rstrip("/")
        for suffix in ("/rest/v1", "/storage/v1"):
            root = root.removesuffix(suffix)
        self.base = root + "/storage/v1"
        self.bucket = bucket
        self.http = httpx.Client(
            headers={"Authorization": f"Bearer {service_key}", "apikey": service_key},
            timeout=httpx.Timeout(120, connect=15),
            transport=transport,
        )
        self._ensure_bucket()

    def _ensure_bucket(self):
        r = self.http.post(f"{self.base}/bucket", json={"id": self.bucket, "name": self.bucket, "public": False})
        if r.status_code not in (200, 201, 400, 409):  # 400/409 = already exists
            r.raise_for_status()

    def _url(self, key: str) -> str:
        return f"{self.base}/object/{self.bucket}/{key.lstrip('/')}"

    def put(self, key: str, data: bytes, content_type: str | None = None) -> str:
        key = safe_key(key)
        ctype = content_type or mimetypes.guess_type(key)[0] or "application/octet-stream"
        for attempt in range(3):
            try:
                r = self.http.post(self._url(key), content=data, headers={"Content-Type": ctype, "x-upsert": "true"})
                r.raise_for_status()
                return key
            except httpx.TransportError:
                if attempt == 2:
                    raise
        return key

    def get(self, key: str) -> bytes:
        r = self.http.get(self._url(key))
        if r.status_code in (400, 404):
            raise FileMissing(key)
        r.raise_for_status()
        return r.content

    def exists(self, key: str) -> bool:
        r = self.http.head(self._url(key))
        return r.status_code == 200

    def size(self, key: str) -> int | None:
        """Bytes stored under key; None if it isn't there or the size isn't reported."""
        r = self.http.head(self._url(key))
        if r.status_code != 200:
            return None
        n = r.headers.get("content-length")
        if n is not None and n.isdigit() and int(n) > 0:
            return int(n)
        info = self.http.get(f"{self.base}/object/info/{self.bucket}/{key.lstrip('/')}")
        if info.status_code == 200:
            meta = info.json()
            n = meta.get("size") or (meta.get("metadata") or {}).get("size")
            return int(n) if n is not None else None
        return None

    def delete(self, keys: list[str]) -> None:
        """Remove objects (missing ones are ignored), up to 1000 per request."""
        keys = [k.lstrip("/") for k in keys]
        for i in range(0, len(keys), 1000):
            r = self.http.request("DELETE", f"{self.base}/object/{self.bucket}", json={"prefixes": keys[i:i + 1000]})
            if r.status_code not in (200, 204, 404):
                r.raise_for_status()


@lru_cache
def store() -> LocalStore | SupabaseStore:
    s = get_settings()
    if s.storage_backend == "supabase":
        if s.supabase_url and s.supabase_service_key:
            return SupabaseStore(s.supabase_url, s.supabase_service_key, s.supabase_bucket)
        logging.getLogger("storage").warning(
            "STORAGE_BACKEND=supabase but SUPABASE_URL/SUPABASE_SERVICE_KEY are empty: using local disk"
        )
    return LocalStore(s.storage_dir)
