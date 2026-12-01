"""依 recipe 執行整個流程，回傳給介面與匯出使用的結果。

Load → Gate → Normalize → Match → Transform → Validate → Mapping → Export

原則跟 pdf-mapper 一樣：判斷不了就標記，不猜測；解析失敗留空，原始內容保留在 raw；
人工修改保留原值；警示只標在實際受影響的欄位。
"""
from __future__ import annotations

import copy
import datetime as dt
import fnmatch
import hashlib
import logging
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .recipe import MODES, Column, Mapping, Recipe, RecipeError, quote
from .review import MappingStore, ReviewStore
from .sandbox import SQL_TYPES, Sandbox
from .textnorm import clean_text, extract_with_rule, halfwidth, key, parse_date, parse_integer, parse_number
from .workbook import Sheet, cell_text, data_rows, locate

MAX_CANDIDATES = 5     # 左表一列只對一列時，最多列出幾筆候選
MAX_MULTI = 200        # 左表一列可以對多列時，最多取幾列
STAGES = [
    ("load", "Load 讀取"), ("gate", "Gate 篩選"), ("normalize", "Normalize 整理"), ("match", "Match 配對"),
    ("transform", "Transform 計算"), ("validate", "Validate 驗證"), ("mapping", "Mapping 對照"),
    ("export", "Export 輸出"),
]

log = logging.getLogger("dataprocessor")


TYPE_LABELS = {"text": "文字", "number": "數字", "integer": "整數", "date": "日期"}
LEGACY_CHECK = re.compile(r"check(\d+)\|(.*)", re.DOTALL)   # 0.2.3 以前驗證警示的鍵，代碼是規則的位置


def edit_source(recipe: Recipe, rid: str, out_name: str) -> Column | None:
    """修改這一格時，實際會改到哪一個輸入欄位：輸出欄位直接取自輸入表時，修改在讀進來時就套用。
    執行時（_plan_edits）和存修改前的檢查（server.edit_cell）都用這裡，判斷才會一致。"""
    column = next((c for c in recipe.output.columns if c.name == out_name), None)
    if column is None or not column.expr.startswith('"'):
        return None
    spec = recipe.inputs.get(rid.split(":", 1)[0])
    return spec.columns.get(column.expr.strip('"')) if spec else None


def coerce_edit(column: Column, value) -> tuple[bool, object]:
    """把人工修改的值轉成輸入欄位的型別，規則和讀 Excel 時相同（strip、decimal、日期格式）。
    回傳（是否符合, 轉好的值）；空白一律符合，代表清空。"""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return True, None
    if column.type == "text":
        return True, value if isinstance(value, str) else _display(value)
    if column.type in ("number", "integer") and isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return False, None
        if column.type == "number":
            return True, float(value)
        text = str(int(value)) if float(value).is_integer() else str(value)
        parsed = parse_integer(text)
        return parsed is not None, parsed
    text = str(value)
    if column.type == "number":
        parsed = parse_number(text, column.strip, column.decimal)
    elif column.type == "integer":
        parsed = parse_integer(text, column.strip, column.decimal)
    else:
        parsed = parse_date(text, column.formats, column.roc)
    return parsed is not None, parsed


def check_codes(recipe: Recipe) -> list[str]:
    """每條驗證規則的代碼，確認無誤的紀錄靠它對回規則。由表與訊息算出，和 flagged 的記法（表|訊息）一致：
    recipe 插入或刪掉別的規則時，代碼不會跟著位置跑掉。表與訊息都相同的規則依出現順序加上 _2、_3。"""
    codes, seen = [], {}
    for check in recipe.validate:
        table = check.table or recipe.output.source
        base = "check_" + hashlib.sha256(f"{table}|{check.message}".encode("utf-8")).hexdigest()[:8]
        seen[base] = seen.get(base, 0) + 1
        codes.append(base if seen[base] == 1 else f"{base}_{seen[base]}")
    return codes


class _NoInput:
    columns: dict = {}


_NO_INPUT = _NoInput()


@dataclass
class Issue:
    level: str                       # error（無法執行）、review（需檢查）、notice（提示）
    stage: str
    code: str
    message: str
    rid: str | None = None           # 哪一列（輸入表的列代號）
    table: str | None = None
    column: str | None = None        # 來源欄位
    out_columns: list[str] = field(default_factory=list)  # 標在哪些輸出欄位
    dismissed: bool = False
    ref: str | None = None           # 相關的配對名稱，介面用來跳到配對畫面
    resolved: str | None = None      # 人工處理的方式：edited（修改）、mapped（補對照）、matched（指定配對）
    note: str | None = None          # 怎麼處理的，留在畫面上當紀錄

    @property
    def key(self) -> str:
        # Mapping 階段的警示沒有輸入表與欄位，只標在輸出欄位上：鍵要帶輸出欄位，
        # 否則同一列不同欄位的警示（例如兩個必填欄位都空白）會共用一個鍵，確認一個就全部確認。
        column = self.column or ("" if self.table else ",".join(self.out_columns))
        return f"{self.code}|{self.table or ''}|{self.rid or ''}|{column}"

    @property
    def legacy_key(self) -> str | None:
        """0.2.3 以前的鍵（沒有輸出欄位）。只有這次改了鍵的警示才有，用來接回舊的確認。"""
        if self.table or self.column or not self.out_columns:
            return None
        return f"{self.code}||{self.rid or ''}|"

    def to_json(self, index: int) -> dict:
        return {"id": index, "key": self.key, "level": self.level, "stage": self.stage, "code": self.code,
                "message": self.message, "rid": self.rid, "table": self.table, "column": self.column,
                "out_columns": self.out_columns, "dismissed": self.dismissed, "ref": self.ref,
                "resolved": self.resolved, "note": self.note}


class Mapper:
    """對照表查詢：recipe 寫好的對照，加上使用者在介面補的對照。比對用寬鬆鍵（全半形、大小寫、空白、標點）。"""

    def __init__(self, recipe: Recipe, store: MappingStore):
        self.specs = recipe.mappings
        self.tables: dict[str, dict[str, str]] = {}
        self.added: dict[str, dict[str, str]] = {}
        self.allowed: dict[str, list[str] | None] = {}
        self.store = store
        for name, spec in self.specs.items():
            table: dict[str, str] = {}
            for target, variants in spec.entries.items():
                table[key(target)] = target
                for variant in variants:
                    table[key(variant)] = target
            allowed = None if spec.values is None else [*spec.values, *(v for v in store.values(name) if v not in spec.values)]
            self.allowed[name] = allowed
            for value in allowed or []:
                table.setdefault(key(value), value)
            added = {k: e["target"] for k, e in store.entries(name).items() if isinstance(e, dict) and "target" in e}
            table.update(added)
            self.tables[name] = table
            self.added[name] = added
        self.unmapped: dict[tuple[str, str], dict] = {}

    def origin(self, name: str, value: str) -> str:
        """這個對照是 recipe 寫好的，還是使用者在畫面上補的。"""
        return "你在畫面上補的對照" if key(value) in self.added.get(name, {}) else "recipe 裡的對照"

    def is_added(self, name: str, value: str) -> bool:
        return key(value) in self.added.get(name, {})

    def lookup(self, name: str, value: str, place: str) -> str | None:
        spec: Mapping = self.specs[name]
        target = self.tables[name].get(key(value))
        allowed = self.allowed[name]
        if target is not None and (allowed is None or target in allowed):
            return target
        entry = self.unmapped.setdefault((name, key(value)), {
            "mapping": name, "raw": value, "count": 0, "places": [], "missing": spec.missing,
            "allowed": allowed})
        entry["count"] += 1
        if place not in entry["places"]:
            entry["places"].append(place)
        return None


class _Run:
    def __init__(self, recipe: Recipe, review: ReviewStore, mappings: MappingStore):
        self.recipe = recipe
        self.review = review
        self.mapper = Mapper(recipe, mappings)
        self.issues: list[Issue] = []
        self.stages: dict[str, dict] = {sid: {"id": sid, "label": label, "status": "skip", "lines": [], "summary": ""}
                                        for sid, label in STAGES}
        self.inputs: dict[str, dict] = {}
        self.raw: dict[str, dict[str, dict]] = {}      # 輸入表 → rid → 原始文字
        self.excluded: list[dict] = []
        self.matches: list[dict] = []
        self.links: dict[str, dict[str, str]] = {}     # 配對名稱 → 帶過來的欄位（新名稱 → 右表欄位）
        self.output: dict = {"columns": [], "rows": []}
        self.blocked = False
        self.current = "load"
        self.labels: dict[str, dict[str, str]] = {}  # 輸入表 → 欄位 → 實際表頭文字（訊息用）
        self.cells: dict[tuple[str, str], list[str]] = {}   # 執行紀錄：(列代號, 欄位) → 經過
        self.gate_labels: dict[str, list[str]] = {}         # 輸入表 → 通過的篩選條件
        self.created: dict[str, tuple[str, str]] = {}       # 計算步驟產生的欄位 → (步驟名稱, 說明)
        self.check_hits: list[set[str]] = []                # 每條驗證規則標記到的列
        self.out_trail: dict[tuple[str, str], str] = {}     # 輸出欄位套對照表的經過
        self.check_info: list[dict] = []                    # 每條驗證規則（給流程卡片列出並連到警示）
        self.check_values: list[dict[str, list]] = []       # 每條驗證規則：標記到的列，規則用到的欄位當時的值（給「處理過程」）
        self.upstream = self._plan_edits()             # rid → 輸入欄位 → (輸出欄位, 修改紀錄)
        self.applied: dict[tuple[str, str], object] = {}  # 已在輸入階段套用的修改 (rid, 輸出欄位) → 原值
        self.rejected: set[tuple[str, str]] = set()       # 不符合輸入欄位型別、沒有套用的修改 (rid, 輸出欄位)

    # ---------- 共用 ----------

    def _plan_edits(self) -> dict[str, dict[str, tuple[str, dict]]]:
        """直接來自輸入表的欄位，修改在讀進來時就套用，後面的配對、計算、驗證都會用修改後的值重算。"""
        plan: dict[str, dict[str, tuple[str, dict]]] = {}
        for rid, changes in self.review.data["edits"].items():
            for out_name, change in changes.items():
                source = edit_source(self.recipe, rid, out_name)
                if source is not None:
                    plan.setdefault(rid, {})[source.name] = (out_name, change)
        return plan

    def _edited(self, rid: str) -> bool:
        """這一列（或由它展開的列）有沒有人工修改。"""
        return any(key == rid or key.startswith(rid + "|") for key in self.review.data["edits"])

    def stage(self, sid: str, line: str | None = None, status: str | None = None) -> None:
        stage = self.stages[sid]
        if stage["status"] == "skip":
            stage["status"] = "ok"
        if line:
            stage["lines"].append(line)
        rank = {"skip": 0, "ok": 1, "review": 2, "error": 3}
        if status and rank[status] > rank[stage["status"]]:
            stage["status"] = status

    def summary(self, sid: str, text: str) -> None:
        """卡片上的一句話摘要，細節放在 lines。"""
        self.stages[sid]["summary"] = text

    def fatal(self, problems: list[str], sid: str | None = None) -> None:
        sid = sid or self.current
        for problem in problems:
            self.issues.append(Issue("error", sid, "recipe", problem))
        self.stage(sid, status="error")
        self.blocked = True

    # ---------- Load + Normalize ----------

    def _locate(self, sheets: list[Sheet], spec) -> list | None:
        """找出這張輸入表要讀哪些工作表與表頭。sheets（萬用字元）時，符合的工作表全部都要讀。"""
        aliases = {c: col.aliases for c, col in spec.columns.items() if col.source is None}
        if not spec.sheets:
            found = locate(sheets, spec.sheet, spec.header_row, aliases)
            if found is None:
                where = f"工作表 {'、'.join(spec.sheet)}" if spec.sheet else "所有工作表"
                self.fatal([f"{spec.label}：在{where}裡找不到任何一個欄位的表頭"])
                return None
            return [found]
        matched = [s for s in sheets
                   if any(fnmatch.fnmatchcase(halfwidth(s.name).casefold(), halfwidth(p).casefold()) for p in spec.sheets)]
        if not matched:
            names = "、".join(s.name for s in sheets)
            self.fatal([f"{spec.label}：沒有工作表符合 {'、'.join(spec.sheets)}（這個檔案的工作表：{names}）"])
            return None
        result, problems = [], []
        for sheet in matched:
            found = locate([sheet], [], spec.header_row, aliases)
            if found is None:
                problems.append(f"{spec.label}：工作表「{sheet.name}」找不到任何一個欄位的表頭")
            else:
                result.append(found)
        if problems:
            self.fatal(problems)
            return None
        return result

    def load(self, sheets: list[Sheet], box: Sandbox) -> list[Issue]:
        pending: list[Issue] = []
        by_name = {s.name: s for s in sheets}
        for spec in self.recipe.inputs.values():
            targets = self._locate(sheets, spec)
            if targets is None:
                continue
            problems = []
            for found in targets:
                required = [c for c in found.missing if spec.columns[c].required]
                if required:
                    names = "、".join(f"{c}（{'/'.join(spec.columns[c].aliases)}）" for c in required)
                    problems.append(f"{spec.label}：工作表「{found.sheet}」第 {found.header_row} 列找不到必要欄位 {names}")
            if problems:
                self.fatal(problems)
                continue
            stacked = bool(spec.sheets)
            first = targets[0]
            self.labels[spec.name] = {c: first.headers.get(c, col.aliases[0]) if col.source is None
                                      else f"{first.headers.get(col.source, col.source)}（{c}）"
                                      for c, col in spec.columns.items()}
            rows = []
            self.raw[spec.name] = {}
            for found in targets:
                for column in found.missing:
                    self.issues.append(Issue("notice", "load", "missing_column",
                                             f"{spec.label} 在工作表「{found.sheet}」找不到欄位 {column}"
                                             f"（{'/'.join(spec.columns[column].aliases)}），整欄留空",
                                             table=spec.name, column=column))
                for number, raw in data_rows(by_name[found.sheet], found):
                    for name, column in spec.columns.items():
                        if column.source is not None:   # 同一格拆成多個欄位
                            raw[name] = raw.get(column.source)
                    rid = f"{spec.name}:{found.sheet}:{number}" if stacked else f"{spec.name}:{number}"
                    self.raw[spec.name][rid] = raw
                    row = {"_rid": rid, "_row": number, "_sheet": found.sheet}
                    if spec.sheet_column:
                        row[spec.sheet_column.name] = _sheet_value(found.sheet, spec.sheet_column)
                    for name, column in spec.columns.items():
                        before = len(pending)
                        row[name] = self.normalize(spec.name, column, raw.get(name), rid, pending)
                        if name in self.upstream.get(rid, {}):
                            out_name, change = self.upstream[rid][name]
                            ok, value = coerce_edit(column, change.get("value"))
                            if not ok:   # 舊版存下、型別不對的修改：不套用，用原始資料繼續，標記讓人重新修改
                                kind = TYPE_LABELS[column.type]
                                pending.append(Issue("review", "normalize", "edit_invalid",
                                                     f"{out_name} 人工修改的「{_short(_display(change.get('value')))}」"
                                                     f"不是{kind}，沒有套用，仍用原始資料；請重新修改或還原", rid=rid,
                                                     table=spec.name, column=name))
                                self.cells[(rid, name)].append(f"人工修改「{_short(_display(change.get('value')))}」"
                                                               f"不是{kind} → 沒有套用")
                                self.rejected.add((rid, out_name))
                                continue
                            now = _display(row[name]) if row[name] is not None else _display(raw.get(name))
                            for issue in pending[before:]:  # 人工修正過的格子：問題留著當紀錄，標成已處理
                                issue.resolved, issue.note = "edited", f"已人工修改為「{_short(_display(value))}」"
                            if now != _display(change.get("original")):
                                pending.append(Issue("review", "normalize", "edit_stale",
                                                     f"{out_name} 人工修改後，原始值已變更（原本「{_display(change.get('original'))}」，"
                                                     f"現在「{now}」）", rid=rid, table=spec.name, column=name))
                            row[name] = value
                            self.applied[(rid, out_name)] = change.get("original")
                    rows.append(row)
                self.stage("load", f"{spec.label}：工作表「{found.sheet}」第 {found.header_row} 列為表頭，"
                                   f"{sum(1 for r in rows if r['_sheet'] == found.sheet)} 列")
            types = {"_rid": "VARCHAR", "_row": "BIGINT", "_sheet": "VARCHAR",
                     **({spec.sheet_column.name: "VARCHAR"} if spec.sheet_column else {}),
                     **{name: SQL_TYPES[c.type] for name, c in spec.columns.items()}}
            box.load(spec.name, types, rows)
            # 每張工作表的表頭位置與欄位位置：介面用來回到原始 Excel 的那一列、那一格
            positions = {}
            for found in targets:
                columns = {c: found.columns[c] for c in spec.columns if c in found.columns}
                for c, col in spec.columns.items():
                    if col.source is not None and col.source in found.columns:
                        columns[c] = found.columns[col.source]
                positions[found.sheet] = {"header_row": found.header_row, "columns": columns}
            self.inputs[spec.name] = {"sheet": "、".join(t.sheet for t in targets), "sheets": [t.sheet for t in targets],
                                      "header_row": first.header_row, "rows": len(rows), "label": spec.label,
                                      "headers": first.headers, "missing": first.missing, "excluded": 0,
                                      "positions": positions}
        self.summary("load", f"{len(self.inputs)} 張表・{sum(i['rows'] for i in self.inputs.values())} 列")
        return pending

    def normalize(self, table: str, column: Column, raw: str | None, rid: str, pending: list[Issue]):
        """整理一格，同時記下經過（執行紀錄），使用者好奇時可以覆核。"""
        trail: list[str] = []
        value = self._normalize(table, column, raw, rid, pending, trail)
        self.cells[(rid, column.name)] = trail
        return value

    def _normalize(self, table: str, column: Column, raw: str | None, rid: str, pending: list[Issue], trail: list[str]):
        label = self.labels.get(table, {}).get(column.name, column.name)

        def flag(level: str, code: str, message: str) -> None:
            pending.append(Issue(level, "normalize", code, message, rid=rid, table=table, column=column.name))

        source = f"「{self.labels.get(table, {}).get(column.source, column.source)}」這一格" if column.source else "儲存格"
        if raw is None or str(raw).strip() == "":
            trail.append(f"{source}是空白")
            if column.required:
                flag("review", "required", f"{label} 是必填欄位，但這列是空白")
                trail.append("必填 → 標記需檢查")
            return None
        trail.append(f"{source}原本是「{_short(raw)}」")
        text = str(raw)
        if column.extract:
            text, index = extract_with_rule(text, column.extract)
            if text is None:   # 這一格沒有要找的內容；有時候有、有時候沒有是正常的，必填時才標記
                trail.append(f"試了 {len(column.extract)} 種取法都取不到 → 留空")
                if column.required:
                    flag("review", "extract", f"{label} 在儲存格裡找不到要取的內容（原始內容：{_short(raw)}）")
                return None
            way = f"第 {index + 1} 種取法（{_rule_label(column.extract[index])}）" if len(column.extract) > 1 else \
                _rule_label(column.extract[index])
            trail.append(f"用{way}取到「{_short(text)}」")
        for pattern, repl in column.replace if column.type != "text" else []:
            text = pattern.sub(repl, text)
        if column.type == "number":
            value = parse_number(text, column.strip, column.decimal)
        elif column.type == "integer":
            value = parse_integer(text, column.strip, column.decimal)
        elif column.type == "date":
            value = parse_date(text, column.formats, column.roc)
        else:
            value = clean_text(text, column.text, column.replace)
            if value is not None and value != text:
                trail.append(f"整理文字 → 「{_short(value)}」")
            if value is not None and column.map:
                mapped = self.mapper.lookup(column.map, value, f"{table}.{column.name}")
                if mapped is None:
                    kept = self._missing_map(column.map, value, flag)
                    trail.append(f"查對照表 {column.map}：找不到「{_short(value)}」 → "
                                 + {"ask": "留空，等你補對照", "keep": "保留原值", "blank": "留空"}[self.recipe.mappings[column.map].missing])
                    return kept
                trail.append(f"查對照表 {column.map}：「{_short(value)}」→ {mapped}（{self.mapper.origin(column.map, value)}）")
                if self.mapper.is_added(column.map, value):   # 原本不在對照表，是使用者補的：留下紀錄
                    pending.append(Issue("review", "normalize", "unmapped", f"「{value}」不在對照表 {column.map}，請補上對照",
                                         rid=rid, table=table, column=column.name, resolved="mapped",
                                         note=f"已補對照 → {mapped}"))
                value = mapped
            return value
        kind = {"number": "數字", "integer": "整數", "date": "日期"}[column.type]
        if value is None:
            hint = "；千分位或小數點寫法可能不同，可以在 recipe 設定 decimal" if column.type != "date" and "," in text and "." in text else ""
            flag("review", "parse", f"{label} 無法解析成{kind}，已留空（原始內容：{_short(text)}）{hint}")
            trail.append(f"讀不懂成{kind} → 留空並標記")
        else:
            shown = value.isoformat() if hasattr(value, "isoformat") else _display(value)
            if shown != str(text).strip():
                trail.append(f"讀成{kind} → {shown}")
        return value

    def _missing_map(self, name: str, value: str, flag) -> str | None:
        missing = self.recipe.mappings[name].missing
        if missing == "ask":
            flag("review", "unmapped", f"「{value}」不在對照表 {name}，請補上對照")
            return None
        if missing == "keep":
            flag("notice", "unmapped", f"「{value}」不在對照表 {name}，保留原值")
            return value
        flag("notice", "unmapped", f"「{value}」不在對照表 {name}，已留空")
        return None

    # ---------- Gate ----------

    def gate(self, box: Sandbox, pending: list[Issue]) -> None:
        excluded_rids: set[str] = set()
        for spec in self.recipe.gate:
            where = f"gate「{spec.label}」"
            condition = f"NOT COALESCE(({spec.keep}), FALSE)"
            rows = box.query(f"SELECT _rid, _row FROM {quote(spec.input)} WHERE {condition}", where)
            box.execute(f"DELETE FROM {quote(spec.input)} WHERE {condition}", where)
            for rid, number in rows:
                excluded_rids.add(rid)
                self.excluded.append({"input": spec.input, "rid": rid, "row": number, "label": spec.label,
                                      "values": self.raw.get(spec.input, {}).get(rid, {})})
            self.inputs[spec.input]["excluded"] += len(rows)
            self.gate_labels.setdefault(spec.input, []).append(spec.label)
            self.stage("gate", f"{spec.input}：{spec.label}，排除 {len(rows)} 列")
            if rows and len(rows) == self.inputs[spec.input]["rows"]:
                self.issues.append(Issue("review", "gate", "gate_all", f"{spec.input} 的每一列都被「{spec.label}」排除，"
                                         "條件可能寫錯", table=spec.input))
                self.stage("gate", status="review")
        if not self.recipe.gate:
            self.stage("gate", "沒有設定篩選條件")
        self.summary("gate", f"排除 {len(self.excluded)} 列" if self.recipe.gate else "未設定")
        kept = [issue for issue in pending if issue.rid not in excluded_rids]  # 被排除的列不提醒
        self.issues.extend(kept)
        counts: dict[str, int] = {}
        for issue in kept:
            counts[issue.code] = counts.get(issue.code, 0) + 1
        labels = {"parse": "無法解析", "required": "必填空白", "unmapped": "不在對照表",
                  "edit_invalid": "修改不符合型別", "edit_stale": "修改後原值變了"}
        for code, n in counts.items():
            self.stage("normalize", f"{labels.get(code, code)} {n} 格", "review")
        self.stage("normalize", None if counts else "所有欄位都已整理完成")
        self.summary("normalize", f"{sum(counts.values())} 格待處理" if counts else "完成")

    # ---------- Match ----------

    def match(self, box: Sandbox) -> None:
        for spec in self.recipe.match:
            self._match_one(box, spec)
        if not self.recipe.match:
            self.stage("match", "沒有設定配對")
        todo = sum(m["counts"]["ambiguous"] + m["counts"]["review"] + m["counts"]["unmatched"] for m in self.matches)
        self.summary("match", "未設定" if not self.recipe.match else f"{todo} 列待處理" if todo else "全部完成")

    def _match_one(self, box: Sandbox, spec) -> None:
        where = f"match「{spec.name}」"
        label = self.recipe.table_label(spec.name)
        right_label = self.recipe.table_label(spec.right)
        left, right = quote(spec.left), quote(spec.right)
        for table in (spec.left, spec.right):
            if "_rid" not in box.columns(table):
                raise RecipeError([f"{where}：表 {table} 沒有 _rid 欄位，transform 的 SELECT 要保留 _rid"])
        left_rids = list(dict.fromkeys(r[0] for r in box.query(f"SELECT _rid FROM {left}", where)))
        right_rids = {r[0] for r in box.query(f"SELECT _rid FROM {right}", where)}
        exclusive = spec.mode in ("one_to_one", "one_to_many")   # 右表每列只能給一個左表列
        decided: dict[str, dict] = {}
        used: set[str] = set()
        hand: set[str] = set()     # 人工指定給某一列的右表列
        box.execute("CREATE OR REPLACE TEMP TABLE __decided (rid VARCHAR)", where)
        box.execute("CREATE OR REPLACE TEMP TABLE __used (rid VARCHAR)", where)
        box.execute("CREATE OR REPLACE TEMP TABLE __hand (rid VARCHAR)", where)

        known = set(left_rids)
        for left_rid, chosen in self.review.data["matches"].get(spec.name, {}).items():
            if left_rid not in known:
                continue
            chosen = [chosen] if isinstance(chosen, str) and chosen else chosen if isinstance(chosen, list) else []
            lost = [rid for rid in chosen if rid not in right_rids]
            chosen = [rid for rid in chosen if rid in right_rids]
            if lost:
                self.issues.append(Issue("review", "match", "manual_lost",
                                         f"{label}：之前人工指定的 {'、'.join(lost)} 已不存在"
                                         + ("，改回自動比對" if not chosen else ""), rid=left_rid, table=spec.left, ref=spec.name))
                if not chosen:
                    continue
            self.issues.append(Issue("review", "match", "match_manual", f"{label}：人工指定配對",
                                     rid=left_rid, table=spec.left, ref=spec.name, resolved="matched",
                                     note="人工指定為沒有配對" if not chosen else f"人工指定配給 {'、'.join(chosen)}"))
            if not chosen:
                decided[left_rid] = {"status": "none", "rights": [], "how": "人工：沒有配對", "candidates": []}
            else:
                shared = [rid for rid in chosen if rid in used] if exclusive else []
                if shared:   # 右表一列只能給一個左表列，卻被人工指定給兩列
                    self.issues.append(Issue("review", "match", "manual_shared",
                                             f"{label}：{right_label} {'、'.join(shared)} 也被指定給另一列，"
                                             "一筆只能配給一列，請改掉其中一個", rid=left_rid, table=spec.left, ref=spec.name))
                decided[left_rid] = {"status": "manual", "rights": chosen, "how": "人工指定", "candidates": []}
                used.update(chosen)
                hand.update(chosen)
        box.insert_values("__decided", [(rid,) for rid in decided])
        box.insert_values("__used", [(rid,) for rid in used])
        box.insert_values("__hand", [(rid,) for rid in hand])

        stats: list[str] = []
        limit = MAX_MULTI if spec.multi else MAX_CANDIDATES
        for strategy in spec.strategies:
            swhere = f"{where} 的「{strategy.label}」"
            filters = ["l._rid NOT IN (SELECT rid FROM __decided)"]
            if strategy.when:
                filters.append(f"COALESCE(({strategy.when}), FALSE)")
            if exclusive:
                filters.append("r._rid NOT IN (SELECT rid FROM __used)")
            score = f"({strategy.best})" if strategy.best else "NULL"
            rows = box.query(
                f"SELECT lr, rr, score, n FROM (SELECT l._rid AS lr, r._rid AS rr, {score} AS score, "
                f"count(*) OVER (PARTITION BY l._rid) AS n, row_number() OVER (PARTITION BY l._rid "
                f"ORDER BY {score} DESC NULLS LAST, r._rid) AS k FROM {left} l JOIN {right} r ON ({strategy.on}) "
                f"WHERE {' AND '.join(filters)}) WHERE k <= {limit}", swhere)
            grouped: dict[str, list[tuple]] = {}
            for lr, rr, value, n in rows:
                grouped.setdefault(lr, []).append((rr, value, n))
            new = (self._decide_multi if spec.multi else self._decide_single)(grouped, strategy)
            if exclusive and hand:
                # 本來有好幾筆候選，只是其中幾筆被人工指定給別列，剩下的才變成唯一一筆。
                # 這是刪去法推出來的，不算自動配對成功，要人確認。
                taken = dict(box.query(
                    f"SELECT l._rid, count(*) FROM {left} l JOIN {right} r ON ({strategy.on}) "
                    f"WHERE l._rid NOT IN (SELECT rid FROM __decided) AND r._rid IN (SELECT rid FROM __hand)"
                    + (f" AND COALESCE(({strategy.when}), FALSE)" if strategy.when else "")
                    + " GROUP BY l._rid", swhere))
                for lr, decision in new.items():
                    if taken.get(lr) and decision["status"] in ("auto", "review") and decision["rights"]:
                        decision["status"] = "review"
                        decision["why"] = f"另有 {taken[lr]} 筆候選已人工配給別列，只剩這一筆"
            if exclusive:
                self._resolve_claims(new, spec)
            decided.update(new)
            box.insert_values("__decided", [(lr,) for lr in new])
            newly_used = {rr for d in new.values() for rr in d["rights"]}
            used |= newly_used
            box.insert_values("__used", [(rr,) for rr in newly_used])
            matched = sum(1 for d in new.values() if d["rights"])
            pairs = sum(len(d["rights"]) for d in new.values())
            ambiguous = sum(1 for d in new.values() if d["status"] == "ambiguous")
            stats.append(f"{strategy.label}：{matched} 列" + (f"（{pairs} 組）" if spec.multi and pairs != matched else "")
                         + (f"，待選 {ambiguous} 列" if ambiguous else ""))

        rows_json = []
        dismissed = set(self.review.data["dismissed"])
        for lr in left_rids:
            decision = decided.get(lr) or {"status": "unmatched", "rights": [], "how": "", "candidates": []}
            decided[lr] = decision
            if decision["status"] == "review" and f"match_review|{spec.left}|{lr}|" in dismissed:
                decision["status"] = "confirmed"   # 使用者已確認這筆配對，不再算待處理
            if decision["status"] == "ambiguous":
                total = decision.get("total", len(decision["candidates"]))
                text = (f"{label}：依「{decision['how']}」找到 {total} 筆可能的{right_label}，請選擇"
                        if not decision.get("conflict") else
                        f"{label}：可能的{right_label}同時對到其他列，請選擇")
                self.issues.append(Issue("review", "match", "match_ambiguous", text, rid=lr, table=spec.left, ref=spec.name))
            elif decision["status"] == "unmatched" and spec.unmatched == "flag":
                self.issues.append(Issue("review", "match", "match_none",
                                         f"{label}：所有比對方式都找不到對應的{right_label}", rid=lr, table=spec.left,
                                         ref=spec.name))
            elif decision["status"] in ("review", "confirmed"):
                why = f"（{decision['why']}）" if decision.get("why") else ""
                self.issues.append(Issue("review", "match", "match_review",
                                         f"{label}：依「{decision['how']}」配對{why}，請確認", rid=lr, table=spec.left,
                                         ref=spec.name))
            if decision.get("overflow"):
                self.issues.append(Issue("review", "match", "match_overflow",
                                         f"{label}：對到超過 {MAX_MULTI} 列，只取前 {MAX_MULTI} 列，比對條件可能太寬",
                                         rid=lr, table=spec.left, ref=spec.name))
            if decision.get("dropped"):
                self.issues.append(Issue("review", "match", "match_shared",
                                         f"{label}：{len(decision['dropped'])} 筆{right_label}同時對到其他列，已先拿掉，"
                                         "請確認要歸給哪一列", rid=lr, table=spec.left, ref=spec.name))
            rows_json.append({"left": lr, **decision})

        self._build_match_table(box, spec, left_rids, decided, where)
        counts = {s: sum(1 for d in decided.values() if d["status"] == s)
                  for s in ("auto", "review", "confirmed", "manual", "none", "ambiguous", "unmatched")}
        unused = self._unused_right(right_rids, decided, used, exclusive)
        pair_total = sum(len(d["rights"]) for d in decided.values())
        self.matches.append({
            "name": spec.name, "label": label, "left": spec.left, "right": spec.right,
            "left_label": self.recipe.table_label(spec.left), "right_label": right_label,
            "left_title": self._title_columns(spec.left), "right_title": self._title_columns(spec.right),
            "mode": spec.mode, "multi": spec.multi,
            "mode_label": MODES[spec.mode].split("：")[0], "rows_mode": spec.rows,
            "strategies": [s.label for s in spec.strategies], "counts": counts, "pairs": pair_total,
            "rows": rows_json, "show": self._show_columns(spec),
            "left_rows": _preview(box, spec.left, self.labels.get(spec.left)),
            "right_rows": _preview(box, spec.right, self.labels.get(spec.right)),
            "unused_right": sorted(unused, key=_rid_order)})
        status = "review" if counts["ambiguous"] or counts["review"] or (
            counts["unmatched"] and spec.unmatched == "flag") else None
        self.stage("match", f"{label}（{MODES[spec.mode].split('：')[0]}）{len(left_rids)} 列", status)
        for line in stats:
            self.stage("match", "　" + line)
        if counts["manual"] or counts["none"]:
            self.stage("match", f"　人工指定 {counts['manual'] + counts['none']} 列")
        if counts["unmatched"]:
            self.stage("match", f"　找不到 {counts['unmatched']} 列")
        if unused:
            self.stage("match", f"　{right_label}沒用到 {len(unused)} 列")

    @staticmethod
    def _unused_right(right_rids, decided: dict[str, dict], used: set[str], exclusive: bool) -> list[str]:
        """沒有被任何左表列用到的右表列。用到的列先整理成一個集合再查：
        原本每一列右表都重新收集一次，8,000 列的多對一要 9 秒（列數平方）。"""
        taken = used if exclusive else {rr for d in decided.values() for rr in d["rights"]}
        return [rid for rid in right_rids if rid not in taken]

    @staticmethod
    def _decide_single(grouped: dict[str, list[tuple]], strategy) -> dict[str, dict]:
        """左表一列只對一列：只有一筆候選，或 best 分數最高的只有一筆，才算配對成功；其他列給人選。"""
        new = {}
        for lr, candidates in grouped.items():
            top = candidates[0]
            unique = top[2] == 1 or (strategy.best and top[1] is not None
                                     and (len(candidates) < 2 or candidates[1][1] is None or top[1] > candidates[1][1]))
            cand = [{"rid": rr, "score": _json(value)} for rr, value, _ in candidates]
            if unique:
                new[lr] = {"status": "review" if strategy.review else "auto", "rights": [top[0]],
                           "how": strategy.label, "candidates": cand}
            else:
                new[lr] = {"status": "ambiguous", "rights": [], "how": strategy.label, "candidates": cand,
                           "total": top[2]}
        return new

    @staticmethod
    def _decide_multi(grouped: dict[str, list[tuple]], strategy) -> dict[str, dict]:
        """左表一列可以對多列：符合條件的全部都算。"""
        return {lr: {"status": "review" if strategy.review else "auto", "rights": [rr for rr, _, _ in candidates],
                     "how": strategy.label, "candidates": [], "overflow": candidates[0][2] > MAX_MULTI}
                for lr, candidates in grouped.items()}

    @staticmethod
    def _resolve_claims(new: dict[str, dict], spec) -> None:
        """右表每列只能給一個左表列時，同一個右表列被多個左表列選中，不替人決定歸屬。"""
        claimed: dict[str, list[str]] = {}
        for lr, decision in new.items():
            for rr in decision["rights"]:
                claimed.setdefault(rr, []).append(lr)
        shared = {rr for rr, lrs in claimed.items() if len(lrs) > 1}
        if not shared:
            return
        for lr, decision in new.items():
            dropped = [rr for rr in decision["rights"] if rr in shared]
            if not dropped:
                continue
            kept = [rr for rr in decision["rights"] if rr not in shared]
            options = decision["candidates"] or [{"rid": rr, "score": None} for rr in decision["rights"]]
            if kept:
                decision.update(rights=kept, dropped=dropped)
            else:
                decision.update(status="ambiguous", rights=[], candidates=options, conflict=True,
                                total=len(options))

    def _build_match_table(self, box: Sandbox, spec, left_rids: list[str], decided: dict[str, dict], where: str) -> None:
        right_columns = [c for c in box.columns(spec.right) if not c.startswith("_")]
        left_columns = box.columns(spec.left)
        combine = spec.rows == "combine"
        bring = spec.bring or {f"{spec.right}_{c}": c for c in right_columns}
        for alias, source in bring.items():
            if not combine and source not in right_columns:
                raise RecipeError([f"{where}.bring：右表 {spec.right} 沒有欄位 {source}"])
            if alias in left_columns:
                raise RecipeError([f"{where}.bring：新欄位名稱 {alias} 和左表欄位重複，請換一個名稱"])
        self.links[spec.name] = {} if combine else bring

        box.execute("CREATE OR REPLACE TEMP TABLE __pairs (seq BIGINT, lr VARCHAR, rr VARCHAR, how VARCHAR, "
                    "status VARCHAR)", where)
        pairs = []
        for i, lr in enumerate(left_rids):
            d = decided[lr]
            for rr in d["rights"] or [None]:
                pairs.append((i, lr, rr, d["how"], d["status"]))
        box.insert_values("__pairs", pairs)
        drop = "WHERE p.status NOT IN ('unmatched', 'ambiguous', 'none')" if spec.unmatched == "drop" else ""
        rid, how, status = (quote(f"_{k}_{spec.name}") for k in ("rid", "how", "status"))
        if combine:   # 對到的多列彙總成一列，bring 是彙總運算式
            brought = "".join(f", ({expr}) AS {quote(alias)}" for alias, expr in bring.items())
            box.execute(
                f"CREATE TABLE {quote(spec.name)} AS SELECT l.*{brought}, string_agg(r._rid, ',' ORDER BY r._rid) AS {rid}, "
                f"count(r._rid) AS {quote('_count_' + spec.name)}, any_value(p.how) AS {how}, any_value(p.status) AS {status} "
                f"FROM {quote(spec.left)} l JOIN __pairs p ON p.lr = l._rid LEFT JOIN {quote(spec.right)} r ON r._rid = p.rr "
                f"{drop} GROUP BY ALL ORDER BY min(p.seq)", where)
        else:         # 每組配對一列；左表一列對到多列時會變成多列
            brought = "".join(f", r.{quote(src)} AS {quote(alias)}" for alias, src in bring.items())
            box.execute(
                f"CREATE TABLE {quote(spec.name)} AS SELECT l.*{brought}, p.rr AS {rid}, p.how AS {how}, "
                f"p.status AS {status} FROM {quote(spec.left)} l JOIN __pairs p ON p.lr = l._rid "
                f"LEFT JOIN {quote(spec.right)} r ON r._rid = p.rr {drop} ORDER BY p.seq, p.rr", where)

    def _title_columns(self, table: str) -> list[str]:
        """辨識一列用的欄位（顯示名稱）：recipe 的 title；沒寫時用第一個必填的文字欄位。"""
        spec = self.recipe.inputs.get(table)
        if spec is None:
            for match in self.recipe.match:
                if match.name == table:
                    return self._title_columns(match.left)
            return []
        labels = self.labels.get(table, {})
        names = spec.title or [next((c.name for c in spec.columns.values() if c.required and c.type == "text"), "")]
        return [labels.get(n, n) for n in names if n]

    def _show_columns(self, spec) -> dict[str, list[str]]:
        """配對畫面先顯示的欄位：recipe 的 show，沒寫就用比對條件裡出現的欄位。顯示名稱用實際表頭。"""
        result = {}
        for side, table, alias in (("left", spec.left, "l"), ("right", spec.right, "r")):
            labels = self.labels.get(table, {})
            names = spec.show.get(side) or []
            if not names:
                for strategy in spec.strategies:
                    for found in re.findall(rf'\b{alias}\."?([A-Za-z][A-Za-z0-9_]*)', strategy.on):
                        if found not in names:
                            names.append(found)
            result[side] = [labels.get(n, n) for n in names]
        return result

    # ---------- Transform、Validate ----------

    def transform(self, box: Sandbox) -> None:
        known = {c for table in [*self.recipe.inputs, *(m.name for m in self.recipe.match)] for c in box.columns(table)}
        for step in self.recipe.transform:
            where = f"transform「{step.name}」"
            box.execute(f"CREATE TABLE {quote(step.name)} AS {step.sql}", where)
            columns = box.columns(step.name)
            for column in columns:
                if column not in known:          # 這一步新算出來的欄位，執行紀錄用
                    self.created[column] = (step.name, step.note)
            known |= set(columns)
            self.stage("transform", f"{step.name}：{box.count(step.name)} 列" + (f"（{step.note}）" if step.note else ""))
        if not self.recipe.transform:
            self.stage("transform", "沒有設定計算步驟")
        self.summary("transform", f"{len(self.recipe.transform)} 個步驟" if self.recipe.transform else "未設定")

    def _check_values(self, box: Sandbox, table: str, condition: str, rids: set[str], where: str) -> dict[str, list]:
        """規則用到的欄位在這些列的值，讓人照著規則自己算算看。只取標記到的列與修改後通過的列。"""
        if not rids:
            return {}
        text = re.sub(r"'(?:[^']|'')*'", "''", condition)   # 引號裡的文字不算欄位
        used = [c for c in box.columns(table) if c != "_rid"
                and re.search(rf'(?<![\w."]){re.escape(c)}(?![\w"])|"{re.escape(c)}"', text)]
        if not used:
            return {}
        out: dict[str, list] = {}
        for record in box.query(f"SELECT _rid, {', '.join(quote(c) for c in used)} FROM {quote(table)} "
                                f"WHERE _rid IN (SELECT unnest(?))", where, [sorted(rids)]):
            out[record[0]] = [(c, _json(v)) for c, v in zip(used, record[1:])]
        return out

    def validate(self, box: Sandbox) -> None:
        codes = check_codes(self.recipe)
        for i, check in enumerate(self.recipe.validate):
            table = check.table or self.recipe.output.source
            where = f"validate[{i}]「{check.message}」"
            if "_rid" not in box.columns(table):
                raise RecipeError([f"{where}：表 {table} 沒有 _rid 欄位，無法標到是哪一列"])
            rows = box.query(f"SELECT _rid FROM {quote(table)} WHERE COALESCE(({check.where}), FALSE)", where)
            self.check_hits.append({rid for (rid,) in rows})
            self.check_info.append({"code": codes[i], "message": check.message, "level": check.level})
            for (rid,) in rows:
                self.issues.append(Issue(check.level, "validate", codes[i], check.message, rid=rid, table=table,
                                         out_columns=list(check.highlight)))
            # 之前被這條規則標記、人工修改後通過的列：留下紀錄，不讓它直接消失
            hits = {rid for (rid,) in rows}
            memory = self.review.data.setdefault("flagged", {})
            remembered = f"{table}|{check.message}"
            fixed = [rid for rid in memory.get(remembered, []) if rid not in hits and self._edited(rid)]
            self.check_values.append(self._check_values(box, table, check.where, hits | set(fixed), where))
            for rid in fixed:
                self.issues.append(Issue(check.level, "validate", codes[i], check.message, rid=rid, table=table,
                                         out_columns=list(check.highlight), resolved="edited",
                                         note="人工修改後已通過這條檢查"))
            if sorted(hits | set(fixed)) != sorted(memory.get(remembered, [])):
                memory[remembered] = sorted(hits | set(fixed))
                try:
                    self.review.set_flagged(remembered, memory[remembered])
                except OSError:   # 只是輔助紀錄，存不了不影響這次的結果，下次執行會再存
                    log.warning("驗證紀錄存檔失敗，略過")
            self.stage("validate", f"{check.message}：{len(rows)} 列", "review" if rows and check.level == "review" else None)
        if not self.recipe.validate:
            self.stage("validate", "沒有設定驗證規則")
        flagged = len({i.rid for i in self.issues if i.stage == "validate" and i.level == "review"})
        self.summary("validate", "未設定" if not self.recipe.validate else f"{flagged} 列有問題" if flagged else "全部通過")

    # ---------- Mapping + Export ----------

    def build_output(self, box: Sandbox) -> None:
        spec = self.recipe.output
        source_columns = box.columns(spec.source)
        rid_columns = [c for c in source_columns if c == "_rid" or c.startswith("_rid_")]
        extra = rid_columns + [c for c in ("_row", "_sheet") if c in source_columns]
        select = ", ".join([*(quote(c) for c in extra),
                            *(f"({c.expr}) AS {quote(f'__c{i}')}" for i, c in enumerate(spec.columns))])
        order = f" ORDER BY {spec.order_by}" if spec.order_by else ""
        rows = box.query(f"SELECT {select} FROM {quote(spec.source)}{order}", "output")
        direct = {c.expr.strip('"'): c.name for c in spec.columns if c.expr.startswith('"')}
        translations = {"_rid": direct}
        for match_name, bring in self.links.items():
            translations[f"_rid_{match_name}"] = {src: direct[alias] for alias, src in bring.items() if alias in direct}

        edits = self.review.data["edits"]
        out_rows = []
        index: dict[str, list[tuple[int, dict]]] = {}
        seen: dict[str, int] = {}
        for row in rows:
            seen[row[0]] = seen.get(row[0], 0) + 1
        for n, row in enumerate(rows):
            own = dict(zip(extra, row[:len(extra)]))
            rid = own.get("_rid") or f"out:{n + 1}"
            if own.get("_rid") and seen.get(rid, 0) > 1:   # 一對多展開後同一個左表列有多列，加上右表列代號區分
                rid = "|".join([rid, *(str(own[c]) for c in rid_columns if c != "_rid" and own.get(c))])
            record = {"rid": rid, "row": own.get("_row"), "sheet": own.get("_sheet"), "values": {}, "raw": {},
                      "edited": {}, "issues": [], "source": own.get("_rid"),
                      "links": {c: own[c] for c in rid_columns if c != "_rid" and own.get(c)}}
            # 每個輸出欄位來自哪一張輸入表的哪一列、哪一欄（直接取自輸入表的欄位才有）
            record["origins"] = {out: [own[key], src] for key, mapping in translations.items() if own.get(key)
                                 for src, out in mapping.items()
                                 if src in self.recipe.inputs.get(str(own[key]).split(":", 1)[0], _NO_INPUT).columns}
            cell_issues: list[Issue] = []
            for column, value in zip(spec.columns, row[len(extra):]):
                record["values"][column.name] = self._output_value(column, value, record, rid, cell_issues)
            for name, change in edits.get(rid, {}).items():
                if name not in record["values"] or (rid, name) in self.rejected:
                    continue
                if (rid, name) in self.applied:
                    record["edited"][name] = self.applied[(rid, name)]
                    record["raw"].pop(name, None)
                    continue
                now = _display(record["values"][name] if name not in record["raw"] else record["raw"][name])
                if now != _display(change.get("original")):
                    self.issues.append(Issue("review", "mapping", "edit_stale",
                                             f"{name} 人工修改後，原始值已變更（原本「{_display(change.get('original'))}」，"
                                             f"現在「{now}」）", rid=rid, out_columns=[name]))
                record["values"][name] = change.get("value")
                record["edited"][name] = change.get("original")
                record["raw"].pop(name, None)
            # 人工改過的格子：這格的解析或對照問題留著當紀錄，標成已處理
            for issue in cell_issues:
                if set(issue.out_columns) & set(record["edited"]) and issue.resolved is None:
                    value = record["values"].get(issue.out_columns[0])
                    issue.resolved, issue.note = "edited", f"已人工修改為「{_short(_display(value))}」"
            self.issues.extend(cell_issues)
            out_rows.append(record)
            for column in rid_columns:
                for linked in str(own.get(column) or "").split(","):   # 彙總時是逗號分隔的多個列代號
                    if linked:
                        index.setdefault(linked, []).append((n, translations.get(column, {})))
            if rid != own.get("_rid"):
                index.setdefault(rid, []).append((n, {}))

        dismissed = self._migrate_dismissed()
        for issue in self.issues:
            issue.dismissed = issue.resolved is not None or issue.key in dismissed
        for number, issue in enumerate(self.issues):
            for row_index, translate in index.get(issue.rid or "", []):
                record = out_rows[row_index]
                if issue.column and issue.stage == "normalize" and issue.column in translate:
                    target = translate[issue.column]
                    issue.out_columns = [target]
                    raw = self.raw.get(issue.table or "", {}).get(issue.rid, {}).get(issue.column)
                    if issue.code in ("parse", "unmapped") and not issue.resolved and raw is not None \
                            and record["values"].get(target) is None:
                        record["raw"][target] = raw
                record["issues"].append(number)
        for record in out_rows:  # 同一格已經有解析或對照問題時，不再重複提醒「必填空白」
            explained = {c for i in record["issues"] for c in self.issues[i].out_columns
                         if self.issues[i].code in ("parse", "unmapped") and not self.issues[i].resolved}
            for i in record["issues"]:
                issue = self.issues[i]
                if issue.code == "required" and issue.stage == "mapping" and set(issue.out_columns) <= explained:
                    issue.level = "skip"
            record["issues"] = [i for i in record["issues"] if self.issues[i].level != "skip"]
        self._row_statuses(out_rows)
        self.output = {"sheet": spec.sheet, "columns": [
            {"name": c.name, "type": c.type, "map": c.map, "required": c.required, "editable": c.editable}
            for c in spec.columns], "rows": out_rows}

        if self.recipe.mappings:
            added = sum(len(v) for v in self.mapper.added.values())
            self.stage("mapping", f"對照表 {len(self.recipe.mappings)} 張" + (f"，介面補上的對照 {added} 筆" if added else ""))
        edited = sum(len(r["edited"]) for r in out_rows)
        if edited:
            self.stage("mapping", f"人工修改 {edited} 格")
        self._stages_before_review = copy.deepcopy(self.stages)   # 只改「確認」時，從這裡重算卡片
        self._finalize_stages(out_rows)

    def _migrate_dismissed(self) -> set[str]:
        """把 0.2.3 以前存下的確認換成新的鍵，回傳換好的確認清單。只換一次，換好就寫回檔案。

        - Mapping 的警示（必填空白、讀不懂、不在對照表等）以前的鍵沒有輸出欄位，同一列的這類警示共用一個鍵。
          舊鍵當時確認的就是這一列同一種的全部警示，所以換成這些警示各自的新鍵，一個都不少。
          這次沒有對應警示的舊鍵先留著，之後出現時再換。
        - 驗證警示以前用規則的位置（check0）當代碼。依第一次用新版執行時的 recipe，第 i 條規則的確認
          換成這條規則現在的代碼；已經沒有第 i 條規則的舊鍵直接移除，免得之後新增規則時被套到別條。"""
        dismissed = set(self.review.data["dismissed"])
        renames: dict[str, set[str]] = {}
        for issue in self.issues:
            legacy = issue.legacy_key
            if legacy and legacy in dismissed:
                renames.setdefault(legacy, set()).add(issue.key)
        for old in dismissed:
            found = LEGACY_CHECK.fullmatch(old)
            if found:
                index = int(found[1])
                renames[old] = ({f"{self.check_info[index]['code']}|{found[2]}"} if index < len(self.check_info)
                                else set())
        if not renames:
            return dismissed
        try:
            self.review.rename_dismissed(renames)
        except OSError:   # 存不了就只用在這次的結果，下次執行會再換一次
            log.warning("確認紀錄換新格式時存檔失敗，略過")
            for old, new in renames.items():
                if old in dismissed:
                    dismissed = (dismissed - {old}) | new
            self.review.data["dismissed"] = sorted(dismissed)
        return set(self.review.data["dismissed"])

    def _row_statuses(self, out_rows: list[dict]) -> None:
        for record in out_rows:
            issues = [self.issues[i] for i in record["issues"]]
            active = [i for i in issues if not i.dismissed]
            handled = any(i.dismissed and i.level == "review" for i in issues) or bool(record["edited"])
            record["status"] = ("review" if any(i.level == "review" for i in active)
                                else "notice" if active else "confirmed" if handled else "ok")

    def refresh_dismissed(self) -> bool:
        """只有「確認無誤／取消確認」改變時，不必重跑讀取、配對和 SQL：資料完全一樣，
        只要重新套上確認、重算每一列的狀態與流程卡片。結果和整個重跑相同（有測試比對）。
        沒有完整跑完的結果（例如 recipe 出錯）回傳 False，交給呼叫端整個重跑。"""
        if self.blocked or not self.output or not hasattr(self, "_stages_before_review"):
            return False
        dismissed = set(self.review.data["dismissed"])
        for match in self.matches:
            for row in match["rows"]:
                if row["status"] in ("review", "confirmed"):   # confirmed 只會由 review 經人工確認而來
                    confirmed = f"match_review|{match['left']}|{row['left']}|" in dismissed
                    row["status"] = "confirmed" if confirmed else "review"
            for name in ("review", "confirmed"):
                match["counts"][name] = sum(1 for row in match["rows"] if row["status"] == name)
        for issue in self.issues:
            issue.dismissed = issue.resolved is not None or issue.key in dismissed
        self.stages = copy.deepcopy(self._stages_before_review)
        self._row_statuses(self.output["rows"])
        self._finalize_stages(self.output["rows"])
        return True

    def _output_value(self, column, value, record: dict, rid: str, issues: list[Issue]):
        def flag(level: str, code: str, message: str) -> None:
            issues.append(Issue(level, "mapping", code, message, rid=rid, out_columns=[column.name]))

        if isinstance(value, Decimal):
            value = float(value)
        if value is None or (isinstance(value, str) and value.strip() == ""):
            if column.required:
                flag("review", "required", f"{column.name} 是必填欄位，但這列是空白")
            return None
        if isinstance(value, float) and not math.isfinite(value):   # 例如 SQL 除以 0：JSON 與 Excel 都存不了
            record["raw"][column.name] = str(value)
            flag("review", "parse", f"{column.name} 算出來不是有效的數字（可能除以 0），已留空（原始內容：{value}）")
            return None
        if column.type in ("number", "integer"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                parsed = parse_number(str(value)) if column.type == "number" else parse_integer(str(value))
                if parsed is None:
                    record["raw"][column.name] = str(value)
                    flag("review", "parse", f"{column.name} 不是數字，已留空（原始內容：{value}）")
                return parsed
            return int(value) if column.type == "integer" and float(value).is_integer() else value
        if column.type == "date":
            if isinstance(value, dt.datetime):
                return value.date().isoformat()
            if isinstance(value, dt.date):
                return value.isoformat()
            parsed = parse_date(str(value))
            if parsed is None:
                record["raw"][column.name] = str(value)
                flag("review", "parse", f"{column.name} 不是日期，已留空（原始內容：{value}）")
                return None
            return parsed.isoformat()
        text = value if isinstance(value, str) else cell_text(value)
        if column.map:
            mapped = self.mapper.lookup(column.map, text, column.name)
            self.out_trail[(rid, column.name)] = (
                f"查對照表 {column.map}：「{_short(text)}」→ {mapped}（{self.mapper.origin(column.map, text)}）" if mapped is not None
                else f"查對照表 {column.map}：找不到「{_short(text)}」")
            if mapped is None:
                record["raw"][column.name] = text
                kept = self._missing_map(column.map, text, flag)
                if kept is None:
                    return None
                record["raw"].pop(column.name, None)
                return kept
            if self.mapper.is_added(column.map, text):
                issues.append(Issue("review", "mapping", "unmapped", f"「{text}」不在對照表 {column.map}，請補上對照",
                                    rid=rid, out_columns=[column.name], resolved="mapped", note=f"已補對照 → {mapped}"))
            return mapped
        return text

    def _finalize_stages(self, out_rows: list[dict]) -> None:
        """套上人工決定（確認無誤、指定配對、修改）之後，重算每張流程卡片。

        卡片、分頁數字、配對的「需處理」都以同一個依據計算：還沒被確認的「需檢查」警示。
        狀態：review（還有要處理的）、confirmed（有過問題，都已確認）、ok（沒有問題）。"""
        def status(open_count: int, done_count: int) -> str:
            return "review" if open_count else "confirmed" if done_count else "ok"

        review = [i for i in self.issues if i.level == "review"]

        def split(predicate):
            hits = [i for i in review if predicate(i)]
            return [i for i in hits if not i.dismissed], [i for i in hits if i.dismissed]

        # Gate：每一列都被排除時的提醒
        open_, done = split(lambda i: i.stage == "gate")
        if open_ or done:
            self.stages["gate"]["status"] = status(len(open_), len(done))

        # Normalize：讀不懂、必填空白、不在對照表
        open_, done = split(lambda i: i.stage == "normalize")
        stage = self.stages["normalize"]
        if stage["status"] != "error":
            stage["status"] = status(len(open_), len(done))
            stage["summary"] = (f"{len(open_)} 格待處理" if open_ else f"已處理 {len(done)} 格" if done else "完成")
            stage["groups"] = _groups(open_ + done, "normalize")

        # Match：以列為單位，還有未確認警示的列才算需處理
        if self.matches:
            todo_total = 0
            for match in self.matches:
                by_rid: dict[str, list[Issue]] = {}
                for issue in review:
                    if issue.ref == match["name"] and issue.rid:
                        by_rid.setdefault(issue.rid, []).append(issue)
                todo = 0
                for row in match["rows"]:
                    issues = by_rid.get(row["left"], [])
                    row["open"] = any(not i.dismissed for i in issues)
                    row["acknowledged"] = bool(issues) and not row["open"]   # 有過問題，已確認
                    todo += row["open"]
                match["counts"]["todo"] = todo
                todo_total += todo
            open_, done = split(lambda i: i.stage == "match")
            stage = self.stages["match"]
            if stage["status"] != "error":
                stage["status"] = status(todo_total, len(done))
                stage["summary"] = f"{todo_total} 列待處理" if todo_total else ("已全部處理" if done else "全部完成")

        # Validate：每條規則各自計算
        if self.check_info:
            stage = self.stages["validate"]
            stage["lines"], stage["checks"], open_total, done_total = [], [], 0, 0
            for info in self.check_info:
                hits = [i for i in self.issues if i.code == info["code"]]
                open_hits = [i for i in hits if not i.dismissed]
                done = len(hits) - len(open_hits)
                stage["checks"].append({**info, "rows": len(hits), "open": len(open_hits), "done": done})
                stage["lines"].append(f"{info['message']}：{len(hits)} 列" + (f"（已處理 {done}）" if done else ""))
                if info["level"] == "review":
                    open_total += len(open_hits)
                    done_total += done
            if stage["status"] != "error":
                stage["status"] = status(open_total, done_total)
                stage["summary"] = (f"{open_total} 列有問題" if open_total else f"已處理 {done_total} 列" if done_total
                                    else "全部通過")

        # Mapping：還沒補的對照
        stage = self.stages["mapping"]
        open_, done = split(lambda i: i.code == "unmapped" or (i.stage == "mapping" and i.code != "edit_stale"))
        pending = sum(e["count"] for e in self.mapper.unmapped.values() if e["missing"] == "ask")
        if self.recipe.mappings or open_ or done:
            stage["lines"].append(f"待補對照 {pending} 格" if pending else "所有值都有對照")
            stage["status"] = status(len(open_), len(done))
            stage["summary"] = (f"待補 {len(open_)} 格" if open_ else f"已處理 {len(done)} 格" if done
                                else "完成" if self.recipe.mappings else "沒有問題")

        # Export：以輸出的列為單位
        review_rows = sum(1 for r in out_rows if r["status"] == "review")
        confirmed_rows = sum(1 for r in out_rows if r["status"] == "confirmed")
        stage = self.stages["export"]
        stage["lines"] = [f"輸出 {len(out_rows)} 列，需檢查 {review_rows} 列，已確認 {confirmed_rows} 列"]
        stage["status"] = status(review_rows, confirmed_rows)
        stage["summary"] = f"{len(out_rows)} 列・{review_rows} 列需檢查" if review_rows else f"{len(out_rows)} 列"

    # ---------- 結果 ----------

    def result(self) -> dict:
        active = [i for i in self.issues if not i.dismissed and i.level != "skip"]
        status = ("error" if self.blocked else "review" if any(i.level == "review" for i in active) else "ok")
        return {
            "recipe": {"id": self.recipe.id, "name": self.recipe.name},
            "status": status,
            "stages": [self.stages[sid] for sid, _ in STAGES],
            "inputs": self.inputs,
            "excluded": self.excluded,
            "matches": self.matches,
            "output": self.output,
            "issues": [i.to_json(n) for n, i in enumerate(self.issues)],  # skip 的保留位置，id 才會對上
            "unmapped": sorted(self.mapper.unmapped.values(), key=lambda e: (e["mapping"], -e["count"])),
            "mappings": [{"name": name, "allowed": self.mapper.allowed[name], "missing": spec.missing,
                          "custom_values": self.mapper.store.values(name),
                          "added": sorted(({"raw": e["raw"], "target": e["target"]}
                                           for e in self.mapper.store.entries(name).values()
                                           if isinstance(e, dict) and "target" in e), key=lambda e: e["raw"])}
                         for name, spec in self.recipe.mappings.items()],
            "counts": {"review": sum(1 for i in active if i.level == "review"),
                       "notice": sum(1 for i in active if i.level == "notice"),
                       "error": sum(1 for i in active if i.level == "error")},
        }


def _json(value):
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):   # inf、NaN 不是合法的 JSON
        return None
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def _rule_label(rule) -> str:
    parts = []
    if rule.line is not None:
        parts.append(f"第 {rule.line} 行" if rule.line > 0 else f"倒數第 {-rule.line} 行")
    if rule.after:
        parts.append(f"「{'」或「'.join(rule.after)}」之後")
    if rule.before:
        parts.append(f"「{'」或「'.join(rule.before)}」之前")
    if rule.regex is not None:
        parts.append(f"符合 {rule.regex.pattern}")
    return "、".join(parts)


_GROUP_LABELS = {"parse": "讀不懂", "required": "必填空白", "unmapped": "不在對照表", "extract": "取不到內容",
                 "edit_stale": "修改後原值變了", "edit_invalid": "修改不符合型別"}


def _groups(issues: list, stage: str) -> list[dict]:
    """把同一種問題歸成一組，流程卡片用來顯示「哪一種有幾格」並連到那些列。"""
    groups: dict[str, dict] = {}
    for issue in issues:
        group = groups.setdefault(issue.code, {"code": issue.code, "stage": stage,
                                               "label": _GROUP_LABELS.get(issue.code, issue.code), "open": 0, "done": 0})
        group["done" if issue.dismissed else "open"] += 1
    return list(groups.values())


def _short(text, limit: int = 60) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _sheet_value(name: str, spec) -> str | None:
    if spec.regex is None:
        return name
    match = spec.regex.search(name)
    if not match:
        return None
    return match.group(1) if match.groups() else match.group(0)


def _display(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _rid_order(rid: str):
    table, _, number = rid.rpartition(":")
    return (table, int(number) if number.isdigit() else 0, rid)


def _preview(box: Sandbox, table: str, labels: dict[str, str] | None = None) -> dict[str, dict]:
    """列出表的內容給配對畫面用；輸入表的欄位顯示成實際表頭文字。"""
    columns = box.columns(table)
    shown = [c for c in columns if not c.startswith("_")]
    has_row = "_row" in columns
    picked = ["_rid", *(["_row"] if has_row else []), *shown]
    rows = box.query(f"SELECT {', '.join(quote(c) for c in picked)} FROM {quote(table)}", "preview")
    result = {}
    labels = labels or {}
    for row in rows:
        values = dict(zip(picked, row))
        rid = values.pop("_rid")
        number = values.pop("_row", None)
        result[rid] = {"row": number, "values": {labels.get(k, k): _json(v) for k, v in values.items()}}
    return result


def run(recipe: Recipe, sheets: list[Sheet], review: ReviewStore, mappings: MappingStore, scratch: Path,
        keep: dict | None = None) -> dict:
    """執行 recipe。keep 有傳時，把執行紀錄留在 keep["job"]，之後覆核某一列時用。"""
    job = _Run(recipe, review, mappings)
    if keep is not None:
        keep["job"] = job
    box = Sandbox(scratch)
    try:
        try:
            pending = job.load(sheets, box)
        finally:
            box.lock()
        if job.blocked:
            return job.result()
        for job.current, step in (("gate", lambda: job.gate(box, pending)), ("match", lambda: job.match(box)),
                                  ("transform", lambda: job.transform(box)), ("validate", lambda: job.validate(box)),
                                  ("export", lambda: job.build_output(box))):
            step()
    except RecipeError as exc:
        job.fatal(exc.problems)
    finally:
        box.close()
    return job.result()
