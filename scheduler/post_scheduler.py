"""
Automated Facebook post scheduler v8.4 — 10 posts/day, mixed topics.

New in v8.4
-----------
* Startup grace period: skips first enqueue cycle after deploy to prevent
  Gemini rate-limit stampede when multiple schedulers fire simultaneously.
* Multi-platform publishing via PluginRegistry: routes through FacebookPlugin
  which handles brand-specific credential resolution including
  platform_config.page_access_token fallback.
* Granular pipeline step tracking: emits current_step + progress to get_status()
  so the Workflow Studio frontend can animate nodes in real-time.
* Guard: _check_and_enqueue checks _running flag before processing slots.

Scheduling model
----------------
* 10 evenly-spaced UTC hour slots are read from settings.content_posting_hours_utc
* Each slot fires ONCE per calendar day
* 90-minute minimum gap between posts
* Watchdog auto-restarts scheduler if heartbeat stale >5 minutes
"""

import json
import os
import time
import random
import logging
import threading
import queue
from datetime import datetime, timedelta, timezone, date
from typing import Optional

from config.settings import settings
from services.content_engine import content_engine
from services.news_scraper import news_scraper
from services.facebook import facebook
from services.gemini import gemini
from services.growth import growth
from analytics.tracker import analytics
from utils.rate_limiter import rate_limiter

logger = logging.getLogger("kanyoza.scheduler")

MAX_JOB_QUEUE_SIZE = 10
MAX_REPLIED_COMMENTS = 500
MAX_COMMENTS_PER_POST = 3

_STATE_FILE = os.path.join(os.path.dirname(__file__), "..", "scheduler_state.json")



def _job_call(service, method: str, *args, **kwargs):
    """Run JobService async API from legacy synchronous scheduler threads."""
    import asyncio
    import inspect
    coro = getattr(service, method)(*args, **kwargs)
    if not inspect.isawaitable(coro):
        return coro
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Scheduler should normally be outside an event loop; if embedded, execute
    # the coroutine on a dedicated thread to avoid nested-loop failures.
    import threading
    box = {}
    def runner():
        try: box["value"] = asyncio.run(coro)
        except BaseException as exc: box["error"] = exc
    t = threading.Thread(target=runner, daemon=True); t.start(); t.join()
    if "error" in box: raise box["error"]
    return box.get("value")


class PostScheduler:
    """10-posts-per-day scheduler with per-slot deduplication, granular pipeline tracking,
    and multi-platform publishing via PluginRegistry."""

    def __init__(self, supabase_client=None):
        self.supabase = supabase_client
        self.workflow_factory = None
        self.last_post_time: Optional[datetime] = None
        self.min_interval = timedelta(minutes=90)
        self.last_news_post_time: Optional[datetime] = None
        self.last_engagement_check: Optional[datetime] = None
        self.replied_comments: set = set()
        self.content_hours_utc = settings.content_posting_hours_utc
        self.news_hours_utc = settings.news_posting_hours_utc

        self._fired_slots: set = set()
        self._job_queue: queue.Queue = queue.Queue(maxsize=MAX_JOB_QUEUE_SIZE)
        self._running = False
        self._subthreads_running = False
        self.container = None

        # Granular pipeline status — read by get_status() for Workflow Studio
        self._current_pipeline_status: dict = {
            "status": "idle",
            "current_step": "",
            "progress": 0,
            "topic": "",
            "platforms": [],
        }

        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()

        self._scheduler_thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._engagement_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None

        self._load_state()

    # ═══════════════════════════════════════════════════════════════════════
    # State persistence
    # ═══════════════════════════════════════════════════════════════════════

    def _load_state(self):
        if self.supabase:
            try:
                result = self.supabase.table('scheduler_state').select('*').execute()
                if result.data:
                    for row in result.data:
                        if row['key'] == 'last_post_time' and row['value']:
                            self.last_post_time = datetime.fromisoformat(row['value'])
                        elif row['key'] == 'last_news_post_time' and row['value']:
                            self.last_news_post_time = datetime.fromisoformat(row['value'])
                        elif row['key'] == 'last_engagement_check' and row['value']:
                            self.last_engagement_check = datetime.fromisoformat(row['value'])
                return
            except Exception as e:
                logger.error("Failed to load scheduler state from Supabase: %s", e)

        try:
            state_path = os.path.abspath(_STATE_FILE)
            if not os.path.exists(state_path):
                return
            with open(state_path, "r") as f:
                data = json.load(f)
            if data.get("last_post_time"):
                self.last_post_time = datetime.fromisoformat(data["last_post_time"])
            if data.get("last_news_post_time"):
                self.last_news_post_time = datetime.fromisoformat(data["last_news_post_time"])
            today = datetime.now(timezone.utc).date()
            for entry in data.get("fired_slots", []):
                try:
                    d = date.fromisoformat(entry[0])
                    h = int(entry[1])
                    k = str(entry[2])
                    if d == today:
                        self._fired_slots.add((d, h, k))
                except Exception:
                    pass
            logger.info("Scheduler state loaded from file: last_post=%s  fired_today=%d",
                        self.last_post_time, len(self._fired_slots))
        except Exception as e:
            logger.warning("Could not load scheduler state file: %s", e)

    def _save_state(self, key: str, value: str):
        if self.supabase:
            try:
                self.supabase.table('scheduler_state').upsert({
                    'key': key, 'value': value,
                    'updated_at': datetime.now(timezone.utc).isoformat(),
                }).execute()
            except Exception as e:
                logger.error("Failed to save scheduler state to Supabase: %s", e)
        self._flush_state_file()

    def _flush_state_file(self):
        try:
            state_path = os.path.abspath(_STATE_FILE)
            with self._lock:
                slots_snapshot = list(self._fired_slots)
                last_post = self.last_post_time
                last_news = self.last_news_post_time
            data = {
                "last_post_time": last_post.isoformat() if last_post else None,
                "last_news_post_time": last_news.isoformat() if last_news else None,
                "fired_slots": [[d.isoformat(), h, k] for d, h, k in slots_snapshot],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            with open(state_path, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning("Could not write scheduler state file: %s", e)

    # ═══════════════════════════════════════════════════════════════════════
    # Lifecycle
    # ═══════════════════════════════════════════════════════════════════════

    def start(self):
        if self._running:
            return
        self._running = True
        self._start_subthreads()
        self._watchdog_thread = threading.Thread(
            target=self._run_watchdog, daemon=True, name="scheduler-watchdog"
        )
        self._watchdog_thread.start()
        logger.info("Scheduler started. Content slots (UTC): %s  (%d posts/day)",
                    self.content_hours_utc, len(self.content_hours_utc))

    def _start_subthreads(self):
        self._subthreads_running = True
        self._scheduler_thread = threading.Thread(
            target=self._run, daemon=True, name="scheduler-producer"
        )
        self._worker_thread = threading.Thread(
            target=self._worker, daemon=True, name="scheduler-worker"
        )
        self._engagement_thread = threading.Thread(
            target=self._engagement_loop, daemon=True, name="engagement-loop"
        )
        self._scheduler_thread.start()
        self._worker_thread.start()
        self._engagement_thread.start()
        logger.info("Scheduler posting subthreads started.")

    def _stop_subthreads(self):
        self._subthreads_running = False
        try:
            self._job_queue.put(None, timeout=2)
        except Exception:
            pass
        for t in [self._scheduler_thread, self._worker_thread, self._engagement_thread]:
            if t and t.is_alive():
                t.join(timeout=5.0)

    def stop(self, timeout: float = 60.0):
        self._running = False
        self._subthreads_running = False
        try:
            self._job_queue.put(None, timeout=2)
        except queue.Full:
            pass
        for t in [self._scheduler_thread, self._worker_thread, self._engagement_thread, self._watchdog_thread]:
            if t and t.is_alive():
                t.join(timeout=timeout)
        gemini.close()
        facebook.close()
        news_scraper.close()

    # ═══════════════════════════════════════════════════════════════════════
    # Watchdog
    # ═══════════════════════════════════════════════════════════════════════

    def _run_watchdog(self):
        logger.info("Scheduler watchdog thread started.")
        time.sleep(120)
        while self._running:
            try:
                if self.container:
                    from core.redis_client import UpstashRedisClient
                    redis = self.container.try_resolve(UpstashRedisClient)
                    if redis and redis.is_available:
                        hb_str = redis.get("scheduler:heartbeat")
                        if hb_str:
                            hb_time = datetime.fromisoformat(hb_str)
                            now = datetime.now(timezone.utc)
                            if (now - hb_time) > timedelta(minutes=5):
                                logger.warning("Scheduler heartbeat stale (last: %s). Restarting...", hb_str)
                                self._trigger_restart()
            except Exception as e:
                logger.error("Watchdog check cycle failed: %s", e)
            for _ in range(30):
                if not self._running:
                    break
                time.sleep(1)

    def _trigger_restart(self):
        try:
            logger.warning("Watchdog: Triggering scheduler subthread restart.")
            self._stop_subthreads()
            time.sleep(2)
            self._start_subthreads()
            logger.info("Watchdog: Scheduler subthreads restarted successfully.")
        except Exception as e:
            logger.error("Watchdog restart execution failed: %s", e)

    def _write_heartbeat(self):
        try:
            if self.container:
                from core.redis_client import UpstashRedisClient
                redis = self.container.try_resolve(UpstashRedisClient)
                if redis and redis.is_available:
                    redis.set("scheduler:heartbeat", datetime.now(timezone.utc).isoformat())
        except Exception as e:
            logger.warning("Failed to write scheduler heartbeat to Redis: %s", e)

    # ═══════════════════════════════════════════════════════════════════════
    # Producer — checks schedule and enqueues jobs
    # ═══════════════════════════════════════════════════════════════════════

    def _run(self):
        time.sleep(30)
        first_cycle = True
        while self._subthreads_running:
            try:
                if first_cycle:
                    logger.info(
                        "PostScheduler: startup grace period — skipping first enqueue cycle "
                        "(prevents Gemini stampede on deploy)"
                    )
                    first_cycle = False
                else:
                    self._check_and_enqueue()
                self._write_heartbeat()
            except Exception as e:
                logger.error("Scheduler check error: %s", e)
            for _ in range(60):
                if not self._subthreads_running:
                    break
                time.sleep(1)

    def _hold_legacy_content(self, entry_point: str) -> dict:
        """Record an explicit safe hold for every legacy content-post entry point.

        PostScheduler has no workspace-scoped Director request identity, so it
        must never create or execute content work. New content must enter via
        the governed Scheduler -> Director -> Swarm intake path.
        """
        result = {
            "ok": False,
            "held": True,
            "reason_code": "director_content_intake_required",
            "error": (
                "Legacy PostScheduler content is held; submit the request "
                "through the workspace-scoped Director intake"
            ),
        }
        self._current_pipeline_status = {
            "status": "held",
            "current_step": "director_intake_required",
            "progress": 0,
            "topic": "",
            "platforms": [],
            "reason_code": result["reason_code"],
            "entry_point": entry_point,
        }
        # The producer checks frequently; debug avoids turning a deliberate
        # fail-closed hold into noisy warning logs on every scheduler tick.
        logger.debug(
            "PostScheduler content held entry_point=%s reason=%s",
            entry_point,
            result["reason_code"],
        )
        return result

    def _check_and_enqueue(self):
        if not self._running:
            return
        # This scheduler has no workspace/brand/request identity and therefore
        # cannot safely create a Director mission. Do not mark a slot as fired
        # or enqueue a legacy content job.
        self._hold_legacy_content("scheduled_producer")

    def hold_legacy_news(self, entry_point: str) -> dict:
        """Record a safe hold for news requests lacking a workspace-bound Director mission."""
        result = {
            "ok": False,
            "held": True,
            "reason_code": "director_news_intake_required",
            "error": (
                "Legacy news publication is held; submit a workspace-scoped "
                "news request through Director intake"
            ),
        }
        self._current_pipeline_status = {
            "status": "held",
            "current_step": "director_intake_required",
            "progress": 0,
            "topic": "",
            "platforms": [],
            "reason_code": result["reason_code"],
            "entry_point": entry_point,
        }
        logger.debug(
            "PostScheduler news held entry_point=%s reason=%s",
            entry_point,
            result["reason_code"],
        )
        return result

    def _enqueue_job(self, job_type: str, **kwargs):
        if job_type == "content":
            self._hold_legacy_content("queue_enqueue")
            return
        if job_type == "news":
            self.hold_legacy_news("news_queue_enqueue")
            return
        try:
            self._job_queue.put((job_type, kwargs), timeout=10)
        except queue.Full:
            logger.warning("Job queue full, dropping: %s", job_type)

    # ═══════════════════════════════════════════════════════════════════════
    # Worker — processes jobs from the queue
    # ═══════════════════════════════════════════════════════════════════════

    def _worker(self):
        while self._subthreads_running:
            try:
                job = self._job_queue.get(timeout=1)
            except queue.Empty:
                continue
            if job is None:
                break
            job_type, kwargs = job
            try:
                if job_type == "content":
                    # A queued legacy job may survive a deploy. Drain it as a
                    # safe hold; never route it into the old workflow runner.
                    self._hold_legacy_content("queue_worker_drain")
                elif job_type == "news":
                    self._publish_news(kwargs.get("category"))
                elif job_type == "engagement":
                    self._process_engagement()
            except Exception as e:
                logger.error("Worker error (%s): %s", job_type, e)
            finally:
                self._job_queue.task_done()

    # ═══════════════════════════════════════════════════════════════════════
    # Engagement
    # ═══════════════════════════════════════════════════════════════════════

    def _engagement_loop(self):
        time.sleep(120)
        while self._subthreads_running:
            try:
                self._process_engagement()
            except Exception as e:
                logger.error("Engagement error: %s", e)
            for _ in range(180):
                if not self._subthreads_running:
                    break
                time.sleep(10)

    def _process_engagement(self):
        now = datetime.now(timezone.utc)
        if self.last_engagement_check and (now - self.last_engagement_check) < timedelta(minutes=25):
            return
        self.last_engagement_check = now
        self._save_state('last_engagement_check', now.isoformat())
        posts = facebook.get_recent_posts(limit=5)
        for post in posts:
            self._engage_with_post(post["id"])
        growth.cross_engage()

    def _engage_with_post(self, post_id: str):
        comments = facebook.get_unreplied_comments(post_id)
        for comment in comments[:MAX_COMMENTS_PER_POST]:
            comment_id = comment["id"]
            commenter_id = comment.get("from", {}).get("id")
            username = comment.get("from", {}).get("name", "there")
            with self._lock:
                if self._is_already_replied(comment_id):
                    continue
            message = comment.get("message", "")
            reply = self._generate_comment_reply(message, username)
            # V71.15: legacy engagement side effects are fenced until a governed capability exists.
            if False and reply and facebook.reply_to_comment(comment_id, reply):
                self._mark_replied(comment_id, post_id, username, commenter_id, reply)
                # Legacy direct like is intentionally fenced.
                growth.invite_commenter(commenter_id, username)
                time.sleep(5)

    def _is_already_replied(self, comment_id: str) -> bool:
        if comment_id in self.replied_comments:
            return True
        if self.supabase:
            try:
                result = self.supabase.table('replied_comments') \
                    .select('id') \
                    .eq('comment_id', comment_id) \
                    .maybe_single() \
                    .execute()
                if result.data:
                    self.replied_comments.add(comment_id)
                    return True
            except Exception:
                pass
        return False

    def _mark_replied(self, comment_id, post_id, username, commenter_id, reply):
        with self._lock:
            self.replied_comments.add(comment_id)
        if self.supabase:
            try:
                self.supabase.table('replied_comments').upsert({
                    'id': f"rc-{comment_id}",
                    'comment_id': comment_id,
                    'post_id': post_id,
                    'commenter_name': username,
                    'commenter_id': commenter_id,
                    'reply_text': reply[:500],
                    'replied_at': datetime.now(timezone.utc).isoformat(),
                }).execute()
            except Exception as e:
                logger.error("Failed to save replied comment: %s", e)

    def _generate_comment_reply(self, comment: str, username: str) -> Optional[str]:
        comment_lower = comment.lower()
        if "?" in comment and len(comment) > 20:
            return gemini.generate_comment_reply(comment=comment, username=username)
        if any(w in comment_lower for w in ["thanks", "thank you", "helpful", "great"]):
            return random.choice([
                f"Glad it helped, {username}! 🙌",
                f"Thanks {username}! Appreciate it 🔥",
            ])
        if len(comment.split()) <= 3:
            return random.choice(["👍", f"Thanks {username}!"])
        return random.choice([
            f"Good point, {username}! 💡",
            f"Interesting take, {username}! 🤔",
        ])

    # ═══════════════════════════════════════════════════════════════════════
    # Multi-Platform Publisher — routes through PluginRegistry
    # ═══════════════════════════════════════════════════════════════════════

    def _publish_to_all_platforms(self, caption: str, image_bytes=None) -> dict:
        """Deprecated compatibility shim: direct plugin publishing is forbidden."""
        return {"none": {
            "ok": False,
            "error": "direct PluginRegistry publication disabled; configure canonical workflow",
        }}

    # ═══════════════════════════════════════════════════════════════════════
    # Content Publisher — with Granular Step Tracking
    # ═══════════════════════════════════════════════════════════════════════

    def _publish_content(self):
        """Legacy content publisher: always hold; use the governed Director intake."""
        self._hold_legacy_content("publish_content")

    def _do_publish_content(self):
        """Compatibility guard for callers of the former inner workflow runner."""
        self._hold_legacy_content("do_publish_content")

    def _publish_news(self, category: str = None):
        """Legacy news worker: hold until a workspace-scoped Director capability exists."""
        return self.hold_legacy_news("scheduled_news_worker")

    # ═══════════════════════════════════════════════════════════════════════
    # Manual controls
    # ═══════════════════════════════════════════════════════════════════════

    def force_post(self) -> bool:
        self._hold_legacy_content("force_post")
        return False

    def post_now(self) -> str:
        result = self._hold_legacy_content("post_now")
        return f"held: {result['error']}"

    def run_content_now(self) -> dict:
        """Legacy direct-run compatibility endpoint; always returns a safe hold."""
        return self._hold_legacy_content("run_content_now")

    def post_news_now(self) -> str:
        result = self.hold_legacy_news("post_news_now")
        return f"held: {result['error']}"

    def force_news(self, category=None) -> bool:
        self.hold_legacy_news("force_news")
        return False

    def force_engagement(self) -> bool:
        try:
            self._job_queue.put(("engagement", {}), timeout=5)
            return True
        except queue.Full:
            return False

    # ═══════════════════════════════════════════════════════════════════════
    # Config & Status
    # ═══════════════════════════════════════════════════════════════════════

    def get_config(self) -> dict:
        return {
            "content_hours_utc": list(self.content_hours_utc),
            "news_hours_utc": list(self.news_hours_utc),
            "post_interval_hours": getattr(self, "post_interval_hours", None),
            "news_interval_hours": getattr(self, "news_interval_hours", None),
            "enabled": getattr(self, "enabled", True),
        }

    def update_config(self, **kwargs) -> dict:
        for hour_key in ("content_hours_utc", "news_hours_utc"):
            if hour_key in kwargs:
                hours = kwargs[hour_key]
                if not isinstance(hours, list) or not all(
                    isinstance(h, int) and 0 <= h <= 23 for h in hours
                ):
                    raise ValueError(f"{hour_key} must be a list of integers in 0–23")
                setattr(self, hour_key, sorted(set(hours)))
        for key in ("post_interval_hours", "news_interval_hours", "enabled"):
            if key in kwargs:
                setattr(self, key, kwargs[key])
        cfg = self.get_config()
        logger.info("Scheduler config updated: %s", cfg)
        return cfg

    def get_status(self) -> dict:
        now = datetime.now(timezone.utc)
        today = now.date()
        with self._lock:
            posts_today = sum(
                1 for d, h, k in self._fired_slots if d == today and k == "content"
            )
        return {
            "last_post": str(self.last_post_time) if self.last_post_time else None,
            "last_news_post": str(self.last_news_post_time) if self.last_news_post_time else None,
            "last_engagement": str(self.last_engagement_check) if self.last_engagement_check else None,
            "content_hours_utc": self.content_hours_utc,
            "news_hours_utc": self.news_hours_utc,
            "posts_today": posts_today,
            "target_posts_per_day": len(self.content_hours_utc),
            "queue_size": self._job_queue.qsize(),
            "running": self._running,
            "publish_busy": self._publish_lock.locked(),
            "pipeline_status": self._current_pipeline_status.get("status", "idle"),
            "pipeline_reason_code": self._current_pipeline_status.get("reason_code"),
            "pipeline_entry_point": self._current_pipeline_status.get("entry_point"),
            "current_step": self._current_pipeline_status.get("current_step", ""),
            "progress": self._current_pipeline_status.get("progress", 0),
            "topic": self._current_pipeline_status.get("topic", ""),
            "platforms": self._current_pipeline_status.get("platforms", []),
        }


scheduler = PostScheduler()
