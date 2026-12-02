"""Encode a local image or face crop for model reference inputs."""
import base64
import mimetypes
from typing import Optional

from ...config import STORAGE_DIR


def storage_image_reference(url: str, *, crop: str = "full", box: Optional[tuple] = None) -> Optional[str]:
    """Encode a local storage image for provider reference_images.

    Downscale to a compact JPEG data-URI so remote providers (e.g. Agnes) do not
    503 on megabyte-sized PNG payloads; clothing/face identity still transfers.
    """
    if not url:
        return None
    if url.startswith(("http://", "https://", "data:image/")):
        return url
    if not url.startswith("/storage/"):
        return url
    path = STORAGE_DIR / url[len("/storage/") :]
    if not path.exists():
        return None
    raw = path.read_bytes()
    try:
        from io import BytesIO

        from PIL import Image

        im = Image.open(BytesIO(raw)).convert("RGB")
        if box is not None:
            im = im.crop(box)
        elif crop == "upper":
            w, h = im.size
            im = im.crop((0, 0, w, int(h * 0.55)))
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
        # Side/back need enough fabric/shoe detail for wardrobe lock.
        if crop == "upper":
            im.thumbnail((384, 420), resample)
            quality = 72
        else:
            # Keep under Agnes wire limits while preserving shirt/shoe detail.
            im.thumbnail((448, 768), resample)
            quality = 78
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        raw = buf.getvalue()
        mime = "image/jpeg"
    except Exception:
        if box is not None:
            return None
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"
