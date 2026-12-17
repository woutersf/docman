"""Text extraction, OCR and thumbnails. Shells out to poppler, tesseract and LibreOffice."""
import glob
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageOps

try:  # iPhone photos: lets Pillow open .heic and .heif
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

PDF = {"pdf", "ai"}  # Illustrator files saved with PDF compatibility are PDFs inside
IMAGE = {"jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "webp", "heic", "heif", "psd"}
# formats a browser cannot show, so the viewer gets a JPEG made from them
BROWSER_UNSAFE = {"heic", "heif", "tif", "tiff", "psd"}
VIDEO = {"mp4", "m4v", "mov", "webm", "ogv"}  # what browsers play natively
OFFICE = {"doc", "docx", "odt", "rtf", "xls", "xlsx", "ods", "ppt", "pptx", "odp"}
TEXT = {"txt", "md", "csv", "log", "json", "xml", "html", "htm"}
THUMB_PX = 480
MAX_TEXT_CHARS = 400_000

Image.MAX_IMAGE_PIXELS = 300_000_000


def kind_of(ext: str) -> str:
    ext = ext.lower()
    if ext in PDF:
        return "pdf"
    if ext in IMAGE:
        return "image"
    if ext in VIDEO:
        return "video"
    if ext in OFFICE:
        return "office"
    if ext in TEXT:
        return "text"
    return "other"


@dataclass
class Result:
    text: str = ""
    thumb: Optional[str] = None  # path to a jpg
    preview_pdf: Optional[str] = None  # path to a pdf (office files only)


def _run(cmd, timeout=300) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)


def pdf_text(path: str) -> str:
    r = _run(["pdftotext", "-layout", "-enc", "UTF-8", path, "-"], timeout=120)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def pdf_pages(path: str) -> int:
    r = _run(["pdfinfo", path], timeout=30)
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("Pages:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                pass
    return 0


def is_camera_photo(path: str) -> bool:
    """Camera EXIF (make or model) means a photo, not a scanned document. OCR on photos is slow and noisy."""
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            return bool(exif.get(271) or exif.get(272))
    except Exception:
        return False


def to_jpeg(path: str, out_jpg: str, max_px: int = 2400) -> bool:
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((max_px, max_px))
            im.convert("RGB").save(out_jpg, "JPEG", quality=88)
        return True
    except Exception:
        return False


def ocr_image(path: str, langs: str) -> str:
    # Tesseract reads only some formats (not HEIC), so hand it a PNG made by Pillow
    if path.lower().rsplit(".", 1)[-1] in ("heic", "heif", "psd"):
        png = path + ".ocr.png"
        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((3200, 3200))  # big design files: text stays readable, OCR stays fast
                im.save(png, "PNG")
            path = png
        except Exception:
            return ""
    r = _run(["tesseract", path, "-", "-l", langs, "--psm", "3"], timeout=300)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def ocr_pdf(path: str, langs: str, max_pages: int, workdir: str) -> str:
    prefix = os.path.join(workdir, "ocr")
    _run(["pdftoppm", "-r", "200", "-l", str(max_pages), "-png", path, prefix], timeout=600)
    out = []
    for img in sorted(glob.glob(prefix + "*.png")):
        out.append(ocr_image(img, langs))
        os.unlink(img)
    return "\n\n".join(out)


def thumb_pdf(path: str, out_jpg: str) -> bool:
    base = out_jpg[:-4]
    r = _run(
        ["pdftoppm", "-f", "1", "-l", "1", "-jpeg", "-scale-to", str(THUMB_PX),
         "-singlefile", path, base],
        timeout=60,
    )
    return r.returncode == 0 and os.path.exists(out_jpg)


def thumb_image(path: str, out_jpg: str) -> bool:
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((THUMB_PX, THUMB_PX))
            im.convert("RGB").save(out_jpg, "JPEG", quality=80)
        return True
    except Exception:
        return False


def thumb_video(path: str, out_jpg: str) -> bool:
    """A frame from the first seconds. Needs ffmpeg, without it videos just get a generic icon."""
    for at in ("2", "0"):
        r = _run(["ffmpeg", "-y", "-loglevel", "error", "-ss", at, "-i", path, "-frames:v", "1",
                  "-vf", "scale=%d:-2" % THUMB_PX, "-q:v", "4", out_jpg], timeout=120)
        if r.returncode == 0 and os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
            return True
    return False


def office_to_pdf(path: str, outdir: str) -> Optional[str]:
    profile = os.path.join(outdir, "lo-profile")
    r = _run(
        ["soffice", "--headless", "--norestore", "-env:UserInstallation=file://" + profile,
         "--convert-to", "pdf", "--outdir", outdir, path],
        timeout=300,
    )
    pdf = os.path.join(outdir, os.path.splitext(os.path.basename(path))[0] + ".pdf")
    shutil.rmtree(profile, ignore_errors=True)
    return pdf if r.returncode == 0 and os.path.exists(pdf) else None


def _text_from_pdf(path: str, cfg: dict, workdir: str) -> str:
    text = pdf_text(path)
    pages = max(pdf_pages(path), 1)
    if len(text.strip()) < 30 * min(pages, int(cfg["ocr_max_pages"])):
        ocr = ocr_pdf(path, cfg["ocr_langs"], int(cfg["ocr_max_pages"]), workdir)
        if len(ocr.strip()) > len(text.strip()):
            text = ocr
    return text


def extract(path: str, ext: str, cfg: dict, workdir: str) -> Result:
    kind = kind_of(ext)
    res = Result()
    thumb = os.path.join(workdir, "thumb.jpg")
    if kind == "pdf":
        res.text = _text_from_pdf(path, cfg, workdir)
        res.thumb = thumb if thumb_pdf(path, thumb) else None
    elif kind == "image":
        res.text = "" if is_camera_photo(path) else ocr_image(path, cfg["ocr_langs"])
        res.thumb = thumb if thumb_image(path, thumb) else None
    elif kind == "video":
        try:
            res.thumb = thumb if thumb_video(path, thumb) else None
        except FileNotFoundError:  # ffmpeg is not installed
            res.thumb = None
    elif kind == "office":
        pdf = office_to_pdf(path, workdir)
        if pdf:
            res.preview_pdf = pdf
            res.text = _text_from_pdf(pdf, cfg, workdir)
            res.thumb = thumb if thumb_pdf(pdf, thumb) else None
    elif kind == "text":
        with open(path, "rb") as f:
            res.text = f.read(MAX_TEXT_CHARS).decode("utf-8", "replace")
    res.text = " ".join(res.text.split())[:MAX_TEXT_CHARS]
    return res
