"""Remove legacy tag keys from resources an app created at runtime, and add the current platform tags.

A CloudFormation custom resource handler, run by the CDK Provider framework on
Create and on every Update whose properties change. It never fails the deploy:
anything it cannot clean is logged and left as it is.

Properties:
    LegacyKeys     tag keys to remove, for example ["aws-apn-id"]
    MatchTags      {key: value} every cleaned resource must carry, to stay inside one app's resources
    ReplacementTags {key: value} to add where a legacy key was removed
    Regions        regions to search with the Resource Groups Tagging API
    OwnStack       the app's own stack; its resources are left to CloudFormation
    IncludeIam     "true" to also clean IAM users, roles and customer-managed policies
"""

import json
import logging

import boto3
from botocore.config import Config

logger = logging.getLogger()
logger.setLevel(logging.INFO)

BATCH = 20  # UntagResources and TagResources accept at most 20 ARNs per call.
STACK_NAME_TAG = "aws:cloudformation:stack-name"
_CONFIG = Config(retries={"max_attempts": 8, "mode": "adaptive"})


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _matches(tags: dict, match: dict) -> bool:
    return all(tags.get(key) == value for key, value in match.items())


def find_tagged(client, legacy_keys, match, own_stack) -> list:
    """ARNs carrying any legacy key and every match tag, outside the app's own stack."""
    found = {}
    paginator = client.get_paginator("get_resources")
    for legacy_key in legacy_keys:
        filters = [{"Key": legacy_key}] + [{"Key": k, "Values": [v]} for k, v in match.items()]
        for page in paginator.paginate(TagFilters=filters, ResourcesPerPage=100):
            for mapping in page.get("ResourceTagMappingList", []):
                tags = {tag["Key"]: tag["Value"] for tag in mapping.get("Tags", [])}
                if own_stack and tags.get(STACK_NAME_TAG) == own_stack:
                    continue
                found[mapping["ResourceARN"]] = True
    return list(found)


def clean_region(region, legacy_keys, match, replacement, own_stack) -> dict:
    client = boto3.client("resourcegroupstaggingapi", region_name=region, config=_CONFIG)
    arns = find_tagged(client, legacy_keys, match, own_stack)
    cleaned, failed = [], {}
    for batch in _chunks(arns, BATCH):
        if replacement:
            result = client.tag_resources(ResourceARNList=batch, Tags=replacement)
            failed.update(result.get("FailedResourcesMap", {}))
        result = client.untag_resources(ResourceARNList=batch, TagKeys=list(legacy_keys))
        batch_failed = result.get("FailedResourcesMap", {})
        failed.update(batch_failed)
        cleaned += [arn for arn in batch if arn not in batch_failed]
    return {"region": region, "found": len(arns), "cleaned": cleaned, "failed": failed}


# (list call, list key, name field, tag list call, tag call, untag call, name argument)
_IAM_KINDS = (
    ("list_users", "Users", "UserName", "list_user_tags", "tag_user", "untag_user", "UserName"),
    ("list_roles", "Roles", "RoleName", "list_role_tags", "tag_role", "untag_role", "RoleName"),
    ("list_policies", "Policies", "Arn", "list_policy_tags", "tag_policy", "untag_policy", "PolicyArn"),
)


def clean_iam(legacy_keys, match, replacement) -> dict:
    iam = boto3.client("iam", config=_CONFIG)
    cleaned, failed = [], {}
    for list_call, list_key, name_field, tags_call, tag_call, untag_call, arg in _IAM_KINDS:
        kwargs = {"Scope": "Local"} if list_call == "list_policies" else {}
        for page in iam.get_paginator(list_call).paginate(**kwargs):
            for item in page.get(list_key, []):
                name = item[name_field]
                try:
                    tag_list = getattr(iam, tags_call)(**{arg: name}).get("Tags", [])
                    tags = {tag["Key"]: tag["Value"] for tag in tag_list}
                    legacy = [key for key in legacy_keys if key in tags]
                    if not legacy or not _matches(tags, match):
                        continue
                    if replacement:
                        getattr(iam, tag_call)(
                            **{arg: name, "Tags": [{"Key": k, "Value": v} for k, v in replacement.items()]}
                        )
                    getattr(iam, untag_call)(**{arg: name, "TagKeys": legacy})
                    cleaned.append(f"{list_key}:{name}")
                except Exception as error:  # noqa: BLE001 - report and move on
                    failed[f"{list_key}:{name}"] = f"{type(error).__name__}: {error}"
    return {"region": "iam", "cleaned": cleaned, "failed": failed}


def clean(props: dict) -> list:
    legacy_keys = [key for key in props.get("LegacyKeys", []) if key]
    match = props.get("MatchTags") or {}
    replacement = props.get("ReplacementTags") or {}
    own_stack = props.get("OwnStack") or ""
    if not legacy_keys or not match:
        return [{"skipped": "LegacyKeys and MatchTags are required"}]

    reports = []
    for region in dict.fromkeys(region for region in props.get("Regions", []) if region):
        try:
            reports.append(clean_region(region, legacy_keys, match, replacement, own_stack))
        except Exception as error:  # noqa: BLE001 - never fail the deploy
            reports.append({"region": region, "error": f"{type(error).__name__}: {error}"})
    if str(props.get("IncludeIam", "")).lower() == "true":
        try:
            reports.append(clean_iam(legacy_keys, match, replacement))
        except Exception as error:  # noqa: BLE001
            reports.append({"region": "iam", "error": f"{type(error).__name__}: {error}"})
    return reports


def on_event(event, _context):
    physical_id = event.get("PhysicalResourceId") or "legacy-tag-cleanup"
    if event["RequestType"] == "Delete":
        return {"PhysicalResourceId": physical_id}
    reports = clean(event.get("ResourceProperties", {}))
    logger.info(json.dumps({"legacyTagCleanup": reports}, default=str))
    total = sum(len(report.get("cleaned", [])) for report in reports)
    return {"PhysicalResourceId": physical_id, "Data": {"Cleaned": str(total)}}
