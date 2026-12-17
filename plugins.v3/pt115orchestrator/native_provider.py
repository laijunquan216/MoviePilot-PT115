"""复用已有宿主客户端。每页在同一授权上下文内双向核对账号。"""
from hashlib import sha256
from pathlib import Path, PurePosixPath
from time import monotonic

from .cloud_index import Item, bounded_int
from .cloud_scan import CoverageError, NativeReceipt, PAGE_SIZE, Page
from .native_authorization import inspect_authorization, stop_reason
from .native_host import DETAIL, LIST, USER, ProbeStop, Unsupported, client_preflight, digest, host_contract, number, require, resolve_client


LIST_SOURCE = "host_u115_open_list"
DETAIL_SOURCE = "host_u115_open_detail"


class NativeReader:
    def __init__(self, rpm, stopping, factory=host_contract, initialize=None):
        self.interval = 60 / rpm
        self.stopping = stopping
        self.factory = factory
        self.initialize = initialize or initialize_through_host
        self.initialized_at = {}
        self.next_request = 0.0
        self.calls = 0
        self.backoff_until = 0.0

    def warm(self, host, storage, path):
        # The public strict lookup creates the canonical instance in FileManager. The
        # default host HTTP retry limit is three; charge four request slots in advance.
        now = monotonic()
        require(path is not None and now >= self.initialized_at.get(storage, 0),
                "existing_exact_client_unavailable")
        for client in host.client_type.get_existing_instances():
            if client.bound_storage_id == storage or (
                client.storage == "u115" and host.configurations()["references"].get("u115") == storage
            ):
                reason = stop_reason(inspect_authorization(host, storage, client))
                require(reason is None, reason)
        if self.stopping.wait(max(0, self.next_request - now)):
            raise ProbeStop("scan_interrupted")
        self.initialized_at[storage] = monotonic() + 600
        # Budget charge, rather than a count of the actual provider requests for this call.
        self.next_request = monotonic() + 4 * self.interval
        try:
            self.initialize(storage, path)
        except Exception:
            raise ProbeStop("public_initialization_unavailable") from None

    def session(self, storage, warm_path=None):
        require(monotonic() >= self.backoff_until, "native_budget_backoff")
        host = self.factory()
        _, reason = client_preflight(host, storage)
        if reason == "existing_exact_client_unavailable" and warm_path is not None:
            self.warm(host, storage, warm_path)
            _, reason = client_preflight(host, storage)
        require(reason is None, reason)
        return NativeSession(self, host, storage, resolve_client(host, storage))

    def __call__(self, job):
        started = self.calls
        try:
            storage = job["storage"]
            cid = number(job["provider_id"])
            offset = number(job["cursor"] or "0")
            session = self.session(storage, warm_path=job["root_path"])
            return self.read_page(session, job, cid, offset)
        except (ProbeStop, KeyError, TypeError) as error:
            reason = str(error) if isinstance(error, ProbeStop) else "native_response_invalid"
            raise CoverageError(reason, native_calls=self.calls - started, retry=reason in {
                "existing_exact_client_unavailable", "public_initialization_unavailable", "host_u115_symbols_unavailable",
                "host_authorization_or_refresh_busy", "host_authorization_in_progress", "host_cooldown",
                "host_request_rejected_or_unavailable", "host_request_exception",
                "authorization_revision_changed", "client_changed", "native_budget_backoff",
            }) from None

    @staticmethod
    def read_page(session, job, cid, offset):
        before = session.calls
        account = session.account()
        fingerprint = sha256(f"u115:account:{account}".encode()).hexdigest()
        require(not job["account_fingerprint"] or job["account_fingerprint"] == fingerprint,
                "provider_account_changed")
        if offset == 0 or getattr(session, "verify_each_page", False):
            session.check_directory(cid, job["path"])
        limit = PAGE_SIZE
        body = session.get(LIST, params={"cid": cid, "offset": offset, "limit": limit,
                                         "cur": 1, "show_dir": 1, "record_open_time": 0,
                                         "o": "file_name", "asc": 1})
        require(number(body.get("cid")) == cid, "directory_identity_changed")
        require(number(body.get("offset")) == offset and number(body.get("limit")) == limit,
                "native_page_parameters")
        total = number(body.get("count"))
        rows = body.get("data")
        require(offset <= total < 2**63 and isinstance(rows, list)
                and len(rows) == min(limit, total - offset), "native_page_length")
        end = offset + len(rows)
        terminal = end == total
        if terminal and rows:
            tail = session.get(LIST, params={"cid": cid, "offset": end, "limit": limit, "cur": 1,
                                             "show_dir": 1, "record_open_time": 0,
                                             "o": "file_name", "asc": 1})
            require(number(tail.get("cid")) == cid and number(tail.get("offset")) == end
                    and number(tail.get("limit")) == limit and number(tail.get("count")) == total
                    and tail.get("data") == [], "native_terminal_unconfirmed")
        if terminal and offset:
            session.check_directory(cid, job["path"])
        require(session.account() == account, "provider_account_changed")
        items = tuple(project(row, cid, job["path"]) for row in rows)
        return Page(items, None if terminal else str(end), None, total, False, str(account),
                    NativeReceipt(offset, limit, total, terminal), session.calls - before)

    def detail(self, row, expected_fingerprint):
        session = self.session(row["storage"])
        account = session.account()
        require(sha256(f"u115:account:{account}".encode()).hexdigest() == expected_fingerprint,
                "provider_account_changed")
        value = session.get(DETAIL, params={"file_id": number(row["provider_id"])}).get("data")
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        require(isinstance(value, dict), "native_detail_invalid")
        ancestors = value.get("paths")
        require(isinstance(ancestors, list) and bool(ancestors) and isinstance(ancestors[-1], dict),
                "detail_parent_unconfirmed")
        known = row["pickcode"]
        require(str(value.get("file_category")) == "1"
                and number(value.get("file_id")) == number(row["provider_id"])
                and number(ancestors[-1].get("file_id")) == number(row["parent_provider_id"])
                and number(value.get("size_byte")) == row["size"]
                and value.get("file_name") == PurePosixPath(row["path"]).name
                and (known is None or value.get("pick_code") == known), "native_detail_identity_mismatch")
        require(session.account() == account, "provider_account_changed")
        return digest(value.get("sha1"))


class NativeSession:
    def __init__(self, reader, host, storage, client):
        self.reader, self.host, self.storage, self.client = reader, host, storage, client
        self.calls = 0
        self.marker = self.current_marker()

    def current_marker(self):
        own = self.client._configuration_session
        require(own is None or own.storage_id == self.storage, "configuration_scope_mismatch")
        sessions = {session for instance in self.host.client_type.get_existing_instances()
                    if (session := getattr(instance, "_configuration_session", None)) is not None
                    and session.storage_id == self.storage}
        require(len(sessions) <= 1, "configuration_scope_mismatch")
        session = next(iter(sessions), None)
        return (session, session.authorization_revision) if session is not None else None

    def check(self):
        try:
            require(resolve_client(self.host, self.storage) is self.client, "client_changed")
        except Unsupported:
            raise ProbeStop("client_changed") from None
        reason = stop_reason(inspect_authorization(self.host, self.storage, self.client))
        require(reason is None, reason)
        require(self.marker is None or self.current_marker() == self.marker, "authorization_revision_changed")

    def get(self, endpoint, *, params=None, data=None):
        require(endpoint in (USER, LIST, DETAIL) and (data is None or endpoint == DETAIL),
                "native_endpoint_not_allowed")
        if self.reader.stopping.wait(max(0, self.reader.next_request - monotonic())):
            raise ProbeStop("scan_interrupted")
        self.check()
        self.before_request()
        self.reader.next_request = monotonic() + self.reader.interval
        self.reader.calls += 1
        self.calls += 1
        options = {"data": data} if data is not None else {"params": params}
        try:
            body = self.client._request_api("POST" if data is not None else "GET", endpoint, result_key=None,
                                            retry_limit=0, no_error_log=True, allow_redirects=False, timeout=(2, 4),
                                            **options)
        except self.host.no_auth:
            raise ProbeStop("host_authorization_unavailable") from None
        except Exception:
            raise ProbeStop("host_request_exception") from None
        if self.marker is None:
            marker = self.current_marker()
            require(marker is not None and marker[1] == 0, "authorization_revision_changed")
            self.marker = marker
        self.check()
        if body is None:
            self.reader.backoff_until = monotonic() + 60
            raise ProbeStop("host_request_rejected_or_unavailable")
        require(isinstance(body, dict) and type(body.get("code")) is int and body["code"] == 0
                and body.get("state") is True, "open_response_invalid")
        return body

    def before_request(self):
        pass

    def check_directory(self, cid, path):
        target = self.get(DETAIL, data={"path": path}).get("data")
        require(isinstance(target, dict) and str(target.get("file_category")) == "0"
                and number(target.get("file_id")) == cid, "directory_identity_changed")

    def account(self):
        data = self.get(USER).get("data")
        require(isinstance(data, dict), "account_payload_missing")
        uid = number(data.get("user_id"))
        require(uid > 0, "account_unconfirmed")
        return uid


def project(row, cid, path):
    require(isinstance(row, dict) and str(row.get("fc")) in {"0", "1"}
            and number(row.get("pid")) == cid, "invalid_provider_entry")
    file = str(row["fc"]) == "1"
    name = row.get("fn")
    require(isinstance(name, str) and name not in {"", ".", ".."} and "/" not in name
            and not any(ord(ch) < 32 for ch in name) and len(name) <= 1024, "invalid_provider_entry")
    sha = digest(row.get("sha1")) if file else None
    modified = row.get("upt")
    return Item(str(number(row.get("fid"))), str(cid), "file" if file else "dir",
                str(PurePosixPath(path) / name), bounded_int(number(row["fs"])) if file and row.get("fs") is not None else None,
                bounded_int(number(modified) * 1000) if modified is not None else None,
                sha, row.get("pc"), LIST_SOURCE if sha else None)


def initialize_through_host(storage, path):
    from app.chain.storage import StorageChain
    # Public read-only metadata entry point. The enhanced reader independently verifies
    # all directory/account evidence before the first page can reach SQLite.
    StorageChain().get_file_item_strict(storage, Path(path))
