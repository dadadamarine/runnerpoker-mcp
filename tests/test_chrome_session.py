import io
import json
import os
import shutil
import stat
from pathlib import Path

import httpx
import pytest

from runnerpoker_mcp import chrome_session, client, leveldb
from runnerpoker_mcp.auth import LOGIN_URL, Credentials, RunnerPokerError
from runnerpoker_mcp.auth import main as runnerpoker_auth
from runnerpoker_mcp.chrome_session import import_from_chrome

FIXTURE = Path(__file__).parent / "fixtures/chrome_profile/User Data"
ORIGIN = "https://craft.runnerpoker.com"


def storage(profile):
    return FIXTURE / profile / "Local Storage/leveldb"


def local_storage_key(origin, name):
    return b"_" + origin.encode() + b"\x00\x01" + name.encode()


@pytest.fixture
def user_data(tmp_path):
    copy = tmp_path / "User Data"
    shutil.copytree(FIXTURE, copy)
    return copy


def test_newest_record_wins_across_tables_and_log():
    records = leveldb.read_live_records(storage("Profile 1"))
    assert records[local_storage_key(ORIGIN, "accessToken")] == b"\x01fixture-token-newest"
    assert local_storage_key(ORIGIN, "sessionHint") not in records


def test_log_record_split_across_blocks_is_reassembled():
    records = leveldb.read_live_records(storage("Profile 1"))
    assert records[local_storage_key(ORIGIN, "largeValue")] == b"\x01" + b"y" * 40000


def test_corrupt_committed_log_record_fails_instead_of_reviving_older_values(user_data):
    log = next((user_data / "Profile 1/Local Storage/leveldb").glob("*.log"))
    data = bytearray(log.read_bytes())
    data[20] ^= 0xFF  # inside the first batch, which later records follow
    log.write_bytes(bytes(data))
    with pytest.raises(leveldb.LevelDbError, match="checksum"):
        leveldb.read_live_records(log.parent)


def test_corrupt_final_log_record_of_full_length_fails(user_data):
    log = next((user_data / "Profile 1/Local Storage/leveldb").glob("*.log"))
    data = bytearray(log.read_bytes())
    data[-3] ^= 0xFF  # the last record (the deletion) is complete but damaged
    log.write_bytes(bytes(data))
    with pytest.raises(leveldb.LevelDbError, match="checksum"):
        leveldb.read_live_records(log.parent)


def test_truncated_manifest_fails_instead_of_using_partial_file_list(user_data):
    directory = user_data / "Profile 1/Local Storage/leveldb"
    manifest = next(directory.glob("MANIFEST-*"))
    manifest.write_bytes(manifest.read_bytes()[:-3])
    with pytest.raises(leveldb.LevelDbError, match="MANIFEST"):
        leveldb.read_live_records(directory)


def test_corrupt_manifest_fails(user_data):
    directory = user_data / "Profile 1/Local Storage/leveldb"
    manifest = next(directory.glob("MANIFEST-*"))
    data = bytearray(manifest.read_bytes())
    data[10] ^= 0xFF
    manifest.write_bytes(bytes(data))
    with pytest.raises(leveldb.LevelDbError):
        leveldb.read_live_records(directory)


def test_current_must_name_a_manifest(user_data):
    directory = user_data / "Profile 1/Local Storage/leveldb"
    (directory / "CURRENT").write_text("not-a-manifest\n")
    with pytest.raises(leveldb.LevelDbError, match="MANIFEST"):
        leveldb.read_live_records(directory)


def test_unsupported_block_compression_is_rejected():
    block = b"\x00\x00\x00\x00"
    trailer = bytes([2])
    checksum = leveldb.crc32c(block + trailer)
    masked = ((((checksum >> 15) | (checksum << 17)) & 0xFFFFFFFF) + 0xA282EAD8) & 0xFFFFFFFF
    data = block + trailer + masked.to_bytes(4, "little")
    with pytest.raises(leveldb.LevelDbError, match="compression 2"):
        leveldb.read_block(data, 0, len(block))


def test_table_dropped_from_the_manifest_is_ignored():
    directory = storage("Profile 1")
    dropped = local_storage_key(ORIGIN, "removedKey")
    assert dropped in leveldb.read_table((directory / "000005.ldb").read_bytes())
    assert dropped not in leveldb.read_live_records(directory)


def test_truncated_log_tail_keeps_the_committed_records(user_data):
    log = next((user_data / "Profile 1/Local Storage/leveldb").glob("*.log"))
    log.write_bytes(log.read_bytes()[:-5])  # the last batch (the deletion) is torn
    records = leveldb.read_live_records(log.parent)
    assert records[local_storage_key(ORIGIN, "accessToken")] == b"\x01fixture-token-newest"
    assert records[local_storage_key(ORIGIN, "sessionHint")] == b"\x01stale"


def test_snappy_literals_and_back_references():
    # length 10, literal "abcd", copy-1 (length 4, offset 4), copy-2 (length 2, offset 6)
    compressed = (
        bytes([10, 3 << 2]) + b"abcd" + bytes([0b00000001, 4]) + bytes([(1 << 2) | 2, 6, 0])
    )
    assert leveldb.snappy_decompress(compressed) == b"abcdabcdcd"


def test_corrupt_block_is_rejected():
    table = bytearray((storage("Profile 1") / "000007.ldb").read_bytes())
    table[10] ^= 0xFF
    with pytest.raises(leveldb.LevelDbError):
        leveldb.read_table(bytes(table))


def test_import_skips_signed_out_profiles_in_most_recent_order():
    imported = import_from_chrome(FIXTURE)
    assert imported.profile == "Profile 1"
    assert imported.credentials == Credentials("fixture-token-newest", 42)


def test_unreadable_profile_is_named(user_data):
    directory = user_data / "Profile 1/Local Storage/leveldb"
    (directory / "CURRENT").write_text("garbage\n")
    with pytest.raises(RunnerPokerError, match="Could not read Chrome profile 'Profile 1'"):
        import_from_chrome(user_data)


def test_unreadable_recent_profile_stops_before_an_older_signed_in_one(user_data):
    directory = user_data / "Default/Local Storage/leveldb"
    (directory / "CURRENT").write_text("garbage\n")
    with pytest.raises(RunnerPokerError, match="Could not read Chrome profile 'Default'"):
        import_from_chrome(user_data)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_inaccessible_recent_profile_stops_instead_of_looking_absent(user_data):
    storage_root = user_data / "Default/Local Storage"
    storage_root.chmod(0)
    try:
        with pytest.raises(RunnerPokerError, match="Could not read Chrome profile 'Default'"):
            import_from_chrome(user_data)
    finally:
        storage_root.chmod(0o700)


def test_malformed_utf16_value_is_a_safe_error():
    records = {
        chrome_session.local_storage_key("accessToken"): b"\x00abc",  # odd UTF-16 length
        chrome_session.local_storage_key("auth-storage"): b'\x01{"state":{"user":{"userSeq":42}}}',
    }
    with pytest.raises(RunnerPokerError, match="unknown encoding"):
        chrome_session.read_session(records)


def test_other_platforms_are_reported(monkeypatch):
    monkeypatch.setattr(chrome_session.sys, "platform", "linux")
    with pytest.raises(RunnerPokerError, match="macOS and Windows"):
        chrome_session.chrome_user_data_dir()


def test_signed_out_everywhere_asks_to_log_in(user_data):
    shutil.rmtree(user_data / "Profile 1")
    with pytest.raises(RunnerPokerError, match="Log in") as excinfo:
        import_from_chrome(user_data)
    assert ORIGIN in str(excinfo.value)
    assert "fixture-token" not in str(excinfo.value)


def test_missing_chrome_is_reported(tmp_path):
    with pytest.raises(RunnerPokerError, match="Chrome profile data not found"):
        import_from_chrome(tmp_path / "missing")


def test_from_chrome_saves_verifies_and_never_prints_the_token(tmp_path, monkeypatch, capsys):
    target = tmp_path / "auth" / "credentials.json"
    monkeypatch.setenv("RUNNERPOKER_AUTH_FILE", str(target))
    monkeypatch.setattr(chrome_session, "chrome_user_data_dir", lambda: FIXTURE)
    monkeypatch.setattr("sys.argv", ["runnerpoker-auth", "--from-chrome"])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    seen = []
    original = httpx.AsyncClient

    def remote(request):
        seen.append(
            (request.url.path, request.url.params["PageSize"], request.headers["Authorization"])
        )
        return httpx.Response(200, json={"code": 200, "data": {"items": []}})

    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(remote), **kwargs),
    )

    runnerpoker_auth()

    assert json.loads(target.read_text()) == {"accessToken": "fixture-token-newest", "userSeq": 42}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert seen == [("/api/v1/craft/timeline", "1", "Bearer fixture-token-newest")]
    captured = capsys.readouterr()
    assert "Profile 1" in captured.err
    assert "fixture-token" not in captured.out + captured.err


def test_from_chrome_reports_a_rejected_session_and_keeps_saved_credentials(
    tmp_path, monkeypatch, capsys
):
    target = tmp_path / "credentials.json"
    saved = '{"accessToken": "previous-token", "userSeq": 7}'
    target.write_text(saved)
    monkeypatch.setenv("RUNNERPOKER_AUTH_FILE", str(target))
    monkeypatch.setattr(chrome_session, "chrome_user_data_dir", lambda: FIXTURE)
    monkeypatch.setattr("sys.argv", ["runnerpoker-auth", "--from-chrome"])
    original = httpx.AsyncClient
    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda r: httpx.Response(401)), **kwargs
        ),
    )

    with pytest.raises(SystemExit) as excinfo:
        runnerpoker_auth()

    assert excinfo.value.code == 1
    assert LOGIN_URL in capsys.readouterr().err
    assert target.read_text() == saved
