import json

import aws_cdk as cdk
import pytest
from aws_cdk import aws_lambda as _lambda, aws_s3 as s3
from aws_cdk.assertions import Template

from tibica_cdk import (
    PLATFORM_TAGS_ENV,
    ObservabilityAspect,
    apply_platform_aspects,
    decode_tags,
    platform_tags,
)
from tibica_cdk.revenue_measurement import prm_tags

PRM_ENV = {
    "AWS_MARKETPLACE_PRODUCT_CODE": "7l64xmuopvfqx4ar5o8rqqw1s",
    "AWS_PARTNER_CENTRAL_ACCOUNT_ID": "334057996933",
}
PRM_KEY = "aws-apn-id-334057996933"
PRM_VALUE = "pc:7l64xmuopvfqx4ar5o8rqqw1s"

OBS_ENV = {
    "OBSERVABILITY_ENDPOINT": "https://otlp.example.com:4318",
    "OBSERVABILITY_TOKEN_SECRET_ARN": "arn:aws:secretsmanager:eu-west-1:111111111111:secret:tibica/observability/otlp-AbCdEf",
    "OBSERVABILITY_DATASET": "tibica-dev",
}


def _function(scope, construct_id, runtime=_lambda.Runtime.PYTHON_3_12, environment=None, memory_size=None):
    return _lambda.Function(
        scope,
        construct_id,
        runtime=runtime,
        handler="index.handler",
        code=_lambda.Code.from_inline("def handler(event, context):\n    return None\n"),
        environment=environment,
        memory_size=memory_size,
    )


def _build(environ, **kwargs):
    app = cdk.App()
    stack = cdk.Stack(app, "app-stack", env=cdk.Environment(account="111111111111", region="eu-west-1"))
    s3.Bucket(stack, "Bucket")
    _function(stack, "Worker", environment={"EXISTING": "1"})
    _function(stack, "NodeWorker", runtime=_lambda.Runtime.NODEJS_20_X)
    _function(stack, "Crowded", environment={f"VAR_{i:03d}": "x" * 30 for i in range(100)})
    nested = cdk.NestedStack(stack, "Nested")
    s3.Bucket(nested, "NestedBucket")
    _function(nested, "NestedWorker", memory_size=1024)
    report = apply_platform_aspects(app, environ=environ, **kwargs)
    app.synth()
    return report, Template.from_stack(stack), Template.from_stack(nested)


def _tags(resource):
    return {tag["Key"]: tag["Value"] for tag in resource.get("Properties", {}).get("Tags", [])}


def _env(template, logical_id_part):
    functions = template.find_resources("AWS::Lambda::Function")
    for logical_id, resource in functions.items():
        if logical_id.startswith(logical_id_part):
            return resource.get("Properties", {}).get("Environment", {}).get("Variables", {}), resource
    raise AssertionError(f"no function {logical_id_part}")


# Revenue Measurement tags


def test_prm_tags_from_env():
    assert prm_tags(PRM_ENV) == ({PRM_KEY: PRM_VALUE}, [])


def test_prm_tags_accept_24_character_code():
    # The Control Plane's own listing, faiqxfj85gqg5k67it675p14, is 24 characters.
    tags, warnings = prm_tags({**PRM_ENV, "AWS_MARKETPLACE_PRODUCT_CODE": "faiqxfj85gqg5k67it675p14"})
    assert tags == {PRM_KEY: "pc:faiqxfj85gqg5k67it675p14"} and warnings == []


@pytest.mark.parametrize(
    "environ",
    [
        {**PRM_ENV, "AWS_MARKETPLACE_PRODUCT_CODE": "Not-A-Code"},
        {**PRM_ENV, "AWS_PARTNER_CENTRAL_ACCOUNT_ID": "3340579969"},
        {"AWS_MARKETPLACE_PRODUCT_CODE": "7l64xmuopvfqx4ar5o8rqqw1s"},
    ],
)
def test_prm_tags_skip_bad_values_with_warning(environ):
    tags, warnings = prm_tags(environ)
    assert tags == {} and warnings


def test_platform_tags_empty_without_env():
    assert platform_tags({}) == {}


def test_nothing_changes_without_env():
    report, stack, nested = _build({})
    assert report.tags == {} and report.runtime_env is None and report.observability is None
    for template in (stack, nested):
        for resource in template.find_resources("AWS::S3::Bucket").values():
            assert not any(key.startswith("aws-apn-id") for key in _tags(resource))
        for resource in template.find_resources("AWS::Lambda::Function").values():
            assert PLATFORM_TAGS_ENV not in resource.get("Properties", {}).get("Environment", {}).get("Variables", {})


def test_tag_on_every_taggable_resource_including_nested_stacks():
    report, stack, nested = _build(PRM_ENV)
    assert report.tags == {PRM_KEY: PRM_VALUE}
    for template in (stack, nested):
        for resource_type in ("AWS::S3::Bucket", "AWS::Lambda::Function", "AWS::IAM::Role"):
            resources = template.find_resources(resource_type)
            assert resources, resource_type
            for resource in resources.values():
                tags = _tags(resource)
                assert tags.get(PRM_KEY) == PRM_VALUE
                assert "aws-apn-id" not in tags


def test_bad_values_warn_and_do_not_fail_synth():
    report, stack, _ = _build({**PRM_ENV, "AWS_MARKETPLACE_PRODUCT_CODE": "bad code"})
    assert report.tags == {} and report.warnings
    for resource in stack.find_resources("AWS::S3::Bucket").values():
        assert PRM_KEY not in _tags(resource)


# Runtime env


def test_runtime_env_on_app_functions():
    report, stack, nested = _build(PRM_ENV)
    worker, _ = _env(stack, "Worker")
    assert decode_tags(worker[PLATFORM_TAGS_ENV]) == {PRM_KEY: PRM_VALUE}
    assert worker["EXISTING"] == "1"
    node, _ = _env(stack, "NodeWorker")
    assert PLATFORM_TAGS_ENV in node
    nested_worker, _ = _env(nested, "NestedWorker")
    assert PLATFORM_TAGS_ENV in nested_worker
    assert any(path.endswith("/Worker") for path in report.runtime_env.applied)


def test_runtime_env_skips_function_near_4kb_limit():
    report, stack, _ = _build(PRM_ENV)
    crowded, _ = _env(stack, "Crowded")
    assert PLATFORM_TAGS_ENV not in crowded
    assert any("Crowded" in entry and "bytes" in entry for entry in report.runtime_env.skipped)


def test_runtime_env_skip_paths_and_switch():
    report, stack, _ = _build(PRM_ENV, runtime_env_skip_paths=["/Worker"])
    worker, _ = _env(stack, "Worker")
    assert PLATFORM_TAGS_ENV not in worker

    report, stack, _ = _build(PRM_ENV, runtime_env=False)
    assert report.runtime_env is None
    worker, resource = _env(stack, "Worker")
    assert PLATFORM_TAGS_ENV not in worker
    assert _tags(resource)[PRM_KEY] == PRM_VALUE


def test_runtime_env_value_is_compact_json():
    _, stack, _ = _build(PRM_ENV)
    worker, _ = _env(stack, "Worker")
    assert worker[PLATFORM_TAGS_ENV] == json.dumps({PRM_KEY: PRM_VALUE}, separators=(",", ":"))


# Observability


def test_observability_from_env():
    report, stack, nested = _build(OBS_ENV, observability_settings={"service_namespace": "tibica-apps"})
    assert report.observability is not None
    worker, resource = _env(stack, "Worker")
    assert worker["AWS_LAMBDA_EXEC_WRAPPER"] == "/opt/wrapper"
    assert worker["DASH0_ENDPOINT"] == OBS_ENV["OBSERVABILITY_ENDPOINT"]
    assert worker["DASH0_TOKEN_SECRET_ARN"] == OBS_ENV["OBSERVABILITY_TOKEN_SECRET_ARN"]
    assert worker["DASH0_DATASET"] == "tibica-dev"
    assert worker["OTEL_SERVICE_NAME"] == "Worker"
    assert worker["OTEL_RESOURCE_ATTRIBUTES"] == "service.namespace=tibica-apps"
    assert resource["Properties"]["MemorySize"] == 256
    assert resource["Properties"]["Layers"] == ["arn:aws:lambda:eu-west-1:115813213817:layer:dash0-extension-python:26"]
    node, _ = _env(stack, "NodeWorker")
    assert "DASH0_ENDPOINT" not in node
    _, nested_resource = _env(nested, "NestedWorker")
    assert nested_resource["Properties"]["MemorySize"] == 1024


def test_observability_off_when_incomplete():
    report, stack, _ = _build({**OBS_ENV, "OBSERVABILITY_DATASET": ""})
    assert report.observability is None
    worker, _ = _env(stack, "Worker")
    assert "DASH0_ENDPOINT" not in worker


def test_observability_explicit_matches_control_plane_settings():
    """The settings the Control Plane passes reproduce its Dash0Instrumentation output."""
    aspect = ObservabilityAspect(
        endpoint="https://ingress.eu-west-1.aws.dash0.com:4318",
        token_secret_arn="arn:aws:secretsmanager:eu-west-1:111111111111:secret:tibica/dash0/token-AbCdEf",
        dataset="tibica-dev",
        service_namespace="tibica-control-plane",
        stack_name="app-stack",
        layer_arn="arn:aws:lambda:eu-west-1:115813213817:layer:dash0-extension-python:26",
        latency_critical=["Worker"],
        skip_paths=["Crowded"],
    )
    report, stack, _ = _build({}, observability=aspect)
    worker, _ = _env(stack, "Worker")
    assert list(worker) == [
        "EXISTING",
        "AWS_LAMBDA_EXEC_WRAPPER",
        "DASH0_ENDPOINT",
        "DASH0_TOKEN_SECRET_ARN",
        "DASH0_DATASET",
        "OTEL_SERVICE_NAME",
        "OTEL_RESOURCE_ATTRIBUTES",
        "DASH0_SEND_ON_INVOCATION_END",
    ]
    assert worker["DASH0_SEND_ON_INVOCATION_END"] == "false"
    crowded, _ = _env(stack, "Crowded")
    assert "DASH0_ENDPOINT" not in crowded
    assert any("Crowded" in path for path in aspect.skipped)


def test_service_name_clash_fails_synth():
    app = cdk.App()
    stack = cdk.Stack(app, "s")
    _function(stack, "Same")
    _function(cdk.NestedStack(stack, "Other"), "Same")
    apply_platform_aspects(app, environ=OBS_ENV)
    with pytest.raises(Exception, match="Service name"):
        app.synth()
