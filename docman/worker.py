"""Worker process: runs the scheduler thread and N job threads."""
import datetime as dt
import logging
import threading
import time

from sqlalchemy import func, select

from . import jobs, search
from .db import SessionLocal, init_db
from .env import env
from .models import DupMoved, Job, Setting, SyncPair
from .settings_store import get_int, load

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("docman.worker")


def job_loop() -> None:
    while True:
        with SessionLocal() as s:
            job = jobs.claim(s)
            job_id = job.id if job else None
        if job_id is None:
            time.sleep(2)
            continue
        jobs.run(job_id)


def heartbeat_loop() -> None:
    """The System page shows the worker as alive while this timestamp keeps moving."""
    while True:
        try:
            with SessionLocal() as s:
                row = s.get(Setting, "_heartbeat")
                if row:
                    row.value = str(time.time())
                else:
                    s.add(Setting(key="_heartbeat", value=str(time.time())))
                s.commit()
        except Exception:  # noqa: BLE001
            log.exception("heartbeat error")
        time.sleep(15)


def schedule_gsync(s, cfg) -> None:
    """Queue a Drive sync for every enabled pair that is due and not already queued."""
    minutes = get_int(cfg, "gsync_interval_min")
    if minutes <= 0 or not (cfg["google_client_id"] and cfg["google_refresh_token"]):
        return
    busy = {j.payload.get("pair_id") for j in s.scalars(
        select(Job).where(Job.kind == "gsync", Job.status.in_(("pending", "running")))) if j.payload}
    for pair in s.scalars(select(SyncPair).where(SyncPair.enabled)):
        due = pair.last_run_at is None or (jobs.now() - pair.last_run_at).total_seconds() >= minutes * 60
        if due and pair.id not in busy:
            jobs.enqueue(s, "gsync", payload={"pair_id": pair.id}, priority=-1)


def scheduler_loop() -> None:
    while True:
        try:
            with SessionLocal() as s:
                cfg = load(s)
                if cfg["smb_host"] and cfg["smb_share"]:
                    interval = get_int(cfg, "scan_interval_min") * 60
                    last = s.scalar(
                        select(Job.created_at).where(Job.kind == "scan")
                        .order_by(Job.id.desc()).limit(1)
                    )
                    age = (dt.datetime.now(dt.timezone.utc) - last).total_seconds() if last else 1e12
                    if interval > 0 and age >= interval:
                        jobs.enqueue(s, "scan", priority=5)
                    if get_int(cfg, "dup_keep_days") > 0:
                        due = s.scalar(select(func.count()).select_from(DupMoved).where(
                            DupMoved.moved_at < jobs.now() - dt.timedelta(days=get_int(cfg, "dup_keep_days"))))
                        busy = s.scalar(select(Job.id).where(Job.kind == "cleanup_dups",
                                                              Job.status.in_(("pending", "running"))).limit(1))
                        if due and not busy:
                            jobs.enqueue(s, "cleanup_dups", priority=-2)
                    schedule_gsync(s, cfg)
        except Exception:  # noqa: BLE001
            log.exception("scheduler error")
        time.sleep(60)


def main() -> None:
    env.ensure_dirs()
    init_db()
    search.ensure_index()
    jobs.reset_stale()
    with SessionLocal() as s:  # a new release may understand more file types: rescan so they get indexed
        if jobs.refresh_kinds(s):
            jobs.enqueue(s, "scan", priority=9)
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    for _ in range(max(env.workers, 1)):
        threading.Thread(target=job_loop, daemon=True).start()
    log.info("worker started with %d job threads", env.workers)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
