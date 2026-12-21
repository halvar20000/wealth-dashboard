"""The "Sync all accounts now" button, as a job the page can watch.

The Settings button used to sync every bank and broker inside the form
post, so the only sign of life for a minute or more was the browser's
own loading bar. Now the button starts this job on a thread and the
page polls `status()`: a progress bar, and one line per account —
waiting, syncing, how many new bookings, or what went wrong, with the
button to connect again when it is the bank consent that is over.

One run at a time. A second press while one runs joins it rather than
starting another, so two tabs cannot sync the same account twice over.
The state lives in memory: it is about the run in progress and the one
just finished, and a restart ends both anyway.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone

from . import brokers
from .banks import sync as banksync
from .db import get_conn

_lock = threading.Lock()
_state: dict = {"running": False, "items": [], "started_at": None, "finished_at": None}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _plan() -> list[dict]:
    """Every account a run will touch, in the order it touches them."""
    with get_conn() as conn:
        banks = [dict(r) for r in conn.execute(
            "SELECT bl.id, bl.account_id, a.name AS account, bl.aspsp_name, bl.aspsp_country "
            "FROM bank_links bl JOIN accounts a ON a.id = bl.account_id "
            "WHERE bl.account_uid IS NOT NULL ORDER BY bl.id")]
    items = [{"kind": "bank", "link_id": b["id"], "account_id": b["account_id"],
              "account": b["account"], "source": b["aspsp_name"],
              "country": b["aspsp_country"]} for b in banks]
    items += [{"kind": "broker", "link": l, "account_id": l["account_id"],
               "account": l["account"], "source": l["provider"], "country": None}
              for l in brokers.links()]
    for it in items:
        it.update(status="pending", inserted=0, error=None, lapsed=False)
    return items


def status() -> dict:
    """What the page shows. A copy, without the internals."""
    with _lock:
        items = [{k: v for k, v in it.items() if k not in ("link", "link_id")}
                 for it in _state["items"]]
        snap = dict(_state, items=items)
    snap["total"] = len(items)
    snap["done"] = sum(1 for it in items if it["status"] in ("ok", "error"))
    snap["failed"] = sum(1 for it in items if it["status"] == "error")
    snap["inserted"] = sum(it["inserted"] or 0 for it in items)
    return snap


def is_running() -> bool:
    with _lock:
        return bool(_state["running"])


def start(background: bool = True) -> bool:
    """Start a run. False if one is already going — the caller shows
    that one instead."""
    with _lock:
        if _state["running"]:
            return False
        _state.update(running=True, items=_plan(), started_at=_now(), finished_at=None)
    if background:
        threading.Thread(target=_run, name="sync-all", daemon=True).start()
    else:
        _run()
    return True


def _set(item: dict, **changes) -> None:
    with _lock:
        item.update(changes)


def _run() -> None:
    try:
        for item in list(_state["items"]):
            _set(item, status="running")
            try:
                if item["kind"] == "bank":
                    result = banksync.sync_link(item["link_id"])
                else:
                    result = brokers.sync_link(item["link"])
            except Exception as exc:                # noqa: BLE001
                result = {"inserted": 0, "error": str(exc)}
            error = result.get("error")
            _set(item, status="error" if error else "ok",
                 inserted=result.get("inserted") or 0, error=error,
                 lapsed=item["kind"] == "bank" and banksync.consent_lapsed(error))
    finally:
        with _lock:
            _state.update(running=False, finished_at=_now())
