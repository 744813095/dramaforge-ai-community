from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

from ...ai.providers.video_provider import normalize_agnes_output_url


async def download_video(url: str, target: Path) -> Path:
    """Save the supplied video, with a fallback object key for old Agnes jobs."""
    candidates = [url]
    alternate = normalize_agnes_output_url(url)
    if alternate and alternate != url:
        candidates.append(alternate)

    target.parent.mkdir(parents=True, exist_ok=True)
    failures = []
    async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
        for candidate in candidates:
            staging = None
            try:
                async with client.stream("GET", candidate) as response:
                    response.raise_for_status()
                    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                        staging = Path(stream.name)
                        async for chunk in response.aiter_bytes():
                            stream.write(chunk)
                        if stream.tell() == 0:
                            raise ValueError("成片为空")
                staging.replace(target)
                return target
            except httpx.HTTPStatusError as exc:
                failures.append(f"{exc.request.url.host} HTTP {exc.response.status_code}")
            except (httpx.RequestError, ValueError) as exc:
                failures.append(f"{httpx.URL(candidate).host} {type(exc).__name__}")
            finally:
                if staging is not None:
                    staging.unlink(missing_ok=True)
    raise RuntimeError("下载成片失败：" + "，".join(failures))
