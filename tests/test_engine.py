"""引擎的行為：範例 recipe 的完整流程、多策略配對、對照表、人工決定與沙箱。"""
from pathlib import Path

import pytest

from dataprocessor.engine import RecipeError, load_recipe, run
from dataprocessor.engine.export import export
from dataprocessor.engine.pipeline import _Run, check_codes
from dataprocessor.engine.review import MappingStore, ReviewStore
from dataprocessor.engine.recipe import Extract
from dataprocessor.engine.textnorm import extract_with_rule, key, parse_date, parse_integer, parse_number
from dataprocessor.engine.workbook import read_workbook

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "app" / "examples" / "workspace"
RECIPE = EXAMPLES / "recipes" / "invoice-declaration.yaml"
SAMPLE = EXAMPLES / "samples" / "範例_發票與報關單.xlsx"
CHECK0 = check_codes(load_recipe(RECIPE.read_text(encoding="utf-8")))[0]   # 第一條驗證規則（金額不同）的代碼


@pytest.fixture
def env(tmp_path):
    recipe = load_recipe(RECIPE.read_text(encoding="utf-8"))
    sheets = read_workbook(SAMPLE)

    def execute():
        review = ReviewStore(tmp_path / "reviews", recipe.id, "test")
        mappings = MappingStore(tmp_path / "mappings", recipe.id)
        return run(recipe, sheets, review, mappings, tmp_path / "scratch"), review, mappings

    return execute


def _row(result, number):
    return next(r for r in result["output"]["rows"] if r["row"] == number)


def _messages(result, row):
    return [result["issues"][i]["message"] for i in row["issues"]]


def test_parsers():
    assert parse_number("USD 1,234.50") == 1234.5
    assert parse_number("(150)") == -150
    assert parse_number("１２０") == 120
    assert parse_number("12%") == 0.12
    assert parse_number("約 300") is None          # 不猜測
    assert parse_number("12KG") is None
    assert parse_number("12KG", strip=["KG"]) == 12
    assert parse_date("115/01/06").isoformat() == "2026-01-06"
    assert parse_date("2026年1月7日").isoformat() == "2026-01-07"
    assert parse_date("2026-02-30") is None
    assert key("空 運") == key("空運") and key("AIr") == key("ＡＩＲ")


def test_example_pipeline(env):
    result, _, _ = env()
    assert result["status"] == "review"
    rows = result["output"]["rows"]
    assert len(rows) == 9                                      # 作廢那張被 Gate 排除
    assert result["excluded"][0]["label"] == "排除作廢發票"
    first = _row(result, 4)
    assert first["values"]["運送方式"] == "AIR" and first["values"]["台幣金額"] == 38520
    assert first["status"] == "ok"
    roc = _row(result, 5)                                      # 民國日期、USD 3,450.00、AIr
    assert roc["values"]["發票日期"] == "2026-01-06" and roc["values"]["金額"] == 3450
    assert roc["values"]["報單號碼"] == "AA15A0002"
    digits = _row(result, 7)                                   # 發票號碼只有 1004，靠第二個比對方式
    assert digits["values"]["報單號碼"] == "AA15A0004"
    unparsable = _row(result, 9)                               # 「約 300」留空，原始內容保留
    assert unparsable["values"]["金額"] is None
    assert any("約 300" in m for m in _messages(result, unparsable))


def test_issues_only_on_affected_cells(env):
    result, _, _ = env()
    mismatch = _row(result, 6)
    flagged = {c for i in mismatch["issues"] for c in result["issues"][i]["out_columns"]}
    assert flagged == {"金額", "報關金額"}
    unmapped = _row(result, 8)                                 # 陸運不在對照表：只提醒一次，不再重複「必填空白」
    messages = _messages(result, unmapped)
    assert sum("陸運" in m for m in messages) == 1
    assert not any("必填" in m for m in messages)


def test_ambiguous_match_then_manual_pick(env):
    result, review, _ = env()
    match = result["matches"][0]
    ambiguous = [r for r in match["rows"] if r["status"] == "ambiguous"]
    assert {r["left"] for r in ambiguous} == {"invoice:12", "invoice:13"}
    review.set_match("inv_decl", "invoice:12", ["declaration:6"])
    review.set_match("inv_decl", "invoice:13", ["declaration:7"])
    review.save()
    result, _, _ = env()
    assert _row(result, 12)["values"]["報單號碼"] == "AA15A0005"
    assert _row(result, 13)["values"]["報單號碼"] == "AA15A0006"
    assert _row(result, 12)["status"] == "confirmed"           # 人工處理過，是藍色的已確認，不是綠色的正確
    record = [i for i in result["issues"] if i["code"] == "match_manual" and i["rid"] == "invoice:12"]
    assert record and record[0]["resolved"] == "matched" and "declaration:6" in record[0]["note"]


def test_mapping_added_in_ui_is_reused(env):
    _, _, mappings = env()
    mappings.add("ship_mode", "陸 運", "SEA")                  # 寬鬆比對：「陸 運」也對得到「陸運」
    result, _, _ = env()
    assert _row(result, 8)["values"]["運送方式"] == "SEA"
    assert not result["unmapped"]
    added = [i for i in result["issues"] if i["code"] == "unmapped" and i["resolved"] == "mapped"]
    assert added and "SEA" in added[0]["note"]


def test_edits_keep_original_and_suppress_cell_issue(env):
    result, review, _ = env()
    review.set_edit("invoice:9", "金額", "約 300", 300.0)    # 介面會把當時看到的原始內容存成原值
    review.save()
    result, _, _ = env()
    row = _row(result, 9)
    assert row["values"]["金額"] == 300.0 and "金額" in row["edited"]
    assert row["values"]["台幣金額"] == 9630                   # 修改在讀進來時套用，後面的計算會重算
    kept = [result["issues"][i] for i in row["issues"] if "約 300" in result["issues"][i]["message"]]
    assert kept and all(i["resolved"] == "edited" and i["dismissed"] for i in kept)   # 留下紀錄，但不算待處理
    assert "金額" not in row["raw"]
    normalize = next(s for s in result["stages"] if s["id"] == "normalize")
    assert normalize["status"] != "ok"                         # 有人工處理過，不是綠色
    review.set_edit("invoice:9", "金額", None, 300.0)          # 原值和目前資料不同時要提醒
    review.data["edits"]["invoice:9"]["金額"]["original"] = "約 400"
    review.save()
    result, _, _ = env()
    assert any("原始值已變更" in m for m in _messages(result, _row(result, 9)))


def test_export_blocks_formula_injection(env, tmp_path):
    from openpyxl import load_workbook

    result, _, _ = env()
    result["output"]["rows"][0]["values"]["品名"] = "=HYPERLINK(\"http://x\")"
    path = export(result, tmp_path / "out.xlsx")
    sheet = load_workbook(path)["整理結果"]
    cell = sheet.cell(row=2, column=3)
    assert cell.data_type == "s" and cell.value.startswith("=")
    assert {"整理結果", "待檢查", "配對明細", "排除", "對照待補"} <= set(load_workbook(path).sheetnames)


def test_recipe_problems_are_listed_together():
    text = RECIPE.read_text(encoding="utf-8")
    broken = text.replace("type: number, required: true}", "type: money, required: true}", 1)
    broken = broken.replace("left: invoice\n", "left: invoices\n", 1)
    with pytest.raises(RecipeError) as error:
        load_recipe(broken)
    joined = "\n".join(error.value.problems)
    assert "money" in joined or "只能是 text" in joined
    assert "invoices" in joined


def test_sql_is_sandboxed(env, tmp_path):
    text = RECIPE.read_text(encoding="utf-8")
    with pytest.raises(RecipeError):                           # 只能一段 SELECT
        load_recipe(text.replace("FROM with_fx", "FROM with_fx; DROP TABLE fx", 1))
    recipe = load_recipe(text.replace("FROM with_fx", "FROM with_fx, read_csv('/etc/passwd')", 1))
    result = run(recipe, read_workbook(SAMPLE), ReviewStore(tmp_path, recipe.id, "x"),
                 MappingStore(tmp_path, recipe.id), tmp_path / "scratch")
    assert result["status"] == "error"
    assert any("Permission" in i["message"] or "disabled" in i["message"] for i in result["issues"])


def test_yaml_on_is_not_boolean():
    recipe = load_recipe(RECIPE.read_text(encoding="utf-8"))
    assert recipe.match[0].strategies[0].on.startswith("l.")


def _variant(old: str, new: str):
    text = RECIPE.read_text(encoding="utf-8")
    assert old in text
    return load_recipe(text.replace(old, new, 1))


def _run_recipe(recipe, tmp_path):
    return run(recipe, read_workbook(SAMPLE), ReviewStore(tmp_path / "r", recipe.id, "x"),
               MappingStore(tmp_path / "m", recipe.id), tmp_path / "scratch")


MATCH_BLOCK = """    mode: one_to_one
    strategies:
      - label: 發票號碼相同"""


def test_many_to_many_expands_rows(tmp_path):
    recipe = _variant(MATCH_BLOCK, """    mode: many_to_many
    strategies:
      - label: 金額相同
        when: "l.amount = 500"
        on: "l.amount = r.amount"
      - label: 發票號碼相同""")
    result = _run_recipe(recipe, tmp_path)
    led = [r for r in result["output"]["rows"] if r["row"] in (12, 13)]
    assert len(led) == 4                                       # 兩張發票各對到兩張報關單
    assert len({r["rid"] for r in led}) == 4                   # 展開後每列仍有自己的代號，可以各自修改
    match = result["matches"][0]
    assert next(r for r in match["rows"] if r["left"] == "invoice:12")["rights"] == ["declaration:6", "declaration:7"]


def test_one_to_many_does_not_guess_shared_rows(tmp_path):
    recipe = _variant(MATCH_BLOCK, """    mode: one_to_many
    strategies:
      - label: 金額相同
        when: "l.amount = 500"
        on: "l.amount = r.amount"
      - label: 發票號碼相同""")
    result = _run_recipe(recipe, tmp_path)
    row = next(r for r in result["matches"][0]["rows"] if r["left"] == "invoice:12")
    assert row["status"] == "ambiguous" and row["rights"] == []   # 右表同時對到兩張發票，交給人決定


def test_many_to_many_combine_into_one_row(tmp_path):
    text = RECIPE.read_text(encoding="utf-8")
    text = text.replace(MATCH_BLOCK, """    mode: many_to_many
    rows: combine
    strategies:
      - label: 金額相同
        when: "l.amount = 500"
        on: "l.amount = r.amount"
      - label: 發票號碼相同""", 1)
    text = text.replace("bring: {decl_no: decl_no, decl_date: decl_date, decl_amount: amount, decl_ship: ship_mode}",
                        "bring: {decl_no: \"string_agg(r.decl_no, '、' ORDER BY r.decl_no)\", decl_date: max(r.decl_date), "
                        "decl_amount: sum(r.amount), decl_ship: any_value(r.ship_mode)}", 1)
    result = _run_recipe(load_recipe(text), tmp_path)
    assert result["status"] != "error", [i["message"] for i in result["issues"] if i["level"] == "error"]
    row = next(r for r in result["output"]["rows"] if r["row"] == 12)
    assert row["values"]["報單號碼"] == "AA15A0005、AA15A0006" and row["values"]["報關金額"] == 1000
    assert len([r for r in result["output"]["rows"] if r["row"] == 12]) == 1


def test_combine_requires_aggregate_bring():
    text = RECIPE.read_text(encoding="utf-8").replace("    mode: one_to_one\n", "    mode: one_to_one\n    rows: combine\n", 1)
    with pytest.raises(RecipeError):                           # combine 只能用在一對多或多對多
        load_recipe(text)


STACKED = """
recipe: 1
id: stacked
inputs:
  item:
    sheets: ["item_*"]
    sheet_column: {name: year, regex: "(\\\\d{4})"}
    columns:
      code: {aliases: [品號], required: true}
      price: {aliases: [單價], type: number, decimal: ","}
      info: {aliases: [說明]}
      origin: {source: info, extract: [{after: [產地, Origin], before: [規格]}, {line: 2}]}
      spec: {source: info, extract: {after: 規格}}
      last: {source: info, extract: {line: -1}}
      third: {source: info, extract: [{after: 等級}, {line: 3}]}
output:
  from: item
  columns:
    - {name: 年度, from: year}
    - {name: 品號, from: code}
    - {name: 單價, from: price, type: number}
    - {name: 產地, from: origin}
    - {name: 規格, from: spec}
    - {name: 最後一行, from: last}
    - {name: 第三行, from: third}
"""


def test_stacked_sheets_extract_and_decimal(tmp_path):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "invoice_2021"
    book.active.append(["發票號碼"])
    for year, rows in (("2021", [("A1", "1.000,02", "產地：台灣 規格：10mm"), ("A2", "12,5", "第一行\nJapan\n第三行")]),
                       ("2022", [("B1", "1.234.567,8", "ORIGIN = Vietnam"), ("B2", "1,000.5", "無說明")])):
        sheet = book.create_sheet(f"item_{year}")
        sheet.append(["品號", "單價", "說明"])
        for row in rows:
            sheet.append(list(row))
    path = tmp_path / "stacked.xlsx"
    book.save(path)
    recipe = load_recipe(STACKED)
    result = run(recipe, read_workbook(path), ReviewStore(tmp_path / "r", recipe.id, "x"),
                 MappingStore(tmp_path / "m", recipe.id), tmp_path / "scratch")
    rows = {r["values"]["品號"]: r for r in result["output"]["rows"]}
    assert set(rows) == {"A1", "A2", "B1", "B2"}                       # 兩張 item_ 工作表疊在一起，invoice_ 不讀
    assert rows["A1"]["values"]["年度"] == "2021" and rows["B1"]["values"]["年度"] == "2022"
    assert rows["A1"]["values"]["單價"] == 1000.02 and rows["B1"]["values"]["單價"] == 1234567.8
    assert rows["A2"]["values"]["單價"] == 12.5
    assert rows["B2"]["values"]["單價"] is None                          # 1,000.5 不是逗號小數的寫法，標記不猜
    assert rows["A1"]["values"]["產地"] == "台灣" and rows["A1"]["values"]["規格"] == "10mm"
    assert rows["A2"]["values"]["產地"] == "Japan"                        # 沒有關鍵字時改用第二個寫法（第 2 行）
    assert rows["B1"]["values"]["產地"] == "Vietnam"                      # 關鍵字不分大小寫，等號不帶進值
    assert rows["B2"]["values"]["產地"] is None and rows["B2"]["values"]["規格"] is None
    assert rows["A1"]["sheet"] == "item_2021"
    # 用第幾行取值時，回傳的「第幾種取法」不能被行號蓋掉（只有一種取法、取最後一行時原本會當掉）
    assert rows["A2"]["values"]["最後一行"] == "第三行" and rows["A1"]["values"]["最後一行"] == "產地:台灣 規格:10mm"
    assert rows["A2"]["values"]["第三行"] == "第三行"
    assert extract_with_rule("a\nb\nc", [Extract(line=-1)]) == ("c", 0)
    assert extract_with_rule("a\nb\nc", [Extract(after=["x"]), Extract(line=3)]) == ("c", 1)
    assert extract_with_rule("a", [Extract(line=5)]) == (None, None)


def test_yaml_anchors_aliases_and_tags_are_refused():
    base = RECIPE.read_text(encoding="utf-8")
    for bad in ("description: &d hello\nx: *d\n", "description: !!python/object/apply:os.system [ls]\n",
                "description: !!str hello\n"):
        with pytest.raises(RecipeError):
            load_recipe(base.replace("description:", bad + "zzz:", 1))


def test_confirmed_match_leaves_todo_and_validate_card_counts_dismissed(env):
    result, review, _ = env()
    review.set_match("inv_decl", "invoice:12", ["declaration:6"])
    review.save()
    result, review, _ = env()
    row = next(r for r in result["matches"][0]["rows"] if r["left"] == "invoice:13")
    assert row["status"] == "review"                              # 另一筆用相似比對配到，待確認
    keys = [i["key"] for i in result["issues"] if i["code"] in ("match_review", CHECK0)]
    for issue_key in keys:
        review.set_dismissed(issue_key, True)
    review.save()
    result, _, _ = env()
    row = next(r for r in result["matches"][0]["rows"] if r["left"] == "invoice:13")
    assert row["status"] == "confirmed"                           # 確認後不再算待處理
    assert result["matches"][0]["counts"]["review"] == 0
    validate = next(s for s in result["stages"] if s["id"] == "validate")
    flagged = sum(1 for i in result["issues"] if i["code"] == CHECK0)   # 範例有兩列金額和報關金額不同
    assert flagged == 2
    assert validate["status"] == "confirmed" and validate["summary"] == f"已處理 {flagged} 列"
    assert validate["checks"][0]["done"] == validate["checks"][0]["rows"] == flagged


def test_same_right_row_assigned_twice_is_flagged(env):
    _, review, _ = env()
    review.set_match("inv_decl", "invoice:12", ["declaration:6"])
    review.set_match("inv_decl", "invoice:13", ["declaration:6"])
    review.save()
    result, _, _ = env()
    assert any(i["code"] == "manual_shared" and i["rid"] == "invoice:13" for i in result["issues"])


def test_stage_cards_follow_the_same_rule_as_tabs(env):
    result, review, _ = env()
    match = result["matches"][0]
    todo = [r["left"] for r in match["rows"] if r["open"]]
    stage = next(s for s in result["stages"] if s["id"] == "match")
    assert stage["summary"] == f"{len(todo)} 列待處理" and match["counts"]["todo"] == len(todo)
    first = todo[0]                                                  # 只確認一列，卡片仍是待處理，數字少一
    key = next(i["key"] for i in result["issues"] if i["rid"] == first and i["stage"] == "match")
    review.set_dismissed(key, True)
    review.save()
    result, _, _ = env()
    stage = next(s for s in result["stages"] if s["id"] == "match")
    assert stage["status"] == "review" and stage["summary"] == f"{len(todo) - 1} 列待處理"
    row = next(r for r in result["matches"][0]["rows"] if r["left"] == first)
    assert row["acknowledged"] and not row["open"]


def test_validate_fixed_by_edit_stays_as_record(env):
    result, review, _ = env()
    flagged = [i for i in result["issues"] if i["code"] == CHECK0 and not i["dismissed"]]
    assert flagged
    rid = flagged[0]["rid"]
    for issue in flagged:                                         # 每一列都改成和報關金額一樣
        row = next(r for r in result["output"]["rows"] if r["rid"] == issue["rid"])
        review.set_edit(issue["rid"], "金額", row["values"]["金額"], row["values"]["報關金額"])
    review.save()
    result, _, _ = env()
    kept = [i for i in result["issues"] if i["code"] == CHECK0 and i["rid"] == rid]
    assert kept and kept[0]["resolved"] == "edited" and kept[0]["dismissed"]
    validate = next(s for s in result["stages"] if s["id"] == "validate")
    assert validate["status"] == "confirmed"                      # 藍色，不是綠色
    review.set_edit(rid, "金額", None, None)                      # 還原後又變回需檢查
    review.save()
    result, _, _ = env()
    assert any(i["code"] == CHECK0 and i["rid"] == rid and not i["dismissed"] for i in result["issues"])


def test_left_by_elimination_after_manual_pick_needs_review(env):
    """兩列一模一樣、候選也相同：人工指定其中一列後，另一列只剩一筆，不能自動算成功（綠色）。"""
    recipe_text = RECIPE.read_text(encoding="utf-8").replace("        review: true\n", "", 1)
    recipe = load_recipe(recipe_text)
    assert not any(s.review for m in recipe.match for s in m.strategies)   # 不靠 recipe 的 review 設定
    import tempfile
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        review = ReviewStore(temp / "r", recipe.id, "x")
        sheets = read_workbook(SAMPLE)
        result = run(recipe, sheets, review, MappingStore(temp / "m", recipe.id), temp / "s")
        rows = {r["left"]: r for r in next(m for m in result["matches"] if m["name"] == "inv_decl")["rows"]}
        assert rows["invoice:12"]["status"] == rows["invoice:13"]["status"] == "ambiguous"
        review.set_match("inv_decl", "invoice:12", ["declaration:6"])
        review.save()
        result = run(recipe, sheets, review, MappingStore(temp / "m", recipe.id), temp / "s")
        rows = {r["left"]: r for r in next(m for m in result["matches"] if m["name"] == "inv_decl")["rows"]}
        assert rows["invoice:12"]["status"] == "manual"
        other = rows["invoice:13"]
        assert other["status"] == "review" and other["rights"] == ["declaration:7"] and other["open"]
        assert "人工配給別列" in other["why"]
        assert _row(result, 13)["status"] == "review"                 # 結果表也是需檢查，不是綠色


def test_save_retries_when_windows_refuses_replace(tmp_path, monkeypatch):
    """Windows 上防毒或索引剛好在讀檔時，os.replace 會被拒絕（WinError 5），要稍等再試。"""
    import os

    from dataprocessor.engine import review as review_module

    real = os.replace
    calls = {"n": 0}

    def flaky(source, target):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise PermissionError(5, "Access is denied")
        real(source, target)

    monkeypatch.setattr(review_module.os, "replace", flaky)
    monkeypatch.setattr(review_module.time, "sleep", lambda _s: None)
    store = ReviewStore(tmp_path, "r", "x")
    store.set_edit("a:1", "金額", "約 300", 300)
    store.save()
    assert calls["n"] == 4 and ReviewStore(tmp_path, "r", "x").data["edits"]["a:1"]["金額"]["value"] == 300

    monkeypatch.setattr(review_module.os, "replace", lambda *_a: (_ for _ in ()).throw(PermissionError(5, "denied")))
    with pytest.raises(PermissionError):
        store.save()
    assert not list((tmp_path / "r").glob("*.tmp"))                 # 失敗時不留下暫存檔


def test_run_continues_when_validate_memory_cannot_be_saved(env, monkeypatch):
    result, review, _ = env()
    assert any(i["code"] == CHECK0 for i in result["issues"])
    review.data["flagged"] = {}                                        # 讓驗證這次一定要存紀錄
    review.save()
    tried = []

    def refuse(self, *_args):
        tried.append(1)
        raise PermissionError(5, "denied")

    monkeypatch.setattr(ReviewStore, "set_flagged", refuse)
    result, _, _ = env()                                              # 驗證紀錄存不了，結果照樣出來
    assert tried and result["status"] in ("review", "ok") and result["output"]["rows"]


def test_numbers_reject_infinity_and_integers_are_exact():
    assert parse_number("1e999") is None and parse_number("-1e999") is None   # 無限大不是 JSON，也存不進 Excel
    assert parse_number("9" * 400) is None
    assert parse_number("1.2E+5") == 120000 and parse_number("-12.5%") == -0.125
    assert parse_integer("1e999") is None                                      # 以前會丟出 OverflowError
    assert parse_integer("9007199254740993") == 9007199254740993               # 超過 2^53 也不掉位數
    assert parse_integer("9223372036854775807") == 2 ** 63 - 1
    assert parse_integer("-9223372036854775808") == -2 ** 63
    assert parse_integer("9223372036854775808") is None                        # 超出資料庫 BIGINT
    assert parse_integer("-9223372036854775809") is None
    assert parse_integer("1,234") == 1234 and parse_integer("12.0") == 12 and parse_integer("12.5") is None
    assert parse_integer("1.000,0", decimal=",") == 1000 and parse_integer("(12)") == -12
    assert parse_integer("USD 1,200") == 1200 and parse_integer("12KG", strip=["KG"]) == 12
    assert parse_integer("150%") is None and parse_integer("200%") == 2


def test_unused_right_rows_collect_used_rows_once():
    class Counting(dict):
        calls = 0

        def values(self):
            Counting.calls += 1
            return super().values()

    decided = Counting({f"l:{i}": {"rights": [f"r:{i}"]} for i in range(50)})
    right = [f"r:{i}" for i in range(100)]
    assert _Run._unused_right(right, decided, set(), exclusive=False) == right[50:]
    assert Counting.calls == 1          # 以前每一列右表都重新收集一次，列數一多就是平方的時間


def test_stray_formatted_cell_far_right_does_not_widen_rows(tmp_path):
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill
    book = Workbook()
    sheet = book.active
    sheet.append(["N", None, "M"])
    sheet.append([1, None, 2])
    sheet.append([None, None, None, "x"])
    sheet.cell(row=1, column=16384).fill = PatternFill("solid", fgColor="FFFF00")   # XFD1 只有底色
    path = tmp_path / "wide.xlsx"
    book.save(path)
    rows = read_workbook(path)[0].rows
    assert rows == [["N", None, "M"], ["1", None, "2"], [None, None, None, "x"]]   # 欄位位置不變
