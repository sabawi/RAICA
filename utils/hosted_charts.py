"""
Charts RAICA keeps and serves itself, for callers that are not NewX (v1.0.0.364).

NewX receives its charts through its own upload endpoint and shows them from its own media folder. Another
caller (Agent-oo1 is the first) has no such endpoint, so RAICA stores the picture and the caller downloads it:

    marker in the answer   [[chart:/charts/media/<32 hex>.png|align=…|caption="…"]]
    download               GET <the RAICA address the caller used>/charts/media/<32 hex>.png

The path is relative, like NewX's `/static/images/media/…`. A full http:// address would also be picked up as a
source link by the research evidence scanner and could end up cited in the report.

Settings: `charts.hosted` in config/llm_config.yaml. No `hosted` block = no hosted callers.
"""
import io
import logging
import os
import re
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

URL_PREFIX = '/charts/media/'
_ROOT = Path(__file__).resolve().parent.parent
_NAME = re.compile(r'[0-9a-f]{32}\.(png|jpeg|gif|webp)')


def _settings() -> dict:
    from utils.config_loader import config_loader
    return ((config_loader.load_config().get('charts') or {}).get('hosted')) or {}


def clients() -> frozenset:
    """The caller names whose charts RAICA hosts."""
    return frozenset(_settings().get('clients') or ())


def _directory(settings: dict) -> Path:
    return _ROOT / settings['directory']


def save(data: bytes) -> str:
    """Store one picture and return the URL path that serves it. Raises when `data` is not a picture."""
    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        im.verify()
        ext = (im.format or '').lower()
    name = f'{uuid.uuid4().hex}.{ext}'
    if not _NAME.fullmatch(name):
        raise ValueError(f'unsupported picture format {ext!r}')
    settings = _settings()
    folder = _directory(settings)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f'.{name}.tmp'
    tmp.write_bytes(data)
    os.replace(tmp, folder / name)          # a reader never sees half a picture
    _prune(folder, float(settings['retention_hours']) * 3600, int(settings['max_files']))
    return URL_PREFIX + name


def path_for(name: str):
    """The stored file for a requested name, or None. Only names save() creates are ever looked up."""
    settings = _settings()
    if not settings or not _NAME.fullmatch(name or ''):
        return None
    path = _directory(settings) / name
    return path if path.is_file() else None


def _prune(folder: Path, max_age: float, max_files: int) -> None:
    """Remove pictures past the retention time, then the oldest beyond the count limit."""
    now, kept = time.time(), []
    for p in folder.iterdir():
        if not _NAME.fullmatch(p.name):
            continue
        try:
            mtime = p.stat().st_mtime
            if now - mtime > max_age:
                p.unlink()
            else:
                kept.append((mtime, p))
        except FileNotFoundError:           # another request pruned it first
            continue
    for _, p in sorted(kept, key=lambda t: t[0])[:max(0, len(kept) - max_files)]:
        p.unlink(missing_ok=True)
