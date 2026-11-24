"""Backfill Klaviyo Events from 2025-01-01 to 2026-08-13.

Concurrent metric fetching with ThreadPoolExecutor(max_workers=6).
Checks _klaviyo_loader_checkpoints to skip completed days (resumable).
De-duplicates on event_id via MERGE.
"""

import argparse
import datetime
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Tuple
from google.cloud import bigquery
from google.oauth2.credentials import Credentials

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("events_backfill_2025")

PROJECT_ID = "rh-ga4-491819"
LOCATION = "europe-west2"
TABLE_EVENTS = f"{PROJECT_ID}.rh_raw_Bright_Test.klaviyo_events"
TABLE_CHECKPOINTS = f"{PROJECT_ID}.rh_raw_Bright_Test._klaviyo_loader_checkpoints"
SA = f"rh-data-pipeline-{PROJECT_ID}@{PROJECT_ID}.iam.gserviceaccount.com"
REVISION = "2026-07-15"

# 18 Target Metrics (Email, SMS, Orders)
TARGET_METRICS = {
    # Email (10)
    "TK5Edc": "Received Email",
    "VxvxHF": "Opened Email",
    "XjVrea": "Clicked Email",
    "Yvkg82": "Clicked email to unsubscribe",
    "W5TjYU": "Dropped Email",
    "Uhtsur": "Bounced Email",
    "Sv3yXW": "Marked Email as Spam",
    "VDPnH4": "Subscribed to Email Marketing",
    "QXshrr": "Unsubscribed from Email Marketing",
    "TDsEF7": "Unsubscribed from List",
    # SMS (6)
    "XH4GNB": "Sent Text Message",
    "WxDRUK": "Received Text Message",
    "Yk5Kre": "Clicked Text Message",
    "SjM4ha": "Failed to Deliver Text Message",
    "VUCPi8": "Subscribed to Text Messaging Marketing",
    "U8cVMD": "Unsubscribed from Text Messaging Marketing",
    # Orders (2)
    "UwesM7": "Placed Order",
    "RDZETY": "Refunded Order",
}

class GCloudCredentials(Credentials):
    def __init__(self):
        token = subprocess.check_output(
            f"gcloud.cmd auth print-access-token --impersonate-service-account={SA}",
            shell=True, text=True
        ).strip()
        super().__init__(token)
        self.expiry = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=50)

    def refresh(self, request):
        logger.info("Refreshing GCP access token via gcloud...")
        token = None
        for attempt in range(60):
            try:
                token = subprocess.check_output(
                    f"gcloud.cmd auth print-access-token --impersonate-service-account={SA}",
                    shell=True, text=True
                ).strip()
                break
            except subprocess.CalledProcessError as e:
                logger.warning(f"Token refresh failed (attempt {attempt+1}/60): {e}. Sleeping 30s...")
                time.sleep(30)
        if not token:
            raise RuntimeError("Could not refresh GCP token after 60 attempts (~30 min).")
        self.token = token
        self.expiry = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=50)

_bq_client = None
_completed_events_days = None

def get_bq_client() -> bigquery.Client:
    global _bq_client
    if _bq_client is None:
        _bq_client = bigquery.Client(project=PROJECT_ID, location=LOCATION, credentials=GCloudCredentials())
    return _bq_client

def get_completed_days() -> set:
    global _completed_events_days
    if _completed_events_days is None:
        bq = get_bq_client()
        query = f"""
        SELECT DISTINCT CAST(date AS STRING) AS dt 
        FROM `{TABLE_CHECKPOINTS}`
        WHERE step = 'events'
        """
        rows = list(bq.query(query).result())
        _completed_events_days = {r["dt"] for r in rows}
        logger.info(f"Loaded {len(_completed_events_days)} existing completed event checkpoints from BQ.")
    return _completed_events_days

def is_day_completed(day_str: str) -> bool:
    return day_str in get_completed_days()

def record_checkpoint(day_str: str, step: str, row_count: int):
    bq = get_bq_client()
    query = f"""
    INSERT INTO `{TABLE_CHECKPOINTS}` (date, step, completed_at, row_count)
    VALUES ('{day_str}', '{step}', CURRENT_TIMESTAMP(), {row_count})
    """
    bq.query(query).result()
    if step == "events":
        get_completed_days().add(day_str)

cmd = [
    "gcloud.cmd", "secrets", "versions", "access", "latest",
    "--secret=klaviyo-api-key",
    f"--project={PROJECT_ID}",
    f"--impersonate-service-account={SA}"
]
api_key = subprocess.check_output(cmd, text=True).strip()

headers = {
    "Authorization": f"Klaviyo-API-Key {api_key}",
    "accept": "application/vnd.api+json",
    "content-type": "application/vnd.api+json",
    "revision": REVISION,
}

def make_request(url: str, max_retries: int = 40) -> dict:
    backoff = 2.0
    for attempt in range(max_retries):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry_after = float(e.headers.get("Retry-After", backoff))
                logger.warning(f"429 rate limit on {url[:60]}, sleeping {retry_after:.1f}s...")
                time.sleep(retry_after)
                backoff = min(backoff * 2, 60.0)
                continue
            elif e.code in (500, 502, 503, 504):
                logger.warning(f"{e.code} error, sleeping {backoff:.1f}s...")
                time.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            else:
                logger.error(f"HTTP {e.code} error on {url}: {e.reason}")
                raise
        except Exception as e:
            logger.warning(f"Network error on {url[:60]}: {e}, sleeping {backoff:.1f}s (attempt {attempt+1}/{max_retries})...")
            time.sleep(backoff)
            backoff = min(backoff * 1.5, 30.0)
            continue
    raise RuntimeError(f"Max retries exceeded for {url}")

def merge_events(bq: bigquery.Client, rows: list, day_str: str, dry_run: bool = False) -> int:
    if not rows:
        return 0
    temp_table_id = f"{PROJECT_ID}.rh_raw_Bright_Test._tmp_ev_bf25_{day_str.replace('-', '')}_{int(time.time()*1000)}"
    schema = [
        bigquery.SchemaField("event_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("metric_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("metric_name", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("event_ts", "TIMESTAMP", mode="NULLABLE"),
        bigquery.SchemaField("event_date", "DATE", mode="NULLABLE"),
        bigquery.SchemaField("profile_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("campaign_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("flow_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("message_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("value_gbp", "NUMERIC", mode="NULLABLE"),
        bigquery.SchemaField("loaded_at", "TIMESTAMP", mode="REQUIRED"),
        bigquery.SchemaField("is_machine_open", "BOOLEAN", mode="NULLABLE"),
    ]
    load_batch = 50000
    for i in range(0, len(rows), load_batch):
        batch = rows[i:i + load_batch]
        disposition = "WRITE_TRUNCATE" if i == 0 else "WRITE_APPEND"
        job_config = bigquery.LoadJobConfig(schema=schema, write_disposition=disposition)
        load_job = bq.load_table_from_json(batch, temp_table_id, job_config=job_config)
        load_job.result()

    merge_sql = f"""
    MERGE `{TABLE_EVENTS}` T
    USING `{temp_table_id}` S
    ON T.event_date = DATE '{day_str}' AND T.event_id = S.event_id
    WHEN MATCHED THEN
      UPDATE SET
        metric_id = S.metric_id,
        metric_name = S.metric_name,
        event_ts = S.event_ts,
        profile_id = S.profile_id,
        campaign_id = S.campaign_id,
        flow_id = S.flow_id,
        message_id = S.message_id,
        value_gbp = S.value_gbp,
        loaded_at = S.loaded_at,
        is_machine_open = S.is_machine_open
    WHEN NOT MATCHED THEN
      INSERT (event_id, metric_id, metric_name, event_ts, event_date, profile_id, campaign_id, flow_id, message_id, value_gbp, loaded_at, is_machine_open)
      VALUES (S.event_id, S.metric_id, S.metric_name, S.event_ts, S.event_date, S.profile_id, S.campaign_id, S.flow_id, S.message_id, S.value_gbp, S.loaded_at, S.is_machine_open);
    """
    try:
        if dry_run:
            q_job = bq.query(merge_sql, job_config=bigquery.QueryJobConfig(dry_run=True))
            logger.info(
                f"[{day_str}] DRY-RUN MERGE bytes processed: {q_job.total_bytes_processed:,} bytes "
                f"({q_job.total_bytes_processed / (1024*1024):.2f} MB)"
            )
            return 0
        q_job = bq.query(merge_sql)
        q_job.result()
        logger.info(
            f"[{day_str}] Single daily MERGE processed {q_job.total_bytes_processed:,} bytes "
            f"(billed {q_job.total_bytes_billed:,} bytes)"
        )
    finally:
        bq.delete_table(temp_table_id, not_found_ok=True)
    return len(rows)

def fetch_metric_events(day_str: str, m_id: str, m_name: str, start_iso: str, end_iso: str, now_ts: str) -> list:
    filter_str = f'equals(metric_id,"{m_id}"),greater-or-equal(datetime,{start_iso}),less-than(datetime,{end_iso})'
    url = f"https://a.klaviyo.com/api/events/?filter={filter_str}&page[size]=500"
    metric_rows = []

    while url:
        data = make_request(url)
        items = data.get("data", [])
        for ev in items:
            ev_id = ev.get("id")
            attrs = ev.get("attributes", {})
            props = attrs.get("event_properties", {})
            rel = ev.get("relationships", {})

            raw_machine = props.get("machine_open")
            is_machine = bool(raw_machine) if raw_machine is not None else None

            val_gbp = None
            if m_id in ("UwesM7", "RDZETY"):
                raw_val = props.get("$value") or props.get("value")
                if raw_val is not None:
                    try:
                        val_gbp = float(raw_val)
                    except (ValueError, TypeError):
                        pass

            metric_rows.append({
                "event_id": ev_id,
                "metric_id": m_id,
                "metric_name": m_name,
                "event_ts": attrs.get("datetime"),
                "event_date": day_str,
                "profile_id": rel.get("profile", {}).get("data", {}).get("id"),
                "campaign_id": props.get("$campaign"),
                "flow_id": props.get("$flow"),
                "message_id": props.get("$message"),
                "value_gbp": val_gbp,
                "loaded_at": now_ts,
                "is_machine_open": is_machine,
            })
        url = data.get("links", {}).get("next")

    return metric_rows

def load_day_events(day_str: str, force: bool = False, dry_run_merge: bool = False) -> int:
    if not force and is_day_completed(day_str):
        logger.info(f"[{day_str}] Already completed in checkpoints. Skipping.")
        return 0

    t_day_start = time.time()
    start_iso = f"{day_str}T00:00:00Z"
    end_iso = f"{(datetime.date.fromisoformat(day_str) + datetime.timedelta(days=1)).isoformat()}T00:00:00Z"
    now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()

    all_rows = []
    # Fetch 18 metrics concurrently with 6 workers
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {
            executor.submit(fetch_metric_events, day_str, m_id, m_name, start_iso, end_iso, now_ts): (m_id, m_name)
            for m_id, m_name in TARGET_METRICS.items()
        }
        for future in as_completed(futures):
            m_id, m_name = futures[future]
            m_rows = future.result()
            all_rows.extend(m_rows)

    bq_client = get_bq_client()
    total_loaded = merge_events(bq_client, all_rows, day_str, dry_run=dry_run_merge)

    if not dry_run_merge:
        if not is_day_completed(day_str):
            record_checkpoint(day_str, "events", total_loaded)
        elapsed = time.time() - t_day_start
        logger.info(f"[{day_str}] Completed day in {elapsed:.1f}s: {total_loaded:,} events merged.")
    return total_loaded

def reload_curated_range(bq: bigquery.Client, start_dt: str, end_dt: str) -> int:
    """Reload fact_klaviyo_event partitions for [start_dt, end_dt] from raw klaviyo_events."""
    reload_sql = f"""
    BEGIN TRANSACTION;
    DELETE FROM `{PROJECT_ID}.rh_curated_Bright_Test.fact_klaviyo_event`
    WHERE event_date BETWEEN DATE '{start_dt}' AND DATE '{end_dt}';

    INSERT INTO `{PROJECT_ID}.rh_curated_Bright_Test.fact_klaviyo_event`
    (
      event_id, event_date, event_ts, metric_name, profile_id, customer_key,
      match_method, campaign_id, flow_id, message_id, send_type,
      is_machine_open, klaviyo_value_gbp, loaded_at
    )
    SELECT
      e.event_id, e.event_date, e.event_ts, e.metric_name, e.profile_id, d.customer_key,
      COALESCE(d.match_method, 'unmatched') AS match_method,
      e.campaign_id, e.flow_id, e.message_id,
      IF(e.campaign_id IS NOT NULL, 'campaign', IF(e.flow_id IS NOT NULL, 'flow', 'other')) AS send_type,
      COALESCE(e.is_machine_open, FALSE) AS is_machine_open,
      e.value_gbp AS klaviyo_value_gbp,
      CURRENT_TIMESTAMP() AS loaded_at
    FROM `{PROJECT_ID}.rh_raw_Bright_Test.klaviyo_events` e
    LEFT JOIN `{PROJECT_ID}.rh_curated_Bright_Test.dim_klaviyo_profile` d USING (profile_id)
    WHERE e.event_date BETWEEN DATE '{start_dt}' AND DATE '{end_dt}'
    QUALIFY ROW_NUMBER() OVER (PARTITION BY e.event_id ORDER BY e.loaded_at DESC) = 1;
    COMMIT TRANSACTION;
    """
    dry = bq.query(reload_sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
    logger.info(f"[curated reload {start_dt}..{end_dt}] dry-run bytes={dry.total_bytes_processed:,}")
    q_job = bq.query(reload_sql)
    q_job.result()
    logger.info(f"[curated reload {start_dt}..{end_dt}] completed (billed {q_job.total_bytes_billed:,} bytes).")
    return 1


def run_chunk(chunk_name: str, start_dt: str, end_dt: str, force: bool = False, dry_run_merge: bool = False) -> int:
    logger.info(f"=== Starting Chunk: {chunk_name} ({start_dt} to {end_dt}) ===")
    curr = datetime.date.fromisoformat(start_dt)
    end = datetime.date.fromisoformat(end_dt)
    days = []
    while curr <= end:
        days.append(curr.isoformat())
        curr += datetime.timedelta(days=1)

    chunk_rows = 0
    t0 = time.time()
    for d in days:
        chunk_rows += load_day_events(d, force=force, dry_run_merge=dry_run_merge)

    if not dry_run_merge:
        if chunk_rows > 0:
            reload_curated_range(get_bq_client(), start_dt, end_dt)
        if not force:
            record_checkpoint(end_dt, f"chunk_{chunk_name}", chunk_rows)
    logger.info(f"=== Chunk {chunk_name} Completed in {time.time()-t0:.1f}s: {chunk_rows:,} rows ===")
    return chunk_rows

def main():
    parser = argparse.ArgumentParser(description="Klaviyo Events Backfill")
    parser.add_argument("--start-date", default="2025-01-01", help="YYYY-MM-DD")
    parser.add_argument("--end-date", default="2026-08-13", help="YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="Re-run days even if already checkpointed")
    parser.add_argument("--dry-run-merge", action="store_true", help="Load temp table and dry-run MERGE without mutating target")
    parser.add_argument("--reload-curated-only", action="store_true", help="Only reload fact_klaviyo_event from raw klaviyo_events for --start-date..--end-date")
    args = parser.parse_args()

    if args.reload_curated_only:
        reload_curated_range(get_bq_client(), args.start_date, args.end_date)
        return

    t_start = time.time()
    logger.info(f"Starting Klaviyo Events Backfill ({args.start_date} to {args.end_date})...")

    # Generate monthly chunks
    s_date = datetime.date.fromisoformat(args.start_date)
    e_date = datetime.date.fromisoformat(args.end_date)
    curr = s_date

    total_rows = 0
    while curr <= e_date:
        # Month start is curr
        # Month end is min(last day of month, e_date)
        if curr.month == 12:
            next_month = datetime.date(curr.year + 1, 1, 1)
        else:
            next_month = datetime.date(curr.year, curr.month + 1, 1)
        chunk_end = min(next_month - datetime.timedelta(days=1), e_date)
        chunk_name = f"{curr.year}_{curr.month:02d}"

        rows = run_chunk(chunk_name, curr.isoformat(), chunk_end.isoformat(), force=args.force, dry_run_merge=args.dry_run_merge)
        total_rows += rows
        curr = next_month

    total_time = time.time() - t_start
    logger.info("=" * 60)
    logger.info(f"BACKFILL COMPLETE: {total_rows:,} events backfilled across {args.start_date} to {args.end_date} in {total_time/60.0:.1f}m.")
    logger.info("=" * 60)

if __name__ == "__main__":
    main()
