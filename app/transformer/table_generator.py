"""
Table DDL Generator  (v4 — header-only warnings, view-style)

Output pattern mirrors the view transformer:
  • A rich ══ header block lists every warning in full — code, message, suggestion.
  • The CREATE TABLE body is clean SQL with zero inline comments.
  • IDENTITY is stripped (Fabric Warehouse does not support it in DDL).
  • DEFAULT is stripped (already removed at parse time with a warning).

Header format:
    -- ══════════════════════════════════════════════════════════════════
    -- TABLE   : bi_st_detail.student_login
    -- Target  : ${schema}.student_login
    -- Status  : ⚠️  PARTIAL  |  Confidence: 80%
    -- Warnings: 3
    --   ⚠ IDENTITY_STRIPPED: Column 'login_date_dw_id': IDENTITY(1,1) removed ...
    --   💡 Replace with surrogate key from your pipeline.
    --   ⚠ DEFAULT_CONSTRAINT_STRIPPED: Column 'outside_school_flag': DEFAULT 'False' removed ...
    --   💡 Apply defaults in your ETL layer.
    --   ⚠ TIMEZONE_STRIPPED: Column 'inserted_at': TIMESTAMP WITH TIME ZONE → DATETIME2(6) ...
    --   💡 Ensure all timestamps are stored in UTC before migration.
    -- ══════════════════════════════════════════════════════════════════

    IF OBJECT_ID('${schema}.student_login', 'U') IS NULL
    BEGIN
        CREATE TABLE ${schema}.student_login (
            login_date_dw_id BIGINT,
            student_dw_id    BIGINT,
            ...
        );
    END;
"""
from __future__ import annotations

import time
from textwrap import wrap as _wrap

from app.core.models import (
    ColumnIR,
    ConversionResult,
    ConversionStatus,
    ConversionWarning,
    ObjectType,
    TableIR,
    WarningLevel,
)
from app.core.settings import settings
from app.logging.logger import get_logger

log = get_logger("table_generator")

_INDENT     = "    "      # 4-space indent (one level)
_COL_INDENT = "        "  # 8-space indent (columns inside CREATE TABLE)

# Header wrapping
_WRAP_WIDTH  = 100
_PREFIX_WARN = "--   "       # 5 chars
_PREFIX_CONT = "--      "    # 7 chars — continuation indent
_PREFIX_SUGG = "--   💡 "


# ── Public API ────────────────────────────────────────────────────────────────


def generate_table(ir: TableIR, source_sql: str = "", schema_mode: str = "dynamic") -> ConversionResult:
    """
    Convert a TableIR into a Fabric T-SQL CREATE TABLE block.

    All warnings are listed in full in the header block above the DDL.
    The CREATE TABLE body is pure SQL — no inline comments.

    Args:
        ir:          Parsed TableIR.
        source_sql:  Original raw SQL (stored for reference).
        schema_mode: 'dynamic'   → parameterised ${flyway} placeholders (default)
                     'hardcoded' → keep original schema name as-is.
    """
    t0 = time.perf_counter()

    # ── Resolve output schema ────────────────────────────────────────────
    if schema_mode == "hardcoded":
        schema_str = ir.schema if ir.schema else "dbo"
    else:
        schema_str = settings.flyway_schema_placeholder

    full_name = f"{schema_str}.{ir.name}"

    applied_rules: list[str] = []

    # ── Build column definitions (pure SQL, no comments) ────────────────
    all_warnings: list[ConversionWarning] = list(ir.warnings)
    col_lines: list[str] = []
    num_cols = len(ir.columns)

    for idx, col in enumerate(ir.columns):
        col_def = _render_column(col, applied_rules)
        all_warnings.extend(col.warnings)
        is_last = (idx == num_cols - 1)
        trailing = "" if is_last else ","
        col_lines.append(f"{_COL_INDENT}{col_def}{trailing}")

    # ── Determine status & confidence ────────────────────────────────────
    has_errors = any(w.level == WarningLevel.ERROR   for w in all_warnings)
    has_warns  = any(w.level == WarningLevel.WARNING for w in all_warnings)

    if has_errors:
        status     = ConversionStatus.MANUAL_REVIEW
        confidence = 0.50
    elif has_warns:
        status     = ConversionStatus.PARTIAL
        confidence = 0.80
    else:
        status     = ConversionStatus.HIGH_CONFIDENCE
        confidence = 1.0

    # ── Build output ─────────────────────────────────────────────────────
    lines: list[str] = []

    # Header block (all warnings in full, view-style)
    lines.extend(
        _table_header(
            source_name=f"{ir.schema}.{ir.name}",
            target_name=full_name,
            status=status,
            confidence=confidence,
            warnings=all_warnings,
        )
    )

    # Idempotent CREATE TABLE
    lines.append(f"IF OBJECT_ID('{full_name}', 'U') IS NULL")
    lines.append("BEGIN")
    lines.append(f"{_INDENT}CREATE TABLE {full_name} (")
    lines.extend(col_lines)
    lines.append(f"{_INDENT});")
    lines.append("END;")

    output_sql = "\n".join(lines)

    # ── Applied rules bookkeeping ────────────────────────────────────────
    if ir.distkey or ir.diststyle:
        applied_rules.append("STRIP_DISTKEY_DISTSTYLE")
    if ir.sortkeys:
        applied_rules.append("STRIP_SORTKEY")
    applied_rules.append("IDEMPOTENT_CREATE_TABLE")
    applied_rules.append("SCHEMA_PARAMETERISATION")
    applied_rules.append("HEADER_BLOCK_WARNINGS")

    elapsed_ms = (time.perf_counter() - t0) * 1000

    unsupported  = [w.code for w in all_warnings if "UNSUPPORTED" in w.code or w.level == WarningLevel.ERROR]
    manual_items = [w.message for w in all_warnings if w.level == WarningLevel.ERROR]

    return ConversionResult(
        source_name=f"{ir.schema}.{ir.name}",
        target_name=full_name,
        object_type=ObjectType.TABLE,
        status=status,
        confidence_score=confidence,
        source_sql=source_sql,
        output_sql=output_sql,
        warnings=all_warnings,
        applied_rules=list(dict.fromkeys(applied_rules)),
        unsupported_features=unsupported,
        manual_review_items=manual_items,
        transform_time_ms=elapsed_ms,
    )


# ── Column rendering (pure SQL — no comments) ─────────────────────────────────


def _render_column(col: ColumnIR, applied_rules: list[str]) -> str:
    """
    Render a single column definition as clean SQL.

    Rules:
      • Bracket-quote names that are T-SQL reserved words or contain spaces.
      • IDENTITY is NOT emitted — Fabric Warehouse does not support it in DDL.
      • DEFAULT is NOT emitted — Fabric Warehouse does not support DEFAULT
        constraints in CREATE TABLE (already stripped at parse time).
    """
    if col.contains_spaces or col.is_reserved_word:
        col_name = f"[{col.name}]"
        applied_rules.append("BRACKET_QUOTE_IDENTIFIER")
    else:
        col_name = col.name

    fabric_type = col.fabric_type or col.original_type.upper()
    null_clause = "" if col.is_nullable else " NOT NULL"

    if col.encode:
        applied_rules.append(f"STRIP_ENCODE_{col.encode}")

    return f"{col_name} {fabric_type}{null_clause}"


# ── Header block (view-style: all warnings listed in full above the DDL) ──────


def _table_header(
    source_name: str,
    target_name: str,
    status: ConversionStatus,
    confidence: float,
    warnings: list[ConversionWarning],
) -> list[str]:
    """
    Build the rich ══ header block that precedes every CREATE TABLE.

    Matches the view transformer's _view_header format exactly so that
    tables and views look identical in the output file.

    Example:
        -- ══════════════════════════════════════════════════════════════════
        -- TABLE   : bi_st_detail.student_login
        -- Target  : ${schema}.student_login
        -- Status  : ⚠️  PARTIAL  |  Confidence: 80%
        -- Warnings: 3
        --   ⚠ IDENTITY_STRIPPED: Column 'login_date_dw_id': IDENTITY(1,1) removed.
        --      Fabric Warehouse does not support IDENTITY in CREATE TABLE DDL.
        --   💡 Replace with surrogate key from your ingestion pipeline.
        --   ⚠ DEFAULT_CONSTRAINT_STRIPPED: Column 'outside_school_flag': DEFAULT removed.
        --   ...
        -- ══════════════════════════════════════════════════════════════════
    """
    status_icon = {
        ConversionStatus.HIGH_CONFIDENCE: "✅",
        ConversionStatus.PARTIAL:         "⚠️ ",
        ConversionStatus.MANUAL_REVIEW:   "🔍",
        ConversionStatus.FAILED:          "❌",
        ConversionStatus.UNSUPPORTED:     "🚫",
    }.get(status, "❓")

    border     = "═" * 66
    warn_count = len(warnings)

    lines = [
        f"-- {border}",
        f"-- TABLE   : {source_name}",
        f"-- Target  : {target_name}",
        f"-- Status  : {status_icon} {status.value}  |  Confidence: {confidence:.0%}",
        f"-- Warnings: {warn_count}",
    ]

    for w in warnings:
        icon = "❌" if w.level == WarningLevel.ERROR else "⚠"
        first_line = f"{icon} {w.code}: {w.message}"
        wrapped = _wrap(
            first_line,
            width=_WRAP_WIDTH,
            initial_indent=_PREFIX_WARN,
            subsequent_indent=_PREFIX_CONT,
        )
        lines.extend(wrapped)

        if w.suggestion and w.suggestion.strip() and w.suggestion != w.message:
            sugg_wrapped = _wrap(
                w.suggestion,
                width=_WRAP_WIDTH,
                initial_indent=_PREFIX_SUGG,
                subsequent_indent=_PREFIX_CONT,
            )
            lines.extend(sugg_wrapped)

    lines.append(f"-- {border}")
    lines.append("")   # blank line before DDL
    return lines
