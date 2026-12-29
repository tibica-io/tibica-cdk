"""Lambda observability through the Dash0 Lambda extension, applied as a CDK Aspect.

This module is the vendor adapter: it is the only place Dash0's names appear
(`DASH0_*` variables, the layer account and name). Everything that configures it
is vendor-neutral, so replacing the vendor means replacing this file.

Ported from `installator-cloud-git/src/observability/dash0_aspect.py`, which
documents the measurements behind each setting. Behaviour is the same; what was
read from the Control Plane's `config.py` is now an argument.

- Only author-written Python functions are instrumented. The L2
  `aws_lambda.Function` is used rather than the L1, because `add_layers()`
  handles an unresolved layer list and CDK's own helpers never exist as an L2
  Function.
- `AWS_LAMBDA_EXEC_WRAPPER` enables tracing; without it the extension collects
  logs only.
- The extension costs about 17 MB of memory, so functions below a floor (256 MB)
  are raised to it.
- Exporting at the end of an invocation added about 600 ms to the Control Plane
  authorizer, so latency-critical functions export on the next invocation.
- The token is never in a template: functions get the ARN of a secret.
"""

from typing import Iterable, List, Mapping, Optional

import jsii
from aws_cdk import Aws, IAspect, Stack, Token, aws_lambda as _lambda
from constructs import IConstruct

from tibica_cdk.service_name import ServiceNameRegistry, service_name_for

# Dash0's production layer-publishing account, and the default layer version.
DASH0_LAYER_ACCOUNT = "115813213817"
DEFAULT_LAYER_VERSION = "26"
MIN_MEMORY_MB = 256

# Functions CDK synthesizes for its own plumbing. The runtime check already
# excludes the Node.js ones; these are belt-and-braces for the Python one.
CDK_INTERNAL_PATH_MARKERS = (
    "CDKBucketDeployment",
    "LogRetention",
    "framework-onEvent",
    "framework-isComplete",
    "framework-onTimeout",
)


def dash0_layer_arn(region: str, version: str = DEFAULT_LAYER_VERSION) -> str:
    return f"arn:aws:lambda:{region}:{DASH0_LAYER_ACCOUNT}:layer:dash0-extension-python:{version}"


@jsii.implements(IAspect)
class ObservabilityAspect:
    """Adds the Lambda extension layer and its settings to every eligible function."""

    def __init__(
        self,
        *,
        endpoint: str,
        token_secret_arn: str,
        dataset: str,
        service_namespace: str = "",
        stack_name: str = "",
        layer_arn: Optional[str] = None,
        layer_version: str = DEFAULT_LAYER_VERSION,
        skip_paths: Iterable[str] = (),
        latency_critical: Iterable[str] = (),
        service_name_overrides: Optional[Mapping[str, str]] = None,
        service_name_prefix: str = "",
        resource_attributes: Optional[Mapping[str, str]] = None,
        min_memory_mb: int = MIN_MEMORY_MB,
    ) -> None:
        """
        :param endpoint: OTLP endpoint. Empty turns the Aspect off.
        :param token_secret_arn: ARN of the secret holding the ingest token. Empty turns the Aspect off.
            Pass a CloudFormation reference when the secret is in the same app, so it is created first.
        :param dataset: Dataset the telemetry lands in.
        :param service_namespace: `service.namespace` resource attribute.
        :param stack_name: Removed from construct ids when deriving service names.
        :param layer_arn: Extension layer ARN. Default: Dash0's layer in the function's region.
        :param skip_paths: Substrings of construct paths to leave uninstrumented, for example a
            function at the 4 KB environment limit or the 250 MB code-and-layers limit.
        :param latency_critical: Substrings of construct paths of functions on a request's critical path.
        :param service_name_overrides: Construct path substring to service name, for ids that clash.
        :param service_name_prefix: Prepended to every service name, for example `t.home/`.
        :param resource_attributes: Extra OpenTelemetry resource attributes, after `service.namespace`.
        """
        self.endpoint = endpoint
        self.token_secret_arn = token_secret_arn
        self.dataset = dataset
        self.service_namespace = service_namespace
        self.stack_name = stack_name
        self.layer_arn = layer_arn
        self.layer_version = layer_version
        self.skip_paths = tuple(skip_paths)
        self.latency_critical_markers = tuple(latency_critical)
        self.service_name_overrides = dict(service_name_overrides or {})
        self.service_name_prefix = service_name_prefix
        self.resource_attributes = dict(resource_attributes or {})
        self.min_memory_mb = min_memory_mb
        self.enabled = bool(endpoint and token_secret_arn)

        # Populated during synth so a verification pass can assert what was done.
        self.instrumented: List[str] = []
        self.skipped: List[str] = []
        self.latency_critical: List[str] = []
        self.memory_raised: List[str] = []
        self.service_names = ServiceNameRegistry()

    def visit(self, node: IConstruct) -> None:
        if not self.enabled:
            return
        if not isinstance(node, _lambda.Function):
            return
        if not self._is_eligible(node):
            self.skipped.append(node.node.path)
            return

        # add_environment merges into whatever the function already has.
        node.add_environment("AWS_LAMBDA_EXEC_WRAPPER", "/opt/wrapper")
        node.add_environment("DASH0_ENDPOINT", self.endpoint)
        node.add_environment("DASH0_TOKEN_SECRET_ARN", self.token_secret_arn)
        node.add_environment("DASH0_DATASET", self.dataset)

        service_name = service_name_for(
            node.node.path,
            node.node.id,
            self.stack_name,
            overrides=self.service_name_overrides,
            prefix=self.service_name_prefix,
        )
        self.service_names.claim(service_name, node.node.path)
        node.add_environment("OTEL_SERVICE_NAME", service_name)

        # Every byte here is repeated in the template once per function, so only
        # what a reader needs.
        resource_attributes = self._resource_attributes()
        if resource_attributes:
            node.add_environment("OTEL_RESOURCE_ATTRIBUTES", resource_attributes)

        if any(marker in node.node.path for marker in self.latency_critical_markers):
            node.add_environment("DASH0_SEND_ON_INVOCATION_END", "false")
            self.latency_critical.append(node.node.path)

        self._raise_memory_floor(node)

        # Imported into the function's own scope: a layer imported once in a parent
        # stack and used from a nested stack would become a cross-stack parameter.
        node.add_layers(_lambda.LayerVersion.from_layer_version_arn(node, "Dash0Extension", self._layer_arn_for(node)))

        self.instrumented.append(node.node.path)

    def _resource_attributes(self) -> str:
        attributes = {}
        if self.service_namespace:
            attributes["service.namespace"] = self.service_namespace
        attributes.update(self.resource_attributes)
        return ",".join(f"{key}={value}" for key, value in attributes.items())

    def _layer_arn_for(self, node: _lambda.Function) -> str:
        if self.layer_arn:
            return self.layer_arn
        region = Stack.of(node).region
        if Token.is_unresolved(region):
            region = Aws.REGION
        return dash0_layer_arn(region, self.layer_version)

    def _raise_memory_floor(self, node: _lambda.Function) -> None:
        """Raise the function to the memory floor if it is configured below it.

        Done on the L1 CfnFunction because the L2 Function exposes no setter. An
        unset memory size is CloudFormation's 128 MB default.
        """
        cfn = node.node.default_child
        if not isinstance(cfn, _lambda.CfnFunction):
            return

        current = cfn.memory_size
        if current is not None and not isinstance(current, (int, float)):
            # an unresolved token: cannot compare, so leave it alone
            return

        effective = 128 if current is None else int(current)
        if effective < self.min_memory_mb:
            cfn.memory_size = self.min_memory_mb
            self.memory_raised.append(f"{node.node.path} {effective}->{self.min_memory_mb}")

    def _is_eligible(self, node: _lambda.Function) -> bool:
        if any(marker in node.node.path for marker in CDK_INTERNAL_PATH_MARKERS):
            return False
        if any(marker in node.node.path for marker in self.skip_paths):
            return False
        # Container-image functions cannot take layers.
        if isinstance(node, _lambda.DockerImageFunction):
            return False
        # Only runtimes the Python extension layer supports.
        return node.runtime.name.startswith("python")
