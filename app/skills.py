"""Skill extraction from offer text.

Tranche 1 ships a deterministic, offline keyword extractor. It sits behind
the :class:`SkillExtractor` protocol so an LLM-backed extractor can replace
it later (tranche 2) without changing the importer or the model.

Matching rules:
- Case-insensitive.
- Word-boundary aware: a skill only matches as a standalone token/phrase,
  so ``Java`` does not match inside ``JavaScript`` and ``SQL`` does not
  match inside ``MySQL``.
- Results are returned in vocabulary order (deterministic output).
"""

from __future__ import annotations

import re
from typing import Protocol

# Canonical skill name -> aliases that should map to it.
# Order matters: extract() returns skills in this order.
SKILL_VOCABULARY: dict[str, list[str]] = {
    "Python": ["Python"],
    "R": ["R"],
    "SQL": ["SQL"],
    "MySQL": ["MySQL"],
    "PostgreSQL": ["PostgreSQL", "Postgres"],
    "MongoDB": ["MongoDB"],
    "NoSQL": ["NoSQL"],
    "Machine Learning": ["Machine Learning", "apprentissage automatique"],
    "Deep Learning": ["Deep Learning"],
    "Data Engineering": ["Data Engineering"],
    "Data Analysis": ["Data Analysis", "Data Analytics", "analyse de données"],
    "RAG": ["RAG", "Retrieval-Augmented Generation", "Retrieval Augmented Generation"],
    "LLM": ["LLM", "Large Language Model", "grands modèles de langage"],
    "GenAI": ["GenAI", "Generative AI", "Generative Artificial Intelligence", "IA générative"],
    "NLP": ["NLP", "Natural Language Processing", "traitement du langage naturel"],
    "Computer Vision": ["Computer Vision", "vision par ordinateur"],
    "Transformers": ["Transformers", "Hugging Face", "BERT"],
    "PyTorch": ["PyTorch"],
    "TensorFlow": ["TensorFlow", "Keras"],
    "scikit-learn": ["scikit-learn", "sklearn"],
    "pandas": ["pandas"],
    "NumPy": ["NumPy"],
    "Power BI": ["Power BI", "Power Query"],
    "Tableau": ["Tableau"],
    "Excel": ["Excel"],
    "Spark": ["Apache Spark", "PySpark", "Spark"],
    "Hadoop": ["Hadoop", "HDFS"],
    "Kafka": ["Apache Kafka", "Kafka"],
    "Airflow": ["Apache Airflow", "Airflow"],
    "Elasticsearch": ["Elasticsearch"],
    "Docker": ["Docker"],
    "Kubernetes": ["Kubernetes", "K8s"],
    "CI/CD": ["CI/CD", "Jenkins", "GitHub Actions"],
    "Git": ["Git"],
    "Linux": ["Linux"],
    "Azure": ["Microsoft Azure", "Azure"],
    "AWS": ["Amazon Web Services", "AWS"],
    "GCP": ["Google Cloud Platform", "Google Cloud", "GCP"],
    "FastAPI": ["FastAPI"],
    "Flask": ["Flask"],
    "Django": ["Django"],
    "API REST": ["REST API", "API REST", "REST"],
    "React": ["React.js", "ReactJS", "React"],
    "Angular": ["Angular"],
    "Vue.js": ["Vue.js", "VueJS"],
    "Node.js": ["Node.js", "NodeJS"],
    "JavaScript": ["JavaScript"],
    "TypeScript": ["TypeScript"],
    "Java": ["Java"],
    "Spring": ["Spring Boot", "Spring"],
    "C++": ["C++"],
    "C#": ["C#"],
    ".NET": [".NET", "dotnet"],
    "PHP": ["PHP"],
    "Laravel": ["Laravel"],
    "Flutter": ["Flutter"],
    "IoT": ["Internet of Things", "IoT"],
    "MQTT": ["MQTT"],
    "OpenCV": ["OpenCV"],
}


def _compile(alias: str) -> re.Pattern[str]:
    """Compile one alias into a word-boundary-aware, case-insensitive pattern.

    ``(?<!\\w)`` / ``(?!\\w)`` are used instead of ``\\b`` so aliases that
    start or end with non-word characters (``C++``, ``.NET``) also behave.
    """
    return re.compile(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", re.IGNORECASE)


class SkillExtractor(Protocol):
    """Interface every skill extractor must implement."""

    def extract(self, text: str) -> list[str]:
        """Return the canonical skill names found in ``text``."""
        ...


class KeywordSkillExtractor:
    """Deterministic keyword extractor over :data:`SKILL_VOCABULARY`."""

    def __init__(self, vocabulary: dict[str, list[str]] | None = None) -> None:
        vocab = vocabulary if vocabulary is not None else SKILL_VOCABULARY
        self._patterns: list[tuple[str, list[re.Pattern[str]]]] = [
            (canonical, [_compile(alias) for alias in aliases])
            for canonical, aliases in vocab.items()
        ]

    def extract(self, text: str) -> list[str]:
        """Return matched canonical skills, in vocabulary order."""
        if not text:
            return []
        return [
            canonical
            for canonical, patterns in self._patterns
            if any(pattern.search(text) for pattern in patterns)
        ]


_DEFAULT_EXTRACTOR = KeywordSkillExtractor()


def extract_skills(text: str, extractor: SkillExtractor | None = None) -> list[str]:
    """Extract skills from ``text`` with ``extractor`` (keyword by default)."""
    return (extractor or _DEFAULT_EXTRACTOR).extract(text)
