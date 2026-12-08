"""Offline operational commands. Optional dependencies are loaded only by their command."""

import argparse
import getpass
import os
from pathlib import Path
import sqlite3
import tempfile
from .store import connect, check, digest, unpack


def backup(db_path, out, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from hashlib import scrypt

    if out.exists() or not password:
        raise ValueError("choose a new destination and a nonempty passphrase")
    source = connect(db_path)
    try:
        image = sqlite3.connect(":memory:")
        source.backup(image)
        image.execute("PRAGMA journal_mode=memory")
        raw = bytearray(image.serialize())
        # serialize() carries the file's WAL flags. A standalone snapshot has no WAL sidecar.
        raw[18:20] = bytes([1, 1])
        image.close()
    finally:
        source.close()
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = scrypt(
        password.encode(), salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=128 * 1024**2
    )
    header = b"PQBK01" + salt + nonce
    encrypted = AESGCM(key).encrypt(nonce, bytes(raw), header)
    with out.open("xb") as f:
        os.chmod(out, 0o600)
        f.write(header + encrypted)
    return digest(bytes(raw))


def restore(src, out, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from hashlib import scrypt

    if out.exists():
        raise ValueError("restore requires a new path")
    data = src.read_bytes()
    if data[:6] != b"PQBK01" or len(data) < 50:
        raise ValueError("invalid archive")
    header = data[:34]
    key = scrypt(
        password.encode(),
        salt=data[6:22],
        n=2**15,
        r=8,
        p=1,
        dklen=32,
        maxmem=128 * 1024**2,
    )
    raw = AESGCM(key).decrypt(data[22:34], data[34:], header)
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:
        temp = Path(folder) / "restored.db"
        temp.write_bytes(raw)
        os.chmod(temp, 0o600)
        db = sqlite3.connect(temp)
        check(db)
        db.close()
        os.link(temp, out)
    return digest(raw)


def parquet(db_path, out):
    import polars as pl
    import duckdb
    from .books import levels

    db = connect(db_path)
    records = []
    for r in db.execute(
        "SELECT r.*,b.data FROM receipt r JOIN blob b USING(hash) WHERE kind='book' ORDER BY seen,id"
    ):
        for side in ("yes", "no"):
            for price, qty in levels(unpack(r), side, False):
                records.append(
                    {
                        "market": r["name"],
                        "receipt": r["id"],
                        "source_hash": r["hash"],
                        "utc": r["seen"],
                        "side": side,
                        "price_10000": int(price * 10000),
                        "qty_100": int(qty * 100),
                    }
                )
    db.close()
    if not records:
        raise ValueError("no depth")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        f = Path(tmp) / "depth.parquet"
        pl.DataFrame(records).write_parquet(f, compression="zstd")
        engine = duckdb.connect(
            config={
                "threads": "1",
                "memory_limit": "512MB",
                "enable_external_access": "true",
                "autoinstall_known_extensions": "false",
                "autoload_known_extensions": "false",
            }
        )
        n = engine.execute("SELECT count(*) FROM read_parquet(?)", [str(f)]).fetchone()[
            0
        ]
        engine.close()
        if n != len(records):
            raise ValueError("columnar row mismatch")
        os.replace(f, out)
    return n


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["backup", "restore", "parquet"])
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    if not args.source.is_file():
        raise SystemExit("Source is missing")
    if args.operation == "parquet":
        print(parquet(args.source, args.destination))
        return
    password = getpass.getpass("Backup passphrase: ")
    if args.operation == "backup" and password != getpass.getpass(
        "Confirm passphrase: "
    ):
        raise SystemExit("Passphrases differ")
    print(
        (backup if args.operation == "backup" else restore)(
            args.source, args.destination, password
        )
    )


if __name__ == "__main__":
    main()
