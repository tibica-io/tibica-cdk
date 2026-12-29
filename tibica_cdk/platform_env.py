"""Hands the platform tags to every Lambda, so runtime code can apply them too.

Stack tags reach every resource CloudFormation creates. They do not reach what an
app creates at runtime: t.Site and t.Webpages create one CloudFormation stack per
website from a Lambda, and t.Git creates CodeCommit repositories, IAM roles and
EventBridge rules directly. Those calls take the tags from `TIBICA_PLATFORM_TAGS`,
a compact JSON object, so app code never knows what the platform tags are.

Lambda caps a function's environment at 4 KB. This Aspect estimates the size
before adding the variable and skips, with a report entry, a function that would
not fit. The estimate is the raw key and value bytes plus a fixed overhead for
serialization, the rule measured for the Control Plane's Dash0 instrumentation.
Values that are CloudFormation references are counted at a fixed length, because
their deployed length is unknown at synth time.
"""

import json
from typing import Dict, Iterable, List, Mapping

import jsii
from aws_cdk import IAspect, Stack, Token, aws_lambda as _lambda
from constructs import IConstruct

PLATFORM_TAGS_ENV = "TIBICA_PLATFORM_TAGS"

ENV_LIMIT_BYTES = 4096
# Lambda's serialization overhead on top of the raw key and value bytes.
ENV_OVERHEAD_BYTES = 350
# Assumed deployed length of a value that is a CloudFormation reference.
TOKEN_VALUE_BYTES = 128

# Functions CDK synthesizes for its own plumbing. Not app code, so they never
# read the variable.
CDK_INTERNAL_PATH_MARKERS = (
    "CDKBucketDeployment",
    "LogRetention",
    "framework-onEvent",
    "framework-isComplete",
    "framework-onTimeout",
)


def encode_tags(tags: Mapping[str, str]) -> str:
    return json.dumps(dict(tags), separators=(",", ":"), sort_keys=True)


def decode_tags(value: str) -> Dict[str, str]:
    """The runtime side, for apps that want it: `TIBICA_PLATFORM_TAGS` back to a dict."""
    if not value:
        return {}
    return {str(k): str(v) for k, v in json.loads(value).items()}


@jsii.implements(IAspect)
class PlatformEnvAspect:
    """Adds `TIBICA_PLATFORM_TAGS` to every app-written Lambda function."""

    def __init__(self, tags: Mapping[str, str], skip_paths: Iterable[str] = ()) -> None:
        self.value = encode_tags(tags)
        self.skip_paths = tuple(skip_paths)
        # Populated during synth, for the report and for tests.
        self.applied: List[str] = []
        self.skipped: List[str] = []
        # Functions whose environment could not be read; given the variable anyway.
        self.unmeasured: List[str] = []

    def visit(self, node: IConstruct) -> None:
        if not isinstance(node, _lambda.Function):
            return
        path = node.node.path
        if any(marker in path for marker in CDK_INTERNAL_PATH_MARKERS):
            return
        if any(marker in path for marker in self.skip_paths):
            self.skipped.append(f"{path}: listed in skip_paths")
            return

        estimate = self._estimated_env_bytes(node) + len(PLATFORM_TAGS_ENV) + len(self.value)
        if estimate > ENV_LIMIT_BYTES:
            self.skipped.append(f"{path}: environment would be about {estimate} bytes, over {ENV_LIMIT_BYTES}")
            return

        # Lambda@Edge functions cannot have environment variables. remove_in_edge
        # drops this one when the function is used at the edge instead of failing
        # the synth.
        node.add_environment(PLATFORM_TAGS_ENV, self.value, remove_in_edge=True)
        self.applied.append(path)

    def _estimated_env_bytes(self, node: _lambda.Function) -> int:
        cfn = node.node.default_child
        if not isinstance(cfn, _lambda.CfnFunction):
            return 0
        # The L1 `environment` getter does not see the L2's lazily rendered
        # variables; the resource's rendered properties do.
        try:
            properties = Stack.of(node).resolve(cfn._cfn_properties) or {}
        except Exception:  # noqa: BLE001 - a CDK internal; never fail the synth over an estimate
            self.unmeasured.append(node.node.path)
            return 0
        variables = (properties.get("environment") or {}).get("variables") or {}
        size = ENV_OVERHEAD_BYTES
        for key, value in variables.items():
            size += len(str(key))
            if isinstance(value, str) and not Token.is_unresolved(value):
                size += len(value.encode("utf-8"))
            else:
                size += TOKEN_VALUE_BYTES
        return size
