import logging
from pathlib import Path
from threading import Event, Thread
from time import sleep

from sqlalchemy import select

from src.config.settings import ARTIFACTS, cache, engine
from src.constants.workflow import Status
from src.models.tables import runs
from src.services.domain import solve
from src.services import shot_index
from src.services.workflow import claim, finish

HEARTBEAT = Path(ARTIFACTS) / 'worker-heartbeat'


def heartbeat(stop):
    while not stop.is_set():
        HEARTBEAT.touch()
        stop.wait(2)


def domain_run_queued():
    """True when a review run is waiting, so it takes priority over backfill."""
    with engine.connect() as conn:
        return conn.execute(select(runs.c.id).where(
            runs.c.status.in_([Status.QUEUED, Status.RUNNING])).limit(1)).first() is not None


def run_backfill():
    """Claim the backfill once, then run its batches under the same token.

    Each batch is a separate committed transaction that advances the resumable
    cursor and refreshes the heartbeat. Between batches we return to the main
    loop so newly enqueued review runs keep priority. A crash leaves the last
    committed cursor; after the heartbeat timeout another worker reclaims it.
    """
    with engine.begin() as conn:
        claimed = shot_index.claim_backfill(conn)
    if not claimed:
        return False
    token, state = claimed
    HEARTBEAT.touch()
    try:
        while True:
            with engine.begin() as conn:
                done = shot_index.run_backfill_batch(conn, state, token)
            HEARTBEAT.touch()
            if done:
                with engine.begin() as conn:
                    shot_index.log_event(conn, 'worker', 'shot_index_rebuild', 'complete')
                logging.info('Shot index backfill complete: run=%s', token)
                return True
            with engine.begin() as conn:
                state = shot_index.get_backfill(conn)
            # Yield after each batch so the next main-loop tick can pick up
            # any higher-priority review run; the token keeps ownership.
            if domain_run_queued():
                return True
    except shot_index.BackfillLost:
        logging.warning('Shot index backfill ownership lost: %s', token)
        return True
    except Exception as exc:
        logging.exception('Shot index backfill failed: %s', token)
        with engine.begin() as conn:
            shot_index.fail_backfill(conn, str(exc), token)
        return True


def work():
    HEARTBEAT.unlink(missing_ok=True)
    while True:
        try:
            job = claim()
            HEARTBEAT.touch()
            if job:
                run_id, token, payload = job
                stop = Event()
                thread = Thread(target=heartbeat, args=(stop,), daemon=True)
                thread.start()
                try:
                    result = solve(payload, engine)
                    finish(run_id, token, result=result)
                except (ValueError, KeyError, TypeError) as exc:
                    finish(run_id, token, error=str(exc)[:500])
                except Exception:
                    logging.exception('Domain run failed: %s', run_id)
                    finish(run_id, token, error='后台执行失败，请检查输入或查看 worker 日志。')
                finally:
                    stop.set()
                    thread.join()
                continue
            if run_backfill():
                continue
            cache.brpop('worker:wake', timeout=1)
        except Exception:
            logging.exception('Worker loop failure')
            sleep(2)


if __name__ == '__main__':
    work()
