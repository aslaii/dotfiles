"""Run state in one SQLite file. The CLI, the daemon and the board share it; every write is one transaction."""
import datetime, json, sqlite3

SCHEMA = """
create table if not exists docs(kind text, id text, body text, primary key(kind, id));
create table if not exists events(seq integer primary key autoincrement, ts text, type text, who text, text text, feed integer, body text);
"""


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=20, isolation_level=None)
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)

    def get(self, kind, id, default=None):
        row = self.db.execute("select body from docs where kind=? and id=?", (kind, id)).fetchone()
        return json.loads(row[0]) if row else default

    def all(self, kind):
        """{id: doc} in the order they were added."""
        return {i: json.loads(b) for i, b in self.db.execute("select id, body from docs where kind=? order by rowid", (kind,))}

    def put(self, kind, id, doc):
        self.mutate(kind, id, lambda _: doc)
        return doc

    def update(self, kind, id, /, **fields):
        """Merge fields into a doc, which is created if it is missing. Returns the new doc."""
        return self.mutate(kind, id, lambda doc: {**(doc or {}), **fields})

    def mutate(self, kind, id, change):
        """doc = change(doc or None), atomically. Return None from `change` to leave the doc as it is."""
        self.db.execute("begin immediate")
        try:
            doc = change(self.get(kind, id))
            if doc is not None:
                self.db.execute("insert into docs values(?,?,?) on conflict(kind, id) do update set body=excluded.body",
                                (kind, id, json.dumps(doc)))
            self.db.execute("commit")
            return doc
        except BaseException:
            self.db.execute("rollback")
            raise

    def add(self, kind, prefix, doc):
        """Store a doc under the next free number: R1, R2, ... Returns it with its id."""
        self.db.execute("begin immediate")
        try:
            used = [int(i[len(prefix):]) for (i,) in self.db.execute("select id from docs where kind=?", (kind,))]
            doc = {"id": f"{prefix}{max(used, default=0) + 1}", **doc}
            self.db.execute("insert into docs values(?,?,?)", (kind, doc["id"], json.dumps(doc)))
            self.db.execute("commit")
            return doc
        except BaseException:
            self.db.execute("rollback")
            raise

    def delete(self, kind, id):
        self.db.execute("delete from docs where kind=? and id=?", (kind, id))

    def event(self, type, who=None, text="", feed=False, **body):
        """Append to the run's log. `feed` events also reach MAIN, through ext/overdrive-main.js."""
        cur = self.db.execute("insert into events(ts, type, who, text, feed, body) values(?,?,?,?,?,?)",
                              (now_iso(), type, who, text, int(feed), json.dumps(body)))
        return cur.lastrowid

    def events(self, after=0, feed=False, limit=-1):
        """Oldest first. With a limit, the newest `limit` of them."""
        rows = self.db.execute("select seq, ts, type, who, text, body from events where seq>? and feed>=? order by seq desc limit ?",
                               (after, int(feed), limit)).fetchall()
        return [{"seq": s, "ts": ts, "type": t, "who": w, "text": x, **json.loads(b)} for s, ts, t, w, x, b in reversed(rows)]

    def unread_feed(self):
        return self.events(after=self.get("cursor", "feed", {"seq": 0})["seq"], feed=True)

    def version(self):
        """Changes whenever another connection has written."""
        return self.db.execute("pragma data_version").fetchone()[0], self.db.total_changes
