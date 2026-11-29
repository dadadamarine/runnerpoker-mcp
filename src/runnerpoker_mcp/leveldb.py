"""Read the current key/value state of a LevelDB directory without modifying it.

Only what Chrome's Local Storage needs: CURRENT, MANIFEST, write-ahead logs and tables
with snappy or no compression. Files are read into memory; nothing is copied to disk and
the LOCK file is never touched, so a running Chrome is not disturbed.
"""

import re
from dataclasses import dataclass
from pathlib import Path

LOG_BLOCK_BYTES = 32768
LOG_HEADER_BYTES = 7
TABLE_FOOTER_BYTES = 48
TABLE_MAGIC = 0xDB4775248B80FB57
TABLE_FILE_SUFFIXES = (".ldb", ".sst")
SNAPSHOT_ATTEMPTS = 3

FULL, FIRST, MIDDLE, LAST = 1, 2, 3, 4
TYPE_DELETION, TYPE_VALUE = 0, 1
NO_COMPRESSION, SNAPPY_COMPRESSION = 0, 1

EDIT_COMPARATOR, EDIT_LOG_NUMBER, EDIT_NEXT_FILE, EDIT_LAST_SEQUENCE = 1, 2, 3, 4
EDIT_COMPACT_POINTER, EDIT_DELETED_FILE, EDIT_NEW_FILE, EDIT_PREVIOUS_LOG_NUMBER = 5, 6, 7, 9


class LevelDbError(Exception):
    """The directory is not a LevelDB this reader understands, or it is corrupt."""


class TornWriteError(LevelDbError):
    """A file ended inside a record, as when it is read while LevelDB appends to it."""


@dataclass(frozen=True)
class Record:
    sequence: int
    value: bytes | None  # None marks a deletion


def read_live_records(directory: Path) -> dict[bytes, bytes]:
    """Return every key whose newest record is a value, across live tables and logs."""
    for attempt in range(SNAPSHOT_ATTEMPTS):
        try:
            return _read_snapshot(directory)
        except FileNotFoundError:
            # A compaction replaced files while we read; the next MANIFEST names the new set.
            if attempt == SNAPSHOT_ATTEMPTS - 1:
                raise LevelDbError("LevelDB files kept changing while being read.") from None
        except TornWriteError:
            if attempt == SNAPSHOT_ATTEMPTS - 1:
                raise
    raise AssertionError("unreachable")


def _read_snapshot(directory: Path) -> dict[bytes, bytes]:
    manifest_name = (directory / "CURRENT").read_text().strip()
    if not re.fullmatch(r"MANIFEST-\d+", manifest_name):
        raise LevelDbError("CURRENT does not name a MANIFEST.")
    live = read_manifest((directory / manifest_name).read_bytes())
    newest: dict[bytes, Record] = {}
    for number in sorted(live.table_numbers):
        merge_newest(newest, read_table(_table_path(directory, number).read_bytes()))
    for log in sorted(directory.glob("*.log")):
        if live.keeps_log(int(log.stem)):
            merge_newest(newest, read_log_records(log.read_bytes()))
    return {key: record.value for key, record in newest.items() if record.value is not None}


def merge_newest(newest: dict[bytes, Record], records: dict[bytes, Record]) -> None:
    for key, record in records.items():
        current = newest.get(key)
        if current is None or record.sequence > current.sequence:
            newest[key] = record


def _table_path(directory: Path, number: int) -> Path:
    for suffix in TABLE_FILE_SUFFIXES:
        path = directory / f"{number:06d}{suffix}"
        if path.exists():
            return path
    raise FileNotFoundError(f"table {number:06d}")


@dataclass(frozen=True)
class LiveFiles:
    table_numbers: frozenset[int]
    log_number: int
    previous_log_number: int

    def keeps_log(self, number: int) -> bool:
        return number >= self.log_number or number == self.previous_log_number


def read_manifest(data: bytes) -> LiveFiles:
    tables: set[int] = set()
    log_number = previous_log_number = 0
    try:
        edits = read_log_payloads(data, tolerate_torn_tail=False)
    except TornWriteError:
        # An incomplete file list could leave out a table that holds the newest value.
        raise TornWriteError("MANIFEST ends inside a record.") from None
    for edit in edits:
        position = 0
        while position < len(edit):
            tag, position = read_varint(edit, position)
            if tag == EDIT_COMPARATOR:
                comparator, position = read_length_prefixed(edit, position)
                if comparator != b"leveldb.BytewiseComparator":
                    raise LevelDbError("Unsupported LevelDB comparator.")
            elif tag == EDIT_LOG_NUMBER:
                log_number, position = read_varint(edit, position)
            elif tag == EDIT_PREVIOUS_LOG_NUMBER:
                previous_log_number, position = read_varint(edit, position)
            elif tag in (EDIT_NEXT_FILE, EDIT_LAST_SEQUENCE):
                _, position = read_varint(edit, position)
            elif tag == EDIT_COMPACT_POINTER:
                _, position = read_varint(edit, position)
                _, position = read_length_prefixed(edit, position)
            elif tag == EDIT_DELETED_FILE:
                _, position = read_varint(edit, position)
                number, position = read_varint(edit, position)
                tables.discard(number)
            elif tag == EDIT_NEW_FILE:
                _, position = read_varint(edit, position)
                number, position = read_varint(edit, position)
                _, position = read_varint(edit, position)
                _, position = read_length_prefixed(edit, position)
                _, position = read_length_prefixed(edit, position)
                tables.add(number)
            else:
                raise LevelDbError(f"Unsupported MANIFEST field {tag}.")
    return LiveFiles(frozenset(tables), log_number, previous_log_number)


def read_log_records(data: bytes) -> dict[bytes, Record]:
    records: dict[bytes, Record] = {}
    for batch in read_log_payloads(data, tolerate_torn_tail=True):
        if len(batch) < 12:
            raise LevelDbError("Write batch header is truncated.")
        sequence = int.from_bytes(batch[:8], "little")
        count = int.from_bytes(batch[8:12], "little")
        position = 12
        for index in range(count):
            kind = batch[position]
            key, position = read_length_prefixed(batch, position + 1)
            if kind == TYPE_VALUE:
                value, position = read_length_prefixed(batch, position)
                merge_newest(records, {key: Record(sequence + index, value)})
            elif kind == TYPE_DELETION:
                merge_newest(records, {key: Record(sequence + index, None)})
            else:
                raise LevelDbError("Unknown write batch record type.")
    return records


def read_log_payloads(data: bytes, *, tolerate_torn_tail: bool) -> list[bytes]:
    """Reassemble log records. A final record the file ends inside is dropped when
    tolerate_torn_tail allows it, else raises TornWriteError; any other damage fails,
    because skipping a record could surface an older token."""
    payloads: list[bytes] = []
    pending: bytearray | None = None
    position = 0
    while position + LOG_HEADER_BYTES <= len(data):
        block_left = LOG_BLOCK_BYTES - position % LOG_BLOCK_BYTES
        if block_left < LOG_HEADER_BYTES:
            position += block_left  # trailer padding
            continue
        checksum = int.from_bytes(data[position : position + 4], "little")
        length = int.from_bytes(data[position + 4 : position + 6], "little")
        kind = data[position + 6]
        start = position + LOG_HEADER_BYTES
        end = start + length
        if kind == 0 and length == 0:
            position += block_left  # preallocated zeros
            continue
        if end > len(data):
            break  # the writer had not finished this record
        if length > block_left - LOG_HEADER_BYTES:
            raise LevelDbError("Log record runs past its block.")
        if unmask_crc(checksum) != crc32c(data[position + 6 : end]):
            # Skipping a complete record could hide a newer value or a deletion.
            raise LevelDbError("Log record checksum does not match.")
        fragment = data[start:end]
        position = end
        if kind == FULL and pending is None:
            payloads.append(fragment)
        elif kind == FIRST and pending is None:
            pending = bytearray(fragment)
        elif kind == MIDDLE and pending is not None:
            pending += fragment
        elif kind == LAST and pending is not None:
            payloads.append(bytes(pending + fragment))
            pending = None
        else:
            raise LevelDbError("Log record fragments are out of order.")
    # Whatever is left — a record or header cut short, or an unfinished FIRST — is torn.
    is_torn = pending is not None or any(data[position:])
    if is_torn and not tolerate_torn_tail:
        raise TornWriteError("File ends inside a record.")
    return payloads


def read_table(data: bytes) -> dict[bytes, Record]:
    if len(data) < TABLE_FOOTER_BYTES:
        raise LevelDbError("Table is shorter than its footer.")
    footer = data[-TABLE_FOOTER_BYTES:]
    if int.from_bytes(footer[-8:], "little") != TABLE_MAGIC:
        raise LevelDbError("Table magic number does not match.")
    _, _, position = read_block_handle(footer, 0)  # metaindex: filters are not needed
    index_offset, index_size, _ = read_block_handle(footer, position)
    records: dict[bytes, Record] = {}
    for _, handle in read_block_entries(read_block(data, index_offset, index_size)):
        offset, size, _ = read_block_handle(handle, 0)
        for internal_key, value in read_block_entries(read_block(data, offset, size)):
            if len(internal_key) < 8:
                raise LevelDbError("Table key is shorter than its sequence tag.")
            tag = int.from_bytes(internal_key[-8:], "little")
            kind = tag & 0xFF
            if kind not in (TYPE_VALUE, TYPE_DELETION):
                raise LevelDbError("Unknown table record type.")
            record = Record(tag >> 8, value if kind == TYPE_VALUE else None)
            merge_newest(records, {internal_key[:-8]: record})
    return records


def read_block(data: bytes, offset: int, size: int) -> bytes:
    trailer = offset + size
    if trailer + 5 > len(data):
        raise LevelDbError("Table block extends past the file.")
    contents, compression = data[offset:trailer], data[trailer]
    checksum = int.from_bytes(data[trailer + 1 : trailer + 5], "little")
    if unmask_crc(checksum) != crc32c(data[offset : trailer + 1]):
        raise LevelDbError("Table block checksum does not match.")
    if compression == NO_COMPRESSION:
        return contents
    if compression == SNAPPY_COMPRESSION:
        return snappy_decompress(contents)
    raise LevelDbError(f"Unsupported table compression {compression}.")


def read_block_entries(block: bytes) -> list[tuple[bytes, bytes]]:
    if len(block) < 4:
        raise LevelDbError("Table block is truncated.")
    restart_count = int.from_bytes(block[-4:], "little")
    end = len(block) - 4 - 4 * restart_count
    if end < 0:
        raise LevelDbError("Table block restart array is corrupt.")
    entries: list[tuple[bytes, bytes]] = []
    key = b""
    position = 0
    while position < end:
        shared, position = read_varint(block, position)
        unshared, position = read_varint(block, position)
        value_length, position = read_varint(block, position)
        if shared > len(key) or position + unshared + value_length > end:
            raise LevelDbError("Table block entry is corrupt.")
        key = key[:shared] + block[position : position + unshared]
        position += unshared
        entries.append((key, block[position : position + value_length]))
        position += value_length
    return entries


def read_block_handle(data: bytes, position: int) -> tuple[int, int, int]:
    offset, position = read_varint(data, position)
    size, position = read_varint(data, position)
    return offset, size, position


def snappy_decompress(data: bytes) -> bytes:
    expected, position = read_varint(data, 0)
    output = bytearray()
    while position < len(data):
        tag = data[position]
        position += 1
        element = tag & 3
        if element == 0:
            length = tag >> 2
            if length >= 60:
                width = length - 59
                length = int.from_bytes(data[position : position + width], "little")
                position += width
            length += 1
            if position + length > len(data):
                raise LevelDbError("Snappy literal runs past the input.")
            output += data[position : position + length]
            position += length
            continue
        if element == 1:
            length = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | data[position]
            position += 1
        else:
            width = 2 if element == 2 else 4
            length = (tag >> 2) + 1
            offset = int.from_bytes(data[position : position + width], "little")
            position += width
        if offset == 0 or offset > len(output):
            raise LevelDbError("Snappy back-reference points outside the output.")
        start = len(output) - offset
        for index in range(length):  # copies may overlap their own output
            output.append(output[start + index])
    if len(output) != expected:
        raise LevelDbError("Snappy output length does not match its header.")
    return bytes(output)


def read_varint(data: bytes, position: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if position >= len(data) or shift > 63:
            raise LevelDbError("Varint is truncated.")
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, position
        shift += 7


def read_length_prefixed(data: bytes, position: int) -> tuple[bytes, int]:
    length, position = read_varint(data, position)
    if position + length > len(data):
        raise LevelDbError("Length-prefixed field runs past its record.")
    return data[position : position + length], position + length


def _crc32c_table() -> list[int]:
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x82F63B78 if crc & 1 else crc >> 1
        table.append(crc)
    return table


CRC32C_TABLE = _crc32c_table()


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc = CRC32C_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def unmask_crc(masked: int) -> int:
    rotated = (masked - 0xA282EAD8) & 0xFFFFFFFF
    return ((rotated >> 17) | (rotated << 15)) & 0xFFFFFFFF
