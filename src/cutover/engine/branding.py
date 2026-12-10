"""Client branding (v0.23 Admin tab): optional client name and logo, shown on every page.

The uploaded logo is UNTRUSTED DATA. process_logo() (pure) accepts PNG or JPEG only, decided by the file
CONTENT (signature bytes AND Pillow's detected format must agree; the name/extension is ignored; SVG and
everything else is refused), at most LOGO_MAX_BYTES and LOGO_MAX_INPUT_PX per side (checked from the
header before decoding: no decompression bombs). It is then decoded and RE-ENCODED as a fresh PNG of at
most LOGO_MAX_OUTPUT_PX per side: EXIF, text chunks, ICC profiles and anything else in the file are
dropped. Only that re-encoded PNG is stored (FileStore, key = content hash); the DB holds the key.

Writes are Admin only (require_admin first) and audited through engine/client_settings.
"""

from __future__ import annotations

import hashlib
import io
import warnings

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.adapters.file_store import FileStore
from cutover.config import Settings
from cutover.engine import client_settings as cs
from cutover.engine.admin_access import AdminActor, require_admin

LOGO_MAX_BYTES = 1024 * 1024
LOGO_MAX_INPUT_PX = 4096
LOGO_MAX_OUTPUT_PX = 512
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SIG = b"\xff\xd8\xff"


class LogoError(ValueError):
    """Refused logo (message safe to show)."""


def _signature_format(data: bytes) -> str | None:
    if data.startswith(_PNG_SIG):
        return "PNG"
    if data.startswith(_JPEG_SIG):
        return "JPEG"
    return None


def process_logo(data: bytes) -> bytes:
    """Validate by content and re-encode as a metadata-free PNG (pure)."""
    from PIL import Image, ImageOps  # local: only needed for uploads

    if not isinstance(data, bytes) or not data:
        raise LogoError("no file")
    if len(data) > LOGO_MAX_BYTES:
        raise LogoError(f"the logo is larger than {LOGO_MAX_BYTES // 1024} KB")
    sig = _signature_format(data)
    if sig is None:
        raise LogoError("only PNG or JPG images are accepted (checked by content)")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as im:
                if im.format != sig:
                    raise LogoError("only PNG or JPG images are accepted (checked by content)")
                w, h = im.size
                if w < 1 or h < 1 or w > LOGO_MAX_INPUT_PX or h > LOGO_MAX_INPUT_PX:
                    raise LogoError(f"the logo must be at most {LOGO_MAX_INPUT_PX} x {LOGO_MAX_INPUT_PX} pixels")
                im.load()
                im = ImageOps.exif_transpose(im)  # honour the orientation, then drop all metadata
                has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
                clean = im.convert("RGBA" if has_alpha else "RGB")
    except LogoError:
        raise
    except Exception:  # noqa: BLE001 - truncated / malformed / bomb: refuse, never show parser text
        raise LogoError("the file is not a valid PNG or JPG image") from None
    clean.thumbnail((LOGO_MAX_OUTPUT_PX, LOGO_MAX_OUTPUT_PX))
    fresh = Image.new(clean.mode, clean.size)  # pixel data only: nothing else is carried over
    fresh.paste(clean)
    out = io.BytesIO()
    fresh.save(out, format="PNG", optimize=True)
    return out.getvalue()


def logo_key(png: bytes) -> str:
    return f"branding/logo-{hashlib.sha256(png).hexdigest()}.png"


def set_logo(engine: Engine, admin: AdminActor, settings: Settings, store: FileStore, data: bytes) -> str:
    """Validate, re-encode, store the file, then point the setting at it; the old file is removed after."""
    require_admin(admin, settings)
    png = process_logo(data)
    key = logo_key(png)
    store.put(key, png)
    with Session(engine) as s, s.begin():
        old = cs.get_value(s, settings, cs.BRANDING_LOGO)
        cs.set_value(s, admin, settings, cs.BRANDING_LOGO, key)
    if old and old != key:
        store.delete(old)
    return key


def remove_logo(engine: Engine, admin: AdminActor, settings: Settings, store: FileStore) -> bool:
    require_admin(admin, settings)
    with Session(engine) as s, s.begin():
        old = cs.clear_value(s, admin, settings, cs.BRANDING_LOGO)
    if old and cs.LOGO_KEY_RE.match(old):
        store.delete(old)
    return old is not None


def set_name(engine: Engine, admin: AdminActor, settings: Settings, name: str) -> str:
    require_admin(admin, settings)
    with Session(engine) as s, s.begin():
        return cs.set_value(s, admin, settings, cs.BRANDING_NAME, name)


def remove_name(engine: Engine, admin: AdminActor, settings: Settings) -> bool:
    require_admin(admin, settings)
    with Session(engine) as s, s.begin():
        return cs.clear_value(s, admin, settings, cs.BRANDING_NAME) is not None


def current(s: Session, settings: Settings, store: FileStore) -> tuple[str | None, bytes | None]:
    """(client name, logo PNG bytes) - either may be None (then nothing is drawn)."""
    name = cs.get_value(s, settings, cs.BRANDING_NAME)
    key = cs.get_value(s, settings, cs.BRANDING_LOGO)
    return name, (store.get(key) if key else None)
