"""只观察已核验 MoviePilot 版本的授权状态，不读凭据字段。"""
from time import time


def lock_state(lock):
    locked = getattr(lock, "locked", None)
    if not callable(locked):
        return "unknown"
    state = locked()
    return "locked" if state is True else "unlocked" if state is False else "unknown"


def inspect_authorization(host, storage, client):
    """检查精确实例及可能与它共用同一授权协调器的旧别名。"""
    instances = host.client_type.get_existing_instances()
    if client not in instances:
        return {"authorization": "unknown", "authorization_basis": "canonical_instance_missing"}
    primary = host.configurations()["references"].get("u115")
    result = {"authorization": "idle", "authorization_basis": "no_pending_exchange",
              "token_lock": lock_state(getattr(client, "_token_lock", None)),
              "cooldown": "unknown", "credential_validity": "not_checked_offline",
              "host_limiter_present": callable(getattr(getattr(client, "_api_limiter", None), "acquire", None))}
    until = getattr(client, "_limit_until", None)
    if type(until) in (float, int):
        result["cooldown"] = "active" if until > time() else "inactive"
    stale = False
    for instance in instances:
        captured = getattr(instance, "_authorization", False)
        session = getattr(instance, "_configuration_session", None)
        capture_shape = (type(captured) is tuple and len(captured) == 3
                         and type(captured[1]) is int and type(captured[2]) is bool)
        capture_session = captured[0] if capture_shape else None
        captured_scope = getattr(capture_session, "storage_id", None)
        if not (instance is client or instance.bound_storage_id == storage
                or captured_scope == storage or instance.storage == "u115" and primary == storage):
            continue
        token = lock_state(getattr(instance, "_token_lock", None))
        configuration = lock_state(getattr(instance, "_configuration_lock", None))
        scope_lock = (lock_state(getattr(session, "lock", None)) if session is not None
                      and getattr(session, "storage_id", None) == storage else "unlocked")
        if "unknown" in (token, configuration, scope_lock):
            return result | {"authorization": "unknown", "authorization_basis": "lock_state_unavailable"}
        if token == "locked":
            return result | {"authorization": "busy", "authorization_basis": "host_token_lock_held"}
        if "locked" in (configuration, scope_lock):
            return result | {"authorization": "busy", "authorization_basis": "host_configuration_or_scope_locked"}
        # Read only the shape and truthiness, never the challenge or credential values.
        challenge = getattr(instance, "_auth_state", None)
        if type(challenge) is not dict or captured is not None and not capture_shape:
            return result | {"authorization": "unknown", "authorization_basis": "unexpected_authorization_state"}
        if captured is None:
            if challenge:
                return result | {"authorization": "unknown", "authorization_basis": "challenge_without_capture"}
            continue
        revision = getattr(capture_session, "authorization_revision", None)
        if type(revision) is not int or not isinstance(captured_scope, str):
            return result | {"authorization": "unknown", "authorization_basis": "invalid_capture_scope"}
        if (instance is client and captured_scope != storage) or captured[1] > revision:
            return result | {"authorization": "unknown", "authorization_basis": "invalid_capture_scope"}
        if captured_scope != storage or captured[1] < revision:
            stale = True
            continue
        if session is not capture_session:
            return result | {"authorization": "unknown", "authorization_basis": "capture_session_mismatch"}
        if not challenge:
            stale = True
            continue
        keys = challenge.keys()
        if keys == {"state"}:
            return result | {"authorization": "pending", "authorization_basis": "oauth_challenge_present"}
        if keys == {"code_verifier", "uid", "time", "sign"}:
            return result | {"authorization": "pending", "authorization_basis": "qr_challenge_present"}
        return result | {"authorization": "unknown", "authorization_basis": "unexpected_challenge_shape"}
    if stale:
        result.update(authorization="idle_residual", authorization_basis="empty_or_invalidated_capture")
    return result


def stop_reason(evidence):
    status = evidence["authorization"]
    if status == "pending":
        return "host_authorization_in_progress"
    if status == "busy":
        return "host_authorization_or_refresh_busy"
    if status == "unknown":
        return "host_authorization_state_unknown"
    if evidence.get("cooldown") == "active":
        return "host_cooldown"
    if evidence.get("cooldown") != "inactive":
        return "host_cooldown_state_unknown"
    if not evidence.get("host_limiter_present"):
        return "host_limiter_unavailable"
    return None
