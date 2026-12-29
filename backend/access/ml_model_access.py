"""
Resource access functions for ML model persistence, metadata, and training datasets.

Coordinates:
1. Querying eligible training examples from PostgreSQL models.Transaction.
2. Managing PostgreSQL models.MLModelMetadata single-row state and revisions.
3. Managing local joblib model artifact serialization, atomic replacement, and file I/O.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
import tempfile
from typing import Any, Optional, Sequence
from uuid import UUID
import joblib
from sqlalchemy.orm import Session

from .. import models

logger = logging.getLogger(__name__)

# Base directory for local model artifacts. Defaults to data/models in current working directory.
DEFAULT_MODEL_DIR = os.getenv(
    "MODEL_DIR",
    os.path.join(os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "data", "models"),
)
ACTIVE_MODEL_FILENAME = "active_model.joblib"
CANDIDATE_PREFIX = "candidate_model_"


@dataclass(frozen=True)
class MLTrainingExample:
    transaction_id: UUID
    merchant: Optional[str]
    description: Optional[str]
    category_id: UUID
    category_source: Optional[str]


def get_model_storage_dir() -> str:
    """Returns absolute path to the local model storage directory, creating it if needed."""
    model_dir = os.path.abspath(DEFAULT_MODEL_DIR)
    if (not os.path.isabs(DEFAULT_MODEL_DIR) or model_dir == os.path.sep
            or ".." in DEFAULT_MODEL_DIR.split(os.path.sep) or os.path.islink(model_dir)):
        raise ValueError("Unsafe model directory")
    os.makedirs(model_dir, exist_ok=True)
    return model_dir


def get_active_model_path() -> str:
    return os.path.join(get_model_storage_dir(), ACTIVE_MODEL_FILENAME)


def get_temp_candidate_path() -> str:
    # os.replace must stay on the model volume, even when JOBLIB_TEMP_FOLDER=/tmp.
    with tempfile.NamedTemporaryFile(dir=get_model_storage_dir(), prefix=CANDIDATE_PREFIX,
                                     suffix=".joblib", delete=False) as candidate:
        return candidate.name


def _is_candidate(path: str) -> bool:
    return (os.path.dirname(path) == get_model_storage_dir()
            and os.path.basename(path).startswith(CANDIDATE_PREFIX)
            and path.endswith(".joblib") and not os.path.islink(path))


def artifact_exists() -> bool:
    try:
        path = get_active_model_path()
        return not os.path.islink(path) and os.path.isfile(path)
    except (OSError, ValueError):
        return False


def get_model_artifact_size_bytes() -> int:
    return os.path.getsize(get_active_model_path()) if artifact_exists() else 0


def load_active_model() -> Optional[Any]:
    if not artifact_exists():
        return None
    try:
        with os.fdopen(os.open(get_active_model_path(), os.O_RDONLY | os.O_NOFOLLOW), "rb") as model:
            return joblib.load(model)
    except Exception:
        logger.warning("Failed to load active ML model")
        return None


def save_candidate_model(pipeline: Any) -> str:
    temp_path = get_temp_candidate_path()
    try:
        with os.fdopen(os.open(temp_path, os.O_RDWR | os.O_NOFOLLOW), "w+b") as candidate:
            joblib.dump(pipeline, candidate)
            candidate.seek(0)
            if joblib.load(candidate) is None:
                raise ValueError("Candidate model failed round-trip validation.")
        return temp_path
    except Exception:
        cleanup_temp_candidate(temp_path)
        raise


def activate_candidate_model(temp_path: str) -> None:
    if not _is_candidate(temp_path) or not os.path.isfile(temp_path):
        raise ValueError("Invalid model candidate")
    os.replace(temp_path, get_active_model_path())


@contextmanager
def reversible_activation(temp_path: str) -> Iterator[None]:
    """Keep a private hard link to the old artifact during the manager's commit."""
    active = get_active_model_path()
    candidate = os.stat(temp_path, follow_symlinks=False)
    with tempfile.TemporaryDirectory(dir=get_model_storage_dir(), ignore_cleanup_errors=True) as work:
        previous = os.path.join(work, "previous.joblib")
        if artifact_exists():
            os.link(active, previous, follow_symlinks=False)
        activate_candidate_model(temp_path)
        try:
            yield
        except BaseException:
            # Don't undo a newer activation if this writer lost its connection.
            if os.path.samestat(os.stat(active, follow_symlinks=False), candidate):
                if os.path.exists(previous):
                    os.replace(previous, active)
                else:
                    os.unlink(active)
            raise


def cleanup_temp_candidate(temp_path: Optional[str] = None) -> None:
    if temp_path and _is_candidate(temp_path):
        try:
            os.remove(temp_path)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# PostgreSQL Training Data & Metadata Queries
# ---------------------------------------------------------------------------

def get_ml_training_examples(
    db: Session,
    eligible_sources: Sequence[str] = ("manual", "ml", "legacy"),
) -> list[MLTrainingExample]:
    """
    Queries all transactions eligible for supervised ML training:
    - Must have category_id IS NOT NULL.
    - Must NOT be confirmed transfers (is_transfer == False).
    - Category source must be in approved eligible sources (manual, ml, legacy).
      Rule-generated categories ('rule') and unassigned categories are strictly excluded.
    - Associated Category must currently exist in categories table.
    Returns plain Python MLTrainingExample dataclass instances.
    """
    rows = (
        db.query(
            models.Transaction.transaction_id,
            models.Transaction.merchant,
            models.Transaction.description,
            models.Transaction.category_id,
            models.Transaction.category_source,
        )
        .join(models.Category, models.Category.category_id == models.Transaction.category_id)
        .filter(
            models.Transaction.category_id.isnot(None),
            models.Transaction.is_transfer == False,
            models.Transaction.category_source.in_(eligible_sources),
        )
        .all()
    )

    return [
        MLTrainingExample(
            transaction_id=r.transaction_id,
            merchant=r.merchant,
            description=r.description,
            category_id=r.category_id,
            category_source=r.category_source,
        )
        for r in rows
    ]


def get_model_metadata(db: Session) -> models.MLModelMetadata:
    """
    Retrieves the single-row ML model metadata record (id=1).
    Creates and flushes default row if missing.
    """
    meta = db.query(models.MLModelMetadata).filter(models.MLModelMetadata.id == 1).first()
    if meta is None:
        meta = models.MLModelMetadata(
            id=1,
            current_training_revision=0,
            trained_revision=0,
            training_example_count=0,
            model_available=False,
            status_message="Needs more data",
        )
        db.add(meta)
        db.flush()
    return meta


def increment_training_revision(db: Session) -> int:
    """
    Increments the current_training_revision counter when a human provides or corrects
    an eligible category label. Flushes to session without committing so caller controls boundary.
    Returns updated revision integer.
    """
    meta = get_model_metadata(db)
    meta.current_training_revision += 1
    db.add(meta)
    db.flush()
    return meta.current_training_revision


def update_model_metadata_after_training(
    db: Session,
    trained_revision: int,
    training_example_count: int,
    model_available: bool,
    accuracy: Optional[float] = None,
    macro_f1: Optional[float] = None,
    top2_accuracy: Optional[float] = None,
    coverage: Optional[float] = None,
    status_message: Optional[str] = None,
) -> models.MLModelMetadata:
    """
    Updates the MLModelMetadata record with newly trained model properties.
    Flushes to session without committing.
    """
    meta = get_model_metadata(db)
    meta.trained_revision = trained_revision
    meta.trained_at = datetime.now(timezone.utc)
    meta.training_example_count = training_example_count
    meta.model_available = model_available
    meta.accuracy = Decimal(str(accuracy)) if accuracy is not None else None
    meta.macro_f1 = Decimal(str(macro_f1)) if macro_f1 is not None else None
    meta.top2_accuracy = Decimal(str(top2_accuracy)) if top2_accuracy is not None else None
    meta.coverage = Decimal(str(coverage)) if coverage is not None else None
    meta.status_message = status_message
    db.add(meta)
    db.flush()
    return meta
