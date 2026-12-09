"""Per-user Managed KB data source with ACL for rag-managed-kb.

Creates ``rag-managed-kb-{user}-s3`` (e.g. ``rag-managed-kb-ksdyb-s3``) when
missing, scoped to ``docs/rag-managed-kb/{user}/documents/markdown/``, with
``aclEnabled=true``, then starts ingestion sync — Documents OCR markdown only
(originals under ``…/documents/docs/`` stay outside the KB prefix).
"""

from __future__ import annotations

import json
import logging
import time
import traceback
from typing import Any

import boto3

from application import utils
from application.services import kb_acl

logger = logging.getLogger("user_kb")

SHARED_DS_NAME = f"{kb_acl.PROJECT_NAME}-s3"


def project_name() -> str:
    return (utils.config.get("projectName") or kb_acl.PROJECT_NAME).strip()


def user_docs_prefix(user_id: str | None) -> str:
    """S3 inclusion prefix: ``docs/rag-managed-kb/{segment}/documents/markdown/``."""
    segment = utils.sanitize_user_path_segment(user_id) or kb_acl.storage_segment(
        user_id or "default"
    )
    return f"{kb_acl.docs_prefix()}{segment}/documents/markdown/"


def user_data_source_name(user_id: str | None) -> str:
    segment = utils.sanitize_user_path_segment(user_id) or "default"
    raw = f"{project_name()}-{segment}-s3"
    return utils.sanitize_data_source_name(raw)


def resolve_knowledge_base_id() -> str | None:
    kb_id = (
        utils.knowledge_base_id
        or utils.config.get("knowledge_base_id")
        or ""
    ).strip()
    return kb_id or None


def _bedrock_agent():
    return boto3.client(
        service_name="bedrock-agent",
        region_name=utils.bedrock_region or utils.config.get("region") or "us-west-2",
    )


def _account_id() -> str:
    account = str(utils.accountId or utils.config.get("accountId") or "").strip()
    if account:
        return account
    return boto3.client("sts").get_caller_identity()["Account"]


def _parse_connector_params(connector: dict[str, Any]) -> dict[str, Any]:
    params = connector.get("connectorParameters") or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            params = {}
    return params if isinstance(params, dict) else {}


def _managed_ds_configuration(
    *,
    bucket: str,
    account_id: str,
    prefixes: list[str],
    acl_uri: str,
) -> dict[str, Any]:
    return {
        "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
        "managedKnowledgeBaseConnectorConfiguration": {
            "mediaExtractionConfiguration": {
                "imageExtractionConfiguration": {
                    "imageExtractionStatus": "ENABLED"
                },
                "audioExtractionConfiguration": {
                    "audioExtractionStatus": "ENABLED"
                },
                "videoExtractionConfiguration": {
                    "videoExtractionStatus": "ENABLED"
                },
            },
            "deletionProtectionConfiguration": {
                "deletionProtectionStatus": "DISABLED",
            },
            "connectorParameters": {
                "type": "S3",
                "version": "1",
                "aclEnabled": True,
                "connectionConfiguration": {
                    "bucketName": bucket,
                    "bucketOwnerAccountId": account_id,
                },
                "filterConfiguration": {
                    "inclusionPrefixes": prefixes,
                },
                "aclConfiguration": {
                    "globalAccessControlListS3Uri": acl_uri,
                },
            },
        },
    }


def _wait_data_source_available(
    client,
    knowledge_base_id: str,
    data_source_id: str,
    *,
    timeout_sec: int = 300,
) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        details = client.get_data_source(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=data_source_id,
        )
        status = (details.get("dataSource") or {}).get("status") or ""
        if status in ("AVAILABLE", "ACTIVE"):
            return
        if status in ("FAILED", "DELETE_UNSUCCESSFUL"):
            raise RuntimeError(
                f"Data source {data_source_id} entered status: {status}"
            )
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for data source {data_source_id}")


def _refresh_acl(user_id: str) -> str:
    bucket = (utils.s3_bucket or utils.config.get("s3_bucket") or "").strip()
    if not bucket:
        raise RuntimeError("s3_bucket is not configured")
    s3 = boto3.client(
        "s3",
        region_name=utils.bedrock_region or utils.config.get("region") or "us-west-2",
    )
    uri = kb_acl.ensure_global_acl_file(s3, bucket, user_id)
    utils.config["global_acl_uri"] = uri
    utils.config["acl_enabled"] = True
    return uri


def ensure_user_data_source(user_id: str) -> dict[str, Any]:
    """Ensure ``rag-managed-kb-{user}-s3`` exists for this user's docs prefix.

    Returns ``knowledge_base_id``, ``data_source_id``, ``data_source_name``,
    ``prefix``, ``created``.
    """
    if not kb_acl.acl_identity(user_id):
        raise ValueError("user_id is required for per-user data source")

    kb_id = resolve_knowledge_base_id()
    if not kb_id:
        raise RuntimeError("knowledge_base_id is not configured")

    bucket = (utils.s3_bucket or utils.config.get("s3_bucket") or "").strip()
    if not bucket:
        raise RuntimeError("s3_bucket is not configured")

    account_id = _account_id()
    prefix = user_docs_prefix(user_id)
    ds_name = user_data_source_name(user_id)
    acl_uri = _refresh_acl(user_id)

    client = _bedrock_agent()
    kb_details = client.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]
    kb_status = (kb_details.get("status") or "").upper()
    if kb_status not in {"ACTIVE", "AVAILABLE"}:
        raise RuntimeError(
            f"Knowledge Base {kb_id} is {kb_status}; cannot manage user data source"
        )

    listed = client.list_data_sources(knowledgeBaseId=kb_id, maxResults=100)
    for summary in listed.get("dataSourceSummaries") or []:
        name = summary.get("name") or ""
        if name != ds_name:
            continue
        ds_id = summary["dataSourceId"]
        details = client.get_data_source(
            knowledgeBaseId=kb_id, dataSourceId=ds_id
        )["dataSource"]
        connector = (
            details.get("dataSourceConfiguration", {})
            .get("managedKnowledgeBaseConnectorConfiguration", {})
        )
        params = _parse_connector_params(connector)
        connection = params.get("connectionConfiguration") or {}
        filters = params.get("filterConfiguration") or {}
        existing_prefixes = list(filters.get("inclusionPrefixes") or [])
        acl_cfg = params.get("aclConfiguration") or {}
        bucket_ok = connection.get("bucketName") == bucket
        prefix_ok = prefix in existing_prefixes
        has_patterns = bool(filters.get("inclusionPatterns"))
        acl_ok = (
            params.get("aclEnabled") is True
            and acl_cfg.get("globalAccessControlListS3Uri") == acl_uri
        )

        if bucket_ok and prefix_ok and not has_patterns and acl_ok:
            logger.info(
                "Reusing user data source %s (%s) prefix=%s",
                ds_name,
                ds_id,
                prefix,
            )
            return {
                "knowledge_base_id": kb_id,
                "data_source_id": ds_id,
                "data_source_name": ds_name,
                "prefix": prefix,
                "created": False,
            }

        logger.warning(
            "User data source %s mismatch (bucket/prefix/ACL); recreating",
            ds_id,
        )
        # DeleteDataSource fails while an ingestion job is STARTING/IN_PROGRESS.
        for _ in range(90):
            active = False
            for status in ("STARTING", "IN_PROGRESS"):
                try:
                    jobs = client.list_ingestion_jobs(
                        knowledgeBaseId=kb_id,
                        dataSourceId=ds_id,
                        maxResults=1,
                        filters=[
                            {
                                "attribute": "STATUS",
                                "operator": "EQ",
                                "values": [status],
                            }
                        ],
                    )
                    if jobs.get("ingestionJobSummaries"):
                        active = True
                        break
                except Exception:
                    break
            if not active:
                break
            logger.info(
                "Waiting for ingestion on %s to finish before recreate…", ds_id
            )
            time.sleep(10)
        try:
            client.delete_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)
        except Exception as e:
            logger.warning("Delete data source %s: %s", ds_id, e)
        for _ in range(120):
            summaries = client.list_data_sources(
                knowledgeBaseId=kb_id, maxResults=100
            ).get("dataSourceSummaries", [])
            still = next(
                (
                    x
                    for x in summaries
                    if x.get("dataSourceId") == ds_id or x.get("name") == ds_name
                ),
                None,
            )
            if not still:
                break
            logger.info(
                "Waiting for data source %s to finish deleting (status=%s)…",
                ds_name,
                still.get("status"),
            )
            time.sleep(10)
        break

    # Name may still be reserved briefly after delete — wait before create.
    for _ in range(60):
        summaries = client.list_data_sources(
            knowledgeBaseId=kb_id, maxResults=100
        ).get("dataSourceSummaries", [])
        if not any(x.get("name") == ds_name for x in summaries):
            break
        time.sleep(5)

    logger.info(
        "Creating user data source %s (aclEnabled=true, prefix=%s)",
        ds_name,
        prefix,
    )
    response = client.create_data_source(
        knowledgeBaseId=kb_id,
        name=ds_name,
        description=(
            f"ACL-aware S3 source for {kb_acl.acl_identity(user_id)} "
            f"(prefix={prefix})"
        ),
        dataDeletionPolicy="RETAIN",
        dataSourceConfiguration=_managed_ds_configuration(
            bucket=bucket,
            account_id=account_id,
            prefixes=[prefix],
            acl_uri=acl_uri,
        ),
        vectorIngestionConfiguration={
            "parsingConfiguration": {"parsingStrategy": "SMART_PARSING"},
        },
    )
    ds_id = response["dataSource"]["dataSourceId"]
    _wait_data_source_available(client, kb_id, ds_id)
    logger.info("User data source created: %s → %s", ds_name, ds_id)
    return {
        "knowledge_base_id": kb_id,
        "data_source_id": ds_id,
        "data_source_name": ds_name,
        "prefix": prefix,
        "created": True,
    }


def get_active_ingestion_job_for_user(user_id: str) -> dict[str, Any] | None:
    """Return in-flight ingestion job for this user's data source, if any."""
    info = ensure_user_data_source(user_id)
    kb_id = info["knowledge_base_id"]
    ds_id = info["data_source_id"]
    client = _bedrock_agent()
    for status in ("STARTING", "IN_PROGRESS"):
        jobs = client.list_ingestion_jobs(
            knowledgeBaseId=kb_id,
            dataSourceId=ds_id,
            maxResults=1,
            filters=[
                {
                    "attribute": "STATUS",
                    "operator": "EQ",
                    "values": [status],
                }
            ],
            sortBy={"attribute": "STARTED_AT", "order": "DESCENDING"},
        )
        active = jobs.get("ingestionJobSummaries") or []
        if not active:
            continue
        job = active[0]
        return {
            "ingestion_job_id": job.get("ingestionJobId"),
            "status": job.get("status"),
            "data_source_id": ds_id,
            "data_source_name": info["data_source_name"],
            "started_at": str(job["startedAt"]) if job.get("startedAt") else None,
        }
    return None


def sync_user_data_source(user_id: str) -> dict[str, Any] | None:
    """Ensure per-user ACL DS exists and start an ingestion job."""
    try:
        info = ensure_user_data_source(user_id)
    except Exception:
        logger.error(
            "Failed to ensure user data source for %s: %s",
            user_id,
            traceback.format_exc(),
        )
        return None

    kb_id = info["knowledge_base_id"]
    ds_id = info["data_source_id"]

    # Point config at last-synced user DS (handy for ops / fallbacks).
    utils.config["data_source_id"] = ds_id
    utils.config["last_user_data_source_id"] = ds_id
    utils.config["last_user_data_source_name"] = info["data_source_name"]
    utils.data_source_id = ds_id
    try:
        with open(utils.config_path, "w", encoding="utf-8") as f:
            json.dump(utils.config, f, indent=2)
    except OSError:
        logger.debug("Could not persist last user data_source_id", exc_info=True)

    try:
        client = _bedrock_agent()
        try:
            for status in ("STARTING", "IN_PROGRESS"):
                jobs = client.list_ingestion_jobs(
                    knowledgeBaseId=kb_id,
                    dataSourceId=ds_id,
                    maxResults=1,
                    filters=[
                        {
                            "attribute": "STATUS",
                            "operator": "EQ",
                            "values": [status],
                        }
                    ],
                    sortBy={"attribute": "STARTED_AT", "order": "DESCENDING"},
                )
                active = jobs.get("ingestionJobSummaries") or []
                if not active:
                    continue
                job = active[0]
                logger.info(
                    "User KB sync already running: %s status=%s",
                    job.get("ingestionJobId"),
                    job.get("status"),
                )
                return {
                    **info,
                    "ingestion_job_id": job.get("ingestionJobId"),
                    "status": job.get("status"),
                    "skipped_active": True,
                }
        except Exception:
            logger.debug(
                "list_ingestion_jobs filter failed; starting new job",
                exc_info=True,
            )

        response = client.start_ingestion_job(
            knowledgeBaseId=kb_id,
            dataSourceId=ds_id,
        )
        job = response.get("ingestionJob") or {}
        logger.info(
            "User KB sync started: ds=%s job=%s status=%s",
            ds_id,
            job.get("ingestionJobId"),
            job.get("status"),
        )
        return {
            **info,
            "ingestion_job_id": job.get("ingestionJobId"),
            "status": job.get("status"),
            "skipped_active": False,
        }
    except Exception:
        logger.error(
            "Failed to sync user data source %s: %s",
            ds_id,
            traceback.format_exc(),
        )
        return None


def delete_shared_project_data_source(knowledge_base_id: str | None = None) -> bool:
    """Remove legacy shared ``rag-managed-kb-s3`` (whole-prefix) if present."""
    kb_id = (knowledge_base_id or resolve_knowledge_base_id() or "").strip()
    if not kb_id:
        return False
    client = _bedrock_agent()
    listed = client.list_data_sources(knowledgeBaseId=kb_id, maxResults=100)
    deleted = False
    for summary in listed.get("dataSourceSummaries") or []:
        if summary.get("name") != SHARED_DS_NAME:
            continue
        ds_id = summary["dataSourceId"]
        logger.warning(
            "Deleting legacy shared data source %s (%s); use per-user DS instead",
            SHARED_DS_NAME,
            ds_id,
        )
        client.delete_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)
        for _ in range(60):
            ids = [
                x["dataSourceId"]
                for x in client.list_data_sources(
                    knowledgeBaseId=kb_id, maxResults=100
                ).get("dataSourceSummaries", [])
            ]
            if ds_id not in ids:
                break
            time.sleep(5)
        deleted = True
    return deleted
