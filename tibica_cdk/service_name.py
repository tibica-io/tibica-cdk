"""The OpenTelemetry `service.name` each instrumented Lambda reports.

Without it, the Lambda extension reports the function's physical name, which
CloudFormation generates as `<stack>-<nested stack>-<construct id>-<hash>` and
truncates to 64 characters. The part a reader needs, the construct id, is the
part that gets cut.

The construct id is what the code calls the function, so it is the name used
here, with one cleanup: an id that embeds the stack name (for example
`installator-cloud-git_aws_marketplace_sqs_processor`) has it removed. The
physical name stays on every span as `faas.name`.

Ported from `installator-cloud-git/src/observability/service_name.py`. The
overrides are an argument here, because they belong to the app.
"""

import re
from typing import Dict, Mapping, Optional


def service_name_for(
    construct_path: str,
    construct_id: str,
    stack_name: str,
    overrides: Optional[Mapping[str, str]] = None,
    prefix: str = "",
) -> str:
    """Return the service name for the function at `construct_path`.

    `overrides` maps a substring of the construct path to a fixed name, for
    construct ids that are not unique across the app.
    """
    for marker, name in (overrides or {}).items():
        if marker in construct_path:
            return f"{prefix}{name}"

    name = construct_id.replace(stack_name, "") if stack_name else construct_id
    # Removing the stack name can leave a separator at either end, or two in a row.
    name = re.sub(r"[-_]{2,}", "_", name).strip("-_")
    return f"{prefix}{name or construct_id}"


class ServiceNameRegistry:
    """Rejects a second function with a service name already in use.

    Two functions sharing a name would merge their telemetry into one service
    with nothing to tell them apart, so a clash fails the synth rather than
    shipping. The fix is a service name override.
    """

    def __init__(self) -> None:
        self._paths: Dict[str, str] = {}

    def claim(self, name: str, construct_path: str) -> None:
        holder: Optional[str] = self._paths.get(name)
        if holder is not None and holder != construct_path:
            raise ValueError(
                f"Service name {name!r} is used by both {holder} and {construct_path}. "
                "Add one of them to the service name overrides."
            )
        self._paths[name] = construct_path
