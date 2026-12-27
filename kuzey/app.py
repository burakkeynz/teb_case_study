import os
from pathlib import Path

from kuzey.config import load_limits, load_model_settings
from kuzey.database.catalog import check_database
from kuzey.guardrails.privacy import protect
from kuzey.llm.gemini import GeminiClient
from kuzey.models import QuestionHandler
from kuzey.semantics.known_values import read_known_values
from kuzey.workflow import QuestionWorkflow


def build_question_handler(db: Path) -> QuestionHandler:
    """Aynı dosyadaki sorular istemciyi, akışı ve değer sözlüğünü paylaşır."""
    limits = load_limits(os.environ)
    check_database(db, limits)
    client = GeminiClient(load_model_settings(os.environ))
    known_values = read_known_values(db, limits)
    workflow = QuestionWorkflow(db, limits, known_values, client.generate)
    return protect(workflow.answer)
