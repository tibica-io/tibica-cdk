"""Remove legacy tag keys from resources an app created at runtime, and add the current platform tags.

A CloudFormation custom resource handler, run by the CDK Provider framework on
Create and on every Update whose properties change. It never fails the deploy:
anything it cannot clean is logged and left as it is.

Properties:
    LegacyKeys     tag keys to remove, for example ["aws-apn-id"]
    MatchTags      {key: value} every cleaned resource must carry, to stay inside one app's resources
    ReplacementTags {key: value} to add where a legacy key was removed
    Regions        regions to search with the Resource Groups Tagging API
    OwnStack       the app's own stack; its resources and its nested stacks' are left to CloudFormation
    StackRegion    the own stack's region
    IncludeIam     "true" to also clean IAM users, roles and customer-managed policies
"""

import json
import logging
import time

import boto3
from botocore.config import Config

logger = logging.getLogger()
logger.setLevel(logging.INFO)

BATCH = 20  # UntagResources and TagResources accept at most 20 ARNs per call.
STACK_NAME_TAG = "aws:cloudformation:stack-name"
_CONFIG = Config(retries={"max_attempts": 8, "mode": "adaptive"})
# Stop starting new work this long before the function times out, so a large
# account ends with a logged partial cleanup, never a failed deploy.
SAFETY_MARGIN_SECONDS = 90


# CloudFormation IAM types the cleanup can touch, keyed to clean_iam's list keys.
# A ManagedPolicy's physical ID is its ARN, which is what list_policies returns too.
_IAM_STACK_TYPES = {"AWS::IAM::User": "Users", "AWS::IAM::Role": "Roles", "AWS::IAM::ManagedPolicy": "Policies"}


class Budget:
    def __init__(self, deadline: float):
        self.deadline = deadline

    @property
    def exhausted(self) -> bool:
        return time.monotonic() >= self.deadline


def own_stack_resources(region: str, own_stack: str) -> tuple:
    """Names of the app's stack and every nested stack, and the physical IDs of their IAM resources.

    CloudFormation owns these and drops the legacy key itself on update, so the cleanup leaves
    them alone. Nested stacks matter because their resources carry the nested stack's name.
    """
    stacks, iam_ids = set(), set()
    if not own_stack:
        return stacks, iam_ids
    cfn = boto3.client("cloudformation", region_name=region, config=_CONFIG)
    pending = [own_stack]
    while pending:
        stack = pending.pop()
        stacks.add(stack)
        for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
            for summary in page.get("StackResourceSummaries", []):
                physical_id = summary.get("PhysicalResourceId") or ""
                if summary["ResourceType"] == "AWS::CloudFormation::Stack" and physical_id:
                    # The physical ID of a nested stack is its stack ID (an ARN); the name is its second-to-last part.
                    pending.append(physical_id.split("/")[-2] if physical_id.startswith("arn:") else physical_id)
                elif summary["ResourceType"] in _IAM_STACK_TYPES and physical_id:
                    # IAM names are unique only within a type, so the type is part of the key.
                    iam_ids.add(f"{_IAM_STACK_TYPES[summary['ResourceType']]}:{physical_id}")
    return stacks, iam_ids


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _matches(tags: dict, match: dict) -> bool:
    return all(tags.get(key) == value for key, value in match.items())


def find_tagged(client, legacy_keys, match, owned_stacks) -> list:
    """ARNs carrying any legacy key and every match tag, outside the app's own stacks."""
    found = {}
    paginator = client.get_paginator("get_resources")
    for legacy_key in legacy_keys:
        filters = [{"Key": legacy_key}] + [{"Key": k, "Values": [v]} for k, v in match.items()]
        for page in paginator.paginate(TagFilters=filters, ResourcesPerPage=100):
            for mapping in page.get("ResourceTagMappingList", []):
                tags = {tag["Key"]: tag["Value"] for tag in mapping.get("Tags", [])}
                if tags.get(STACK_NAME_TAG) in owned_stacks:
                    continue
                found[mapping["ResourceARN"]] = True
    return list(found)


def clean_region(region, legacy_keys, match, replacement, owned_stacks, budget) -> dict:
    client = boto3.client("resourcegroupstaggingapi", region_name=region, config=_CONFIG)
    arns = find_tagged(client, legacy_keys, match, owned_stacks)
    cleaned, failed = [], {}
    for batch in _chunks(arns, BATCH):
        if budget.exhausted:
            return {"region": region, "found": len(arns), "cleaned": cleaned, "failed": failed, "incomplete": True}
        if replacement:
            result = client.tag_resources(ResourceARNList=batch, Tags=replacement)
            tag_failed = result.get("FailedResourcesMap", {})
            failed.update(tag_failed)
            # Never remove the legacy key from a resource that did not get the new tag: it would be left
            # with no attribution tag, and no later run could find it.
            batch = [arn for arn in batch if arn not in tag_failed]
        if not batch:
            continue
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


def clean_iam(legacy_keys, match, replacement, owned_ids=frozenset(), budget=None) -> dict:
    iam = boto3.client("iam", config=_CONFIG)
    cleaned, failed = [], {}
    for list_call, list_key, name_field, tags_call, tag_call, untag_call, arg in _IAM_KINDS:
        kwargs = {"Scope": "Local"} if list_call == "list_policies" else {}
        for page in iam.get_paginator(list_call).paginate(**kwargs):
            for item in page.get(list_key, []):
                if budget is not None and budget.exhausted:
                    return {"region": "iam", "cleaned": cleaned, "failed": failed, "incomplete": True}
                name = item[name_field]
                if f"{list_key}:{name}" in owned_ids:
                    continue  # the app's own stack; CloudFormation handles it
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


def clean(props: dict, budget: "Budget" = None) -> list:
    legacy_keys = [key for key in props.get("LegacyKeys", []) if key]
    match = props.get("MatchTags") or {}
    replacement = props.get("ReplacementTags") or {}
    own_stack = props.get("OwnStack") or ""
    if not legacy_keys or not match:
        return [{"skipped": "LegacyKeys and MatchTags are required"}]
    budget = budget or Budget(time.monotonic() + 600)
    regions = list(dict.fromkeys(region for region in props.get("Regions", []) if region))

    # Without the list of what the app's own stack owns, the cleanup could change resources
    # CloudFormation manages, so it does nothing rather than guess.
    try:
        owned_stacks, owned_iam = own_stack_resources(props.get("StackRegion") or regions[0], own_stack)
    except Exception as error:  # noqa: BLE001
        return [{"skipped": f"could not list the app's own stack: {type(error).__name__}: {error}"}]

    reports = []
    for region in regions:
        try:
            reports.append(clean_region(region, legacy_keys, match, replacement, owned_stacks, budget))
        except Exception as error:  # noqa: BLE001 - never fail the deploy
            reports.append({"region": region, "error": f"{type(error).__name__}: {error}"})
    if str(props.get("IncludeIam", "")).lower() == "true":
        try:
            reports.append(clean_iam(legacy_keys, match, replacement, owned_iam, budget))
        except Exception as error:  # noqa: BLE001
            reports.append({"region": "iam", "error": f"{type(error).__name__}: {error}"})
    return reports


def on_event(event, context):
    physical_id = event.get("PhysicalResourceId") or "legacy-tag-cleanup"
    if event["RequestType"] == "Delete":
        return {"PhysicalResourceId": physical_id}
    remaining = context.get_remaining_time_in_millis() / 1000 if context else 600
    budget = Budget(time.monotonic() + max(remaining - SAFETY_MARGIN_SECONDS, 0))
    try:
        reports = clean(event.get("ResourceProperties", {}), budget)
    except Exception as error:  # noqa: BLE001 - never fail the deploy
        reports = [{"error": f"{type(error).__name__}: {error}"}]
    logger.info(json.dumps({"legacyTagCleanup": reports}, default=str))
    total = sum(len(report.get("cleaned", [])) for report in reports)
    return {"PhysicalResourceId": physical_id, "Data": {"Cleaned": str(total)}}
