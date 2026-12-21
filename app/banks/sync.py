"""Between the bank and the database.

`enablebanking.py` knows the protocol and nothing about this app.
`db.py` knows the tables and nothing about banks. This module is the only
place that knows both, which is what makes adding a second provider a
matter of writing one more client rather than touching the schema.
"""

from __future__ import annotations

from datetime import datetime, timezone

from .. import categories, settings
from ..db import get_conn
from . import enablebanking as eb

APP_ID_FILE = "enablebanking_app_id"
KEY_FILE = "enablebanking_private.key"


# ─── Credentials ─────────────────────────────────────────────────────

def credentials_present() -> bool:
    return ((settings.SECRETS_DIR / APP_ID_FILE).exists()
            and (settings.SECRETS_DIR / KEY_FILE).exists())


def save_credentials(app_id: str, private_key_pem: str) -> None:
    settings.ensure_dirs()
    app_id = (app_id or "").strip()
    if not app_id:
        raise ValueError("An Application ID is required.")
    pem = (private_key_pem or "").strip()
    if "BEGIN PUBLIC KEY" in pem or "BEGIN CERTIFICATE" in pem:
        raise ValueError(
            "That is the PUBLIC half — the file you uploaded to Enable "
            "Banking. You need the private one: if you chose 'Generate' when "
            "creating the application, it is the <application-id>.pem your "
            "browser downloaded.")
    if "PRIVATE KEY" not in pem:
        # Catching this here is worth a line: the same mistake made
        # silently produces a signature failure on every later call,
        # reported by the API as a generic 401 that names nothing.
        raise ValueError(
            "That does not look like a private key. Paste the whole file, "
            "including the -----BEGIN PRIVATE KEY----- line. If you pasted "
            "the .pem you uploaded to Enable Banking, that is the PUBLIC "
            "half — you need the other one.")

    (settings.SECRETS_DIR / APP_ID_FILE).write_text(app_id + "\n")
    key_path = settings.SECRETS_DIR / KEY_FILE
    key_path.write_text(pem + "\n")
    for p in (settings.SECRETS_DIR / APP_ID_FILE, key_path):
        try:
            p.chmod(0o600)
        except OSError:
            pass


def client() -> eb.Client:
    """A configured client, or a readable error saying what is missing."""
    app_id_path = settings.SECRETS_DIR / APP_ID_FILE
    if not app_id_path.exists():
        raise eb.EnableBankingError(
            "config", str(app_id_path), 0,
            "Enable Banking is not configured yet — add your Application ID "
            "and private key in Settings.")
    return eb.Client(app_id_path.read_text().strip(),
                     eb.load_private_key(settings.SECRETS_DIR / KEY_FILE))


# ─── Connect ─────────────────────────────────────────────────────────

def begin_connect(account_id: int, aspsp_name: str, aspsp_country: str) -> str:
    """Ask the bank for an authorisation URL and remember why.

    The state row is written BEFORE the user leaves. They come back to a
    brand-new request carrying nothing but ?code and ?state, so anything
    not written down first is gone.
    """
    cfg = settings.load()
    state = eb.new_state()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO auth_states (state, account_id, aspsp_name, aspsp_country) "
            "VALUES (?, ?, ?, ?)",
            (state, account_id, aspsp_name, aspsp_country))
    resp = client().start_auth(
        aspsp_name=aspsp_name, aspsp_country=aspsp_country,
        redirect_url=cfg["redirect_url"], state=state)
    url = resp.get("url")
    if not url:
        raise eb.EnableBankingError("POST", "/auth", 0,
                                    f"no authorisation URL in the response: {resp}")
    return url


def complete_connect(code: str, state: str) -> dict:
    """Exchange the code, then link the bank's accounts to ours.

    Returns {account_id, linked: [labels], session_id}.
    """
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM auth_states WHERE state = ?",
                           (state,)).fetchone()
        if row is None:
            # Either a stale bookmark, a second click on the callback, or
            # someone else's redirect. All three are refusals, not errors
            # to recover from by guessing which connection was meant.
            raise ValueError(
                "This authorisation is not one this app started, or it has "
                "already been used. Start the connection again.")
        pending = dict(row)
        conn.execute("DELETE FROM auth_states WHERE state = ?", (state,))

    session = client().create_session(code)
    session_id = session.get("session_id")
    accounts = session.get("accounts") or []
    if not accounts:
        raise ValueError(
            "The bank returned no accounts for that consent. This usually "
            "means no account was ticked on the bank's own consent screen.")

    linked = []
    valid_until = session.get("access", {}).get("valid_until")
    with get_conn() as conn:
        found = []
        for acct in accounts:
            uid = acct.get("uid") or acct.get("account_uid")
            if not uid:
                continue
            ident = (acct.get("identification_hash")
                     or acct.get("identification_hashes", [None])[0]
                     or uid)
            iban = (acct.get("account_id") or {}).get("iban")
            found.append({"uid": uid, "ident": ident, "iban": iban,
                          "label": eb.account_label(acct),
                          "currency": acct.get("currency")})

        # Each bank account goes to the account that is already its own,
        # wherever that is — not to the account the user happened to
        # start from. A bank lists a consent's accounts in its own order,
        # and DKB put the savings account first: "the first one goes on
        # the account I pressed Connect on" gave the current account the
        # savings account's IBAN and balance, created the current account
        # a second time, and left the real savings account without a
        # connection. Only a bank account that is nobody's yet may take
        # the chosen account — someone moving it to another bank, or
        # connecting it for the first time.
        placed: dict[int, int] = {}
        for i, b in enumerate(found):
            account_id = _own_account(conn, b["uid"], b["ident"], b["iban"])
            if account_id is not None and account_id not in placed.values():
                placed[i] = account_id
        target = pending["account_id"]
        if target is not None and target not in placed.values():
            for i in range(len(found)):
                if i not in placed:
                    placed[i] = target
                    break

        for i, b in enumerate(found):
            uid, ident, iban = b["uid"], b["ident"], b["iban"]
            target_id = placed.get(i)
            if target_id is None:
                cur = conn.execute(
                    "INSERT INTO accounts (name, type, currency) VALUES (?, ?, ?)",
                    (f"{pending['aspsp_name']} {b['label']}", "bank",
                     b["currency"] or settings.get("base_currency", "EUR")))
                target_id = int(cur.lastrowid)

            # The same bank account linked to some other account is a
            # leftover — of a renewal that went to the wrong place, say.
            # It goes, so one bank account syncs into one account.
            others = [dict(r) for r in conn.execute(
                "SELECT * FROM bank_links WHERE account_id != ? AND (account_uid = ? "
                "OR (iban IS NOT NULL AND iban = ?))", (target_id, uid, iban))]
            hashes = {ident} | {o["identification_hash"] for o in others
                                if o["identification_hash"]}
            for o in others:
                conn.execute("DELETE FROM bank_links WHERE id = ?", (o["id"],))

            existing = conn.execute("SELECT * FROM bank_links WHERE account_id = ? "
                                    "ORDER BY id DESC LIMIT 1", (target_id,)).fetchone()
            existing = dict(existing) if existing else None
            if existing:
                # A renewal, not a second connection. An account has one
                # link, and the link is the consent: a new session goes
                # on the row the history was synced through, so the
                # account page, the sync and the nightly job all find
                # one connection and it is the live one. Two links on
                # an account is how a bank account's every booking
                # arrives twice under two ids.
                if existing["iban"] and existing["iban"] == iban:
                    # The same bank account, whatever hash it carries
                    # today: its bookings are already on record under
                    # the old one, and a re-sync must find them there.
                    ident = existing["identification_hash"] or ident
                hashes.add(ident)
                conn.execute(
                    "UPDATE bank_links SET aspsp_name = ?, aspsp_country = ?, "
                    "session_id = ?, account_uid = ?, identification_hash = ?, "
                    "iban = ?, valid_until = ?, last_error = NULL WHERE id = ?",
                    (pending["aspsp_name"], pending["aspsp_country"], session_id,
                     uid, ident, iban, valid_until, existing["id"]))
                conn.execute("DELETE FROM bank_links WHERE account_id = ? AND id != ?",
                             (target_id, existing["id"]))
            else:
                conn.execute(
                    "INSERT INTO bank_links (account_id, provider, aspsp_name, "
                    "aspsp_country, session_id, account_uid, identification_hash, "
                    "iban, valid_until) VALUES (?, 'enablebanking', ?, ?, ?, ?, ?, ?, ?)",
                    (target_id, pending["aspsp_name"], pending["aspsp_country"],
                     session_id, uid, ident, iban, valid_until))
            # Bookings of this bank account that a wrong link put into
            # another account come home. The id carries the bank
            # account's hash, so nothing else can be caught by this.
            for h in hashes:
                conn.execute(
                    "UPDATE transactions SET account_id = ? WHERE account_id != ? "
                    "AND external_id LIKE ? ESCAPE '\\'",
                    (target_id, target_id, "eb:" + _like_escape(h) + ":%"))
            linked.append(b["label"])

    return {"account_id": pending["account_id"], "linked": linked,
            "session_id": session_id}


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _own_account(conn, uid: str, ident: str, iban: str | None) -> int | None:
    """The account a bank account from a fresh consent already belongs
    to, or None.

    By Enable Banking's uid first — the same session finished twice,
    from the callback and the paste page. Then by the IBAN or the hash
    the bank identifies it with. Where more than one account claims it
    — a renewal that once went wrong left the IBAN on two — the one
    holding its history wins: that is where its bookings are, so that
    is the account it is. And where no link names it any more, its
    history still does.
    """
    row = conn.execute("SELECT account_id FROM bank_links WHERE account_uid = ?",
                       (uid,)).fetchone()
    if row is not None:
        return int(row["account_id"])
    links = [dict(r) for r in conn.execute(
        "SELECT account_id, identification_hash FROM bank_links "
        "WHERE identification_hash = ? OR (iban IS NOT NULL AND iban = ?) "
        "ORDER BY id DESC", (ident, iban))]
    hashes = {ident} | {l["identification_hash"] for l in links if l["identification_hash"]}
    held: dict[int, int] = {}
    for h in hashes:
        for r in conn.execute(
                "SELECT account_id, COUNT(*) n FROM transactions "
                "WHERE external_id LIKE ? ESCAPE '\\' GROUP BY account_id",
                ("eb:" + _like_escape(h) + ":%",)):
            held[int(r["account_id"])] = held.get(int(r["account_id"]), 0) + int(r["n"])
    candidates = [int(l["account_id"]) for l in links]
    if held:
        return max(held, key=lambda a: (held[a], a in candidates))
    return candidates[0] if candidates else None


def disconnect(account_id: int) -> int:
    """Drop the bank connection(s) of an account; the account, its
    balances and its history stay. Returns how many links went.

    The consent at Enable Banking is ended too, as a courtesy and so
    that "disconnected" means what it says — best effort: a consent
    that has already expired, or a bank that will not answer, must not
    keep a link alive on this side.
    """
    with get_conn() as conn:
        links = [dict(r) for r in conn.execute(
            "SELECT id, session_id FROM bank_links WHERE account_id = ?", (account_id,))]
        conn.execute("DELETE FROM bank_links WHERE account_id = ?", (account_id,))
        # One consent usually covers several accounts — a current
        # account, its savings account, the children's. Ending it at the
        # bank would cut all of them off, so it is ended only when this
        # was the last account it served.
        shared = {r["session_id"] for r in conn.execute(
            "SELECT DISTINCT session_id FROM bank_links WHERE session_id IS NOT NULL")}
    for link in links:
        if link["session_id"] and link["session_id"] not in shared:
            try:
                client().delete_session(link["session_id"])
            except Exception:                       # noqa: BLE001
                pass
    return len(links)


# ─── Sync ────────────────────────────────────────────────────────────

def sync_link(link_id: int) -> dict:
    """Pull balance and transactions for one linked account."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT bl.*, a.currency AS account_currency, a.name AS account_name, "
            "a.ledger_until AS ledger_until "
            "FROM bank_links bl JOIN accounts a ON a.id = bl.account_id "
            "WHERE bl.id = ?", (link_id,)).fetchone()
    if row is None:
        raise ValueError(f"No such connection: {link_id}")
    link = dict(row)
    api = client()
    result = {"account": link["account_name"], "inserted": 0,
              "balance": None, "error": None}

    try:
        balance = eb.pick_balance(api.balances(link["account_uid"]))
        if balance:
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO balances (account_id, amount, currency, "
                    "balance_type, as_of) VALUES (?, ?, ?, ?, ?)",
                    (link["account_id"], balance["amount"],
                     balance["currency"] or link["account_currency"],
                     balance["balance_type"], balance["as_of"]))
            result["balance"] = balance

        rows = []
        for txn in api.all_transactions(link["account_uid"]):
            norm = eb.normalise_transaction(
                txn, link["identification_hash"] or link["account_uid"],
                default_currency=link["account_currency"])
            if norm:
                rows.append(norm)
        # The span already on record from elsewhere — see
        # accounts.ledger_until — is not booked a second time.
        if link.get("ledger_until"):
            rows = [r for r in rows if r["txn_date"] > link["ledger_until"]]

        with get_conn() as conn:
            removed = {r["external_id"] for r in conn.execute("SELECT external_id FROM removed_rows")}
            rows = [r for r in rows if r["external_id"] not in removed]
            for r in rows:
                # INSERT OR IGNORE against the unique index is the whole
                # deduplication strategy: a re-sync of an overlapping
                # window costs nothing and cannot double a balance.
                cur = conn.execute(
                    "INSERT OR IGNORE INTO transactions (account_id, txn_date, "
                    "description, counterparty, amount, currency, external_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (link["account_id"], r["txn_date"], r["description"],
                     r["counterparty"], r["amount"], r["currency"],
                     r["external_id"]))
                result["inserted"] += cur.rowcount
            conn.execute(
                "UPDATE bank_links SET last_sync_at = ?, last_error = NULL "
                "WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), link_id))
        # A row another road already booked — a move-in, a file — is
        # the same booking under another id: the bare copy goes, and
        # an account that was doubled once heals here. See ledger.py.
        if result["inserted"]:
            from .. import ledger
            result["inserted"] -= ledger.heal_twins(link["account_id"])
        # The user's rules apply to what arrives next, not only to what
        # was there when the rule was made — that is the promise on the
        # Categorize page, and this is where it is kept.
        if result["inserted"] > 0:
            categories.categorise_new(link["account_id"])
    except Exception as exc:                        # noqa: BLE001
        # The error is stored on the link, not raised into the page. A
        # consent that expired last night is the normal end of a
        # connection's life; the account must keep its history and say
        # what happened, not become an error screen.
        result["error"] = str(exc)
        with get_conn() as conn:
            conn.execute("UPDATE bank_links SET last_error = ? WHERE id = ?",
                         (str(exc)[:500], link_id))
    _announce(result)
    return result


def _announce(result: dict) -> None:
    """A webhook for whoever listens — see webhooks.py. Never lets a
    listener's trouble become the sync's."""
    try:
        from .. import webhooks
        webhooks.fire("sync.failed" if result.get("error") else "sync.completed",
                      {k: result.get(k) for k in ("account", "inserted", "balance", "error")})
    except Exception:                               # noqa: BLE001
        pass


def sync_all() -> list[dict]:
    """Every connected account, one after another. Each result carries
    its own error, so one bank refusing does not stop the next."""
    with get_conn() as conn:
        ids = [int(r["id"]) for r in conn.execute(
            "SELECT id FROM bank_links WHERE account_uid IS NOT NULL ORDER BY id")]
    return [sync_link(i) for i in ids]


def sync_due(now: datetime, cfg: dict, last_run: str | None) -> bool:
    """Whether the daily sync should run at `now`.

    Once a day at the configured time, and never twice on one day even
    if the clock is checked more often than once a minute. A day whose
    time slot was slept through — the machine was off at noon — is
    caught up the moment the app is next awake past that time, because
    "it runs at noon" must not mean "it does not run today".
    """
    if not cfg.get("auto_sync", True):
        return False
    hhmm = str(cfg.get("sync_time") or "12:00")
    try:
        hour, minute = (int(x) for x in hhmm.split(":", 1))
    except ValueError:
        hour, minute = 12, 0
    today = now.date().isoformat()
    if last_run and last_run[:10] >= today:
        return False
    return (now.hour, now.minute) >= (hour, minute)


def health(now: datetime | None = None) -> list[dict]:
    """Every connection, graded — so a consent that lapsed last night is
    noticed on the overview and not weeks later in a total that stopped
    moving. Worst thing wins: an expired session beats a fresh sync.

        red     expired, never synced, or silent for two days
        yellow  expires within two weeks, or a day without a sync
        green   otherwise
    """
    now = now or datetime.now(timezone.utc)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT bl.id, bl.account_id, bl.aspsp_name, bl.aspsp_country, bl.session_id, bl.last_sync_at, "
            "       bl.valid_until, bl.last_error, a.name AS account "
            "  FROM bank_links bl JOIN accounts a ON a.id = bl.account_id "
            " WHERE bl.account_uid IS NOT NULL ORDER BY a.name").fetchall()
    out = []
    for r in rows:
        days_left = days_until_expiry(r["valid_until"])
        last = _parse_iso(r["last_sync_at"])
        age_h = (now - last).total_seconds() / 3600 if last else None
        if (days_left is not None and days_left < 0) or consent_lapsed(r["last_error"]):
            status, hint = "red", "expired"
        elif last is None:
            status, hint = "red", "never"
        elif r["last_error"]:
            status, hint = "red", "error"
        elif age_h >= 48:
            status, hint = "red", "stale"
        elif days_left is not None and days_left < 14:
            status, hint = "yellow", "expiring"
        elif age_h >= 12:
            status, hint = "yellow", "old"
        else:
            status, hint = "green", "ok"
        out.append({"link_id": r["id"], "account_id": r["account_id"],
                    "account": r["account"], "bank": r["aspsp_name"],
                    "country": r["aspsp_country"], "session_id": r["session_id"],
                    "last_sync_at": r["last_sync_at"], "hours_ago": age_h,
                    "days_left": days_left, "error": r["last_error"],
                    "status": status, "hint": hint})
    order = {"red": 0, "yellow": 1, "green": 2}
    out.sort(key=lambda c: (order[c["status"]], c["account"]))
    return out


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def sync_account(account_id: int) -> dict | None:
    """Sync whichever link belongs to this account, if any."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM bank_links WHERE account_id = ? LIMIT 1",
            (account_id,)).fetchone()
    return sync_link(int(row["id"])) if row else None


# What Enable Banking and the banks say when the consent behind a
# session is over — run out, ended at the bank, or ended early by the
# bank itself. DKB closes a session before its valid_until at times, so
# the date alone does not tell.
_LAPSED = ("closed_session", "expired_session", "revoked_session",
           "session is closed", "session is expired", "session expired",
           "session has expired", "consent expired", "consent has expired",
           "expired_consent", "consent_expired", "consent is no longer valid")


def consent_lapsed(error: str | None) -> bool:
    """Whether a sync error means "connect again" — the one failure the
    user can fix, and in one click — rather than something to read."""
    text = (error or "").lower()
    return any(m in text for m in _LAPSED)


def reconnect_needed() -> list[dict]:
    """The connections whose consent is over, one per consent: a single
    new consent at the bank covers every account the old one served, so
    one button per consent is all there is to press."""
    groups: dict = {}
    for h in health():
        if h["hint"] != "expired":
            continue
        key = h["session_id"] or (h["bank"], h["country"], h["account_id"])
        if key in groups:
            groups[key]["accounts"].append(h["account"])
        else:
            groups[key] = dict(h, accounts=[h["account"]])
    return list(groups.values())


def check_sessions() -> list[dict]:
    """Ask Enable Banking how every consent in use stands, write what it
    says onto the links, and return those that need connecting again.

    Part of Settings → Test: the credentials can be fine while every
    consent behind them is over, and "Working" over a dashboard that
    has not synced in a week is the wrong answer.
    """
    with get_conn() as conn:
        sessions = [r["session_id"] for r in conn.execute(
            "SELECT DISTINCT session_id FROM bank_links "
            "WHERE session_id IS NOT NULL AND account_uid IS NOT NULL")]
    api = client()
    for sid in sessions:
        try:
            status = str((api.session(sid) or {}).get("status") or "").upper()
        except eb.EnableBankingError as exc:
            if not (consent_lapsed(str(exc)) or exc.status == 404):
                continue
            status, note = "CLOSED", str(exc)
        else:
            if not status or status == "AUTHORIZED":
                continue
            note = f"{status}_SESSION: the consent is no longer valid (status {status})"
        with get_conn() as conn:
            conn.execute("UPDATE bank_links SET last_error = ? WHERE session_id = ?",
                         (note[:500], sid))
    return reconnect_needed()


def days_until_expiry(valid_until: str | None) -> int | None:
    if not valid_until:
        return None
    try:
        when = datetime.fromisoformat(str(valid_until).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).days
