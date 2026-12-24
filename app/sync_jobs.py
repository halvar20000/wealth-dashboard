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

from . import brokers, settings
from .banks import sync as banksync
from .db import get_conn, get_state

PROVIDERS = {"saxo": "Saxo", "kraken": "Kraken", "ibkr": "Interactive Brokers",
             "trading212": "Trading 212", "traderepublic": "Trade Republic"}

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


def connections(now: datetime | None = None) -> list[dict]:
    """Every connected account, bank and broker alike, graded as the
    overview grades the banks: when it last synced, and what is wrong.

    A broker has no consent that runs out on a date, so it is red for an
    error or two days of silence, and yellow for half a day of it.
    """
    now = now or datetime.now(timezone.utc)
    keep = ("account_id", "account", "last_sync_at", "days_left", "error", "status", "hint")
    out = [dict({k: h[k] for k in keep}, kind="bank", source=h["bank"],
                lapsed=h["hint"] == "expired") for h in banksync.health(now)]
    for l in brokers.links():
        last = banksync._parse_iso(l["last_sync_at"])
        age_h = (now - last).total_seconds() / 3600 if last else None
        if l["last_error"]:
            grade = ("red", "error")
        elif age_h is None:
            grade = ("red", "never")
        elif age_h >= 48:
            grade = ("red", "stale")
        elif age_h >= 12:
            grade = ("yellow", "old")
        else:
            grade = ("green", "ok")
        out.append({"account_id": l["account_id"], "account": l["account"],
                    "last_sync_at": l["last_sync_at"], "days_left": None,
                    "error": l["last_error"], "status": grade[0], "hint": grade[1],
                    "kind": "broker", "source": PROVIDERS.get(l["provider"], l["provider"]),
                    "lapsed": False})
    order = {"red": 0, "yellow": 1, "green": 2}
    out.sort(key=lambda c: (order[c["status"]], c["account"]))
    return out


def report() -> dict:
    """The whole sync card for a client without the page: the run, the
    connections behind it, and when the daily sync last ran and runs next."""
    cfg = settings.load()
    return {"run": status(), "connections": connections(),
            "auto": {"enabled": bool(cfg.get("auto_sync", True)),
                     "time": cfg.get("sync_time") or "12:00",
                     "last": get_state("last_auto_sync")}}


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
