"""已核验的原生 115 宿主合同及只读守卫。"""
from hashlib import sha256
from inspect import signature
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from .native_authorization import inspect_authorization, stop_reason


USER = "/open/user/info"
LIST = "/open/ufile/files"
DETAIL = "/open/folder/get_info"
# Every profile pins the same six files as r2. Application/storage differs
# between the official v3.3.0 tag and the verified Docker release snapshot.
NATIVE_HASHES = {
    "v3.3.0": (
        "85e2da276114132820a2415d16c7f57db7b9eb0022d76b7a5ad53f7235e5c7f8",
        "226d12542006ceb12de0dc1c66e1569edbd569947096a342deab3460d4279f52",
    ),
    "v3.3.2": (
        "0e2fd440161f99ad93405b09c5c90e0cc7609c4a7712f06bd3d846d181af825d",
        "cd6de9316cab07a2779e1f0c9aae19e91f626978384513309a5b5076542fd70c",
    ),
}
TAG_STORAGE = "d5f2fb052afb8d8f3f34c01e93503f0fdf4d9cc4204bcdc6fafa5eab72b0c1c9"
PROFILES = {
    "v3.3.0": {
        "3b36a1cabc9c3095092984f571bd39288be0cb39": "3f797189078d9ad520f82b1206e0cae3fde83345487d09da6cc594c5f7786b35",
        "39e6617a975078f17c1ab649cc6afdd6235f9e72": TAG_STORAGE,
    },
    "v3.3.2": {"f94db6ee8dc273ae8246083964e9017867e9b3ec": TAG_STORAGE},
}
SHARED = {
    "modules/filemanager/storages/__init__.py": "e500a2e99df8f398fea699bef47137d57c49db4bc2fc737e9f09924ae4c9bc39",
    "modules/filemanager/storages/session.py": "494ee6af00021e92b5ec7aaca860421dbc356c79ee4118c3a85908028f05fb01",
    "foundation/singleton.py": "4be52e2fbe65b77849e5e33bc68c94ce7c4d2d72cb8f19f4bb9cabc21c5fe8ea",
}
NATIVE_MODULE = "app.modules.filemanager.storages.u115"


class ProbeStop(ValueError):
    """仅包含固定原因码。"""


class Unsupported(ProbeStop):
    """仅允许选择公开适配器，不表示增强扫描成功。"""

    def __init__(self, reason, diagnostic=None):
        super().__init__(reason)
        self.diagnostic = diagnostic


def require(condition, reason):
    if not condition:
        raise ProbeStop(reason)


def number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,24}", value):
        return int(value)
    raise ProbeStop("invalid_numeric_field")


def digest(value):
    if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{40}", value):
        return value.lower()
    return None


def module_name(path):
    name = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
    return "app." + name


def snapshot_paths():
    return {name: vars(module).get("__file__") for name, module in tuple(sys.modules.items())
            if name.startswith("app.") and module is not None}


def build_diagnostic(version, app_path, loaded=None):
    """Report only fixed module names, hashes, stages and independent source profiles."""
    if version not in PROFILES:
        return {"stage": "version", "reason": "unsupported_host_version",
                "runtime_version": "unsupported", "checks": []}

    native, http = NATIVE_HASHES[version]
    files = SHARED | {"application/storage.py": None,
                      "modules/filemanager/storages/u115.py": native, "adapters/network/http.py": http}
    revisions = PROFILES[version]
    matching = set(revisions)
    entries = []
    first_failure = None
    for path, fixed in files.items():
        name = module_name(path)
        is_loaded = name in loaded if loaded is not None else None
        entry = {"module": name, "module_loaded": is_loaded, "stage": "file_hash",
                 "expected": {rev: fixed or value for rev, value in revisions.items()}, "actual_sha256": None}
        try:
            file = (app_path / path).resolve(strict=True)
            relative_to_root = file.is_relative_to(app_path.resolve(strict=True))
            if not relative_to_root:
                entry.update(stage="file_path", reason="host_source_outside_root")
            else:
                entry["actual_sha256"] = sha256(file.read_bytes()).hexdigest()
        except FileNotFoundError:
            entry.update(stage="file_read", reason="host_source_missing")
        except (OSError, RuntimeError, ValueError):
            entry.update(stage="file_read", reason="host_source_unreadable")

        if "reason" not in entry and loaded is not None:
            if not is_loaded:
                entry.update(stage="module_lookup", reason="host_module_unloaded")
            elif not isinstance(loaded[name], str) or not loaded[name]:
                entry.update(stage="module_path", reason="host_module_path_unavailable")
            else:
                try:
                    if Path(loaded[name]).resolve(strict=True) != file:
                        entry.update(stage="module_path", reason="host_module_path_mismatch")
                except (OSError, RuntimeError, ValueError):
                    entry.update(stage="module_path", reason="host_module_path_unavailable")

        candidates = {rev for rev, digest_value in entry["expected"].items()
                      if digest_value == entry["actual_sha256"]}
        matching.intersection_update(candidates)
        entry.setdefault("reason", "match" if candidates else "host_fingerprint_mismatch")
        if entry["reason"] != "match" and first_failure is None:
            first_failure = entry
        entries.append(entry)

    reason = first_failure["reason"] if first_failure else "match" if matching else "host_profile_mismatch"
    stage = first_failure["stage"] if first_failure else "profile"
    return {"stage": stage, "reason": reason, "runtime_version": version, "checks": entries,
            "matched_source_revisions": sorted(matching) if reason == "match" else []}


def trust_build(version, app_path, loaded=None):
    diagnostic = build_diagnostic(version, app_path, loaded)
    if diagnostic["reason"] != "match":
        raise Unsupported(diagnostic["reason"], diagnostic)
    return diagnostic


def host_contract():
    try:
        from version import APP_VERSION
        import app
    except ImportError:
        raise Unsupported("host_version_module_unavailable", {"stage": "module_lookup", "module": "version",
                                                             "module_loaded": "version" in sys.modules}) from None

    loaded = snapshot_paths()
    try:
        app_path = Path(app.__file__).resolve(strict=True).parent
    except (OSError, RuntimeError, TypeError, ValueError):
        raise Unsupported("host_app_path_unavailable", {"stage": "module_path", "module": "app",
                                                         "module_loaded": True}) from None
    diagnostic = trust_build(APP_VERSION, app_path, loaded)
    native = sys.modules.get(NATIVE_MODULE)
    if native is None or not hasattr(native, "U115Pan") or not hasattr(native, "NoCheckInException"):
        raise Unsupported("host_u115_symbols_unavailable", {"stage": "module_symbols",
                                                             "module": NATIVE_MODULE,
                                                             "module_loaded": native is not None})
    from app.application.storage import StorageHelper, StorageSnapshot

    return SimpleNamespace(
        version=APP_VERSION, app_path=app_path, client_type=native.U115Pan,
        configurations=lambda: StorageSnapshot(StorageHelper.get_storagies()).to_payload(),
        no_auth=native.NoCheckInException, diagnostic=diagnostic,
    )


def resolve_client(host, storage):
    snapshot = host.configurations()
    if (not storage or storage == "u115" or snapshot["references"].get(storage) != storage
            or snapshot["types"].get(storage) != "u115"):
        raise Unsupported("exact_storage_id_unavailable")
    registry = getattr(host.client_type, "get_existing_instance", None)
    if not callable(registry):
        raise Unsupported("registry_unavailable")
    # FileManager constructs the canonical exact key positionally. Never call U115Pan().
    client = registry(storage)
    if (type(client) is not host.client_type or client.storage != storage
            or client.bound_storage_id != storage or not callable(getattr(client, "_request_api", None))):
        raise Unsupported("existing_exact_client_unavailable")
    return client


def client_preflight(host, storage):
    evidence = {"exact_configured": None, "instance_present": None, "instance_type": "not_checked",
                "binding_matches": None, "request_method_compatible": None,
                "authorization": "not_checked", "authorization_basis": "client_dependency",
                "token_lock": "unknown", "cooldown": "unknown", "credential_validity": "not_checked_offline"}
    try:
        snapshot = host.configurations()
        evidence["exact_configured"] = (storage != "u115" and snapshot["references"].get(storage) == storage
                                        and snapshot["types"].get(storage) == "u115")
        if not evidence["exact_configured"]:
            return evidence, "exact_storage_id_unavailable"
        client = host.client_type.get_existing_instance(storage)
        evidence["instance_present"] = client is not None
        if client is None:
            return evidence, "existing_exact_client_unavailable"
        evidence["instance_type"] = "U115Pan" if type(client) is host.client_type else "unexpected"
        if evidence["instance_type"] != "U115Pan":
            return evidence, "unexpected_client_type"
        evidence["binding_matches"] = client.storage == storage and client.bound_storage_id == storage
        try:
            if sys.version_info >= (3, 14):
                from annotationlib import Format
                sig = signature(client._request_api, annotation_format=Format.STRING)
            else:
                sig = signature(client._request_api, eval_str=False)
            sig.bind("GET", USER, result_key=None, params=None, retry_limit=0,
                     no_error_log=True, allow_redirects=False, timeout=(2, 4))
            evidence["request_method_compatible"] = all(name in sig.parameters for name in
                                                         ("method", "endpoint", "result_key"))
        except (AttributeError, TypeError, ValueError):
            evidence["request_method_compatible"] = False
        if not evidence["binding_matches"]:
            return evidence, "configuration_scope_mismatch"
        evidence.update(inspect_authorization(host, storage, client))
        # Structural state alone cannot establish that the credential works.
        # Use one bounded, read-only identity request through MoviePilot's
        # existing adapter. The response is discarded and never exposed.
        if evidence.get("authorization") == "idle":
            try:
                result = client._request_api(
                    "GET", USER, result_key="data", params=None, retry_limit=0,
                    no_error_log=True, allow_redirects=False, timeout=(2, 4),
                )
                if isinstance(result, dict) and result:
                    evidence["credential_validity"] = "verified_readonly_identity"
                    evidence["account_identity"] = "confirmed"
                else:
                    evidence["credential_validity"] = "invalid_identity_response"
            except host.no_auth:
                evidence["credential_validity"] = "authorization_required"
            except Exception:
                evidence["credential_validity"] = "identity_request_failed"
        if not evidence["request_method_compatible"]:
            return evidence, "host_request_signature_mismatch"
        return evidence, stop_reason(evidence)
    except Exception:
        return evidence, "host_state_unavailable"
