"""Download the selected model once; recognition itself never needs the network."""

from __future__ import annotations

import argparse
import hashlib
import json
import stat
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

MODEL_NAME = "vosk-model-small-ru-0.22"
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = ROOT / "models" / MODEL_NAME
REQUIRED = ("am/final.mdl", "conf/model.conf", "graph/HCLr.fst", "graph/Gr.fst")


def is_model(path: Path) -> bool:
    return all((path / name).is_file() for name in REQUIRED)


def checked_members(archive: zipfile.ZipFile):
    """Only unpack regular files inside the expected model directory."""
    members = archive.infolist()
    if sum(info.file_size for info in members) > 500 * 1024 * 1024:
        raise ValueError("Архив модели превышает допустимый размер.")
    for info in members:
        path = PurePosixPath(info.filename)
        if (path.is_absolute() or ".." in path.parts or "\\" in info.filename
                or not path.parts or path.parts[0] != MODEL_NAME
                or stat.S_ISLNK(info.external_attr >> 16)):
            raise ValueError("Некорректный путь в архиве модели.")
    return members


def download_model(parent: Path = DEFAULT_MODEL.parent, progress=None) -> Path:
    parent = parent.resolve()
    destination = parent / MODEL_NAME
    if is_model(destination):
        return destination
    if destination.exists():
        raise ValueError(f"В папке {destination} неполная модель. Выберите другую папку.")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".download-", dir=parent) as temporary:
        temporary = Path(temporary)
        archive_path = temporary / "model.zip"
        request = urllib.request.Request(MODEL_URL, headers={"User-Agent": "Stroop/0.1"})
        digest = hashlib.sha256()
        with urllib.request.urlopen(request, timeout=30) as response, archive_path.open("wb") as output:
            total = int(response.headers.get("Content-Length", 0))
            received = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                received += len(chunk)
                if received > 150 * 1024 * 1024:
                    raise ValueError("Загружаемый архив слишком большой.")
                digest.update(chunk)
                output.write(chunk)
                if progress:
                    progress(received, total)
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(temporary, members=checked_members(archive))
        unpacked = temporary / MODEL_NAME
        if not is_model(unpacked):
            raise ValueError("В архиве отсутствуют обязательные файлы модели.")
        (unpacked / "download-source.json").write_text(json.dumps({
            "url": MODEL_URL, "archive_sha256": digest.hexdigest(),
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        # A concurrent download must not nest a second model into this directory.
        if destination.exists():
            if is_model(destination):
                return destination
            raise ValueError(f"Папка назначения уже существует: {destination}")
        unpacked.rename(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Скачать компактную русскую модель Vosk.")
    parser.add_argument("--directory", type=Path, default=DEFAULT_MODEL.parent)
    args = parser.parse_args()
    print(download_model(args.directory))
