"""Regenerate the Chrome profile fixture with a real LevelDB (1.23, snappy).

    uv run --no-project --with plyvel-ci python tests/fixtures/chrome_profile/generate.py

Keys and values use Chrome's Local Storage encoding: `_<origin>\\0` + a prefixed string
key, and a prefixed value (0x01 Latin-1, 0x00 UTF-16LE). Tokens are fake.
"""

import json
import shutil
import tempfile
from pathlib import Path

import plyvel

HERE = Path(__file__).resolve().parent
ORIGIN = "https://craft.runnerpoker.com"
OTHER_ORIGIN = "https://other.example"
KEPT = ("CURRENT", "MANIFEST-", ".ldb", ".log")


def key(origin, name):
    return b"_" + origin.encode() + b"\x00\x01" + name.encode("latin-1")


def latin1(text):
    return b"\x01" + text.encode("latin-1")


def utf16(text):
    return b"\x00" + text.encode("utf-16-le")


def auth_storage(user_seq):
    # Padding makes the block compressible so LevelDB stores it with snappy.
    user = {"userSeq": user_seq, "nickname": "러너", "bio": "x" * 400}
    return utf16(json.dumps({"state": {"user": user}, "version": 0}, ensure_ascii=False))


def open_db(path):
    return plyvel.DB(str(path), create_if_missing=True, compression="snappy")


def signed_in(path):
    db = open_db(path)
    db.put(b"META:" + ORIGIN.encode(), b"\x08\x01")
    db.put(key(ORIGIN, "accessToken"), latin1("fixture-token-old"))
    db.put(key(ORIGIN, "auth-storage"), auth_storage(41))
    db.put(key(OTHER_ORIGIN, "accessToken"), latin1("other-origin-token"))
    db.put(key(ORIGIN, "sessionHint"), latin1("stale"))
    db.put(key(ORIGIN, "removedKey"), latin1("only-in-dropped-table"))
    db.compact_range()
    stale = next(path.glob("*.ldb"))
    stale_copy = stale.read_bytes()

    db.put(key(ORIGIN, "accessToken"), latin1("fixture-token-new"))
    db.put(key(ORIGIN, "auth-storage"), auth_storage(42))
    # Compaction to the bottom level drops this tombstone along with the old value.
    db.delete(key(ORIGIN, "removedKey"))
    db.compact_range()

    db.put(key(ORIGIN, "accessToken"), latin1("fixture-token-newest"))
    # Larger than a 32 KiB log block, so the record is split into FIRST/LAST fragments.
    db.put(key(ORIGIN, "largeValue"), latin1("y" * 40000))
    db.delete(key(ORIGIN, "sessionHint"))
    db.close()
    # A table LevelDB already dropped; a reader that ignores MANIFEST would revive it.
    (path / stale.name).write_bytes(stale_copy)


def logged_out(path):
    db = open_db(path)
    db.put(key(ORIGIN, "accessToken"), latin1("fixture-token-expired"))
    db.put(key(ORIGIN, "auth-storage"), auth_storage(42))
    db.compact_range()
    db.delete(key(ORIGIN, "accessToken"))
    db.close()


def write_profile(build, name):
    work = Path(tempfile.mkdtemp())
    try:
        source = work / "leveldb"
        build(source)
        target = HERE / "User Data" / name / "Local Storage" / "leveldb"
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        for file in sorted(source.iterdir()):
            if file.name.startswith(KEPT) or file.name.endswith(KEPT):
                shutil.copy2(file, target / file.name)
    finally:
        shutil.rmtree(work)


def main():
    write_profile(signed_in, "Profile 1")
    write_profile(logged_out, "Default")
    local_state = {
        "profile": {
            "last_used": "Default",
            "info_cache": {
                "Default": {"active_time": 1764400000.0},
                "Profile 1": {"active_time": 1764300000.0},
            },
        }
    }
    (HERE / "User Data" / "Local State").write_text(json.dumps(local_state, indent=1) + "\n")


if __name__ == "__main__":
    main()
