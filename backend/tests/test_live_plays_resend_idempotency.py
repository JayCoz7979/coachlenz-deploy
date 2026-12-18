"""Phase 3 — acceptance 7a (server side): a reconnect flush that re-sends plays already on
the server writes NO duplicate rows, preserves log order, and still reports the re-sent uids
as synced so the client stops queuing them. This is the mid-flush-interrupted-and-retried
guarantee at the POST /live/plays endpoint (the client half is in frontend/tests/sync.test.ts).

Runs in the fast gate (no DB, no network): add_plays is driven directly with a stateful stub
DB that accumulates written Events and returns them on the next existing-rows query.
"""
import asyncio
from types import SimpleNamespace

from backend.routers import live_game


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _StatefulDB:
    """Holds written Events across calls so the second flush sees the first flush's rows."""
    def __init__(self):
        self.events = []

    async def execute(self, *_a, **_k):
        # add_plays queries existing rows BEFORE add_all, so this returns only prior events.
        return _Result(list(self.events))

    def add(self, o):
        self.events.append(o)

    def add_all(self, objs):
        self.events.extend(objs)

    async def commit(self):
        pass

    async def flush(self):
        pass

    async def refresh(self, o, *_a, **_k):
        if getattr(o, "id", None) is None:
            o.id = f"ev{self.events.index(o)}"


def _entry(uid, play_type="Run"):
    return live_game.PlayEntry(possession="us", play_type=play_type, client_uid=uid)


def test_resend_of_present_plays_writes_no_duplicates_and_still_acks(monkeypatch):
    game = SimpleNamespace(id="00000000-0000-0000-0000-0000000000dd", organization_id="o1")

    async def _load(db, sid, org_id):
        return game

    async def _absorb(db, g, plays):
        return None

    monkeypatch.setattr(live_game, "_load_session", _load)
    monkeypatch.setattr(live_game, "_absorb_new_jerseys", _absorb)

    user = SimpleNamespace(id="u1", organization_id="o1")
    db = _StatefulDB()

    # First flush: three queued plays, in order.
    out1 = asyncio.run(live_game.add_plays(
        live_game.PlaysBatch(session_id=str(game.id), plays=[_entry("a"), _entry("b"), _entry("c")]),
        user=user, _org=None, db=db,
    ))
    assert out1["plays_written"] == 3
    assert sorted(out1["synced_uids"]) == ["a", "b", "c"]
    assert len(db.events) == 3

    # The ack for b and c was lost, so the client retries b and c and also sends a new play d.
    # The server must write ONLY d, skip b and c as duplicates, and still return b and c as
    # synced so the client clears them from its queue.
    out2 = asyncio.run(live_game.add_plays(
        live_game.PlaysBatch(session_id=str(game.id), plays=[_entry("b"), _entry("c"), _entry("d")]),
        user=user, _org=None, db=db,
    ))
    assert out2["plays_written"] == 1
    assert out2["skipped_duplicates"] == 2
    assert sorted(out2["synced_uids"]) == ["b", "c", "d"]

    # Exactly four rows persisted, one per uid, in log order — no duplicates from the retry.
    uids = [(e.extra_data or {}).get("client_uid") for e in db.events]
    assert uids == ["a", "b", "c", "d"]
    assert len(uids) == len(set(uids))
