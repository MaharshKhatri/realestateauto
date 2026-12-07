#!/usr/bin/env python3
"""Take a private, restorable seven-day snapshot; use SQLite's online backup for live databases."""
import gzip
import os
import sqlite3
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]


def backup(root=ROOT, now=None):
    from engine import desk_state
    day=(now or datetime.now(ZoneInfo("America/New_York"))).date().isoformat()
    backups=root/"state"/"backups"
    backups.mkdir(mode=0o700,parents=True,exist_ok=True)
    final=backups/(day+".tar.gz")
    with desk_state.lock(backups/".backup.lock"):
        if final.exists():
            return final
        with tempfile.TemporaryDirectory(dir=backups) as temp:
            base=Path(temp)
            archive=base/"snapshot.tar.gz"
            with tarfile.open(archive,"w:gz",compresslevel=3) as out:
                for dirname in ("state","data/overnight_drops","data/brain"):
                    parent=root/dirname
                    for dirpath,dirs,files in os.walk(parent):
                        directory=Path(dirpath)
                        dirs[:]=[d for d in dirs if (directory/d)!=backups and not (directory/d).is_symlink()]
                        for name in files:
                            p=directory/name
                            if p.is_symlink() or not p.is_file() or name.startswith(".") or name.endswith(("-wal","-shm","-journal",".lock",".tmp")):
                                continue
                            with p.open("rb") as f:
                                sqlite=f.read(16)==b"SQLite format 3\x00"
                            source=p
                            if sqlite:
                                source=base/"database"
                                with sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=15) as db, sqlite3.connect(source) as dest:
                                    db.backup(dest,pages=512,sleep=.05)
                                db.close()
                                dest.close()
                            out.add(source,arcname=str(p.relative_to(root)),recursive=False)
                            if sqlite:
                                source.unlink()
            os.chmod(archive,0o600)
            with gzip.open(archive,"rb") as check:
                while check.read(1<<20):
                    pass
            os.replace(archive,final)
        for old in sorted(backups.glob("????-??-??.tar.gz"))[:-7]:
            old.unlink()
    return final


if __name__=="__main__":
    import sys
    sys.path.insert(0,str(ROOT))
    print(backup())
