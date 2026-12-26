"""Profile photos: check an uploaded JPEG, strip its metadata, store it in R2."""
import logging
import uuid

from app.services import r2_storage

logger = logging.getLogger(__name__)

MIN_SIDE = 64
MAX_SIDE = 4096
# Start-of-frame markers (baseline, progressive, ...); not DHT/JPG/DAC.
_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


class InvalidPhoto(ValueError):
    pass


def clean_jpeg(data: bytes) -> bytes:
    """The same image without EXIF (e.g. location), XMP, ICC or comments.

    Raises InvalidPhoto unless it is a well-formed JPEG between MIN_SIDE and
    MAX_SIDE pixels on each side.
    """
    if not data.startswith(b"\xff\xd8\xff"):
        raise InvalidPhoto("Send the photo as a JPEG.")
    out = bytearray(b"\xff\xd8")
    size: tuple[int, int] | None = None
    i = 2
    while i < len(data):
        if data[i] != 0xFF:
            raise InvalidPhoto("The photo file is damaged.")
        while i < len(data) and data[i] == 0xFF:
            i += 1
        if i >= len(data):
            break
        marker = data[i]
        i += 1
        if marker == 0xDA:  # start of scan: image data runs to the end
            if size is None:
                raise InvalidPhoto("The photo file is damaged.")
            height, width = size
            if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
                raise InvalidPhoto(f"Use a photo between {MIN_SIDE} and {MAX_SIDE} pixels on each side.")
            out += b"\xff\xda" + data[i:]
            return bytes(out)
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            out += bytes([0xFF, marker])
            continue
        if marker == 0xD9:
            break
        if i + 2 > len(data):
            raise InvalidPhoto("The photo file is damaged.")
        length = int.from_bytes(data[i:i + 2], "big")
        if length < 2 or i + length > len(data):
            raise InvalidPhoto("The photo file is damaged.")
        segment = data[i:i + length]
        i += length
        if marker in _SOF and length >= 7:
            size = (int.from_bytes(segment[3:5], "big"), int.from_bytes(segment[5:7], "big"))
        if 0xE1 <= marker <= 0xEF or marker == 0xFE:
            continue  # APP1-APP15 and comments: metadata only
        out += bytes([0xFF, marker]) + segment
    raise InvalidPhoto("The photo file is damaged.")


def store(user_id: uuid.UUID, data: bytes) -> str:
    """Uploads a cleaned photo under a new key and returns its public URL.

    Raises R2Unavailable when the photo can't be read back from its public
    URL (bucket not public, or R2_PUBLIC_BASE_URL wrong): a URL phones can't
    load must never be saved on the profile.
    """
    key = f"avatars/{user_id}/{uuid.uuid4().hex}.jpg"
    url = r2_storage.put(key, clean_jpeg(data), "image/jpeg")
    status = r2_storage.public_status(url)
    if status != 200:
        logger.warning(
            "Profile photo uploaded to R2 but its public URL answered %s; check that the bucket has "
            "public access and that R2_PUBLIC_BASE_URL is its public address (%s)",
            status, r2_storage.public_host(),
        )
        try:
            r2_storage.delete(key)
        except r2_storage.R2Unavailable:
            logger.warning("Unreadable profile photo not deleted from R2", exc_info=True)
        raise r2_storage.R2Unavailable(f"public URL answered {status}")
    return url


def remove_old(user_id: uuid.UUID, url: str | None) -> None:
    """Deletes a previous photo of this user from R2; anything else is left alone."""
    key = r2_storage.key_of(url)
    if not key or not key.startswith(f"avatars/{user_id}/"):
        return
    try:
        r2_storage.delete(key)
    except r2_storage.R2Unavailable:
        logger.warning("Old profile photo not deleted from R2", exc_info=True)
