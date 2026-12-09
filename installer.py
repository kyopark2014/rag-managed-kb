#!/usr/bin/env python3
"""
AWS Infrastructure Installer for Amazon Bedrock Managed Knowledge Base.

Reuses the shared RAG S3 bucket and CloudFront distribution, and creates a
fully managed Knowledge Base (managed embedding + Smart Parsing + managed
storage). No OpenSearch Serverless / customer vector store is provisioned.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Dict, List, Optional

import boto3
from botocore.exceptions import ClientError

# Configuration
project_name = "rag-managed-kb"  # at least 3 characters
region = "us-west-2"
AGENTCORE_GATEWAY_REGION = "us-west-2"
AGENTCORE_WEBSEARCH_GATEWAY_NAME = "managed-agent"
AGENTCORE_WEBSEARCH_TARGET_NAME = "websearch"
# Shared with other rag-* projects — do not create a new distribution.
EXISTING_CLOUDFRONT_DISTRIBUTION_ID = "E3JDPI9KDXGKCH"

sts_client = boto3.client("sts", region_name=region)
account_id = sts_client.get_caller_identity()["Account"]

# Shared storage bucket used by other rag-* projects
bucket_name = f"storage-for-rag-project-{account_id}-{region}"

s3_client = boto3.client("s3", region_name=region)
iam_client = boto3.client("iam", region_name=region)
cloudfront_client = boto3.client("cloudfront", region_name=region)
bedrock_agent_client = boto3.client("bedrock-agent", region_name=region)
agentcore_control_client = boto3.client(
    "bedrock-agentcore-control",
    region_name=AGENTCORE_GATEWAY_REGION,
)


def setup_logging(log_level=logging.INFO):
    log_format = "%(asctime)s - %(levelname)s - %(message)s"
    date_format = "%Y-%m-%d %H:%M:%S"
    logging.basicConfig(
        level=log_level,
        format=log_format,
        datefmt=date_format,
        handlers=[logging.StreamHandler()],
    )
    return logging.getLogger(__name__)


logger = setup_logging()


def create_iam_role(
    role_name: str,
    assume_role_policy: Dict,
    managed_policies: Optional[List[str]] = None,
) -> str:
    """Create IAM role or reuse and refresh trust policy if it already exists."""
    logger.debug(f"Creating IAM role: {role_name}")

    try:
        response = iam_client.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(assume_role_policy),
            Description=f"Role for {role_name}",
        )
        role_arn = response["Role"]["Arn"]
        logger.debug(f"Role created: {role_arn}")

        if managed_policies:
            for policy_arn in managed_policies:
                iam_client.attach_role_policy(RoleName=role_name, PolicyArn=policy_arn)

        logger.info(f"✓ IAM role created: {role_name}")
        return role_arn

    except ClientError as e:
        if e.response["Error"]["Code"] != "EntityAlreadyExists":
            logger.error(f"Failed to create IAM role {role_name}: {e}")
            raise

        logger.warning(f"IAM role already exists: {role_name}")
        response = iam_client.get_role(RoleName=role_name)
        role_arn = response["Role"]["Arn"]

        iam_client.update_assume_role_policy(
            RoleName=role_name,
            PolicyDocument=json.dumps(assume_role_policy),
        )
        logger.info(f"✓ Updated trust policy for role: {role_name}")

        if managed_policies:
            attached = iam_client.list_attached_role_policies(RoleName=role_name)
            current = {p["PolicyArn"] for p in attached["AttachedPolicies"]}
            for policy_arn in managed_policies:
                if policy_arn not in current:
                    iam_client.attach_role_policy(
                        RoleName=role_name, PolicyArn=policy_arn
                    )
        return role_arn


def attach_inline_policy(role_name: str, policy_name: str, policy_document: Dict):
    """Attach or update an inline policy on an IAM role."""
    try:
        iam_client.put_role_policy(
            RoleName=role_name,
            PolicyName=policy_name,
            PolicyDocument=json.dumps(policy_document),
        )
        logger.debug(f"Policy {policy_name} attached/updated successfully")
    except ClientError as e:
        logger.error(f"Error attaching/updating policy {policy_name}: {e}")
        raise


def ensure_shared_s3_bucket() -> str:
    """Reuse shared RAG S3 bucket; ensure docs/{project}/ prefix exists."""
    logger.info(f"[1/5] Ensuring shared S3 bucket: {bucket_name}")
    docs_prefix = f"docs/{project_name}/"

    try:
        s3_client.head_bucket(Bucket=bucket_name)
        logger.info(f"  ✓ Reusing existing S3 bucket: {bucket_name}")
    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        if error_code in ("404", "NoSuchBucket", "NotFound"):
            logger.info(f"  Bucket not found; creating {bucket_name}")
            if region == "us-east-1":
                s3_client.create_bucket(Bucket=bucket_name)
            else:
                s3_client.create_bucket(
                    Bucket=bucket_name,
                    CreateBucketConfiguration={"LocationConstraint": region},
                )
            s3_client.put_public_access_block(
                Bucket=bucket_name,
                PublicAccessBlockConfiguration={
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            )
            s3_client.put_bucket_cors(
                Bucket=bucket_name,
                CORSConfiguration={
                    "CORSRules": [
                        {
                            "AllowedHeaders": ["*"],
                            "AllowedMethods": ["GET", "POST", "PUT"],
                            "AllowedOrigins": ["*"],
                        }
                    ]
                },
            )
            s3_client.put_bucket_versioning(
                Bucket=bucket_name,
                VersioningConfiguration={"Status": "Suspended"},
            )
            logger.info(f"  ✓ S3 bucket created: {bucket_name}")
        else:
            logger.error(f"Failed to access S3 bucket: {e}")
            raise

    try:
        s3_client.put_object(Bucket=bucket_name, Key=docs_prefix, Body=b"")
        logger.info(f"  ✓ Ensured prefix: {docs_prefix}")
    except ClientError as folder_error:
        logger.warning(f"  Failed to create {docs_prefix}: {folder_error}")

    return bucket_name


def create_knowledge_base_role() -> str:
    """Create IAM role for Managed Knowledge Base (S3 + Bedrock invoke)."""
    logger.info("[2/5] Creating Knowledge Base IAM role")
    role_name = f"role-knowledge-base-for-{project_name}-{region}"

    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:bedrock:{region}:{account_id}:knowledge-base/*"
                        )
                    },
                },
            }
        ],
    }

    role_arn = create_iam_role(role_name, assume_role_policy)

    # Managed embedding/reranker/parser are service-managed, but Bedrock invoke
    # remains useful if CUSTOM models are later selected.
    bedrock_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "BedrockInvoke",
                "Effect": "Allow",
                "Action": [
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                    "bedrock:GetInferenceProfile",
                    "bedrock:GetFoundationModel",
                    "bedrock:Rerank",
                ],
                "Resource": "*",
            }
        ],
    }
    attach_inline_policy(
        role_name, f"bedrock-invoke-policy-for-{project_name}", bedrock_policy
    )

    s3_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "S3ListBucket",
                "Effect": "Allow",
                "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                "Resource": [f"arn:aws:s3:::{bucket_name}"],
            },
            {
                "Sid": "S3GetObjects",
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:GetObjectVersion"],
                "Resource": [f"arn:aws:s3:::{bucket_name}/*"],
            },
        ],
    }
    attach_inline_policy(
        role_name, f"knowledge-base-s3-policy-for-{project_name}", s3_policy
    )

    # IAM propagation before CreateKnowledgeBase
    logger.info("  Waiting for IAM role propagation...")
    time.sleep(10)
    return role_arn


def delete_knowledge_base(knowledge_base_id: str) -> None:
    """Delete Knowledge Base and its data sources."""
    try:
        try:
            data_sources = bedrock_agent_client.list_data_sources(
                knowledgeBaseId=knowledge_base_id,
                maxResults=100,
            )
            for ds in data_sources.get("dataSourceSummaries", []):
                try:
                    bedrock_agent_client.delete_data_source(
                        knowledgeBaseId=knowledge_base_id,
                        dataSourceId=ds["dataSourceId"],
                    )
                    logger.debug(f"Deleted data source: {ds['dataSourceId']}")
                except Exception as e:
                    logger.warning(
                        f"Failed to delete data source {ds['dataSourceId']}: {e}"
                    )
        except Exception as e:
            logger.debug(f"Error listing/deleting data sources: {e}")

        bedrock_agent_client.delete_knowledge_base(knowledgeBaseId=knowledge_base_id)
        logger.info(f"Deleted Knowledge Base: {knowledge_base_id}")

        max_wait = 120
        waited = 0
        while waited < max_wait:
            try:
                kb_response = bedrock_agent_client.get_knowledge_base(
                    knowledgeBaseId=knowledge_base_id
                )
                if kb_response["knowledgeBase"]["status"] == "DELETED":
                    break
                time.sleep(5)
                waited += 5
            except ClientError as e:
                if e.response["Error"]["Code"] == "ResourceNotFoundException":
                    break
                raise
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            logger.debug(f"Knowledge Base {knowledge_base_id} already deleted")
        else:
            raise


def wait_for_knowledge_base_active(knowledge_base_id: str, timeout: int = 600) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        kb = bedrock_agent_client.get_knowledge_base(knowledgeBaseId=knowledge_base_id)
        status = kb["knowledgeBase"]["status"]
        if status == "ACTIVE":
            logger.info("  Knowledge Base is ACTIVE")
            return
        if status == "FAILED":
            raise RuntimeError(f"Knowledge Base {knowledge_base_id} creation FAILED")
        logger.info(f"  Knowledge Base status: {status} (waiting...)")
        time.sleep(10)
    raise TimeoutError(f"Timed out waiting for Knowledge Base {knowledge_base_id}")


def wait_for_data_source_available(
    knowledge_base_id: str, data_source_id: str, timeout: int = 600
) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ds = bedrock_agent_client.get_data_source(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=data_source_id,
        )
        status = ds["dataSource"]["status"]
        if status in ("AVAILABLE", "ACTIVE"):
            logger.info(f"  Data source is {status}: {data_source_id}")
            return
        if status in ("FAILED", "DELETE_UNSUCCESSFUL"):
            raise RuntimeError(f"Data source {data_source_id} entered status: {status}")
        logger.info(f"  Data source status: {status} (waiting...)")
        time.sleep(10)
    raise TimeoutError(f"Timed out waiting for data source {data_source_id}")


def _managed_s3_data_source_configuration(
    s3_bucket_name: str, acl_uri: str
) -> Dict:
    """Managed KB S3 connector with Smart Parsing + document ACL awareness."""
    expected_prefix = f"docs/{project_name}/"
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
                    "bucketName": s3_bucket_name,
                    "bucketOwnerAccountId": account_id,
                },
                "filterConfiguration": {
                    "inclusionPrefixes": [expected_prefix],
                },
                "aclConfiguration": {
                    "globalAccessControlListS3Uri": acl_uri,
                },
            },
        },
    }


def _managed_vector_ingestion_configuration() -> Dict:
    """Use Smart Parsing + service default (built-in) chunking."""
    return {
        "parsingConfiguration": {
            "parsingStrategy": "SMART_PARSING",
        },
    }


def ensure_managed_s3_data_source(
    knowledge_base_id: str, s3_bucket_name: str, acl_uri: str
) -> str:
    """Create or reuse Managed S3 data source with aclEnabled under docs/{project}/.

    Existing non-ACL data sources are deleted and recreated — ``aclEnabled``
    cannot be toggled in place on Managed KB S3 connectors.
    """
    expected_prefix = f"docs/{project_name}/"
    data_source_name = f"{project_name}-s3"

    data_sources = bedrock_agent_client.list_data_sources(
        knowledgeBaseId=knowledge_base_id,
        maxResults=100,
    )
    for ds in data_sources.get("dataSourceSummaries", []):
        if ds["name"] != data_source_name:
            continue
        ds_id = ds["dataSourceId"]
        details = bedrock_agent_client.get_data_source(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=ds_id,
        )
        connector = (
            details["dataSource"]
            .get("dataSourceConfiguration", {})
            .get("managedKnowledgeBaseConnectorConfiguration", {})
        )
        connector_params = connector.get("connectorParameters") or {}
        # connectorParameters may arrive as a JSON string depending on API version
        if isinstance(connector_params, str):
            try:
                connector_params = json.loads(connector_params)
            except json.JSONDecodeError:
                connector_params = {}

        connection = connector_params.get("connectionConfiguration") or {}
        filters = connector_params.get("filterConfiguration") or {}
        prefixes = filters.get("inclusionPrefixes") or []
        acl_cfg = connector_params.get("aclConfiguration") or {}
        bucket_ok = connection.get("bucketName") == s3_bucket_name
        prefix_ok = expected_prefix in prefixes
        acl_ok = (
            connector_params.get("aclEnabled") is True
            and acl_cfg.get("globalAccessControlListS3Uri") == acl_uri
        )

        if bucket_ok and prefix_ok and acl_ok:
            logger.info(
                f"  Data source already exists with ACL + prefix "
                f"({expected_prefix}): {ds_id}"
            )
            return ds_id

        reason = (
            "lacks aclEnabled / ACL URI mismatch"
            if not acl_ok
            else "bucket/prefix mismatch"
        )
        logger.warning(
            f"  Existing data source {ds_id} needs recreate ({reason})..."
        )
        bedrock_agent_client.delete_data_source(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=ds_id,
        )
        for _ in range(90):
            ids = [
                x["dataSourceId"]
                for x in bedrock_agent_client.list_data_sources(
                    knowledgeBaseId=knowledge_base_id, maxResults=100
                ).get("dataSourceSummaries", [])
            ]
            if ds_id not in ids:
                break
            time.sleep(10)
        break

    logger.info(
        f"  Creating Managed S3 data source "
        f"(Smart Parsing, aclEnabled=true, prefix={expected_prefix})..."
    )
    response = bedrock_agent_client.create_data_source(
        knowledgeBaseId=knowledge_base_id,
        name=data_source_name,
        description=(
            f"Managed S3 connector for {project_name} "
            f"(Smart Parsing + ACL, prefix={expected_prefix})"
        ),
        dataDeletionPolicy="RETAIN",
        dataSourceConfiguration=_managed_s3_data_source_configuration(
            s3_bucket_name, acl_uri
        ),
        vectorIngestionConfiguration=_managed_vector_ingestion_configuration(),
    )
    data_source_id = response["dataSource"]["dataSourceId"]
    logger.info(f"  ✓ Data source created: {data_source_id}")
    wait_for_data_source_available(knowledge_base_id, data_source_id)
    return data_source_id


def _delete_shared_project_data_source(knowledge_base_id: str) -> None:
    """Drop legacy shared ``{project}-s3`` (whole docs/ prefix); per-user DS replaces it."""
    shared_name = f"{project_name}-s3"
    listed = bedrock_agent_client.list_data_sources(
        knowledgeBaseId=knowledge_base_id, maxResults=100
    )
    for summary in listed.get("dataSourceSummaries", []):
        if summary.get("name") != shared_name:
            continue
        ds_id = summary["dataSourceId"]
        logger.warning(
            "  Deleting legacy shared data source %s (%s); "
            "uploads create per-user ACL DS instead",
            shared_name,
            ds_id,
        )
        bedrock_agent_client.delete_data_source(
            knowledgeBaseId=knowledge_base_id, dataSourceId=ds_id
        )
        for _ in range(90):
            ids = [
                x["dataSourceId"]
                for x in bedrock_agent_client.list_data_sources(
                    knowledgeBaseId=knowledge_base_id, maxResults=100
                ).get("dataSourceSummaries", [])
            ]
            if ds_id not in ids:
                break
            time.sleep(10)


def create_managed_knowledge_base(
    knowledge_base_role_arn: str, s3_bucket_name: str
) -> Dict[str, str]:
    """Create Managed KB + global ACL. Per-user ACL data sources are created on upload."""
    from application.services.kb_acl import ensure_global_acl_file

    logger.info("[4/5] Creating Managed Knowledge Base")
    acl_uri = ensure_global_acl_file(s3_client, s3_bucket_name)
    logger.info(f"  Global ACL URI: {acl_uri}")

    existing = None
    try:
        kb_list = bedrock_agent_client.list_knowledge_bases(maxResults=100)
        for kb in kb_list.get("knowledgeBaseSummaries", []):
            if kb["name"] == project_name:
                existing = kb
                break
    except Exception as e:
        logger.debug(f"Error listing knowledge bases: {e}")

    if existing:
        kb_id = existing["knowledgeBaseId"]
        details = bedrock_agent_client.get_knowledge_base(knowledgeBaseId=kb_id)
        kb_type = (
            details["knowledgeBase"]
            .get("knowledgeBaseConfiguration", {})
            .get("type")
        )
        managed_cfg = (
            details["knowledgeBase"]
            .get("knowledgeBaseConfiguration", {})
            .get("managedKnowledgeBaseConfiguration", {})
        )
        embedding_type = managed_cfg.get("embeddingModelType", "MANAGED")

        if kb_type == "MANAGED" and embedding_type == "MANAGED":
            logger.info(
                f"  Reusing Managed Knowledge Base: {kb_id} "
                f"(embeddingModelType=MANAGED)"
            )
            wait_for_knowledge_base_active(kb_id)
            _delete_shared_project_data_source(kb_id)
            logger.info(
                "  Per-user ACL data sources "
                f"({project_name}-{{user}}-s3) are created on document upload"
            )
            return {
                "knowledge_base_id": kb_id,
                "data_source_id": "",
                "global_acl_uri": acl_uri,
            }

        logger.warning(
            f"  Existing KB {kb_id} is type={kb_type}, "
            f"embedding={embedding_type}; recreating as Managed..."
        )
        delete_knowledge_base(kb_id)

    logger.info("  Creating Knowledge Base (type=MANAGED, embedding=MANAGED)...")
    response = bedrock_agent_client.create_knowledge_base(
        name=project_name,
        description=(
            "Fully managed Knowledge Base with service-managed embedding, "
            "Smart Parsing, managed vector storage, and per-user S3 document ACL"
        ),
        roleArn=knowledge_base_role_arn,
        tags={
            project_name: "true",
            "kb-type": "managed",
            "acl": "enabled",
            "ds-model": "per-user",
        },
        knowledgeBaseConfiguration={
            "type": "MANAGED",
            "managedKnowledgeBaseConfiguration": {
                "embeddingModelType": "MANAGED",
            },
        },
    )
    knowledge_base_id = response["knowledgeBase"]["knowledgeBaseId"]
    logger.info(f"✓ Managed Knowledge Base created: {knowledge_base_id}")
    wait_for_knowledge_base_active(knowledge_base_id)
    logger.info(
        f"  Per-user ACL data sources ({project_name}-{{user}}-s3) "
        "are created on document upload"
    )
    return {
        "knowledge_base_id": knowledge_base_id,
        "data_source_id": "",
        "global_acl_uri": acl_uri,
    }


def reuse_cloudfront_distribution() -> Dict[str, str]:
    """Reuse the shared CloudFront distribution (do not create a new one)."""
    logger.info(
        f"[5/5] Reusing CloudFront distribution: {EXISTING_CLOUDFRONT_DISTRIBUTION_ID}"
    )
    response = cloudfront_client.get_distribution(
        Id=EXISTING_CLOUDFRONT_DISTRIBUTION_ID
    )
    dist = response["Distribution"]
    domain = dist["DomainName"]
    enabled = dist["DistributionConfig"].get("Enabled", False)
    if not enabled:
        logger.warning(
            f"  CloudFront {EXISTING_CLOUDFRONT_DISTRIBUTION_ID} is disabled; "
            "enable it in the console if sharing URLs fail"
        )
    logger.info(f"  ✓ CloudFront domain: https://{domain}")
    return {
        "id": EXISTING_CLOUDFRONT_DISTRIBUTION_ID,
        "domain": domain,
    }


def _agentcore_websearch_tool_arn() -> str:
    return (
        f"arn:aws:bedrock-agentcore:{AGENTCORE_GATEWAY_REGION}:"
        f"aws:tool/web-search.v1"
    )


def _list_all_agentcore_gateways() -> List[Dict]:
    gateways: List[Dict] = []
    next_token = None
    while True:
        kwargs = {}
        if next_token:
            kwargs["nextToken"] = next_token
        response = agentcore_control_client.list_gateways(**kwargs)
        gateways.extend(response.get("items", []))
        next_token = response.get("nextToken")
        if not next_token:
            break
    return gateways


def _list_all_agentcore_gateway_targets(gateway_id: str) -> List[Dict]:
    targets: List[Dict] = []
    next_token = None
    while True:
        kwargs = {"gatewayIdentifier": gateway_id}
        if next_token:
            kwargs["nextToken"] = next_token
        response = agentcore_control_client.list_gateway_targets(**kwargs)
        targets.extend(response.get("items", []))
        next_token = response.get("nextToken")
        if not next_token:
            break
    return targets


def wait_for_agentcore_gateway_ready(
    gateway_id: str, timeout_seconds: int = 600
) -> Dict:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        gateway = agentcore_control_client.get_gateway(gatewayIdentifier=gateway_id)
        status = gateway.get("status", "")
        if status == "READY":
            logger.info(f"  AgentCore gateway is ready: {gateway_id}")
            return gateway
        if status in (
            "FAILED",
            "DELETING",
            "DELETE_UNSUCCESSFUL",
            "UPDATE_UNSUCCESSFUL",
        ):
            raise RuntimeError(
                f"AgentCore gateway {gateway_id} entered terminal status: {status}"
            )
        logger.info(f"  Waiting for AgentCore gateway ({gateway_id}) status: {status}")
        time.sleep(10)
    raise TimeoutError(
        f"Timed out waiting for AgentCore gateway {gateway_id} to become READY"
    )


def create_agentcore_websearch_gateway_role() -> str:
    """Create IAM service role for the shared AgentCore Web Search gateway."""
    logger.info("[3/5] Creating AgentCore Web Search gateway IAM role")
    role_name = f"role-agentcore-gateway-websearch-for-{project_name}"

    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "GatewayAssumeRolePolicy",
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:bedrock-agentcore:{AGENTCORE_GATEWAY_REGION}:"
                            f"{account_id}:gateway/{AGENTCORE_WEBSEARCH_GATEWAY_NAME}-*"
                        )
                    },
                },
            }
        ],
    }
    role_arn = create_iam_role(role_name, assume_role_policy)

    gateway_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InvokeGateway",
                "Effect": "Allow",
                "Action": ["bedrock-agentcore:InvokeGateway"],
                "Resource": [
                    (
                        f"arn:aws:bedrock-agentcore:{AGENTCORE_GATEWAY_REGION}:"
                        f"{account_id}:gateway/*"
                    )
                ],
            },
            {
                "Sid": "InvokeWebSearchTool",
                "Effect": "Allow",
                "Action": ["bedrock-agentcore:InvokeWebSearch"],
                "Resource": [_agentcore_websearch_tool_arn()],
            },
        ],
    }
    attach_inline_policy(
        role_name,
        f"agentcore-gateway-websearch-policy-for-{project_name}",
        gateway_policy,
    )
    return role_arn


def _ensure_websearch_gateway_target(gateway_id: str) -> str:
    for target in _list_all_agentcore_gateway_targets(gateway_id):
        if target.get("name") == AGENTCORE_WEBSEARCH_TARGET_NAME:
            target_id = target["targetId"]
            logger.warning(f"  AgentCore websearch target already exists: {target_id}")
            return target_id

    logger.info("  Creating AgentCore websearch gateway target")
    response = agentcore_control_client.create_gateway_target(
        gatewayIdentifier=gateway_id,
        name=AGENTCORE_WEBSEARCH_TARGET_NAME,
        description=f"Managed Web Search connector for {project_name}",
        targetConfiguration={
            "mcp": {
                "connector": {
                    "source": {"connectorId": "web-search"},
                    "configurations": [
                        {"name": "WebSearch", "parameterValues": {}}
                    ],
                }
            }
        },
        credentialProviderConfigurations=[
            {"credentialProviderType": "GATEWAY_IAM_ROLE"}
        ],
    )
    target_id = response["targetId"]
    logger.info(f"  ✓ AgentCore websearch target created: {target_id}")
    try:
        agentcore_control_client.synchronize_gateway_targets(
            gatewayIdentifier=gateway_id,
            targetIdList=[target_id],
        )
    except ClientError as e:
        logger.warning(f"  Could not synchronize gateway target immediately: {e}")
    return target_id


def get_or_create_agentcore_websearch_gateway(
    gateway_service_role_arn: str,
) -> Dict[str, str]:
    """Reuse or create the shared managed-agent websearch gateway."""
    logger.info("[3/5] Ensuring AgentCore Web Search gateway")

    gateway_id = None
    for gateway in _list_all_agentcore_gateways():
        if gateway.get("name") == AGENTCORE_WEBSEARCH_GATEWAY_NAME:
            gateway_id = gateway["gatewayId"]
            logger.warning(
                f"  AgentCore gateway already exists: "
                f"{AGENTCORE_WEBSEARCH_GATEWAY_NAME} ({gateway_id})"
            )
            break

    if not gateway_id:
        response = agentcore_control_client.create_gateway(
            name=AGENTCORE_WEBSEARCH_GATEWAY_NAME,
            description=f"AgentCore Web Search gateway for {project_name}",
            roleArn=gateway_service_role_arn,
            protocolType="MCP",
            authorizerType="AWS_IAM",
            tags={"project": project_name},
        )
        gateway_id = response["gatewayId"]
        logger.info(f"  ✓ AgentCore gateway created: {gateway_id}")
        wait_for_agentcore_gateway_ready(gateway_id)

    gateway = wait_for_agentcore_gateway_ready(gateway_id)
    target_id = _ensure_websearch_gateway_target(gateway_id)
    gateway_url = gateway.get("gatewayUrl", "").rstrip("/")

    return {
        "gateway_id": gateway_id,
        "gateway_name": AGENTCORE_WEBSEARCH_GATEWAY_NAME,
        "gateway_region": AGENTCORE_GATEWAY_REGION,
        "gateway_url": gateway_url,
        "gateway_arn": gateway.get("gatewayArn", ""),
        "gateway_service_role_arn": gateway_service_role_arn,
        "target_id": target_id,
    }


def _apply_websearch_gateway_config(
    config_data: Dict,
    agentcore_websearch_gateway_info: Optional[Dict[str, str]] = None,
) -> None:
    if not agentcore_websearch_gateway_info:
        return
    config_data["agentcore_websearch_gateway_name"] = (
        agentcore_websearch_gateway_info.get(
            "gateway_name", AGENTCORE_WEBSEARCH_GATEWAY_NAME
        )
    )
    config_data["agentcore_websearch_gateway_region"] = (
        agentcore_websearch_gateway_info.get(
            "gateway_region", AGENTCORE_GATEWAY_REGION
        )
    )
    config_data["agentcore_websearch_gateway_id"] = (
        agentcore_websearch_gateway_info.get("gateway_id", "")
    )
    config_data["agentcore_websearch_gateway_url"] = (
        agentcore_websearch_gateway_info.get("gateway_url", "")
    )
    config_data["agentcore_websearch_gateway_role"] = (
        agentcore_websearch_gateway_info.get("gateway_service_role_arn", "")
    )


def main():
    logger.info("=" * 60)
    logger.info("Starting Managed Knowledge Base Infrastructure Deployment")
    logger.info("=" * 60)
    logger.info(f"Project: {project_name}")
    logger.info(f"Region: {region}")
    logger.info(f"Account ID: {account_id}")
    logger.info(f"Shared S3 Bucket: {bucket_name}")
    logger.info(f"Shared CloudFront: {EXISTING_CLOUDFRONT_DISTRIBUTION_ID}")
    logger.info("=" * 60)

    start_time = time.time()
    agentcore_websearch_gateway_info = None

    try:
        s3_bucket_name = ensure_shared_s3_bucket()
        knowledge_base_role_arn = create_knowledge_base_role()

        agentcore_websearch_gateway_role_arn = create_agentcore_websearch_gateway_role()
        agentcore_websearch_gateway_info = get_or_create_agentcore_websearch_gateway(
            agentcore_websearch_gateway_role_arn
        )

        kb_info = create_managed_knowledge_base(
            knowledge_base_role_arn, s3_bucket_name
        )
        cloudfront_info = reuse_cloudfront_distribution()

        elapsed_time = time.time() - start_time
        logger.info("")
        logger.info("=" * 60)
        logger.info("Infrastructure Deployment Completed Successfully!")
        logger.info("=" * 60)
        logger.info("Summary:")
        logger.info(f"  S3 Bucket (shared): {s3_bucket_name}")
        logger.info(f"  Docs prefix: docs/{project_name}/")
        logger.info(f"  CloudFront (shared): https://{cloudfront_info['domain']}")
        logger.info(f"  CloudFront ID: {cloudfront_info['id']}")
        logger.info(f"  Knowledge Base ID: {kb_info['knowledge_base_id']}")
        logger.info(
            "  Data sources: per-user "
            f"{project_name}-{{user}}-s3 (created on upload)"
        )
        if kb_info.get("data_source_id"):
            logger.info(f"  Last data source ID: {kb_info['data_source_id']}")
        logger.info(f"  Knowledge Base Role: {knowledge_base_role_arn}")
        logger.info("  KB type: MANAGED (embeddingModelType=MANAGED)")
        logger.info("  Parser: SMART_PARSING (service-managed multimodal)")
        logger.info("  Storage: Bedrock-managed (no OpenSearch)")
        logger.info("  ACL: per-user DS aclEnabled=true + global ACL JSON")
        if kb_info.get("global_acl_uri"):
            logger.info(f"  Global ACL: {kb_info['global_acl_uri']}")
        if agentcore_websearch_gateway_info:
            logger.info(
                f"  AgentCore Web Search Gateway: "
                f"{agentcore_websearch_gateway_info.get('gateway_name')} "
                f"({agentcore_websearch_gateway_info.get('gateway_id')})"
            )
            logger.info(
                f"  AgentCore Web Search Gateway URL: "
                f"{agentcore_websearch_gateway_info.get('gateway_url')}"
            )
        logger.info(f"Total deployment time: {elapsed_time / 60:.2f} minutes")
        logger.info("=" * 60)

        config_path = "application/config.json"
        config_data: Dict = {}
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except FileNotFoundError:
            logger.info(f"Creating new {config_path}")
        except Exception as e:
            logger.warning(f"Could not read existing {config_path}: {e}")

        # Drop customer-managed OpenSearch fields if present from the copy
        for obsolete in ("collectionArn", "opensearch_url"):
            config_data.pop(obsolete, None)

        config_data.update(
            {
                "projectName": project_name,
                "accountId": account_id,
                "region": region,
                "knowledge_base_id": kb_info["knowledge_base_id"],
                "knowledge_base_role": knowledge_base_role_arn,
                "knowledge_base_type": "MANAGED",
                "embedding_model_type": "MANAGED",
                "data_source_id": kb_info.get("data_source_id") or "",
                "acl_enabled": True,
                "per_user_data_source": True,
                "global_acl_uri": kb_info.get(
                    "global_acl_uri",
                    f"s3://{s3_bucket_name}/acl/{project_name}-global-acl.json",
                ),
                "s3_bucket": s3_bucket_name,
                "s3_arn": f"arn:aws:s3:::{s3_bucket_name}",
                "s3_docs_prefix": f"docs/{project_name}/",
                "s3_uri": f"s3://{s3_bucket_name}/docs/{project_name}/",
                "sharing_url": f"https://{cloudfront_info['domain']}",
                "cloudfront_distribution_id": cloudfront_info["id"],
            }
        )
        _apply_websearch_gateway_config(config_data, agentcore_websearch_gateway_info)

        try:
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(config_data, f, indent=2)
            logger.info(f"✓ Updated {config_path}")
        except Exception as e:
            logger.warning(f"Could not update {config_path}: {e}")

        logger.info("")
        logger.info(f" CloudFront URL: https://{cloudfront_info['domain']}")
        logger.info(f" Docs path: s3://{s3_bucket_name}/docs/{project_name}/")
        logger.info("=" * 60)

    except Exception as e:
        elapsed_time = time.time() - start_time
        logger.error("")
        logger.error("=" * 60)
        logger.error("Deployment Failed!")
        logger.error("=" * 60)
        logger.error(f"Error: {e}")
        logger.error(f"Deployment time before failure: {elapsed_time / 60:.2f} minutes")
        logger.error("=" * 60)
        import traceback

        logger.error(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
