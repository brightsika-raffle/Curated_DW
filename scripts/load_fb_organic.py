#!/usr/bin/env python3
"""
Facebook Organic Page & Post Insights Loader -> BigQuery (rh_raw_Bright_Test)
Graph API Version: v26.0

Reads Meta System User token from Secret Manager (`meta-access-token`, version `latest`)
into memory only; never prints, logs, or stores any token.
Uses idempotent MERGE into:
  - rh_raw_Bright_Test.social_fb_page_daily
  - rh_raw_Bright_Test.social_fb_posts
  - rh_raw_Bright_Test.social_fb_post_insights_daily
  - rh_raw_Bright_Test.social_ingest_log
"""

import argparse
import base64
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timezone, timedelta

PROJECT = "rh-ga4-491819"
LOCATION = "europe-west2"
RAW_DATASET = "rh_raw_Bright_Test"
SA = "rh-data-pipeline-rh-ga4-491819@rh-ga4-491819.iam.gserviceaccount.com"
SECRET_ID = "meta-access-token"
GRAPH_API_VERSION = "v26.0"
PAGE_ID = "1347622338681161"


def uk_offset(dt_utc: datetime.datetime) -> timedelta:
    """Exact Europe/London UTC offset (BST = UTC+1 from last Sunday Mar 01:00 UTC to last Sunday Oct 01:00 UTC)."""
    y = dt_utc.year
    # Last Sunday in March
    mar31 = datetime.datetime(y, 3, 31, 1, 0, tzinfo=timezone.utc)
    bst_start = mar31 - timedelta(days=(mar31.weekday() + 1) % 7)
    # Last Sunday in October
    oct31 = datetime.datetime(y, 10, 31, 1, 0, tzinfo=timezone.utc)
    bst_end = oct31 - timedelta(days=(oct31.weekday() + 1) % 7)
    return timedelta(hours=1) if bst_start <= dt_utc < bst_end else timedelta(0)


def to_uk_date(dt_utc: datetime.datetime) -> datetime.date:
    return (dt_utc + uk_offset(dt_utc)).date()


def uk_midnight_to_utc_ts(d: datetime.date) -> int:
    approx_utc = datetime.datetime(d.year, d.month, d.day, 0, 0, tzinfo=timezone.utc)
    off = uk_offset(approx_utc)
    return int((approx_utc - off).timestamp())

PAGE_METRICS = [
    "page_follows",
    "page_daily_follows_unique",
    "page_daily_unfollows_unique",
    "page_total_media_view_unique",
    "page_media_view",
    "page_views_total",
    "page_post_engagements",
    "page_video_views",
    "page_video_views_organic",
]

POST_METRICS = [
    "post_total_media_view_unique",
    "post_media_view",
    "post_clicks",
    "post_reactions_by_type_total",
    "post_activity_by_action_type",
    "post_video_views",
]


def mask_token(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"(access_token=)[^&\s\"']+", r"\1[REDACTED]", str(text))


def get_gcp_access_token() -> str:
    env = os.environ.copy()
    env["CLOUDSDK_METRICS_ENVIRONMENT"] = "datacloud.antigravity"
    cmd = ["cmd.exe", "/c", "gcloud.cmd"] if sys.platform.startswith("win") else ["gcloud"]
    out = subprocess.check_output(
        cmd + ["auth", "print-access-token", f"--impersonate-service-account={SA}"],
        text=True,
        env=env,
    )
    return out.strip().splitlines()[-1].strip()


def get_meta_token(gcp_token: str) -> str:
    url = f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets/{SECRET_ID}/versions/latest:access"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {gcp_token}"})
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tok = base64.b64decode(data["payload"]["data"]).decode("utf-8").strip()
    if not tok:
        raise RuntimeError("Empty meta-access-token from Secret Manager")
    return tok


def graph_get(path: str, token: str, params: dict | None = None, max_retries: int = 3, timeout: int = 30) -> dict:
    p = dict(params or {})
    p["access_token"] = token
    if path.startswith("https://"):
        url = path
    else:
        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{path.lstrip('/')}?{urllib.parse.urlencode(p)}"

    last_err = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": "RH-Organic-Loader/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = mask_token(e.read().decode("utf-8", errors="replace"))
            err_code = None
            try:
                err_code = json.loads(body).get("error", {}).get("code")
            except Exception:
                pass
            if err_code in (4, 17, 32, 613) or e.code == 429:
                last_err = RuntimeError(f"Rate limit (code={err_code}, HTTP {e.code}): {body}")
                if attempt < max_retries:
                    wait_s = 15 * (2 ** attempt)
                    print(f"  Rate limit (code={err_code}), retry {attempt + 1}/{max_retries} after {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                raise last_err
            raise RuntimeError(f"Graph API HTTP {e.code} (code={err_code}): {body}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = RuntimeError(f"Network/timeout error: {mask_token(str(e))}")
            if attempt < max_retries:
                wait_s = 10 * (2 ** attempt)
                print(f"  Timeout/network error, retry {attempt + 1}/{max_retries} after {wait_s}s...")
                time.sleep(wait_s)
                continue
            raise last_err
    raise last_err or RuntimeError("Graph API failed after retries")


def bq_query(gcp_token: str, sql: str, dry_run: bool = False, query_params: list | None = None) -> dict:
    payload = {
        "query": sql,
        "useLegacySql": False,
        "location": LOCATION,
        "dryRun": dry_run,
        "labels": {"datacloud": "antigravity"},
    }
    if query_params:
        payload["parameterMode"] = "NAMED"
        payload["queryParameters"] = query_params
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT}/queries",
        data=body,
        headers={"Authorization": f"Bearer {gcp_token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"BigQuery HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}")


def bq_run_checked(gcp_token: str, label: str, sql: str, max_bytes: int = 2 * 1024**3) -> dict:
    dry = bq_query(gcp_token, sql, dry_run=True)
    nbytes = int(dry.get("totalBytesProcessed", 0))
    print(f"  [BQ dry-run] {label}: {nbytes:,} bytes")
    if nbytes > max_bytes:
        raise RuntimeError(f"Query '{label}' exceeds 2 GB dry-run limit ({nbytes:,} bytes)")
    return bq_query(gcp_token, sql, dry_run=False)


def ensure_tables(gcp_token: str):
    ddls = [
        (
            "DDL social_fb_page_daily",
            f"""
            CREATE TABLE IF NOT EXISTS `{PROJECT}.{RAW_DATASET}.social_fb_page_daily` (
              date DATE,
              page_id STRING,
              followers INT64,
              daily_follows INT64,
              daily_unfollows INT64,
              follower_change INT64,
              reach INT64,
              organic_reach INT64,
              paid_reach INT64,
              impressions INT64,
              organic_impressions INT64,
              paid_impressions INT64,
              page_views INT64,
              engagements INT64,
              video_views INT64,
              video_views_organic INT64,
              loaded_at TIMESTAMP
            )
            PARTITION BY date
            CLUSTER BY page_id
            OPTIONS (description = "Daily Facebook Page organic insights from Meta Graph API v26.0.")
            """,
        ),
        (
            "ALTER social_fb_page_daily add organic/paid columns",
            f"""
            ALTER TABLE `{PROJECT}.{RAW_DATASET}.social_fb_page_daily`
              ADD COLUMN IF NOT EXISTS organic_reach INT64
                OPTIONS (description = "Estimated daily organic reach: reach * organic_impressions / (organic_impressions + paid_impressions), since v26 page_total_media_view_unique ignores breakdown=is_from_ads."),
              ADD COLUMN IF NOT EXISTS paid_reach INT64
                OPTIONS (description = "Estimated daily paid reach: reach - organic_reach."),
              ADD COLUMN IF NOT EXISTS organic_impressions INT64
                OPTIONS (description = "Daily organic page views from Meta Graph API v26.0 page_media_view (breakdown=is_from_ads, is_from_ads=0)."),
              ADD COLUMN IF NOT EXISTS paid_impressions INT64
                OPTIONS (description = "Daily paid page views from Meta Graph API v26.0 page_media_view (breakdown=is_from_ads, is_from_ads=1).")
            """,
        ),
        (
            "DDL social_fb_posts",
            f"""
            CREATE TABLE IF NOT EXISTS `{PROJECT}.{RAW_DATASET}.social_fb_posts` (
              post_id STRING,
              page_id STRING,
              created_time TIMESTAMP,
              created_date DATE,
              post_type STRING,
              permalink STRING,
              message_preview STRING,
              loaded_at TIMESTAMP
            )
            CLUSTER BY page_id, created_date
            OPTIONS (description = "Facebook Page posts metadata from Meta Graph API v26.0.")
            """,
        ),
        (
            "DDL social_fb_post_insights_daily",
            f"""
            CREATE TABLE IF NOT EXISTS `{PROJECT}.{RAW_DATASET}.social_fb_post_insights_daily` (
              snapshot_date DATE,
              post_id STRING,
              reach INT64,
              impressions INT64,
              reactions INT64,
              comments INT64,
              shares INT64,
              clicks INT64,
              engagements INT64,
              video_views INT64,
              loaded_at TIMESTAMP
            )
            PARTITION BY snapshot_date
            CLUSTER BY post_id
            OPTIONS (description = "Daily snapshots of lifetime Facebook Post insights from Meta Graph API v26.0.")
            """,
        ),
        (
            "DDL social_ingest_log",
            f"""
            CREATE TABLE IF NOT EXISTS `{PROJECT}.{RAW_DATASET}.social_ingest_log` (
              run_at TIMESTAMP,
              platform STRING,
              start_date DATE,
              end_date DATE,
              page_daily_rows INT64,
              posts_rows INT64,
              post_insights_rows INT64,
              status STRING,
              error STRING
            )
            OPTIONS (description = "Ingestion run log for organic social loaders.")
            """,
        ),
    ]
    for label, ddl in ddls:
        bq_run_checked(gcp_token, label, ddl)


def get_page_token(system_token: str) -> str:
    acc = graph_get("me/accounts", system_token, {"fields": "id,name,access_token"})
    for p in acc.get("data", []):
        if p.get("id") == PAGE_ID:
            return p["access_token"]
    raise RuntimeError(f"Page {PAGE_ID} not found in /me/accounts")


def fetch_insights_resilient(
    path: str,
    page_token: str,
    metrics: list[str],
    extra_params: dict,
    refused_metrics: set[str],
) -> list[dict]:
    active = [m for m in metrics if m not in refused_metrics]
    if not active:
        return []
    params = dict(extra_params)
    params["metric"] = ",".join(active)
    try:
        return graph_get(path, page_token, params).get("data", [])
    except RuntimeError as e:
        if "code=100" not in str(e) and "valid insights metric" not in str(e).lower():
            raise
        # Fall back to per-metric requests to isolate and skip any refused/deprecated metric
        series_all = []
        for m in active:
            p_one = dict(extra_params)
            p_one["metric"] = m
            try:
                series_all.extend(graph_get(path, page_token, p_one).get("data", []))
            except RuntimeError as me:
                if "code=100" in str(me) or "valid insights metric" in str(me).lower():
                    refused_metrics.add(m)
                    print(f"  [metric refused/deprecated] Skipping {m}: {me}")
                else:
                    raise
        return series_all


def fetch_page_daily(
    page_token: str,
    start_date: datetime.date,
    end_date: datetime.date,
    refused_metrics: set[str] | None = None,
) -> list[dict]:
    # Meta daily buckets use Pacific Time end_time (08:00/07:00 UTC next day).
    # Query in <=30-day chunks with a 1-day buffer on both sides, then filter exact date range.
    if refused_metrics is None:
        refused_metrics = set()
    by_date: dict[str, dict] = {}
    chunk_start = start_date
    while chunk_start <= end_date:
        chunk_end = min(chunk_start + datetime.timedelta(days=29), end_date)
        since_str = (chunk_start - datetime.timedelta(days=1)).isoformat()
        until_str = (chunk_end + datetime.timedelta(days=2)).isoformat()
        series_list = fetch_insights_resilient(
            f"{PAGE_ID}/insights",
            page_token,
            PAGE_METRICS,
            {"period": "day", "since": since_str, "until": until_str},
            refused_metrics,
        )
        for series in series_list:
            if series.get("period") and series.get("period") != "day":
                continue
            mname = series.get("name")
            for pt in series.get("values", []):
                end_time = pt.get("end_time", "")
                if not end_time:
                    continue
                dt = datetime.datetime.fromisoformat(end_time.replace("+0000", "+00:00"))
                metric_date = (dt - datetime.timedelta(days=1)).date()
                if metric_date < start_date or metric_date > end_date:
                    continue
                dkey = metric_date.isoformat()
                row = by_date.setdefault(dkey, {"date": dkey, "page_id": PAGE_ID})
                val = pt.get("value")
                if isinstance(val, (int, float)):
                    row[mname] = int(val)
        # Fetch organic vs paid breakdown via page_media_view (breakdown=is_from_ads)
        split_series = fetch_insights_resilient(
            f"{PAGE_ID}/insights",
            page_token,
            ["page_media_view"],
            {"period": "day", "breakdown": "is_from_ads", "since": since_str, "until": until_str},
            refused_metrics,
        )
        for series in split_series:
            if series.get("period") and series.get("period") != "day":
                continue
            for pt in series.get("values", []):
                end_time = pt.get("end_time", "")
                if not end_time:
                    continue
                dt = datetime.datetime.fromisoformat(end_time.replace("+0000", "+00:00"))
                metric_date = (dt - datetime.timedelta(days=1)).date()
                if metric_date < start_date or metric_date > end_date:
                    continue
                dkey = metric_date.isoformat()
                row = by_date.setdefault(dkey, {"date": dkey, "page_id": PAGE_ID})
                val = pt.get("value")
                is_ads = str(pt.get("is_from_ads", ""))
                if isinstance(val, (int, float)):
                    if is_ads == "0":
                        row["organic_impressions"] = int(val)
                    elif is_ads == "1":
                        row["paid_impressions"] = int(val)
        chunk_start = chunk_end + datetime.timedelta(days=1)

    rows = []
    for dkey in sorted(by_date.keys()):
        r = by_date[dkey]
        df = r.get("page_daily_follows_unique")
        du = r.get("page_daily_unfollows_unique")
        fchg = (df - du) if (df is not None and du is not None) else None
        reach = r.get("page_total_media_view_unique")
        impr = r.get("page_media_view")
        org_impr = r.get("organic_impressions")
        paid_impr = r.get("paid_impressions")
        # If one bucket is absent on a day where page_media_view exists, default missing bucket to 0
        if org_impr is not None or paid_impr is not None:
            org_impr = org_impr or 0
            paid_impr = paid_impr or 0
        org_reach = None
        paid_reach = None
        if reach is not None and org_impr is not None and paid_impr is not None:
            denom = org_impr + paid_impr
            if denom > 0:
                org_reach = int(round(reach * (org_impr / denom)))
                paid_reach = reach - org_reach
            else:
                org_reach = 0
                paid_reach = 0
        rows.append(
            {
                "date": dkey,
                "page_id": PAGE_ID,
                "followers": r.get("page_follows"),
                "daily_follows": df,
                "daily_unfollows": du,
                "follower_change": fchg,
                "reach": reach,
                "organic_reach": org_reach,
                "paid_reach": paid_reach,
                "impressions": impr,
                "organic_impressions": org_impr,
                "paid_impressions": paid_impr,
                "page_views": r.get("page_views_total"),
                "engagements": r.get("page_post_engagements"),
                "video_views": r.get("page_video_views"),
                "video_views_organic": r.get("page_video_views_organic"),
            }
        )
    return rows


def fetch_posts(page_token: str, start_date: datetime.date, end_date: datetime.date) -> list[dict]:
    # Paginate /published_posts (Page-authored, published posts & reels) using Unix timestamps for [start_date 00:00 UK, end_date+1 00:00 UK]
    since_ts = uk_midnight_to_utc_ts(start_date)
    end_next = end_date + datetime.timedelta(days=1)
    until_ts = uk_midnight_to_utc_ts(end_next)

    posts = []
    res = graph_get(
        f"{PAGE_ID}/published_posts",
        page_token,
        {
            "fields": "id,created_time,permalink_url,message,status_type,shares",
            "since": str(since_ts),
            "until": str(until_ts),
            "limit": "100",
        },
    )
    while True:
        for p in res.get("data", []):
            ct_raw = p.get("created_time", "")
            ct_dt = datetime.datetime.fromisoformat(ct_raw.replace("+0000", "+00:00"))
            uk_date = to_uk_date(ct_dt.astimezone(timezone.utc))
            if uk_date < start_date or uk_date > end_date:
                continue
            msg = (p.get("message") or "").replace("\r", " ").replace("\n", " ").strip()
            posts.append(
                {
                    "post_id": p["id"],
                    "page_id": PAGE_ID,
                    "created_time": ct_dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00"),
                    "created_date": uk_date.isoformat(),
                    "post_type": p.get("status_type") or "unknown",
                    "permalink": p.get("permalink_url") or "",
                    "message_preview": msg[:100],
                    "node_shares": int((p.get("shares") or {}).get("count", 0)),
                }
            )
        next_url = (res.get("paging") or {}).get("next")
        if not next_url:
            break
        res = graph_get(next_url, page_token)
    return posts


def fetch_post_insights(
    page_token: str,
    posts: list[dict],
    snapshot_date: datetime.date,
    refused_metrics: set[str] | None = None,
) -> list[dict]:
    if refused_metrics is None:
        refused_metrics = set()
    rows = []
    snap_str = snapshot_date.isoformat()
    for p in posts:
        pid = p["post_id"]
        series_list = fetch_insights_resilient(
            f"{pid}/insights",
            page_token,
            POST_METRICS,
            {"period": "lifetime"},
            refused_metrics,
        )
        mvals = {}
        for series in series_list:
            # Guard against Graph API returning both period='lifetime' and period='day'
            if series.get("period") and series.get("period") != "lifetime":
                continue
            vals = series.get("values", [])
            if vals:
                mvals[series["name"]] = vals[0].get("value")

        rx_map = mvals.get("post_reactions_by_type_total") or {}
        act_map = mvals.get("post_activity_by_action_type") or {}
        reactions = sum(int(v) for v in rx_map.values()) if isinstance(rx_map, dict) and rx_map else int(act_map.get("like", 0) if isinstance(act_map, dict) else 0)
        comments = int(act_map.get("comment", 0)) if isinstance(act_map, dict) else 0
        shares = int(act_map.get("share", 0)) if isinstance(act_map, dict) else 0
        if shares == 0 and p.get("node_shares", 0) > 0:
            shares = p["node_shares"]
        clicks = int(mvals.get("post_clicks") or 0)
        reach = int(mvals.get("post_total_media_view_unique") or 0)
        impressions = int(mvals.get("post_media_view") or 0)
        video_views = int(mvals.get("post_video_views") or 0)
        engagements = reactions + comments + shares + clicks

        rows.append(
            {
                "snapshot_date": snap_str,
                "post_id": pid,
                "reach": reach,
                "impressions": impressions,
                "reactions": reactions,
                "comments": comments,
                "shares": shares,
                "clicks": clicks,
                "engagements": engagements,
                "video_views": video_views,
            }
        )
    return rows


def sql_literal(val, col_type="STRING") -> str:
    if val is None:
        return f"CAST(NULL AS {col_type})"
    if col_type == "INT64":
        return str(int(val))
    if col_type == "DATE":
        return f"DATE '{val}'"
    if col_type == "TIMESTAMP":
        return f"TIMESTAMP '{val}'"
    escaped = str(val).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def merge_page_daily(gcp_token: str, rows: list[dict]):
    if not rows:
        return
    structs = []
    for r in rows:
        structs.append(
            "STRUCT("
            f"{sql_literal(r['date'], 'DATE')} AS date, "
            f"{sql_literal(r['page_id'])} AS page_id, "
            f"{sql_literal(r['followers'], 'INT64')} AS followers, "
            f"{sql_literal(r['daily_follows'], 'INT64')} AS daily_follows, "
            f"{sql_literal(r['daily_unfollows'], 'INT64')} AS daily_unfollows, "
            f"{sql_literal(r['follower_change'], 'INT64')} AS follower_change, "
            f"{sql_literal(r['reach'], 'INT64')} AS reach, "
            f"{sql_literal(r['organic_reach'], 'INT64')} AS organic_reach, "
            f"{sql_literal(r['paid_reach'], 'INT64')} AS paid_reach, "
            f"{sql_literal(r['impressions'], 'INT64')} AS impressions, "
            f"{sql_literal(r['organic_impressions'], 'INT64')} AS organic_impressions, "
            f"{sql_literal(r['paid_impressions'], 'INT64')} AS paid_impressions, "
            f"{sql_literal(r['page_views'], 'INT64')} AS page_views, "
            f"{sql_literal(r['engagements'], 'INT64')} AS engagements, "
            f"{sql_literal(r['video_views'], 'INT64')} AS video_views, "
            f"{sql_literal(r['video_views_organic'], 'INT64')} AS video_views_organic)"
        )
    sql = f"""
    MERGE `{PROJECT}.{RAW_DATASET}.social_fb_page_daily` T
    USING UNNEST([{', '.join(structs)}]) S
    ON T.date = S.date AND T.page_id = S.page_id
    WHEN MATCHED THEN UPDATE SET
      followers = S.followers,
      daily_follows = S.daily_follows,
      daily_unfollows = S.daily_unfollows,
      follower_change = S.follower_change,
      reach = S.reach,
      organic_reach = S.organic_reach,
      paid_reach = S.paid_reach,
      impressions = S.impressions,
      organic_impressions = S.organic_impressions,
      paid_impressions = S.paid_impressions,
      page_views = S.page_views,
      engagements = S.engagements,
      video_views = S.video_views,
      video_views_organic = S.video_views_organic,
      loaded_at = CURRENT_TIMESTAMP()
    WHEN NOT MATCHED THEN INSERT (
      date, page_id, followers, daily_follows, daily_unfollows, follower_change,
      reach, organic_reach, paid_reach, impressions, organic_impressions, paid_impressions,
      page_views, engagements, video_views, video_views_organic, loaded_at
    ) VALUES (
      S.date, S.page_id, S.followers, S.daily_follows, S.daily_unfollows, S.follower_change,
      S.reach, S.organic_reach, S.paid_reach, S.impressions, S.organic_impressions, S.paid_impressions,
      S.page_views, S.engagements, S.video_views, S.video_views_organic, CURRENT_TIMESTAMP()
    )
    """
    bq_run_checked(gcp_token, f"MERGE social_fb_page_daily ({len(rows)} rows)", sql)


def merge_posts(gcp_token: str, rows: list[dict]):
    if not rows:
        return
    structs = []
    for r in rows:
        structs.append(
            "STRUCT("
            f"{sql_literal(r['post_id'])} AS post_id, "
            f"{sql_literal(r['page_id'])} AS page_id, "
            f"{sql_literal(r['created_time'], 'TIMESTAMP')} AS created_time, "
            f"{sql_literal(r['created_date'], 'DATE')} AS created_date, "
            f"{sql_literal(r['post_type'])} AS post_type, "
            f"{sql_literal(r['permalink'])} AS permalink, "
            f"{sql_literal(r['message_preview'])} AS message_preview)"
        )
    sql = f"""
    MERGE `{PROJECT}.{RAW_DATASET}.social_fb_posts` T
    USING UNNEST([{', '.join(structs)}]) S
    ON T.post_id = S.post_id
    WHEN MATCHED THEN UPDATE SET
      page_id = S.page_id,
      created_time = S.created_time,
      created_date = S.created_date,
      post_type = S.post_type,
      permalink = S.permalink,
      message_preview = S.message_preview,
      loaded_at = CURRENT_TIMESTAMP()
    WHEN NOT MATCHED THEN INSERT (
      post_id, page_id, created_time, created_date, post_type, permalink, message_preview, loaded_at
    ) VALUES (
      S.post_id, S.page_id, S.created_time, S.created_date, S.post_type, S.permalink, S.message_preview, CURRENT_TIMESTAMP()
    )
    """
    bq_run_checked(gcp_token, f"MERGE social_fb_posts ({len(rows)} rows)", sql)


def merge_post_insights(gcp_token: str, rows: list[dict]):
    if not rows:
        return
    structs = []
    for r in rows:
        structs.append(
            "STRUCT("
            f"{sql_literal(r['snapshot_date'], 'DATE')} AS snapshot_date, "
            f"{sql_literal(r['post_id'])} AS post_id, "
            f"{sql_literal(r['reach'], 'INT64')} AS reach, "
            f"{sql_literal(r['impressions'], 'INT64')} AS impressions, "
            f"{sql_literal(r['reactions'], 'INT64')} AS reactions, "
            f"{sql_literal(r['comments'], 'INT64')} AS comments, "
            f"{sql_literal(r['shares'], 'INT64')} AS shares, "
            f"{sql_literal(r['clicks'], 'INT64')} AS clicks, "
            f"{sql_literal(r['engagements'], 'INT64')} AS engagements, "
            f"{sql_literal(r['video_views'], 'INT64')} AS video_views)"
        )
    sql = f"""
    MERGE `{PROJECT}.{RAW_DATASET}.social_fb_post_insights_daily` T
    USING UNNEST([{', '.join(structs)}]) S
    ON T.snapshot_date = S.snapshot_date AND T.post_id = S.post_id
    WHEN MATCHED THEN UPDATE SET
      reach = S.reach,
      impressions = S.impressions,
      reactions = S.reactions,
      comments = S.comments,
      shares = S.shares,
      clicks = S.clicks,
      engagements = S.engagements,
      video_views = S.video_views,
      loaded_at = CURRENT_TIMESTAMP()
    WHEN NOT MATCHED THEN INSERT (
      snapshot_date, post_id, reach, impressions, reactions, comments, shares, clicks, engagements, video_views, loaded_at
    ) VALUES (
      S.snapshot_date, S.post_id, S.reach, S.impressions, S.reactions, S.comments, S.shares, S.clicks, S.engagements, S.video_views, CURRENT_TIMESTAMP()
    )
    """
    bq_run_checked(gcp_token, f"MERGE social_fb_post_insights_daily ({len(rows)} rows)", sql)


def log_ingest(gcp_token: str, start_date: datetime.date, end_date: datetime.date, n_page: int, n_posts: int, n_ins: int, status: str, error: str = ""):
    sql = f"""
    INSERT INTO `{PROJECT}.{RAW_DATASET}.social_ingest_log`
    (run_at, platform, start_date, end_date, page_daily_rows, posts_rows, post_insights_rows, status, error)
    VALUES (
      CURRENT_TIMESTAMP(), 'Facebook',
      DATE '{start_date.isoformat()}', DATE '{end_date.isoformat()}',
      {n_page}, {n_posts}, {n_ins},
      {sql_literal(status)}, {sql_literal(mask_token(error))}
    )
    """
    bq_run_checked(gcp_token, "INSERT social_ingest_log", sql)


def iter_weeks(start_date: datetime.date, end_date: datetime.date):
    cur = start_date
    while cur <= end_date:
        # Align to Sunday end-of-week (Monday=0 .. Sunday=6)
        days_to_sun = 6 - cur.weekday()
        wk_end = min(cur + datetime.timedelta(days=days_to_sun), end_date)
        yield cur, wk_end
        cur = wk_end + datetime.timedelta(days=1)


def main():
    uk_today = to_uk_date(datetime.datetime.now(timezone.utc))
    default_end = uk_today - datetime.timedelta(days=1)

    parser = argparse.ArgumentParser(description="Load Facebook organic Page & Post insights to BigQuery.")
    parser.add_argument("--start-date", default="2026-08-31", help="Start date YYYY-MM-DD (inclusive, UK)")
    parser.add_argument("--end-date", default=default_end.isoformat(), help="End date YYYY-MM-DD (inclusive, UK)")
    args = parser.parse_args()

    start_date = datetime.date.fromisoformat(args.start_date)
    end_date = datetime.date.fromisoformat(args.end_date)
    t0 = time.time()

    print(f"Facebook Organic Loader (weekly chunks): {start_date} to {end_date} (UK complete day)")
    gcp_token = get_gcp_access_token()
    ensure_tables(gcp_token)

    sys_token = get_meta_token(gcp_token)
    page_token = get_page_token(sys_token)

    refused_metrics: set[str] = set()
    skipped_weeks: list[tuple[str, str]] = []
    tot_page = 0
    tot_posts = 0
    tot_ins = 0

    for wk_start, wk_end in iter_weeks(start_date, end_date):
        try:
            page_rows = fetch_page_daily(page_token, wk_start, wk_end, refused_metrics)
            post_rows = fetch_posts(page_token, wk_start, wk_end)
            post_ins_rows = fetch_post_insights(page_token, post_rows, end_date, refused_metrics)

            merge_page_daily(gcp_token, page_rows)
            merge_posts(gcp_token, post_rows)
            merge_post_insights(gcp_token, post_ins_rows)

            tot_page += len(page_rows)
            tot_posts += len(post_rows)
            tot_ins += len(post_ins_rows)
            n_total = len(page_rows) + len(post_rows) + len(post_ins_rows)
            print(
                f"week {wk_start.isoformat()} done, {n_total} rows "
                f"(page_daily={len(page_rows)}, posts={len(post_rows)}, post_insights={len(post_ins_rows)})",
                flush=True,
            )
        except Exception as e:
            safe_err = mask_token(str(e))
            skipped_weeks.append((wk_start.isoformat(), safe_err))
            print(f"week {wk_start.isoformat()} SKIPPED: {safe_err}", flush=True)
            continue

    status = "SUCCESS" if not skipped_weeks else "PARTIAL"
    err_summary = "; ".join(f"{w}: {err}" for w, err in skipped_weeks)
    log_ingest(gcp_token, start_date, end_date, tot_page, tot_posts, tot_ins, status, err_summary)

    elapsed = time.time() - t0
    print(
        f"Done in {elapsed:.1f}s ({status}): page_daily={tot_page}, posts={tot_posts}, "
        f"post_insights={tot_ins}, skipped_weeks={len(skipped_weeks)}, refused_metrics={sorted(refused_metrics)}"
    )


if __name__ == "__main__":
    main()
