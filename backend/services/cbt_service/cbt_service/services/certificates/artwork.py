"""Certificate and badge artwork: checks the file and reads its pixel size (PNG / JPEG)."""
import struct
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import HTTPException

from cbt_service.core.storage.file_storage import FileStorage
from cbt_service.services.media.image_service import org_media_prefix, sniff_image_type

ART_TYPES: dict[str, str] = {"image/png": "png", "image/jpeg": "jpg"}


def image_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) of a PNG or JPEG, or None if it can't be read."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24 and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if data.startswith(b"\xff\xd8"):
        i: int = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker: int = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length: int = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return int(w), int(h)
            i += 2 + length
    return None


def store_artwork(data: bytes, org_id: UUID, folder: str, storage: FileStorage, min_side: int) -> tuple[str, int, int]:
    """Save it under the organisation's media; (public URL, width, height)."""
    content_type: str | None = sniff_image_type(data)
    if content_type not in ART_TYPES:
        raise HTTPException(status_code=415, detail="Upload a PNG or JPG image.")
    size = image_size(data)
    if size is None:
        raise HTTPException(status_code=415, detail="Couldn't read that image. Save it again as PNG or JPG.")
    width, height = size
    if min(width, height) < min_side:
        raise HTTPException(status_code=422, detail=f"The image is too small. Use at least {min_side} pixels on each side.")
    if max(width, height) > 20000:
        raise HTTPException(status_code=422, detail="The image is too large. Use at most 20,000 pixels on a side.")
    now = datetime.now(timezone.utc)
    key: str = f"{org_media_prefix(org_id)}{folder}/{now:%Y/%m}/{uuid4().hex}.{ART_TYPES[content_type]}"
    try:
        url: str = storage.save(key, data, content_type)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Couldn't store the image. Please try again.") from exc
    return url, width, height


def is_org_art(url: str, org_id: UUID, folder: str) -> bool:
    """Only artwork stored by Juwazi for this organisation can be used (no outside images)."""
    return f"/{org_media_prefix(org_id)}{folder}/" in url or url.startswith(f"{org_media_prefix(org_id)}{folder}/")
