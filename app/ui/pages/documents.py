"""Document management: upload, ingestion status, preview, download, delete."""
from __future__ import annotations

from pathlib import Path

from nicegui import events, ui

from app.ingestion.pipeline import IngestionService
from app.core.errors import AppError
from app.database import session_scope
from app.security.rbac import Perm, has_permission
from app.security.uploads import ALLOWED_EXTS, TABULAR_EXTS
from app.services.datasets import DatasetService
from app.services.documents import DocumentService
from app.ui.state import acall, call, current_principal, fmt_dt, fmt_size, notify_error, submit_ingestion, svc
from app.ui.theme import card, empty_state, frame, ktype_chip, page_title

STATUS_STYLE = {"indexed": ("positive", "check_circle"), "queued": ("grey", "schedule"),
                "processing": ("info", "sync"), "failed": ("negative", "error"), "superseded": ("grey", "history")}


def register() -> None:
    @ui.page("/documents")
    async def documents() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        ds = DocumentService(s)
        can_upload = has_permission(p.role, Perm.CONTRIBUTE)
        with frame("Documents", "documents", p):
            page_title("Documents", "Upload organizational knowledge. Files are validated, de-duplicated, versioned and indexed.")
            if can_upload:
                with card("Upload"):
                    async def on_upload(e: events.UploadEventArguments) -> None:
                        name = e.file.name
                        data = await e.file.read()
                        ext = Path(name).suffix.lower()
                        try:
                            if ext in TABULAR_EXTS:
                                sets = await call(DatasetService(s).upload, p, name, data)
                                if sets:
                                    ui.notify(f"{name}: added {len(sets)} dataset(s) to Data analysis", type="positive")
                                return
                            ing = IngestionService(s)

                            def register_it():
                                with session_scope() as db:
                                    return ing.register_upload(db, p, name, data, department=dept.value or None).id
                            doc_id = await call(register_it)
                            if doc_id:
                                submit_ingestion(doc_id)
                                ui.notify(f"{name}: queued for indexing", type="positive")
                        except AppError as exc:
                            notify_error(exc)
                        await refresh()

                    ui.upload(on_upload=on_upload, multiple=True, auto_upload=True,
                              max_file_size=s.settings.max_upload_bytes,
                              on_rejected=lambda _: ui.notify("File rejected (too large?)", type="warning")).props(
                        f'accept="{",".join(sorted(ALLOWED_EXTS))}" flat bordered').classes("w-full").mark("doc-upload")
                    with ui.row().classes("items-center gap-3"):
                        dept = ui.input("Department (optional)").props("outlined dense").classes("w-64")
                        ui.label(f"PDF, DOCX, MD, TXT, HTML, JSON, YAML, CSV, XLSX · max {s.settings.MAX_UPLOAD_MB} MB per file. "
                                 "Spreadsheets are routed to Data analysis.").classes("text-xs text-slate-500")
            with card():
                with ui.row().classes("items-center gap-3 w-full"):
                    search = ui.input(placeholder="Search by name…").props("outlined dense clearable").classes("w-64")
                    ktype = ui.select({"": "All types", "decision": "Decision", "tacit": "Tacit", "explicit": "Explicit"},
                                      value="").props("outlined dense").classes("w-40")
                    status = ui.select({"": "Any status", "indexed": "Indexed", "queued": "Queued", "processing": "Processing",
                                        "failed": "Failed"}, value="").props("outlined dense").classes("w-40")
                    history = ui.checkbox("Show old versions")
                    ui.space()
                    ui.button(icon="refresh", on_click=lambda: refresh()).props("flat round dense").tooltip("Refresh")
                table_box = ui.column().classes("w-full")

            async def refresh() -> None:
                rows = await call(ds.list, p, search=search.value or None, status=status.value or None,
                                  knowledge_type=ktype.value or None, include_history=history.value)
                table_box.clear()
                with table_box:
                    if not rows:
                        empty_state("folder_open", "No documents match", "Upload a file above or adjust the filters.")
                        return
                    cols = [{"name": "name", "label": "Name", "field": "name", "align": "left", "sortable": True},
                            {"name": "ktype", "label": "Type", "field": "ktype", "align": "left", "sortable": True},
                            {"name": "status", "label": "Status", "field": "status", "align": "left", "sortable": True},
                            {"name": "version", "label": "Ver.", "field": "version", "align": "left"},
                            {"name": "chunks", "label": "Chunks", "field": "chunks", "align": "right", "sortable": True},
                            {"name": "size", "label": "Size", "field": "size", "align": "right"},
                            {"name": "uploaded", "label": "Uploaded", "field": "uploaded", "align": "left", "sortable": True},
                            {"name": "actions", "label": "", "field": "actions"}]
                    data = [{"id": d.id, "name": d.original_name, "ktype": d.knowledge_type or "—", "status": d.status,
                             "version": d.version, "chunks": d.chunk_count, "size": fmt_size(d.size_bytes),
                             "uploaded": fmt_dt(d.uploaded_at), "error": d.error, "flags": d.injection_flags or []} for d in rows]
                    t = ui.table(columns=cols, rows=data, row_key="id", pagination={"rowsPerPage": 10}).classes("w-full").props("flat dense")
                    t.add_slot("body-cell-status", '''
                        <q-td :props="props">
                          <q-badge :color="{indexed:'positive',queued:'grey',processing:'info',failed:'negative',superseded:'grey'}[props.row.status]"
                                   :label="props.row.status"/>
                          <q-tooltip v-if="props.row.error">{{ props.row.error }}</q-tooltip>
                          <q-icon v-if="props.row.flags.length" name="warning" color="warning" class="q-ml-xs">
                            <q-tooltip>Instruction-like text detected: {{ props.row.flags.join(', ') }}</q-tooltip></q-icon>
                        </q-td>''')
                    t.add_slot("body-cell-actions", '''
                        <q-td :props="props" class="text-right">
                          <q-btn flat round dense icon="visibility" @click="() => $parent.$emit('preview', props.row.id)"><q-tooltip>Preview</q-tooltip></q-btn>
                          <q-btn flat round dense icon="download" @click="() => $parent.$emit('download', props.row.id)"><q-tooltip>Download</q-tooltip></q-btn>
                          <q-btn flat round dense icon="delete_outline" color="negative" @click="() => $parent.$emit('remove', props.row.id)"><q-tooltip>Delete</q-tooltip></q-btn>
                        </q-td>''')
                    t.on("preview", lambda e: preview(e.args))
                    t.on("download", lambda e: download(e.args))
                    t.on("remove", lambda e: confirm_delete(e.args))
                if any(r.status in ("queued", "processing") for r in rows):
                    ui.timer(2.0, refresh, once=True)  # poll while ingestion is running

            async def preview(doc_id: str) -> None:
                pv = await call(ds.preview, p, doc_id)
                if not pv:
                    return
                d = pv["document"]
                with ui.dialog() as dlg, ui.card().classes("w-[860px] max-w-full"):
                    with ui.row().classes("items-center justify-between w-full"):
                        with ui.column().classes("gap-0"):
                            ui.label(d.original_name).classes("text-lg font-semibold")
                            ui.label(f"Version {d.version} · {d.chunk_count} chunks · {fmt_size(d.size_bytes)}").classes("text-xs text-slate-500")
                        ktype_chip(d.knowledge_type)
                    with ui.tabs().classes("w-full") as tabs:
                        t1 = ui.tab("Content")
                        t2 = ui.tab(f"Extracted knowledge ({len(pv['knowledge_items'])})")
                        t3 = ui.tab("Details")
                    with ui.tab_panels(tabs, value=t1).classes("w-full"):
                        with ui.tab_panel(t1):
                            with ui.scroll_area().classes("h-96"):
                                for c in pv["chunks"]:
                                    meta = " · ".join(x for x in [f"page {c['page']}" if c["page"] else "", c["section"] or ""] if x)
                                    if meta:
                                        ui.label(meta).classes("text-xs text-slate-400")
                                    ui.label(c["text"]).classes("whitespace-pre-wrap text-sm mb-3")
                        with ui.tab_panel(t2):
                            with ui.scroll_area().classes("h-96"):
                                if not pv["knowledge_items"]:
                                    empty_state("lightbulb", "Nothing extracted", "No lessons or decisions were detected in this file.")
                                for it in pv["knowledge_items"]:
                                    with ui.row().classes("items-start gap-2 mb-2 no-wrap"):
                                        ui.badge(it["kind"].replace("_", " "), color="teal")
                                        ui.badge(it["origin"].replace("_", " "), color="grey").props("outline")
                                        ui.label(it["statement"]).classes("text-sm")
                        with ui.tab_panel(t3):
                            sig = d.classification_signals or {}
                            for k, v in [("Status", d.status), ("Knowledge type", d.knowledge_type), ("SHA-256", d.sha256),
                                         ("Document date", fmt_dt(d.source_date)), ("Uploaded", fmt_dt(d.uploaded_at)),
                                         ("Classification signals", ", ".join(sig.get("signals", [])) or "—"),
                                         ("Injection flags", ", ".join(d.injection_flags or []) or "none")]:
                                with ui.row().classes("gap-2 text-sm"):
                                    ui.label(k + ":").classes("text-slate-500 w-44")
                                    ui.label(str(v)).classes("break-all")
                    ui.button("Close", on_click=dlg.close).props("flat no-caps")
                dlg.open()

            async def download(doc_id: str) -> None:
                res = await call(ds.download, p, doc_id)
                if res:
                    ui.download(res[1], res[0])

            def confirm_delete(doc_id: str) -> None:
                with ui.dialog() as dlg, ui.card():
                    ui.label("Delete this document and all of its versions?").classes("font-semibold")
                    ui.label("Its vectors, extracted knowledge and stored file are removed. This cannot be undone.").classes("text-sm text-slate-500")
                    with ui.row().classes("justify-end w-full"):
                        ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                        async def go() -> None:
                            dlg.close()
                            await acall(IngestionService(s).delete_document(p, doc_id))
                            ui.notify("Document deleted", type="positive")
                            await refresh()
                        ui.button("Delete", on_click=go).props("unelevated no-caps color=negative")
                dlg.open()

            for el in (search, ktype, status, history):
                el.on_value_change(lambda _: refresh())
            await refresh()
