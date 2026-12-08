"""Klaviyo Segment & List Membership History Loader (Change-Only SCD Type 2).

Maintains membership history in BigQuery (europe-west2) without rewriting unchanged rows:
- rh_raw_Bright_Test.klaviyo_lists (refreshed metadata)
- rh_raw_Bright_Test.klaviyo_segments (refreshed metadata)
- rh_raw_Bright_Test.klaviyo_list_membership (change-only SCD2, additive snapshot_id)
- rh_raw_Bright_Test.klaviyo_segment_membership (change-only SCD2, additive snapshot_id)
- rh_raw_Bright_Test.klaviyo_snapshot_log (per-entity run log & crash-resume checkpoint)
- rh_curated_Bright_Test.vw_klaviyo_segment_membership_asof (as-of date view, no PII)

Auth:
- Cloud Run: uses Application Default Credentials (pipeline service account, no key files)
  and Secret Manager API for `klaviyo-api-key`.
- Local dev: impersonates the pipeline service account via `gcloud` (auto-refreshing token
  every 30 minutes) and reads `klaviyo-api-key` from Secret Manager at runtime.
- Never prints, logs, or writes the Klaviyo API key or customer PII (emails/names).
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import bigquery
from google.oauth2.credentials import Credentials

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("klaviyo_membership_loader")

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "rh-ga4-491819")
LOCATION = os.environ.get("BQ_LOCATION", "europe-west2")
RAW_DATASET = os.environ.get("BQ_RAW_DATASET", "rh_raw_Bright_Test")
CURATED_DATASET = os.environ.get("BQ_CURATED_DATASET", "rh_curated_Bright_Test")
PIPELINE_SA = os.environ.get(
    "PIPELINE_SA",
    f"rh-data-pipeline-{PROJECT_ID}@{PROJECT_ID}.iam.gserviceaccount.com",
)
SECRET_NAME = os.environ.get("KLAVIYO_SECRET_NAME", "klaviyo-api-key")
KLAVIYO_REVISION = os.environ.get("KLAVIYO_REVISION", "2026-07-15")
UK_TZ = ZoneInfo("Europe/London")

JOB_LABELS = {
    "pipeline": "klaviyo_membership_history",
    "layer": "raw",
}

WEEKLY_PREFIXES = ("USE:", "LS \u2013", "LS -", "MC \u2013", "MC -")


def is_cloud_run() -> bool:
    return bool(os.environ.get("CLOUD_RUN_JOB") or os.environ.get("K_SERVICE"))


def _gcloud_bin() -> str:
    return "gcloud.cmd" if os.name == "nt" else "gcloud"


class BQClientManager:
    """Provides a BigQuery client using ADC on Cloud Run or auto-refreshed SA impersonation locally."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client: bigquery.Client | None = None
        self._token_ts: float = 0.0

    def get_client(self) -> bigquery.Client:
        with self._lock:
            now = time.time()
            if is_cloud_run():
                if self._client is None:
                    self._client = bigquery.Client(project=PROJECT_ID, location=LOCATION)
                return self._client

            # Refresh impersonated OAuth token every 30 minutes (tokens expire after 60m)
            if self._client is None or (now - self._token_ts) > 1800:
                gcloud = _gcloud_bin()
                token = subprocess.check_output(
                    [
                        gcloud,
                        "auth",
                        "print-access-token",
                        f"--impersonate-service-account={PIPELINE_SA}",
                    ],
                    text=True,
                ).strip()
                self._client = bigquery.Client(
                    project=PROJECT_ID,
                    location=LOCATION,
                    credentials=Credentials(token),
                )
                self._token_ts = now
            return self._client


def fetch_klaviyo_api_key() -> str:
    """Reads the Klaviyo API key from Secret Manager at runtime. Never logs or prints it."""
    if is_cloud_run():
        from google.cloud import secretmanager

        sm = secretmanager.SecretManagerServiceClient()
        name = f"projects/{PROJECT_ID}/secrets/{SECRET_NAME}/versions/latest"
        resp = sm.access_secret_version(request={"name": name})
        return resp.payload.data.decode("utf-8").strip()

    gcloud = _gcloud_bin()
    key = subprocess.check_output(
        [
            gcloud,
            "secrets",
            "versions",
            "access",
            "latest",
            f"--secret={SECRET_NAME}",
            f"--project={PROJECT_ID}",
            f"--impersonate-service-account={PIPELINE_SA}",
        ],
        text=True,
    ).strip()
    if not key:
        raise RuntimeError("Empty Klaviyo API key returned from Secret Manager.")
    return key


class KlaviyoClient:
    """Rate-limit-safe Klaviyo API client with 429 backoff and per-page resume."""

    def __init__(self, api_key: str) -> None:
        self._headers = {
            "Authorization": f"Klaviyo-API-Key {api_key}",
            "accept": "application/vnd.api+json",
            "content-type": "application/vnd.api+json",
            "revision": KLAVIYO_REVISION,
        }
        self._rate_limit_hits = 0
        self._lock = threading.Lock()

    @property
    def rate_limit_hits(self) -> int:
        return self._rate_limit_hits

    def get_json(self, url: str, max_retries: int = 12) -> dict[str, Any] | None:
        """GET a single URL, retrying in place on 429/5xx/network errors. Returns None on 404."""
        backoff = 2.0
        for attempt in range(max_retries):
            req = urllib.request.Request(url, headers=self._headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    logger.warning("HTTP 404 (not found) on %s", url.split("?")[0])
                    return None
                if e.code == 429:
                    with self._lock:
                        self._rate_limit_hits += 1
                    retry_after_hdr = e.headers.get("Retry-After")
                    try:
                        wait_s = float(retry_after_hdr) if retry_after_hdr else backoff
                    except ValueError:
                        wait_s = backoff
                    wait_s = max(wait_s, 1.0) + random.uniform(0.2, 1.2)
                    logger.warning(
                        "429 rate limit (attempt %d/%d) on %s; sleeping %.1fs",
                        attempt + 1,
                        max_retries,
                        url.split("?")[0],
                        wait_s,
                    )
                    time.sleep(wait_s)
                    backoff = min(backoff * 1.8, 60.0)
                    continue
                if e.code in (500, 502, 503, 504):
                    wait_s = backoff + random.uniform(0.2, 1.0)
                    logger.warning(
                        "HTTP %d (attempt %d/%d) on %s; sleeping %.1fs",
                        e.code,
                        attempt + 1,
                        max_retries,
                        url.split("?")[0],
                        wait_s,
                    )
                    time.sleep(wait_s)
                    backoff = min(backoff * 2.0, 60.0)
                    continue
                logger.error("HTTP %d error on %s: %s", e.code, url.split("?")[0], e.reason)
                raise
            except Exception as e:
                wait_s = backoff + random.uniform(0.2, 1.0)
                logger.warning(
                    "Network error (attempt %d/%d) on %s: %s; sleeping %.1fs",
                    attempt + 1,
                    max_retries,
                    url.split("?")[0],
                    e,
                    wait_s,
                )
                time.sleep(wait_s)
                backoff = min(backoff * 2.0, 60.0)
                continue
        raise RuntimeError(f"Max retries ({max_retries}) exceeded for {url.split('?')[0]}")

    def fetch_all_lists(self) -> list[dict[str, Any]]:
        url: str | None = "https://a.klaviyo.com/api/lists/"
        out: list[dict[str, Any]] = []
        now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
        while url:
            data = self.get_json(url)
            if not data:
                break
            for item in data.get("data", []):
                attrs = item.get("attributes", {})
                out.append(
                    {
                        "list_id": item.get("id"),
                        "name": attrs.get("name"),
                        "created": attrs.get("created"),
                        "updated": attrs.get("updated"),
                        "opt_in_process": attrs.get("opt_in_process"),
                        "loaded_at": now_ts,
                    }
                )
            url = data.get("links", {}).get("next")
        return out

    def fetch_all_segments(self) -> list[dict[str, Any]]:
        url: str | None = "https://a.klaviyo.com/api/segments/"
        out: list[dict[str, Any]] = []
        now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
        while url:
            data = self.get_json(url)
            if not data:
                break
            for item in data.get("data", []):
                attrs = item.get("attributes", {})
                raw_def = attrs.get("definition")
                out.append(
                    {
                        "segment_id": item.get("id"),
                        "name": attrs.get("name"),
                        "definition": json.dumps(raw_def) if raw_def is not None else None,
                        "created": attrs.get("created"),
                        "updated_at": attrs.get("updated"),
                        "is_active": attrs.get("is_active"),
                        "is_processing": attrs.get("is_processing"),
                        "is_starred": attrs.get("is_starred"),
                        "loaded_at": now_ts,
                    }
                )
            url = data.get("links", {}).get("next")
        return out

    def fetch_entity_profile_ids(self, entity_type: str, entity_id: str) -> tuple[str, list[str] | None, int]:
        """Paginates all profile IDs for a list or segment, resuming from the last page on 429/errors.

        Returns (entity_id, deduplicated_profile_ids_or_None_if_404, pages_fetched).
        """
        url: str | None = (
            f"https://a.klaviyo.com/api/{entity_type}/{entity_id}/relationships/profiles/?page[size]=1000"
        )
        seen: set[str] = set()
        pages = 0
        while url:
            data = self.get_json(url)
            if data is None:
                return entity_id, None, pages
            pages += 1
            for item in data.get("data", []):
                pid = item.get("id")
                if pid:
                    seen.add(pid)
            url = data.get("links", {}).get("next")
        return entity_id, list(seen), pages


def is_weekly_segment(name: str | None) -> bool:
    if not name:
        return False
    return any(name.startswith(prefix) for prefix in WEEKLY_PREFIXES)


def ensure_additive_schema(bq_mgr: BQClientManager, dry_run: bool = False) -> None:
    """Applies strictly additive schema changes for membership and definition SCD2 history."""
    bq = bq_mgr.get_client()
    ddls = [
        f"""
        ALTER TABLE `{PROJECT_ID}.{RAW_DATASET}.klaviyo_segment_membership`
        ADD COLUMN IF NOT EXISTS snapshot_id STRING;
        """,
        f"""
        ALTER TABLE `{PROJECT_ID}.{RAW_DATASET}.klaviyo_list_membership`
        ADD COLUMN IF NOT EXISTS snapshot_id STRING;
        """,
        f"""
        ALTER TABLE `{PROJECT_ID}.{RAW_DATASET}.klaviyo_segments`
        ADD COLUMN IF NOT EXISTS valid_from DATE,
        ADD COLUMN IF NOT EXISTS valid_to DATE,
        ADD COLUMN IF NOT EXISTS is_current BOOLEAN;
        """,
        f"""
        ALTER TABLE `{PROJECT_ID}.{RAW_DATASET}.klaviyo_lists`
        ADD COLUMN IF NOT EXISTS valid_from DATE,
        ADD COLUMN IF NOT EXISTS valid_to DATE,
        ADD COLUMN IF NOT EXISTS is_current BOOLEAN;
        """,
        f"""
        CREATE TABLE IF NOT EXISTS `{PROJECT_ID}.{RAW_DATASET}.klaviyo_snapshot_log` (
            snapshot_id STRING NOT NULL,
            run_at TIMESTAMP NOT NULL,
            entity_type STRING NOT NULL,
            segment_id STRING NOT NULL,
            members INT64,
            joined INT64,
            `left` INT64,
            duration_s FLOAT64,
            status STRING NOT NULL,
            definition_changed BOOLEAN
        )
        PARTITION BY DATE(run_at)
        CLUSTER BY snapshot_id, entity_type, segment_id
        OPTIONS (
            description = 'Per-segment and per-list snapshot execution log and crash-resume checkpoint for Klaviyo membership history.',
            labels = [('layer', 'raw'), ('source', 'klaviyo')]
        );
        """,
        f"""
        ALTER TABLE `{PROJECT_ID}.{RAW_DATASET}.klaviyo_snapshot_log`
        ADD COLUMN IF NOT EXISTS definition_changed BOOLEAN;
        """,
    ]
    for ddl in ddls:
        cfg = bigquery.QueryJobConfig(dry_run=dry_run, labels=JOB_LABELS)
        job = bq.query(ddl, job_config=cfg)
        if not dry_run:
            job.result()
    logger.info("Additive schema verified%s.", " (dry-run)" if dry_run else "")


def create_asof_view(bq_mgr: BQClientManager, dry_run: bool = False) -> None:
    """Creates or replaces rh_curated_Bright_Test.vw_klaviyo_segment_membership_asof and keeps vw_klaviyo_membership_current fan-out free."""
    bq = bq_mgr.get_client()
    snapshot_col = "m.snapshot_id"
    if dry_run:
        tbl = bq.get_table(f"{PROJECT_ID}.{RAW_DATASET}.klaviyo_segment_membership")
        if not any(f.name == "snapshot_id" for f in tbl.schema):
            snapshot_col = "CAST(NULL AS STRING) AS snapshot_id"
    view_sql = f"""
    CREATE OR REPLACE VIEW `{PROJECT_ID}.{CURATED_DATASET}.vw_klaviyo_segment_membership_asof`
    OPTIONS (
      description = 'Klaviyo segment membership history spells (no PII). Query as-of any date d with: WHERE valid_from <= d AND (valid_to IS NULL OR valid_to > d).',
      labels = [('layer', 'curated_view'), ('source', 'klaviyo')]
    )
    AS
    WITH latest_segments AS (
      SELECT segment_id, name
      FROM `{PROJECT_ID}.{RAW_DATASET}.klaviyo_segments`
      QUALIFY ROW_NUMBER() OVER (
        PARTITION BY segment_id
        ORDER BY is_current DESC, valid_from DESC, loaded_at DESC
      ) = 1
    )
    SELECT
      m.profile_id,
      p.customer_key,
      m.segment_id,
      s.name AS segment_name,
      m.valid_from,
      m.valid_to,
      m.is_current,
      {snapshot_col}
    FROM `{PROJECT_ID}.{RAW_DATASET}.klaviyo_segment_membership` m
    LEFT JOIN latest_segments s
      ON m.segment_id = s.segment_id
    LEFT JOIN `{PROJECT_ID}.{CURATED_DATASET}.dim_klaviyo_profile` p
      ON m.profile_id = p.profile_id
    QUALIFY ROW_NUMBER() OVER (
      PARTITION BY m.segment_id, m.profile_id, m.valid_from
      ORDER BY m.loaded_at DESC, m.snapshot_id DESC
    ) = 1;
    """
    current_view_sql = f"""
    CREATE OR REPLACE VIEW `{PROJECT_ID}.{CURATED_DATASET}.vw_klaviyo_membership_current`
    OPTIONS (
      description = 'Current Klaviyo list and segment membership per customer. Shows active stints only. No PII.',
      labels = [('layer', 'curated_view'), ('owner', 'bright_sika')]
    )
    AS
    SELECT
      p.customer_key,
      l.name AS list_or_segment_name,
      'list' AS membership_type,
      m.list_id AS list_or_segment_id,
      m.valid_from AS since
    FROM `{PROJECT_ID}.{RAW_DATASET}.klaviyo_list_membership` m
    JOIN `{PROJECT_ID}.{RAW_DATASET}.klaviyo_lists` l
      ON m.list_id = l.list_id AND l.is_current = TRUE
    JOIN `{PROJECT_ID}.{CURATED_DATASET}.dim_klaviyo_profile` p
      ON m.profile_id = p.profile_id
    WHERE m.is_current = TRUE AND p.customer_key IS NOT NULL

    UNION ALL

    SELECT
      p.customer_key,
      s.name AS list_or_segment_name,
      'segment' AS membership_type,
      m.segment_id AS list_or_segment_id,
      m.valid_from AS since
    FROM `{PROJECT_ID}.{RAW_DATASET}.klaviyo_segment_membership` m
    JOIN `{PROJECT_ID}.{RAW_DATASET}.klaviyo_segments` s
      ON m.segment_id = s.segment_id AND s.is_current = TRUE
    JOIN `{PROJECT_ID}.{CURATED_DATASET}.dim_klaviyo_profile` p
      ON m.profile_id = p.profile_id
    WHERE m.is_current = TRUE AND p.customer_key IS NOT NULL;
    """
    for sql in (view_sql, current_view_sql):
        cfg = bigquery.QueryJobConfig(dry_run=dry_run, labels=JOB_LABELS)
        job = bq.query(sql, job_config=cfg)
        if not dry_run:
            job.result()
    logger.info(
        "Views `vw_klaviyo_segment_membership_asof` and `vw_klaviyo_membership_current` %s.",
        "dry-run validated" if dry_run else "created/updated",
    )


def sync_metadata_scd2(
    bq_mgr: BQClientManager,
    table_name: str,
    id_col: str,
    rows: list[dict[str, Any]],
    schema: list[bigquery.SchemaField],
    run_date: datetime.date,
    dry_run: bool = False,
) -> tuple[int, set[str]]:
    """Change-only SCD Type 2 sync for klaviyo_segments and klaviyo_lists. Never overwrites history.

    Returns (bytes_loaded, def_changed_ids) where def_changed_ids contains segment_ids whose
    `definition` changed since the last active row (empty set for lists).
    """
    if not rows or dry_run:
        return 0, set()
    bq = bq_mgr.get_client()
    table_id = f"{PROJECT_ID}.{RAW_DATASET}.{table_name}"
    temp_table_id = f"{PROJECT_ID}.{RAW_DATASET}._tmp_meta_{table_name}_{int(time.time()*1000)}"
    load_cfg = bigquery.LoadJobConfig(
        schema=schema,
        write_disposition="WRITE_TRUNCATE",
        labels=JOB_LABELS,
    )
    load_job = bq.load_table_from_json(rows, temp_table_id, job_config=load_cfg)
    load_job.result()
    bytes_loaded = load_job.output_bytes or 0

    is_segments = table_name == "klaviyo_segments"
    if is_segments:
        change_cond = (
            "COALESCE(T.definition, '') != COALESCE(S.definition, '') "
            "OR COALESCE(T.name, '') != COALESCE(S.name, '') "
            "OR T.is_active IS DISTINCT FROM S.is_active"
        )
    else:
        change_cond = (
            "COALESCE(T.name, '') != COALESCE(S.name, '') "
            "OR COALESCE(T.opt_in_process, '') != COALESCE(S.opt_in_process, '')"
        )

    def_changed_ids: set[str] = set()
    try:
        if is_segments:
            q_def = f"""
            SELECT T.segment_id
            FROM `{table_id}` T
            JOIN `{temp_table_id}` S ON T.segment_id = S.segment_id
            WHERE T.is_current = TRUE
              AND COALESCE(T.definition, '') != COALESCE(S.definition, '')
            """
            def_changed_ids = {
                r.segment_id
                for r in bq.query(q_def, job_config=bigquery.QueryJobConfig(labels=JOB_LABELS)).result()
            }

        # 1. Close current rows whose tracked attributes changed or that were deleted in Klaviyo
        close_sql = f"""
        UPDATE `{table_id}` T
        SET valid_to = @run_date,
            is_current = FALSE
        WHERE T.is_current = TRUE
          AND (
            NOT EXISTS (SELECT 1 FROM `{temp_table_id}` S WHERE S.{id_col} = T.{id_col})
            OR EXISTS (
              SELECT 1 FROM `{temp_table_id}` S
              WHERE S.{id_col} = T.{id_col} AND ({change_cond})
            )
          );
        """
        close_job = bq.query(
            close_sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=[bigquery.ScalarQueryParameter("run_date", "DATE", run_date)],
                labels=JOB_LABELS,
            ),
        )
        close_job.result()
        closed_cnt = close_job.num_dml_affected_rows or 0

        # 2. Insert new current rows for brand-new or changed entities (unchanged rows untouched)
        cols = [f.name for f in schema]
        insert_cols = ", ".join(cols + ["valid_from", "valid_to", "is_current"])
        select_cols = ", ".join([f"S.{c}" for c in cols] + ["@run_date", "CAST(NULL AS DATE)", "TRUE"])
        insert_sql = f"""
        INSERT INTO `{table_id}` ({insert_cols})
        SELECT {select_cols}
        FROM `{temp_table_id}` S
        WHERE NOT EXISTS (
          SELECT 1 FROM `{table_id}` T
          WHERE T.{id_col} = S.{id_col} AND T.is_current = TRUE
        );
        """
        ins_job = bq.query(
            insert_sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=[bigquery.ScalarQueryParameter("run_date", "DATE", run_date)],
                labels=JOB_LABELS,
            ),
        )
        ins_job.result()
        inserted_cnt = ins_job.num_dml_affected_rows or 0

        logger.info(
            "SCD2 synced %s: closed=%d, inserted=%d, def_changed=%d",
            table_name,
            closed_cnt,
            inserted_cnt,
            len(def_changed_ids),
        )
    finally:
        bq.delete_table(temp_table_id, not_found_ok=True)
    return bytes_loaded, def_changed_ids


def get_completed_entities(bq_mgr: BQClientManager, snapshot_id: str, entity_type: str) -> set[str]:
    """Returns entity IDs already logged with status='SUCCESS' for this snapshot_id."""
    bq = bq_mgr.get_client()
    sql = f"""
    SELECT DISTINCT segment_id
    FROM `{PROJECT_ID}.{RAW_DATASET}.klaviyo_snapshot_log`
    WHERE snapshot_id = @snapshot_id
      AND entity_type = @entity_type
      AND status IN ('SUCCESS', 'NOT_FOUND_404')
    """
    cfg = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id),
            bigquery.ScalarQueryParameter("entity_type", "STRING", entity_type),
        ],
        labels=JOB_LABELS,
    )
    try:
        return {row.segment_id for row in bq.query(sql, job_config=cfg).result()}
    except Exception:
        return set()


def get_existing_12nov_entity_ids(bq_mgr: BQClientManager, table_name: str, id_col: str) -> set[str]:
    """Returns all distinct entity IDs present in the membership table so nothing from 12 Nov is missed."""
    bq = bq_mgr.get_client()
    sql = f"SELECT DISTINCT {id_col} AS eid FROM `{PROJECT_ID}.{RAW_DATASET}.{table_name}` WHERE is_current = TRUE"
    return {row.eid for row in bq.query(sql, job_config=bigquery.QueryJobConfig(labels=JOB_LABELS)).result()}


def log_snapshot_entity(
    bq_mgr: BQClientManager,
    snapshot_id: str,
    run_at: datetime.datetime,
    entity_type: str,
    entity_id: str,
    members: int,
    joined: int,
    left: int,
    duration_s: float,
    status: str,
    definition_changed: bool = False,
) -> None:
    bq = bq_mgr.get_client()
    sql = f"""
    INSERT INTO `{PROJECT_ID}.{RAW_DATASET}.klaviyo_snapshot_log`
      (snapshot_id, run_at, entity_type, segment_id, members, joined, `left`, duration_s, status, definition_changed)
    VALUES
      (@snapshot_id, @run_at, @entity_type, @segment_id, @members, @joined, @left_cnt, @duration_s, @status, @definition_changed)
    """
    cfg = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id),
            bigquery.ScalarQueryParameter("run_at", "TIMESTAMP", run_at),
            bigquery.ScalarQueryParameter("entity_type", "STRING", entity_type),
            bigquery.ScalarQueryParameter("segment_id", "STRING", entity_id),
            bigquery.ScalarQueryParameter("members", "INT64", members),
            bigquery.ScalarQueryParameter("joined", "INT64", joined),
            bigquery.ScalarQueryParameter("left_cnt", "INT64", left),
            bigquery.ScalarQueryParameter("duration_s", "FLOAT64", round(duration_s, 2)),
            bigquery.ScalarQueryParameter("status", "STRING", status),
            bigquery.ScalarQueryParameter("definition_changed", "BOOL", definition_changed),
        ],
        labels=JOB_LABELS,
    )
    bq.query(sql, job_config=cfg).result()


def commit_entity_changes(
    bq_mgr: BQClientManager,
    entity_type: str,
    table_name: str,
    id_col: str,
    entity_id: str,
    profile_ids: list[str] | None,
    run_date: datetime.date,
    snapshot_id: str,
    entity_duration_s: float,
    definition_changed: bool = False,
) -> dict[str, Any]:
    """Commits change-only SCD2 updates for a single segment or list and logs to klaviyo_snapshot_log."""
    t_commit = time.time()
    bq = bq_mgr.get_client()
    now_ts = datetime.datetime.now(datetime.timezone.utc)
    table_id = f"{PROJECT_ID}.{RAW_DATASET}.{table_name}"

    if profile_ids is None:
        # Entity was deleted in Klaviyo (404): close open spells as of run_date (12 Nov remains intact)
        expire_sql = f"""
        UPDATE `{table_id}`
        SET valid_to = @run_date,
            is_current = FALSE,
            loaded_at = @now_ts
        WHERE {id_col} = @eid
          AND is_current = TRUE
        """
        cfg = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("run_date", "DATE", run_date),
                bigquery.ScalarQueryParameter("now_ts", "TIMESTAMP", now_ts),
                bigquery.ScalarQueryParameter("eid", "STRING", entity_id),
            ],
            labels=JOB_LABELS,
        )
        exp_job = bq.query(expire_sql, job_config=cfg)
        exp_job.result()
        left_cnt = exp_job.num_dml_affected_rows or 0
        bytes_proc = exp_job.total_bytes_processed or 0
        total_dur = entity_duration_s + (time.time() - t_commit)
        log_snapshot_entity(
            bq_mgr, snapshot_id, now_ts, entity_type, entity_id, 0, 0, left_cnt, total_dur, "NOT_FOUND_404", definition_changed
        )
        return {
            "status": "NOT_FOUND_404",
            "members": 0,
            "joined": 0,
            "left": left_cnt,
            "bytes_processed": bytes_proc,
            "bytes_loaded": 0,
        }

    members = len(profile_ids)
    bytes_processed = 0
    bytes_loaded = 0

    if members == 0:
        # Close any open spells for this entity
        expire_sql = f"""
        UPDATE `{table_id}`
        SET valid_to = @run_date,
            is_current = FALSE,
            loaded_at = @now_ts
        WHERE {id_col} = @eid
          AND is_current = TRUE
        """
        cfg = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("run_date", "DATE", run_date),
                bigquery.ScalarQueryParameter("now_ts", "TIMESTAMP", now_ts),
                bigquery.ScalarQueryParameter("eid", "STRING", entity_id),
            ],
            labels=JOB_LABELS,
        )
        exp_job = bq.query(expire_sql, job_config=cfg)
        exp_job.result()
        left_cnt = exp_job.num_dml_affected_rows or 0
        joined_cnt = 0
        bytes_processed += exp_job.total_bytes_processed or 0
    else:
        safe_eid = "".join(c if c.isalnum() else "_" for c in entity_id)
        temp_table_id = f"{PROJECT_ID}.{RAW_DATASET}._tmp_mem_{entity_type}_{safe_eid}_{int(time.time()*1000)}"
        ndjson_bytes = ("\n".join(f'{{"profile_id":"{pid}"}}' for pid in profile_ids) + "\n").encode("utf-8")
        load_cfg = bigquery.LoadJobConfig(
            schema=[bigquery.SchemaField("profile_id", "STRING", mode="REQUIRED")],
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition="WRITE_TRUNCATE",
            labels=JOB_LABELS,
        )
        try:
            load_job = bq.load_table_from_file(io.BytesIO(ndjson_bytes), temp_table_id, job_config=load_cfg)
            load_job.result()
            bytes_loaded += load_job.output_bytes or len(ndjson_bytes)

            # 1. Close spells for profiles that left (valid_to = run_date, is_current = FALSE)
            expire_sql = f"""
            UPDATE `{table_id}` T
            SET valid_to = @run_date,
                is_current = FALSE,
                loaded_at = @now_ts
            WHERE T.{id_col} = @eid
              AND T.is_current = TRUE
              AND NOT EXISTS (
                SELECT 1 FROM `{temp_table_id}` S
                WHERE S.profile_id = T.profile_id
              )
            """
            exp_cfg = bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("run_date", "DATE", run_date),
                    bigquery.ScalarQueryParameter("now_ts", "TIMESTAMP", now_ts),
                    bigquery.ScalarQueryParameter("eid", "STRING", entity_id),
                ],
                labels=JOB_LABELS,
            )
            exp_job = bq.query(expire_sql, job_config=exp_cfg)
            exp_job.result()
            left_cnt = exp_job.num_dml_affected_rows or 0
            bytes_processed += exp_job.total_bytes_processed or 0

            # 2. Insert new spells for profiles that joined (unchanged rows are never rewritten)
            insert_sql = f"""
            INSERT INTO `{table_id}`
              (profile_id, {id_col}, valid_from, valid_to, is_current, snapshot_date, loaded_at, snapshot_id)
            SELECT
              S.profile_id, @eid, @run_date, CAST(NULL AS DATE), TRUE, @run_date, @now_ts, @snapshot_id
            FROM `{temp_table_id}` S
            WHERE NOT EXISTS (
              SELECT 1 FROM `{table_id}` T
              WHERE T.{id_col} = @eid
                AND T.profile_id = S.profile_id
                AND T.is_current = TRUE
            )
            """
            ins_cfg = bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("eid", "STRING", entity_id),
                    bigquery.ScalarQueryParameter("run_date", "DATE", run_date),
                    bigquery.ScalarQueryParameter("now_ts", "TIMESTAMP", now_ts),
                    bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id),
                ],
                labels=JOB_LABELS,
            )
            ins_job = bq.query(insert_sql, job_config=ins_cfg)
            ins_job.result()
            joined_cnt = ins_job.num_dml_affected_rows or 0
            bytes_processed += ins_job.total_bytes_processed or 0
        finally:
            bq.delete_table(temp_table_id, not_found_ok=True)

    total_dur = entity_duration_s + (time.time() - t_commit)
    log_snapshot_entity(
        bq_mgr, snapshot_id, now_ts, entity_type, entity_id, members, joined_cnt, left_cnt, total_dur, "SUCCESS", definition_changed
    )
    return {
        "status": "SUCCESS",
        "members": members,
        "joined": joined_cnt,
        "left": left_cnt,
        "bytes_processed": bytes_processed,
        "bytes_loaded": bytes_loaded,
    }


def process_entity_group(
    klaviyo: KlaviyoClient,
    bq_mgr: BQClientManager,
    entity_type: str,
    api_resource: str,
    table_name: str,
    id_col: str,
    entity_ids: list[str],
    run_date: datetime.date,
    snapshot_id: str,
    workers: int,
    dry_run: bool,
    def_changed_ids: set[str] | None = None,
) -> dict[str, int]:
    completed_ids = get_completed_entities(bq_mgr, snapshot_id, entity_type)
    pending_ids = [eid for eid in entity_ids if eid not in completed_ids]

    logger.info(
        "[%s] Total target: %d | Already completed for %s: %d | Pending: %d",
        entity_type,
        len(entity_ids),
        snapshot_id,
        len(completed_ids),
        len(pending_ids),
    )

    stats = {
        "completed": 0,
        "skipped": len(completed_ids),
        "failed": 0,
        "not_found": 0,
        "total_members": 0,
        "total_joined": 0,
        "total_left": 0,
        "bytes_processed": 0,
        "bytes_loaded": 0,
    }

    if dry_run or not pending_ids:
        return stats

    def _fetch_one(eid: str) -> tuple[str, list[str] | None, int, float]:
        t0 = time.time()
        _, pids, pages = klaviyo.fetch_entity_profile_ids(api_resource, eid)
        return eid, pids, pages, time.time() - t0

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_fetch_one, eid): eid for eid in pending_ids}
        for future in as_completed(futures):
            eid = futures[future]
            try:
                eid, pids, pages, fetch_dur = future.result()
                res = commit_entity_changes(
                    bq_mgr=bq_mgr,
                    entity_type=entity_type,
                    table_name=table_name,
                    id_col=id_col,
                    entity_id=eid,
                    profile_ids=pids,
                    run_date=run_date,
                    snapshot_id=snapshot_id,
                    entity_duration_s=fetch_dur,
                    definition_changed=(eid in (def_changed_ids or set())),
                )
                done += 1
                if res["status"] == "NOT_FOUND_404":
                    stats["not_found"] += 1
                else:
                    stats["completed"] += 1
                stats["total_members"] += res["members"]
                stats["total_joined"] += res["joined"]
                stats["total_left"] += res["left"]
                stats["bytes_processed"] += res["bytes_processed"]
                stats["bytes_loaded"] += res["bytes_loaded"]

                if done % 10 == 0 or done == len(pending_ids):
                    logger.info(
                        "[%s] Progress %d/%d | members=%s joined=+%s left=-%s | 429s=%d",
                        entity_type,
                        done,
                        len(pending_ids),
                        f"{stats['total_members']:,}",
                        f"{stats['total_joined']:,}",
                        f"{stats['total_left']:,}",
                        klaviyo.rate_limit_hits,
                    )
            except Exception as e:
                done += 1
                stats["failed"] += 1
                logger.error("[%s] FAILED entity %s: %s", entity_type, eid, e)
                try:
                    log_snapshot_entity(
                        bq_mgr,
                        snapshot_id,
                        datetime.datetime.now(datetime.timezone.utc),
                        entity_type,
                        eid,
                        0,
                        0,
                        0,
                        0.0,
                        f"ERROR: {str(e)[:200]}",
                    )
                except Exception:
                    pass

    return stats


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Klaviyo segment & list membership history loader.")
    p.add_argument("--dry-run", action="store_true", help="Validate schema/views/metadata without writing.")
    p.add_argument(
        "--scope",
        choices=["all", "weekly", "monthly"],
        default="all",
        help="all: all lists + all segments; weekly: all lists + USE:/LS/MC segments; monthly: remaining segments.",
    )
    p.add_argument("--run-date", default=None, help="Override run date (YYYY-MM-DD). Defaults to today UK.")
    p.add_argument("--snapshot-id", default=None, help="Override snapshot_id (for resuming a specific run).")
    p.add_argument("--workers", type=int, default=6, help="Concurrent Klaviyo API fetch workers (default 6).")
    p.add_argument("--entities", default="lists,segments", help="Comma-separated: lists,segments")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    t_start = time.time()

    run_date = (
        datetime.date.fromisoformat(args.run_date)
        if args.run_date
        else datetime.datetime.now(UK_TZ).date()
    )
    snapshot_id = args.snapshot_id or f"{run_date.isoformat()}_{args.scope}"
    entities_requested = {e.strip().lower() for e in args.entities.split(",") if e.strip()}

    logger.info(
        "Starting Klaviyo membership history loader | run_date=%s | snapshot_id=%s | scope=%s | dry_run=%s | workers=%d",
        run_date.isoformat(),
        snapshot_id,
        args.scope,
        args.dry_run,
        args.workers,
    )

    bq_mgr = BQClientManager()
    api_key = fetch_klaviyo_api_key()
    klaviyo = KlaviyoClient(api_key)

    # 1. Ensure additive schema & as-of view
    ensure_additive_schema(bq_mgr, dry_run=args.dry_run)
    create_asof_view(bq_mgr, dry_run=args.dry_run)

    # 2. Refresh lists & segments metadata
    lists = klaviyo.fetch_all_lists()
    segments = klaviyo.fetch_all_segments()
    logger.info("Fetched metadata from Klaviyo API: %d lists, %d segments.", len(lists), len(segments))

    list_schema = [
        bigquery.SchemaField("list_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("name", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("created", "TIMESTAMP", mode="NULLABLE"),
        bigquery.SchemaField("updated", "TIMESTAMP", mode="NULLABLE"),
        bigquery.SchemaField("opt_in_process", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("loaded_at", "TIMESTAMP", mode="REQUIRED"),
    ]
    seg_schema = [
        bigquery.SchemaField("segment_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("name", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("definition", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("created", "TIMESTAMP", mode="NULLABLE"),
        bigquery.SchemaField("updated_at", "TIMESTAMP", mode="NULLABLE"),
        bigquery.SchemaField("is_active", "BOOLEAN", mode="NULLABLE"),
        bigquery.SchemaField("is_processing", "BOOLEAN", mode="NULLABLE"),
        bigquery.SchemaField("is_starred", "BOOLEAN", mode="NULLABLE"),
        bigquery.SchemaField("loaded_at", "TIMESTAMP", mode="REQUIRED"),
    ]
    meta_bytes = 0
    l_bytes, _ = sync_metadata_scd2(
        bq_mgr, "klaviyo_lists", "list_id", lists, list_schema, run_date=run_date, dry_run=args.dry_run
    )
    s_bytes, def_changed_ids = sync_metadata_scd2(
        bq_mgr, "klaviyo_segments", "segment_id", segments, seg_schema, run_date=run_date, dry_run=args.dry_run
    )
    meta_bytes += l_bytes + s_bytes

    # 3. Determine target lists & segments (union of current API + existing open spells)
    existing_list_ids = get_existing_12nov_entity_ids(bq_mgr, "klaviyo_list_membership", "list_id")
    existing_seg_ids = get_existing_12nov_entity_ids(bq_mgr, "klaviyo_segment_membership", "segment_id")

    list_map = {x["list_id"]: x.get("name") for x in lists if x.get("list_id")}
    seg_map = {x["segment_id"]: x.get("name") for x in segments if x.get("segment_id")}

    all_list_ids = sorted(set(list_map.keys()) | existing_list_ids)
    all_seg_ids = sorted(set(seg_map.keys()) | existing_seg_ids)

    if args.scope == "all":
        target_list_ids = all_list_ids if "lists" in entities_requested else []
        target_seg_ids = all_seg_ids if "segments" in entities_requested else []
    elif args.scope == "weekly":
        target_list_ids = all_list_ids if "lists" in entities_requested else []
        target_seg_ids = (
            [sid for sid in all_seg_ids if is_weekly_segment(seg_map.get(sid))]
            if "segments" in entities_requested
            else []
        )
    else:  # monthly
        target_list_ids = []
        target_seg_ids = (
            [sid for sid in all_seg_ids if not is_weekly_segment(seg_map.get(sid))]
            if "segments" in entities_requested
            else []
        )

    logger.info(
        "Scope '%s' resolved: %d lists, %d segments.",
        args.scope,
        len(target_list_ids),
        len(target_seg_ids),
    )

    list_stats = process_entity_group(
        klaviyo=klaviyo,
        bq_mgr=bq_mgr,
        entity_type="list",
        api_resource="lists",
        table_name="klaviyo_list_membership",
        id_col="list_id",
        entity_ids=target_list_ids,
        run_date=run_date,
        snapshot_id=snapshot_id,
        workers=args.workers,
        dry_run=args.dry_run,
    )

    seg_stats = process_entity_group(
        klaviyo=klaviyo,
        bq_mgr=bq_mgr,
        entity_type="segment",
        api_resource="segments",
        table_name="klaviyo_segment_membership",
        id_col="segment_id",
        entity_ids=target_seg_ids,
        run_date=run_date,
        snapshot_id=snapshot_id,
        workers=args.workers,
        dry_run=args.dry_run,
        def_changed_ids=def_changed_ids,
    )

    elapsed = time.time() - t_start
    total_bytes_loaded = meta_bytes + list_stats["bytes_loaded"] + seg_stats["bytes_loaded"]
    total_bytes_processed = list_stats["bytes_processed"] + seg_stats["bytes_processed"]

    summary = {
        "snapshot_id": snapshot_id,
        "run_date": run_date.isoformat(),
        "scope": args.scope,
        "dry_run": args.dry_run,
        "duration_s": round(elapsed, 1),
        "rate_limit_429_hits": klaviyo.rate_limit_hits,
        "lists": list_stats,
        "segments": seg_stats,
        "total_bytes_loaded": total_bytes_loaded,
        "total_bytes_processed": total_bytes_processed,
    }
    print("=" * 70)
    print("KLAVIYO MEMBERSHIP HISTORY SYNC SUMMARY")
    print(json.dumps(summary, indent=2))
    print("=" * 70)

    if list_stats["failed"] > 0 or seg_stats["failed"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
