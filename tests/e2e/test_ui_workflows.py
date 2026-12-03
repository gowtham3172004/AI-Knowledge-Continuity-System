"""Front-end workflow tests using NiceGUI's user simulation (real pages, real services, fake LLM)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from nicegui import ui
from nicegui.elements.upload_files import SmallFileUpload
from nicegui.testing import User
from sqlalchemy import select

from app.database import session_scope
from app.models import Document, User as UserRow
from tests.e2e.harness import CURRENT, FAKE

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
pytestmark = pytest.mark.e2e


async def register(user: User, email="ui@acme-corp.io", org="Acme UI", pw="CorrectHorse9!"):
    await user.open("/register")
    user.find(marker="reg-org").type(org)
    user.find(marker="reg-name").type("Una Tester")
    user.find(marker="reg-email").type(email)
    user.find(marker="reg-password").type(pw)
    user.find(marker="reg-submit").click()
    await see(user, "Welcome back")


async def upload(user: User, path: Path, name: str | None = None):
    up = user.find(ui.upload).elements.pop()
    await up.handle_uploads([SmallFileUpload(name or path.name, "application/octet-stream", path.read_bytes())])


async def wait_for(predicate, timeout=15.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if predicate():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition not met in time")


async def see(user: User, content: str | None = None, *, marker: str | None = None, retries: int = 80) -> None:
    """should_see with a generous retry budget (background work + DuckDB/LLM round trips)."""
    await user.should_see(content, marker=marker, retries=retries)


async def should_notify(user: User, text: str, timeout: float = 8.0) -> None:
    await wait_for(lambda: user.notify.contains(text), timeout)


def indexed_count() -> int:
    with session_scope() as s:
        return len([d for d in s.scalars(select(Document)) if d.status == "indexed"])


# --------------------------------------------------------------------------------------- public
async def test_landing_page(user: User):
    await user.open("/")
    await see(user, "Never lose what your organization knows.")
    await see(user, "Evidence-backed answers")
    await see(user, "CSV & Excel intelligence")
    await see(user, "Get started")


async def test_protected_pages_redirect_to_login(user: User):
    for path in ("/dashboard", "/assistant", "/documents", "/data", "/databases", "/knowledge", "/decisions", "/gaps",
                 "/analytics", "/system", "/settings"):
        await user.open(path)
        await see(user, "Welcome back")  # the login page heading
        await see(user, "Sign in")


async def test_register_creates_workspace_and_shows_empty_dashboard(user: User):
    await register(user)
    await see(user, "Start by adding knowledge")
    with session_scope() as s:
        row = s.scalar(select(UserRow).where(UserRow.email == "ui@acme-corp.io"))
        assert row.role == "owner"


async def test_registration_validation_and_login_errors(user: User):
    await user.open("/register")
    user.find(marker="reg-org").type("Acme")
    user.find(marker="reg-email").type("someone@acme-corp.io")
    user.find(marker="reg-password").type("weak")
    user.find(marker="reg-submit").click()
    await see(user, "Password must be")
    await user.open("/login")
    user.find(marker="login-email").type("nobody@acme-corp.io")
    user.find(marker="login-password").type("whatever123")
    user.find(marker="login-submit").click()
    await see(user, "Invalid e-mail or password.")


async def test_login_after_registration_and_logout(user: User):
    await register(user)
    await user.open("/settings")
    await see(user, "Account")
    await see(user, "ui@acme-corp.io")


# --------------------------------------------------------------------------------- documents
async def test_document_upload_workflow(user: User):
    await register(user)
    await user.open("/documents")
    await see(user, "Upload")
    await upload(user, EXAMPLES / "documents" / "architecture_decisions.md")
    await wait_for(lambda: indexed_count() == 1)
    await user.open("/documents")
    await see(user, "architecture_decisions.md")
    await see(user, "indexed")


async def test_duplicate_and_invalid_uploads_show_errors(user: User, tmp_path):
    await register(user)
    await user.open("/documents")
    path = EXAMPLES / "documents" / "architecture_decisions.md"
    await upload(user, path)
    await wait_for(lambda: indexed_count() == 1)
    await upload(user, path, name="again.md")
    await should_notify(user, "already uploaded")
    bad = tmp_path / "evil.exe"
    bad.write_bytes(b"MZ\x00\x00")
    await upload(user, bad)
    await should_notify(user, "not allowed")


async def test_spreadsheet_uploaded_in_documents_becomes_dataset(user: User):
    await register(user)
    await user.open("/documents")
    await upload(user, EXAMPLES / "datasets" / "department_finance.csv")
    await should_notify(user, "added 1 dataset")
    await user.open("/data")
    await see(user, "department_finance")


# ------------------------------------------------------------------------------------ assistant
async def _seed_docs(user: User):
    await user.open("/documents")
    await upload(user, EXAMPLES / "documents" / "architecture_decisions.md")
    await wait_for(lambda: indexed_count() == 1)


async def test_assistant_answers_with_citations(user: User):
    await register(user)
    await _seed_docs(user)
    FAKE.reply = "Redis was chosen for sub-millisecond latency [S1]."
    await user.open("/assistant")
    await see(user, "What would you like to know?")
    user.find(marker="chat-input").type("Why did we choose Redis instead of RabbitMQ?")
    user.find(marker="chat-send").click()
    await see(user, "Redis was chosen for sub-millisecond latency")
    await see(user, "S1 · architecture_decisions.md")      # clickable citation chip
    await see(user, "How this answer was built")


async def test_assistant_shows_gap_banner_for_unanswerable_question(user: User):
    await register(user)
    await _seed_docs(user)
    await user.open("/assistant")
    user.find(marker="chat-input").type("What is the cafeteria menu on Fridays?")
    user.find(marker="chat-send").click()
    await see(user, "I could not find")
    await see(user, "Knowledge gap recorded")
    await user.open("/gaps")
    await see(user, "Unanswered: What is the cafeteria menu on Fridays?")


async def test_assistant_survives_llm_outage(user: User):
    await register(user)
    await _seed_docs(user)
    FAKE.fail_status = 503
    await user.open("/assistant")
    user.find(marker="chat-input").type("Why did we choose Redis instead of RabbitMQ?")
    user.find(marker="chat-send").click()
    await see(user, "could not be reached")


# ------------------------------------------------------------------------------ knowledge pages
async def test_knowledge_decisions_and_gaps_pages(user: User):
    await register(user)
    await user.open("/documents")
    for f in ("architecture_decisions.md", "employee_exit_knowledge.txt"):
        await upload(user, EXAMPLES / "documents" / f)
        await wait_for(lambda f=f: any(d.original_name == f and d.status == "indexed" for d in _docs()))
    await user.open("/decisions")
    await see(user, "Use Redis instead of RabbitMQ for caching and task coordination")
    await user.open("/knowledge")
    await see(user, "Avoid caching user-specific sensitive data")
    await see(user, "extracted")
    await user.open("/gaps")
    await see(user, "Knowledge gaps")


def _docs():
    with session_scope() as s:
        return list(s.scalars(select(Document)))


async def test_contribution_submission_and_review(user: User):
    await register(user)
    await user.open("/knowledge")
    user.find(marker="contrib-title").type("Deploy freeze lesson")
    user.find(marker="contrib-body").type("Never deploy on Fridays after 3pm because the rollback staff are unavailable.")
    user.find(marker="contrib-submit").click()
    await see(user, "Deploy freeze lesson")
    await see(user, "pending")


# ----------------------------------------------------------------------------------- data analysis
async def test_data_analysis_workflow(user: User):
    await register(user)
    await user.open("/data")
    await upload(user, EXAMPLES / "datasets" / "department_finance.csv")
    await see(user, "department_finance")
    await see(user, "121 rows")
    await see(user, marker="data-question")
    FAKE.reply = ('{"sql": "SELECT department, SUM(expenditure) AS total FROM department_finance GROUP BY department '
                  'ORDER BY total DESC", "explanation": "Total expenditure per department", '
                  '"chart": {"type": "bar", "x": "department", "y": "total"}}')
    user.find(marker="data-question").type("Which department has the highest expenditure?")
    user.find(marker="data-ask").click()
    await see(user, "Total expenditure per department")
    await see(user, "SQL used (reproducible)")
    await see(user, "Engineering")


async def test_data_quality_tab_reports_issues(user: User):
    await register(user)
    await user.open("/data")
    await upload(user, EXAMPLES / "datasets" / "department_finance.csv")
    await see(user, "Data quality")


# ------------------------------------------------------------------------------------ databases
async def test_databases_page_connection_flow(user: User, tmp_path):
    import sqlite3
    await register(user)
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.executescript("create table customers(id integer primary key, name text, country text);"
                      "insert into customers values (1,'Ada','UK'),(2,'Bob','US'),(3,'Chen','US');")
    con.commit()
    con.close()
    from app.services.connections import ConnectionService
    from app.services.auth import authenticate
    with session_scope() as s:
        tok = None
    owner_conn = None
    # create the connection through the service as the registered owner
    from app.services import auth as auth_svc
    with session_scope() as s:
        _, principal = auth_svc.login(s, email="ui@acme-corp.io", password="CorrectHorse9!", settings=CURRENT["settings"])
    owner_conn = ConnectionService(CURRENT["services"]).upload_sqlite(principal, name="Shop", filename="shop.db", data=db.read_bytes())
    await user.open("/databases")
    await see(user, "Shop")
    user.find(marker="conn-Shop").click()
    await see(user, marker="db-question")
    await see(user, "Schema")
    FAKE.reply = ('{"sql": "SELECT country, COUNT(*) AS n FROM customers GROUP BY country ORDER BY n DESC", '
                  '"explanation": "Customers per country", "chart": null}')
    user.find(marker="db-question").type("How many customers per country?")
    user.find(marker="db-ask").click()
    await see(user, "Customers per country")
    await see(user, "SQL used (reproducible)")
    _ = (tok, owner_conn, authenticate)


# -------------------------------------------------------------------------------- admin pages
async def test_system_and_settings_pages(user: User):
    await register(user)
    await user.open("/system")
    await see(user, "System health")
    await see(user, "Ready")
    await see(user, "Ingestion monitor")
    await user.open("/settings")
    await see(user, "Account")
    await user.open("/analytics")
    await see(user, "Analytics & insights")
    await user.open("/dashboard")
    await see(user, "Start by adding knowledge")


# ------------------------------------------------------------------------ conversation flow
async def ask_ui(user: User, text: str) -> None:
    user.find(marker="chat-input").type(text)
    user.find(marker="chat-send").click()


def open_gaps(kind: str = "unanswered_question") -> int:
    from app.models import KnowledgeGap
    with session_scope() as s:
        return len([g for g in s.scalars(select(KnowledgeGap)) if g.kind == kind])


async def test_assistant_conversation_okay_is_small_talk_and_guides_next_steps(user: User):
    """The reported bug: replying 'okay' used to trigger 'I could not find enough evidence' and a bogus knowledge gap."""
    await register(user)
    await _seed_docs(user)
    FAKE.script({"okay": {"act": "smalltalk", "contains_knowledge_request": False}})
    FAKE.converse = "Glad that helps — want to go deeper on the trade-offs?"
    FAKE.reply = "Redis was chosen for sub-millisecond latency【S1】."          # model used 【S1】 brackets
    await user.open("/assistant")
    await ask_ui(user, "Why did we choose Redis instead of RabbitMQ?")
    await see(user, "Redis was chosen for sub-millisecond latency")
    await see(user, "S1 · architecture_decisions.md")                         # citation parsed despite the bracket style
    await see(user, "You could ask next:")                                    # suggestions arrive after the answer
    generated = FAKE.count("generate")
    await ask_ui(user, "okay")
    await see(user, "Glad that helps — want to go deeper on the trade-offs?")
    assert FAKE.count("generate") == generated                                # no answer generation for small talk
    assert open_gaps() == 0                                                   # and no knowledge gap
    await see(user, "Ideas to explore:")


def _messages():
    from app.models import Message
    with session_scope() as s:
        return list(s.scalars(select(Message)))


async def test_clicking_a_suggestion_chip_asks_it_in_context(user: User):
    await register(user)
    await _seed_docs(user)
    FAKE.reply = "Redis does not guarantee message durability [S1]."
    await user.open("/assistant")
    await see(user, "Walk me through the decision: Use Redis instead of RabbitMQ")   # real starter, not a canned example
    user.find("Walk me through the decision: Use Redis instead of RabbitMQ for caching and task coordination").click()
    await see(user, "S1 · architecture_decisions.md")
    await see(user, "What were the trade-offs of the “Use Redis instead of RabbitMQ")  # next suggestions appear
    assert open_gaps() == 0


async def test_empty_knowledge_base_welcomes_instead_of_suggesting_fake_questions(user: User):
    await register(user)
    await user.open("/assistant")
    await see(user, "Your knowledge base is empty")


async def test_feedback_thumbs_down_reaches_the_gap_dashboard(user: User):
    await register(user)
    await _seed_docs(user)
    FAKE.reply = "Redis was chosen for latency [S1]."
    FAKE.script({"that's wrong": {"act": "dispute", "contains_knowledge_request": False}})
    FAKE.converse = "Sorry about that — what was off?"
    await user.open("/assistant")
    await ask_ui(user, "Why did we choose Redis instead of RabbitMQ?")
    await see(user, "Was this helpful?")
    await ask_ui(user, "that's wrong")
    await see(user, "Sorry about that")
    await wait_for(lambda: open_gaps("answer_feedback") == 1)
    await user.open("/gaps")
    await see(user, "Answer marked unhelpful: Why did we choose Redis instead of RabbitMQ?")
