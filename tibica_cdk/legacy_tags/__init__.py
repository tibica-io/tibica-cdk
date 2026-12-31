"""Remove legacy tag keys from resources an app created at runtime.

CloudFormation removes a tag from the app's own stack when the template stops
adding it. Resources the app created at runtime (repositories, certificates,
rules, IAM users, child stacks) keep it until something removes it. This
construct does that once per install, on the app's next update:

    from tibica_cdk import LegacyTagCleanup

    LegacyTagCleanup(
        root_stack,
        "LegacyTagCleanup",
        match_tags={"tibica-customer": customer_id, "tibica-application": service_name},
        include_iam=True,
    )

Only resources carrying every `match_tags` pair are touched, and only the legacy
keys are removed. Where a legacy key is removed, the current platform tags are
added first. A failure is logged in the function's log group and never fails the
deploy.
"""

import os
from typing import Iterable, Mapping, Optional

from aws_cdk import CustomResource, Duration, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import custom_resources as cr
from constructs import Construct

from tibica_cdk.revenue_measurement import prm_tags

LEGACY_APN_KEY = "aws-apn-id"

_RUNTIME_DIR = os.path.join(os.path.dirname(__file__), "runtime")

# Tag management for the services Tibica apps create resources in at runtime.
# Only the tag actions: the function cannot read or change anything else.
_TAG_ACTIONS = [
    "tag:GetResources",
    "tag:TagResources",
    "tag:UntagResources",
    "acm:AddTagsToCertificate",
    "acm:RemoveTagsFromCertificate",
    "apigateway:PUT",
    "apigateway:DELETE",
    "cloudformation:TagResource",
    "cloudformation:UntagResource",
    "cloudfront:TagResource",
    "cloudfront:UntagResource",
    "codecommit:TagResource",
    "codecommit:UntagResource",
    "cognito-idp:TagResource",
    "cognito-idp:UntagResource",
    "dynamodb:TagResource",
    "dynamodb:UntagResource",
    "events:TagResource",
    "events:UntagResource",
    "lambda:TagResource",
    "lambda:UntagResource",
    "logs:TagResource",
    "logs:UntagResource",
    "s3:GetBucketTagging",
    "s3:PutBucketTagging",
    "states:TagResource",
    "states:UntagResource",
]
_STACK_ACTIONS = ["cloudformation:ListStackResources"]
_IAM_ACTIONS = [
    "iam:ListUsers",
    "iam:ListRoles",
    "iam:ListPolicies",
    "iam:ListUserTags",
    "iam:ListRoleTags",
    "iam:ListPolicyTags",
    "iam:TagUser",
    "iam:TagRole",
    "iam:TagPolicy",
    "iam:UntagUser",
    "iam:UntagRole",
    "iam:UntagPolicy",
]


class LegacyTagCleanup(Construct):
    """Custom resource that strips legacy tag keys from an app's runtime-created resources.

    :param match_tags: Tags that identify the app's resources in the account, for example
        `{"tibica-customer": "<id>", "tibica-application": "<service name>"}`. Required.
    :param legacy_keys: Tag keys to remove. Default: `aws-apn-id`.
    :param replacement_tags: Tags to add where a legacy key is removed. Default: the platform tags
        from the build environment, the same as `apply_platform_aspects`.
    :param regions: Regions to search. Default: the stack's region and us-east-1, where CloudFront
        certificates live.
    :param include_iam: Also clean IAM users, roles and customer-managed policies.
    :param version: Change it to run the cleanup again on the next update.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        match_tags: Mapping[str, str],
        legacy_keys: Iterable[str] = (LEGACY_APN_KEY,),
        replacement_tags: Optional[Mapping[str, str]] = None,
        regions: Optional[Iterable[str]] = None,
        include_iam: bool = False,
        version: str = "1",
        environ: Optional[Mapping[str, str]] = None,
    ):
        super().__init__(scope, construct_id)
        if not match_tags:
            raise ValueError("LegacyTagCleanup needs match_tags, so it only touches one app's resources")

        stack = Stack.of(self)
        if replacement_tags is None:
            replacement_tags, _ = prm_tags(os.environ if environ is None else environ)
        if regions is None:
            regions = [stack.region, "us-east-1"]

        self.function = lambda_.Function(
            self,
            # A distinctive id: observability names a function's service after its construct id.
            "TibicaLegacyTagCleanupFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.on_event",
            code=lambda_.Code.from_asset(_RUNTIME_DIR),
            timeout=Duration.minutes(15),
            memory_size=256,
            description="Removes legacy tag keys from resources the app created at runtime",
        )
        self.function.add_to_role_policy(iam.PolicyStatement(actions=_TAG_ACTIONS, resources=["*"]))
        self.function.add_to_role_policy(iam.PolicyStatement(actions=_STACK_ACTIONS, resources=["*"]))
        if include_iam:
            self.function.add_to_role_policy(iam.PolicyStatement(actions=_IAM_ACTIONS, resources=["*"]))

        provider = cr.Provider(self, "Provider", on_event_handler=self.function)
        self.resource = CustomResource(
            self,
            "Resource",
            service_token=provider.service_token,
            resource_type="Custom::TibicaLegacyTagCleanup",
            properties={
                "Version": version,
                "LegacyKeys": list(legacy_keys),
                "MatchTags": dict(match_tags),
                "ReplacementTags": dict(replacement_tags),
                "Regions": list(regions),
                "OwnStack": stack.stack_name,
                "StackRegion": stack.region,
                "IncludeIam": "true" if include_iam else "false",
            },
        )
