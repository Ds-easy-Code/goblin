"""Thumbnail workers. These run in separate processes (see archive.Ingest), so a
crashing or hanging decoder can never take the app down with it."""

import io
import warnings
import zipfile

import av
from PIL import Image, ImageOps

SIZE = 192
# Pillow opens files by CONTENT, not extension -- never let it pick e.g. EPS (Ghostscript).
IMAGE_FORMATS = ["PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF"]
warnings.simplefilter("error", Image.DecompressionBombWarning)  # decompression bombs become errors


def looks_like_video(head: bytes) -> bool:
    """Magic-byte allowlist (MP4/MOV, AVI, MKV/WebM). Text playlists (HLS/M3U) that
    FFmpeg would follow to other files are refused."""
    return (len(head) >= 12 and (head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip")
                                 or (head[:4] == b"RIFF" and head[8:11] == b"AVI")
                                 or head[:4] == b"\x1a\x45\xdf\xa3"))


def _jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    ImageOps.fit(img.convert("RGB"), (SIZE, SIZE)).save(buf, "JPEG", quality=80)  # crop-to-fill, uniform grid
    return buf.getvalue()


def _image(f) -> bytes:
    img = Image.open(f, formats=IMAGE_FORMATS)
    img.draft("RGB", (SIZE * 2, SIZE * 2))  # JPEG: decode at reduced size, much faster
    return _jpeg(ImageOps.exif_transpose(img))  # phone photos upright


def _video(f) -> bytes:
    if not looks_like_video(f.read(16)):
        raise ValueError("not a recognised video container")
    f.seek(0)
    with av.open(f) as container:
        return _jpeg(next(container.decode(video=0)).to_image())  # first frame, no temp file


def make_thumbs(source: str, jobs: list[tuple[int | None, str]]) -> list[tuple[bytes | None, str | None]]:
    """For each (zip_entry_index | None, "image"|"video") return (jpeg, error).
    `source` is a ZIP (entries by index) or a plain file (index None)."""
    zf = zipfile.ZipFile(source) if any(i is not None for i, _ in jobs) else None
    infos = zf.infolist() if zf else None  # cache once; entry indices refer to this list
    out = []
    try:
        for entry, kind in jobs:
            try:
                with (zf.open(infos[entry]) if zf else open(source, "rb")) as f:
                    out.append(((_image if kind == "image" else _video)(f), None))
            except Exception as e:  # one bad file never spoils the batch
                out.append((None, f"{type(e).__name__}: {e}"))
    finally:
        if zf:
            zf.close()
    return out
