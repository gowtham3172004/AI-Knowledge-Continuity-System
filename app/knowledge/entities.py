"""Deterministic entity + relationship extraction (people, teams, technologies, systems).

Relationships are only emitted from explicit lexical patterns ("X instead of Y", "migrated from X to Y",
"X depends on Y") — there is no guessing and no co-occurrence graph.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

TECH_LEXICON = {
    "Redis", "RabbitMQ", "Kafka", "PostgreSQL", "Postgres", "MySQL", "MongoDB", "SQLite", "Elasticsearch",
    "Qdrant", "FAISS", "Pinecone", "Docker", "Kubernetes", "Terraform", "Ansible", "Jenkins", "GitHub Actions",
    "FastAPI", "Flask", "Django", "React", "Vue", "Angular", "Node.js", "Express", "Spring", "GraphQL", "gRPC",
    "Python", "Java", "Go", "Rust", "TypeScript", "JavaScript", "AWS", "Azure", "GCP", "Supabase", "Neon",
    "Render", "Vercel", "Railway", "Nginx", "Prometheus", "Grafana", "Sentry", "Celery", "Airflow", "Spark",
    "Snowflake", "BigQuery", "DuckDB", "Pandas", "LangChain", "LangGraph", "Streamlit", "NiceGUI", "OpenAI",
    "Gemini", "Groq", "Ollama", "JWT", "OAuth", "Okta", "Auth0", "Stripe", "Salesforce", "Jira", "Confluence",
    "Slack", "S3", "Lambda", "Cassandra", "DynamoDB", "Oracle", "SQL Server", "Memcached",
}
_TECH_RE = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(sorted(map(re.escape, TECH_LEXICON), key=len, reverse=True))
                      + r")(?![A-Za-z0-9_])")
_PERSON_LABEL = re.compile(
    r"^\s*(?:employee|author|owner|decided by|deciders?|reviewer|lead|manager|contact|name)\s*:\s*(?P<v>[A-Z][\w.'\-]+(?:\s+[A-Z][\w.'\-]+){1,3})\s*$",
    re.I | re.M)
_TEAM_LABEL = re.compile(r"^\s*(?:team|department|owner team)\s*:\s*(?P<v>[A-Z][\w &/\-]{2,60})\s*$", re.I | re.M)
_PROJECT = re.compile(r"\b(Project\s+[A-Z][A-Za-z0-9]*)\b")

_REL_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [  # (regex, relation, direction)
    (re.compile(r"(?P<a>{t})\s+(?:was\s+(?:chosen|selected|adopted)\s+)?(?:instead of|over|rather than)\s+(?P<b>{t})"), "chosen_over", "ab"),
    (re.compile(r"(?:migrat\w+|mov\w+|switch\w*)\s+from\s+(?P<b>{t})\s+to\s+(?P<a>{t})"), "replaced", "ab"),
    (re.compile(r"(?P<a>{t})\s+(?:depends on|relies on|requires|is built on)\s+(?P<b>{t})"), "depends_on", "ab"),
    (re.compile(r"(?P<a>{t})\s+(?:uses|is using|integrates with|connects to)\s+(?P<b>{t})"), "uses", "ab"),
]
_T = _TECH_RE.pattern


@dataclass(frozen=True)
class ExtractedEntity:
    name: str
    type: str


@dataclass(frozen=True)
class ExtractedRelation:
    source: str
    target: str
    relation: str
    evidence: str


def extract_entities(text: str) -> list[ExtractedEntity]:
    found: dict[tuple[str, str], ExtractedEntity] = {}

    def add(name: str, typ: str) -> None:
        key = (name.lower(), typ)
        found.setdefault(key, ExtractedEntity(name.strip(), typ))

    for m in _TECH_RE.finditer(text):
        add("PostgreSQL" if m.group(1) == "Postgres" else m.group(1), "technology")
    for m in _PERSON_LABEL.finditer(text):
        v = m.group("v").strip()
        # role words ("Senior Backend Engineer") are not people
        if not re.search(r"\b(engineer|developer|manager|lead|team|analyst|architect|devops|head)\b", v, re.I):
            add(v, "person")
    for m in _TEAM_LABEL.finditer(text):
        add(m.group("v").strip(), "team")
    for m in _PROJECT.finditer(text):
        add(m.group(1), "project")
    return list(found.values())


def extract_relations(text: str) -> list[ExtractedRelation]:
    out: list[ExtractedRelation] = []
    seen: set[tuple[str, str, str]] = set()
    flat = " ".join(text.split())
    for sentence in re.split(r"(?<=[.!?])\s+", flat):
        for pat, relation, _ in _REL_PATTERNS:
            rx = re.compile(pat.pattern.replace("{t}", _T))
            for m in rx.finditer(sentence):
                a = "PostgreSQL" if m.group("a") == "Postgres" else m.group("a")
                b = "PostgreSQL" if m.group("b") == "Postgres" else m.group("b")
                key = (a, b, relation)
                if a != b and key not in seen:
                    seen.add(key)
                    out.append(ExtractedRelation(a, b, relation, sentence[:300]))
    return out
