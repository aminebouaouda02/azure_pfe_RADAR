"""Tests for the keyword skill extractor."""

from app.skills import KeywordSkillExtractor, extract_skills

extractor = KeywordSkillExtractor()


def test_extracts_skills_from_french_description() -> None:
    text = (
        "Développement d'un assistant basé sur le RAG et les LLM. "
        "Environnement : Python, FastAPI, Docker et PostgreSQL."
    )
    assert extract_skills(text, extractor) == [
        "Python",
        "PostgreSQL",
        "RAG",
        "LLM",
        "Docker",
        "FastAPI",
    ]


def test_extracts_skills_from_english_description() -> None:
    text = (
        "You will build Machine Learning pipelines with Python and SQL, "
        "deploy on Microsoft Azure using Docker and Kubernetes, "
        "and create dashboards in Power BI."
    )
    skills = extract_skills(text, extractor)
    assert skills == [
        "Python",
        "SQL",
        "Machine Learning",
        "Power BI",
        "Docker",
        "Kubernetes",
        "Azure",
    ]


def test_multiword_and_aliased_skills() -> None:
    text = "Expérience avec Apache Spark, PySpark et le traitement du langage naturel (NLP)."
    skills = extract_skills(text, extractor)
    assert "Spark" in skills
    assert "NLP" in skills
    # PySpark is an alias of Spark, not a separate skill, and must not
    # produce a stray partial match.
    assert skills.count("Spark") == 1


def test_no_partial_word_false_positives() -> None:
    # JavaScript must not yield Java; MySQL must not yield SQL;
    # "excellent" must not yield Excel.
    text = "JavaScript developer working with MySQL, excellent communication skills."
    skills = extract_skills(text, extractor)
    assert "JavaScript" in skills
    assert "MySQL" in skills
    assert "Java" not in skills
    assert "SQL" not in skills
    assert "Excel" not in skills


def test_case_insensitive_matching() -> None:
    assert extract_skills("python, sql et power bi", extractor) == [
        "Python",
        "SQL",
        "Power BI",
    ]


def test_empty_and_irrelevant_text() -> None:
    assert extract_skills("", extractor) == []
    assert extract_skills("Stage de fin d'études à Casablanca.", extractor) == []
