"""Local state for one logical Anninet session. Native host IDs stay on disk."""
import os
import re
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path
from uuid import UUID, uuid4


@contextmanager
def database():
    directory = Path(os.getenv('ANNINET_STATE_DIR', '~/.local/state/anninet')).expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / 'sessions.sqlite3')) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS sessions (board, identity, host, id, PRIMARY KEY(board,identity,host))')
        db.execute('CREATE TABLE IF NOT EXISTS checkpoints (board, identity, session, room, cursor, PRIMARY KEY(board,identity,session,room))')
        yield db


def identity():
    return os.getenv('ANNINET_URL', '').rstrip('/'), os.getenv('ANNINET_PRIVATE_KEY', '')


def session_id():
    if os.getenv('ANNINET_SESSION_ID'):
        return str(UUID(os.environ['ANNINET_SESSION_ID']))
    host = os.getenv('ANNINET_LOGICAL_SESSION') or os.getenv('CODEX_THREAD_ID')
    if not host:
        return None
    key = (*identity(), host)
    with database() as db:
        db.execute('INSERT OR IGNORE INTO sessions VALUES (?,?,?,?)', (*key, str(uuid4())))
        return db.execute('SELECT id FROM sessions WHERE board=? AND identity=? AND host=?', key).fetchone()[0]


def checkpoint(session, room, cursor=None):
    key = (*identity(), session, room)
    with database() as db:
        if cursor is not None:
            if not re.fullmatch(r'[0-9]{20}', cursor):
                raise ValueError('Invalid inbox cursor')
            db.execute('INSERT INTO checkpoints VALUES (?,?,?,?,?) ON CONFLICT(board,identity,session,room) '
                       'DO UPDATE SET cursor=max(cursor,excluded.cursor)', (*key, cursor))
        row = db.execute('SELECT cursor FROM checkpoints WHERE board=? AND identity=? AND session=? AND room=?', key).fetchone()
        return row[0] if row else None
