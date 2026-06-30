#!/usr/bin/env python3
"""
Streamlit dashboard for lab health monitoring — PostgreSQL v4.

Layout:
  Threshold Alerts       — full-width breach summary table
  KPI Summary            — CPU, RAM, Disk, Latency donut charts (4 columns)
  KPI Trends             — CPU %, RAM %, Disk % time-series (3 columns)
  Latency                — Net & Disk latency time-series (full width)
  Raw data expanders     — latest sample, breach events, raw samples

Design:
  - Single machine selection in the sidebar. All charts reflect the chosen machine.
  - Filter changes are applied only after pressing the "Go" button.
  - Every chart has a horizontal scrollbar (Plotly xaxis rangeslider).
  - Data is cached with a 30 s TTL for auto‑refresh.

Expected PostgreSQL tables (schema.sql / new_schema_postgres.sql):
  - machines, metric_samples, events
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Tuple

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

# ---------------------------------------------------------------------------
# Page config
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="Lab Health Dashboard (PG)",
    page_icon="📊",
    layout="wide",
)

st.title("🖥️ Lab Health Monitoring")
st.caption("CPU · RAM · Disk · Latency · Threshold Breaches — per machine")

# ---------------------------------------------------------------------------
# DB connection helpers
# ---------------------------------------------------------------------------

PG_KWARGS = {
    "host": "localhost",
    "port": 5432,
    "user": "release_user",
    "password": "release_password",
    "dbname": "lab_monitoring_db",
}


def get_pg_connection():
    """Return a new psycopg2 connection."""
    try:
        import psycopg2  # noqa: T100
    except ImportError:
        st.error(
            "**psycopg2-binary** is required. "
            "Install it with: `pip install psycopg2-binary`"
        )
        st.stop()
    return psycopg2.connect(**PG_KWARGS)


def _execute_query(query: str, params: Optional[List[Any]] = None) -> pd.DataFrame:
    """Execute a SQL query via raw psycopg2 and return a DataFrame."""
    conn = get_pg_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(query, params or ())
            colnames = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
        return pd.DataFrame(rows, columns=colnames)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Servers data (cached)
# ---------------------------------------------------------------------------


@st.cache_data(ttl=60, show_spinner="Loading server list …")
def _fetch_servers() -> pd.DataFrame:
    return _execute_query(
        "SELECT server_id, alias, hostname, ip_address FROM machines ORDER BY alias"
    )


try:
    servers_df = _fetch_servers()
except Exception as exc:
    st.error(f"Cannot connect to PostgreSQL: {exc}")
    st.stop()

server_options = servers_df["server_id"].tolist()
server_labels = [
    f"{row['alias']}  [{row['server_id'][:8]}…]" for _, row in servers_df.iterrows()
]

# ---------------------------------------------------------------------------
# Filters row — Server + Date range + Go button
# ---------------------------------------------------------------------------

now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
default_start = now_utc - timedelta(hours=6)

if "applied_server" not in st.session_state:
    st.session_state["applied_server"] = server_options[0] if server_options else None
if "applied_start_date" not in st.session_state:
    st.session_state["applied_start_date"] = default_start.date()
if "applied_end_date" not in st.session_state:
    st.session_state["applied_end_date"] = now_utc.date()

with st.form("dashboard_filters_form", clear_on_submit=False):
    fcol1, fcol2, fcol3, fcol4 = st.columns([3, 2, 2, 1])

    with fcol1:
        pending_server = st.selectbox(
            "Select Server",
            options=server_options,
            index=server_options.index(st.session_state["applied_server"])
            if st.session_state["applied_server"] in server_options else 0,
            format_func=lambda sid: next(
                (lbl for s, lbl in zip(server_options, server_labels) if s == sid),
                sid[:8],
            ),
        )

    with fcol2:
        pending_start_date = st.date_input(
            "From Date",
            value=st.session_state["applied_start_date"],
        )

    with fcol3:
        pending_end_date = st.date_input(
            "To Date",
            value=st.session_state["applied_end_date"],
        )

    with fcol4:
        st.write("")
        submitted_filters = st.form_submit_button("Go", use_container_width=True)

if submitted_filters:
    st.session_state["applied_server"] = pending_server
    st.session_state["applied_start_date"] = pending_start_date
    st.session_state["applied_end_date"] = pending_end_date
    st.rerun()

selected_server = st.session_state["applied_server"]
selected_servers = [selected_server]
start_ts = datetime.combine(st.session_state["applied_start_date"], datetime.min.time())
end_ts = datetime.combine(st.session_state["applied_end_date"], datetime.max.time())

st.divider()

# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

with st.sidebar:
    st.header("📡 Database")
    st.code(f"postgresql://{PG_KWARGS['user']}@{PG_KWARGS['host']}:{PG_KWARGS['port']}/{PG_KWARGS['dbname']}")

    include_non_ok = st.checkbox("Include non‑ok metric samples", value=False)

    if st.button("⟳ Refresh data"):
        st.cache_data.clear()
        st.rerun()

    st.caption("↻ Auto‑refreshes every 30 s (cache TTL)")

# ---------------------------------------------------------------------------
# Data loaders (cached)
# ---------------------------------------------------------------------------


@st.cache_data(ttl=30, show_spinner="Loading metric samples …")
def load_metrics(
    start_ts: Optional[datetime],
    end_ts: Optional[datetime],
    server_ids: List[str],
    include_non_ok_samples: bool,
) -> pd.DataFrame:
    where_clauses: List[str] = []
    params: List[Any] = []

    if start_ts is not None:
        where_clauses.append("ms.ts >= %s")
        params.append(start_ts)
    if end_ts is not None:
        where_clauses.append("ms.ts <= %s")
        params.append(end_ts)
    if server_ids:
        where_clauses.append("ms.server_id = ANY(%s::uuid[])")
        params.append(server_ids)
    if not include_non_ok_samples:
        where_clauses.append("(ms.status = 'ok' OR ms.status IS NULL)")

    where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"

    query = f"""
        SELECT
            CAST(ms.server_id AS VARCHAR) AS server_id,
            ms.ts,
            ms.cpu_pct,
            ms.ram_pct,
            ms.disk_pct,
            ms.cpu_temp,
            ms.disk_latency_ms,
            ms.net_latency_ms,
            ms.packet_loss_pct,
            COALESCE(NULLIF(m.alias, ''), m.hostname, CAST(ms.server_id AS VARCHAR)) AS label,
            m.hostname,
            m.ip_address
        FROM metric_samples ms
        LEFT JOIN machines m ON m.server_id = ms.server_id
        WHERE {where_sql}
        ORDER BY ms.ts ASC, ms.server_id ASC
    """

    df = _execute_query(query, params)

    if df.empty:
        df["series_label"] = pd.Series(dtype="string")
        return df

    df["ts"] = pd.to_datetime(df["ts"], errors="coerce")
    df["server_id"] = df["server_id"].astype(str)
    for col in ["cpu_pct", "ram_pct", "disk_pct", "cpu_temp", "disk_latency_ms", "net_latency_ms", "packet_loss_pct"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["series_label"] = df["label"] + " [" + df["server_id"].str[:8] + "]"
    return df


@st.cache_data(ttl=30, show_spinner="Loading events …")
def load_events(
    start_ts: Optional[datetime],
    end_ts: Optional[datetime],
    server_ids: List[str],
) -> pd.DataFrame:
    where_clauses: List[str] = ["e.event_type = 'threshold_breach'"]
    params: List[Any] = []

    if start_ts is not None:
        where_clauses.append("e.ts >= %s")
        params.append(start_ts)
    if end_ts is not None:
        where_clauses.append("e.ts <= %s")
        params.append(end_ts)
    if server_ids:
        where_clauses.append("e.server_id = ANY(%s::uuid[])")
        params.append(server_ids)

    where_sql = " AND ".join(where_clauses)

    query = f"""
        SELECT
            CAST(e.server_id AS VARCHAR) AS server_id,
            e.ts,
            e.event_type,
            e.severity,
            e.metric,
            e.value,
            e.threshold,
            e.message,
            e.consecutive_breaches,
            COALESCE(NULLIF(m.alias, ''), m.hostname, CAST(e.server_id AS VARCHAR)) AS label
        FROM events e
        LEFT JOIN machines m ON m.server_id = e.server_id
        WHERE {where_sql}
        ORDER BY e.ts DESC
    """

    df = _execute_query(query, params)

    if df.empty:
        df["series_label"] = pd.Series(dtype="string")
        return df

    df["ts"] = pd.to_datetime(df["ts"], errors="coerce")
    df["server_id"] = df["server_id"].astype(str)
    for col in ["value", "threshold"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["series_label"] = df["label"] + " [" + df["server_id"].str[:8] + "]"
    return df


@st.cache_data(ttl=30, show_spinner="Loading network checks …")
def load_network_checks(
    start_ts: Optional[datetime],
    end_ts: Optional[datetime],
    server_ids: List[str],
) -> pd.DataFrame:
    where_clauses: List[str] = []
    params: List[Any] = []

    if start_ts is not None:
        where_clauses.append("ncs.ts >= %s")
        params.append(start_ts)
    if end_ts is not None:
        where_clauses.append("ncs.ts <= %s")
        params.append(end_ts)
    if server_ids:
        where_clauses.append("ncs.server_id = ANY(%s::uuid[])")
        params.append(server_ids)

    where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"

    query = f"""
        SELECT
            CAST(ncs.server_id AS VARCHAR) AS server_id,
            ncs.ts,
            ncs.target,
            ncs.check_type,
            ncs.latency_ms,
            ncs.packet_loss_pct,
            ncs.status
        FROM network_check_samples ncs
        WHERE {where_sql}
        ORDER BY ncs.ts ASC
    """

    df = _execute_query(query, params)

    if df.empty:
        return df

    df["ts"] = pd.to_datetime(df["ts"], errors="coerce")
    df["server_id"] = df["server_id"].astype(str)
    for col in ["latency_ms", "packet_loss_pct"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


# ---------------------------------------------------------------------------
# App metrics loader
# ---------------------------------------------------------------------------


@st.cache_data(ttl=30, show_spinner="Loading app metrics …")
def load_app_metrics(
    start_ts: Optional[datetime],
    end_ts: Optional[datetime],
    server_ids: List[str],
) -> pd.DataFrame:
    where_clauses: List[str] = []
    params: List[Any] = []

    if start_ts is not None:
        where_clauses.append("ams.ts >= %s")
        params.append(start_ts)
    if end_ts is not None:
        where_clauses.append("ams.ts <= %s")
        params.append(end_ts)
    if server_ids:
        where_clauses.append("ams.server_id = ANY(%s::uuid[])")
        params.append(server_ids)

    where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"

    query = f"""
        SELECT
            CAST(ams.server_id AS VARCHAR) AS server_id,
            ams.ts,
            ams.app_name,
            ams.cpu_pct,
            ams.rss_memory_mb,
            ams.process_count,
            ams.thread_count,
            ams.listening_sockets,
            ams.status,
            COALESCE(NULLIF(m.alias, ''), m.hostname, CAST(ams.server_id AS VARCHAR)) AS label,
            m.hostname,
            m.ip_address
        FROM app_metric_samples ams
        LEFT JOIN machines m ON m.server_id = ams.server_id
        WHERE {where_sql}
        ORDER BY ams.ts DESC, ams.app_name ASC
    """

    df = _execute_query(query, params)

    if df.empty:
        return df

    df["ts"] = pd.to_datetime(df["ts"], errors="coerce")
    df["server_id"] = df["server_id"].astype(str)
    df["app_name"] = df["app_name"].astype(str)
    df["status"] = df["status"].astype(str).str.lower()

    for col in ["cpu_pct", "rss_memory_mb"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    for col in ["process_count", "thread_count", "listening_sockets"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")

    df["is_up"] = df["status"].eq("running")
    df["is_failure"] = ~df["status"].eq("running")
    df["series_label"] = df["label"] + " [" + df["server_id"].str[:8] + "]"

    return df


# ---------------------------------------------------------------------------
# App metrics helper
# ---------------------------------------------------------------------------


def build_app_metrics_summary(app_df: pd.DataFrame) -> pd.DataFrame:
    if app_df.empty:
        return pd.DataFrame(columns=[
            "App Name",
            "Up %",
            "Down %",
            "Running %",
            "Stopped %",
            "Error %",
            "Restarting %",
            "Failure Count",
            "Total Samples",
            "Last Status",
            "Last Seen",
        ])

    rows = []

    for app_name, grp in app_df.groupby("app_name"):
        total = len(grp)
        if total == 0:
            continue

        status_counts = grp["status"].value_counts()

        running_count = int(status_counts.get("running", 0))
        stopped_count = int(status_counts.get("stopped", 0))
        error_count = int(status_counts.get("error", 0))
        restarting_count = int(status_counts.get("restarting", 0))
        failure_count = stopped_count + error_count + restarting_count

        latest_row = grp.sort_values("ts", ascending=False).iloc[0]

        rows.append({
            "App Name": app_name,
            "Up %": round((running_count / total) * 100, 2),
            "Down %": round((failure_count / total) * 100, 2),
            "Running %": round((running_count / total) * 100, 2),
            "Stopped %": round((stopped_count / total) * 100, 2),
            "Error %": round((error_count / total) * 100, 2),
            "Restarting %": round((restarting_count / total) * 100, 2),
            "Failure Count": failure_count,
            "Total Samples": total,
            "Last Status": latest_row.get("status", ""),
            "Last Seen": latest_row.get("ts", pd.NaT),
        })

    return pd.DataFrame(rows).sort_values(
        by=["Failure Count", "Down %", "App Name"],
        ascending=[False, False, True],
    )


# ---------------------------------------------------------------------------
# Layout helper
# ---------------------------------------------------------------------------


def _apply_scroll_layout(
    fig: go.Figure, height: int, yaxis_title: str, width: int = 1000,
    show_legend: bool = False,
) -> None:
    fig.update_layout(
        width=width,
        height=height,
        hovermode="x unified",
        hoverlabel=dict(bgcolor="rgba(20,20,30,0.92)", font=dict(size=11)),
        margin=dict(l=10, r=10, t=40, b=10),
        showlegend=show_legend,
        legend=dict(
            orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1,
            font=dict(size=9),
        ),
        xaxis=dict(rangeslider=dict(visible=True, thickness=0.06), type="date"),
        yaxis=dict(title=yaxis_title),
    )


def _make_empty_fig() -> go.Figure:
    """Return a minimal figure with 'No data' annotation."""
    fig = go.Figure()
    fig.add_annotation(text="No data", xref="paper", yref="paper", x=0.5, y=0.5, showarrow=False)
    fig.update_layout(height=320, template="plotly_dark",
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
    return fig


def _style_pie_chart(fig: go.Figure) -> None:
    """Apply consistent dark styling to a pie chart."""
    fig.update_layout(
        height=320,
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=10, r=10, t=20, b=100),
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="top",
            y=-0.2,
            xanchor="center",
            x=0.5,
            font=dict(size=10),
        ),
    )


# ---------------------------------------------------------------------------
# Pie chart builders — summary stats
# ---------------------------------------------------------------------------


def make_cpu_summary_pie(df: pd.DataFrame) -> go.Figure:
    """Pie chart: distribution of CPU samples across Low (≤50%), Medium (50-85%), High (>85%) ranges."""
    cpu_vals = df["cpu_pct"].dropna()
    if cpu_vals.empty:
        return _make_empty_fig()

    low = int((cpu_vals <= 50).sum())
    medium = int(((cpu_vals > 50) & (cpu_vals <= 85)).sum())
    high = int((cpu_vals > 85).sum())

    labels = ["Low (≤50%)", "Medium (50‑85%)", "High (>85%)"]
    values = [low, medium, high]

    fig = go.Figure(data=[go.Pie(
        labels=labels,
        values=values,
        hole=0.4,
        marker=dict(colors=["#2ecc71", "#f39c12", "#e74c3c"]),
        textposition="inside",
        textinfo="label+percent",
        hovertemplate="<b>%{label}</b>: %{value} samples (%{percent})<extra></extra>",
    )])
    _style_pie_chart(fig)
    return fig


def make_ram_summary_pie(df: pd.DataFrame) -> go.Figure:
    """Pie chart: % of samples where RAM usage was <50%, 50-86%, >86%."""
    ram_vals = df["ram_pct"].dropna()
    if ram_vals.empty:
        return _make_empty_fig()

    low = int((ram_vals < 50).sum())
    mid = int(((ram_vals >= 50) & (ram_vals <= 86)).sum())
    high = int((ram_vals > 86).sum())

    labels = ["<50%", "50–86%", ">86%"]
    values = [low, mid, high]

    fig = go.Figure(data=[go.Pie(
        labels=labels,
        values=values,
        hole=0.4,
        marker=dict(colors=["#2ecc71", "#f39c12", "#e74c3c"]),
        textposition="inside",
        textinfo="label+percent",
        hovertemplate="<b>%{label}</b>: %{value} samples (%{percent})<extra></extra>",
    )])
    _style_pie_chart(fig)
    return fig


def make_disk_summary_pie(df: pd.DataFrame) -> go.Figure:
    """Pie chart: average free vs used disk percentage."""
    disk_vals = df["disk_pct"].dropna()
    if disk_vals.empty:
        return _make_empty_fig()

    avg_used = disk_vals.mean()
    avg_free = 100.0 - avg_used

    fig = go.Figure(data=[go.Pie(
        labels=["Used", "Free"],
        values=[avg_used, avg_free],
        hole=0.4,
        marker=dict(colors=["#e74c3c", "#2ecc71"]),
        textposition="inside",
        textinfo="label+percent",
        hovertemplate="<b>%{label}</b>: %{value:.1f}%<extra></extra>",
    )])
    _style_pie_chart(fig)
    return fig


def make_latency_summary_pie(df: pd.DataFrame) -> go.Figure:
    """Pie chart: distribution of network latency samples across Very Good (<50ms), Average (50-100ms), Poor (>100ms)."""
    latency_vals = df["net_latency_ms"].dropna()
    if latency_vals.empty:
        return _make_empty_fig()

    very_good = int((latency_vals < 50).sum())
    average = int(((latency_vals >= 50) & (latency_vals <= 100)).sum())
    poor = int((latency_vals > 100).sum())

    labels = ["Very Good (<50ms)", "Average (50‑100ms)", "Poor (>100ms)"]
    values = [very_good, average, poor]

    fig = go.Figure(data=[go.Pie(
        labels=labels,
        values=values,
        hole=0.4,
        marker=dict(colors=["#2ecc71", "#f39c12", "#e74c3c"]),
        textposition="inside",
        textinfo="label+percent",
        hovertemplate="<b>%{label}</b>: %{value} samples (%{percent})<extra></extra>",
    )])
    _style_pie_chart(fig)
    return fig


# ---------------------------------------------------------------------------
# Chart builders — time-series (single machine mode)
# ---------------------------------------------------------------------------


def _build_single_trace(
    grp: pd.DataFrame, y_col: str, label: str, value_unit: str = "",
    line_color: Optional[str] = None,
) -> go.Scatter:
    """Build one trace for the selected machine with timestamp in tooltip."""
    line_cfg = dict(width=3)
    if line_color:
        line_cfg["color"] = line_color
    return go.Scatter(
        x=grp["ts"], y=grp[y_col],
        mode="lines+markers",
        name=label, line=line_cfg,
        marker=dict(size=5, color=line_color) if line_color else dict(size=5),
        hovertemplate=(
            f"<b>{label}</b><br>"
            "Time: %{x|%Y-%m-%d %H:%M:%S}<br>"
            f"Value: %{{y:.2f}}{value_unit}"
            "<extra></extra>"
        ),
    )


def _make_single_machine_chart(
    chart_df: pd.DataFrame,
    y_col: str,
    height: int,
    yaxis_title: str,
    value_unit: str = "",
    y_range: Optional[Tuple[Optional[float], Optional[float]]] = None,
    line_color: Optional[str] = None,
) -> go.Figure:
    """Single machine time-series chart."""
    fig = go.Figure()
    for sid, grp in chart_df.sort_values("ts").groupby("series_label"):
        fig.add_trace(_build_single_trace(grp, y_col, sid, value_unit, line_color=line_color))
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    _apply_scroll_layout(fig, height, yaxis_title, show_legend=False)
    if y_range:
        fig.update_yaxes(range=y_range)
    return fig


def make_metric_chart(
    df: pd.DataFrame,
    y_col: str,
    title: str,
    height: int,
    selected_label: str,
    yaxis_title: str = "Usage (%)",
    y_range: Optional[Tuple[Optional[float], Optional[float]]] = None,
    breach_threshold: Optional[float] = None,
) -> go.Figure:
    chart_df = df.dropna(subset=["ts", y_col, "server_id"]).copy()
    if chart_df.empty:
        fig = go.Figure()
        fig.add_annotation(text="No data", xref="paper", yref="paper", x=0.5, y=0.5, showarrow=False)
        fig.update_layout(height=height, xaxis=dict(rangeslider=dict(visible=True)))
        return fig

    single = chart_df[chart_df["series_label"] == selected_label].copy()
    if single.empty:
        fig = go.Figure()
        fig.add_annotation(text=f"No data for {selected_label}", xref="paper", yref="paper",
                           x=0.5, y=0.5, showarrow=False)
        fig.update_layout(height=height, xaxis=dict(rangeslider=dict(visible=True)))
        return fig

    if breach_threshold is not None and breach_threshold > 0:
        single = single[single[y_col] > breach_threshold].copy()

        if single.empty:
            fig = go.Figure()
            fig.add_annotation(
                text=f"No {title} breaches above {breach_threshold:g}%",
                xref="paper", yref="paper", x=0.5, y=0.5, showarrow=False,
            )
            fig.update_layout(
                template="plotly_dark",
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
            )
            _apply_scroll_layout(fig, height, yaxis_title, show_legend=False)
            if y_range:
                fig.update_yaxes(range=y_range)
            fig.add_hline(
                y=breach_threshold,
                line_dash="dash",
                line_color="red",
                annotation_text=f"Threshold: {breach_threshold:g}%",
                annotation_position="top left",
            )
            return fig

        fig = _make_single_machine_chart(
            single, y_col, height, yaxis_title, value_unit="%", y_range=y_range, line_color="red",
        )
        fig.add_hline(
            y=breach_threshold,
            line_dash="dash",
            line_color="red",
            annotation_text=f"Threshold: {breach_threshold:g}%",
            annotation_position="top left",
        )
        return fig

    fig = _make_single_machine_chart(single, y_col, height, yaxis_title, value_unit="%", y_range=y_range)
    return fig


def make_latency_chart(
    df: pd.DataFrame,
    height: int,
    selected_label: str,
) -> go.Figure:
    single = df[df["series_label"] == selected_label].copy()

    fig = go.Figure()
    s_net = single.dropna(subset=["ts", "net_latency_ms"]).sort_values("ts")
    if not s_net.empty:
        fig.add_trace(_build_single_trace(s_net, "net_latency_ms", f"{selected_label} (net)", " ms"))
    s_disk = single.dropna(subset=["ts", "disk_latency_ms"]).sort_values("ts")
    if not s_disk.empty:
        t = go.Scatter(
            x=s_disk["ts"], y=s_disk["disk_latency_ms"],
            mode="lines+markers", name=f"{selected_label} (disk)",
            line=dict(dash="dot", width=3), marker=dict(size=5),
            hovertemplate=(
                f"<b>{selected_label}</b><br>"
                "Time: %{x|%Y-%m-%d %H:%M:%S}<br>"
                "Disk Latency: %{y:.2f} ms<extra></extra>"
            ),
        )
        fig.add_trace(t)
    if not fig.data:
        fig.add_annotation(text=f"No latency data for {selected_label}",
                           xref="paper", yref="paper", x=0.5, y=0.5, showarrow=False)
    fig.update_layout(
        title=f"Latency — {selected_label}",
        template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
    )
    _apply_scroll_layout(fig, height, "Latency (ms)")
    return fig


# ---------------------------------------------------------------------------
# App body
# ---------------------------------------------------------------------------

metrics_df = pd.DataFrame()
events_df = pd.DataFrame()
network_df = pd.DataFrame()
app_metrics_df = pd.DataFrame()

with st.spinner("Loading data …"):
    try:
        metrics_df = load_metrics(start_ts, end_ts, selected_servers, include_non_ok)
        events_df = load_events(start_ts, end_ts, selected_servers)
        network_df = load_network_checks(start_ts, end_ts, selected_servers)
        app_metrics_df = load_app_metrics(start_ts, end_ts, selected_servers)
    except Exception as exc:
        st.error("Failed to load data from PostgreSQL.")
        st.exception(exc)
        st.stop()

if metrics_df.empty and events_df.empty and network_df.empty and app_metrics_df.empty:
    st.warning("No data found for the selected filters. Try expanding the time range or selecting a different server.")
    st.stop()

# ---- Derive the formatted label for the selected server ----
if not metrics_df.empty:
    mask = metrics_df["server_id"] == selected_server
    if mask.any():
        selected_label = metrics_df.loc[mask, "series_label"].iloc[0]
    else:
        selected_label = selected_server[:8]
else:
    selected_label = selected_server[:8]

# ---------------------------------------------------------------------------
# Breach threshold defaults (session state)
# ---------------------------------------------------------------------------

# Breach thresholds: defaults to 0.0 (disabled — charts show all data normally)
DEFAULT_CPU_THRESHOLD = 0.0
DEFAULT_RAM_THRESHOLD = 0.0
DEFAULT_DISK_THRESHOLD = 0.0

for key, default_value in {
    "cpu_threshold_pct": DEFAULT_CPU_THRESHOLD,
    "ram_threshold_pct": DEFAULT_RAM_THRESHOLD,
    "disk_threshold_pct": DEFAULT_DISK_THRESHOLD,
}.items():
    if key not in st.session_state:
        st.session_state[key] = default_value

# Hardcoded fallback defaults for the Threshold Breaches Summary
# (only used when the user hasn't set a custom threshold)
FALLBACK_CPU_THRESHOLD = 90.0
FALLBACK_RAM_THRESHOLD = 95.0
FALLBACK_DISK_THRESHOLD = 85.0

# ===== Threshold Alerts (moved to top) =====

st.markdown("## ⚠️ Threshold Alerts")

raw_cpu = float(st.session_state.get("cpu_threshold_pct", DEFAULT_CPU_THRESHOLD))
raw_ram = float(st.session_state.get("ram_threshold_pct", DEFAULT_RAM_THRESHOLD))
raw_disk = float(st.session_state.get("disk_threshold_pct", DEFAULT_DISK_THRESHOLD))

# Use custom threshold if set (> 0), otherwise fall back to hardcoded defaults
cpu_threshold_val = raw_cpu if raw_cpu > 0 else FALLBACK_CPU_THRESHOLD
ram_threshold_val = raw_ram if raw_ram > 0 else FALLBACK_RAM_THRESHOLD
disk_threshold_val = raw_disk if raw_disk > 0 else FALLBACK_DISK_THRESHOLD

if not metrics_df.empty:
    cpu_val = metrics_df["cpu_pct"].dropna()
    ram_val = metrics_df["ram_pct"].dropna()
    disk_val = metrics_df["disk_pct"].dropna()
    lat_val = metrics_df["net_latency_ms"].dropna()

    cpu_breaches = int((cpu_val > cpu_threshold_val).sum())
    ram_breaches = int((ram_val > ram_threshold_val).sum())
    disk_breaches = int((disk_val > disk_threshold_val).sum())
    latency_breaches = int((lat_val > 120).sum())
else:
    cpu_breaches = ram_breaches = disk_breaches = latency_breaches = 0

breaches_summary_df = pd.DataFrame({
    "Resource Metric": ["CPU", "RAM", "Disk", "Network Latency"],
    "Breach Threshold": [
        f"> {cpu_threshold_val:g}%",
        f"> {ram_threshold_val:g}%",
        f"> {disk_threshold_val:g}%",
        "> 120 ms",
    ],
    "Total Breaches": [cpu_breaches, ram_breaches, disk_breaches, latency_breaches],
})

st.dataframe(
    breaches_summary_df,
    use_container_width=True,
    hide_index=True,
)

st.divider()

# ===== ROW 0 — Summary Pie Charts =====

st.markdown("## KPI Summary")

p1, p2, p3, p4 = st.columns(4, gap="small")

with p1:
    st.subheader("💻 CPU")
    st.plotly_chart(
        make_cpu_summary_pie(metrics_df),
        use_container_width=True, config={"scrollZoom": True},
    )

with p2:
    st.subheader("🧠 RAM")
    st.plotly_chart(
        make_ram_summary_pie(metrics_df),
        use_container_width=True, config={"scrollZoom": True},
    )

with p3:
    st.subheader("💾 Disk")
    st.plotly_chart(
        make_disk_summary_pie(metrics_df),
        use_container_width=True, config={"scrollZoom": True},
    )

with p4:
    st.subheader("📶 Latency")
    st.plotly_chart(
        make_latency_summary_pie(metrics_df),
        use_container_width=True, config={"scrollZoom": True},
    )

st.divider()

# ===== ROW 1 — CPU · RAM · Disk =====

st.markdown("## KPI Trends")

chart_h = 420

c1, c2, c3 = st.columns(3, gap="small")

with c1:
    st.subheader("💻 CPU Usage")
    cpu_filter_col, cpu_reset_col = st.columns([4, 1])
    with cpu_filter_col:
        cpu_threshold = st.number_input(
            "CPU breach threshold (%)",
            min_value=0.0, max_value=100.0, step=1.0, format="%.1f",
            key="cpu_threshold_pct",
        )
    with cpu_reset_col:
        st.write("")
        st.button(
            "Reset", key="reset_cpu_threshold",
            on_click=lambda: st.session_state.update(cpu_threshold_pct=DEFAULT_CPU_THRESHOLD),
        )

    st.plotly_chart(
        make_metric_chart(metrics_df, "cpu_pct", "CPU", chart_h,
                          selected_label=selected_label, y_range=[0, 100],
                          breach_threshold=cpu_threshold),
        use_container_width=False, config={"scrollZoom": True},
    )

with c2:
    st.subheader("🧠 RAM Usage")
    ram_filter_col, ram_reset_col = st.columns([4, 1])
    with ram_filter_col:
        ram_threshold = st.number_input(
            "RAM breach threshold (%)",
            min_value=0.0, max_value=100.0, step=1.0, format="%.1f",
            key="ram_threshold_pct",
        )
    with ram_reset_col:
        st.write("")
        st.button(
            "Reset", key="reset_ram_threshold",
            on_click=lambda: st.session_state.update(ram_threshold_pct=DEFAULT_RAM_THRESHOLD),
        )

    st.plotly_chart(
        make_metric_chart(metrics_df, "ram_pct", "RAM", chart_h,
                          selected_label=selected_label, y_range=[0, 100],
                          breach_threshold=ram_threshold),
        use_container_width=False, config={"scrollZoom": True},
    )

with c3:
    st.subheader("💾 Disk Usage")
    disk_filter_col, disk_reset_col = st.columns([4, 1])
    with disk_filter_col:
        disk_threshold = st.number_input(
            "Disk breach threshold (%)",
            min_value=0.0, max_value=100.0, step=1.0, format="%.1f",
            key="disk_threshold_pct",
        )
    with disk_reset_col:
        st.write("")
        st.button(
            "Reset", key="reset_disk_threshold",
            on_click=lambda: st.session_state.update(disk_threshold_pct=DEFAULT_DISK_THRESHOLD),
        )

    st.plotly_chart(
        make_metric_chart(metrics_df, "disk_pct", "Disk", chart_h,
                          selected_label=selected_label, y_range=[0, 100],
                          breach_threshold=disk_threshold),
        use_container_width=False, config={"scrollZoom": True},
    )

st.divider()

# ===== ROW 2 — Latency · App Metrics =====

la1, la2 = st.columns(2, gap="medium")

with la1:
    st.subheader("📶 Latency (Net & Disk)")
    st.plotly_chart(
        make_latency_chart(metrics_df, chart_h, selected_label=selected_label),
        use_container_width=False, config={"scrollZoom": True},
    )

with la2:
    st.subheader("🧩 App Metrics")

    app_summary_df = build_app_metrics_summary(app_metrics_df)

    if app_summary_df.empty:
        st.info("No app metric data available for the selected filters.")
    else:
        app_table_event = st.dataframe(
            app_summary_df[["App Name", "Up %", "Down %"]],
            use_container_width=True,
            hide_index=True,
            selection_mode="single-row",
            on_select="rerun",
            column_config={
                "App Name": st.column_config.TextColumn("App Name"),
                "Up %": st.column_config.NumberColumn("Up %", format="%.2f%%"),
                "Down %": st.column_config.NumberColumn("Down %", format="%.2f%%"),
            },
        )

        selected_rows = app_table_event.selection.rows if app_table_event.selection else []

        if selected_rows:
            selected_idx = selected_rows[0]
            selected_app_name = app_summary_df.iloc[selected_idx]["App Name"]
            selected_failure_count = int(app_summary_df.iloc[selected_idx]["Failure Count"])

            if selected_failure_count > 0:
                failure_rows = app_metrics_df[
                    (app_metrics_df["app_name"] == selected_app_name)
                    & (app_metrics_df["status"].isin(["stopped", "error", "restarting"]))
                ].copy()

                failure_rows = failure_rows.sort_values("ts", ascending=False)

                @st.dialog(f"Failure Details — {selected_app_name}")
                def show_failure_details():
                    st.caption(
                        "Detailed non-running app metric samples for the selected app."
                    )

                    display_cols = [
                        "ts",
                        "app_name",
                        "status",
                        "cpu_pct",
                        "rss_memory_mb",
                        "process_count",
                        "thread_count",
                        "listening_sockets",
                        "label",
                        "hostname",
                        "ip_address",
                    ]

                    existing_cols = [col for col in display_cols if col in failure_rows.columns]

                    st.dataframe(
                        failure_rows[existing_cols],
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "ts": st.column_config.DatetimeColumn("Timestamp"),
                            "app_name": st.column_config.TextColumn("App Name"),
                            "status": st.column_config.TextColumn("Status"),
                            "cpu_pct": st.column_config.NumberColumn("CPU %", format="%.2f%%"),
                            "rss_memory_mb": st.column_config.NumberColumn("RSS Memory (MB)", format="%.2f"),
                            "process_count": st.column_config.NumberColumn("Processes"),
                            "thread_count": st.column_config.NumberColumn("Threads"),
                            "listening_sockets": st.column_config.NumberColumn("Listening Sockets"),
                            "label": st.column_config.TextColumn("Machine"),
                            "hostname": st.column_config.TextColumn("Hostname"),
                            "ip_address": st.column_config.TextColumn("IP Address"),
                        },
                    )

                show_failure_details()
            else:
                st.success(f"No failures found for {selected_app_name}.")

st.divider()

# ---- Data tables ----
with st.expander("📋 Latest metric sample per server"):
    if not metrics_df.empty:
        latest_idx = metrics_df.sort_values("ts").groupby("server_id")["ts"].idxmax()
        latest = metrics_df.loc[latest_idx, [
            "server_id", "label", "ts", "cpu_pct", "ram_pct", "disk_pct", "cpu_temp",
            "net_latency_ms", "disk_latency_ms",
        ]].sort_values("label")
        st.dataframe(
            latest, use_container_width=True, hide_index=True,
            column_config={
                "cpu_pct": st.column_config.NumberColumn("CPU %", format="%.2f%%"),
                "ram_pct": st.column_config.NumberColumn("RAM %", format="%.2f%%"),
                "disk_pct": st.column_config.NumberColumn("Disk %", format="%.2f%%"),
                "cpu_temp": st.column_config.NumberColumn("CPU Temp (°C)", format="%.2f"),
                "net_latency_ms": st.column_config.NumberColumn("Net Lat (ms)", format="%.2f"),
                "disk_latency_ms": st.column_config.NumberColumn("Disk Lat (ms)", format="%.2f"),
                "ts": st.column_config.DatetimeColumn("Timestamp"),
                "label": st.column_config.TextColumn("Machine"),
            },
        )
    else:
        st.info("No metric data available.")

with st.expander("📄 Raw threshold‑breach events"):
    if not events_df.empty:
        st.dataframe(
            events_df[["ts", "server_id", "label", "severity", "metric", "value", "threshold", "message"]],
            use_container_width=True, hide_index=True,
        )
    else:
        st.info("No threshold‑breach events found.")

with st.expander("🔍 Raw metric samples"):
    if not metrics_df.empty:
        st.dataframe(metrics_df, use_container_width=True, hide_index=True)
    else:
        st.info("No metric samples found.")

with st.expander("🧩 Raw app metric samples"):
    if not app_metrics_df.empty:
        st.dataframe(app_metrics_df, use_container_width=True, hide_index=True)
    else:
        st.info("No app metric samples found.")
