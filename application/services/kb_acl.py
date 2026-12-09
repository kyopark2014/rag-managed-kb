"""Managed Knowledge Base document ACL helpers for rag-managed-kb.

Bedrock S3 connector ACL awareness:
https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-ds-s3-acl.html

- ACL Name / Retrieve ``userContext.userId`` = session user id (email preferred)
- S3 path segment = local-part when user id is an email
"""

from __future__ import annotations

import json
import logging
from typing import Any, Sequence

from botocore.exceptions import ClientError

logger = logging.getLogger("kb_acl")

PROJECT_NAME = "rag-managed-kb"
GLOBAL_ACL_KEY = f"acl/{PROJECT_NAME}-global-acl.json"


def docs_prefix() -> str:
    return f"docs/{PROJECT_NAME}/"


def storage_segment(user_id: str) -> str:
    """S3 folder under docs/{project}/ (email → local-part)."""
    raw = (user_id or "").strip()
    if "@" in raw:
        raw = raw.split("@", 1)[0].strip()
    segment = (
        raw.replace("/", "_").replace("\\", "_").replace("..", "_")
    )
    return segment or "default"


def acl_identity(user_id: str) -> str:
    """Identity string stored in ACL Name and passed as userContext.userId."""
    return (user_id or "").strip()


def global_acl_uri(bucket: str) -> str:
    return f"s3://{bucket}/{GLOBAL_ACL_KEY}"


def user_docs_key_prefix(bucket: str, user_id: str) -> str:
    """Global ACL keyPrefix for Documents markdown (KB DS inclusion)."""
    return (
        f"s3://{bucket}/{docs_prefix()}{storage_segment(user_id)}/"
        f"documents/markdown/"
    )


def acl_entries_for_user(user_id: str) -> list[dict[str, str]]:
    name = acl_identity(user_id)
    if not name:
        return []
    return [{"Name": name, "Type": "USER", "Access": "ALLOW"}]


def ensure_global_acl_file(
    s3_client,
    bucket: str,
    user_id: str | None = None,
) -> str:
    """Merge optional *user_id* ALLOW into the project global ACL JSON.

    Always ensures the ACL object exists (empty list when no users yet).
    Returns ``s3://`` URI for ``aclConfiguration.globalAccessControlListS3Uri``.
    """
    key = GLOBAL_ACL_KEY
    by_prefix: dict[str, dict[str, Any]] = {}
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=key)
        existing = json.loads(obj["Body"].read().decode("utf-8"))
        if isinstance(existing, list):
            for entry in existing:
                if not isinstance(entry, dict):
                    continue
                prefix = entry.get("keyPrefix")
                if prefix:
                    by_prefix[str(prefix)] = entry
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code not in ("NoSuchKey", "NotFound", "404"):
            logger.debug("ACL read skipped: %s", e)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as e:
        logger.warning("Existing ACL JSON unreadable; rewriting: %s", e)

    if user_id and acl_identity(user_id):
        prefix = user_docs_key_prefix(bucket, user_id)
        by_prefix[prefix] = {
            "keyPrefix": prefix,
            "aclEntries": acl_entries_for_user(user_id),
        }

    body = json.dumps(list(by_prefix.values()), ensure_ascii=False, indent=2) + "\n"
    s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=body.encode("utf-8"),
        ContentType="application/json; charset=utf-8",
    )
    uri = global_acl_uri(bucket)
    logger.info(
        "Global ACL uploaded: %s (%d prefix entries%s)",
        uri,
        len(by_prefix),
        f", ALLOW {acl_identity(user_id)}" if user_id else "",
    )
    return uri


def access_control_list(acl_names: Sequence[str]) -> list[dict[str, str]]:
    """Build per-document accessControlList for ``.metadata.json``."""
    seen: set[str] = set()
    entries: list[dict[str, str]] = []
    for raw in acl_names:
        name = acl_identity(str(raw))
        if not name or name == "default" or name in seen:
            continue
        seen.add(name)
        entries.append({"Name": name, "Type": "USER", "Access": "ALLOW"})
    return entries
