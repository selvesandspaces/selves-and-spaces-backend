from datetime import datetime, timezone
from uuid import uuid4

from supabase_auth.types import User

from app.users import service


def user(email):
    return User(id=str(uuid4()), email=email, app_metadata={}, user_metadata={}, aud="authenticated",
                created_at=datetime.now(timezone.utc))


class CountingAdmin:
    def __init__(self, users):
        self.users, self.calls = users, 0

    def list_users(self, page=None, per_page=None):
        self.calls += 1
        return self.users[(page - 1) * per_page : page * per_page]


def test_the_user_list_is_reused_until_invalidated_or_expired(monkeypatch):
    service.invalidate_users()
    admin = CountingAdmin([user("a@example.com")])
    assert len(service.cached_users(admin)) == 1 and len(service.cached_users(admin)) == 1
    assert admin.calls == 1                                    # second call served from the cache
    admin.users.append(user("b@example.com"))
    assert len(service.cached_users(admin)) == 1               # still the cached list
    service.invalidate_users()
    assert len(service.cached_users(admin)) == 2 and admin.calls == 2


def test_the_cache_expires_and_can_be_switched_off(monkeypatch):
    service.invalidate_users()
    admin = CountingAdmin([user("a@example.com")])
    service.cached_users(admin)
    monkeypatch.setattr(service.time, "monotonic", lambda: 10**9)   # far past the TTL
    service.cached_users(admin)
    assert admin.calls == 2
    monkeypatch.setattr(service, "USER_CACHE_SECONDS", 0)
    service.cached_users(admin)
    service.cached_users(admin)
    assert admin.calls == 4                                    # off: every call fetches
    service.invalidate_users()


def test_a_different_admin_client_never_sees_anothers_cache():
    service.invalidate_users()
    first, second = CountingAdmin([user("a@example.com")]), CountingAdmin([user("z@example.com")])
    service.cached_users(first)
    assert service.cached_users(second)[0].email == "z@example.com"


def test_listing_users_by_role_reuses_the_cache():
    from app.auth.roles import Role
    service.invalidate_users()
    admin = CountingAdmin([user("a@example.com")])
    for role in (Role.COORDINATOR, Role.CONSULTANT, Role.SPECIALIST, Role.FELLOW, Role.ADMIN):
        service.list_users(admin, 1, 100, role)
    assert admin.calls == 1                                    # one scan serves every role lookup
    service.invalidate_users()
