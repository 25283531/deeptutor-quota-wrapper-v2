"""P0-3c 并发槽位租约：上限控制、过期清理、归属校验释放与续期。"""

from app import main
from tests.fakes import now_ms
from tests.helpers import internal_headers, make_request


def _internal_req(uid="ep1", path="/internal/check"):
    return make_request(path=path, method="POST", headers=internal_headers(uid))


def test_engine_lease_semantics(lease_engine):
    engine = lease_engine.engine
    fake = lease_engine.redis

    zero = engine.check("u1", 0, 2, acquire_slot=True, lease_id="L0")
    assert zero[0] is False and zero[2] == "INSUFFICIENT_BALANCE" and zero[3] is None
    assert "dt:lease:u1" not in fake.zsets

    a1 = engine.check("u1", 50000, 2, acquire_slot=True, lease_id="L1")
    a2 = engine.check("u1", 50000, 2, acquire_slot=True, lease_id="L2")
    a3 = engine.check("u1", 50000, 2, acquire_slot=True, lease_id="L3")
    assert a1[0] is True and a1[3] == "L1"
    assert a2[0] is True and a2[3] == "L2"
    assert a3[0] is False and a3[2] == "CONCURRENCY_LIMIT" and a3[3] is None

    assert engine.refresh_lease("u1", "L2") is True
    assert engine.refresh_lease("u1", "nope") is False
    assert engine.release_lease("u1", "L1") is True
    assert engine.release_lease("u1", "L1") is False
    assert engine.release_lease("u1", "") is False

    a3b = engine.check("u1", 50000, 2, acquire_slot=True, lease_id="L3")
    assert a3b[0] is True and a3b[3] == "L3"

    # 过期租约在下次获取时自动清理并释放名额
    fake.zsets["dt:lease:u1"]["L2"] = now_ms() - 10
    a4 = engine.check("u1", 50000, 2, acquire_slot=True, lease_id="L4")
    assert a4[0] is True and a4[3] == "L4"
    assert "L2" not in fake.zsets["dt:lease:u1"]

    # 非占槽检查不创建租约
    non_acquire = engine.check("u1", 50000, 2, acquire_slot=False)
    assert non_acquire[0] is True and non_acquire[3] is None


def test_check_returns_and_tracks_lease_id(db_env, lease_engine):
    session = db_env.session
    fake = lease_engine.redis

    r1 = main.internal_check(
        main.CheckRequest(user_id="ep1", acquire_slot=True, lease_id="E1"),
        _internal_req("ep1"),
        db=session,
    )
    assert r1["allowed"] is True and r1["lease_id"] == "E1"
    assert "E1" in fake.zsets["dt:lease:ep1"]

    r2 = main.internal_check(
        main.CheckRequest(user_id="ep1", acquire_slot=True),
        _internal_req("ep1"),
        db=session,
    )
    assert r2["allowed"] is True and r2["lease_id"] and r2["lease_id"] in fake.zsets["dt:lease:ep1"]

    # free 档 max_concurrency=2，第三个并发请求被拒
    r3 = main.internal_check(
        main.CheckRequest(user_id="ep1", acquire_slot=True, lease_id="E3"),
        _internal_req("ep1"),
        db=session,
    )
    assert r3["allowed"] is False and "并发请求已达上限" in r3["reason"]
    assert "lease_id" not in r3


def test_deduct_release_and_refresh_endpoints(db_env, lease_engine):
    session = db_env.session
    fake = lease_engine.redis

    r1 = main.internal_check(
        main.CheckRequest(user_id="ep2", acquire_slot=True, lease_id="L1"),
        _internal_req("ep2"),
        db=session,
    )
    r2 = main.internal_check(
        main.CheckRequest(user_id="ep2", acquire_slot=True, lease_id="L2"),
        _internal_req("ep2"),
        db=session,
    )
    assert r1["allowed"] and r2["allowed"]

    # 无 lease_id 的释放不会误删他人槽位
    noop = main.internal_release_slot(main.ReleaseSlotRequest(user_id="ep2"), _internal_req("ep2"))
    assert noop["released"] is False
    assert {"L1", "L2"}.issubset(set(fake.zsets["dt:lease:ep2"]))

    # 仅释放指定租约
    released = main.internal_release_slot(
        main.ReleaseSlotRequest(user_id="ep2", lease_id="L1"),
        _internal_req("ep2"),
    )
    assert released["released"] is True
    assert "L1" not in fake.zsets["dt:lease:ep2"] and "L2" in fake.zsets["dt:lease:ep2"]
    again = main.internal_release_slot(
        main.ReleaseSlotRequest(user_id="ep2", lease_id="L1"),
        _internal_req("ep2"),
    )
    assert again["released"] is False

    refreshed = main.internal_refresh_slot(
        main.ReleaseSlotRequest(user_id="ep2", lease_id="L2"),
        _internal_req("ep2"),
    )
    assert refreshed["refreshed"] is True
    unknown = main.internal_refresh_slot(
        main.ReleaseSlotRequest(user_id="ep2", lease_id="nope"),
        _internal_req("ep2"),
    )
    assert unknown["refreshed"] is False

    # 扣费成功后按 lease_id 释放对应槽位，余额原子扣减
    out = main.internal_deduct(
        main.DeductRequest(
            user_id="ep2",
            model="tutor-fast",
            total_tokens=100,
            request_id="req-ep2",
            lease_id="L2",
        ),
        _internal_req("ep2", "/internal/deduct"),
        db=session,
    )
    assert out["ok"] is True and out["remaining_balance"] == 49900
    assert "L2" not in fake.zsets["dt:lease:ep2"]
