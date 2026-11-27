"""试装 Web 流程：上传辨认、无候选不建案例、确认幂等、文件隔离、失败可重试。"""
import io
import re
import sqlite3

import pytest

from app import create_app
from app.samples import SAMPLES_DIR


@pytest.fixture()
def app(tmp_path):
    app = create_app(db_path=str(tmp_path / "fit.db"))
    app.config.update(TESTING=True)
    yield app
    with app.app_context():
        from app.db import close_db
        close_db()


@pytest.fixture()
def client(app):
    return app.test_client()


def _fit_data(setname="all_orders", old="300", new="580", style="indexed"):
    data = {"old_total": old, "new_total": new, "case_name": "试装测试案例"}
    for kind in ("q", "a", "f"):
        for i, ver in enumerate(("old", "new")):
            p = SAMPLES_DIR / setname / f"{kind}_{ver}.csv"
            if style == "indexed":
                data[f"{kind}_{i}"] = (io.BytesIO(p.read_bytes()), f"{kind}_{ver}.csv")
            elif style == "labeled":
                data[f"{kind}_{ver}"] = (io.BytesIO(p.read_bytes()), f"{kind}_{ver}.csv")
    return data


def _preview(client, setname="all_orders", old="300", new="580", **kw):
    resp = client.post("/fit",
                       data=_fit_data(setname, old, new, **kw),
                       content_type="multipart/form-data")
    assert resp.status_code == 200, resp.data[:800]
    body = resp.get_data(as_text=True)
    m = re.search(r'name="fit_token" value="([^"]+)"', body)
    assert m, body[:500]
    return m.group(1), body


def _case_count(app):
    with sqlite3.connect(app.config["DB_PATH"]) as conn:
        return conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]


def test_index_has_fit_entry(client):
    html = client.get("/").get_data(as_text=True)
    assert "试装" in html
    assert 'name="old_total"' in html and 'name="new_total"' in html
    assert 'name="q_0"' in html and 'name="f_1"' in html


def test_preview_unique_candidate_and_audit(client):
    _tok, body = _preview(client)
    assert "候选装法：1 种" in body
    assert 'value="000"' in body
    # io 审计展示两份电量各读一遍
    assert "遍历次数" in body and ">1 / 1<" in body


def test_preview_accepts_labeled_slot_fields(client):
    resp = client.post("/trial", data=_fit_data(style="labeled"),
                       content_type="multipart/form-data")
    assert resp.status_code == 200
    assert "候选装法：1 种" in resp.get_data(as_text=True)


def test_missing_kind_two_files_returns_400(client):
    data = _fit_data()
    del data["f_1"]
    resp = client.post("/fit", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "因子" in resp.get_data(as_text=True) and "两份" in resp.get_data(as_text=True)


def test_bad_total_returns_400(client):
    data = _fit_data(old="abc")
    resp = client.post("/fit", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "核定总量" in resp.get_data(as_text=True)


def test_no_candidate_message_and_no_case(client, app):
    tok, body = _preview(client, old="301")  # 差 1，精确不等
    assert "两端无法同时对上" in body
    assert _case_count(app) == 0
    # 页面没有确认按钮
    assert "确认使用所选装法建案例" not in body


def test_confirm_creates_case_with_selected_files(client, app):
    tok, _ = _preview(client)
    resp = client.post("/fit/confirm", data={"fit_token": tok, "choice": "000"})
    assert resp.status_code == 302, resp.data[:500]
    cid = int(resp.headers["Location"].rstrip("/").split("/")[-1])

    r = client.get(f"/cases/{cid}/result.json")
    j = r.get_json()
    assert j["total_delta"] == "280"
    assert j["endpoints"]["old"]["total"] == "300"
    assert j["endpoints"]["new"]["total"] == "580"

    # 六个 slot 都按 000 装法落库，文件名保留
    with sqlite3.connect(app.config["DB_PATH"]) as conn:
        rows = dict(conn.execute(
            "SELECT slot, filename FROM slots WHERE case_id=?", (cid,)).fetchall())
    assert rows["q_old"] == "q_old.csv" and rows["f_new"] == "f_new.csv"


def test_same_choice_resubmit_returns_same_case(client, app):
    tok, _ = _preview(client)
    r1 = client.post("/fit/confirm", data={"fit_token": tok, "choice": "000"})
    cid1 = int(r1.headers["Location"].rstrip("/").split("/")[-1])

    # 用数字 id + 候选序号 0 重提（不同字段名/值写法）
    with sqlite3.connect(app.config["DB_PATH"]) as conn:
        sid = conn.execute("SELECT id FROM fit_sessions WHERE token=?",
                          (tok,)).fetchone()[0]
    r2 = client.post("/fit/confirm",
                     data={"trial_id": str(sid), "candidate_index": "0"})
    assert r2.status_code == 302
    cid2 = int(r2.headers["Location"].rstrip("/").split("/")[-1])
    assert cid1 == cid2
    assert _case_count(app) == 1


def test_changed_choice_after_confirm_says_already_confirmed(client, app):
    # two_ways 样例有 000 / 010 两个候选
    resp = client.post("/fit/samples/two_ways_fit")
    loc = resp.headers["Location"]
    body = client.get(loc).get_data(as_text=True)
    tok = re.search(r'name="fit_token" value="([^"]+)"', body).group(1)

    r1 = client.post("/fit/confirm", data={"fit_token": tok, "choice": "000"})
    assert r1.status_code == 302
    cid = int(r1.headers["Location"].rstrip("/").split("/")[-1])
    assert _case_count(app) == 1

    # 多候选会话上不带 choice 的“原选择重提”（disabled radio 场景）-> 同一案例
    r0 = client.post("/fit/confirm", data={"fit_token": tok})
    assert r0.status_code == 302
    assert int(r0.headers["Location"].rstrip("/").split("/")[-1]) == cid

    r2 = client.post("/fit/confirm", data={"fit_token": tok, "choice": "010"})
    assert r2.status_code == 409
    html = r2.get_data(as_text=True)
    assert "已经确认" in html
    # 仍然只有一个案例，且会话记录的是原装法
    assert _case_count(app) == 1
    with sqlite3.connect(app.config["DB_PATH"]) as conn:
        status, code, cid = conn.execute(
            "SELECT status, choice_code, case_id FROM fit_sessions WHERE token=?",
            (tok,)).fetchone()
    assert status == "confirmed" and code == "000" and cid is not None


def test_separate_uploads_do_not_overwrite_files(client, app):
    tok_a, _ = _preview(client, "all_orders", "300", "580")
    tok_b, _ = _preview(client, "no_order", "100", "400")
    assert tok_a != tok_b

    r = client.post("/fit/confirm", data={"token": tok_a, "choice": "000"})
    cid = int(r.headers["Location"].rstrip("/").split("/")[-1])
    j = client.get(f"/cases/{cid}/result.json").get_json()
    # A 批文件没有被 B 批替换：仍是 all_orders 的 280
    assert j["total_delta"] == "280"
    assert _case_count(app) == 1


def test_confirm_failure_keeps_session_open_and_retry_works(client, app, monkeypatch):
    tok, _ = _preview(client)

    import app.fit_web as fw
    real = fw.services.create_case
    calls = {"n": 0}

    def flaky(conn, name, tables, texts, names, sample_set=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated insert failure")
        return real(conn, name, tables, texts, names, sample_set=sample_set)

    monkeypatch.setattr(fw, "create_case", flaky)
    r1 = client.post("/fit/confirm", data={"fit_token": tok, "choice": "000"})
    assert r1.status_code == 500
    assert "入库或重算失败" in r1.get_data(as_text=True)
    assert _case_count(app) == 0
    with sqlite3.connect(app.config["DB_PATH"]) as conn:
        assert conn.execute(
            "SELECT status FROM fit_sessions WHERE token=?", (tok,)
        ).fetchone()[0] == "open"

    # monkeypatch 在测试结束才撤销；这里改成第二次起放行的 flaky 已自动恢复，
    # 直接用原选择再提一次即可成功（calls.n==2）。
    r2 = client.post("/fit/confirm", data={"fit_token": tok, "choice": "000"})
    assert r2.status_code == 302, r2.data[:500]
    assert _case_count(app) == 1


def test_sample_routes_web_tryable(client):
    for key, phrase in [("all_orders_fit", "候选装法：1 种"),
                        ("two_ways_fit", "候选装法：2 种"),
                        ("no_match_fit", "两端无法同时对上")]:
        r = client.post(f"/fit/samples/{key}")
        assert r.status_code == 302
        body = client.get(r.headers["Location"]).get_data(as_text=True)
        assert phrase in body, key


def test_resource_style_post_to_session_confirms(client, app):
    tok, _ = _preview(client)
    # REST 风格：直接 POST /fit/<token> 带序号选择
    r = client.post(f"/fit/{tok}", data={"choice": "0"})
    assert r.status_code == 302, r.data[:400]
    assert _case_count(app) == 1
    # 再 POST 同路径改选一个非候选/不同代码 -> 已经确认（409）
    r2 = client.post(f"/fit/{tok}", data={"choice": "010"})
    assert r2.status_code == 409 and "已经确认" in r2.get_data(as_text=True)
    assert _case_count(app) == 1


def test_cookie_fallback_allows_choice_only_confirm(client, app):
    # 同一 client 预览后，cookie 已记录最近 token；只提交选择也能确认
    _preview(client)
    r = client.post("/fit/confirm", data={"choice": "000"})
    assert r.status_code == 302, r.data[:400]
    assert _case_count(app) == 1


def test_json_preview_and_confirm(client):
    data = _fit_data()
    resp = client.post("/api/fit", data=data,
                       content_type="multipart/form-data",
                       headers={"Accept": "application/json"})
    assert resp.status_code == 200
    j = resp.get_json()
    assert j["candidate_count"] == 1 and j["token"]
    assert j["io_audit"]["q_0_passes"] == 1 and j["io_audit"]["q_1_passes"] == 1

    r = client.post("/api/fit/confirm",
                    json={"token": j["token"], "choice": "000"},
                    headers={"Accept": "application/json"})
    assert r.status_code == 200
    cj = r.get_json()
    assert cj["ok"] is True and cj["case_id"]

    # JSON 改选 -> 409
    r2 = client.post("/api/fit/confirm",
                     json={"token": j["token"], "choice": "111"},
                     headers={"Accept": "application/json"})
    assert r2.status_code == 409
    assert r2.get_json()["status"] == "already_confirmed"
