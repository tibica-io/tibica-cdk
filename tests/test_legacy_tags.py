import pytest
from aws_cdk import App, Stack
from aws_cdk.assertions import Match, Template

from tibica_cdk import LegacyTagCleanup
from tibica_cdk.legacy_tags.runtime import handler

MATCH = {"tibica-customer": "c1", "tibica-application": "tibica-cloud-git"}
NEW = {"aws-apn-id-334057996933": "pc:empwo6dqjcdkil7gg6tfnwt4s"}
LINKED_ENV = {
    "AWS_MARKETPLACE_PRODUCT_CODE": "empwo6dqjcdkil7gg6tfnwt4s",
    "AWS_PARTNER_CENTRAL_ACCOUNT_ID": "334057996933",
}


def synth(**kwargs):
    app = App()
    stack = Stack(app, "tibica-cloud-git-c1", env={"account": "111111111111", "region": "eu-west-1"})
    LegacyTagCleanup(stack, "LegacyTagCleanup", match_tags=MATCH, **kwargs)
    return Template.from_stack(stack)


def test_custom_resource_properties_from_linked_build():
    template = synth(environ=LINKED_ENV, include_iam=True)
    template.has_resource_properties(
        "Custom::TibicaLegacyTagCleanup",
        {
            "LegacyKeys": ["aws-apn-id"],
            "MatchTags": MATCH,
            "ReplacementTags": NEW,
            "Regions": ["eu-west-1", "us-east-1"],
            "OwnStack": "tibica-cloud-git-c1",
            "IncludeIam": "true",
        },
    )
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {"PolicyDocument": {"Statement": Match.array_with([Match.object_like({"Action": Match.array_with(["iam:UntagUser"])})])}},
    )


def test_unlinked_build_only_removes():
    template = synth(environ={})
    template.has_resource_properties("Custom::TibicaLegacyTagCleanup", {"ReplacementTags": {}, "IncludeIam": "false"})


def test_match_tags_required():
    app = App()
    stack = Stack(app, "s")
    with pytest.raises(ValueError):
        LegacyTagCleanup(stack, "x", match_tags={})


class FakeCfn:
    """The app's stack, with one nested stack and one IAM role."""

    STACKS = {
        "tibica-cloud-git-c1": [
            {
                "ResourceType": "AWS::CloudFormation::Stack",
                "PhysicalResourceId": "arn:aws:cloudformation:eu-west-1:1:stack/tibica-cloud-git-c1-Nested-ABC/uuid",
            },
            {"ResourceType": "AWS::IAM::Role", "PhysicalResourceId": "stack-role"},
            {"ResourceType": "AWS::IAM::Group", "PhysicalResourceId": "u-legacy"},
        ],
        "tibica-cloud-git-c1-Nested-ABC": [],
    }

    def get_paginator(self, _name):
        stacks = self.STACKS

        class Paginator:
            def paginate(self, StackName):
                return [{"StackResourceSummaries": stacks[StackName]}]

        return Paginator()


def route(**clients):
    return lambda service, *a, **k: clients.get(service) or pytest.fail(f"unexpected client {service}")


class FakeTagging:
    def __init__(self, resources, fail=(), tag_fail=()):
        self.resources = resources  # arn -> tags dict
        self.fail = set(fail)
        self.tag_fail = set(tag_fail)
        self.untagged, self.tagged = [], []

    def get_paginator(self, _name):
        outer = self

        class Paginator:
            def paginate(self, TagFilters, **_):
                rows = []
                for arn, tags in outer.resources.items():
                    ok = all(
                        f["Key"] in tags and ("Values" not in f or tags[f["Key"]] in f["Values"]) for f in TagFilters
                    )
                    if ok:
                        rows.append({"ResourceARN": arn, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]})
                return [{"ResourceTagMappingList": rows}]

        return Paginator()

    def tag_resources(self, ResourceARNList, Tags):
        self.tagged += [arn for arn in ResourceARNList if arn not in self.tag_fail]
        return {"FailedResourcesMap": {arn: {"ErrorCode": "x"} for arn in ResourceARNList if arn in self.tag_fail}}

    def untag_resources(self, ResourceARNList, TagKeys):
        self.untagged += [arn for arn in ResourceARNList if arn not in self.fail]
        return {"FailedResourcesMap": {arn: {"ErrorCode": "x"} for arn in ResourceARNList if arn in self.fail}}


def props(**overrides):
    base = {
        "LegacyKeys": ["aws-apn-id"],
        "MatchTags": MATCH,
        "ReplacementTags": NEW,
        "Regions": ["eu-west-1", "eu-west-1"],
        "OwnStack": "tibica-cloud-git-c1",
        "IncludeIam": "false",
    }
    base.update(overrides)
    return base


def test_cleans_only_this_apps_runtime_resources(monkeypatch):
    legacy = {"aws-apn-id": "pc:x", **MATCH}
    fake = FakeTagging(
        {
            "arn:repo": legacy,
            "arn:other-customer": {**legacy, "tibica-customer": "c2"},
            "arn:in-own-stack": {**legacy, "aws:cloudformation:stack-name": "tibica-cloud-git-c1"},
            "arn:in-nested-stack": {**legacy, "aws:cloudformation:stack-name": "tibica-cloud-git-c1-Nested-ABC"},
            "arn:in-site-stack": {**legacy, "aws:cloudformation:stack-name": "tibica-site-example"},
            "arn:tag-fails": legacy,
            "arn:no-legacy": dict(MATCH),
            "arn:fails": legacy,
        },
        fail=["arn:fails"],
        tag_fail=["arn:tag-fails"],
    )
    monkeypatch.setattr(handler.boto3, "client", route(resourcegroupstaggingapi=fake, cloudformation=FakeCfn()))

    reports = handler.clean(props())

    assert len(reports) == 1  # duplicate regions searched once
    assert sorted(reports[0]["cleaned"]) == ["arn:in-site-stack", "arn:repo"]
    assert set(reports[0]["failed"]) == {"arn:fails", "arn:tag-fails"}
    assert set(fake.tagged) == {"arn:repo", "arn:in-site-stack", "arn:fails"}
    # A resource that did not get the new tag keeps the old one.
    assert "arn:tag-fails" not in fake.untagged


def test_no_replacement_when_unlinked(monkeypatch):
    fake = FakeTagging({"arn:repo": {"aws-apn-id": "pc:x", **MATCH}})
    monkeypatch.setattr(handler.boto3, "client", route(resourcegroupstaggingapi=fake, cloudformation=FakeCfn()))
    handler.clean(props(ReplacementTags={}))
    assert fake.tagged == [] and fake.untagged == ["arn:repo"]


def test_errors_never_fail_the_deploy(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no access")

    monkeypatch.setattr(handler.boto3, "client", boom)
    result = handler.on_event({"RequestType": "Update", "ResourceProperties": props(IncludeIam="true")}, None)
    assert result["Data"]["Cleaned"] == "0"


def test_out_of_time_stops_without_failing(monkeypatch):
    fake = FakeTagging({"arn:repo": {"aws-apn-id": "pc:x", **MATCH}})
    monkeypatch.setattr(handler.boto3, "client", route(resourcegroupstaggingapi=fake, cloudformation=FakeCfn()))
    reports = handler.clean(props(), handler.Budget(0))
    assert reports[0]["incomplete"] is True and fake.untagged == []


def test_delete_does_nothing(monkeypatch):
    monkeypatch.setattr(handler.boto3, "client", lambda *a, **k: pytest.fail("no AWS call on delete"))
    assert handler.on_event({"RequestType": "Delete", "PhysicalResourceId": "p"}, None) == {"PhysicalResourceId": "p"}


class FakeIam:
    def __init__(self):
        self.calls = []
        self.tags = {
            "u-legacy": [{"Key": "aws-apn-id", "Value": "pc:x"}] + [{"Key": k, "Value": v} for k, v in MATCH.items()],
            "u-foreign": [{"Key": "aws-apn-id", "Value": "pc:x"}],
        }
        self.role_tags = {
            "stack-role": self.tags["u-legacy"],
            "runtime-role": self.tags["u-legacy"],
        }

    def get_paginator(self, name):
        data = {
            "list_users": [{"Users": [{"UserName": "u-legacy"}, {"UserName": "u-foreign"}]}],
            "list_roles": [{"Roles": [{"RoleName": "stack-role"}, {"RoleName": "runtime-role"}]}],
            "list_policies": [{"Policies": []}],
        }[name]

        class Paginator:
            def paginate(self, **_):
                return data

        return Paginator()

    def list_user_tags(self, UserName):
        return {"Tags": self.tags[UserName]}

    def list_role_tags(self, RoleName):
        return {"Tags": self.role_tags[RoleName]}

    def tag_role(self, **kwargs):
        self.calls.append(("tag", kwargs["RoleName"]))

    def untag_role(self, **kwargs):
        self.calls.append(("untag", kwargs["RoleName"], tuple(kwargs["TagKeys"])))

    def tag_user(self, **kwargs):
        self.calls.append(("tag", kwargs["UserName"]))

    def untag_user(self, **kwargs):
        self.calls.append(("untag", kwargs["UserName"], tuple(kwargs["TagKeys"])))


def test_iam_users_cleaned_only_when_matching():
    fake = FakeIam()
    original = handler.boto3.client
    handler.boto3.client = lambda *a, **k: fake
    try:
        report = handler.clean_iam(["aws-apn-id"], MATCH, NEW, owned_ids={"Roles:stack-role", "Groups:u-legacy"})
    finally:
        handler.boto3.client = original
    assert report["cleaned"] == ["Users:u-legacy", "Roles:runtime-role"]
    assert ("tag", "stack-role") not in fake.calls  # owned by the app's stack


def test_own_stack_listing():
    original = handler.boto3.client
    handler.boto3.client = route(cloudformation=FakeCfn())
    try:
        stacks, iam_ids = handler.own_stack_resources("eu-west-1", "tibica-cloud-git-c1")
    finally:
        handler.boto3.client = original
    assert stacks == {"tibica-cloud-git-c1", "tibica-cloud-git-c1-Nested-ABC"}
    assert iam_ids == {"Roles:stack-role"}  # a group of the same name as a user is not a user
