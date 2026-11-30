# Normalize 警示定位修正規格（0.2.3）

問題回報：Normalize 有問題（無法解析、必填空白、不在對照表、取不到內容）時，沒有可靠的方式跳到出問題的那一列、那一格。先讀 `CLAUDE.md`、`app/dataprocessor/engine/pipeline.py`（`load`、`_normalize`、`build_output`）、`app/dataprocessor/web/app.js`（`renderIssues`、`issueLine`、`selectRow`、`sourcePlace`、`cellPlace`、`openSource`）。

共通限制照舊：Vanilla JS/CSS、CSP、只用 Stageshow token、資料一律 `textContent`、台灣繁體中文、不用破折號。

---

## 0. 現況與原因（0.2.2，commit 6138cd2）

Normalize 的警示是掛在**輸入表的列**（`issue.rid` = `表:列` 或 `表:工作表:列`，`issue.table`、`issue.column` 是輸入欄位）。介面只靠「輸出列」去找它，所以有四個洞：

1. **輸出裡沒有這一列就完全沒有連結。** `renderIssues()` 用 `rowOf`（輸出列的 `row.issues`）找列，`build_output()` 的 `index` 只收得到有出現在輸出的 `_rid`／`_rid_<match>`。配對的右表沒配到的列、彙總後沒有帶 `_rid` 的輸出、被別的配對吃掉的列，警示就只剩一行文字，`issue-row` 沒有任何按鈕。
2. **列號是錯的那一張表。** 連結文字用 `row.row`，那是輸出列的 `_row`，也就是**左表**的列號。右表（例如發票）第 5 列解析失敗、配到報關單第 3 列，清單顯示「第 3 列」，使用者去發票找第 3 列會找錯。
3. **點了不一定看得到。** 連結是 `goTo({ tab: "rows", filter: "all", selected })`：不清掉 `state.search`（搜尋中的話那一列被濾掉）、不捲動（`selectRow()` 有 `scrollIntoView`，這裡沒用它）、超過 2000 列時那一列可能不在 `slice(0, 2000)` 裡。
4. **沒有回原始 Excel 的入口。** 警示本身就有 `rid + column`，`cellPlace([rid, column])` 算得出原始儲存格，但 `issueLine()` 沒有「看原始資料」。

後端不用改：`Issue.to_json()` 已經有 `rid`、`table`、`column`，`inputs[*].positions` 也已經有每張工作表的表頭與欄位位置。

## 1. 共用函式：`issuePlace(issue)` 與 `revealRow(rid, column)`

在 `app.js` 加兩個函式，所有「跳到那一列」都走這裡，不要各處自己 `goTo`。

```js
/* 警示發生在原始 Excel 的哪裡：有欄位就到那一格，沒有就到那一列 */
function issuePlace(issue) {
  if (!issue.rid || !issue.table || !state.result.inputs[issue.table]) return null;   // mapping／validate 的 rid 是輸出列，不處理
  return (issue.column && cellPlace([issue.rid, issue.column])) || sourcePlace(issue.rid);
}

/* 到「結果」看某一列：清搜尋、篩選改全部、選到、捲到畫面中間、那一格閃一下 */
function revealRow(rid, column = null) { ... }
```

`revealRow` 規則：

- `goTo({ tab: "rows", filter: "all", search: "", selected: rid, reveal: { rid, column } })`；`renderRows()` 畫完後由 `applyReveal()` 捲動與閃格，所以 pop out 的視窗收到同樣的 `changes` 也會照做。
- 那一列在 `visibleRows()` 的第 2000 列之後：把它排進顯示範圍（`renderRows` 的 slice 改成「前 2000 列，加上 `state.selected` 那一列」，表格下方原本的「只顯示前 2000 列」提示保留）。
- render 後 `requestAnimationFrame` 捲到 `tr.selected`（`block: "center"`）；`reveal.column` 有值時，找 `td[data-col="<欄名>"]` 加 `cell-focus` class，1.2 秒後移除（動畫用既有 token，`prefers-reduced-motion` 時只留外框不閃）。`td` 現在沒有 `data-col`，在 `renderRows` 補上。
- `state.reveal` 用一次就清掉，不寫進 `viewState()`。
- pop out 時 `goTo` 已經會轉交給對的視窗，`revealRow` 不用另外處理；轉交過去的 `changes` 裡帶著 `reveal`，另一個視窗照樣捲動與閃。

## 2. 警示清單（`renderIssues`）

每一則 Normalize／Load 警示，`issue-actions` 依序：

| 按鈕 | 出現條件 | 行為 |
|---|---|---|
| `發票 第 5 列`（輸入表標籤 + 輸入列號，多工作表時 `發票・2月 第 5 列`） | `issuePlace(issue)` 有值 | `openSource(place, 按鈕)`：在按鈕旁跳出原始資料小卡，標出那一格 |
| `看結果的這一列` | 找得到輸出列 | `revealRow(row.rid, issue.out_columns[0] ?? null)` |
| 說明文字（`.muted`）「這一列沒有出現在結果裡」 | 找不到輸出列 | 無 |

- 列號一律來自 `issuePlace`，不再用 `row.row`。Validate、Mapping 的警示（rid 是輸出列）維持現在的「第 N 列」連結，但改走 `revealRow`（修洞 3）。
- 一則警示對到多個輸出列（一對多展開）：`看結果的這一列` 到第一列，按鈕 `title` 寫「共 n 列，到第一列」。`rowOf` 現在是後寫蓋前寫，改成收集陣列。
- 「沒有出現在結果裡」的原因引擎不知道，不要猜（不寫「因為沒配對到」）。

## 3. 單列細節（drawer）裡的警示

`issueLine(issue, extra, inline=true)` 在細節裡也加「看原始資料」（條件同上，`issuePlace` 有值才出現），和儲存格上的原始資料小卡同一個 `openSource`。右表欄位的問題在細節裡也能直接回發票那一格。

## 4. 流程卡片

Normalize 卡片的「查看」維持到「所有警示」並套 `issueFocus`，不另外做「只有一格就直接過去」：卡片的「查看」一律到同一批警示（`test_stage_cards_link_to_rows` 的既有設計），定位交給警示清單上的按鈕。

## 5. 鍵盤

「所有警示」分頁裡，焦點在某一則警示時按 `Enter` = 第一個定位按鈕（有輸出列走 `revealRow`，否則開完整原始資料 `showSheet(issuePlace(issue))`）。不新增其他快捷鍵。

---

## 6. 測試

`tests/ui/test_review.py`（`--ui`）新增：

1. **右表的解析問題列號正確**：在測試用 recipe／活頁簿造一列右表（發票）金額寫成無法解析、且有配到左表。清單上的定位按鈕文字是發票的列號，不是報關單的列號；點下去小卡標出的儲存格等於 `cellPlace([rid, column]).cell`。
2. **沒出現在結果的列也能定位**：右表另造一列沒配到、必填空白。清單上有原始資料按鈕、有「這一列沒有出現在結果裡」，沒有「看結果的這一列」。
3. **搜尋中、在 2000 列之後也看得到**：先在結果搜尋一個不相干的字，再從警示按「看結果的這一列」→ 搜尋框清空、`tr.selected` 在 `.table-wrap` 可視範圍內、目標格有 `cell-focus`。另用 2100 列的活頁簿，對第 2050 列的警示做同樣檢查。
4. **pop out**：結果分頁 pop out 時，從主視窗的警示按「看結果的這一列」→ pop out 視窗選到並捲到那一列。

`tests/test_engine.py`：不需新增（後端沒改）；如果 1、2 的 fixture 放在引擎測試比較好造，加一個斷言 Normalize 警示的 `rid` 屬於右表、`column` 是輸入欄位名，作為介面測試的前提。

既有測試裡寫死「第 N 列」文字的（`grep -n "第 .* 列" tests/ui`）依新文字更新。

## 7. 發布

- 版本 0.2.3，`CHANGELOG.md` 一條：「所有警示：整理（Normalize）的問題可以直接跳到原始資料的那一格，列號改為問題所在那張表的列號」。
- `whatsnew.json` 加 0.2.3（`items` 先留空，像 0.2.2；要加導覽需要在 `spotlights.js` 新增 spotlight id）。
- 使用手冊「一次確認很多筆」補一句定位按鈕的說明，重建 `app/user-guide.html`。截圖之後再用 `scripts/make_manual_screens.py` 重拍。
- 介面測試放在 `tests/ui/test_locate.py`。
