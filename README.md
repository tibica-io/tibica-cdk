# tibica-cdk

Platform concerns for Tibica CDK apps, applied as CDK Aspects with one call.

An app never holds platform values such as its AWS Marketplace product code or an
observability endpoint. The Tibica Control Plane passes them to each install and
update build as environment variables, and this package turns them into tags and
Lambda settings. With none of them set, the app synthesizes exactly as it would
without this package.

## Use

Pin a release in the app's dependencies:

```
tibica-cdk @ git+https://github.com/tibica-io/tibica-cdk@v0.1.0
```

Call it in `app.py`, before `app.synth()`:

```python
from tibica_cdk import apply_platform_aspects

print(apply_platform_aspects(app))
app.synth()
```

## What the build environment switches on

| Concern | Variables (set by the Control Plane) | Effect |
| :--- | :--- | :--- |
| Revenue Measurement | `AWS_MARKETPLACE_PRODUCT_CODE`, `AWS_PARTNER_CENTRAL_ACCOUNT_ID` | Tag `aws-apn-id-<account>` = `pc:<code>` on every taggable resource, nested stacks included |
| Runtime tags | any platform tag | `TIBICA_PLATFORM_TAGS` on every Lambda: compact JSON of the platform tags |
| Observability | `OBSERVABILITY_ENDPOINT`, `OBSERVABILITY_TOKEN_SECRET_ARN`, `OBSERVABILITY_DATASET` | Lambda extension layer and settings on every Python Lambda |

A malformed value is reported as a CDK warning and skipped. It never fails the
deploy.

## Resources created at runtime

Stack tags do not reach what an app creates from a Lambda, such as a
CloudFormation stack per website. Read the tags from the function's environment
and pass them on:

```python
import json, os

platform_tags = json.loads(os.environ.get("TIBICA_PLATFORM_TAGS") or "{}")
tags = [{"Key": k, "Value": v} for k, v in platform_tags.items()]
cloudformation.create_stack(..., Tags=app_tags + tags)
```

When the tag changes or disappears, `UpdateStack` removes or rewrites it on the
child stack's resources, so the role that calls it needs the services'
`TagResource` and `UntagResource` permissions.

`TIBICA_PLATFORM_TAGS` is skipped, and listed in the report, for a function whose
environment would exceed Lambda's 4 KB limit. Pass `runtime_env_skip_paths` to
exclude functions, or `runtime_env=False` for an app that creates nothing at
runtime.

## Observability settings

`observability_settings` passes app-specific values when the Aspect is built from
the environment, for example
`apply_platform_aspects(app, observability_settings={"service_name_prefix": "t.home/", "service_namespace": "tibica-apps"})`.
An app that configures observability in code passes its own `ObservabilityAspect`
as `observability=`.

`observability.py` is the vendor adapter and the only file that knows the vendor's
variable names.

## Develop

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest -q
```

CI runs the tests against `aws-cdk-lib` 2.114.0, the oldest version an app pins,
and the latest.
