"""Normalize 警示的定位：列號是問題所在那張表的列號、一定能回原始資料、跳到結果時看得到那一列（0.2.3）。"""
from playwright.sync_api import expect


def _normalize_issues(ui):
    return ui.state("""state.result.issues
        .filter(i => i.stage === 'normalize' && i.level === 'review' && i.rid && i.table)
        .map(i => ({ id: i.id, rid: i.rid, table: i.table, column: i.column, place: issuePlace(i),
                     rows: rowsOfIssue(i).map(r => r.rid) }))""")


def test_normalize_issue_shows_its_own_row_and_source(ui):
    page = ui.run_sample()
    issues = _normalize_issues(ui)
    assert issues, "範例要有整理（Normalize）的警示"
    page.click(".tab:has-text('所有警示')")
    page.click(".chip:has-text('全部')")
    for issue in issues:
        place = issue["place"]
        assert place, f"{issue['rid']} 算不出原始資料位置"
        # 列號來自警示自己的列代號，不是輸出列的列號
        assert place["row"] == int(issue["rid"].split("|")[0].split(":")[-1])
        line = page.locator(f".issue-row[data-issue='{issue['id']}']")
        source = line.locator("[data-guide='issue-source']")
        expect(source).to_contain_text(f"第 {place['row']} 列")
        if issue["rows"]:
            expect(line.locator("[data-guide='issue-goto-row']")).to_have_count(1)
        else:
            expect(line).to_contain_text("這一列沒有出現在結果裡")
    first = page.locator(f".issue-row[data-issue='{issues[0]['id']}'] [data-guide='issue-source']")
    first.click()
    expect(page.locator("#peek")).to_be_visible()
    # 警示清單的按鈕靠左：小卡從按鈕往右展開，不蓋住左欄
    button, card = first.bounding_box(), page.locator("#peek").bounding_box()
    if button["x"] + button["width"] < card["width"] + 12:
        assert card["x"] >= button["x"] - 1, "小卡不應該往左蓋住左欄"
    ui.shot("issue-source-peek")


def test_goto_row_clears_search_and_scrolls(ui):
    page = ui.run_sample()
    target = next((i for i in _normalize_issues(ui) if i["rows"]), None)
    assert target, "範例要有出現在結果裡的整理警示"
    # 先搜尋一個不相干的字：那一列被濾掉
    page.locator("input.search[data-key='rows']").fill("找不到的字zzz")
    ui.settle()
    page.click(".tab:has-text('所有警示')")
    page.click(".chip:has-text('全部')")
    page.locator(f".issue-row[data-issue='{target['id']}'] [data-guide='issue-goto-row']").click()
    ui.settle()
    assert ui.state("state.tab") == "rows" and ui.state("state.search") == ""
    selected = page.locator("table.grid tr.selected")
    expect(selected).to_have_attribute("data-rid", target["rows"][0])
    expect(selected).to_be_in_viewport()


def test_enter_on_issue_locates(ui):
    page = ui.run_sample()
    target = next((i for i in _normalize_issues(ui) if i["rows"]), None)
    assert target
    page.click(".tab:has-text('所有警示')")
    page.click(".chip:has-text('全部')")
    line = page.locator(f".issue-row[data-issue='{target['id']}']")
    line.focus()
    line.press("Enter")
    ui.settle()
    assert ui.state("state.tab") == "rows" and ui.state("state.selected") == target["rows"][0]


def test_drawer_issue_has_source_link(ui):
    page = ui.run_sample()
    target = next((i for i in _normalize_issues(ui) if i["rows"]), None)
    assert target
    page.click(".chip:has-text('全部')")
    page.locator(f"table.grid tbody tr[data-rid='{target['rows'][0]}']").click()
    ui.settle()
    expect(page.locator("#drawer [data-guide='issue-source']").first).to_be_visible()
