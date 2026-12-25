"""死信毒丸热修：队首畸形记录不阻塞后续、limit 先过滤后截取凑满、
畸形可 abandon、单条失败隔离。"""

import json

from app import config as cfg
from app import main
from app.database import TokenLedger, UserQuota
from tests.helpers import make_request


def _rec(rid, uid="u-poison", **payload_kw):
    model = next(iter(cfg.MODEL_MULTIPLIERS))
    payload = {"user_id": uid, "model": model, "prompt_tokens": 10,
               "completion_tokens": 10, "total_tokens": 20,
               "request_id": rid}
    payload.update(payload_kw)
    return {"ts": 1, "user_id": uid, "payload": payload, "error": "x"}


def _write(path, lines):
    path.write_text("\n".join(
        line if isinstance(line, str) else json.dumps(line)
        for line in lines) + "\n", encoding="utf-8")


def _action(action, session, limit=100, reason=None):
    return main.admin_dead_letter_action(
        main.DeadLetterActionRequest(action=action, limit=limit,
                                     reason=reason),
        make_request(method="POST"), db=session)


def test_poison_head_list_and_replay_fill_limit(db_env, tmp_path, monkeypatch):
    path = tmp_path / "dl.jsonl"
    _write(path, [
        "not-json{{{",                                  # 队首毒丸：坏 JSON
        {"user_id": "u-x", "payload": "broken"},        # payload 非 dict
        "[1, 2, 3]",                                    # 非 dict JSON
        _rec("req-ok-1"), _rec("req-ok-2"), _rec("req-ok-3"),
    ])
    monkeypatch.setattr(cfg, "DEDUCT_DEAD_LETTER_PATH", str(path))
    s = db_env.session

    listed = main.admin_list_dead_letters(limit=2)
    assert listed["pending"] == 6
    assert listed["pending_malformed"] == 3
    assert [r["payload"]["request_id"] for r in listed["records"]] == \
        ["req-ok-1", "req-ok-2"]  # 先过滤畸形再截 limit，凑满 2
    assert len(listed["malformed_records"]) == 2

    out = _action("replay", s, limit=2)
    assert out["replayed"] == 2  # 毒丸不占 limit
    assert out["malformed_skipped"] == 3
    assert out["pending_remaining"] == 4  # 3 畸形 + req-ok-3
    assert s.query(TokenLedger).filter(
        TokenLedger.request_id.in_(["req-ok-1", "req-ok-2"])).count() == 2

    # 畸形逐条 abandon：limit=1 只终释放队首毒丸，不连带其余
    out = _action("abandon", s, limit=1, reason="毒丸终释放")
    assert out["abandoned"] == 1 and out["pending_remaining"] == 3

    # 其余畸形 + 正常记录一并 abandon 后清空
    out = _action("abandon", s, limit=100, reason="清理")
    assert out["abandoned"] == 3 and out["pending_remaining"] == 0
    assert main.admin_list_dead_letters()["pending"] == 0


def test_identical_malformed_lines_abandoned_one_by_one(
        db_env, tmp_path, monkeypatch):
    path = tmp_path / "dl.jsonl"
    _write(path, ["garbage", "garbage", _rec("req-after")])
    monkeypatch.setattr(cfg, "DEDUCT_DEAD_LETTER_PATH", str(path))
    s = db_env.session
    assert _action("abandon", s, limit=1)["pending_remaining"] == 2
    assert _action("abandon", s, limit=1)["pending_remaining"] == 1
    out = _action("replay", s, limit=1)
    assert out["replayed"] == 1 and out["pending_remaining"] == 0


def test_bad_records_isolated_and_limit_filled(db_env, tmp_path, monkeypatch):
    path = tmp_path / "dl.jsonl"
    _write(path, [
        _rec("req-bad-tokens", total_tokens="abc"),       # token 不可解析
        _rec("req-bad-model", model="no-such-model"),     # 未知模型
        {"user_id": "u-noid", "payload": {"user_id": "u-noid"}},  # 缺 id
        _rec("req-good-1"), _rec("req-good-2"),
    ])
    monkeypatch.setattr(cfg, "DEDUCT_DEAD_LETTER_PATH", str(path))
    s = db_env.session
    out = _action("replay", s, limit=2)
    assert out["replayed"] == 2 and out["skipped"] == 3
    assert out["pending_remaining"] == 3
    # 坏记录可 abandon 清理（含缺 request_id 的合成键记录）
    out = _action("abandon", s, limit=100)
    assert out["abandoned"] == 3 and out["pending_remaining"] == 0


def test_single_replay_failure_does_not_block_rest(
        db_env, tmp_path, monkeypatch):
    path = tmp_path / "dl.jsonl"
    _write(path, [_rec("req-fail", uid="u-fail"),
                  _rec("req-survivor", uid="u-survivor")])
    monkeypatch.setattr(cfg, "DEDUCT_DEAD_LETTER_PATH", str(path))
    s = db_env.session
    orig = main.ensure_pricing_version
    calls = {"n": 0}

    def flaky(db):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pricing down")
        return orig(db)

    monkeypatch.setattr(main, "ensure_pricing_version", flaky)
    out = _action("replay", s, limit=1)  # 失败不占 limit，凑满后续
    assert out["replayed"] == 1 and out["skipped"] == 1
    assert out["pending_remaining"] == 1  # req-fail 仍待处理，可重试/abandon
    s.expire_all()
    assert s.query(TokenLedger).filter_by(request_id="req-fail").count() == 0
    assert s.query(TokenLedger).filter_by(
        request_id="req-survivor").count() == 1
    fail_user = s.query(UserQuota).filter_by(user_id="u-fail").first()
    assert fail_user.total_used_tokens == 0  # 本条扣减已回滚


def test_disposed_records_do_not_consume_limit(db_env, tmp_path, monkeypatch):
    path = tmp_path / "dl.jsonl"
    _write(path, ["garbage-head", _rec("req-a"), _rec("req-b"),
                  _rec("req-c")])
    monkeypatch.setattr(cfg, "DEDUCT_DEAD_LETTER_PATH", str(path))
    s = db_env.session
    assert _action("replay", s, limit=1)["replayed"] == 1
    # 已处置 req-a + 队首毒丸都不占名额，limit=2 凑满 req-b/req-c
    out = _action("replay", s, limit=2)
    assert out["replayed"] == 2 and out["pending_remaining"] == 1
    assert _action("abandon", s, limit=1)["pending_remaining"] == 0
