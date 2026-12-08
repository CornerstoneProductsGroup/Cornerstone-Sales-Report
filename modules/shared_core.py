
from __future__ import annotations

import io
import html
import re
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import streamlit as st
from .quarter_utils import add_quarter_columns

# Reuse ingestion helpers from the current (legacy) app where possible.
from modules.app_core import read_weekly_workbook, parse_date_range_from_filename

APP_TITLE = "Cornerstone Sales Intelligence"
DATA_DIR = Path(__file__).resolve().parents[1] / "data"
DEFAULT_VENDOR_MAP = DATA_DIR / "vendor_map.xlsx"
DEFAULT_STORE_CSV = DATA_DIR / "sales_store.csv"
DEFAULT_STATE_TOTALS_CSV = DATA_DIR / "state_totals_store.csv"

# -----------------------------
# Normalization helpers
# -----------------------------
_RETAILER_ALIASES = {
    "home depot": "Depot",
    "the home depot": "Depot",
    "depot": "Depot",
    "lowe's": "Lowes",
    "lowes": "Lowes",
    "tractor supply": "Tractor Supply",
    "tsc": "Tractor Supply",
    "home depot canada": "Home Depot Canada",
    "ace": "Ace",
    "amazon": "Amazon",
    "walmart": "Walmart",
    "zoro": "Zoro",
    "orgill": "Orgill",
    "orgil": "Orgill",
}

def norm_retailer(x: str) -> str:
    if x is None:
        return ""
    s = str(x).strip()
    if not s:
        return ""
    k = s.lower()
    return _RETAILER_ALIASES.get(k, s)

@lru_cache(maxsize=4)
def _retailer_renames_for(mtime: float) -> Dict[str, str]:
    df = pd.read_excel(DEFAULT_VENDOR_MAP, sheet_name=0, engine="openpyxl")
    if "Retailer" not in df.columns or "Retailer Name Change" not in df.columns:
        return {}
    pairs = df[["Retailer", "Retailer Name Change"]].dropna()
    renames = {}
    for old, new in zip(pairs["Retailer"], pairs["Retailer Name Change"]):
        old_n, new_n = norm_retailer(old), norm_retailer(new)
        if old_n and new_n and old_n != new_n:
            renames[old_n] = new_n
    return renames

def load_retailer_renames() -> Dict[str, str]:
    """Old -> new retailer names from the vendor map's 'Retailer Name Change' column."""
    if not DEFAULT_VENDOR_MAP.exists():
        return {}
    return _retailer_renames_for(DEFAULT_VENDOR_MAP.stat().st_mtime)

def apply_retailer_renames(s: pd.Series) -> pd.Series:
    renames = load_retailer_renames()
    return s.replace(renames) if renames else s

def norm_sku(x: str) -> str:
    if x is None:
        return ""
    s = str(x).strip().upper()
    s = s.replace(" ", "")
    return s

# -----------------------------
# Storage
# -----------------------------
BASE_COLUMNS = ["Retailer","Vendor","SKU","Units","Price","Sales","StartDate","EndDate","SourceFile"]
STATE_TOTAL_COLUMNS = ["State","Retailer","SKU","Units","StartDate","EndDate","SourceFile"]
SALES_STORE_COLUMNS = ["Retailer","SKU","Units","UnitPrice","StartDate","EndDate","SourceFile"]
COMBINED_STORE_COLUMNS = ["RecordType", *SALES_STORE_COLUMNS, "State"]


def split_store_records(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Read combined backups, while accepting older sales-only CSVs."""
    if "RecordType" not in df.columns:
        return df.reindex(columns=SALES_STORE_COLUMNS).copy(), pd.DataFrame(columns=STATE_TOTAL_COLUMNS)
    record_types = df["RecordType"].fillna("").astype(str).str.strip()
    invalid = ~record_types.isin(["Sales", "State Totals"])
    if invalid.any():
        raise ValueError("RecordType must be 'Sales' or 'State Totals' on every backup row.")
    for record_type, columns in (("Sales", SALES_STORE_COLUMNS), ("State Totals", STATE_TOTAL_COLUMNS)):
        if record_types.eq(record_type).any():
            missing = set(columns) - set(df.columns)
            if missing:
                raise ValueError(f"{record_type} backup is missing columns: {', '.join(sorted(missing))}")
    return (
        df.loc[record_types.eq("Sales")].reindex(columns=SALES_STORE_COLUMNS).copy(),
        df.loc[record_types.eq("State Totals")].reindex(columns=STATE_TOTAL_COLUMNS).copy(),
    )


def combine_store_records(sales: pd.DataFrame, states: pd.DataFrame) -> pd.DataFrame:
    return pd.concat([
        sales.reindex(columns=SALES_STORE_COLUMNS).assign(RecordType="Sales"),
        states.reindex(columns=STATE_TOTAL_COLUMNS).assign(RecordType="State Totals"),
    ], ignore_index=True).reindex(columns=COMBINED_STORE_COLUMNS)


def read_store_records() -> Tuple[pd.DataFrame, pd.DataFrame]:
    raw = pd.read_csv(DEFAULT_STORE_CSV) if DEFAULT_STORE_CSV.exists() else pd.DataFrame(columns=SALES_STORE_COLUMNS)
    sales, states = split_store_records(raw)
    # Migrate the old separate state file only until a combined store exists.
    if "RecordType" not in raw.columns and DEFAULT_STATE_TOTALS_CSV.exists():
        states = pd.read_csv(DEFAULT_STATE_TOTALS_CSV).reindex(columns=STATE_TOTAL_COLUMNS)
    return sales, states


def store_backup_bytes() -> bytes:
    """Export both record types in the same format used for repository startup."""
    return combine_store_records(*read_store_records()).to_csv(index=False).encode("utf-8")


def restore_store_backup(df: pd.DataFrame) -> Tuple[int, int]:
    sales, states = split_store_records(df)
    if "RecordType" not in df.columns:
        # A legacy sales-only restore must not erase separately uploaded state data.
        _, states = read_store_records()
    combine_store_records(sales, states).to_csv(DEFAULT_STORE_CSV, index=False)
    return len(sales), len(states)

def load_store() -> pd.DataFrame:
    df, _ = read_store_records()
    # If it's legacy shape (no Vendor/Price/Sales), keep and enrich later.
    for c in ["StartDate","EndDate"]:
        if c in df.columns:
            df[c] = pd.to_datetime(df[c], errors="coerce")
    if "Retailer" in df.columns:
        df["Retailer"] = apply_retailer_renames(df["Retailer"].map(norm_retailer))
    if "SKU" in df.columns:
        df["SKU"] = df["SKU"].map(norm_sku)
    return df

def save_store(df: pd.DataFrame) -> None:
    _, states = read_store_records()
    combine_store_records(df, states).to_csv(DEFAULT_STORE_CSV, index=False)


def update_sku_price(
    retailer: str,
    sku: str,
    price: float,
    vendor: str = "Unknown",
    display_sku: str = "",
    *,
    vendor_map_path: Path = DEFAULT_VENDOR_MAP,
    store_path: Path = DEFAULT_STORE_CSV,
) -> Tuple[int, int]:
    """Persist a retailer/SKU price and optional display name without changing the source SKU."""
    from openpyxl import load_workbook

    target_retailer = norm_retailer(retailer)
    target_sku = norm_sku(sku)
    target_display_sku = "" if display_sku is None else str(display_sku).strip()
    numeric_price = float(price)
    if not target_retailer or not target_sku:
        raise ValueError("Retailer and SKU are required.")
    if not np.isfinite(numeric_price) or numeric_price <= 0:
        raise ValueError("Price must be greater than $0.")
    if not vendor_map_path.exists():
        raise FileNotFoundError(f"Vendor map not found: {vendor_map_path}")

    workbook = load_workbook(vendor_map_path)
    sheet = workbook[workbook.sheetnames[0]]
    headers = {
        str(cell.value).strip(): column
        for column, cell in enumerate(sheet[1], start=1)
        if cell.value is not None
    }
    for required in ["Retailer", "SKU", "Price", "Vendor", "Display SKU"]:
        if required not in headers:
            column = sheet.max_column + 1
            sheet.cell(row=1, column=column, value=required)
            headers[required] = column

    renames: Dict[str, str] = {}
    if "Retailer Name Change" in headers:
        for row in range(2, sheet.max_row + 1):
            old_name = norm_retailer(sheet.cell(row=row, column=headers["Retailer"]).value)
            new_name = norm_retailer(sheet.cell(row=row, column=headers["Retailer Name Change"]).value)
            if old_name and new_name and old_name != new_name:
                renames[old_name] = new_name
    target_retailer = renames.get(target_retailer, target_retailer)

    matched_rows = []
    source_skus = set()
    for row in range(2, sheet.max_row + 1):
        row_retailer = norm_retailer(sheet.cell(row=row, column=headers["Retailer"]).value)
        row_retailer = renames.get(row_retailer, row_retailer)
        row_sku = norm_sku(sheet.cell(row=row, column=headers["SKU"]).value)
        row_display_sku = norm_sku(sheet.cell(row=row, column=headers["Display SKU"]).value)
        if row_retailer == target_retailer and target_sku in {row_sku, row_display_sku}:
            sheet.cell(row=row, column=headers["Price"], value=numeric_price)
            if target_display_sku:
                sheet.cell(row=row, column=headers["Display SKU"], value=target_display_sku)
            matched_rows.append(row)
            source_skus.add(row_sku)

    if not matched_rows:
        new_row = sheet.max_row + 1
        sheet.cell(row=new_row, column=headers["Retailer"], value=target_retailer)
        sheet.cell(row=new_row, column=headers["SKU"], value=target_sku)
        sheet.cell(row=new_row, column=headers["Price"], value=numeric_price)
        sheet.cell(row=new_row, column=headers["Vendor"], value="" if vendor == "Unknown" else vendor)
        if target_display_sku:
            sheet.cell(row=new_row, column=headers["Display SKU"], value=target_display_sku)
        source_skus.add(target_sku)

    workbook.save(vendor_map_path)

    updated_store_rows = 0
    if store_path.exists():
        store = pd.read_csv(store_path)
        for column in ["Retailer", "SKU", "Units", "UnitPrice", "StartDate", "EndDate", "SourceFile"]:
            if column not in store.columns:
                store[column] = np.nan
        retailer_keys = store["Retailer"].map(norm_retailer).replace(renames)
        sku_keys = store["SKU"].map(norm_sku)
        store_mask = retailer_keys.eq(target_retailer) & sku_keys.isin(source_skus)
        if "RecordType" in store.columns:
            split_store_records(store)
            store_mask &= store["RecordType"].eq("Sales")
        updated_store_rows = int(store_mask.sum())
        store.loc[store_mask, "UnitPrice"] = numeric_price
        store.to_csv(store_path, index=False)

    _retailer_renames_for.cache_clear()
    return len(matched_rows), updated_store_rows

def load_state_totals() -> pd.DataFrame:
    _, df = read_store_records()
    for c in STATE_TOTAL_COLUMNS:
        if c not in df.columns:
            df[c] = np.nan
    df = df[STATE_TOTAL_COLUMNS].copy()
    df["State"] = df["State"].astype(str).str.strip().str.upper()
    df["Retailer"] = apply_retailer_renames(df["Retailer"].map(norm_retailer))
    df["SKU"] = df["SKU"].map(norm_sku)
    df["Units"] = pd.to_numeric(df["Units"], errors="coerce").fillna(0.0)
    for c in ["StartDate", "EndDate"]:
        df[c] = pd.to_datetime(df[c], errors="coerce")
    return df

def save_state_totals(df: pd.DataFrame) -> None:
    sales, _ = read_store_records()
    states = df if df is not None else pd.DataFrame(columns=STATE_TOTAL_COLUMNS)
    combine_store_records(sales, states).to_csv(DEFAULT_STORE_CSV, index=False)

def replace_state_totals_for_uploaded_weeks(existing: pd.DataFrame, new_rows: pd.DataFrame) -> pd.DataFrame:
    if existing is None or existing.empty:
        return new_rows.copy() if new_rows is not None else pd.DataFrame(columns=STATE_TOTAL_COLUMNS)
    if new_rows is None or new_rows.empty:
        return existing.copy()

    current = existing.copy()
    incoming = new_rows.copy()
    for frame in (current, incoming):
        for c in ["StartDate", "EndDate"]:
            frame[c] = pd.to_datetime(frame[c], errors="coerce")
        frame["State"] = frame["State"].astype(str).str.strip().str.upper()
        frame["Retailer"] = frame["Retailer"].map(norm_retailer)
        frame["SKU"] = frame["SKU"].map(norm_sku)

    target_keys = incoming[["StartDate", "EndDate"]].drop_duplicates()
    trimmed = current.merge(target_keys.assign(_replace=True), on=["StartDate", "EndDate"], how="left")
    trimmed = trimmed[trimmed["_replace"].isna()].drop(columns=["_replace"])
    combined = pd.concat([trimmed, incoming], ignore_index=True)
    return combined.drop_duplicates(subset=["State", "Retailer", "SKU", "StartDate", "EndDate"], keep="last")

def read_state_totals_workbook(uploaded_file, year: int) -> pd.DataFrame:
    fname = getattr(uploaded_file, "name", "upload.xlsx")
    xls = pd.ExcelFile(uploaded_file, engine="openpyxl")
    sheet_lookup = {str(s).strip().lower(): s for s in xls.sheet_names}
    sheet_name = sheet_lookup.get("state totals")
    if sheet_name is None:
        raise ValueError("No 'State Totals' worksheet found.")

    raw = pd.read_excel(xls, sheet_name=sheet_name, header=0, engine="openpyxl")
    raw = raw.dropna(how="all").dropna(axis=1, how="all")
    if raw.empty:
        return pd.DataFrame(columns=STATE_TOTAL_COLUMNS)

    colmap = {re.sub(r"[^a-z0-9]", "", str(c).strip().lower()): c for c in raw.columns}

    def col(*names):
        for name in names:
            key = re.sub(r"[^a-z0-9]", "", name.strip().lower())
            if key in colmap:
                return colmap[key]
        return None

    c_sku = col("sku", "sku number", "item", "item number")
    c_state = col("state", "st")
    c_units = col("units", "total units", "unit total", "qty", "quantity")
    c_retailer = col("retailer", "retail", "customer")

    sdt, edt = parse_date_range_from_filename(fname, year_hint=year)
    if sdt is None:
        sdt = pd.Timestamp(date.today() - timedelta(days=7))
        edt = pd.Timestamp(date.today())

    if c_sku is not None and c_state is not None and c_units is not None:
        out = pd.DataFrame({
            "State": raw[c_state],
            "Retailer": raw[c_retailer] if c_retailer is not None else "",
            "SKU": raw[c_sku],
            "Units": raw[c_units],
        })
    elif c_sku is not None:
        id_cols = [c_sku]
        if c_retailer is not None:
            id_cols.append(c_retailer)
        ignored = {c for c in [c_sku, c_retailer] if c is not None}
        state_cols = []
        for c in raw.columns:
            if c in ignored:
                continue
            name = str(c).strip().lower()
            if name in {"total", "grand total", "units", "total units"}:
                continue
            numeric = pd.to_numeric(raw[c], errors="coerce")
            if numeric.notna().any():
                state_cols.append(c)
        if not state_cols:
            raise ValueError("Could not identify state unit columns on the 'State Totals' worksheet.")
        melted = raw.melt(id_vars=id_cols, value_vars=state_cols, var_name="State", value_name="Units")
        out = pd.DataFrame({
            "State": melted["State"],
            "Retailer": melted[c_retailer] if c_retailer is not None else "",
            "SKU": melted[c_sku],
            "Units": melted["Units"],
        })
    else:
        raise ValueError("State Totals must include a SKU column.")

    out["State"] = out["State"].astype(str).str.strip().str.upper()
    out["Retailer"] = out["Retailer"].map(norm_retailer)
    out["SKU"] = out["SKU"].map(norm_sku)
    out["Units"] = pd.to_numeric(out["Units"], errors="coerce").fillna(0.0)
    out = out[out["SKU"].astype(str).str.strip().ne("")]
    out = out[out["SKU"].astype(str).str.lower().ne("sku")]
    out = out[out["State"].astype(str).str.strip().ne("")]
    out = out[~out["State"].astype(str).str.lower().isin(["state", "nan", "none", "total", "grand total"])]
    out = out[out["Units"].ne(0)]
    out["StartDate"] = pd.to_datetime(sdt)
    out["EndDate"] = pd.to_datetime(edt)
    out["SourceFile"] = fname
    return out[STATE_TOTAL_COLUMNS].reset_index(drop=True)

def enrich_state_totals(df_raw: pd.DataFrame, vm: pd.DataFrame) -> pd.DataFrame:
    df = df_raw.copy() if df_raw is not None else pd.DataFrame(columns=STATE_TOTAL_COLUMNS)
    for c in STATE_TOTAL_COLUMNS:
        if c not in df.columns:
            df[c] = np.nan
    df["State"] = df["State"].astype(str).str.strip().str.upper()
    df["Retailer"] = apply_retailer_renames(df["Retailer"].map(norm_retailer))
    df["SKU"] = df["SKU"].map(norm_sku)
    df["Units"] = pd.to_numeric(df["Units"], errors="coerce").fillna(0.0)
    for c in ["StartDate", "EndDate"]:
        df[c] = pd.to_datetime(df[c], errors="coerce")
    df["WeekEnd"] = df["EndDate"].fillna(df["StartDate"])

    if vm is not None and not vm.empty and {"Retailer", "SKU", "Vendor"}.issubset(vm.columns):
        mapping = vm.reindex(columns=["Retailer", "SKU", "Vendor", "Display SKU"])
        exact = mapping.drop_duplicates(subset=["Retailer", "SKU"])
        sku_only = (
            mapping[["SKU", "Vendor", "Display SKU"]]
            .dropna(subset=["SKU", "Vendor"])
            .drop_duplicates(subset=["SKU"])
            .rename(columns={"Vendor": "VendorBySKU", "Display SKU": "DisplaySKUBySKU"})
        )
        df = df.merge(exact, on=["Retailer", "SKU"], how="left")
        df = df.merge(sku_only, on="SKU", how="left")
        df["Vendor"] = df["Vendor"].fillna(df["VendorBySKU"])
        df["Display SKU"] = df["Display SKU"].fillna(df["DisplaySKUBySKU"])
        df = apply_display_skus(df)
        df = df.drop(columns=["VendorBySKU", "DisplaySKUBySKU"])
    else:
        df["Vendor"] = np.nan
    df["Vendor"] = df["Vendor"].fillna("Unknown").astype(str).str.strip()
    return add_quarter_columns(df, week_column="WeekEnd")

def replace_store_rows_for_uploaded_weeks(existing: pd.DataFrame, new_rows: pd.DataFrame) -> pd.DataFrame:
    if existing is None or existing.empty:
        return new_rows.copy() if new_rows is not None else pd.DataFrame(columns=BASE_COLUMNS)
    if new_rows is None or new_rows.empty:
        return existing.copy()

    current = existing.copy()
    incoming = new_rows.copy()

    for frame in (current, incoming):
        for c in ["StartDate", "EndDate"]:
            if c in frame.columns:
                frame[c] = pd.to_datetime(frame[c], errors="coerce")
        if "Retailer" in frame.columns:
            frame["Retailer"] = frame["Retailer"].map(norm_retailer)
        if "SKU" in frame.columns:
            frame["SKU"] = frame["SKU"].map(norm_sku)

    # A weekly workbook is the full picture for its week: retailers missing from it had no sales,
    # so drop every existing row for that week (keeping manual corrections for retailers not in the upload).
    target_weeks = incoming[["StartDate", "EndDate"]].drop_duplicates()
    trimmed = current.merge(target_weeks.assign(_week=True), on=["StartDate", "EndDate"], how="left")
    trimmed = trimmed.merge(
        incoming[["Retailer", "StartDate", "EndDate"]].drop_duplicates().assign(_retailer=True),
        on=["Retailer", "StartDate", "EndDate"],
        how="left",
    )
    is_manual = trimmed.get("SourceFile", pd.Series("", index=trimmed.index)).astype(str).str.startswith("Manual Correction::")
    drop = trimmed["_week"].notna() & (~is_manual | trimmed["_retailer"].notna())
    trimmed = trimmed[~drop].drop(columns=["_week", "_retailer"])

    combined = pd.concat([trimmed, incoming], ignore_index=True)
    combined = combined.drop_duplicates(
        # SourceFile can change between re-uploads of the same week; use business keys
        # so the latest upload replaces prior rows instead of doubling totals.
        subset=["Retailer", "SKU", "StartDate", "EndDate"],
        keep="last",
    )
    return combined

def update_existing_store_units(existing: pd.DataFrame, new_rows: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    if existing is None or existing.empty or new_rows is None or new_rows.empty:
        return existing.copy() if existing is not None else pd.DataFrame(columns=BASE_COLUMNS), {
            "matched": 0,
            "updated": 0,
            "unchanged": 0,
            "ignored": 0,
            "changes": pd.DataFrame(columns=["Retailer", "SKU", "StartDate", "EndDate", "Old Units", "New Units", "Difference"]),
        }

    current = existing.copy()
    incoming = new_rows.copy()
    keys = ["Retailer", "SKU", "StartDate", "EndDate"]

    for frame in (current, incoming):
        for c in ["Retailer", "SKU", "Units", "StartDate", "EndDate"]:
            if c not in frame.columns:
                frame[c] = np.nan
        frame["Retailer"] = frame["Retailer"].map(norm_retailer)
        frame["SKU"] = frame["SKU"].map(norm_sku)
        frame["Units"] = pd.to_numeric(frame["Units"], errors="coerce").fillna(0.0)
        for c in ["StartDate", "EndDate"]:
            frame[c] = pd.to_datetime(frame[c], errors="coerce")

    incoming = (
        incoming.dropna(subset=["StartDate", "EndDate"])
        .groupby(keys, as_index=False)
        .agg(Units=("Units", "sum"))
    )

    current_key_index = pd.MultiIndex.from_frame(current[keys]) if not current.empty else pd.MultiIndex.from_tuples([])
    incoming_key_index = pd.MultiIndex.from_frame(incoming[keys]) if not incoming.empty else pd.MultiIndex.from_tuples([])
    matched_keys = incoming_key_index.intersection(current_key_index)

    if len(matched_keys) == 0:
        return current, {
            "matched": 0,
            "updated": 0,
            "unchanged": 0,
            "ignored": int(len(incoming)),
            "changes": pd.DataFrame(columns=["Retailer", "SKU", "StartDate", "EndDate", "Old Units", "New Units", "Difference"]),
        }

    incoming_lookup = incoming.set_index(keys)["Units"]
    updated = 0
    unchanged = 0
    change_rows = []

    for key in matched_keys:
        new_units = float(incoming_lookup.loc[key])
        mask = pd.Series(True, index=current.index)
        for col, value in zip(keys, key):
            mask &= current[col].eq(value)
        old_units = pd.to_numeric(current.loc[mask, "Units"], errors="coerce").fillna(0.0)
        changed_mask = mask.copy()
        changed_mask.loc[mask] = old_units.ne(new_units).to_numpy()
        changed_count = int(changed_mask.sum())
        if changed_count:
            changed_old_units = pd.to_numeric(current.loc[changed_mask, "Units"], errors="coerce").fillna(0.0)
            for row_idx, old_units_value in changed_old_units.items():
                change_rows.append({
                    "Retailer": current.loc[row_idx, "Retailer"],
                    "SKU": current.loc[row_idx, "SKU"],
                    "StartDate": current.loc[row_idx, "StartDate"],
                    "EndDate": current.loc[row_idx, "EndDate"],
                    "Old Units": float(old_units_value),
                    "New Units": new_units,
                    "Difference": new_units - float(old_units_value),
                })
            current.loc[changed_mask, "Units"] = new_units
            updated += changed_count
        unchanged += int(mask.sum()) - changed_count

    return current, {
        "matched": int(len(matched_keys)),
        "updated": int(updated),
        "unchanged": int(unchanged),
        "ignored": int(len(incoming) - len(matched_keys)),
        "changes": pd.DataFrame(change_rows, columns=["Retailer", "SKU", "StartDate", "EndDate", "Old Units", "New Units", "Difference"]),
    }

def ingest_weekly_workbooks(uploaded_files, year: int, include_state_totals: bool = True) -> dict:
    uploaded_files = list(uploaded_files or [])
    all_sales_rows = []
    all_state_rows = []
    state_tabs_found = 0

    for up in uploaded_files:
        if hasattr(up, "seek"):
            up.seek(0)
        sales_rows = read_weekly_workbook(up, int(year))
        if sales_rows is not None and not sales_rows.empty:
            all_sales_rows.append(sales_rows)

        if include_state_totals:
            try:
                if hasattr(up, "seek"):
                    up.seek(0)
                state_rows = read_state_totals_workbook(up, int(year))
                if state_rows is not None and not state_rows.empty:
                    all_state_rows.append(state_rows)
                    state_tabs_found += 1
            except ValueError as e:
                if "No 'State Totals' worksheet found" not in str(e):
                    raise

    sales_merged = pd.concat(all_sales_rows, ignore_index=True) if all_sales_rows else pd.DataFrame()
    state_merged = pd.concat(all_state_rows, ignore_index=True) if all_state_rows else pd.DataFrame(columns=STATE_TOTAL_COLUMNS)

    store_cur = replace_store_rows_for_uploaded_weeks(load_store(), sales_merged)
    save_store(store_cur)

    if include_state_totals and not state_merged.empty:
        state_cur = replace_state_totals_for_uploaded_weeks(load_state_totals(), state_merged)
        save_state_totals(state_cur)

    return {
        "files": len(uploaded_files),
        "sales_rows": int(len(sales_merged)),
        "state_rows": int(len(state_merged)),
        "state_tabs_found": int(state_tabs_found),
    }

def read_missed_sales_file(uploaded_file) -> pd.DataFrame:
    """Read a manual correction file with columns: Retailer, Vendor, SKU, Date, Quantity."""
    name = getattr(uploaded_file, "name", "upload")
    if name.lower().endswith(".csv"):
        raw = pd.read_csv(uploaded_file)
    else:
        raw = pd.read_excel(uploaded_file, engine="openpyxl")

    colmap = {str(c).strip().lower(): c for c in raw.columns}

    def col(*names):
        for n in names:
            if n in colmap:
                return colmap[n]
        return None

    c_ret = col("retailer")
    c_ven = col("vendor")
    c_sku = col("sku", "sku#", "skunumber", "sku number")
    c_date = col("date", "sale date", "week date")
    c_qty = col("quantity", "qty", "units")

    missing = [n for n, c in [("Retailer", c_ret), ("SKU", c_sku), ("Date", c_date), ("Quantity", c_qty)] if c is None]
    if missing:
        raise ValueError(f"Missing required column(s): {', '.join(missing)}")

    out = pd.DataFrame({
        "Retailer": raw[c_ret].map(norm_retailer),
        "Vendor": raw[c_ven].astype(str).str.strip() if c_ven else "",
        "SKU": raw[c_sku].map(norm_sku),
        "Date": pd.to_datetime(raw[c_date], errors="coerce"),
        "Quantity": pd.to_numeric(raw[c_qty], errors="coerce"),
    })
    out = out[out["SKU"].astype(str).str.strip().ne("") & out["Date"].notna()]
    return out.reset_index(drop=True)


def match_weeks_for_dates(store: pd.DataFrame, dates: pd.Series) -> pd.DataFrame:
    """Match each date to the existing store week (StartDate/EndDate) that contains it.
    Returns a DataFrame with StartDate/EndDate columns aligned to `dates` (NaT where no week matches).
    """
    weeks = store[["StartDate", "EndDate"]].dropna().drop_duplicates().sort_values("StartDate").reset_index(drop=True)

    starts, ends = [], []
    for d in dates:
        if pd.isna(d):
            starts.append(pd.NaT)
            ends.append(pd.NaT)
            continue
        hit = weeks[(weeks["StartDate"] <= d) & (weeks["EndDate"] >= d)]
        if not hit.empty:
            starts.append(hit.iloc[0]["StartDate"])
            ends.append(hit.iloc[0]["EndDate"])
        else:
            starts.append(pd.NaT)
            ends.append(pd.NaT)
    return pd.DataFrame({"StartDate": starts, "EndDate": ends})


def append_missed_sales_rows(store: pd.DataFrame, new_rows: pd.DataFrame) -> pd.DataFrame:
    """Add missed-sale rows on top of the store without touching existing rows for that week."""
    if new_rows is None or new_rows.empty:
        return store
    combined = pd.concat([store, new_rows], ignore_index=True)
    combined = combined.drop_duplicates(subset=["Retailer", "SKU", "StartDate", "EndDate", "SourceFile"], keep="last")
    return combined


def load_vendor_map() -> pd.DataFrame:
    if not DEFAULT_VENDOR_MAP.exists():
        return pd.DataFrame(columns=["Retailer","SKU","Price","Vendor","Display SKU"])
    df = pd.read_excel(DEFAULT_VENDOR_MAP, sheet_name=0, engine="openpyxl")
    # Minimal standardization
    for c in ["Retailer","SKU","Vendor"]:
        if c in df.columns:
            df[c] = df[c].astype(str).str.strip()
    if "Display SKU" not in df.columns:
        df["Display SKU"] = ""
    display_sku = df["Display SKU"].fillna("").astype(str).str.strip()
    # Capture column B's spelling before normalizing the source matching key.
    df["Display SKU"] = display_sku.where(display_sku.ne(""), df["SKU"])
    if "SKU" in df.columns:
        df["SKU"] = df["SKU"].map(norm_sku)
    if "Retailer" in df.columns:
        df["Retailer"] = df["Retailer"].map(norm_retailer)
        renamed = df["Retailer"].isin(load_retailer_renames().keys())
        df["Retailer"] = apply_retailer_renames(df["Retailer"])
        # Explicit rows for the new retailer name win over renamed old-name rows.
        df = df.assign(_renamed=renamed).sort_values("_renamed", kind="stable")
        df = df[~(df["_renamed"] & df.duplicated(subset=["Retailer", "SKU"], keep="first"))].drop(columns=["_renamed"])
    if "Price" in df.columns:
        df["Price"] = pd.to_numeric(df["Price"], errors="coerce")
    return df[["Retailer","SKU","Price","Vendor","Display SKU"]].copy()

def apply_display_skus(df: pd.DataFrame) -> pd.DataFrame:
    """Use display labels verbatim after source-key joins, never for stored source SKUs."""
    df = df.copy()
    display_sku = df["Display SKU"].fillna("").astype(str).str.strip()
    df["SKU"] = display_sku.where(display_sku.ne(""), df["SKU"])
    return df.drop(columns=["Display SKU"])


def enrich_sales(df_raw: pd.DataFrame, vm: pd.DataFrame) -> pd.DataFrame:
    """Return a fully-enriched fact table with Vendor, Price, Sales, and a weekly key."""
    df = df_raw.copy()
    # Ensure base columns exist
    for c in ["Retailer","SKU","Units","UnitPrice","StartDate","EndDate","SourceFile"]:
        if c not in df.columns:
            df[c] = np.nan
    df["Retailer"] = apply_retailer_renames(df["Retailer"].map(norm_retailer))
    df["SKU"] = df["SKU"].map(norm_sku)
    df["Units"] = pd.to_numeric(df["Units"], errors="coerce").fillna(0.0)

    # Merge vendor map (Retailer+SKU)
    # Spaced and unspaced aliases can normalize to identical map rows.
    m = vm.drop_duplicates().copy()
    df = df.merge(m, on=["Retailer","SKU"], how="left", suffixes=("","_map"))
    # Use UnitPrice if present, else map Price
    df["UnitPrice"] = pd.to_numeric(df.get("UnitPrice"), errors="coerce")
    df["Price"] = np.where(df["UnitPrice"].notna(), df["UnitPrice"], df["Price"])
    df["Sales"] = df["Units"] * df["Price"].fillna(0.0)
    df = apply_display_skus(df)

    df["Vendor"] = df["Vendor"].fillna("Unknown").astype(str).str.strip()
    df["StartDate"] = pd.to_datetime(df["StartDate"], errors="coerce")
    df["EndDate"] = pd.to_datetime(df["EndDate"], errors="coerce")
    # Weekly key: use EndDate; fallback to StartDate
    df["WeekEnd"] = df["EndDate"].fillna(df["StartDate"])
    df["WeekEnd"] = pd.to_datetime(df["WeekEnd"], errors="coerce")
    df["Year"] = df["WeekEnd"].dt.year
    df["MonthNum"] = df["WeekEnd"].dt.month
    df["QuarterNum"] = df["WeekEnd"].dt.quarter
    df["Quarter"] = df["QuarterNum"].map(lambda q: f"Q{int(q)}" if pd.notna(q) else np.nan)
    df["YearQuarter"] = np.where(df["Year"].notna() & df["Quarter"].notna(), df["Year"].astype("Int64").astype(str) + " " + df["Quarter"].astype(str), np.nan)
    df = add_quarter_columns(df, week_column="WeekEnd")
    # Display label like "2026-01-05 / 2026-01-09"
    df["WeekLabel"] = df.apply(
        lambda r: (f"{r['StartDate'].date()} / {r['EndDate'].date()}" if pd.notna(r["StartDate"]) and pd.notna(r["EndDate"]) else (str(r["WeekEnd"].date()) if pd.notna(r["WeekEnd"]) else "")),
        axis=1
    )
    return df

# -----------------------------
# Period selection
# -----------------------------
@dataclass
class Period:
    start: pd.Timestamp
    end: pd.Timestamp

def _safe_max_ts(s: pd.Series) -> Optional[pd.Timestamp]:
    s2 = pd.to_datetime(s, errors="coerce")
    s2 = s2.dropna()
    return None if s2.empty else s2.max()

def pick_period(df: pd.DataFrame, mode: str, n_weeks: int = 8) -> Optional[Period]:
    """Choose the current (A) period based on mode using df's max WeekEnd as anchor."""
    anchor = _safe_max_ts(df.get("WeekEnd", pd.Series(dtype="datetime64[ns]")))
    if anchor is None:
        return None

    if mode.startswith("Last "):
        # "Last 4 weeks", etc.
        weeks = int(re.findall(r"\d+", mode)[0])
        start = anchor - pd.Timedelta(days=(7*weeks - 1))
        return Period(start=start.normalize(), end=anchor.normalize())
    if mode == "Week (latest)":
        start = anchor - pd.Timedelta(days=6)
        return Period(start=start.normalize(), end=anchor.normalize())
    if mode == "This Month":
        start = pd.Timestamp(year=anchor.year, month=anchor.month, day=1)
        return Period(start=start, end=anchor.normalize())
    if mode.startswith("Last ") and "month" in mode.lower():
        months = int(re.findall(r"\d+", mode)[0])
        start = (anchor.normalize() - pd.DateOffset(months=months) + pd.Timedelta(days=1)).normalize()
        return Period(start=start, end=anchor.normalize())
    if mode == "YTD" or mode == "This Year":
        start = pd.Timestamp(year=anchor.year, month=1, day=1)
        return Period(start=start, end=anchor.normalize())
    if mode.startswith("Last ") and "year" in mode.lower():
        years = int(re.findall(r"\d+", mode)[0])
        start = (anchor.normalize() - pd.DateOffset(years=years) + pd.Timedelta(days=1)).normalize()
        return Period(start=start, end=anchor.normalize())
    return None

def period_prev_same_length(p: Period) -> Period:
    length = (p.end - p.start).days + 1
    end = p.start - pd.Timedelta(days=1)
    start = end - pd.Timedelta(days=length-1)
    return Period(start=start.normalize(), end=end.normalize())

def period_yoy(p: Period) -> Period:
    # Shift by 1 year (approx) using DateOffset to handle leap years
    start = (p.start - pd.DateOffset(years=1)).normalize()
    end = (p.end - pd.DateOffset(years=1)).normalize()
    return Period(start=start, end=end)

def filter_by_period(df: pd.DataFrame, p: Period) -> pd.DataFrame:
    w = pd.to_datetime(df["WeekEnd"], errors="coerce")
    return df[(w >= p.start) & (w <= p.end)].copy()

def available_month_labels(df: pd.DataFrame) -> List[str]:
    w = pd.to_datetime(df.get("WeekEnd"), errors="coerce")
    vals = sorted(pd.Series(w.dropna().dt.to_period("M").astype(str)).unique().tolist())
    return vals

def available_year_labels(df: pd.DataFrame) -> List[str]:
    w = pd.to_datetime(df.get("WeekEnd"), errors="coerce")
    vals = sorted(pd.Series(w.dropna().dt.year.astype(int).astype(str)).unique().tolist())
    return vals


US_HOLIDAYS = (
    "New Year's Day",
    "Martin Luther King Jr. Day",
    "Presidents' Day",
    "Easter Sunday",
    "Good Friday",
    "Memorial Day",
    "Juneteenth",
    "Independence Day",
    "Labor Day",
    "Indigenous Peoples' Day / Columbus Day",
    "Veterans Day",
    "Thanksgiving",
    "Christmas Day",
)


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def holiday_date(holiday: str, year: int) -> date:
    """Return the US calendar date for a supported holiday and year."""
    year = int(year)
    if holiday == "New Year's Day":
        return date(year, 1, 1)
    if holiday == "Martin Luther King Jr. Day":
        return _nth_weekday(year, 1, 0, 3)
    if holiday == "Presidents' Day":
        return _nth_weekday(year, 2, 0, 3)
    if holiday in ("Easter Sunday", "Good Friday"):
        # Gregorian Easter date (Anonymous Gregorian algorithm).
        a = year % 19
        b, c = divmod(year, 100)
        d, e = divmod(b, 4)
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i, k = divmod(c, 4)
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l) // 451
        month = (h + l - 7 * m + 114) // 31
        day = (h + l - 7 * m + 114) % 31 + 1
        easter = date(year, month, day)
        return easter if holiday == "Easter Sunday" else easter - timedelta(days=2)
    if holiday == "Memorial Day":
        return _last_weekday(year, 5, 0)
    if holiday == "Juneteenth":
        return date(year, 6, 19)
    if holiday == "Independence Day":
        return date(year, 7, 4)
    if holiday == "Labor Day":
        return _nth_weekday(year, 9, 0, 1)
    if holiday == "Indigenous Peoples' Day / Columbus Day":
        return _nth_weekday(year, 10, 0, 2)
    if holiday == "Veterans Day":
        return date(year, 11, 11)
    if holiday == "Thanksgiving":
        return _nth_weekday(year, 11, 3, 4)
    if holiday == "Christmas Day":
        return date(year, 12, 25)
    raise ValueError(f"Unsupported holiday: {holiday}")


def filter_by_holiday_years(df: pd.DataFrame, years: List[str], holiday: str) -> pd.DataFrame:
    """Select each year's sales week for a holiday.

    Weekend holidays use the latest report week ending before the holiday.
    """
    if holiday not in US_HOLIDAYS:
        raise ValueError(f"Unsupported holiday: {holiday}")
    if df.empty or not years or "WeekEnd" not in df.columns:
        return df.iloc[0:0].copy()

    week_end = pd.to_datetime(df["WeekEnd"], errors="coerce")
    week_start = (
        pd.to_datetime(df["StartDate"], errors="coerce")
        if "StartDate" in df.columns
        else week_end - pd.Timedelta(days=6)
    )
    week_finish = (
        pd.to_datetime(df["EndDate"], errors="coerce")
        if "EndDate" in df.columns
        else week_end
    )
    week_start = week_start.fillna(week_end - pd.Timedelta(days=6))
    week_finish = week_finish.fillna(week_end)

    matched = []
    for year_label in years:
        year = int(year_label)
        day = pd.Timestamp(holiday_date(holiday, year))
        if day.weekday() >= 5:
            prior_finishes = week_finish[week_finish.lt(day) & week_finish.ge(day - pd.Timedelta(days=7))]
            mask = week_finish.eq(prior_finishes.max()) if not prior_finishes.empty else pd.Series(False, index=df.index)
        else:
            mask = week_start.le(day) & week_finish.ge(day)
        if mask.any():
            part = df.loc[mask].copy()
            part["HolidayYear"] = str(year)
            part["HolidayDate"] = day
            matched.append(part)

    if not matched:
        result = df.iloc[0:0].copy()
        result["HolidayYear"] = pd.Series(dtype=str)
        result["HolidayDate"] = pd.Series(dtype="datetime64[ns]")
        return result
    return pd.concat(matched, ignore_index=True)


def available_quarter_labels(df: pd.DataFrame) -> List[str]:
    w = pd.to_datetime(df.get("WeekEnd"), errors="coerce")
    w = w.dropna()
    if w.empty:
        return []

    years = w.dt.year.astype(int)
    quarters = w.dt.quarter.astype(int)
    keys = pd.DataFrame({"Year": years, "Quarter": quarters}).drop_duplicates()
    keys = keys.sort_values(["Year", "Quarter"]).reset_index(drop=True)
    return [f"Q{int(q)} {int(y)}" for y, q in keys[["Year", "Quarter"]].itertuples(index=False)]

def filter_by_period_labels(df: pd.DataFrame, labels: List[str], granularity: str) -> pd.DataFrame:
    out = df.copy()
    if not labels:
        return out.iloc[0:0].copy()
    if granularity == "Holiday":
        if "HolidayYear" not in out.columns:
            return out.iloc[0:0].copy()
        keys = out["HolidayYear"].astype(str)
    else:
        w = pd.to_datetime(out["WeekEnd"], errors="coerce")
    if granularity == "Month":
        keys = w.dt.to_period("M").astype(str)
    elif granularity == "Quarter":
        keys = "Q" + w.dt.quarter.astype("Int64").astype(str) + " " + w.dt.year.astype("Int64").astype(str)
    elif granularity != "Holiday":
        keys = w.dt.year.astype("Int64").astype(str)
    return out[keys.isin(labels)].copy()

def period_from_df(df: pd.DataFrame) -> Optional[Period]:
    w = pd.to_datetime(df.get("WeekEnd"), errors="coerce").dropna()
    if w.empty:
        return None
    return Period(start=w.min().normalize(), end=w.max().normalize())

def compact_selection_label(labels: List[str], granularity: str) -> str:
    if not labels:
        return f"Selected {granularity.lower()}s"
    if len(labels) <= 3:
        return ", ".join(labels)
    return f"{len(labels)} selected {granularity.lower()}s"


def timeframe_short_label(timeframe: str) -> str:
    """Compact label used in column headings."""
    if timeframe.startswith("Last ") and "week" in timeframe.lower():
        m = re.findall(r"\d+", timeframe)
        if m:
            return f"{m[0]}W"
    if timeframe.startswith("Week"):
        return "Wk"
    if timeframe == "YTD" or timeframe == "This Year":
        return "YTD" if timeframe == "YTD" else "Year"
    if timeframe == "This Month":
        return "Month"
    if timeframe == "Custom Months":
        return "Months"
    if timeframe == "Custom Years":
        return "Years"
    if timeframe == "Custom Quarters":
        return "Quarters"
    if timeframe.startswith("Last ") and "month" in timeframe.lower():
        m = re.findall(r"\d+", timeframe)
        if m:
            return f"{m[0]}M"
    if timeframe.startswith("Last ") and "year" in timeframe.lower():
        m = re.findall(r"\d+", timeframe)
        if m:
            return f"{m[0]}Y"
    return timeframe

def ab_labels(timeframe: str, compare_mode: str, pA: Period, pB: Optional[Period]) -> Tuple[str, Optional[str]]:
    """Human-friendly labels for A/B periods."""
    tf = timeframe_short_label(timeframe)
    a = f"Current {tf}"
    if compare_mode == "None" or pB is None:
        return a, None
    if compare_mode.startswith("Prior"):
        b = f"Prior {tf}"
    else:
        b = f"YoY {tf}"
    return a, b

def rename_ab_columns(df: pd.DataFrame, a_label: str, b_label: Optional[str]) -> pd.DataFrame:
    """Rename Sales_A/B and Units_A/B columns to readable headings."""
    rename = {}
    if "Sales_A" in df.columns:
        rename["Sales_A"] = f"Sales ({a_label})"
    if "Units_A" in df.columns:
        rename["Units_A"] = f"Units ({a_label})"
    if b_label:
        if "Sales_B" in df.columns:
            rename["Sales_B"] = f"Sales ({b_label})"
        if "Units_B" in df.columns:
            rename["Units_B"] = f"Units ({b_label})"
    else:
        # if B exists but no label, keep generic
        if "Sales_B" in df.columns:
            rename["Sales_B"] = "Sales (Comparison)"
        if "Units_B" in df.columns:
            rename["Units_B"] = "Units (Comparison)"
    out = df.rename(columns=rename).copy()
    return out

def format_period_range(p: Period) -> str:
    return f"{p.start.date().isoformat()} → {p.end.date().isoformat()}"

# -----------------------------
# KPI + analytics engines
# -----------------------------
def calc_kpis(df: pd.DataFrame) -> Dict[str, float]:
    sales = float(df["Sales"].sum())
    units = float(df["Units"].sum())
    asp = float(sales / units) if units else 0.0
    active_skus = int(df.loc[df["Sales"] > 0, "SKU"].nunique())
    active_retailers = int(df.loc[df["Sales"] > 0, "Retailer"].nunique())
    active_vendors = int(df.loc[df["Sales"] > 0, "Vendor"].nunique())
    return {
        "Sales": sales,
        "Units": units,
        "ASP": asp,
        "Active SKUs": active_skus,
        "Active Retailers": active_retailers,
        "Active Vendors": active_vendors,
    }

def calc_delta(a: Dict[str, float], b: Dict[str, float]) -> Dict[str, float]:
    out = {}
    for k, va in a.items():
        vb = b.get(k, 0.0)
        out[k] = va - vb
    return out

def pct_change(cur: float, prev: float) -> float:
    if prev == 0:
        return np.nan if cur == 0 else np.inf
    return (cur - prev) / prev

def drivers(df_a: pd.DataFrame, df_b: pd.DataFrame, level: str) -> pd.DataFrame:
    """Top drivers by contribution (Sales_A - Sales_B)."""
    g = [level]
    a = df_a.groupby(g, as_index=False).agg(Sales_A=("Sales","sum"), Units_A=("Units","sum"))
    b = df_b.groupby(g, as_index=False).agg(Sales_B=("Sales","sum"), Units_B=("Units","sum"))
    m = a.merge(b, on=g, how="outer").fillna(0.0)
    m["Sales_Δ"] = m["Sales_A"] - m["Sales_B"]
    m["Units_Δ"] = m["Units_A"] - m["Units_B"]
    total = float(m["Sales_Δ"].sum())
    denom = float(m["Sales_Δ"].abs().sum())
    m["Contribution_%"] = np.where(denom != 0, (m["Sales_Δ"] / denom), 0.0)
    m = m.sort_values("Sales_Δ", ascending=False)
    return m

def weekly_series(df: pd.DataFrame, by: List[str]) -> pd.DataFrame:
    s = df.groupby(by + ["WeekEnd"], as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum"))
    s = s.sort_values("WeekEnd")
    return s

def trend_slope(values: np.ndarray) -> float:
    if values.size < 3:
        return 0.0
    x = np.arange(values.size, dtype=float)
    y = values.astype(float)
    if np.all(np.isnan(y)) or np.all(y == 0):
        return 0.0
    # Replace nans with 0 for stability
    y = np.nan_to_num(y, nan=0.0)
    return float(np.polyfit(x, y, 1)[0])

def classify_trend(series: pd.Series, min_weeks: int = 8) -> Tuple[str, float, int, int]:
    y = np.array(series.values, dtype=float)
    slope = trend_slope(y)
    weeks_up = int(np.sum(np.diff(y) > 0))
    weeks_down = int(np.sum(np.diff(y) < 0))
    # threshold scales with median magnitude to avoid tiny-noise labeling
    med = float(np.median(np.abs(y))) if y.size else 0.0
    thr = max(1.0, 0.03 * med)  # 3% of median, min 1
    if slope > thr and weeks_up >= max(2, (min_weeks//2)):
        return ("Increasing", slope, weeks_up, weeks_down)
    if slope < -thr and weeks_down >= max(2, (min_weeks//2)):
        return ("Declining", slope, weeks_up, weeks_down)
    return ("Flat", slope, weeks_up, weeks_down)

def momentum_score(series: pd.Series) -> float:
    y = np.array(series.values, dtype=float)
    if y.size < 3:
        return 0.0
    y = np.nan_to_num(y, nan=0.0)
    slope = trend_slope(y)
    # normalize slope vs median
    med = np.median(np.abs(y)) if np.any(y) else 1.0
    trend = np.clip((slope / max(1.0, med)) * 30.0, -30.0, 30.0)

    # acceleration: last 2 vs prior 4
    recent = np.mean(y[-2:]) if y.size >= 2 else y[-1]
    prior = np.mean(y[-6:-2]) if y.size >= 6 else (np.mean(y[:-2]) if y.size > 2 else y[0])
    accel = 0.0
    if prior != 0:
        accel = np.clip(((recent - prior) / abs(prior)) * 20.0, -20.0, 20.0)
    else:
        accel = 20.0 if recent > 0 else 0.0

    # consistency
    up = np.sum(np.diff(y) > 0)
    denom = max(1, y.size - 1)
    cons = np.clip((up / denom) * 50.0, 0.0, 50.0)

    score = float(np.clip(trend + accel + cons, 0.0, 100.0))
    return score

def momentum_label(score: float) -> str:
    if score >= 80:
        return "Strong Up"
    if score >= 60:
        return "Up"
    if score >= 40:
        return "Neutral"
    if score >= 20:
        return "Down"
    return "Strong Down"

def build_momentum(df_hist: pd.DataFrame, group_level: str, lookback_weeks: int = 8) -> pd.DataFrame:
    """Compute momentum for each group using last N weeks."""
    s = weekly_series(df_hist, [group_level])
    # limit to last N weeks per group
    out_rows = []
    for key, g in s.groupby(group_level):
        g = g.sort_values("WeekEnd")
        g = g.tail(lookback_weeks)
        score = momentum_score(g["Sales"])
        trend, slope, wu, wd = classify_trend(g["Sales"], min_weeks=min(lookback_weeks, len(g)))
        out_rows.append({
            group_level: key,
            "Momentum": score,
            "Momentum Label": momentum_label(score),
            "Trend": trend,
            "Slope": slope,
            "Weeks Up": wu,
            "Weeks Down": wd,
            "Sales (lookback)": float(g["Sales"].sum()),
            "Units (lookback)": float(g["Units"].sum()),
        })
    out = pd.DataFrame(out_rows)
    if not out.empty:
        out = out.sort_values(["Momentum","Sales (lookback)"], ascending=[False, False])
    return out

# -----------------------------
# Newness / lifecycle
# -----------------------------
def first_sale_ever(df_all: pd.DataFrame, p: Period) -> pd.DataFrame:
    d = df_all[df_all["Sales"] > 0].copy()
    if d.empty:
        return d
    # Ensure we pull Retailer/Vendor from the actual first-sale row (not arbitrary group order)
    d = d.sort_values(["SKU", "WeekEnd"])
    first_week = d.groupby("SKU", as_index=False).agg(FirstWeek=("WeekEnd", "min"))
    first_rows = d.merge(first_week, on=["SKU"], how="inner")
    first_rows = first_rows[first_rows["WeekEnd"] == first_rows["FirstWeek"]].copy()
    # If multiple retailers on same first week, just take the first row after sorting
    first_rows = first_rows.groupby("SKU", as_index=False).first()
    first_rows = first_rows.rename(columns={"Retailer": "FirstRetailer", "Vendor": "FirstVendor"})
    in_period = first_rows[(first_rows["FirstWeek"] >= p.start) & (first_rows["FirstWeek"] <= p.end)].copy()
    return in_period.sort_values("FirstWeek")

def new_placement(df_all: pd.DataFrame, p: Period) -> pd.DataFrame:
    d = df_all[df_all["Sales"] > 0].copy()
    if d.empty:
        return d
    d = d.sort_values(["SKU", "Retailer", "WeekEnd"])
    first_week = d.groupby(["SKU", "Retailer"], as_index=False).agg(FirstWeek=("WeekEnd", "min"))
    first_rows = d.merge(first_week, on=["SKU", "Retailer"], how="inner")
    first_rows = first_rows[first_rows["WeekEnd"] == first_rows["FirstWeek"]].copy()
    first_rows = first_rows.groupby(["SKU", "Retailer"], as_index=False).first()
    first_rows = first_rows.rename(columns={"Vendor": "Vendor"})
    in_period = first_rows[(first_rows["FirstWeek"] >= p.start) & (first_rows["FirstWeek"] <= p.end)].copy()
    # Exclude those that are also first sale ever
    first_sku = d.groupby("SKU", as_index=False).agg(SKUFirst=("WeekEnd", "min"))
    in_period = in_period.merge(first_sku, on="SKU", how="left")
    in_period = in_period[in_period["SKUFirst"] < in_period["FirstWeek"]]
    return in_period.sort_values("FirstWeek")

def reactivated(df_all: pd.DataFrame, p: Period, dormant_weeks: int = 8) -> pd.DataFrame:
    # A SKU with sales in current period, and previously had a gap of >= dormant_weeks with no sales.
    d = df_all.copy()
    d = d.sort_values("WeekEnd")
    # build weekly sales per SKU
    s = weekly_series(d, ["SKU"])
    if s.empty:
        return pd.DataFrame(columns=["SKU","ReactivatedWeek","DormantWeeks"])
    out=[]
    for sku, g in s.groupby("SKU"):
        g = g.sort_values("WeekEnd")
        # mark weeks with sales>0
        g["HasSales"] = g["Sales"] > 0
        # consider weeks within current period
        cur = g[(g["WeekEnd"] >= p.start) & (g["WeekEnd"] <= p.end) & (g["HasSales"])]
        if cur.empty:
            continue
        # find most recent sale before current period
        prev_sales = g[(g["WeekEnd"] < p.start) & (g["HasSales"])]
        if prev_sales.empty:
            continue
        last_prev = prev_sales["WeekEnd"].max()
        first_cur = cur["WeekEnd"].min()
        gap_weeks = int((first_cur - last_prev).days // 7)  # approximate
        if gap_weeks >= dormant_weeks:
            out.append({"SKU": sku, "ReactivatedWeek": first_cur, "DormantWeeks": gap_weeks})
    return pd.DataFrame(out).sort_values("ReactivatedWeek") if out else pd.DataFrame(columns=["SKU","ReactivatedWeek","DormantWeeks"])

def lifecycle_table(df_all: pd.DataFrame, p: Period, lookback_weeks: int = 8) -> pd.DataFrame:
    # Stage per SKU using full history but relative to current period.
    s = weekly_series(df_all, ["SKU"])
    if s.empty:
        return pd.DataFrame(columns=["SKU","Stage","Momentum","Sales (lookback)"])
    # universe and anchor = period end
    anchor = p.end
    lb_start = anchor - pd.Timedelta(days=(7*lookback_weeks - 1))
    out=[]
    first_week = df_all[df_all["Sales"] > 0].groupby("SKU")["WeekEnd"].min()
    last_week = df_all[df_all["Sales"] > 0].groupby("SKU")["WeekEnd"].max()

    # placements
    fr = df_all[df_all["Sales"] > 0].groupby(["SKU","Retailer"])["WeekEnd"].min().reset_index().rename(columns={"WeekEnd":"FirstWeekRetailer"})

    for sku, g in s.groupby("SKU"):
        g = g.sort_values("WeekEnd")
        # window
        gw = g[(g["WeekEnd"] >= lb_start) & (g["WeekEnd"] <= anchor)].copy()
        mom = momentum_score(gw["Sales"]) if not gw.empty else 0.0
        sales_lb = float(gw["Sales"].sum()) if not gw.empty else 0.0
        units_lb = float(gw["Units"].sum()) if (not gw.empty and "Units" in gw.columns) else 0.0

        fw = first_week.get(sku, pd.NaT)
        lw = last_week.get(sku, pd.NaT)

        stage = "Mature"
        trend = "Flat"
        slope = 0.0
        weeks_up = 0
        weeks_down = 0
        last_w_sales = float(gw["Sales"].iloc[-1]) if len(gw) >= 1 else 0.0
        prev_w_sales = float(gw["Sales"].iloc[-2]) if len(gw) >= 2 else 0.0
        wow_sales = last_w_sales - prev_w_sales if len(gw) >= 2 else np.nan
        # Launch: first sale ever in current period
        if pd.notna(fw) and (fw >= p.start) and (fw <= p.end):
            stage = "Launch"
        else:
            # Dormant: no sale in lookback window
            if pd.isna(lw) or lw < lb_start:
                stage = "Dormant"
            else:
                # Growth/Decline based on trend classification in lookback
                if not gw.empty:
                    trend, slope, wu, wd = classify_trend(gw["Sales"], min_weeks=min(lookback_weeks, len(gw)))
                    weeks_up, weeks_down = int(wu), int(wd)
                    if trend == "Increasing":
                        stage = "Growth"
                    elif trend == "Declining":
                        stage = "Decline"
                    else:
                        stage = "Mature"

        out.append({
            "SKU": sku,
            "Stage": stage,
            "Trend": trend,
            "Momentum": mom,
            "Sales (lookback)": sales_lb,
            "Units (lookback)": units_lb,
            "First Sale": fw,
            "Last Sale": lw,
            "Slope": float(slope),
            "Weeks Up": int(weeks_up),
            "Weeks Down": int(weeks_down),
            "Last Week Sales": float(last_w_sales),
            "WoW Sales Δ": float(wow_sales) if not pd.isna(wow_sales) else np.nan,
        })
    out_df = pd.DataFrame(out)
    if not out_df.empty:
        out_df = out_df.sort_values(["Stage","Momentum","Sales (lookback)"], ascending=[True, False, False])
    return out_df

# -----------------------------
# Opportunity detector
# -----------------------------
def opportunity_detector(df_all: pd.DataFrame, df_a: pd.DataFrame, df_b: pd.DataFrame, p: Period) -> Dict[str, pd.DataFrame]:
    retailers = sorted(df_all["Retailer"].dropna().unique().tolist())
    if not retailers:
        retailers = []
    # Momentum per SKU on full history up to period end
    anchor = p.end
    df_hist = df_all[df_all["WeekEnd"] <= anchor].copy()
    mom_sku = build_momentum(df_hist, "SKU", lookback_weeks=8)
    mom_sku = mom_sku.set_index("SKU") if not mom_sku.empty else pd.DataFrame()

    # Current period retailer presence per SKU
    cur = df_a.groupby(["SKU","Retailer"], as_index=False).agg(Sales=("Sales","sum"))
    cur_pos = cur[cur["Sales"] > 0].copy()

    # 1) High momentum + low distribution
    hml = []
    if not cur_pos.empty:
        selling_counts = cur_pos.groupby("SKU")["Retailer"].nunique()
        for sku, cnt in selling_counts.items():
            score = float(mom_sku.loc[sku, "Momentum"]) if (isinstance(mom_sku, pd.DataFrame) and sku in mom_sku.index) else 0.0
            if score >= 80 and cnt <= 1:
                hml.append({"SKU": sku, "Momentum": score, "Retailers Selling": int(cnt)})
    high_mom_low_dist = pd.DataFrame(hml).sort_values(["Momentum","Retailers Selling"], ascending=[False, True]) if hml else pd.DataFrame(columns=["SKU","Momentum","Retailers Selling"])

    # 2) Under-distributed opportunities (missing retailer where vendor is active)
    under = []
    # vendor activity by retailer in current period
    vend_ret = df_a.groupby(["Vendor","Retailer"], as_index=False).agg(Sales=("Sales","sum"))
    vend_ret = vend_ret[vend_ret["Sales"] > 0]
    vend_active = set(zip(vend_ret["Vendor"], vend_ret["Retailer"]))

    sku_vendor = df_all.groupby("SKU", as_index=False).agg(Vendor=("Vendor","first"))
    sku_to_vendor = dict(zip(sku_vendor["SKU"], sku_vendor["Vendor"]))
    if not df_a.empty:
        sku_rets = cur_pos.groupby("SKU")["Retailer"].apply(set).to_dict()
        for sku, sold_set in sku_rets.items():
            score = float(mom_sku.loc[sku, "Momentum"]) if (isinstance(mom_sku, pd.DataFrame) and sku in mom_sku.index) else 0.0
            if score < 60:
                continue
            vendor = sku_to_vendor.get(sku, "Unknown")
            for r in retailers:
                if r in sold_set:
                    continue
                if (vendor, r) in vend_active:
                    under.append({"SKU": sku, "Vendor": vendor, "Missing Retailer": r, "Momentum": score})
    under_df = pd.DataFrame(under).sort_values(["Momentum"], ascending=False) if under else pd.DataFrame(columns=["SKU","Vendor","Missing Retailer","Momentum"])

    # 3) Retailer growth gaps (vendor-level by default)
    a = df_a.groupby(["Vendor","Retailer"], as_index=False).agg(Sales_A=("Sales","sum"))
    b = df_b.groupby(["Vendor","Retailer"], as_index=False).agg(Sales_B=("Sales","sum"))
    m = a.merge(b, on=["Vendor","Retailer"], how="outer").fillna(0.0)
    # compute growth %
    m["Growth_%"] = m.apply(lambda r: pct_change(float(r["Sales_A"]), float(r["Sales_B"])), axis=1)
    # For each vendor, compute range across retailers (max-min)
    gaps=[]
    for vendor, g in m.groupby("Vendor"):
        if g.empty:
            continue
        # require some meaningful base
        if float(g["Sales_A"].sum()) < 500:
            continue
        # ignore inf/nan
        gg = g.replace([np.inf, -np.inf], np.nan).dropna(subset=["Growth_%"])
        if gg.empty:
            continue
        mx = float(gg["Growth_%"].max())
        mn = float(gg["Growth_%"].min())
        if (mx - mn) >= 0.30:  # 30pp gap
            # show top and bottom retailer
            top = gg.loc[gg["Growth_%"].idxmax()]
            bot = gg.loc[gg["Growth_%"].idxmin()]
            gaps.append({
                "Vendor": vendor,
                "Best Retailer": top["Retailer"],
                "Best Growth %": top["Growth_%"],
                "Worst Retailer": bot["Retailer"],
                "Worst Growth %": bot["Growth_%"],
                "Gap (pp)": (mx - mn),
                "Sales A": float(g["Sales_A"].sum()),
            })
    gaps_df = pd.DataFrame(gaps).sort_values("Gap (pp)", ascending=False) if gaps else pd.DataFrame(columns=["Vendor","Best Retailer","Best Growth %","Worst Retailer","Worst Growth %","Gap (pp)","Sales A"])

    return {
        "High Momentum / Low Distribution": high_mom_low_dist,
        "Under-distributed Opportunities": under_df,
        "Retailer Growth Gaps": gaps_df,
    }

# -----------------------------
# UI helpers
# -----------------------------
def money(x: float) -> str:
    return f"${x:,.0f}"

def fmt_currency(x: float) -> str:
    return money(float(x))

def fmt_int(x: float) -> str:
    return f"{float(x):,.0f}"

def pct_fmt(x: float) -> str:
    if pd.isna(x):
        return ""
    if x == np.inf:
        return "∞"
    if x == -np.inf:
        return "-∞"
    return f"{x*100:,.1f}%"


def kpi_card(label: str, value: str, delta: Optional[str] = None):
    """Theme-safe KPI card.

    delta supports basic HTML (we generate sign-colored spans).
    """
    delta_html = f'<div class="kpi-delta">{delta}</div>' if delta else ""
    st.markdown(
        f'''
        <div class="kpi-card">
            <div class="kpi-title">{label}</div>
            <div class="kpi-value">{value}</div>
            {delta_html}
        </div>
        ''',
        unsafe_allow_html=True,
    )

def biggest_increase_card(label: str, name: str, current_sales: float, previous_sales: float):
    delta = float(current_sales) - float(previous_sales)
    pct = pct_change(float(current_sales), float(previous_sales))
    color = "#2e7d32" if delta > 0 else ("#c62828" if delta < 0 else "var(--text-color)")
    arrow = "▲" if delta > 0 else ("▼" if delta < 0 else "•")
    pct_html = "" if pd.isna(pct) else f'<div class="kpi-big-pct" style="color:{color}">({pct_fmt(pct)})</div>'
    st.markdown(
        f'''
        <div class="kpi-card">
            <div class="kpi-title">{label}</div>
            <div class="kpi-big-name">{html.escape(str(name))}</div>
            <div class="kpi-big-main" style="color:{color}">{arrow} {money(delta)}</div>
            <div class="kpi-big-total">Total: {money(float(current_sales))}</div>
            {pct_html}
        </div>
        ''',
        unsafe_allow_html=True,
    )

def leader_sales_card(label: str, name: str, current_sales: float, previous_sales: float):
    delta = float(current_sales) - float(previous_sales)
    pct = pct_change(float(current_sales), float(previous_sales))
    color = "#2e7d32" if delta > 0 else ("#c62828" if delta < 0 else "var(--text-color)")
    arrow = "▲" if delta > 0 else ("▼" if delta < 0 else "•")
    pct_html = "" if pd.isna(pct) else f'<span class="delta-pct" style="color:{color}">({pct_fmt(pct)})</span>'
    st.markdown(
        f"""
        <div class="kpi-card">
            <div class="kpi-title">{label}</div>
            <div class="kpi-big-name">{html.escape(str(name))}</div>
            <div class="kpi-value">{money(float(current_sales))}</div>
            <div class="kpi-delta" style="color:{color}"><span class="delta-abs">{arrow} {money(delta)}</span>{pct_html}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )



def selection_total_card(label: str, cur_kpi: Dict[str, float], cmp_kpi: Dict[str, float]):
    sales = float(cur_kpi.get("Sales", 0.0))
    prev_sales = float(cmp_kpi.get("Sales", 0.0))
    sales_delta = sales - prev_sales
    sales_pct = pct_change(sales, prev_sales)
    sales_color = "#2e7d32" if sales_delta > 0 else ("#c62828" if sales_delta < 0 else "var(--text-color)")
    sales_arrow = "▲" if sales_delta > 0 else ("▼" if sales_delta < 0 else "•")

    units = float(cur_kpi.get("Units", 0.0))
    prev_units = float(cmp_kpi.get("Units", 0.0))
    units_delta = units - prev_units
    units_pct = pct_change(units, prev_units)
    units_color = "#2e7d32" if units_delta > 0 else ("#c62828" if units_delta < 0 else "var(--text-color)")
    units_arrow = "▲" if units_delta > 0 else ("▼" if units_delta < 0 else "•")

    asp = float(cur_kpi.get("ASP", 0.0))
    prev_asp = float(cmp_kpi.get("ASP", 0.0))
    asp_delta = asp - prev_asp
    asp_color = "#2e7d32" if asp_delta > 0 else ("#c62828" if asp_delta < 0 else "var(--text-color)")
    asp_text = f"+{money(abs(asp_delta))}" if asp_delta > 0 else (f"-{money(abs(asp_delta))}" if asp_delta < 0 else money(0))

    active_skus = int(cur_kpi.get('Active SKUs', 0))
    prev_active_skus = int(cmp_kpi.get('Active SKUs', 0))
    active_retailers = int(cur_kpi.get('Active Retailers', 0))
    prev_active_retailers = int(cmp_kpi.get('Active Retailers', 0))
    active_vendors = int(cur_kpi.get('Active Vendors', 0))
    prev_active_vendors = int(cmp_kpi.get('Active Vendors', 0))
    avg_units = (units / active_skus) if active_skus else 0.0
    prev_avg_units = (prev_units / prev_active_skus) if prev_active_skus else 0.0
    avg_sales = (sales / active_skus) if active_skus else 0.0
    prev_avg_sales = (prev_sales / prev_active_skus) if prev_active_skus else 0.0

    sales_pct_html = f" ({pct_fmt(sales_pct)})" if not pd.isna(sales_pct) else ""
    units_pct_html = f" ({pct_fmt(units_pct)})" if not pd.isna(units_pct) else ""

    def delta_color(v):
        return "#2e7d32" if v > 0 else ("#c62828" if v < 0 else "var(--text-color)")

    def inline_delta(v, fmt="int", decimals=0):
        if fmt == "money":
            txt = f"+{money(abs(v))}" if v > 0 else (f"-{money(abs(v))}" if v < 0 else money(0))
        else:
            txt = f"{v:+,.{decimals}f}" if decimals else f"{int(v):+,}"
        return f"<span style='color:{delta_color(v)};font-weight:700;margin-left:4px;'>{txt}</span>"

    st.markdown(
        f"""
        <div class="kpi-card">
            <div class="kpi-title" style="font-size:15px;">{label}</div>
            <div class="kpi-sub" style="font-size:13px;opacity:0.75;margin-bottom:2px;">Total Sales</div>
            <div class="kpi-value" style="font-size:28px;">{money(sales)}</div>
            <div class="kpi-delta" style="color:{sales_color};margin-bottom:8px;font-size:14px;">{sales_arrow} {money(sales_delta)}{sales_pct_html}</div>
            <div class="kpi-sub" style="font-size:13px;opacity:0.75;margin-bottom:2px;">Total Units</div>
            <div class="kpi-sub" style="font-size:18px;font-weight:700;color:var(--text-color);">{units:,.0f}</div>
            <div class="kpi-delta" style="color:{units_color};margin-bottom:8px;font-size:14px;">{units_arrow} {units_delta:,.0f}{units_pct_html} &nbsp; • &nbsp; ASP {money(asp)} <span style='color:{asp_color};font-weight:700;'>({asp_text})</span></div>
            <div class="kpi-sub" style="margin-top:6px;font-size:13px;">Active SKUs: {active_skus:,}{inline_delta(active_skus - prev_active_skus)} &nbsp; • &nbsp; Retailers: {active_retailers:,}{inline_delta(active_retailers - prev_active_retailers)} &nbsp; • &nbsp; Vendors: {active_vendors:,}{inline_delta(active_vendors - prev_active_vendors)}</div>
            <div class="kpi-sub" style="margin-top:6px;font-size:13px;">Avg Units / SKU {avg_units:,.1f}{inline_delta(avg_units - prev_avg_units, decimals=1)} &nbsp; • &nbsp; Avg Sales / SKU {money(avg_sales)}{inline_delta(avg_sales - prev_avg_sales, fmt='money')}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

def top_two_card(label: str, entries: List[dict]):
    rows = []
    for idx, item in enumerate(entries[:2], start=1):
        name = html.escape(str(item.get("name", "")))
        sales = float(item.get("sales", 0.0))
        other_sales = float(item.get("other_sales", 0.0))
        share = float(item.get("share", np.nan))
        units = float(item.get("units", 0.0))
        other_units = float(item.get("other_units", 0.0))
        unit_share = float(item.get("unit_share", np.nan))
        sales_delta = sales - other_sales
        sales_pct = pct_change(sales, other_sales)
        units_delta = units - other_units
        units_pct = pct_change(units, other_units)
        color_sales = "#2e7d32" if sales_delta > 0 else ("#c62828" if sales_delta < 0 else "var(--text-color)")
        color_units = "#2e7d32" if units_delta > 0 else ("#c62828" if units_delta < 0 else "var(--text-color)")
        arrow_sales = "▲" if sales_delta > 0 else ("▼" if sales_delta < 0 else "•")
        arrow_units = "▲" if units_delta > 0 else ("▼" if units_delta < 0 else "•")
        sales_pct_html = f" ({pct_fmt(sales_pct)})" if not pd.isna(sales_pct) else ""
        units_pct_html = f" ({pct_fmt(units_pct)})" if not pd.isna(units_pct) else ""
        share_html = f"{share*100:,.1f}% share" if not pd.isna(share) else ""
        unit_share_html = f"{unit_share*100:,.1f}% share" if not pd.isna(unit_share) else ""
        divider = "border-top:1px solid rgba(128,128,128,0.25);margin-top:8px;padding-top:8px;" if idx == 2 else ""
        rows.append(
            f"<div class='top-two-item' style='{divider}'>"
            f"<div class='kpi-big-name' style='font-size:16px;'><span style='display:inline-block;min-width:18px;font-weight:800;'>{idx}.</span> {name}</div>"
            f"<div style='display:flex;gap:16px;align-items:flex-start;'>"
            f"<div style='flex:1 1 0;min-width:0;'>"
            f"<div class='kpi-sub' style='font-size:18px;font-weight:800;color:var(--text-color)'>{money(sales)}</div>"
            f"<div class='kpi-delta' style='color:{color_sales};font-size:14px;'>{arrow_sales} {money(sales_delta)}{sales_pct_html}</div>"
            f"<div class='kpi-sub' style='font-size:13px;'>{share_html}</div>"
            f"</div>"
            f"<div style='flex:1 1 0;min-width:0;'>"
            f"<div class='kpi-sub' style='font-size:18px;font-weight:800;color:var(--text-color)'>{units:,.0f}</div>"
            f"<div class='kpi-delta' style='color:{color_units};font-size:14px;'>{arrow_units} {units_delta:,.0f}{units_pct_html}</div>"
            f"<div class='kpi-sub' style='font-size:13px;'>{unit_share_html}</div>"
            f"</div>"
            f"</div>"
            f"</div>"
        )
    if not rows:
        rows = ["<div class='kpi-sub'>None</div>"]
    st.markdown(
        f"""
        <div class="kpi-card">
            <div class="kpi-title" style="font-size:15px;">{label}</div>
            {''.join(rows)}
        </div>
        """,
        unsafe_allow_html=True,
    )

def count_sales_card(label: str, count_value: int, sales_value: float, color: str = "var(--text-color)", signed_sales: bool = False, pct: float = np.nan):
    sales_txt = money(abs(float(sales_value)))
    if signed_sales and sales_value > 0:
        sales_txt = "+" + sales_txt
    elif signed_sales and sales_value < 0:
        sales_txt = "-" + sales_txt
    pct_html = "" if pd.isna(pct) else f'<span style="margin-left:8px;">({pct_fmt(pct)})</span>'
    st.markdown(
        f"""
        <div class="kpi-card">
            <div class="kpi-title">{label}</div>
            <div class="kpi-value" style="color:{color}">{count_value:,}</div>
            <div class="kpi-sub" style="color:{color}">Sales: {sales_txt}{pct_html}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

def render_df(df: pd.DataFrame, height: int = 320):
    """Render dataframe with enhanced styling including alternating rows."""
    if df.empty:
        st.info("No data available")
        return
    st.dataframe(df, use_container_width=True, height=height, hide_index=True)


def render_data_management_center(vm: pd.DataFrame, store: pd.DataFrame):
    st.subheader("Data Management Center")
    st.caption(
        "Sales and State Totals share one sales_store.csv backup. After uploading data, download "
        "the backup and replace data/sales_store.csv in the repository to retain both after reboots. "
        "Uploads do not update GitHub automatically."
    )
    base_data_dir = DATA_DIR
    base_data_dir.mkdir(parents=True, exist_ok=True)

    backup_download = st.empty()

    c1, c2 = st.columns(2)
    with c1:
        restore = st.file_uploader("Restore Backup CSV", type=["csv"], key="restore_backup_csv")
        if restore is not None and st.button("Restore Backup CSV", key="restore_backup_csv_btn", use_container_width=True):
            try:
                restored = pd.read_csv(restore)
                sales_count, state_count = restore_store_backup(restored)
                st.success(f"Backup restored: {sales_count:,} sales row(s) and {state_count:,} state total row(s).")
                if "RecordType" not in restored.columns:
                    st.info("This is an older sales-only backup. Existing State Totals were kept.")
            except Exception as e:
                st.error(f"Restore failed: {e}")
    with c2:
        year_ingest = st.number_input("Year hint for new workbook(s)", min_value=2010, max_value=2100, value=date.today().year, step=1, key="dmc_year")
        st.caption("Re-uploading a corrected workbook will automatically replace only that week's data — no duplicates.")
        uploads = st.file_uploader("Upload weekly workbook(s)", type=["xlsx"], accept_multiple_files=True, key="dmc_uploads")
        if uploads and st.button("Ingest Uploaded Workbook(s)", key="dmc_ingest_btn", use_container_width=True):
            try:
                summary = ingest_weekly_workbooks(uploads, int(year_ingest), include_state_totals=True)
                st.success(
                    f"Ingested {summary['sales_rows']:,} sales row(s) and "
                    f"{summary['state_rows']:,} state total row(s) from {summary['files']} workbook(s)."
                )
            except Exception as e:
                st.error(f"Ingest failed: {e}")

    st.markdown("### Update Existing Weekly Units")
    st.caption("Use this for the new sales sheet type when the week is already loaded. Matching Retailer/SKU/week rows have Units corrected only when different; new rows are ignored and nothing is added together.")
    correction_year = st.number_input("Year hint for unit correction workbook(s)", min_value=2010, max_value=2100, value=date.today().year, step=1, key="dmc_unit_correction_year")
    correction_uploads = st.file_uploader("Upload unit correction workbook(s)", type=["xlsx"], accept_multiple_files=True, key="dmc_unit_correction_uploads")
    if correction_uploads and st.button("Update Existing Units Only", key="dmc_update_existing_units_btn", use_container_width=True):
        try:
            store_cur = load_store()
            all_raw = []
            for up in correction_uploads:
                raw = read_weekly_workbook(up, int(correction_year))
                if raw is not None and not raw.empty:
                    all_raw.append(raw)
            raw_merged = pd.concat(all_raw, ignore_index=True) if all_raw else pd.DataFrame()
            updated_store, summary = update_existing_store_units(store_cur, raw_merged)
            save_store(updated_store)
            st.success(
                f"Updated {summary['updated']:,} row(s). "
                f"Kept {summary['unchanged']:,} matched row(s) the same. "
                f"Ignored {summary['ignored']:,} uploaded row(s) that were not already in the sales store."
            )
            changes = summary.get("changes", pd.DataFrame())
            if isinstance(changes, pd.DataFrame) and not changes.empty:
                changes_display = changes.copy()
                changes_display["Week"] = (
                    pd.to_datetime(changes_display["StartDate"], errors="coerce").dt.date.astype(str)
                    + " / "
                    + pd.to_datetime(changes_display["EndDate"], errors="coerce").dt.date.astype(str)
                )
                for c in ["Old Units", "New Units", "Difference"]:
                    changes_display[c] = pd.to_numeric(changes_display[c], errors="coerce").map(lambda x: f"{x:,.0f}")
                changes_display = changes_display[["Week", "Retailer", "SKU", "Old Units", "New Units", "Difference"]]
                st.markdown("#### Updated Rows")
                st.dataframe(changes_display, use_container_width=True, hide_index=True)
                st.download_button(
                    "Download Updated Rows CSV",
                    data=changes.to_csv(index=False).encode("utf-8"),
                    file_name="updated_weekly_units.csv",
                    mime="text/csv",
                    use_container_width=True,
                    key="dmc_download_updated_units_csv",
                )
            elif summary["updated"] == 0:
                st.info("No unit differences were found in the matching rows.")
        except Exception as e:
            st.error(f"Unit correction failed: {e}")

    st.markdown("### State Totals Upload")
    st.caption("Upload the workbook's State Totals tab only. State rows are saved in sales_store.csv alongside sales, without changing sales records. Download a fresh backup after uploading.")
    state_year = st.number_input("Year hint for state totals workbook(s)", min_value=2010, max_value=2100, value=date.today().year, step=1, key="dmc_state_totals_year")
    state_uploads = st.file_uploader("Upload state totals workbook(s)", type=["xlsx"], accept_multiple_files=True, key="dmc_state_totals_uploads")
    if state_uploads and st.button("Ingest State Totals Only", key="dmc_state_totals_ingest_btn", use_container_width=True):
        try:
            state_cur = load_state_totals()
            all_state_rows = []
            for up in state_uploads:
                state_rows = read_state_totals_workbook(up, int(state_year))
                if state_rows is not None and not state_rows.empty:
                    all_state_rows.append(state_rows)
            state_merged = pd.concat(all_state_rows, ignore_index=True) if all_state_rows else pd.DataFrame(columns=STATE_TOTAL_COLUMNS)
            added_rows = len(state_merged)
            state_cur = replace_state_totals_for_uploaded_weeks(state_cur, state_merged)
            save_state_totals(state_cur)
            st.success(f"Ingested {added_rows:,} state total row(s) from {len(state_uploads)} workbook(s). Sales data was not changed.")
        except Exception as e:
            st.error(f"State totals ingest failed: {e}")

    st.markdown("---")
    st.markdown("### Add Missed Sale(s)")
    st.caption(
        "Use this when a sale from a specific retailer/week wasn't captured in the original weekly upload. "
        "Upload a spreadsheet with columns **Retailer**, **Vendor**, **SKU**, **Date**, **Quantity** — each row's "
        "Date is matched to the existing week that contains it, and the quantity is added on top of any existing "
        "units for that Retailer/SKU/week (it will not overwrite existing data)."
    )

    missed_up = st.file_uploader("Upload missed sales file (.xlsx or .csv)", type=["xlsx", "csv"], key="dmc_missed_sales_up")
    if missed_up is not None:
        try:
            parsed = read_missed_sales_file(missed_up)
        except Exception as e:
            st.error(f"Could not read file: {e}")
            parsed = None

        if parsed is not None and parsed.empty:
            st.warning("No valid rows found in the file.")
        elif parsed is not None:
            store_cur = load_store()
            weeks = store_cur[["StartDate", "EndDate"]].dropna().drop_duplicates().sort_values("StartDate").reset_index(drop=True)
            matches = match_weeks_for_dates(store_cur, parsed["Date"])
            parsed = pd.concat([parsed.reset_index(drop=True), matches.reset_index(drop=True)], axis=1)

            if isinstance(vm, pd.DataFrame) and "SKU" in vm.columns and "Vendor" in vm.columns:
                vlook = vm[["SKU", "Vendor"]].drop_duplicates(subset=["SKU"]).rename(columns={"Vendor": "VendorOnFile"})
                parsed = parsed.merge(vlook, on="SKU", how="left")
            else:
                parsed["VendorOnFile"] = np.nan

            unmatched_mask = parsed["StartDate"].isna()
            if unmatched_mask.any() and not weeks.empty:
                st.warning(f"{int(unmatched_mask.sum())} row(s) could not be auto-matched to an existing week. Pick a week manually below.")
                week_labels = ["-- Skip this row --"] + [f"{r.StartDate.date()} / {r.EndDate.date()}" for r in weeks.itertuples()]
                for idx in parsed[unmatched_mask].index:
                    d = parsed.loc[idx, "Date"]
                    d_label = d.date() if pd.notna(d) else "—"
                    pick = st.selectbox(
                        f"Row {idx + 1}: {parsed.loc[idx, 'Retailer']} / {parsed.loc[idx, 'SKU']} (date {d_label})",
                        options=week_labels,
                        index=0,
                        key=f"dmc_missed_week_pick_{idx}",
                    )
                    if pick != "-- Skip this row --":
                        sdt_str, edt_str = pick.split(" / ")
                        parsed.loc[idx, "StartDate"] = pd.Timestamp(sdt_str)
                        parsed.loc[idx, "EndDate"] = pd.Timestamp(edt_str)
            elif unmatched_mask.any():
                st.error("No existing sales weeks found in the store yet, so dates can't be auto-matched. Upload a regular weekly workbook first.")

            parsed = parsed[parsed["StartDate"].notna()].copy()
            if parsed.empty:
                st.info("No rows available to add.")
            else:
                preview = parsed.copy()
                preview["Week"] = preview["StartDate"].dt.date.astype(str) + " / " + preview["EndDate"].dt.date.astype(str)

                vendor_typed = preview["Vendor"].astype(str).str.strip()
                mismatch = (
                    preview["VendorOnFile"].notna()
                    & vendor_typed.ne("")
                    & (vendor_typed.str.lower() != preview["VendorOnFile"].astype(str).str.strip().str.lower())
                )
                if mismatch.any():
                    st.warning(f"{int(mismatch.sum())} row(s) have a Vendor that doesn't match the Vendor Map for that SKU. Double-check the SKU.")

                st.markdown("#### Preview")
                st.dataframe(
                    preview[["Retailer", "Vendor", "VendorOnFile", "SKU", "Date", "Week", "Quantity"]],
                    use_container_width=True, hide_index=True,
                )

                if st.button("Add Missed Sale(s) to Store", key="dmc_btn_add_missed_sales", use_container_width=True):
                    new_rows = pd.DataFrame({
                        "Retailer": parsed["Retailer"],
                        "SKU": parsed["SKU"],
                        "Units": pd.to_numeric(parsed["Quantity"], errors="coerce").fillna(0.0),
                        "UnitPrice": np.nan,
                        "StartDate": parsed["StartDate"],
                        "EndDate": parsed["EndDate"],
                        "SourceFile": f"Manual Correction::{getattr(missed_up, 'name', 'upload')}",
                    })
                    store_cur = append_missed_sales_rows(store_cur, new_rows)
                    save_store(store_cur)
                    st.success(f"Added {len(new_rows)} missed sale row(s) to the store.")
                    st.rerun()

    # Build the download after any uploads or corrections made in this rerun.
    backup_download.download_button(
        "Download Backup CSV",
        data=store_backup_bytes(),
        file_name="sales_store.csv",
        mime="text/csv",
        use_container_width=True,
    )
    df_all = enrich_sales(load_store(), load_vendor_map())
    if df_all.empty:
        st.info("No sales data loaded yet.")
        return

    cov = (
        df_all.groupby("Year", as_index=False)
        .agg(
            Weeks=("WeekEnd", lambda s: pd.to_datetime(s, errors="coerce").dt.normalize().nunique()),
            Rows=("SKU", "size"),
            Retailers=("Retailer", "nunique"),
            Vendors=("Vendor", "nunique"),
            SKUs=("SKU", "nunique"),
            Units=("Units", "sum"),
            Sales=("Sales", "sum"),
        )
        .sort_values("Year")
    )
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Years Loaded", f"{cov['Year'].nunique():,}")
    k2.metric("Total Weeks", f"{int(cov['Weeks'].sum()):,}")
    k3.metric("Total Rows", f"{int(cov['Rows'].sum()):,}")
    k4.metric("Total Sales", money(float(cov["Sales"].sum())))

    st.markdown("### Coverage by Year")
    cov_disp = cov.copy()
    cov_disp["Units"] = cov_disp["Units"].map(lambda x: f"{x:,.0f}")
    cov_disp["Sales"] = cov_disp["Sales"].map(money)
    st.dataframe(cov_disp, use_container_width=True, hide_index=True)

    year_options = cov["Year"].dropna().astype(int).tolist()
    if year_options:
        sel_year = st.selectbox("Show uploaded weeks for year", options=year_options, index=len(year_options)-1)
        yw = df_all[df_all["Year"] == int(sel_year)].copy()
        yw["WeekEnd"] = pd.to_datetime(yw["WeekEnd"], errors="coerce").dt.date.astype(str)
        weeks = (
            yw.groupby("WeekEnd", as_index=False)
              .agg(Rows=("SKU", "size"), Retailers=("Retailer", "nunique"), Vendors=("Vendor", "nunique"), SKUs=("SKU", "nunique"), Units=("Units", "sum"), Sales=("Sales", "sum"))
              .sort_values("WeekEnd")
        )
        weeks["Units"] = weeks["Units"].map(lambda x: f"{x:,.0f}")
        weeks["Sales"] = weeks["Sales"].map(money)
        st.markdown(f"### Uploaded Weeks in {sel_year}")
        st.dataframe(weeks, use_container_width=True, hide_index=True)

# -----------------------------
# Main app

# -----------------------------
def run_app():
    st.set_page_config(page_title=APP_TITLE, layout="wide")


    # Theme-aware global styles
    st.markdown(
        """
        <style>
        /* Streamlit theme variables: --text-color, --background-color, --secondary-background-color */
        .kpi-card{
            border:1px solid rgba(128,128,128,0.22);
            border-radius:14px;
            padding:14px 14px;
            background: var(--secondary-background-color);
        }
        .kpi-title{
            font-size:12px;
            font-weight:600;
            letter-spacing:0.02em;
            color: var(--text-color);
            opacity: 0.70;
        }
        .kpi-value{
            font-size:28px;
            font-weight:800;
            line-height:1.15;
            color: var(--text-color);
        }
        .kpi-delta{
            font-size:13px;
            margin-top:6px;
            color: var(--text-color);
            opacity: 0.80;
        }
        .kpi-delta .delta-abs{ font-weight:800; }
        .kpi-delta .delta-pct{ font-weight:700; opacity:0.88; margin-left:6px; }
        .kpi-delta .delta-note{ opacity:0.75; margin-left:6px; }
        .kpi-big-main{
            font-size:30px;
            font-weight:800;
            line-height:1.05;
            margin-top:4px;
        }
        .kpi-big-name{
            font-size:22px;
            font-weight:700;
            line-height:1.15;
            margin-top:6px;
            color: var(--text-color);
        }
        .kpi-big-total{
            font-size:13px;
            opacity:0.78;
            margin-top:6px;
            color: var(--text-color);
        }
        .kpi-big-pct{
            font-size:13px;
            font-weight:700;
            margin-top:4px;
        }
        .intel-card{
            border:1px solid rgba(128,128,128,0.22);
            border-radius:16px;
            padding:14px 16px;
            background: var(--secondary-background-color);
            margin-bottom:14px;
        }
        .intel-header{
            font-size:12px;
            font-weight:800;
            letter-spacing:0.06em;
            color: var(--text-color);
            opacity:0.70;
        }
        .intel-body{
            margin-top:8px;
            color: var(--text-color);
            font-size:15px;
            line-height:1.45;
        }
        .intel-body ul{
            margin: 0;
            padding-left: 18px;
        }
        .intel-body li{
            margin: 6px 0;
        }
        /* Compact HTML tables used below Weekly Detail / Movers */
        .report-table{
            width:100% !important;
            table-layout:auto;
            border-collapse: collapse;
            font-size:14px !important;
            line-height:1.3;
        }
        .report-table th, .report-table td{
            padding:6px 8px;
            border-bottom:1px solid rgba(128,128,128,0.18);
            text-align:left;
            white-space:nowrap;
        }
        .report-table th{
            font-size:13px !important;
            font-weight:700;
            color:var(--text-color);
            opacity:0.82;
        }
        .report-table td{
            color:var(--text-color);
        }
        /* Keep dataframe text aligned with the rest of the app */
        div[data-testid="stDataFrame"] * {
            font-size:14px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.title(APP_TITLE)

    vm = load_vendor_map()
    store = load_store()

    with st.sidebar:
        st.header("Data")
        up = st.file_uploader("Upload weekly sales workbook (.xlsx)", type=["xlsx"])
        year = st.number_input("Year hint (for filename parsing)", min_value=2010, max_value=2100, value=date.today().year, step=1)
        if st.button("Ingest upload", disabled=(up is None)):
            if up is not None:
                raw = read_weekly_workbook(up, int(year))
                # enrich now so we can persist UnitPrice (legacy) but also show computed
                new = enrich_sales(raw, vm)
                # Persist in legacy shape
                merged = replace_store_rows_for_uploaded_weeks(store, raw)
                save_store(merged)
                st.success(f"Ingested {len(raw):,} rows from {getattr(up,'name','upload.xlsx')}.")
                store = load_store()

        st.divider()
        st.header("Filters")

        scope = st.selectbox("Scope", ["All", "Retailer", "Vendor", "SKU"], index=0)
        # We build an enriched df first (so Vendor exists)
        df_all = enrich_sales(store, vm)
        # Scope pickers
        scope_pick = None
        if scope == "Retailer":
            scope_pick = st.multiselect("Retailer(s)", options=sorted(df_all["Retailer"].dropna().unique()), default=[])
        elif scope == "Vendor":
            scope_pick = st.multiselect("Vendor(s)", options=sorted(df_all["Vendor"].dropna().unique()), default=[])
        elif scope == "SKU":
            scope_pick = st.multiselect("SKU(s)", options=sorted(df_all["SKU"].dropna().unique()), default=[])

        analysis_view = st.radio("Analysis View", ["Standard Intelligence", "Month / Year Compare", "Multi Month / Year Compare", "Data Management Center"], index=0)
        multi_granularity = "Month"
        current_labels_sel: List[str] = []
        compare_labels_sel: List[str] = []
        if analysis_view == "Data Management Center":
            timeframe = "YTD"
            compare_mode = "None"
        elif analysis_view == "Standard Intelligence":
            timeframe_options = ["Week (latest)", "Last 4 weeks", "Last 8 weeks", "Last 13 weeks", "Last 26 weeks", "Last 52 weeks", "YTD"]
            timeframe_index = 2
            timeframe = st.selectbox("Timeframe", timeframe_options, index=timeframe_index)
            compare_mode = st.selectbox("Compare", ["None", "Prior period (same length)", "YoY (same dates)"], index=1)
        elif analysis_view == "Month / Year Compare":
            multi_granularity = st.selectbox("Compare By", ["Month", "Year"], index=0, key="my_compare_by")
            if multi_granularity == "Month":
                timeframe = "Custom Months"
                period_options = available_month_labels(df_all)
            else:
                timeframe = "Custom Years"
                period_options = available_year_labels(df_all)
            default_current = period_options[-1] if period_options else None
            default_compare = period_options[-2] if len(period_options) > 1 else default_current
            current_one = st.selectbox(f"Current {multi_granularity}", options=period_options, index=(len(period_options)-1 if period_options else 0))
            compare_one = st.selectbox(f"Compare {multi_granularity}", options=period_options, index=(len(period_options)-2 if len(period_options)>1 else 0))
            current_labels_sel = [current_one] if current_one else []
            compare_labels_sel = [compare_one] if compare_one else []
            compare_mode = "Custom selection" if compare_labels_sel else "None"
        else:
            multi_granularity = st.selectbox("Compare By", ["Month", "Year"], index=0, key="multi_compare_by")
            if multi_granularity == "Month":
                timeframe = "Custom Months"
                period_options = available_month_labels(df_all)
                default_current = period_options[-1:] if period_options else []
                default_compare = period_options[-2:-1] if len(period_options) > 1 else default_current
            else:
                timeframe = "Custom Years"
                period_options = available_year_labels(df_all)
                default_current = period_options[-1:] if period_options else []
                default_compare = period_options[-2:-1] if len(period_options) > 1 else default_current
            current_labels_sel = st.multiselect(f"Current {multi_granularity}s", options=period_options, default=default_current)
            compare_labels_sel = st.multiselect(f"Compare {multi_granularity}s", options=period_options, default=default_compare)
            compare_mode = "Custom selection" if compare_labels_sel else "None"

        min_sales = st.number_input("Min Sales ($) for lists", min_value=0.0, value=0.0, step=100.0)
        min_units = st.number_input("Min Units for lists", min_value=0.0, value=0.0, step=10.0)

        driver_level = st.selectbox("Driver Level", ["SKU", "Vendor", "Retailer"], index=0)
        show_full_history_lifecycle = st.toggle("Lifecycle uses full history", value=True)

    # Apply scope filter
    df_scope = df_all.copy()
    if scope == "Retailer" and scope_pick:
        df_scope = df_scope[df_scope["Retailer"].isin(scope_pick)]
    elif scope == "Vendor" and scope_pick:
        df_scope = df_scope[df_scope["Vendor"].isin(scope_pick)]
    elif scope == "SKU" and scope_pick:
        df_scope = df_scope[df_scope["SKU"].isin(scope_pick)]

    if analysis_view == "Data Management Center":
        render_data_management_center(vm, store)
        return

    # Choose current / comparison periods
    custom_labels = None
    if analysis_view in ("Month / Year Compare", "Multi Month / Year Compare"):
        dfA = filter_by_period_labels(df_scope, current_labels_sel, multi_granularity)
        dfB = filter_by_period_labels(df_scope, compare_labels_sel, multi_granularity) if compare_labels_sel else df_scope.iloc[0:0].copy()
        pA = period_from_df(dfA)
        pB = period_from_df(dfB) if not dfB.empty else None
        if pA is None:
            st.info("Choose one or more months/years to begin.")
            return
        a_lbl = compact_selection_label(current_labels_sel, multi_granularity)
        b_lbl = compact_selection_label(compare_labels_sel, multi_granularity) if pB is not None else None
        custom_labels = (a_lbl, b_lbl)
    else:
        pA = pick_period(df_scope, timeframe)
        if pA is None:
            st.info("Upload or ingest data to begin.")
            return
        dfA = filter_by_period(df_scope, pA)
        if compare_mode == "None":
            pB = None
            dfB = dfA.iloc[0:0].copy()
        elif compare_mode.startswith("Prior"):
            pB = period_prev_same_length(pA)
            dfB = filter_by_period(df_scope, pB)
        else:
            pB = period_yoy(pA)
            dfB = filter_by_period(df_scope, pB)
        a_lbl, b_lbl = ab_labels(timeframe, compare_mode, pA, pB)

    # Show period definitions in the sidebar for clarity
    st.sidebar.markdown("### Period Definition")
    st.sidebar.markdown(f"**Current:** {a_lbl}<br><span style='opacity:0.8'>{format_period_range(pA)}</span>", unsafe_allow_html=True)
    if compare_mode != "None" and pB is not None:
        st.sidebar.markdown(f"**Compare:** {b_lbl}<br><span style='opacity:0.8'>{format_period_range(pB)}</span>", unsafe_allow_html=True)
    else:
        st.sidebar.markdown("<span style='opacity:0.75'>Compare: None</span>", unsafe_allow_html=True)
    st.sidebar.divider()
# KPI compute
    kA = calc_kpis(dfA)
    kB = calc_kpis(dfB) if pB is not None else {k:0.0 for k in kA.keys()}

    # Newness metrics must use history; use df_all unless scope filtered is desired
    df_hist_for_new = df_all.copy()
    if scope == "Retailer" and scope_pick:
        df_hist_for_new = df_hist_for_new[df_hist_for_new["Retailer"].isin(scope_pick)]
    elif scope == "Vendor" and scope_pick:
        df_hist_for_new = df_hist_for_new[df_hist_for_new["Vendor"].isin(scope_pick)]
    elif scope == "SKU" and scope_pick:
        df_hist_for_new = df_hist_for_new[df_hist_for_new["SKU"].isin(scope_pick)]

    first_ever = first_sale_ever(df_hist_for_new, pA)
    placements = new_placement(df_hist_for_new, pA)

    # Layout
    cur_range = format_period_range(pA)
    cmp_range = format_period_range(pB) if pB is not None else ""
    cmp_name = b_lbl or ""

    st.markdown(
        f"""
        <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin: 4px 0 10px 0;">
            <span style="padding:6px 10px; border-radius:999px; border:1px solid rgba(128,128,128,0.22); background: var(--secondary-background-color); color: var(--text-color); font-weight:700; font-size:12px;">
                Scope: {scope}
            </span>
            <span style="padding:6px 10px; border-radius:999px; border:1px solid rgba(128,128,128,0.22); background: var(--secondary-background-color); color: var(--text-color); font-weight:700; font-size:12px;">
                Current: {a_lbl} • {cur_range}
            </span>
            {(
                f'<span style="padding:6px 10px; border-radius:999px; border:1px solid rgba(128,128,128,0.22); background: var(--secondary-background-color); color: var(--text-color); font-weight:700; font-size:12px;">Compare: {cmp_name} • {cmp_range}</span>'
                if compare_mode != "None" and pB is not None else
                '<span style="padding:6px 10px; border-radius:999px; border:1px solid rgba(128,128,128,0.22); background: var(--secondary-background-color); color: var(--text-color); font-weight:700; font-size:12px; opacity:0.75;">Compare: None</span>'
            )}
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.write("")

    # KPI add-ons: Top entities (current) + biggest increases
    if compare_mode != "None":
        def _top_by_current(level: str):
            a = dfA.groupby(level, as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum"))
            b = dfB.groupby(level, as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum"))
            m = a.merge(b, on=level, how="outer", suffixes=("_A","_B")).fillna(0.0)
            if m.empty:
                return None
            m = m.sort_values("Sales_A", ascending=False)
            row = m.iloc[0]
            return str(row[level]), float(row["Sales_A"]), float(row["Sales_B"])

        def _top_by_increase(level: str):
            a = dfA.groupby(level, as_index=False).agg(Sales=("Sales","sum"))
            b = dfB.groupby(level, as_index=False).agg(Sales=("Sales","sum"))
            m = a.merge(b, on=level, how="outer", suffixes=("_A","_B")).fillna(0.0)
            if m.empty:
                return None
            m["Δ"] = m["Sales_A"] - m["Sales_B"]
            m = m.sort_values("Δ", ascending=False)
            row = m.iloc[0]
            return str(row[level]), float(row["Sales_A"]), float(row["Sales_B"])

        def _top_two_in_selection(df_in: pd.DataFrame, level: str):
            if df_in.empty:
                return []
            g = df_in.groupby(level, as_index=False).agg(Sales=("Sales","sum")).sort_values("Sales", ascending=False)
            return [(str(r[level]), float(r["Sales"])) for _, r in g.head(2).iterrows()]

        def _top_decrease(level: str):
            a = dfA.groupby(level, as_index=False).agg(Sales=("Sales","sum"))
            b = dfB.groupby(level, as_index=False).agg(Sales=("Sales","sum"))
            m = a.merge(b, on=level, how="outer", suffixes=("_A","_B")).fillna(0.0)
            if m.empty:
                return None
            m["Δ"] = m["Sales_A"] - m["Sales_B"]
            m = m.sort_values("Δ", ascending=True)
            row = m.iloc[0]
            return str(row[level]), float(row["Sales_A"]), float(row["Sales_B"])

        # helpers for KPI deltas / leader cards
        def _delta_html(cur: float, prev: float, is_money: bool, note: str = "") -> str:
            if compare_mode == "None":
                return ""
            d = cur - prev
            pc = pct_change(cur, prev)
            green = "#2e7d32"
            red = "#c62828"
            color = green if d > 0 else (red if d < 0 else "var(--text-color)")
            arrow = '▲ ' if d>0 else ('▼ ' if d<0 else '')
            if is_money:
                abs_s = money(d)
                if d > 0:
                    abs_s = "▲ " + abs_s
            else:
                abs_s = f"{d:,.0f}" if abs(d) >= 1 else f"{d:,.2f}"
                if d > 0:
                    abs_s = "▲ " + abs_s
            pct_s = pct_fmt(pc)
            note_html = f"<span class='delta-note'>{note}</span>" if note else ""
            return (
                f"<span class='delta-abs' style='color:{color}'>{arrow}{abs_s}</span>"
                f"<span class='delta-pct' style='color:{color}'>({pct_s})</span>"
                f"{note_html}"
            )

        def kdelta(key: str) -> str:
            if compare_mode == "None":
                return ""
            cur = float(kA.get(key, 0.0))
            prev = float(kB.get(key, 0.0))
            if key in ("Sales", "ASP"):
                return _delta_html(cur, prev, is_money=True)
            if key in ("Units", "Active SKUs"):
                return _delta_html(cur, prev, is_money=False)
            d = cur - prev
            green = "#2e7d32"
            red = "#c62828"
            color = green if d > 0 else (red if d < 0 else "var(--text-color)")
            arrow = '▲ ' if d > 0 else ('▼ ' if d < 0 else '')
            return f"<span class='delta-abs' style='color:{color}'>{arrow}{pct_fmt(pct_change(cur, prev))}</span>"

# 0) Intelligence summary
    sales_delta = kA["Sales"] - kB.get("Sales", 0.0)
    units_delta = kA["Units"] - kB.get("Units", 0.0)
    aspA = kA["ASP"]
    aspB = kB.get("ASP", 0.0)
    asp_delta = aspA - aspB

    # Driver headline (top contributor by Sales_Δ)
    drv = drivers(dfA, dfB, driver_level)
    top_pos = drv[drv["Sales_Δ"] > 0].head(1)
    top_neg = drv[drv["Sales_Δ"] < 0].tail(1)  # bottom
    headline_bits = []
    if compare_mode != "None":
        headline_bits.append(f"Sales {('up' if sales_delta >= 0 else 'down')} **{money(abs(sales_delta))}** vs comparison.")
        headline_bits.append(f"Units: **{kA['Units']:,.0f}** ({'up' if units_delta >= 0 else 'down'} **{abs(units_delta):,.0f}** vs comparison).")
        if not np.isnan(asp_delta):
            headline_bits.append(f"ASP: **{money(kA['ASP'])}** ({'up' if asp_delta >= 0 else 'down'} **{money(abs(asp_delta))}** vs comparison).")
        if not top_pos.empty:
            headline_bits.append(f"Top driver: **{top_pos.iloc[0][driver_level]}** ({money(float(top_pos.iloc[0]['Sales_Δ']))}).")
        if not top_neg.empty:
            headline_bits.append(f"Top drag: **{top_neg.iloc[0][driver_level]}** ({money(float(top_neg.iloc[0]['Sales_Δ']))}).")
    else:
        headline_bits.append("Choose a comparison mode to see drivers and deltas.")

        # Render as a theme-aware card with readable text in light/dark mode
    _items = [b for b in headline_bits if str(b).strip()]
    def _md_bold_to_html(s: str) -> str:
        import re as _re, html as _html
        parts = []
        last = 0
        for mm in _re.finditer(r"\*\*(.+?)\*\*", s):
            parts.append(_html.escape(s[last:mm.start()]))
            parts.append(f"<strong>{_html.escape(mm.group(1))}</strong>")
            last = mm.end()
        parts.append(_html.escape(s[last:]))
        return "".join(parts)

    if not _items:
        _items = ["Choose a comparison mode to see drivers and deltas."]

    _lis = "".join([f"<li>{_md_bold_to_html(x)}</li>" for x in _items])

    st.markdown(
        f"""
        <div class="intel-card">
            <div class="intel-header">INTELLIGENCE SUMMARY</div>
            <div class="intel-body">
                <ul>
                    {_lis}
                </ul>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


    # 1) KPI rows
    def _new_lost_stats(df_cur: pd.DataFrame, df_cmp: pd.DataFrame):
        cur_s = df_cur.groupby("SKU", as_index=False).agg(Sales_A=("Sales","sum"))
        cmp_s = df_cmp.groupby("SKU", as_index=False).agg(Sales_B=("Sales","sum"))
        m = cur_s.merge(cmp_s, on="SKU", how="outer").fillna(0.0)
        new_df = m[(m["Sales_A"] > 0) & (m["Sales_B"] <= 0)].copy()
        lost_df = m[(m["Sales_B"] > 0) & (m["Sales_A"] <= 0)].copy()
        return new_df, lost_df
    
    def _top_entity_in_selection(df_sel: pd.DataFrame, level: str):
        if df_sel.empty:
            return None
        g = df_sel.groupby(level, as_index=False).agg(Sales=("Sales","sum"))
        if g.empty:
            return None
        g = g.sort_values(["Sales", level], ascending=[False, True])
        r = g.iloc[0]
        return str(r[level]), float(r["Sales"])

    def _top_two_with_compare(df_sel: pd.DataFrame, df_other: pd.DataFrame, level: str):
        if df_sel.empty:
            return []
        cur = df_sel.groupby(level, as_index=False).agg(Sales=("Sales", "sum"), Units=("Units", "sum"))
        oth = df_other.groupby(level, as_index=False).agg(Other_Sales=("Sales", "sum"), Other_Units=("Units", "sum")) if not df_other.empty else pd.DataFrame(columns=[level, "Other_Sales", "Other_Units"])
        m = cur.merge(oth, on=level, how="left").fillna(0.0)
        if m.empty:
            return []
        total_sales = float(m["Sales"].sum())
        total_units = float(m["Units"].sum())
        m = m.sort_values(["Sales", level], ascending=[False, True]).head(2)
        out = []
        for _, r in m.iterrows():
            sales = float(r["Sales"])
            units = float(r["Units"])
            out.append({
                "name": str(r[level]),
                "sales": sales,
                "other_sales": float(r["Other_Sales"]),
                "share": (sales / total_sales) if total_sales else np.nan,
                "units": units,
                "other_units": float(r["Other_Units"]),
                "unit_share": (units / total_units) if total_units else np.nan,
            })
        return out
    
    def _top_decrease(level: str):
        a = dfA.groupby(level, as_index=False).agg(Sales_A=("Sales","sum"))
        b = dfB.groupby(level, as_index=False).agg(Sales_B=("Sales","sum"))
        m = a.merge(b, on=level, how="outer").fillna(0.0)
        m["Δ"] = m["Sales_A"] - m["Sales_B"]
        if m.empty:
            return None
        m = m.sort_values("Δ", ascending=True)
        r = m.iloc[0]
        return str(r[level]), float(r["Sales_A"]), float(r["Sales_B"])
    
    if analysis_view == "Month / Year Compare":
        c1, c2, c3 = st.columns(3)
        with c1: kpi_card("Total Sales", money(kA["Sales"]), kdelta("Sales"))
        with c2: kpi_card("Total Units", f"{kA['Units']:,.0f}", kdelta("Units"))
        with c3: kpi_card("Avg Selling Price", money(kA["ASP"]), kdelta("ASP"))

        cur_sku = dfA.groupby("SKU", as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum"))
        cmp_sku = dfB.groupby("SKU", as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum"))
        cur_only = cur_sku.merge(cmp_sku[["SKU","Sales"]].rename(columns={"Sales":"Compare_Sales"}), on="SKU", how="left").fillna(0.0)
        cur_only = cur_only[(cur_only["Sales"] > 0) & (cur_only["Compare_Sales"] <= 0)].copy()
        cmp_only = cmp_sku.merge(cur_sku[["SKU","Sales"]].rename(columns={"Sales":"Current_Sales"}), on="SKU", how="left").fillna(0.0)
        cmp_only = cmp_only[(cmp_only["Sales"] > 0) & (cmp_only["Current_Sales"] <= 0)].copy()
        new_count = int(len(cur_only)); new_sales = float(cur_only["Sales"].sum())
        lost_count = int(len(cmp_only)); lost_sales = float(cmp_only["Sales"].sum())
        net_count = new_count - lost_count; net_sales = new_sales - lost_sales
        net_pct = (net_sales / lost_sales) if lost_sales != 0 else (np.nan if net_sales == 0 else np.inf)

        n1, n2, n3 = st.columns(3)
        with n1: count_sales_card("New SKUs", new_count, new_sales, color="#2e7d32", signed_sales=True)
        with n2: count_sales_card("Lost SKUs", lost_count, -lost_sales, color="#c62828", signed_sales=True)
        with n3: count_sales_card("Net New vs Lost", net_count, net_sales, color=("#2e7d32" if net_sales > 0 else ("#c62828" if net_sales < 0 else "var(--text-color)")), signed_sales=True, pct=net_pct)

        st.write("")
        g1, g2, g3, g4 = st.columns(4)
        with g1:
            selection_total_card(f"{a_lbl} Total", kA, kB)
            st.write("")
            selection_total_card(f"{b_lbl} Total", kB, kA)
        with g2:
            top_two_card(f"Top 2 Retailers ({a_lbl})", _top_two_with_compare(dfA, dfB, "Retailer"))
            st.write("")
            top_two_card(f"Top 2 Retailers ({b_lbl})", _top_two_with_compare(dfB, dfA, "Retailer"))
        with g3:
            top_two_card(f"Top 2 Vendors ({a_lbl})", _top_two_with_compare(dfA, dfB, "Vendor"))
            st.write("")
            top_two_card(f"Top 2 Vendors ({b_lbl})", _top_two_with_compare(dfB, dfA, "Vendor"))
        with g4:
            top_two_card(f"Top 2 SKUs ({a_lbl})", _top_two_with_compare(dfA, dfB, "SKU"))
            st.write("")
            top_two_card(f"Top 2 SKUs ({b_lbl})", _top_two_with_compare(dfB, dfA, "SKU"))

        st.write("")
        i1, i2, i3 = st.columns(3)
        iR = _top_by_increase("Retailer")
        iV = _top_by_increase("Vendor")
        iS = _top_by_increase("SKU")
        with i1:
            if iR: biggest_increase_card("Retailer w/ Biggest Increase", iR[0], iR[1], iR[2])
        with i2:
            if iV: biggest_increase_card("Vendor w/ Biggest Increase", iV[0], iV[1], iV[2])
        with i3:
            if iS: biggest_increase_card("SKU w/ Biggest Increase", iS[0], iS[1], iS[2])

        d1, d2, d3 = st.columns(3)
        decR = _top_decrease("Retailer")
        decV = _top_decrease("Vendor")
        decS = _top_decrease("SKU")
        with d1:
            if decR: biggest_increase_card("Retailer w/ Biggest Decrease", decR[0], decR[1], decR[2])
        with d2:
            if decV: biggest_increase_card("Vendor w/ Biggest Decrease", decV[0], decV[1], decV[2])
        with d3:
            if decS: biggest_increase_card("SKU w/ Biggest Decrease", decS[0], decS[1], decS[2])

    elif analysis_view == "Multi Month / Year Compare":
        c1, c2, c3 = st.columns(3)
        with c1: kpi_card("Total Sales", money(kA["Sales"]), kdelta("Sales"))
        with c2: kpi_card("Total Units", f"{kA['Units']:,.0f}", kdelta("Units"))
        with c3: kpi_card("Avg Selling Price", money(kA["ASP"]), kdelta("ASP"))

        cur_sku = dfA.groupby("SKU", as_index=False).agg(Sales=("Sales","sum"))
        cmp_sku = dfB.groupby("SKU", as_index=False).agg(Sales=("Sales","sum"))
        new_df = cur_sku.merge(cmp_sku.rename(columns={"Sales":"Compare_Sales"}), on="SKU", how="left").fillna(0.0)
        new_df = new_df[(new_df["Sales"] > 0) & (new_df["Compare_Sales"] <= 0)].copy()
        lost_df = cmp_sku.merge(cur_sku.rename(columns={"Sales":"Current_Sales"}), on="SKU", how="left").fillna(0.0)
        lost_df = lost_df[(lost_df["Sales"] > 0) & (lost_df["Current_Sales"] <= 0)].copy()
        new_sales = float(new_df["Sales"].sum())
        lost_sales = float(lost_df["Sales"].sum())
        net_count = int(len(new_df)) - int(len(lost_df))
        net_sales = new_sales - lost_sales
        net_pct = (net_sales / lost_sales) if lost_sales != 0 else (np.nan if net_sales == 0 else np.inf)

        n1, n2, n3 = st.columns(3)
        with n1: count_sales_card("New SKUs", int(len(new_df)), new_sales, color="#2e7d32", signed_sales=True)
        with n2: count_sales_card("Lost SKUs", int(len(lost_df)), -lost_sales, color="#c62828", signed_sales=True)
        with n3: count_sales_card("Net New vs Lost", net_count, net_sales, color=("#2e7d32" if net_sales > 0 else ("#c62828" if net_sales < 0 else "var(--text-color)")), signed_sales=True, pct=net_pct)

        st.write("")
        s1, s2, s3, s4, s5, s6 = st.columns(6)
        trA = _top_entity_in_selection(dfA, "Retailer")
        trB = _top_entity_in_selection(dfB, "Retailer")
        tvA = _top_entity_in_selection(dfA, "Vendor")
        tvB = _top_entity_in_selection(dfB, "Vendor")
        with s1: selection_total_card(f"{a_lbl} Total", kA, kB)
        with s2: selection_total_card(f"{b_lbl} Total", kB, kA)
        with s3:
            if trA: leader_sales_card(f"Top Retailer ({a_lbl})", trA[0], trA[1], 0.0)
        with s4:
            if trB: leader_sales_card(f"Top Retailer ({b_lbl})", trB[0], trB[1], 0.0)
        with s5:
            if tvA: leader_sales_card(f"Top Vendor ({a_lbl})", tvA[0], tvA[1], 0.0)
        with s6:
            if tvB: leader_sales_card(f"Top Vendor ({b_lbl})", tvB[0], tvB[1], 0.0)

        st.write("")
        t1, t2, t3, t4, t5, t6 = st.columns(6)
        tsA = _top_entity_in_selection(dfA, "SKU")
        tsB = _top_entity_in_selection(dfB, "SKU")
        iR = _top_by_increase("Retailer")
        iV = _top_by_increase("Vendor")
        iS = _top_by_increase("SKU")
        with t1:
            if tsA: leader_sales_card(f"Top SKU ({a_lbl})", tsA[0], tsA[1], 0.0)
        with t2:
            if tsB: leader_sales_card(f"Top SKU ({b_lbl})", tsB[0], tsB[1], 0.0)
        with t3:
            if iR: biggest_increase_card("Retailer w/ Biggest Increase", iR[0], iR[1], iR[2])
        with t4:
            if iV: biggest_increase_card("Vendor w/ Biggest Increase", iV[0], iV[1], iV[2])
        with t5:
            if iS: biggest_increase_card("SKU w/ Biggest Increase", iS[0], iS[1], iS[2])
        with t6:
            st.empty()

        st.write("")
        d1, d2, d3 = st.columns(3)
        decR = _top_decrease("Retailer")
        decV = _top_decrease("Vendor")
        decS = _top_decrease("SKU")
        with d1:
            if decR: biggest_increase_card("Retailer w/ Biggest Decrease", decR[0], decR[1], decR[2])
        with d2:
            if decV: biggest_increase_card("Vendor w/ Biggest Decrease", decV[0], decV[1], decV[2])
        with d3:
            if decS: biggest_increase_card("SKU w/ Biggest Decrease", decS[0], decS[1], decS[2])
    else:
        c1,c2,c3,c4,c5,c6 = st.columns(6)
        with c1: kpi_card("Total Sales", money(kA["Sales"]), kdelta("Sales"))
        with c2: kpi_card("Total Units", f"{kA['Units']:,.0f}", kdelta("Units"))
        with c3: kpi_card("Avg Selling Price", money(kA["ASP"]), kdelta("ASP"))
        with c4: kpi_card("Active SKUs", f"{kA['Active SKUs']:,}", kdelta("Active SKUs"))
        with c5: kpi_card("First Sales", f"{len(first_ever):,}" , "")
        with c6: kpi_card("New Placements", f"{len(placements):,}", "")
    
        st.write("")
        r1c1, r1c2, r1c3 = st.columns(3)
        tR = _top_by_current("Retailer")
        tV = _top_by_current("Vendor")
        tS = _top_by_current("SKU")
        with r1c1:
            if tR: leader_sales_card("Top Retailer (Sales)", tR[0], tR[1], tR[2])
        with r1c2:
            if tV: leader_sales_card("Top Vendor (Sales)", tV[0], tV[1], tV[2])
        with r1c3:
            if tS: leader_sales_card("Top SKU (Sales)", tS[0], tS[1], tS[2])
    
        r2c1, r2c2, r2c3 = st.columns(3)
        iR = _top_by_increase("Retailer")
        iV = _top_by_increase("Vendor")
        iS = _top_by_increase("SKU")
        with r2c1:
            if iR: biggest_increase_card("Retailer w/ Biggest Increase", iR[0], iR[1], iR[2])
        with r2c2:
            if iV: biggest_increase_card("Vendor w/ Biggest Increase", iV[0], iV[1], iV[2])
        with r2c3:
            if iS: biggest_increase_card("SKU w/ Biggest Increase", iS[0], iS[1], iS[2])
    
        st.write("")
        # 2) Drivers (two tables)
        st.subheader("Drivers (Contribution to change)")
        if compare_mode == "None":
            st.info("Select a comparison mode to compute drivers.")
        else:
            drv_show = drv.copy()
            drv_show = drv_show[(drv_show["Sales_A"] >= min_sales) | (drv_show["Sales_B"] >= min_sales)]
            pos = drv_show[drv_show["Sales_Δ"] > 0].head(10).copy()
            neg = drv_show[drv_show["Sales_Δ"] < 0].sort_values("Sales_Δ").head(10).copy()
    
            for d in (pos, neg):
                d["Sales_A"] = d["Sales_A"].map(money)
                d["Sales_B"] = d["Sales_B"].map(money)
                d["Sales_Δ"] = d["Sales_Δ"].map(lambda v: f"{money(v)}")
                d["Contribution_%"] = d["Contribution_%"].map(pct_fmt)
    
            left,right = st.columns(2)
    
            # Rename A/B columns for clearer display
            pos_disp = rename_ab_columns(pos, a_lbl, b_lbl)
            neg_disp = rename_ab_columns(neg, a_lbl, b_lbl)
            sales_a_col = f"Sales ({a_lbl})"
            sales_b_col = f"Sales ({b_lbl})" if b_lbl else "Sales (Comparison)"
    
            with left:
                st.markdown("**Top Positive Contributors**")
                render_df(pos_disp[[driver_level, sales_a_col, sales_b_col, "Sales_Δ", "Contribution_%"]], height=320)
            with right:
                st.markdown("**Top Negative Contributors**")
                render_df(neg_disp[[driver_level, sales_a_col, sales_b_col, "Sales_Δ", "Contribution_%"]], height=320)
    
    st.divider()
    
    if analysis_view == "Month / Year Compare":
        st.subheader("Current Only / Compare Only Activity")
        cur_s = dfA.groupby("SKU", as_index=False).agg(Current_Units=("Units","sum"), Current_Sales=("Sales","sum"))
        cmp_s = dfB.groupby("SKU", as_index=False).agg(Compare_Units=("Units","sum"), Compare_Sales=("Sales","sum"))
        lost = cmp_s.merge(cur_s, on="SKU", how="left").fillna(0.0)
        lost = lost[(lost["Compare_Sales"] > 0) & (lost["Current_Sales"] <= 0)].copy().sort_values("Compare_Sales", ascending=False)
        new_act = cur_s.merge(cmp_s, on="SKU", how="left").fillna(0.0)
        new_act = new_act[(new_act["Current_Sales"] > 0) & (new_act["Compare_Sales"] <= 0)].copy().sort_values("Current_Sales", ascending=False)

        lcol, rcol = st.columns(2)
        with lcol:
            st.markdown("**Lost Activity — sold in compare, zero in current**")
            if lost.empty:
                st.caption("None.")
            else:
                show_lost = lost[["SKU","Compare_Units","Compare_Sales"]].rename(columns={"Compare_Units":"Units","Compare_Sales":"Sales"}).copy()
                show_lost["Units"] = -show_lost["Units"]
                show_lost["Sales"] = -show_lost["Sales"]
                total_row = pd.DataFrame([{"SKU":"Total","Units":show_lost["Units"].sum(),"Sales":show_lost["Sales"].sum()}])
                show_lost = pd.concat([show_lost, total_row], ignore_index=True)
                show_lost["Units"] = show_lost["Units"].map(lambda v: f"{v:,.0f}")
                show_lost["Sales"] = show_lost["Sales"].map(money)
                render_df(show_lost, height=360)
        with rcol:
            st.markdown("**New Activity — sold in current, zero in compare**")
            if new_act.empty:
                st.caption("None.")
            else:
                show_new = new_act[["SKU","Current_Units","Current_Sales"]].rename(columns={"Current_Units":"Units","Current_Sales":"Sales"}).copy()
                total_row = pd.DataFrame([{"SKU":"Total","Units":show_new["Units"].sum(),"Sales":show_new["Sales"].sum()}])
                show_new = pd.concat([show_new, total_row], ignore_index=True)
                show_new["Units"] = show_new["Units"].map(lambda v: f"{v:,.0f}")
                show_new["Sales"] = show_new["Sales"].map(money)
                render_df(show_new, height=360)

        st.divider()
        st.subheader("Comparison Detail")
        pivot_dim = st.selectbox("Compare rows by", options=["Retailer","Vendor"], index=0, key="multi_compare_dim")
        comp_a = dfA.groupby(pivot_dim, as_index=False).agg(Sales_A=("Sales","sum"))
        comp_b = dfB.groupby(pivot_dim, as_index=False).agg(Sales_B=("Sales","sum"))
        comp = comp_a.merge(comp_b, on=pivot_dim, how="outer").fillna(0.0)
        comp["Difference"] = comp["Sales_A"] - comp["Sales_B"]
        comp["% Change"] = np.where(comp["Sales_B"] != 0, comp["Difference"] / comp["Sales_B"], np.nan)
        comp = comp.sort_values("Sales_A", ascending=False)
        total = pd.DataFrame([{pivot_dim:"Total","Sales_A":comp["Sales_A"].sum(),"Sales_B":comp["Sales_B"].sum(),"Difference":comp["Difference"].sum(),"% Change": np.nan if comp["Sales_B"].sum()==0 else comp["Difference"].sum()/comp["Sales_B"].sum()}])
        comp_show = pd.concat([comp, total], ignore_index=True)
        show = rename_ab_columns(comp_show.copy(), a_lbl, b_lbl)
        sales_a_col = f"Sales ({a_lbl})"
        sales_b_col = f"Sales ({b_lbl})" if b_lbl else "Sales (Comparison)"
        show[sales_a_col] = show[sales_a_col].map(money)
        show[sales_b_col] = show[sales_b_col].map(money)
        show["Difference"] = show["Difference"].map(money)
        show["% Change"] = show["% Change"].map(pct_fmt)
        render_df(show[[pivot_dim, sales_a_col, sales_b_col, "Difference", "% Change"]], height=520)
    
        st.divider()
        st.subheader("Movers")
        a = dfA.groupby("SKU", as_index=False).agg(Sales_A=("Sales","sum"))
        b = dfB.groupby("SKU", as_index=False).agg(Sales_B=("Sales","sum"))
        m = a.merge(b, on="SKU", how="outer").fillna(0.0)
        m["Difference"] = m["Sales_A"] - m["Sales_B"]
        m["% Change"] = np.where(m["Sales_B"] != 0, m["Difference"] / m["Sales_B"], np.nan)
        m = m[(m["Sales_A"] >= min_sales) | (m["Sales_B"] >= min_sales)].copy()
        inc = m[m["Difference"] > 0].sort_values("Difference", ascending=False).head(15).copy()
        dec = m[m["Difference"] < 0].sort_values("Difference", ascending=True).head(15).copy()
        for ddf in (inc, dec):
            ddf.rename(columns={"Sales_A": f"Sales ({a_lbl})", "Sales_B": f"Sales ({b_lbl})"}, inplace=True)
            ddf[f"Sales ({a_lbl})"] = ddf[f"Sales ({a_lbl})"].map(money)
            ddf[f"Sales ({b_lbl})"] = ddf[f"Sales ({b_lbl})"].map(money)
            ddf["Difference"] = ddf["Difference"].map(money)
            ddf["% Change"] = ddf["% Change"].map(pct_fmt)
        x, y = st.columns(2)
        with x:
            st.markdown("**Top Increasing**")
            if inc.empty: st.caption("None.")
            else: render_df(inc[["SKU", f"Sales ({a_lbl})", f"Sales ({b_lbl})", "Difference", "% Change"]], height=360)
        with y:
            st.markdown("**Top Declining**")
            if dec.empty: st.caption("None.")
            else: render_df(dec[["SKU", f"Sales ({a_lbl})", f"Sales ({b_lbl})", "Difference", "% Change"]], height=360)
    elif analysis_view == "Multi Month / Year Compare":
        st.subheader("Multi Compare")
        st.info("Multi Month / Year Compare is ready for selecting multiple months or years. The detailed KPI and table layout for 3+ period analysis is being kept separate so the 2-period compare stays stable.")
        pivot_dim = st.selectbox("Compare rows by", options=["Retailer","Vendor"], index=0, key="multi_compare_dim_v2")
        comp = dfA.groupby(pivot_dim, as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum"))
        comp["Sales"] = comp["Sales"].map(money)
        comp["Units"] = comp["Units"].map(lambda v: f"{float(v):,.0f}")
        render_df(comp, height=360)
    else:
        # original standard view sections
        st.subheader("New Activity")
        a,b = st.columns(2)
        with a:
            st.markdown("**First Sale Ever (Launches)**")
            if first_ever.empty:
                st.caption("None in this period.")
            else:
                fe = first_ever.copy()
                fe["FirstWeek"] = fe["FirstWeek"].dt.date.astype(str)
                render_df(fe.rename(columns={"FirstWeek":"First Week"})[["SKU","First Week","FirstRetailer","FirstVendor"]], height=260)
        with b:
            st.markdown("**New Retailer Placements**")
            if placements.empty:
                st.caption("None in this period.")
            else:
                pl = placements.copy()
                pl["FirstWeek"] = pl["FirstWeek"].dt.date.astype(str)
                render_df(pl.rename(columns={"FirstWeek":"First Week"})[["SKU","Retailer","Vendor","First Week"]], height=260)
        st.markdown("**New Item Tracker (track launches + placements over the next N weeks)**")
        track_weeks = st.slider("Tracking window (weeks)", min_value=4, max_value=13, value=8, step=1)
        def _track_rows() -> pd.DataFrame:
            rows = []
            horizon_end_days = 7 * track_weeks - 1
            if not first_ever.empty:
                for _, r in first_ever.iterrows():
                    sku = r["SKU"]
                    fw = pd.to_datetime(r["FirstWeek"], errors="coerce")
                    if pd.isna(fw): continue
                    end = fw + pd.Timedelta(days=horizon_end_days)
                    d = df_hist_for_new[(df_hist_for_new["SKU"]==sku) & (df_hist_for_new["WeekEnd"]>=fw) & (df_hist_for_new["WeekEnd"]<=end)].copy()
                    if d.empty: continue
                    wk = d.groupby("WeekEnd", as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum")).sort_values("WeekEnd")
                    total_sales = float(wk["Sales"].sum()); total_units = float(wk["Units"].sum())
                    last_sales = float(wk["Sales"].iloc[-1]); prev_sales = float(wk["Sales"].iloc[-2]) if len(wk)>=2 else 0.0
                    rows.append({"Type":"Launch","SKU":sku,"Start Week":fw.date().isoformat(),"Weeks Tracked":int(len(wk)),"Total Sales":total_sales,"Total Units":total_units,"Last Week Sales":last_sales,"WoW Sales Δ":(last_sales - prev_sales) if len(wk)>=2 else np.nan})
            if not placements.empty:
                for _, r in placements.iterrows():
                    sku = r["SKU"]; ret = r["Retailer"]; fw = pd.to_datetime(r["FirstWeek"], errors="coerce")
                    if pd.isna(fw): continue
                    end = fw + pd.Timedelta(days=horizon_end_days)
                    d = df_hist_for_new[(df_hist_for_new["SKU"]==sku) & (df_hist_for_new["Retailer"]==ret) & (df_hist_for_new["WeekEnd"]>=fw) & (df_hist_for_new["WeekEnd"]<=end)].copy()
                    if d.empty: continue
                    wk = d.groupby("WeekEnd", as_index=False).agg(Sales=("Sales","sum"), Units=("Units","sum")).sort_values("WeekEnd")
                    total_sales = float(wk["Sales"].sum()); total_units = float(wk["Units"].sum())
                    last_sales = float(wk["Sales"].iloc[-1]); prev_sales = float(wk["Sales"].iloc[-2]) if len(wk)>=2 else 0.0
                    rows.append({"Type":"Placement","SKU":sku,"Retailer":ret,"Start Week":fw.date().isoformat(),"Weeks Tracked":int(len(wk)),"Total Sales":total_sales,"Total Units":total_units,"Last Week Sales":last_sales,"WoW Sales Δ":(last_sales - prev_sales) if len(wk)>=2 else np.nan})
            if not rows: return pd.DataFrame(columns=["Type","SKU","Retailer","Start Week","Weeks Tracked","Total Sales","Total Units","Last Week Sales","WoW Sales Δ"])
            return pd.DataFrame(rows)
        tracker = _track_rows()
        if tracker.empty: st.caption("No new items to track in the selected period.")
        else:
            show = tracker.copy()
            for c in ["Total Sales","Last Week Sales","WoW Sales Δ"]: show[c] = show[c].map(lambda v: "" if pd.isna(v) else money(float(v)))
            show["Total Units"] = show["Total Units"].map(lambda v: f"{float(v):,.0f}")
            render_df(show.sort_values(["Type","Start Week","SKU"], ascending=[True, False, True]), height=320)
        st.divider()
        st.subheader("Weekly Detail (Retailer/Vendor x Weeks)")
        d = dfA.copy(); d = d[(d["Sales"] >= min_sales) | (d["Units"] >= min_units)].copy()
        if d.empty: st.caption("No rows match the current thresholds.")
        else:
            pivot_dim = st.selectbox("Pivot rows by", options=["Retailer","Vendor"], index=0, key="weekly_pivot_dim")
            wk_sales = d.groupby([pivot_dim,"WeekEnd"], as_index=False).agg(Sales=("Sales","sum"))
            wk_sales["WeekEnd"] = pd.to_datetime(wk_sales["WeekEnd"], errors="coerce")
            weeks = sorted([pd.to_datetime(x) for x in wk_sales["WeekEnd"].dropna().unique().tolist()])
            wk_sales["Week"] = wk_sales["WeekEnd"].dt.date.astype(str)
            piv = wk_sales.pivot_table(index=pivot_dim, columns="Week", values="Sales", aggfunc="sum", fill_value=0.0)
            piv = piv.reindex(sorted(piv.index.tolist()))
            if len(weeks) >= 2:
                w_last = str(weeks[-1].date()); w_prev = str(weeks[-2].date()); piv["Δ vs prior week"] = piv.get(w_last, 0.0) - piv.get(w_prev, 0.0)
            else: piv["Δ vs prior week"] = 0.0
            piv_disp = piv.copy()
            for c in piv_disp.columns:
                if c == "Δ vs prior week": piv_disp[c] = piv_disp[c].map(lambda x: ("+" if x > 0 else "") + money(x))
                else: piv_disp[c] = piv_disp[c].map(money)
            piv_disp = piv_disp.reset_index(); render_df(piv_disp, height=320)
        st.subheader("Movers & Trend Leaders")
        if compare_mode == "None": st.info("Select a comparison mode to compute increasing/declining vs the compare period.")
        else:
            a = dfA.groupby("SKU", as_index=False).agg(Sales_A=("Sales","sum"), Units_A=("Units","sum"))
            b = dfB.groupby("SKU", as_index=False).agg(Sales_B=("Sales","sum"), Units_B=("Units","sum"))
            m = a.merge(b, on="SKU", how="outer").fillna(0.0)
            m["Sales (Current)"] = m["Sales_A"]; m["Sales (Compare)"] = m["Sales_B"]; m["Sales Δ"] = m["Sales_A"] - m["Sales_B"]; m["Δ %"] = np.where(m["Sales_B"] != 0, m["Sales Δ"] / m["Sales_B"], np.nan)
            m = m[(m["Sales_A"] >= min_sales) | (m["Sales_B"] >= min_sales) | (m["Units_A"] >= min_units) | (m["Units_B"] >= min_units)].copy()
            inc = m[m["Sales Δ"] > 0].sort_values("Sales Δ", ascending=False).head(10); dec = m[m["Sales Δ"] < 0].sort_values("Sales Δ", ascending=True).head(10)
            def _fmt_diff(val: float) -> str:
                color = "#2e7d32" if val > 0 else ("#c62828" if val < 0 else "var(--text-color)"); s = money(val); s = "+" + s if val > 0 else s; return f"<span style='color:{color}'>{s}</span>"
            def _fmt_pct(val: float) -> str:
                if pd.isna(val) or val == np.inf or val == -np.inf: return ""
                color = "#2e7d32" if val > 0 else ("#c62828" if val < 0 else "var(--text-color)"); return f"<span style='color:{color}'>({pct_fmt(val)})</span>"
            def _disp(df_in: pd.DataFrame) -> pd.DataFrame:
                if df_in.empty: return df_in
                out = df_in[["SKU","Sales (Current)","Sales (Compare)","Sales Δ","Δ %"]].copy(); out["Sales (Current)"] = out["Sales (Current)"].map(money); out["Sales (Compare)"] = out["Sales (Compare)"].map(money); out["Sales Δ"] = out["Sales Δ"].map(_fmt_diff); out["Δ %"] = out["Δ %"].map(_fmt_pct); return out
            inc_disp = _disp(inc); dec_disp = _disp(dec)
            a,b = st.columns(2)
            with a:
                st.markdown("**Top Increasing**"); st.markdown(inc_disp.to_html(escape=False, index=False, classes='report-table'), unsafe_allow_html=True) if not inc_disp.empty else st.caption("None.")
            with b:
                st.markdown("**Top Declining**"); st.markdown(dec_disp.to_html(escape=False, index=False, classes='report-table'), unsafe_allow_html=True) if not dec_disp.empty else st.caption("None.")
    
        st.divider()
        st.header("Strategic Intelligence")
    
        # A) Contribution Tree
        
        # A) Contribution Tree
        st.subheader("1) Contribution Tree (Where did change come from?)")
        if compare_mode == "None":
            st.info("Select a comparison mode to use the contribution tree.")
        else:
            sales_a_col = f"Sales ({a_lbl})"
            sales_b_col = f"Sales ({b_lbl})" if b_lbl else "Sales (Comparison)"
    
            # Level 1: Retailers
            lvl1 = drivers(dfA, dfB, "Retailer").sort_values("Sales_Δ", ascending=False)
            st.markdown("**Level 1 — Retailers**")
            lvl1_disp = lvl1[["Retailer","Sales_A","Sales_B","Sales_Δ","Contribution_%"]].copy()
            lvl1_disp["Sales_A"] = lvl1_disp["Sales_A"].map(money)
            lvl1_disp["Sales_B"] = lvl1_disp["Sales_B"].map(money)
            lvl1_disp["Sales_Δ"] = lvl1_disp["Sales_Δ"].map(money)
            lvl1_disp["Contribution_%"] = lvl1_disp["Contribution_%"].map(pct_fmt)
            lvl1_disp = rename_ab_columns(lvl1_disp, a_lbl, b_lbl)
            render_df(lvl1_disp[["Retailer", sales_a_col, sales_b_col, "Sales_Δ", "Contribution_%"]], height=260)
    
            pick_r = st.selectbox("Drill into Retailer", options=["(none)"] + sorted(lvl1["Retailer"].astype(str).tolist()), index=0)
            if pick_r != "(none)":
                dfA_r = dfA[dfA["Retailer"] == pick_r].copy()
                dfB_r = dfB[dfB["Retailer"] == pick_r].copy()
    
                lvl2 = drivers(dfA_r, dfB_r, "Vendor").sort_values("Sales_Δ", ascending=False)
                st.markdown(f"**Level 2 — Vendors inside {pick_r}**")
                lvl2_disp = lvl2[["Vendor","Sales_A","Sales_B","Sales_Δ","Contribution_%"]].copy()
                lvl2_disp["Sales_A"] = lvl2_disp["Sales_A"].map(money)
                lvl2_disp["Sales_B"] = lvl2_disp["Sales_B"].map(money)
                lvl2_disp["Sales_Δ"] = lvl2_disp["Sales_Δ"].map(money)
                lvl2_disp["Contribution_%"] = lvl2_disp["Contribution_%"].map(pct_fmt)
                lvl2_disp = rename_ab_columns(lvl2_disp, a_lbl, b_lbl)
                render_df(lvl2_disp[["Vendor", sales_a_col, sales_b_col, "Sales_Δ", "Contribution_%"]], height=240)
    
                pick_v = st.selectbox("Drill into Vendor", options=["(none)"] + sorted(lvl2["Vendor"].astype(str).tolist()), index=0)
                if pick_v != "(none)":
                    dfA_v = dfA_r[dfA_r["Vendor"] == pick_v].copy()
                    dfB_v = dfB_r[dfB_r["Vendor"] == pick_v].copy()
    
                    lvl3 = drivers(dfA_v, dfB_v, "SKU").sort_values("Sales_Δ", ascending=False)
                    st.markdown(f"**Level 3 — SKUs inside {pick_r} → {pick_v}**")
                    lvl3_disp = lvl3[["SKU","Sales_A","Sales_B","Sales_Δ","Contribution_%"]].copy()
                    lvl3_disp["Sales_A"] = lvl3_disp["Sales_A"].map(money)
                    lvl3_disp["Sales_B"] = lvl3_disp["Sales_B"].map(money)
                    lvl3_disp["Sales_Δ"] = lvl3_disp["Sales_Δ"].map(money)
                    lvl3_disp["Contribution_%"] = lvl3_disp["Contribution_%"].map(pct_fmt)
                    lvl3_disp = rename_ab_columns(lvl3_disp, a_lbl, b_lbl)
                    render_df(lvl3_disp[["SKU", sales_a_col, sales_b_col, "Sales_Δ", "Contribution_%"]], height=240)
        st.subheader("2) SKU Lifecycle (Launch → Growth → Mature → Decline → Dormant)")
        life_df_src = df_hist_for_new if show_full_history_lifecycle else df_scope
        life = lifecycle_table(life_df_src, pA, lookback_weeks=8)
        if life.empty:
            st.caption("Not enough data to compute lifecycle.")
        else:
            # small stage summary
            stage_counts = life["Stage"].value_counts().reset_index()
            stage_counts.columns = ["Stage","Count"]
            left,right = st.columns([1,2])
            with left:
                st.markdown("**Stage Summary**")
                render_df(stage_counts, height=220)
            with right:
                st.markdown("**Lifecycle Detail (trend + momentum + recent change)**")
                life_show = life.copy()
                if min_sales > 0:
                    life_show = life_show[life_show["Sales (lookback)"] >= min_sales].copy()
    
                # Pretty formatting
                life_show["Sales (lookback)"] = life_show["Sales (lookback)"].map(money)
                life_show["Units (lookback)"] = life_show["Units (lookback)"].map(lambda v: f"{v:,.0f}")
                life_show["Last Week Sales"] = life_show["Last Week Sales"].map(money)
                life_show["WoW Sales Δ"] = life_show["WoW Sales Δ"].map(lambda v: "" if pd.isna(v) else money(v))
                life_show["Slope"] = life_show["Slope"].map(lambda v: f"{v:,.2f}") if "Slope" in life_show.columns else life_show.get("Slope")
                for dc in ["First Sale","Last Sale"]:
                    if dc in life_show.columns:
                        life_show[dc] = pd.to_datetime(life_show[dc], errors="coerce").dt.date.astype(str)
    
                cols = [
                    "SKU","Stage","Trend","Momentum",
                    "Sales (lookback)","Units (lookback)",
                    "Last Week Sales","WoW Sales Δ",
                    "Slope","Weeks Up","Weeks Down","First Sale","Last Sale",
                ]
                cols = [c for c in cols if c in life_show.columns]
                render_df(life_show[cols].head(60), height=520)
    
        st.divider()
    
        # C) Opportunity Detector
        st.subheader("3) Opportunity Detector (Find expansion + gaps)")
        if compare_mode == "None":
            st.info("Select a comparison mode to power opportunity signals (needs a comparison).")
        else:
            opp = opportunity_detector(df_hist_for_new, dfA, dfB, pA)
            tabs = st.tabs(list(opp.keys()))
            for t, (name, odf) in zip(tabs, opp.items()):
                with t:
                    if odf.empty:
                        st.caption("No signals found with current filters/thresholds.")
                    else:
                        render_df(odf, height=420)
    
        # Footer
        st.caption("Tip: Use Scope + Driver Level together. Example: Scope=Retailer (Depot), Driver Level=Vendor to see which vendors drove Depot’s change.")