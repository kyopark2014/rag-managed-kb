"""RAG upload orchestration: S3 ingest + Managed Knowledge Base sync.

Sidecar ``{file}.metadata.json`` follows Bedrock KB document metadata fields:
https://docs.aws.amazon.com/bedrock/latest/userguide/kb-metadata.html
https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-ds-s3.html
https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-ds-s3-acl.html

Managed Knowledge Base uses Smart Parsing (service-managed multimodal parser)
and managed embedding/storage. Document ACL (``accessControlList``) is required
when the data source has ``aclEnabled=true``. ``owner`` remains as an optional
metadata filter (defense in depth) via ``listContains``.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Sequence

from application import utils
from application.services import kb_acl, user_kb

logger = logging.getLogger("rag_service")

DEFAULT_TEAM = "mycompany"
DEFAULT_IS_CONFIDENTIAL = False


class RagServiceError(Exception):
    """Business failure while uploading or syncing a RAG document."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _metadata_attr(
    attr_type: str,
    *,
    string_value: str | None = None,
    number_value: float | int | None = None,
    string_list_value: Sequence[str] | None = None,
    include_for_embedding: bool = False,
) -> dict[str, Any]:
    """Build one Bedrock KB sidecar metadata attribute.

    Managed Knowledge Base S3 sidecars accept STRING / NUMBER / STRING_LIST
    only (BOOLEAN is rejected at ingestion with
    ``Invalid custom metadata attribute``).
    """
    value: dict[str, Any] = {"type": attr_type}
    if attr_type == "STRING":
        value["stringValue"] = string_value or ""
    elif attr_type == "NUMBER":
        value["numberValue"] = number_value if number_value is not None else 0
    elif attr_type == "STRING_LIST":
        value["stringListValue"] = list(string_list_value or [])
    else:
        raise ValueError(f"Unsupported metadata type: {attr_type}")

    return {
        "value": value,
        "includeForEmbedding": include_for_embedding,
    }


def build_kb_metadata_document(
    *,
    owners: Sequence[str],
    team: str = DEFAULT_TEAM,
    is_confidential: bool = DEFAULT_IS_CONFIDENTIAL,
    created_time: int | float | None = None,
    acl_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return Bedrock Knowledge Base ``.metadata.json`` body.

    ``accessControlList`` is required for ACL-enabled Managed S3 data sources
    (documents without ACL are not ingested). Names must match Retrieve
    ``userContext.userId`` (session user id; email preferred).

    ``owner`` uses STRING_LIST so Retrieve can still apply ``listContains``
    as a secondary filter. ``is_confidential`` is STRING because Managed KB
    rejects BOOLEAN custom metadata.
    """
    owner_list = [o.strip() for o in owners if o and str(o).strip()]
    if not owner_list:
        raise ValueError("At least one owner is required")

    acl_list = kb_acl.access_control_list(
        acl_names if acl_names is not None else owner_list
    )
    if not acl_list:
        raise ValueError(
            "accessControlList requires at least one ACL Name "
            "(session user id / email)"
        )

    if created_time is None:
        created_time = int(datetime.now(timezone.utc).timestamp())
    else:
        created_time = int(created_time)

    return {
        "metadataAttributes": {
            "owner": _metadata_attr(
                "STRING_LIST",
                string_list_value=owner_list,
                include_for_embedding=False,
            ),
            "team": _metadata_attr(
                "STRING",
                string_value=team,
                include_for_embedding=False,
            ),
            "created_time": _metadata_attr(
                "NUMBER",
                number_value=created_time,
                include_for_embedding=False,
            ),
            "is_confidential": _metadata_attr(
                "STRING",
                string_value="true" if is_confidential else "false",
                include_for_embedding=False,
            ),
        },
        "accessControlList": acl_list,
    }


def ingest_rag_upload(
    file_bytes: bytes,
    file_name: str,
    user_id: str,
    *,
    owners: Sequence[str] | None = None,
    team: str = DEFAULT_TEAM,
    is_confidential: bool = DEFAULT_IS_CONFIDENTIAL,
) -> dict[str, Any]:
    """Upload ``file_bytes`` to S3 under the user's folder and sync that user's DS.

    Objects are stored at ``docs/{projectName}/{user}/{file_name}`` with a
    sidecar ``{file_name}.metadata.json`` (``accessControlList`` required).
    Ensures per-user data source ``rag-managed-kb-{user}-s3`` (ACL-enabled,
    prefix ``docs/rag-managed-kb/{user}/``) then starts ingestion.
    """
    if not kb_acl.acl_identity(user_id):
        raise RagServiceError(400, "user_id is required for ACL-aware RAG upload")

    try:
        active_job = user_kb.get_active_ingestion_job_for_user(user_id)
    except Exception:
        logger.exception("Failed checking active ingestion for user=%s", user_id)
        raise RagServiceError(
            503,
            "Unable to check Knowledge Base sync status. Please try again later.",
        ) from None
    if active_job:
        raise RagServiceError(
            409,
            "현재 이전에 업로드된 파일을 처리하고 있습니다. 조금후 다시 시도해주세요.",
        )

    try:
        upload_result = utils.upload_to_s3(file_bytes, file_name, user_id=user_id)
    except Exception:
        logger.exception("S3 upload failed for file=%s user=%s", file_name, user_id)
        raise RagServiceError(500, "Failed to upload file to S3") from None
    if not upload_result:
        raise RagServiceError(500, "Failed to upload file to S3")

    owner_list = list(owners) if owners else [user_id]
    acl_user = kb_acl.acl_identity(user_id)
    try:
        metadata_doc = build_kb_metadata_document(
            owners=owner_list,
            team=team,
            is_confidential=is_confidential,
            acl_names=[acl_user] if acl_user else owner_list,
        )
    except ValueError as exc:
        raise RagServiceError(400, str(exc)) from exc

    metadata_file_name = f"{file_name}.metadata.json"
    metadata_bytes = json.dumps(metadata_doc, ensure_ascii=False, indent=2).encode(
        "utf-8"
    )
    try:
        metadata_result = utils.upload_to_s3(
            metadata_bytes,
            metadata_file_name,
            user_id=user_id,
        )
    except Exception:
        logger.exception(
            "S3 metadata upload failed for file=%s user=%s",
            metadata_file_name,
            user_id,
        )
        raise RagServiceError(
            500,
            "Failed to upload Knowledge Base metadata file to S3",
        ) from None
    if not metadata_result:
        raise RagServiceError(
            500,
            "Failed to upload Knowledge Base metadata file to S3",
        )

    try:
        sync_result = user_kb.sync_user_data_source(user_id)
    except Exception:
        logger.exception("Knowledge Base sync failed for file=%s user=%s", file_name, user_id)
        raise RagServiceError(
            500,
            "File uploaded but Knowledge Base sync failed",
        ) from None
    if not sync_result:
        raise RagServiceError(
            500,
            "File uploaded but Knowledge Base sync failed",
        )

    logger.info(
        "RAG upload complete: user=%s file=%s s3_key=%s metadata_key=%s ds=%s job=%s",
        user_id,
        file_name,
        upload_result.get("s3_key"),
        metadata_result.get("s3_key"),
        sync_result.get("data_source_name"),
        sync_result.get("ingestion_job_id"),
    )

    return {
        "ok": True,
        "file_name": upload_result["file_name"],
        "s3_key": upload_result["s3_key"],
        "metadata_file_name": metadata_result["file_name"],
        "metadata_s3_key": metadata_result["s3_key"],
        "metadata": metadata_doc,
        "user_id": user_id,
        "data_source_id": sync_result.get("data_source_id"),
        "data_source_name": sync_result.get("data_source_name"),
        "prefix": sync_result.get("prefix"),
        "url": upload_result.get("url"),
        "sync": sync_result,
        "message": (
            f'"{file_name}"가 S3에 업로드 되었고 '
            f'사용자 DS({sync_result.get("data_source_name")}) 동기화를 시작합니다.'
        ),
    }
