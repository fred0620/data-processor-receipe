"""版面：不同螢幕寬度下不會撐破、多行儲存格與細節不會讓版面亂掉。截圖存在 tests/ui/screens/ 給人看。"""
from __future__ import annotations

import pytest

OVERFLOW = "document.documentElement.scrollWidth - document.documentElement.clientWidth"


@pytest.mark.parametrize("width,height", [(1024, 700), (1440, 900), (1920, 1080)])
def test_no_page_overflow(ui, width, height):
    ui.context.pages[0].set_viewport_size({"width": width, "height": height})
    page = ui.run_sample()
    assert ui.state(OVERFLOW) <= 0, "整頁出現橫向捲軸"
    ui.row("INV-1003").click()
    ui.settle()
    assert ui.state(OVERFLOW) <= 0, "打開細節後整頁出現橫向捲軸"
    box = page.locator("#drawer").bounding_box()
    assert box["x"] + box["width"] <= width + 1, "細節面板超出視窗"
    # 表格太寬時在自己的區塊裡捲動，不會把頁面撐開
    wrap = page.locator(".table-wrap").evaluate("e => getComputedStyle(e).overflowX")
    assert wrap in ("auto", "scroll")
    ui.shot(f"layout-{width}")


def test_multiline_cells_stay_tidy(ui):
    page = ui.run_sample()
    page.click(".chip:has-text('全部')")
    plain = ui.row("INV-1001").bounding_box()["height"]
    one_line = ui.row("INV-1003").bounding_box()["height"]
    assert abs(one_line - plain) <= 2, "壓成一行時，多行的格子不應該讓這一列變高"
    ui.view('換行')
    cell = ui.row("INV-1003").locator("td .cell-text").nth(2)
    lines = cell.evaluate("e => Math.round(e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight))")
    assert 2 <= lines <= 4, f"換行顯示最多 4 行，實際 {lines} 行"
    ui.shot("multiline-wrap")
    ui.view('換行')
    ui.row("INV-1003").click()
    area = ui.field("品名").locator("textarea")
    # 文字框在下一個畫面更新（requestAnimationFrame）才長高，等它長好再量；慢的電腦（例如公司的 Windows）也一樣
    page.wait_for_function("""() => { const e = document.querySelector("#drawer textarea[data-guide='field-品名']");
        return e && e.offsetHeight > 40; }""", timeout=3000)
    assert area.evaluate("e => e.offsetHeight") > 40, "細節的文字框要長高顯示多行"
    assert area.evaluate("e => e.offsetHeight") <= 222, "文字框最高 220px，太長就捲動"


def test_dialog_fits_small_screen(ui):
    ui.context.pages[0].set_viewport_size({"width": 1024, "height": 640})
    page = ui.open()
    page.click("#recipeList .recipe-item")
    page.click("#recipeList button:has-text('查看')")
    page.wait_for_selector("#dialog .explain")
    box = page.locator("#dialog").bounding_box()
    assert box["y"] >= 0 and box["y"] + box["height"] <= 641, "對話框超出視窗高度"
    assert page.locator("#dialog button:has-text('關閉')").is_visible()
    ui.shot("dialog-small")


def _drag(page, selector, dx):
    box = page.locator(selector).bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + 200
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx / 2, y, steps=4)
    page.mouse.move(x + dx, y, steps=4)
    page.mouse.up()


def test_panes_resize_collapse_and_remember(ui):
    # 夠寬，細節加寬後中間仍有 900px，左欄不會被暫時收起（太窄時的行為見 test_fit）
    ui.context.pages[0].set_viewport_size({"width": 1920, "height": 900})
    page = ui.run_sample()
    width = lambda sel: round(page.locator(sel).bounding_box()["width"])   # noqa: E731
    side = width(".setup")
    _drag(page, "#sideSplit", 120)
    assert abs(width(".setup") - (side + 120)) <= 4, "拖曳左欄的邊界要能調整寬度"
    _drag(page, "#sideSplit", -600)
    assert width(".setup") == 200, "左欄最窄 200px"
    page.dblclick("#sideSplit")
    assert width(".setup") == 272, "連按兩下恢復預設"
    page.focus("#sideSplit")
    page.keyboard.press("ArrowRight")
    assert width(".setup") == 288, "鍵盤左右鍵也能調整"
    # 細節面板
    ui.row("INV-1003").click()
    drawer = width("#drawer")
    _drag(page, "#drawerSplit", -200)
    assert abs(width("#drawer") - (drawer + 200)) <= 4, "拖曳細節的邊界要能調整寬度"
    work = width(".work")
    assert work >= 360, "中間至少留 360px"
    # 記在瀏覽器：重新整理後一樣
    page = ui.run_sample()
    assert width(".setup") == 288
    ui.row("INV-1003").click()
    assert abs(width("#drawer") - (drawer + 200)) <= 4
    # 左欄可以收起，結果變寬（先關掉細節：細節開著又太窄時，左欄本來就會暫時收起，見 test_fit）
    page.click("#drawerClose")
    result = width("#result")
    page.click("#sideToggle")
    assert width(".setup") == 0 and width("#result") > result + 200
    ui.shot("layout-collapsed")
    page.click("#sideToggle")
    assert width(".setup") == 288


def test_result_uses_full_width(ui):
    ui.context.pages[0].set_viewport_size({"width": 2200, "height": 1000})
    page = ui.run_sample()
    work = page.locator(".work").bounding_box()["width"]
    result = page.locator("#result").bounding_box()["width"]
    assert result >= work - 80, "結果區不固定最大寬度，用滿可用空間"


def test_controls_follow_stageshow(ui):
    page = ui.run_sample()
    # 次要按鈕透明（ghost），沒有白底和框線；強調色只給最主要的動作
    ghost = page.locator(".tab-tools button.ghost").first
    assert ghost.evaluate("e => getComputedStyle(e).backgroundColor") in ("rgba(0, 0, 0, 0)", "transparent")
    assert ghost.evaluate("e => getComputedStyle(e).boxShadow") == "none"
    page.click(".tab:has-text('配對')")
    for card in page.locator(".match-card").all():
        assert card.locator(".primary").count() <= 1, "一張配對卡片最多一個強調色按鈕"
    page.click(".tab:has-text('結果')")
    # 開或關的設定用開關（Toggle）
    page.click("summary:has-text('檢視')")
    wrap = page.locator(".menu-body [role=switch]:has-text('換行')")
    assert wrap.get_attribute("aria-checked") == "false"
    wrap.click()
    assert page.locator(".menu-body [role=switch]:has-text('換行')").get_attribute("aria-checked") == "true"
    assert page.locator("table.grid.wrap").count() == 1
    page.locator(".menu-body [role=switch]:has-text('換行')").click()
    page.click("summary:has-text('檢視')")
    # 工具列一行放得下（細節打開時也是）
    height = page.locator(".tab-body > .toolbar").first.bounding_box()["height"]
    assert height <= 40, f"結果表的工具列不應該折成兩行（{height}px）"
    # 警示裡的動作維持原本的文字連結
    assert page.locator("#drawer .issue .link:text-is('確認無誤')").count() >= 1
    # 進度（Meter）
    assert page.locator("#progress [role=meter]").count() == 1
    # 關閉用叉叉，有名字（滑過會顯示、螢幕閱讀器讀得到）
    close = page.locator("#drawerClose")
    assert close.inner_text().strip() == "" and close.get_attribute("aria-label") == "關閉細節"
    close.click()
    assert page.is_hidden("#drawer")
    page.click("#recipeList button:has-text('查看')")
    page.wait_for_selector("#dialog[open]")
    page.click("#dialog .dialog-close")
    assert page.locator("#dialog[open]").count() == 0
    unnamed = page.evaluate("""[...document.querySelectorAll('button')].filter(b => b.offsetParent && !b.textContent.trim()
        && !b.getAttribute('aria-label')).length""")
    assert unnamed == 0, "只有圖示的按鈕都要有名字"
    ui.shot("controls")


def test_narrow_viewport_below_900_stays_usable(ui):
    """375×740 與 800×600 時，歡迎卡完整在畫面內、指令條行動句不擠壓、「下一步」「關閉導覽」可點。"""
    for w, h in ((375, 740), (800, 600)):
        ui.page.set_viewport_size({"width": 1280, "height": 800})
        page = ui.open()
        page.set_viewport_size({"width": w, "height": h})
        page.wait_for_timeout(200)
        # 歡迎卡完整在畫面內
        welcome = page.locator(".welcome").bounding_box()
        assert welcome and welcome["x"] >= 0 and welcome["x"] + welcome["width"] <= w + 1
        # 開始導覽
        page.click('[data-guide="welcome-review"]')
        page.wait_for_selector("#missionStrip:not([hidden])")
        page.wait_for_timeout(250)
        action_box = page.locator("#missionStrip .mission-action").bounding_box()
        # 行動句寬度至少夠放 8 個中文字（約 112px）
        assert action_box and action_box["width"] >= 112, f"{w}x{h} 行動句太窄：{action_box}"
        assert page.locator('#missionStrip button:has-text("下一步")').is_visible()
        assert page.locator('#guideBar button:has-text("關閉導覽")').is_visible()
        page.click('#guideBar button:has-text("關閉導覽")')
        page.wait_for_timeout(200)
