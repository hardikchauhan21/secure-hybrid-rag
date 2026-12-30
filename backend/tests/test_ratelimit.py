from __future__ import annotations

import fakeredis
import pytest

from app.api.ratelimit import MemoryRateLimiter, RedisRateLimiter, build_rate_limiter


@pytest.fixture
def redis_client():
    return fakeredis.FakeRedis()


def test_memory_limiter_blocks_after_limit():
    lim = MemoryRateLimiter(3, 60)
    assert [lim.check("a")[0] for _ in range(4)] == [True, True, True, False]
    assert lim.check("b")[0]  # keys are independent


def test_redis_limiter_shared_between_instances(redis_client):
    # two limiter objects = two API replicas sharing one Redis
    r1 = RedisRateLimiter(redis_client, 3, 60, prefix="t")
    r2 = RedisRateLimiter(redis_client, 3, 60, prefix="t")
    assert r1.check("u")[0] and r2.check("u")[0] and r1.check("u")[0]
    allowed, retry = r2.check("u")
    assert not allowed and 0 < retry <= 60


def test_redis_rejected_hits_do_not_extend_window(redis_client):
    lim = RedisRateLimiter(redis_client, 2, 60, prefix="t2")
    lim.check("k"), lim.check("k")
    for _ in range(5):
        assert not lim.check("k")[0]
    assert redis_client.zcard("t2:k") == 2


def test_redis_down_falls_back_to_local_limit():
    class Broken:
        def pipeline(self, **_):
            raise ConnectionError("redis down")

    lim = RedisRateLimiter(Broken(), 2, 60)
    assert [lim.check("x")[0] for _ in range(3)] == [True, True, False]  # never unlimited


def test_builder_selects_backend(redis_client):
    assert isinstance(build_rate_limiter(None, 5, 60, "p"), MemoryRateLimiter)
    assert isinstance(build_rate_limiter("redis://unused", 5, 60, "p", client=redis_client), RedisRateLimiter)


def test_login_limited_per_account_across_ips(make_app_client):
    client, _ = make_app_client(login_rate_limit_per_account=3, login_rate_limit_per_minute=100)
    codes = []
    for i in range(5):  # per-IP limit is high, so only the per-account limit can trigger
        r = client.post("/api/auth/login", json={"email": "erin@helix.example", "password": f"wrong{i}"})
        codes.append(r.status_code)
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]
