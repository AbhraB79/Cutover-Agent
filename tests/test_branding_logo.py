"""v0.23 client logo: PNG/JPG by content only, size + dimension caps, re-encoded without metadata."""

import io

import pytest
from PIL import Image, PngImagePlugin
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.file_store import LocalFileStore
from cutover.config import Settings
from cutover.db import Event, init_db, make_engine
from cutover.engine import branding
from cutover.engine import client_settings as cs
from cutover.engine.admin_access import AdminAccessError, AdminActor, admin_token

PW = "admin-pw"
ADMIN = AdminActor(token=admin_token(PW))


def png(size=(40, 20), mode="RGB", info: dict | None = None) -> bytes:
    im = Image.new(mode, size, (10, 120, 200) if mode == "RGB" else (10, 120, 200, 128))
    meta = PngImagePlugin.PngInfo()
    for k, v in (info or {}).items():
        meta.add_text(k, v)
    buf = io.BytesIO()
    im.save(buf, format="PNG", pnginfo=meta)
    return buf.getvalue()


def jpeg_with_exif(size=(30, 60)) -> bytes:
    im = Image.new("RGB", size, (200, 10, 10))
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"  # Make
    exif[0x0112] = 6  # orientation: rotate 90
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def test_png_is_re_encoded_without_text_chunks():
    out = branding.process_logo(png(info={"Comment": "hidden-instructions", "Author": "x"}))
    assert out.startswith(b"\x89PNG") and b"hidden-instructions" not in out
    with Image.open(io.BytesIO(out)) as im:
        assert im.format == "PNG" and im.size == (40, 20) and "Comment" not in im.info


def test_jpeg_becomes_png_without_exif_and_orientation_applied():
    out = branding.process_logo(jpeg_with_exif())
    assert b"SecretCameraMaker" not in out
    with Image.open(io.BytesIO(out)) as im:
        assert im.format == "PNG" and im.size == (60, 30) and not im.getexif()


def test_transparency_is_kept_and_size_capped():
    out = branding.process_logo(png(size=(2000, 1000), mode="RGBA"))
    with Image.open(io.BytesIO(out)) as im:
        assert im.mode == "RGBA" and max(im.size) == branding.LOGO_MAX_OUTPUT_PX


@pytest.mark.parametrize("data", [
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    b"GIF89a" + b"\x00" * 20,
    b"\x89PNG\r\n\x1a\n" + b"garbage" * 10,   # PNG signature, broken content
    b"\xff\xd8\xff" + b"garbage" * 10,        # JPEG signature, broken content
    b"",
])
def test_non_png_jpg_content_is_refused_whatever_the_name(data):
    with pytest.raises(branding.LogoError):
        branding.process_logo(data)


def test_png_signature_but_other_format_is_refused():
    gif = io.BytesIO()
    Image.new("RGB", (5, 5)).save(gif, format="GIF")
    with pytest.raises(branding.LogoError):
        branding.process_logo(b"\x89PNG\r\n\x1a\n" + gif.getvalue())


def test_size_and_dimension_limits():
    with pytest.raises(branding.LogoError, match="KB"):
        branding.process_logo(b"\x89PNG\r\n\x1a\n" + b"\x00" * branding.LOGO_MAX_BYTES)
    with pytest.raises(branding.LogoError, match="pixels"):
        branding.process_logo(png(size=(branding.LOGO_MAX_INPUT_PX + 1, 1)))
    assert branding.process_logo(png(size=(branding.LOGO_MAX_INPUT_PX, 1)))


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'b.db'}")
    init_db(engine)
    yield engine, Settings(admin_password=SecretStr(PW)), LocalFileStore(tmp_path / "files")
    engine.dispose()


def test_set_replace_and_remove_logo(env, tmp_path):
    engine, settings, store = env
    k1 = branding.set_logo(engine, ADMIN, settings, store, png())
    assert cs.LOGO_KEY_RE.match(k1) and store.get(k1)
    k2 = branding.set_logo(engine, ADMIN, settings, store, png(size=(41, 20)))
    assert k2 != k1 and store.get(k1) is None and store.get(k2)  # the old file is removed
    with Session(engine) as s:
        name, logo = branding.current(s, settings, store)
    assert name is None and logo == store.get(k2)
    assert branding.remove_logo(engine, ADMIN, settings, store) is True
    assert store.get(k2) is None
    with Session(engine) as s:
        assert branding.current(s, settings, store) == (None, None)
        evs = s.scalars(select(Event).where(Event.event_type == "client_setting_changed")).all()
    assert len(evs) == 3 and {e.actor for e in evs} == {"ui:Admin"}


def test_a_refused_logo_changes_nothing(env):
    engine, settings, store = env
    with pytest.raises(branding.LogoError):
        branding.set_logo(engine, ADMIN, settings, store, b"<svg/>")
    with Session(engine) as s:
        assert branding.current(s, settings, store) == (None, None)


def test_name_set_and_remove(env):
    engine, settings, store = env
    assert branding.set_name(engine, ADMIN, settings, "  Acme  Ltd ") == "Acme Ltd"
    with Session(engine) as s:
        assert branding.current(s, settings, store)[0] == "Acme Ltd"
    assert branding.remove_name(engine, ADMIN, settings) is True
    assert branding.remove_name(engine, ADMIN, settings) is False


def test_branding_writes_are_admin_only(env):
    engine, settings, store = env
    for bad in (None, AdminActor(token="x")):
        with pytest.raises(AdminAccessError):
            branding.set_logo(engine, bad, settings, store, png())
        with pytest.raises(AdminAccessError):
            branding.set_name(engine, bad, settings, "X")
        with pytest.raises(AdminAccessError):
            branding.remove_logo(engine, bad, settings, store)
        with pytest.raises(AdminAccessError):
            branding.remove_name(engine, bad, settings)
    assert not list((store._root).glob("**/*.png")) if store._root.exists() else True
