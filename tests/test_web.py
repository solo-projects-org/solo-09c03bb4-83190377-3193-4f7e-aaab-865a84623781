"""Flask 路由 + SQLite + 更正拒收/回滚 的关键操作测试。"""
import io
import json
import sqlite3
from pathlib import Path

import pytest

from app import create_app
from app.samples import SAMPLES_DIR


@pytest.fixture()
def app(tmp_path):
    db_path = str(tmp_path / "test.db")
    app = create_app(db_path=db_path)
    app.config.update(TESTING=True)
    yield app
    # 确保连接关闭后再让 tmp_path 清理
    with app.app_context():
        from app.db import close_db
        close_db()


@pytest.fixture()
def client(app):
    return app.test_client()


def load_sample(client, key):
    resp = client.post(f"/samples/{key}/load", follow_redirects=False)
    assert resp.status_code == 302, resp.data[:500]
    loc = resp.headers["Location"]
    case_id = int(loc.rstrip("/").split("/")[-1].split("#")[0])
    return case_id


def result_json(client, case_id):
    resp = client.get(f"/cases/{case_id}/result.json")
    assert resp.status_code == 200
    return json.loads(resp.data)


def test_index_ok(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "六份 CSV".encode() in resp.data


def test_all_orders_sample_page_and_json(client):
    cid = load_sample(client, "all_orders")
    resp = client.get(f"/cases/{cid}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "580" in html and "280" in html
    assert "205" in html
    assert "6 / 6" in html or ">6<" in html

    r = result_json(client, cid)
    assert r["usable_count"] == 6
    assert r["io_audit"]["q_old_passes"] == 1
    assert r["io_audit"]["q_new_passes"] == 1


def test_partial_sample(client):
    cid = load_sample(client, "partial_orders")
    r = result_json(client, cid)
    assert r["usable_count"] == 3
    html = client.get(f"/cases/{cid}").get_data(as_text=True)
    assert "种顺序全程找得齐" in html
    assert ">110<" in html or "110" in html


def test_no_order_page_lists_missing_and_no_allocation(client):
    cid = load_sample(client, "no_order")
    r = result_json(client, cid)
    assert r["usable_count"] == 0 and r["contributions"] is None
    assert r["total_delta"] == "300"
    html = client.get(f"/cases/{cid}").get_data(as_text=True)
    assert "没有可用顺序，本次不分摊" in html
    assert "M-B" in html and "M-A" in html
    assert "乙省" in html and "甲省" in html


def test_broken_sample_shows_endpoint_failure(client):
    cid = load_sample(client, "broken_endpoint")
    r = result_json(client, cid)
    assert r["endpoints_ok"] is False
    assert r["total_delta"] is None
    html = client.get(f"/cases/{cid}").get_data(as_text=True)
    assert "算不通" in html and "乙省" in html


def test_upload_six_files_multipart(client):
    data = {}
    for slot in ("q_old", "a_old", "f_old", "q_new", "a_new", "f_new"):
        p = SAMPLES_DIR / "all_orders" / f"{slot}.csv"
        data[slot] = (io.BytesIO(p.read_bytes()), f"{slot}.csv")
    data["case_name"] = "接口上传案例"
    resp = client.post("/cases", data=data, content_type="multipart/form-data")
    assert resp.status_code == 302, resp.data[:800]
    cid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
    r = result_json(client, cid)
    assert r["total_delta"] == "280"


def test_upload_missing_file_rejected(client):
    resp = client.post("/cases", data={"case_name": "x"},
                      content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "缺少文件" in resp.get_data(as_text=True)


def test_accepted_correction_replaces_explanation(client, app):
    cid = load_sample(client, "all_orders")

    # GET 编辑页：文本域里是当前 CSV
    edit = client.get(f"/cases/{cid}/tables/f_new/edit")
    assert edit.status_code == 200
    assert "甲省,1.5" in edit.get_data(as_text=True)

    new_csv = "省份,排放因子\n甲省,2.5\n乙省,2\n"
    resp = client.post(f"/cases/{cid}/tables/f_new/correct",
                       data={"mode": "text", "csv_text": new_csv})
    assert resp.status_code == 302, resp.data[:600]

    r = result_json(client, cid)
    # 120*2.5 + 200*2 = 700；旧 300；总差 400
    assert r["endpoints"]["new"]["total"] == "700"
    assert r["total_delta"] == "400"

    # DB 中该表确实被替换
    with sqlite3.connect(app.config["DB_PATH"]) as conn:
        txt = conn.execute("SELECT csv_text FROM slots WHERE case_id=? AND slot='f_new'",
                           (cid,)).fetchone()[0]
        assert "2.5" in txt


def test_rejected_correction_keeps_old_table_and_result(client, app):
    cid = load_sample(client, "all_orders")
    before = result_json(client, cid)
    assert before["total_delta"] == "280"

    # 删掉 M002 的旧归属 -> 旧端点算不通 -> 必须 422 拒收
    bad_csv = "表号,省份\nM001,甲省\n"
    resp = client.post(f"/cases/{cid}/tables/a_old/correct",
                       data={"mode": "text", "csv_text": bad_csv})
    assert resp.status_code == 422
    html = resp.get_data(as_text=True)
    assert "更正已拒收" in html
    assert "M002" in html  # 试算体检里应指出缺 M002

    # 原结果未变
    after = result_json(client, cid)
    assert after["total_delta"] == "280"
    assert after["usable_count"] == 6

    # 原表未变（仍含 M002）
    raw = client.get(f"/cases/{cid}/tables/a_old/raw").get_data(as_text=True)
    assert "M002" in raw

    # 编辑页 GET 仍展示已保存的原表
    edit = client.get(f"/cases/{cid}/tables/a_old/edit").get_data(as_text=True)
    assert "M002,甲省" in edit


def test_malformed_correction_rejected_and_unchanged(client):
    cid = load_sample(client, "all_orders")
    resp = client.post(f"/cases/{cid}/tables/q_old/correct",
                       data={"mode": "text", "csv_text": ""})
    assert resp.status_code == 400
    r = result_json(client, cid)
    assert r["total_delta"] == "280"
    raw = client.get(f"/cases/{cid}/tables/q_old/raw").get_data(as_text=True)
    assert "M001,100" in raw


def test_file_mode_correction(client):
    cid = load_sample(client, "all_orders")
    csv_bytes = "表号,电量(kWh)\nM001,100\nM002,999\n".encode("utf-8")
    resp = client.post(
        f"/cases/{cid}/tables/q_new/correct",
        data={"mode": "file",
              "csv_file": (io.BytesIO(csv_bytes), "q_new_fix.csv")},
        content_type="multipart/form-data")
    assert resp.status_code == 302, resp.data[:600]
    r = result_json(client, cid)
    # 新端点：100*1.5 + 999*2 = 2148
    assert r["endpoints"]["new"]["total"] == "2148"


def test_raw_csv_download_and_404(client):
    cid = load_sample(client, "all_orders")
    resp = client.get(f"/cases/{cid}/tables/q_old/raw")
    assert resp.status_code == 200
    assert "text/csv" in resp.content_type
    assert "M001,100" in resp.get_data(as_text=True)
    assert client.get("/cases/9999").status_code == 404
    assert client.post("/samples/nope/load").status_code == 404


def _upload_bundle(client, bundle):
    """bundle: dict slot -> CSV 文本（utf-8）。"""
    data = {}
    for slot in ("q_old", "a_old", "f_old", "q_new", "a_new", "f_new"):
        text = bundle.get(slot, "k,v\nx,1\n")
        data[slot] = (io.BytesIO(text.encode("utf-8")), f"{slot}.csv")
    resp = client.post("/cases", data=data, content_type="multipart/form-data")
    assert resp.status_code == 302, resp.data[:800]
    return int(resp.headers["Location"].rstrip("/").split("/")[-1])


def test_conflicting_duplicate_mapping_is_listed(client):
    bundle = {
        # M1 在旧归属中同时指向两个省 -> 旧端点 ambiguous，初始上传仍保存并展示
        "a_old": "表号,省份\nM1,甲省\nM1,乙省\n",
        "q_old": "表号,电量\nM1,10\n",
        "f_old": "省份,因子\n甲省,1\n乙省,2\n",
        "a_new": "表号,省份\nM1,甲省\n",
        "q_new": "表号,电量\nM1,10\n",
        "f_new": "省份,因子\n甲省,1\n",
    }
    cid = _upload_bundle(client, bundle)
    r = result_json(client, cid)
    assert r["endpoints"]["old"]["ok"] is False
    assert "ambiguous_attribution" in r["endpoints"]["old"]["issues"]
    html = client.get(f"/cases/{cid}").get_data(as_text=True)
    assert "归属冲突" in html and "M1" in html


def test_gbk_upload_is_decoded(client):
    cid = load_sample(client, "all_orders")  # 先确保库可用
    gbk_csv = "表号,电量\nM001,100\nM002,201\n".encode("gbk")
    resp = client.post(
        f"/cases/{cid}/tables/q_old/correct",
        data={"mode": "file", "csv_file": (io.BytesIO(gbk_csv), "gbk.csv")},
        content_type="multipart/form-data")
    assert resp.status_code == 302, resp.data[:600]
    r = result_json(client, cid)
    # 旧端点因子均为 1：100 + 201 = 301
    assert r["endpoints"]["old"]["total"] == "301"
