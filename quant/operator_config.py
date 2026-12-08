"""Shared operator settings for Finder, shell, workers and the login manager."""

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    home: Path
    contact: str

    @property
    def database(self):
        return self.home / "research.sqlite"


def default_home():
    return Path.home() / "Library/Application Support/PersonalQuant"


def config_path():
    return (
        Path(os.environ.get("PQ_CONFIG", default_home() / "operator.json"))
        .expanduser()
        .resolve()
    )


def settings():
    path = config_path()
    saved = json.loads(path.read_text()) if path.exists() else {}
    home = (
        Path(os.environ.get("PQ_HOME") or saved.get("home") or default_home())
        .expanduser()
        .resolve()
    )
    contact = os.environ.get("PQ_SEC_CONTACT", saved.get("sec_contact", ""))
    if contact and (
        not contact.isascii()
        or len(contact) > 200
        or not re.fullmatch(r"[ -~]+", contact)
    ):
        raise ValueError("SEC contact must be a single printable User-Agent identifier")
    return Settings(home, contact)


def persist(config):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump({"home": str(config.home), "sec_contact": config.contact}, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    print(settings().home)
