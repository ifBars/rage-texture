"""Index and query existing SixNG placements exports without decoding RPF9."""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3
import tempfile
from uuid import uuid4

SCHEMA = 2


def stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def rotate(q, v):
    """Rotate vector v by unit quaternion q = (x, y, z, w)."""
    x, y, z, w = q
    # t = 2 * cross(q.xyz, v); v' = v + w * t + cross(q.xyz, t)
    tx, ty, tz = 2 * (y * v[2] - z * v[1]), 2 * (z * v[0] - x * v[2]), 2 * (x * v[1] - y * v[0])
    return (v[0] + w * tx + (y * tz - z * ty), v[1] + w * ty + (z * tx - x * tz), v[2] + w * tz + (x * ty - y * tx))


def import_maps(db, export, archive):
    catalog = export / "index.jsonl"
    count = 0
    with catalog.open(encoding="utf8") as rows:
        for row in map(json.loads, rows):
            offset = re.fullmatch(re.escape(archive) + r"@([0-9a-f]+)", row["id"])
            if offset is None:
                raise ValueError("Export archive does not match the source archive.")
            file = (export / (offset[1] + ".json")).resolve(strict=True)
            if not file.is_relative_to(export):
                raise ValueError("Export map is outside the configured export directory.")
            doc = json.loads(file.read_text(encoding="utf8"))
            if doc["id"] != row["id"] or doc["space"] != row["space"] or len(doc["entities"]) != row["entities"]:
                raise ValueError("SixNG catalog and map export disagree. Regenerate the export.")
            map_id = db.execute("INSERT INTO maps VALUES(NULL,?,?,?,?,?)",
                                (row["id"], row["space"], row["name_hash"], row["parent_hash"], row.get("parent_id"))).lastrowid
            for ordinal, e in enumerate(doc["entities"]):
                placement = db.execute("INSERT INTO placements VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    map_id, ordinal, e.get("name"), e.get("model_id"), e["archetype"], e.get("guid"),
                    e.get("hash64"), *e["position"], e.get("lod", {}).get("level"), e.get("flags"))).lastrowid
                if row["space"] == "world":
                    db.execute("INSERT INTO positions VALUES(NULL,?,NULL,0,?,?,?)", (placement, *e["position"]))
            count += len(doc["entities"])
    if not count:
        raise ValueError("SixNG export contains no entities.")
    return count


def import_interiors(db, export, archive):
    """Place interior-local entities in the world through SixNG's interior instances."""
    catalog = export / "interiors.jsonl"
    if not catalog.is_file():
        return 0, 0, 0
    maps = dict(db.execute("SELECT locator, id FROM maps"))
    instances = placed = unresolved = 0
    with catalog.open(encoding="utf8") as rows:
        for row in map(json.loads, rows):
            if not all(row[key].startswith(archive + "@") for key in ("map", "interior_file")):
                raise ValueError("SixNG interiors export names another archive. Regenerate it.")
            if row["interior_file"] not in maps:
                # SixNG lists the instance but did not export the interior's entities. Count it as a coverage gap.
                unresolved += 1
                continue
            if row["map"] not in maps:
                # Map files holding only interior instances have no entity export of their own. The instance
                # row carries the world transform, so record the parent map by locator alone.
                maps[row["map"]] = db.execute("INSERT INTO maps VALUES(NULL,?,'world',NULL,NULL,NULL)",
                                              (row["map"],)).lastrowid
            interior_map = maps[row["interior_file"]]
            q = row["rotation_world"]
            origin = row["position"]
            instance = db.execute("INSERT INTO interiors VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)", (
                maps[row["map"]], row["instance"], interior_map, row["archetype"], *origin, *q)).lastrowid
            instances += 1
            for indices, entity_set in ((row["entities"], 0), (row["entity_set_entities"], 1)):
                for ordinal in indices:
                    found = db.execute("SELECT id, x, y, z FROM placements WHERE map=? AND ordinal=?",
                                       (interior_map, ordinal)).fetchone()
                    if found is None:
                        raise ValueError("SixNG interior instance lists an entity its interior map lacks.")
                    offset = rotate(q, found[1:])
                    db.execute("INSERT INTO positions VALUES(NULL,?,?,?,?,?,?)", (
                        found[0], instance, entity_set, *(o + d for o, d in zip(origin, offset))))
                    placed += 1
    return instances, placed, unresolved


def build(export, archive, out):
    archive = archive.resolve(strict=True)
    export = export.resolve(strict=True)
    out = out.resolve()
    if archive == out or out.suffix != ".sqlite":
        raise ValueError("Use a separate .sqlite output.")
    previous = stamp(archive)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        packing = Path(temp) / "placements.sqlite"
        with closing(sqlite3.connect(packing)) as db:
            db.executescript("""
                CREATE TABLE metadata (schema INTEGER, snapshot TEXT, archive TEXT, stamp TEXT, entities INTEGER,
                    interiors INTEGER, interior_placements INTEGER, interiors_unresolved INTEGER);
                CREATE TABLE maps (id INTEGER PRIMARY KEY, locator TEXT UNIQUE, space TEXT, map_hash TEXT, parent_hash TEXT, parent_locator TEXT);
                CREATE TABLE placements (id INTEGER PRIMARY KEY, map INTEGER REFERENCES maps, ordinal INTEGER,
                    name TEXT COLLATE NOCASE, model_id TEXT, archetype INTEGER, guid TEXT, hash64 TEXT,
                    x REAL, y REAL, z REAL, lod TEXT, flags INTEGER);
                CREATE UNIQUE INDEX placement_ordinal ON placements(map, ordinal);
                CREATE TABLE interiors (id INTEGER PRIMARY KEY, map INTEGER REFERENCES maps, instance INTEGER,
                    interior_map INTEGER REFERENCES maps, archetype TEXT, x REAL, y REAL, z REAL,
                    qx REAL, qy REAL, qz REAL, qw REAL);
                -- One row per world-space occurrence: a world entity, or an interior entity in one placed instance.
                CREATE TABLE positions (id INTEGER PRIMARY KEY, placement INTEGER REFERENCES placements,
                    interior INTEGER REFERENCES interiors, entity_set INTEGER, wx REAL, wy REAL, wz REAL);
            """)
            count = import_maps(db, export, archive.name)
            interiors, interior_placements, unresolved = import_interiors(db, export, archive.name)
            db.executescript("""
                CREATE INDEX placement_name ON placements(name);
                CREATE INDEX placement_archetype ON placements(archetype);
                CREATE INDEX placement_map ON placements(map);
                CREATE INDEX position_placement ON positions(placement);
                CREATE INDEX position_x ON positions(wx);
            """)
            if previous != stamp(archive):
                raise ValueError("Source archive changed during indexing. Regenerate the SixNG export.")
            db.execute("INSERT INTO metadata VALUES(?,?,?,?,?,?,?,?)",
                       (SCHEMA, uuid4().hex, archive.name, json.dumps(previous), count, interiors, interior_placements,
                        unresolved))
            db.commit()
        packing.replace(out)
    return {"indexedEntities": count, "interiorInstances": interiors, "interiorPlacements": interior_placements,
            "interiorInstancesUnresolved": unresolved}


def search(root, index, args, confined_file):
    if index is None:
        raise ValueError("No placementsIndex configured for this source. Build it from a SixNG export.")
    name = args.get("name")
    archetype = args.get("archetypeHash")
    map_id = args.get("mapId")
    near = args.get("near")
    if not any((name, archetype, map_id, near)):
        raise ValueError("Supply a name, archetypeHash, mapId or world-space radius.")
    if args.get("prefix") and args.get("contains"):
        raise ValueError("Choose prefix or contains, not both.")
    # Name, archetype and map queries list each placement once. A radius lists each world-space
    # occurrence, so an interior entity appears once per placed instance of its interior.
    by_position = near is not None
    key = "w.id" if by_position else "p.id"
    sql = f"""SELECT {key} AS cursor, m.locator AS mapId, m.space, m.map_hash AS mapHash, m.parent_hash AS parentHash,
        m.parent_locator AS parentId, p.name, p.model_id AS modelId, p.archetype, p.guid, p.hash64,
        p.x, p.y, p.z, p.lod, p.flags{", w.wx, w.wy, w.wz, w.entity_set, i.instance, i.archetype AS interiorArchetype,"
        " im.locator AS instanceMap" if by_position else ""}
        FROM placements p JOIN maps m ON m.id=p.map"""
    if by_position:
        sql += """ JOIN positions w ON w.placement=p.id LEFT JOIN interiors i ON i.id=w.interior
            LEFT JOIN maps im ON im.id=i.map"""
    filters = [f"{key} > ?"]
    values = [args.get("after", 0)]
    if name:
        escaped = re.sub(r"([_%\\])", r"\\\1", name)
        if args.get("prefix", False):
            filters.append("p.name LIKE ? ESCAPE '\\'")
            values.append(escaped + "%")
        elif args.get("contains", False):
            filters.append("p.name LIKE ? ESCAPE '\\'")
            values.append("%" + escaped + "%")
        else:
            filters.append("p.name = ?")
            values.append(name)
    if archetype:
        filters.append("p.archetype = ?")
        values.append(int(archetype, 16))
    if map_id:
        filters.append("m.locator = ?")
        values.append(map_id.lower())
    if near:
        x, y, radius = (near[k] for k in ("x", "y", "radius"))
        if not all(math.isfinite(v) for v in (x, y, radius)) or not 0 < radius <= 2500:
            raise ValueError("Radius must be greater than 0 and at most 2500 metres.")
        filters.extend(("w.wx BETWEEN ? AND ?", "((w.wx - ?) * (w.wx - ?) + (w.wy - ?) * (w.wy - ?)) <= ?"))
        values.extend([x - radius, x + radius, x, x, y, y, radius * radius])
        if not near.get("interiors", True):
            filters.append("w.interior IS NULL")
    limit = args.get("limit", 25)
    with closing(sqlite3.connect(index.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        meta = db.execute("SELECT * FROM metadata").fetchone()
        if meta is None or meta["schema"] != SCHEMA:
            raise ValueError("Unsupported placements index schema. Rebuild it with src/placements.py.")
        snapshot = meta["snapshot"]
        if args.get("snapshot", snapshot) != snapshot or (args.get("after") and "snapshot" not in args):
            raise ValueError("Pass the same snapshot when paging. Restart if the index changed.")
        file = confined_file(root, meta["archive"])
        saved = tuple(json.loads(meta["stamp"]))
        if stamp(file) != saved:
            raise ValueError("Source archive changed. Regenerate the SixNG export and rebuild the index.")
        rows = db.execute(sql + " WHERE " + " AND ".join(filters) + f" ORDER BY {key} LIMIT ?", [*values, limit + 1]).fetchall()
        if stamp(file) != saved:
            raise ValueError("Source archive changed during the query.")
    results = []
    for row in rows[:limit]:
        item = dict(row)
        item.pop("cursor")
        item["position"] = [item.pop(axis) for axis in ("x", "y", "z")]
        item["archetype"] = f"{item['archetype']:08x}"
        if by_position:
            item["worldPosition"] = [item.pop(axis) for axis in ("wx", "wy", "wz")]
            entity_set, instance = item.pop("entity_set"), item.pop("instance")
            interior_archetype, instance_map = item.pop("interiorArchetype"), item.pop("instanceMap")
            if instance_map is not None:
                item["interiorInstance"] = {"mapId": instance_map, "instance": instance,
                                            "archetype": interior_archetype, "entitySet": bool(entity_set)}
        results.append(item)
    return {"source": args["source"], "archive": meta["archive"], "snapshot": snapshot,
            "indexedEntities": meta["entities"], "interiorInstances": meta["interiors"],
            "interiorPlacements": meta["interior_placements"],
            "interiorInstancesUnresolved": meta["interiors_unresolved"], "results": results,
            "nextAfter": rows[limit - 1]["cursor"] if len(rows) > limit else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, required=True, help="SixNG placements directory containing index.jsonl"
                        " (and interiors.jsonl from `sixng interiors`, if present)")
    parser.add_argument("--archive", type=Path, required=True, help="Original archive used for the export")
    parser.add_argument("--out", type=Path, required=True, help="New or existing .sqlite index")
    opts = parser.parse_args()
    print(json.dumps(build(opts.export, opts.archive, opts.out)))
