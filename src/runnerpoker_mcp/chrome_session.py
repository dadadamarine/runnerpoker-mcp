"""Find the RunnerPoker session a signed-in Chrome profile keeps in Local Storage."""

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from . import leveldb
from .auth import LOGIN_URL, Credentials, RunnerPokerError

ORIGIN = "https://craft.runnerpoker.com"
LATIN1_PREFIX, UTF16_PREFIX = 1, 0


@dataclass(frozen=True)
class ChromeImport:
    profile: str
    credentials: Credentials


def import_from_chrome(user_data_dir: Path | None = None) -> ChromeImport:
    """Return the session of the most recently used profile that is signed in.

    A profile known to be signed out is skipped. A profile that cannot be read stops the
    search, because an older profile behind it may hold a session the user replaced."""
    root = user_data_dir or chrome_user_data_dir()
    for profile in profiles_by_recent_use(root):
        storage = root / profile / "Local Storage" / "leveldb"
        try:
            storage.stat()  # unlike is_dir(), a permission error is not mistaken for absence
        except FileNotFoundError:
            continue  # the profile never opened a site with Local Storage
        except OSError:
            raise RunnerPokerError(
                f"Could not read Chrome profile '{profile}'. Close Chrome and import again."
            ) from None
        try:
            credentials = read_session(leveldb.read_live_records(storage))
        except (leveldb.LevelDbError, OSError):
            raise RunnerPokerError(
                f"Could not read Chrome profile '{profile}'. Close Chrome and import again."
            ) from None
        if credentials is not None:
            return ChromeImport(profile, credentials)
    raise RunnerPokerError(
        f"No RunnerPoker session found in Chrome. Log in at {LOGIN_URL} in Chrome, "
        "then import again."
    )


def chrome_user_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "Google/Chrome/User Data"
    raise RunnerPokerError("Importing from Chrome is supported on macOS and Windows.")


def profiles_by_recent_use(root: Path) -> list[str]:
    try:
        profiles = json.loads((root / "Local State").read_text(encoding="utf-8"))["profile"]
        info = profiles["info_cache"]
    except (OSError, ValueError, KeyError, TypeError):
        raise RunnerPokerError(f"Chrome profile data not found at {root}.") from None
    last_used = profiles.get("last_used")

    def recency(name: str) -> tuple[bool, float]:
        active_time = info[name].get("active_time", 0) if isinstance(info[name], dict) else 0
        return name == last_used, active_time if isinstance(active_time, (int, float)) else 0

    return sorted(info, key=recency, reverse=True)


def read_session(records: dict[bytes, bytes]) -> Credentials | None:
    token = records.get(local_storage_key("accessToken"))
    auth_storage = records.get(local_storage_key("auth-storage"))
    if token is None or auth_storage is None:
        return None
    try:
        user_seq = json.loads(decode_value(auth_storage))["state"]["user"]["userSeq"]
    except (ValueError, KeyError, TypeError):
        raise RunnerPokerError(
            "RunnerPoker auth-storage in Chrome has an unexpected shape."
        ) from None
    return Credentials.parse({"accessToken": decode_value(token), "userSeq": user_seq})


def local_storage_key(name: str) -> bytes:
    return b"_" + ORIGIN.encode() + b"\x00" + bytes([LATIN1_PREFIX]) + name.encode("latin-1")


def decode_value(value: bytes) -> str:
    try:
        if value[:1] == bytes([LATIN1_PREFIX]):
            return value[1:].decode("latin-1")
        if value[:1] == bytes([UTF16_PREFIX]):
            return value[1:].decode("utf-16-le")
    except UnicodeDecodeError:
        pass
    raise RunnerPokerError("Chrome Local Storage value has an unknown encoding.")
