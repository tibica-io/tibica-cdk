"""Platform concerns for Tibica CDK apps, applied with one call.

An app adds this to its `app.py`, before `app.synth()`:

    from tibica_cdk import apply_platform_aspects

    print(apply_platform_aspects(app))

What happens is decided by the build environment the Tibica Control Plane sets,
not by the app:

| Concern | Switched on by | Effect |
| --- | --- | --- |
| Revenue Measurement | `AWS_MARKETPLACE_PRODUCT_CODE`, `AWS_PARTNER_CENTRAL_ACCOUNT_ID` | `aws-apn-id-<account>=pc:<code>` on every taggable resource |
| Runtime tags | any platform tag | `TIBICA_PLATFORM_TAGS` (JSON) on every Lambda, for stacks and resources created at runtime |
| Observability | `OBSERVABILITY_ENDPOINT`, `OBSERVABILITY_TOKEN_SECRET_ARN`, `OBSERVABILITY_DATASET` | Lambda extension layer and settings |

With none of them set, the app synthesizes exactly as it would without this call.
"""

import os
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional

from aws_cdk import Annotations, Aspects, Tags
from constructs import IConstruct

from tibica_cdk.legacy_tags import LEGACY_APN_KEY, LegacyTagCleanup
from tibica_cdk.observability import ObservabilityAspect
from tibica_cdk.platform_env import PLATFORM_TAGS_ENV, PlatformEnvAspect, decode_tags, encode_tags
from tibica_cdk.revenue_measurement import (
    PARTNER_CENTRAL_ACCOUNT_ENV,
    PRODUCT_CODE_ENV,
    prm_tags,
)

__all__ = [
    "apply_platform_aspects",
    "LegacyTagCleanup",
    "LEGACY_APN_KEY",
    "observability_from_env",
    "platform_tags",
    "PlatformReport",
    "ObservabilityAspect",
    "PlatformEnvAspect",
    "PLATFORM_TAGS_ENV",
    "PRODUCT_CODE_ENV",
    "PARTNER_CENTRAL_ACCOUNT_ENV",
    "decode_tags",
    "encode_tags",
]

OBSERVABILITY_ENDPOINT_ENV = "OBSERVABILITY_ENDPOINT"
OBSERVABILITY_TOKEN_SECRET_ARN_ENV = "OBSERVABILITY_TOKEN_SECRET_ARN"
OBSERVABILITY_DATASET_ENV = "OBSERVABILITY_DATASET"


@dataclass
class PlatformReport:
    """What `apply_platform_aspects` set up. Lists fill in during synth."""

    tags: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    runtime_env: Optional[PlatformEnvAspect] = None
    observability: Optional[ObservabilityAspect] = None

    def __str__(self) -> str:
        lines = [f"tibica-cdk: platform tags {sorted(self.tags) or 'none'}"]
        lines += [f"tibica-cdk: warning: {warning}" for warning in self.warnings]
        if self.observability is not None:
            lines.append("tibica-cdk: observability on")
        return "\n".join(lines)


def platform_tags(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The platform tags the build environment asks for, as `{key: value}`."""
    tags, _ = prm_tags(os.environ if environ is None else environ)
    return tags


def observability_from_env(
    environ: Mapping[str, str],
    **settings,
) -> Optional[ObservabilityAspect]:
    """Build the observability Aspect from `OBSERVABILITY_*`, or None when they are incomplete.

    `settings` are passed to `ObservabilityAspect`, for app-specific values such as
    `service_name_prefix` or `skip_paths`.
    """
    endpoint = (environ.get(OBSERVABILITY_ENDPOINT_ENV) or "").strip()
    token_secret_arn = (environ.get(OBSERVABILITY_TOKEN_SECRET_ARN_ENV) or "").strip()
    dataset = (environ.get(OBSERVABILITY_DATASET_ENV) or "").strip()
    if not (endpoint and token_secret_arn and dataset):
        return None
    return ObservabilityAspect(endpoint=endpoint, token_secret_arn=token_secret_arn, dataset=dataset, **settings)


def apply_platform_aspects(
    scope: IConstruct,
    *,
    environ: Optional[Mapping[str, str]] = None,
    observability: Optional[ObservabilityAspect] = None,
    observability_settings: Optional[Mapping[str, object]] = None,
    runtime_env: bool = True,
    runtime_env_skip_paths: Iterable[str] = (),
) -> PlatformReport:
    """Apply every platform concern the build environment asks for to `scope`, usually the App.

    :param environ: Build environment. Default: `os.environ`.
    :param observability: An explicit observability Aspect, for apps that configure it in code
        (the Control Plane). Default: built from `OBSERVABILITY_*`.
    :param observability_settings: Extra `ObservabilityAspect` arguments when it is built from the environment.
    :param runtime_env: Add `TIBICA_PLATFORM_TAGS` to Lambdas. Turn off for an app that creates
        nothing at runtime and has functions near the 4 KB environment limit.
    :param runtime_env_skip_paths: Construct path substrings that never get `TIBICA_PLATFORM_TAGS`.
    """
    environ = os.environ if environ is None else environ
    report = PlatformReport()

    tags, warnings = prm_tags(environ)
    report.tags = tags
    report.warnings.extend(warnings)
    for warning in warnings:
        Annotations.of(scope).add_warning_v2("tibica-cdk:revenue-measurement", warning)

    # Tags.of adds an Aspect. It is added here, not from inside another Aspect,
    # because CDK does not run Aspects added during Aspect invocation.
    for key, value in tags.items():
        Tags.of(scope).add(key, value)

    if runtime_env and tags:
        report.runtime_env = PlatformEnvAspect(tags, skip_paths=runtime_env_skip_paths)
        Aspects.of(scope).add(report.runtime_env)

    if observability is None:
        observability = observability_from_env(environ, **dict(observability_settings or {}))
    if observability is not None and observability.enabled:
        report.observability = observability
        Aspects.of(scope).add(observability)

    return report
