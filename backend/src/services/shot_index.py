"""Shot-level index over signed evidence reports.

Each signed evidence report is expanded into one index row per shot so the
production team can look up signed reviews by shot number without reading
every report. A shot can appear twice in the same evidence:

* ``published`` — the winning version currently recorded for the shot;
* ``stale``     — the baseline version referenced by a blocked late supplement.

Backfilling old evidence is resumable and idempotent: rows carry a unique
constraint and inserts skip conflicts, so re-running the backfill never writes
a second verdict and never touches the original report or its digest.
"""

import uuid

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.engine import Connection

from src.config.settings import IS_MYSQL, engine
from src.models.tables import audit, evidence, index_backfill, shot_review_index
from src.utils.time import utc_time

SHOT_SECTION = "镜头当前版次"
STALE_SECTION = "PostgreSQL 条件更新凭据"
ENTRY_PUBLISHED = "published"
ENTRY_STALE = "stale"
ENTRY_LABELS = {ENTRY_PUBLISHED: "发布版", ENTRY_STALE: "补单引用版"}

BACKFILL_IDLE = "idle"
BACKFILL_QUEUED = "queued"
BACKFILL_RUNNING = "running"
BACKFILL_COMPLETE = "complete"
BACKFILL_FAILED = "failed"
BACKFILL_BATCH = 20
SINGLETON_ID = 1


def extract_index_rows(report):
    """Turn one evidence report into shot index rows (without ids/timestamps)."""
    if not isinstance(report, dict):
        return []
    sections = {section.get("title"): section.get("rows", [])
                for section in report.get("sections", [])
                if isinstance(section, dict)}
    rows = []
    for row in sections.get(SHOT_SECTION, []):
        if not isinstance(row, dict):
            continue
        shot_id = row.get("镜头号")
        version = row.get("当前版次")
        if not isinstance(shot_id, str) or not shot_id or type(version) is not int:
            continue
        rows.append({
            "shot_id": shot_id,
            "entry_type": ENTRY_PUBLISHED,
            "base_version": row.get("基线版次"),
            "entry_version": version,
            "publish_status": row.get("发布状态"),
            "snapshot": row,
        })
    for row in sections.get(STALE_SECTION, []):
        if not isinstance(row, dict) or row.get("数据库判定") != "过期提交已拦截":
            continue
        shot_id = row.get("镜头号")
        version = row.get("提交时携带版次")
        if not isinstance(shot_id, str) or not shot_id or type(version) is not int:
            continue
        rows.append({
            "shot_id": shot_id,
            "entry_type": ENTRY_STALE,
            "base_version": version,
            "entry_version": version,
            "publish_status": row.get("数据库判定"),
            "snapshot": row,
        })
    return rows


def insert_index_rows(conn: Connection, evidence_id: int, report) -> int:
    """Index one evidence inside the caller's transaction; conflicts are skipped."""
    payload = [dict(row, evidence_id=evidence_id, created_at=utc_time())
               for row in extract_index_rows(report)]
    if not payload:
        return 0
    if IS_MYSQL:
        statement = mysql_insert(shot_review_index).values(payload)
        statement = statement.on_duplicate_key_update(id=shot_review_index.c.id)
    else:
        statement = postgres_insert(shot_review_index).values(payload)
        statement = statement.on_conflict_do_nothing(
            constraint="uq_shot_index_evidence_shot_type")
    conn.execute(statement)
    return len({row["shot_id"] for row in payload})


def default_backfill():
    return {
        "id": SINGLETON_ID,
        "status": BACKFILL_IDLE,
        "last_evidence_id": 0,
        "indexed_evidence": 0,
        "total_evidence": 0,
        "attempt_token": None,
        "started_at": None,
        "finished_at": None,
        "updated_at": utc_time(),
        "error": None,
    }


def get_backfill(conn: Connection) -> dict:
    row = conn.execute(select(index_backfill).where(
        index_backfill.c.id == SINGLETON_ID)).mappings().first()
    if row is None:
        # No persisted row yet: leave id unset so callers can tell it apart.
        state = default_backfill()
        state["id"] = None
        return state
    return dict(row)


def _ensure_backfill(conn: Connection) -> dict:
    state = get_backfill(conn)
    if state.get("id") is None:
        conn.execute(index_backfill.insert().values(**default_backfill()))
        return get_backfill(conn)
    return state


def log_event(conn: Connection, actor: str, action: str, reference: str):
    conn.execute(audit.insert().values(actor=actor, action=action,
                                       reference=reference, created_at=utc_time()))


def _log(conn: Connection, actor: str, action: str, reference: str):
    log_event(conn, actor, action, reference)


def request_backfill(conn: Connection, actor: str) -> dict:
    """Queue (or re-queue) the resumable backfill. Never clears progress."""
    state = _ensure_backfill(conn)
    conn.execute(index_backfill.update().where(index_backfill.c.id == SINGLETON_ID).values(
        status=BACKFILL_QUEUED, attempt_token=None, started_at=None,
        finished_at=None, error=None, updated_at=utc_time()))
    _log(conn, actor, "shot_index_rebuild", "queued")
    return get_backfill(conn)


def claim_backfill(conn: Connection):
    """Claim the queued backfill, or reclaim one whose worker stalled."""
    state = _ensure_backfill(conn)
    ready = (index_backfill.c.status == BACKFILL_QUEUED) | (
        (index_backfill.c.status == BACKFILL_RUNNING)
        & (index_backfill.c.started_at < utc_time(-600)))
    row = conn.execute(select(index_backfill).where(
        index_backfill.c.id == SINGLETON_ID, ready)
        .with_for_update(skip_locked=True)).mappings().first()
    if row is None:
        return None
    token = str(uuid.uuid4())
    conn.execute(index_backfill.update().where(index_backfill.c.id == SINGLETON_ID).values(
        status=BACKFILL_RUNNING, attempt_token=token, started_at=utc_time(),
        finished_at=None, error=None, updated_at=utc_time()))
    return token, get_backfill(conn)


def own_backfill(conn: Connection, token: str) -> bool:
    """True while this worker still holds a live, running claim (per batch)."""
    row = conn.execute(select(index_backfill.c.status, index_backfill.c.attempt_token).where(
        index_backfill.c.id == SINGLETON_ID)).mappings().first()
    return bool(row and row["status"] == BACKFILL_RUNNING and row["attempt_token"] == token)


def backfill_progress(conn: Connection) -> dict:
    """Public progress view, including counts computed from real table state."""
    state = get_backfill(conn)
    total = conn.execute(select(func.count()).select_from(evidence).where(
        evidence.c.reviewed_at.is_not(None))).scalar_one()
    indexed = conn.execute(select(func.count(func.distinct(shot_review_index.c.evidence_id)))
                           .select_from(shot_review_index)).scalar_one()
    return {
        "status": state.get("status", BACKFILL_IDLE),
        "last_evidence_id": state.get("last_evidence_id", 0),
        "indexed_evidence": indexed,
        "total_evidence": total,
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "updated_at": state.get("updated_at"),
        "error": state.get("error"),
    }


class BackfillLost(RuntimeError):
    """Raised when the worker no longer owns the backfill claim."""


def run_backfill_batch(conn: Connection, state: dict, token: str) -> bool:
    """Index one batch of old *signed* evidence; True when the scan is done.

    Only signed evidence is indexed, matching what the shot-number search is
    allowed to return. Unsigned evidence is still advanced past via the cursor
    so the scan terminates; it simply contributes no index rows and will be
    picked up when it is later signed (which indexes it in the same transaction).

    Every batch is its own committed transaction, refreshing the heartbeat
    (``started_at``) and writing only while this worker still holds ``token``.
    A crash leaves the last committed cursor in place; after the heartbeat
    timeout another worker reclaims and resumes from that cursor.
    """
    if not own_backfill(conn, token):
        raise BackfillLost("补建归属已被其他进程接管")
    cursor = state["last_evidence_id"] or 0
    batch = conn.execute(select(evidence.c.id, evidence.c.report, evidence.c.reviewed_at).where(
        evidence.c.id > cursor).order_by(evidence.c.id).limit(BACKFILL_BATCH)).mappings().all()
    new_cursor = cursor
    for item in batch:
        if item["reviewed_at"] is not None:
            insert_index_rows(conn, item["id"], item["report"])
        new_cursor = item["id"]
    total = conn.execute(select(func.count()).select_from(evidence).where(
        evidence.c.reviewed_at.is_not(None))).scalar_one()
    indexed = conn.execute(select(func.count(func.distinct(shot_review_index.c.evidence_id)))
                           .select_from(shot_review_index)).scalar_one()
    finished = len(batch) < BACKFILL_BATCH
    result = conn.execute(index_backfill.update().where(
        index_backfill.c.id == SINGLETON_ID,
        index_backfill.c.attempt_token == token,
        index_backfill.c.status == BACKFILL_RUNNING).values(
        status=BACKFILL_COMPLETE if finished else BACKFILL_RUNNING,
        last_evidence_id=new_cursor, indexed_evidence=indexed, total_evidence=total,
        # Refresh the heartbeat each batch; keep the same token for the loop.
        started_at=utc_time(),
        finished_at=utc_time() if finished else None,
        error=None, updated_at=utc_time()))
    if result.rowcount != 1:
        raise BackfillLost("补建归属在本批处理期间被接管")
    return finished


def fail_backfill(conn: Connection, reason: str, token: str | None = None):
    statement = index_backfill.update()
    if token is not None:
        statement = statement.where(
            index_backfill.c.id == SINGLETON_ID,
            index_backfill.c.attempt_token == token)
    else:
        statement = statement.where(index_backfill.c.id == SINGLETON_ID)
    conn.execute(statement.values(
        status=BACKFILL_FAILED, error=reason[:500], updated_at=utc_time()))
    _log(conn, "worker", "shot_index_rebuild", f"failed: {reason[:200]}")


def _entry_payload(row, evidence_row: dict, indexed: bool) -> dict:
    return {
        "evidence_id": row.evidence_id,
        "run_id": evidence_row["run_id"],
        "shot_id": row.shot_id,
        "entry_type": row.entry_type,
        "entry_type_label": ENTRY_LABELS.get(row.entry_type, row.entry_type),
        "base_version": row.base_version,
        "entry_version": row.entry_version,
        "publish_status": row.publish_status,
        "reviewer": evidence_row["reviewer"],
        "reviewed_at": evidence_row["reviewed_at"],
        "snapshot": row.snapshot,
        "indexed": indexed,
    }


def search_signed_by_shot(shot_id: str) -> dict:
    """Find signed evidence mentioning a shot.

    The index is the primary source. For correctness, the fallback does not
    trust the backfill cursor blindly: it finds signed evidence that has *no*
    index rows at all and reads those reports directly (marked
    ``indexed=false``). Once backfill completes every signed evidence has index
    rows, so that set is empty and the query is index-only — reports are read
    one-by-one only for evidence genuinely missing from the index, which keeps
    a half-finished (or interrupted) backfill from ever hiding a signed review.
    """
    if not isinstance(shot_id, str) or not shot_id.strip() or len(shot_id) > 64 or "\x00" in shot_id:
        raise HTTPException(422, "镜头号须为不超过 64 字的有效文本")
    shot_id = shot_id.strip()
    with engine.connect() as conn:
        progress = backfill_progress(conn)
        results = []

        # Index path: every matching index row whose evidence is still signed.
        indexed_rows = conn.execute(select(shot_review_index).where(
            shot_review_index.c.shot_id == shot_id).order_by(
            shot_review_index.c.evidence_id.desc(),
            shot_review_index.c.entry_type.desc())).mappings().all()
        indexed_evidence_ids = [row["evidence_id"] for row in indexed_rows]
        evidence_by_id = {}
        if indexed_evidence_ids:
            for item in conn.execute(select(evidence).where(
                    evidence.c.id.in_(indexed_evidence_ids),
                    evidence.c.reviewed_at.is_not(None))).mappings():
                evidence_by_id[item["id"]] = dict(item)
        for row in indexed_rows:
            evidence_row = evidence_by_id.get(row["evidence_id"])
            if evidence_row is None:
                continue
            results.append(_entry_payload(row, evidence_row, True))

        # Fallback: signed evidence that has no index rows whatsoever. This
        # covers not-yet-backfilled evidence beyond the cursor and, defensively,
        # any in-range evidence that somehow lacks index rows.
        covered_ids = set(conn.execute(select(shot_review_index.c.evidence_id).distinct())
                          .scalars().all())
        fallback_scanned = 0
        fallback_matches = set()
        unindexed = conn.execute(select(evidence).where(
            evidence.c.reviewed_at.is_not(None)).order_by(evidence.c.id)).mappings().all()
        for item in unindexed:
            if item["id"] in covered_ids:
                continue
            fallback_scanned += 1
            for extracted in extract_index_rows(item["report"]):
                if extracted["shot_id"] != shot_id:
                    continue
                fallback_matches.add(item["id"])
                stored = type("IndexedRow", (), dict(
                    evidence_id=item["id"], shot_id=extracted["shot_id"],
                    entry_type=extracted["entry_type"], base_version=extracted["base_version"],
                    entry_version=extracted["entry_version"],
                    publish_status=extracted["publish_status"],
                    snapshot=extracted["snapshot"]))()
                results.append(_entry_payload(stored, dict(item), False))

    results.sort(key=lambda item: (item["reviewed_at"] or "", item["evidence_id"],
                                   item["entry_type"]), reverse=True)
    return {
        "shot_id": shot_id,
        "backfill": progress,
        "results": results,
        "fallback_scanned": fallback_scanned,
        "fallback_evidence_matched": len(fallback_matches),
    }
