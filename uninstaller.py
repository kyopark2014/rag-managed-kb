#!/usr/bin/env python3
"""
AWS Infrastructure Uninstaller for rag-managed-kb.

Deletes project-owned Managed Knowledge Base and IAM roles.
Shared S3 bucket and CloudFront distribution are intentionally preserved.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

import boto3
from botocore.exceptions import ClientError

# Configuration (must match installer.py)
project_name = "rag-managed-kb"
region = "us-west-2"
AGENTCORE_GATEWAY_REGION = "us-west-2"
AGENTCORE_WEBSEARCH_GATEWAY_NAME = "managed-agent"
EXISTING_CLOUDFRONT_DISTRIBUTION_ID = "E3JDPI9KDXGKCH"

sts_client = boto3.client("sts", region_name=region)
account_id = sts_client.get_caller_identity()["Account"]
bucket_name = f"storage-for-rag-project-{account_id}-{region}"

s3_client = boto3.client("s3", region_name=region)
iam_client = boto3.client("iam", region_name=region)
bedrock_agent_client = boto3.client("bedrock-agent", region_name=region)
agentcore_control_client = boto3.client(
    "bedrock-agentcore-control",
    region_name=AGENTCORE_GATEWAY_REGION,
)


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger(__name__)


logger = setup_logging()


def delete_knowledge_bases():
    """Delete Managed Knowledge Bases named after this project."""
    logger.info("[1/4] Deleting Managed Knowledge Bases")

    try:
        kb_list = bedrock_agent_client.list_knowledge_bases(maxResults=100)
        kb_ids = [
            kb["knowledgeBaseId"]
            for kb in kb_list.get("knowledgeBaseSummaries", [])
            if kb["name"] == project_name
        ]

        if not kb_ids:
            logger.info(f"  No Knowledge Base found with name: {project_name}")
            return

        for kb_id in kb_ids:
            logger.info(f"  Deleting Knowledge Base: {kb_id}")
            try:
                data_sources = bedrock_agent_client.list_data_sources(
                    knowledgeBaseId=kb_id, maxResults=100
                )
                for ds in data_sources.get("dataSourceSummaries", []):
                    try:
                        bedrock_agent_client.delete_data_source(
                            knowledgeBaseId=kb_id,
                            dataSourceId=ds["dataSourceId"],
                        )
                        logger.info(f"    Deleted data source: {ds['dataSourceId']}")
                    except Exception as e:
                        logger.warning(
                            f"    Could not delete data source {ds['dataSourceId']}: {e}"
                        )

                bedrock_agent_client.delete_knowledge_base(knowledgeBaseId=kb_id)

                waited = 0
                while waited < 180:
                    try:
                        status = bedrock_agent_client.get_knowledge_base(
                            knowledgeBaseId=kb_id
                        )["knowledgeBase"]["status"]
                        if status == "DELETED":
                            break
                        time.sleep(5)
                        waited += 5
                    except ClientError as e:
                        if e.response["Error"]["Code"] == "ResourceNotFoundException":
                            break
                        raise
                logger.info(f"  ✓ Deleted Knowledge Base: {kb_id}")
            except ClientError as e:
                if e.response["Error"]["Code"] == "ResourceNotFoundException":
                    logger.info(f"  Knowledge Base {kb_id} already deleted")
                else:
                    logger.warning(f"  Could not delete Knowledge Base {kb_id}: {e}")

        logger.info("✓ Knowledge Bases deleted")
    except Exception as e:
        logger.error(f"Error deleting Knowledge Bases: {e}")


def clear_project_docs_prefix():
    """Remove objects under docs/{project}/ only (keep shared bucket)."""
    logger.info(f"[2/4] Clearing S3 prefix docs/{project_name}/ in {bucket_name}")
    prefix = f"docs/{project_name}/"
    try:
        s3_client.head_bucket(Bucket=bucket_name)
    except ClientError:
        logger.info(f"  Bucket not found (skip): {bucket_name}")
        return

    deleted = 0
    continuation = None
    while True:
        kwargs = {"Bucket": bucket_name, "Prefix": prefix}
        if continuation:
            kwargs["ContinuationToken"] = continuation
        response = s3_client.list_objects_v2(**kwargs)
        objects = [{"Key": obj["Key"]} for obj in response.get("Contents", [])]
        if objects:
            s3_client.delete_objects(
                Bucket=bucket_name, Delete={"Objects": objects, "Quiet": True}
            )
            deleted += len(objects)
        if not response.get("IsTruncated"):
            break
        continuation = response.get("NextContinuationToken")

    logger.info(f"✓ Cleared {deleted} object(s) under {prefix}")
    logger.info(
        f"  Shared bucket preserved: {bucket_name} "
        f"(CloudFront {EXISTING_CLOUDFRONT_DISTRIBUTION_ID} untouched)"
    )


def _list_all_agentcore_gateways():
    gateways = []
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


def _list_all_agentcore_gateway_targets(gateway_id: str):
    targets = []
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


def delete_agentcore_websearch_gateway(skip_confirmation: bool = False) -> bool:
    """Optionally delete shared managed-agent gateway (default: keep)."""
    logger.info("[3/4] AgentCore Web Search gateway")

    gateway_id = None
    for gateway in _list_all_agentcore_gateways():
        if gateway.get("name") == AGENTCORE_WEBSEARCH_GATEWAY_NAME:
            gateway_id = gateway["gatewayId"]
            break

    if not gateway_id:
        logger.info(
            f"  No AgentCore gateway named {AGENTCORE_WEBSEARCH_GATEWAY_NAME}"
        )
        return False

    if not skip_confirmation:
        print(
            f"\nShared AgentCore gateway '{AGENTCORE_WEBSEARCH_GATEWAY_NAME}' "
            f"({gateway_id}) is used by other projects."
        )
        answer = input("Delete it anyway? (yes/no) [no]: ").strip().lower()
        if answer != "yes":
            logger.info("  Keeping AgentCore gateway (shared resource)")
            return False

    try:
        for target in _list_all_agentcore_gateway_targets(gateway_id):
            target_id = target.get("targetId")
            if not target_id:
                continue
            try:
                agentcore_control_client.delete_gateway_target(
                    gatewayIdentifier=gateway_id,
                    targetId=target_id,
                )
                logger.info(f"  Deleted gateway target: {target_id}")
            except Exception as e:
                logger.warning(f"  Could not delete target {target_id}: {e}")

        agentcore_control_client.delete_gateway(gatewayIdentifier=gateway_id)
        logger.info(f"✓ Deleted AgentCore gateway: {gateway_id}")
        return True
    except Exception as e:
        logger.warning(f"  Could not delete AgentCore gateway: {e}")
        return False


def delete_iam_roles(delete_agentcore_gateway_role: bool = False):
    """Delete project IAM roles."""
    logger.info("[4/4] Deleting IAM roles")
    role_names = [f"role-knowledge-base-for-{project_name}-{region}"]
    if delete_agentcore_gateway_role:
        role_names.append(f"role-agentcore-gateway-websearch-for-{project_name}")
    else:
        logger.info(
            "  Keeping AgentCore gateway role "
            f"(role-agentcore-gateway-websearch-for-{project_name})"
        )

    for role_name in role_names:
        try:
            policies = iam_client.list_role_policies(RoleName=role_name)
            for policy_name in policies.get("PolicyNames", []):
                iam_client.delete_role_policy(
                    RoleName=role_name, PolicyName=policy_name
                )
            attached = iam_client.list_attached_role_policies(RoleName=role_name)
            for policy in attached.get("AttachedPolicies", []):
                iam_client.detach_role_policy(
                    RoleName=role_name, PolicyArn=policy["PolicyArn"]
                )
            iam_client.delete_role(RoleName=role_name)
            logger.info(f"  ✓ Deleted role: {role_name}")
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchEntity":
                logger.info(f"  Role not found (skip): {role_name}")
            else:
                logger.warning(f"  Could not delete role {role_name}: {e}")

    logger.info("✓ IAM roles processed")


def main():
    logger.info("=" * 60)
    logger.info("Starting Managed KB Infrastructure Cleanup")
    logger.info("=" * 60)
    logger.info(f"Project: {project_name}")
    logger.info(f"Region: {region}")
    logger.info(f"Account ID: {account_id}")
    logger.info(f"Shared S3 (prefix only): {bucket_name}/docs/{project_name}/")
    logger.info(
        f"Shared CloudFront preserved: {EXISTING_CLOUDFRONT_DISTRIBUTION_ID}"
    )
    logger.info("=" * 60)

    parser = argparse.ArgumentParser(
        description="Delete Managed KB resources created by installer.py"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip confirmation prompt and proceed with deletion",
    )
    parser.add_argument(
        "--delete-agentcore-gateway",
        action="store_true",
        help=(
            "Delete shared AgentCore managed-agent gateway "
            "(default: keep shared gateway)"
        ),
    )
    parser.add_argument(
        "--keep-docs",
        action="store_true",
        help=f"Do not delete objects under docs/{project_name}/",
    )
    args = parser.parse_args()

    if not args.yes:
        print("\n" + "=" * 60)
        print("WARNING: This will delete Managed KB resources for this project")
        print("=" * 60)
        print(f"  Project:     {project_name}")
        print(f"  Region:      {region}")
        print(f"  KB + role:   will be deleted")
        print(f"  S3 prefix:   docs/{project_name}/ "
              f"{'(kept)' if args.keep_docs else '(cleared)'}")
        print(f"  S3 bucket:   {bucket_name} (SHARED — preserved)")
        print(
            f"  CloudFront:  {EXISTING_CLOUDFRONT_DISTRIBUTION_ID} "
            "(SHARED — preserved)"
        )
        print("=" * 60)
        response = input("\nAre you sure you want to continue? (yes/no): ")
        if response.lower() != "yes":
            print("Uninstallation cancelled.")
            sys.exit(0)

    start_time = time.time()
    try:
        delete_knowledge_bases()
        if not args.keep_docs:
            clear_project_docs_prefix()
        else:
            logger.info(f"[2/4] Keeping docs/{project_name}/ (--keep-docs)")

        agentcore_gateway_deleted = delete_agentcore_websearch_gateway(
            skip_confirmation=args.delete_agentcore_gateway
        )
        delete_iam_roles(delete_agentcore_gateway_role=agentcore_gateway_deleted)

        elapsed_time = time.time() - start_time
        logger.info("")
        logger.info("=" * 60)
        logger.info("Infrastructure Cleanup Completed!")
        logger.info("=" * 60)
        logger.info(f"Total cleanup time: {elapsed_time / 60:.2f} minutes")
        logger.info(
            "Shared S3 bucket and CloudFront were not deleted."
        )
        logger.info("=" * 60)
    except Exception as e:
        elapsed_time = time.time() - start_time
        logger.error("")
        logger.error("=" * 60)
        logger.error("Cleanup Failed!")
        logger.error("=" * 60)
        logger.error(f"Error: {e}")
        logger.error(f"Cleanup time before failure: {elapsed_time / 60:.2f} minutes")
        logger.error("=" * 60)
        import traceback

        logger.error(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
