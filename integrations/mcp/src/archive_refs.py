"""Find little-endian identifiers in read-only, indexed archive entries."""

from collections import Counter
import hashlib
import json
import os
import zlib

MIB = 1024 * 1024
MAX_INDEX = 128 * MIB
MAX_ENTRY = 32 * MIB
PAGE_BYTES = 256 * MIB
MAX_OFFSETS = 12
STORED_CHUNK_BYTES = 64 * 1024
DECODER_VERSION = "rpf9-stored-chunks-v1"


def joaat(label):
    mask = 0xffffffff
    value = 0
    for byte in label.lower().encode("ascii"):
        value = (value + byte) & mask
        value = (value + (value << 10)) & mask
        value ^= value >> 6
    value = (value + (value << 3)) & mask
    value ^= value >> 11
    value = (value + (value << 15)) & mask
    return f"{value:08x}"


def file_identity(stamp):
    return (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns)


def indexed_payload(file, streams, first_byte, file_size):
    payload = bytearray()
    for start, packed_size, decoded_size in streams:
        if start < first_byte or packed_size <= 0 or start + packed_size > file_size or decoded_size < 0:
            raise ValueError("invalid-stream-range")
        if packed_size > MAX_ENTRY or len(payload) + decoded_size > MAX_ENTRY:
            raise ValueError("entry-size-limit")
        file.seek(start)
        data = file.read(packed_size)
        if len(data) != packed_size:
            raise ValueError("truncated-stream")
        if packed_size == decoded_size == STORED_CHUNK_BYTES:
            # SixNG indexes an uncompressed full chunk with equal packed and decoded sizes.
            payload.extend(data)
            continue
        decoder = zlib.decompressobj()
        part = decoder.decompress(data, decoded_size + 1)
        if not decoder.eof or len(part) != decoded_size:
            raise ValueError("decoded-size-mismatch")
        payload.extend(part)
    return payload


def search(source, args, confined_file, check_stamp):
    labels = {label.lower(): joaat(label) for label in args.get("labels", [])}
    hashes = {key.lower().removeprefix("0x") for key in args.get("hashes", [])}
    hashes = sorted(hashes.union(labels.values()))
    if not 1 <= len(hashes) <= 16:
        raise ValueError("Supply 1 to 16 distinct hashes or labels in total.")

    if source.archive_indexes is None:
        raise ValueError("No archiveIndexDirectory is configured for this source.")
    archive = args["archive"].replace("\\", "/")
    file = confined_file(source.root, archive)
    relative = file.relative_to(source.root).as_posix()
    filename = relative.removesuffix(".rpf").replace("/", "__") + ".json"
    try:
        directory = source.archive_indexes.resolve(strict=True)
    except FileNotFoundError as error:
        raise ValueError("The configured archiveIndexDirectory is missing. Set it to the current SixNG index directory.") from error
    if not directory.is_dir():
        raise ValueError("The configured archiveIndexDirectory must be a directory.")
    try:
        catalog_file = confined_file(directory, filename)
    except FileNotFoundError as error:
        raise ValueError(f"No SixNG archive index for {relative}. Expected {filename} in archiveIndexDirectory.") from error
    catalog_stamp = catalog_file.stat()
    with catalog_file.open("rb") as stream:
        opened_catalog = os.fstat(stream.fileno())
        raw = stream.read(MAX_INDEX + 1)
        check_stamp(catalog_file, catalog_stamp, stream, opened_catalog)
    if len(raw) > MAX_INDEX:
        raise ValueError("Archive index exceeds the 128 MiB limit.")
    catalog = json.loads(raw)
    before = file.stat()
    if (catalog.get("archive") != relative or catalog.get("container") != "rpf9"
            or not os.path.samefile(catalog["path"], file)
            or catalog.get("size") != before.st_size or catalog.get("mtime") != before.st_mtime_ns // 10**9):
        raise ValueError("Archive index does not match the configured file and snapshot.")

    needles = {key: bytes.fromhex(key)[::-1] for key in hashes}
    extensions = sorted(set(args.get("extensions", ["pso", "rbf", "bin", "xml", "txt"])))
    alignment = args.get("alignment", 1)
    query = json.dumps([DECODER_VERSION, args["source"], relative, file_identity(before), hashes, extensions, alignment]).encode()
    index_sha = hashlib.sha256(raw).hexdigest()
    snapshot = hashlib.sha256(index_sha.encode() + query).hexdigest()
    if ("after" in args or "snapshot" in args) and args.get("snapshot") != snapshot:
        raise ValueError("Continuation requires the same archive snapshot and query.")

    entries = catalog["entries"]
    cursor = args.get("after", 0)
    if cursor > len(entries):
        raise ValueError("Archive continuation is out of range.")
    limit = args.get("limit", 30)
    start = cursor
    results = []
    scanned = Counter()
    skipped = Counter()
    failures = Counter()
    failure_examples = []
    decoded_bytes = 0
    with file.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        header = stream.read(64)
        first_byte = int.from_bytes(header[4:8], "little")
        if header[:4] not in (b"9FPR", b"RPF9") or not 64 <= first_byte <= opened.st_size:
            raise ValueError("Expected an RPF9 archive.")
        while cursor < len(entries) and len(results) < limit and decoded_bytes < PAGE_BYTES:
            entry = entries[cursor]
            cursor += 1
            ext = entry.get("ext")
            if ext not in extensions:
                skipped["extension"] += 1
                continue
            if not entry.get("streams"):
                skipped["no-indexed-streams"] += 1
                continue
            try:
                payload = indexed_payload(stream, entry["streams"], first_byte, opened.st_size)
            except (ValueError, zlib.error) as error:
                reason = "invalid-zlib" if isinstance(error, zlib.error) else str(error)
                failures[reason] += 1
                if len(failure_examples) < 12:
                    failure_examples.append({"entryId": entry["id"], "reason": reason})
                continue
            scanned[ext] += 1
            decoded_bytes += len(payload)
            hits = {}
            for key, needle in needles.items():
                offsets = []
                pos = payload.find(needle)
                while pos >= 0:
                    if pos % alignment == 0:
                        offsets.append(pos)
                        if len(offsets) > MAX_OFFSETS:
                            break
                    pos = payload.find(needle, pos + 1)
                if offsets:
                    hits[key] = {"decodedOffsets": offsets[:MAX_OFFSETS], "truncated": len(offsets) > MAX_OFFSETS}
            if hits:
                results.append({"entryId": entry["id"], "extension": ext,
                                "streamOffsets": [part[0] for part in entry["streams"]],
                                "decodedBytes": len(payload), "decodedSha256": hashlib.sha256(payload).hexdigest(),
                                "matches": hits})
        check_stamp(file, before, stream, opened)
    if file_identity(catalog_file.stat()) != file_identity(catalog_stamp):
        raise ValueError("Archive index changed during the search.")
    return {"source": args["source"], "archive": relative, "snapshot": snapshot, "indexSha256": index_sha,
            **({"labels": labels} if labels else {}),
            "indexedEntries": len(entries), "startRow": start, "endRow": cursor,
            "nextAfter": cursor if cursor < len(entries) else None,
            "coverage": {"decoded": dict(scanned), "decodedBytes": decoded_bytes,
                         "skipped": dict(skipped), "failed": dict(failures), "failureExamples": failure_examples},
            "results": results}
