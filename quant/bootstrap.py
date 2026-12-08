"""Initialize a new operator ledger with the bundled dated receipts and forecast history."""

from pathlib import Path
import fcntl, os, sqlite3, sys, tempfile
from .store import ROOT, check, connect


def initialize(dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with (dest.parent / "research.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        src = ROOT / "report/personal_quant.sqlite"
        if dest.exists():
            from .release_watch import upgrade_operator
            upgrade_operator(dest, src)
            return
        with tempfile.TemporaryDirectory(dir=dest.parent) as d:
            tmp = Path(d) / "state.db"
            target = connect(tmp)
            try:
                if src.is_file():
                    source = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)
                    try:
                        source.backup(target)
                    finally:
                        source.close()
                else:
                    from .collect import seed
                    seed(target)
                check(target)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
            os.chmod(tmp, 0o600)
            os.link(tmp, dest)


if __name__ == "__main__":
    initialize(Path(sys.argv[1]))
