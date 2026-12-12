"""A revoke that lands while permissions are being resolved must not be undone by the cache."""

from backend.security.permission_engine import PermissionEngine
from backend.security.rbac import RoleBasedAccessControl


class SlowRoles(RoleBasedAccessControl):
    """RBAC whose role lookup runs a hook, simulating a revoke in the middle of resolution."""

    def __init__(self):
        super().__init__()
        self.hook = None

    def roles_for_user(self, identity):
        result = super().roles_for_user(identity)
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()
        return result


def test_revocation_during_resolution_is_not_overwritten_by_a_stale_cache_entry():
    rbac = SlowRoles()
    engine = PermissionEngine(rbac=rbac)
    engine.grant("alice", "orders", "Write")
    rbac.hook = lambda: engine.revoke("alice", "orders", "Write")

    # This call resolved before the revoke finished, so it may still see the grant ...
    engine.check("alice", "orders", "Write")
    # ... but the stale answer must not be cached for later callers.
    assert engine.check("alice", "orders", "Write") is False
    assert engine.list_permissions("alice") == []


def test_revoke_all_during_resolution_is_not_overwritten():
    rbac = SlowRoles()
    engine = PermissionEngine(rbac=rbac)
    engine.grant("bob", "reports", "Read")
    rbac.hook = lambda: engine.revoke_all("bob")
    engine.check("bob", "reports", "Read")
    assert engine.check("bob", "reports", "Read") is False


def test_cache_still_serves_hits_when_nothing_changes():
    rbac = SlowRoles()
    engine = PermissionEngine(rbac=rbac)
    engine.grant("carol", "orders", "Read")
    assert engine.check("carol", "orders", "Read") is True
    calls = []
    original = rbac.roles_for_user
    rbac.roles_for_user = lambda identity: calls.append(identity) or original(identity)
    assert engine.check("carol", "orders", "Read") is True
    assert calls == [], "second check should have been answered from the cache"


def test_cache_does_not_accumulate_entries_for_old_rbac_versions():
    rbac = SlowRoles()
    engine = PermissionEngine(rbac=rbac)
    engine.grant("dave", "orders", "Read")
    for index in range(20):
        engine.check("dave", "orders", "Read")
        rbac._version += 1 if hasattr(rbac, "_version") else 0
    assert len(engine._cache) <= 1
