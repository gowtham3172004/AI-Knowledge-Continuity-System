"""Dashboard and analytics pages."""
from __future__ import annotations

import plotly.graph_objects as go
from nicegui import app, ui

from app.charts_theme import apply_theme
from app.services.documents import DocumentService
from app.services.gaps import GapService
from app.services.knowledge import KnowledgeService
from app.ui.state import call, current_principal, svc
from app.ui.theme import card, empty_state, frame, page_title, stat_card

TYPE_COLORS = {"decision": "#4f46e5", "tacit": "#14b8a6", "explicit": "#64748b"}
SEV_COLORS = {"high": "#ef4444", "medium": "#f59e0b", "low": "#0ea5e9"}


def _dark() -> bool:
    return bool(app.storage.user.get("dark"))


def register() -> None:
    @ui.page("/dashboard")
    async def dashboard() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        with frame("Dashboard", "dashboard", p):
            page_title(f"Welcome back{', ' + p.full_name.split()[0] if p.full_name else ''}",
                       "A live view of your organization's preserved knowledge.")
            data = await call(KnowledgeService(s).dashboard, p)
            docs = await call(DocumentService(s).stats, p)
            gaps = await call(GapService(s).stats, p)
            fresh = await call(KnowledgeService(s).freshness, p)
            if data is None:
                return
            with ui.row().classes("w-full gap-3"):
                stat_card("Indexed documents", data["documents"], "description", on_click=lambda: ui.navigate.to("/documents"))
                stat_card("Tacit insights", data["tacit_items"], "lightbulb", color="teal", on_click=lambda: ui.navigate.to("/knowledge"))
                stat_card("Decisions", data["decisions"], "account_tree", color="indigo", on_click=lambda: ui.navigate.to("/decisions"))
                stat_card("Open gaps", sum(data["open_gaps"].values()), "troubleshoot", color="warning",
                          on_click=lambda: ui.navigate.to("/gaps"))
                stat_card("Questions (7 d)", data["questions_7d"], "forum", color="primary",
                          on_click=lambda: ui.navigate.to("/assistant"))
            if data["documents"] == 0 and data["datasets"] == 0:
                with card():
                    empty_state("cloud_upload", "Start by adding knowledge",
                                "Upload documents (PDF, DOCX, Markdown, text) or a spreadsheet to begin.",
                                ("Upload documents", lambda: ui.navigate.to("/documents")))
                return
            if data["failed_documents"]:
                with ui.row().classes("w-full p-3 rounded-lg bg-red-50 dark:bg-red-950 text-red-700 dark:text-red-300 items-center gap-2"):
                    ui.icon("error_outline")
                    ui.label(f"{data['failed_documents']} document(s) failed to process.")
                    ui.link("Review in System status", "/system")
            with ui.row().classes("w-full gap-4 items-stretch"):
                with card("Knowledge mix", subtitle="Indexed documents by type").classes("flex-1 min-w-[300px]"):
                    by_type = (docs or {}).get("by_type", {})
                    if by_type:
                        fig = go.Figure(go.Pie(labels=[k.title() for k in by_type], values=list(by_type.values()), hole=.55,
                                               marker=dict(colors=[TYPE_COLORS.get(k, "#94a3b8") for k in by_type])))
                        ui.plotly(apply_theme(fig, _dark())).classes("w-full h-64")
                    else:
                        empty_state("pie_chart", "No indexed documents yet")
                with card("Open knowledge gaps", subtitle="By severity").classes("flex-1 min-w-[300px]"):
                    by_sev = (gaps or {}).get("by_severity", {})
                    if by_sev:
                        order = [k for k in ("high", "medium", "low") if k in by_sev]
                        fig = go.Figure(go.Bar(x=[k.title() for k in order], y=[by_sev[k] for k in order],
                                               marker_color=[SEV_COLORS[k] for k in order]))
                        ui.plotly(apply_theme(fig, _dark())).classes("w-full h-64")
                    else:
                        empty_state("verified", "No open gaps", "Nice — nothing flagged right now.")
                with card("Content freshness", subtitle="Age of documents (document date, else upload date)").classes("flex-1 min-w-[300px]"):
                    b = (fresh or {}).get("buckets", {})
                    if sum(b.values()):
                        fig = go.Figure(go.Bar(x=list(b), y=list(b.values()),
                                               marker_color=["#10b981", "#f59e0b", "#f97316", "#ef4444"]))
                        ui.plotly(apply_theme(fig, _dark())).classes("w-full h-64")
                    else:
                        empty_state("schedule", "Nothing to show yet")
            with card("Quick actions"):
                with ui.row().classes("gap-2"):
                    ui.button("Ask a question", icon="psychology", on_click=lambda: ui.navigate.to("/assistant")).props("unelevated no-caps color=primary")
                    ui.button("Upload documents", icon="upload_file", on_click=lambda: ui.navigate.to("/documents")).props("outline no-caps")
                    ui.button("Analyze a spreadsheet", icon="table_chart", on_click=lambda: ui.navigate.to("/data")).props("outline no-caps")
                    ui.button("Share a lesson", icon="volunteer_activism", on_click=lambda: ui.navigate.to("/knowledge")).props("outline no-caps")

    @ui.page("/analytics")
    async def analytics() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        with frame("Analytics", "analytics", p):
            page_title("Analytics & insights", "Knowledge health, usage and exportable reports.",
                       actions=lambda: ui.button("Download report", icon="download", on_click=lambda: download_report()).props(
                           "unelevated no-caps color=primary"))
            km = KnowledgeService(s)

            async def download_report() -> None:
                md = await call(km.build_report, p)
                if md:
                    ui.download(md.encode("utf-8"), "knowledge-health-report.md", "text/markdown")

            data = await call(km.dashboard, p)
            fresh = await call(km.freshness, p)
            gaps = await call(GapService(s).stats, p)
            conns = await call(km.discover_connections, p)
            if data is None:
                return
            with ui.row().classes("w-full gap-3"):
                stat_card("Entities", data["entities"], "hub")
                stat_card("Datasets", data["datasets"], "table_chart")
                stat_card("Conversations", data["conversations"], "forum")
                stat_card("Pending contributions", data["pending_contributions"], "pending_actions", color="warning")
            with ui.row().classes("w-full gap-4 items-stretch"):
                with card("Gaps by type", subtitle="Open findings").classes("flex-1 min-w-[320px]"):
                    bk = (gaps or {}).get("by_kind", {})
                    if bk:
                        fig = go.Figure(go.Bar(y=[k.replace("_", " ") for k in bk], x=list(bk.values()), orientation="h",
                                               marker_color="#4f46e5"))
                        ui.plotly(apply_theme(fig, _dark())).classes("w-full h-72")
                    else:
                        empty_state("verified", "No open gaps")
                with card("Oldest documents", subtitle=f"Stale threshold: {(fresh or {}).get('stale_threshold_days')} days").classes("flex-1 min-w-[320px]"):
                    items = (fresh or {}).get("documents", [])[:8]
                    if items:
                        fig = go.Figure(go.Bar(y=[i["name"] for i in items][::-1], x=[i["age_days"] for i in items][::-1],
                                               orientation="h", marker_color=["#ef4444" if i["stale"] else "#10b981" for i in items][::-1]))
                        fig.update_xaxes(title="Age (days)")
                        ui.plotly(apply_theme(fig, _dark())).classes("w-full h-72")
                    else:
                        empty_state("schedule", "No indexed documents")
            with card("Cross-document connections", subtitle="Documents that share several entities (systems, people, technologies)"):
                if conns:
                    for c in conns[:12]:
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("link", size="xs", color="primary")
                            ui.label(f"{c['document_a']}  ↔  {c['document_b']}").classes("text-sm font-medium")
                            ui.label("shared: " + ", ".join(c["shared_entities"][:8])).classes("text-xs text-slate-500")
                else:
                    empty_state("link_off", "No connections found", "Connections appear when documents mention the same entities.")


