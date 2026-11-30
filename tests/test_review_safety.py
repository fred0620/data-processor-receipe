"""人工決定不會互相蓋掉、確認不必重跑、匯出不落地、不安全的輸入擋在外面。"""
import io
import json
import zipfile

import pytest
from openpyxl import Workbook, load_workbook

import dataprocessor.server as server
from dataprocessor import engine
from dataprocessor.engine.recipe import RecipeError, load_recipe
from test_api import CHECK0, EXAMPLES, LOCAL, _run, client  # noqa: F401  client 是 fixture


def _post(client, path, body=None):
    return client.post(path, json=body or {}, headers=LOCAL)


def test_two_runs_of_same_file_keep_each_others_decisions(client):
    first = _run(client)
    second = _post(client, "/api/runs", {"recipe": "invoice-declaration", "workbook": first["workbook"]["id"]}).json
    _post(client, f"/api/runs/{first['run_id']}/edit", {"rid": "invoice:9", "column": "金額", "value": "300"})
    after = _post(client, f"/api/runs/{second['run_id']}/edit", {"rid": "invoice:6", "column": "金額", "value": "2100"}).json
    assert after["decisions"] == 2
    edited = {r["rid"] for r in after["output"]["rows"] if r["edited"]}
    assert {"invoice:9", "invoice:6"} <= edited


def test_reset_twice_keeps_the_backup_and_restore_keeps_new_decisions(client):
    run = _run(client)
    rid = run["run_id"]
    _post(client, f"/api/runs/{rid}/edit", {"rid": "invoice:9", "column": "金額", "value": "300"})
    _post(client, f"/api/runs/{rid}/reset")
    again = _post(client, f"/api/runs/{rid}/reset").json        # 已經沒有決定可清，不能把備份蓋成空的
    assert again["can_restore"]
    key = next(i["key"] for i in again["issues"] if i["code"] == CHECK0)
    _post(client, f"/api/runs/{rid}/dismiss", {"keys": [key]})   # 重設之後又確認了一筆
    restored = _post(client, f"/api/runs/{rid}/restore").json
    assert restored["decisions"] == 2                            # 原本的修改回來了，新的確認也還在
    assert next(i for i in restored["issues"] if i["key"] == key)["dismissed"]


@pytest.mark.parametrize("body", [{"keys": [["x"]]}, {"keys": [{"a": 1}]}, {"keys": ["k"], "on": "false"}])
def test_dismiss_rejects_malformed_requests(client, body):
    run = _run(client)
    assert _post(client, f"/api/runs/{run['run_id']}/dismiss", body).status_code == 400


def _comparable(result):
    data = json.loads(json.dumps(result))
    data.pop("can_restore", None)
    return data


def test_dismiss_without_rerun_matches_a_full_rerun(client, monkeypatch):
    run = _run(client)
    rid = run["run_id"]
    # 兩列搶同兩筆候選：人工指定一列後，另一列只剩一筆，會變成「配對待確認」
    match = next(m for m in run["matches"] if m["name"] == "inv_decl")
    row = next(r for r in match["rows"] if r["left"] == "invoice:12")
    run = _post(client, f"/api/runs/{rid}/match", {"match": "inv_decl", "left": "invoice:12",
                                                   "rights": [row["candidates"][0]["rid"]]}).json
    calls = []
    real = engine.run
    monkeypatch.setattr(server.engine, "run", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    keys = [i["key"] for i in run["issues"] if i["level"] in ("review", "notice")]
    assert any(k.startswith("match_review") for k in keys)       # 也涵蓋「配對待確認」變成已確認
    for on in (True, False):
        for key in keys:
            fast = _post(client, f"/api/runs/{rid}/dismiss", {"keys": [key], "on": on}).json
            assert not calls, "只改確認時不應該整個重跑"
            full = _post(client, f"/api/runs/{rid}/rerun").json
            calls.clear()
            assert _comparable(fast) == _comparable(full), key


def test_export_streams_without_saving_a_copy(client, tmp_path):
    run = _run(client)
    before = set(server.paths.WORKSPACE.rglob("*.xlsx")) if server.paths.WORKSPACE.exists() else set()
    response = client.get(f"/api/runs/{run['run_id']}/export", headers=LOCAL)
    assert response.status_code == 200 and response.headers["Content-Disposition"].startswith("attachment")
    book = load_workbook(io.BytesIO(response.data))
    assert "待檢查" in book.sheetnames
    assert not [p for p in tmp_path.rglob("*.xlsx") if "uploads" not in p.parts]
    after = set(server.paths.WORKSPACE.rglob("*.xlsx")) if server.paths.WORKSPACE.exists() else set()
    assert after == before


def test_rejects_zip_bomb_before_reading(client):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/sharedStrings.xml", b"\0" * (30 * 1024 * 1024))   # 壓縮後只有幾十 KB
    response = client.post("/api/workbooks", data={"file": (io.BytesIO(data.getvalue()), "big.xlsx")},
                           content_type="multipart/form-data", headers=LOCAL)
    assert response.status_code == 400 and "壓縮比" in response.json["error"]


@pytest.mark.parametrize("pattern,ok", [("Lot\\s*(\\w+)", True), ("(\\d{4})", True), ("(?:\\d{3})+", True),
                                        ("(a+)+$", False), ("(\\w*)*x", False), ("(x|y+)*z", False)])
def test_recipe_rejects_regex_that_can_hang(pattern, ok):
    text = (EXAMPLES / "recipes" / "invoice-declaration.yaml").read_text(encoding="utf-8")
    text = text.replace("status: {aliases: [狀態]}",
                        "status: {aliases: [狀態]}\n      lot: {source: item, extract: {regex: " + json.dumps(pattern) + "}}")
    if ok:
        load_recipe(text)
    else:
        with pytest.raises(RecipeError, match="重複裡面又重複"):
            load_recipe(text)


@pytest.mark.parametrize("pattern,ok", [("\\s+", True), ("\n", True), ("[-/]", True),
                                        ("(a+)+$", False), ("(\\w*)*x", False)])
def test_recipe_replace_regex_gets_the_same_check(pattern, ok):
    text = (EXAMPLES / "recipes" / "invoice-declaration.yaml").read_text(encoding="utf-8")
    text = text.replace("status: {aliases: [狀態]}",
                        "status: {aliases: [狀態], replace: [[" + json.dumps(pattern) + ', ""]]}')
    if ok:
        load_recipe(text)
    else:
        with pytest.raises(RecipeError, match="重複裡面又重複"):
            load_recipe(text)


# ---------- 自己寫的小 recipe 與資料 ----------

def _run_rows(client, recipe: str, rows: list[list]):
    book = Workbook()
    sheet = book.active
    sheet.title = "S"
    for row in rows:
        sheet.append(row)
    data = io.BytesIO()
    book.save(data)
    assert _post(client, "/api/recipes", {"text": recipe}).status_code == 200
    upload = client.post("/api/workbooks", data={"file": (io.BytesIO(data.getvalue()), "x.xlsx")},
                         content_type="multipart/form-data", headers=LOCAL)
    assert upload.status_code == 200
    return _post(client, "/api/runs", {"recipe": load_recipe(recipe).id, "workbook": upload.json["id"]})


def _strict_json(response):
    """瀏覽器的 response.json() 不接受 Infinity、NaN；Python 預設會接受，所以這裡明確拒絕。"""
    def refuse(name):
        raise AssertionError(f"回應裡有不合法的 JSON 值 {name}")
    return json.loads(response.data, parse_constant=refuse)


def _out_row(result, rid):
    return next(r for r in result["output"]["rows"] if r["rid"] == rid)


NUMBER_AS_TEXT = """recipe: 1
id: edit-type
inputs:
  a:
    columns:
      n: {aliases: [N], type: number}
output:
  from: a
  columns: [n]
"""


def test_edit_must_fit_the_input_column_type(client):
    run = _run_rows(client, NUMBER_AS_TEXT, [["N"], ["12"], ["x"]]).json
    assert run["output"]["columns"][0]["type"] == "text"      # 簡寫的輸出欄位是文字，讀進來卻是數字
    bad = _post(client, f"/api/runs/{run['run_id']}/edit", {"rid": "a:3", "column": "n", "value": "about 5"})
    assert bad.status_code == 400 and "數字" in bad.json["error"]
    assert _post(client, f"/api/runs/{run['run_id']}/rerun").status_code == 200
    good = _post(client, f"/api/runs/{run['run_id']}/edit", {"rid": "a:3", "column": "n", "value": "1,234"})
    assert good.status_code == 200
    row = _out_row(good.json, "a:3")
    assert row["values"]["n"] == "1234" and "n" in row["edited"]


def test_saved_edit_that_does_not_fit_is_flagged_instead_of_failing(client):
    run = _run_rows(client, NUMBER_AS_TEXT, [["N"], ["12"], ["x"]]).json
    review = server._runs[run["run_id"]]["review"]
    review.update(lambda r: r.set_edit("a:3", "n", "x", "about 5"))   # 0.2.3 以前可以存下這種修改
    again = _post(client, f"/api/runs/{run['run_id']}/rerun")
    assert again.status_code == 200
    row = _out_row(again.json, "a:3")
    assert row["values"]["n"] is None and "n" not in row["edited"]   # 不套用，維持原始資料
    issue = next(i for i in again.json["issues"] if i["code"] == "edit_invalid")
    assert issue["rid"] == "a:3" and issue["out_columns"] == ["n"] and not issue["dismissed"]
    fixed = _post(client, f"/api/runs/{run['run_id']}/edit", {"rid": "a:3", "column": "n", "value": "5"})
    assert fixed.status_code == 200 and _out_row(fixed.json, "a:3")["values"]["n"] == "5"
    assert not any(i["code"] == "edit_invalid" for i in fixed.json["issues"])


def test_infinite_and_nan_results_become_parse_issues(client):
    recipe = """recipe: 1
id: not-finite
inputs:
  a:
    columns:
      n: {aliases: [N], type: number}
      q: {aliases: [Q], type: integer}
output:
  from: a
  columns:
    - {name: n, from: n, type: number}
    - {name: q, from: q, type: integer}
    - {name: d, sql: "n / 0", type: number}
    - {name: e, sql: "'nan'::DOUBLE", type: number}
"""
    response = _run_rows(client, recipe, [["N", "Q"], ["1e999", "99999999999999999999"], ["5", "3"]])
    assert response.status_code == 200
    result = _strict_json(response)
    flagged = {(i["rid"], tuple(i["out_columns"]), i["code"]) for i in result["issues"]}
    assert {("a:2", ("n",), "parse"), ("a:2", ("q",), "parse"), ("a:3", ("d",), "parse"),
            ("a:3", ("e",), "parse")} <= flagged
    row = _out_row(result, "a:3")
    assert row["values"] == {"n": 5, "q": 3, "d": None, "e": None} and row["raw"]["d"] == "inf"
    assert client.get(f"/api/runs/{result['run_id']}/export", headers=LOCAL).status_code == 200


TWO_REQUIRED = """recipe: 1
id: two-required
inputs:
  a:
    columns:
      x: {aliases: [X]}
      y: {aliases: [Y]}
      z: {aliases: [Z]}
output:
  from: a
  columns:
    - {name: 客戶, from: x, required: true}
    - {name: 地址, from: y, required: true}
    - z
"""


def _required(result):
    return {i["out_columns"][0]: i for i in result["issues"] if i["code"] == "required"}


def test_confirming_one_output_cell_leaves_the_others(client):
    run = _run_rows(client, TWO_REQUIRED, [["X", "Y", "Z"], [None, None, "row1"]]).json
    issues = _required(run)
    assert issues["客戶"]["key"] != issues["地址"]["key"]
    after = _post(client, f"/api/runs/{run['run_id']}/dismiss", {"keys": [issues["客戶"]["key"]]}).json
    assert {name: i["dismissed"] for name, i in _required(after).items()} == {"客戶": True, "地址": False}


def test_old_shared_confirmation_carries_over_to_each_cell(client):
    run = _run_rows(client, TWO_REQUIRED, [["X", "Y", "Z"], [None, None, "row1"]]).json
    review = server._runs[run["run_id"]]["review"]
    review.update(lambda r: r.set_dismissed("required||a:2|", True))   # 0.2.3 存下的鍵，當時確認的是這兩格
    again = _post(client, f"/api/runs/{run['run_id']}/rerun").json
    issues = _required(again)
    assert all(i["dismissed"] for i in issues.values())
    saved = json.loads(review.path.read_text(encoding="utf-8"))["dismissed"]
    assert saved == sorted(i["key"] for i in issues.values())          # 舊鍵換成新鍵，只換一次
    undo = _post(client, f"/api/runs/{run['run_id']}/dismiss", {"keys": [issues["地址"]["key"]], "on": False}).json
    assert {name: i["dismissed"] for name, i in _required(undo).items()} == {"客戶": True, "地址": False}


ONE_RULE = """recipe: 1
id: rules
inputs:
  a:
    columns:
      n: {aliases: [N], type: number}
validate:
  - where: "n > 100"
    message: 金額過大
output:
  from: a
  columns: [n]
"""
RULE_INSERTED = ONE_RULE.replace("validate:\n", "validate:\n  - where: \"n < 0 OR n > 500\"\n    message: 金額超出合理範圍\n")


def _checks(result):
    return {i["message"]: i for i in result["issues"] if i["stage"] == "validate"}


def test_confirmation_follows_the_rule_not_its_position(client):
    run = _run_rows(client, ONE_RULE, [["N"], [1000]]).json
    key = _checks(run)["金額過大"]["key"]
    _post(client, f"/api/runs/{run['run_id']}/dismiss", {"keys": [key]})
    assert _post(client, "/api/recipes", {"text": RULE_INSERTED}).status_code == 200   # 在前面插入一條規則
    again = _post(client, f"/api/runs/{run['run_id']}/rerun").json
    checks = _checks(again)
    assert checks["金額過大"]["dismissed"] and not checks["金額超出合理範圍"]["dismissed"]
    assert again["status"] == "review"


def test_old_rule_position_confirmations_are_migrated_once(client):
    run = _run_rows(client, ONE_RULE, [["N"], [1000]]).json
    review = server._runs[run["run_id"]]["review"]

    def old_keys(r):
        r.set_dismissed("check0|a|a:2|", True)     # 0.2.3 以前用規則的位置當代碼
        r.set_dismissed("check5|a|a:2|", True)     # 已經沒有第 6 條規則，不能留著等之後套到別條

    review.update(old_keys)
    again = _post(client, f"/api/runs/{run['run_id']}/rerun").json
    assert _checks(again)["金額過大"]["dismissed"]
    saved = json.loads(review.path.read_text(encoding="utf-8"))["dismissed"]
    assert saved == [_checks(again)["金額過大"]["key"]]
    assert _post(client, "/api/recipes", {"text": RULE_INSERTED}).status_code == 200
    later = _post(client, f"/api/runs/{run['run_id']}/rerun").json
    assert _checks(later)["金額過大"]["dismissed"] and not _checks(later)["金額超出合理範圍"]["dismissed"]
