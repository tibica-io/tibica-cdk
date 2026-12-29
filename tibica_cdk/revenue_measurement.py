"""AWS Partner Revenue Measurement (PRM) tag, read from the build environment.

AWS attributes a resource's spend to a partner product when the resource carries
the tag `aws-apn-id-<Partner Central account ID>` with the value
`pc:<Marketplace product code>`. The legacy key `aws-apn-id` is not used.

The Tibica Control Plane stores which AWS Marketplace product each app is linked
to, and passes it to every install and update build as two environment variables.
An app never holds these values itself, so a link changed in the Control Plane
reaches the app on its next deploy without a code change.

No variables means no tag. A malformed value is reported and skipped rather than
raised: a tagging problem must not fail a customer's deploy.
"""

import re
from typing import Dict, List, Mapping, Tuple

PRODUCT_CODE_ENV = "AWS_MARKETPLACE_PRODUCT_CODE"
PARTNER_CENTRAL_ACCOUNT_ENV = "AWS_PARTNER_CENTRAL_ACCOUNT_ID"

TAG_KEY_PREFIX = "aws-apn-id-"
TAG_VALUE_PREFIX = "pc:"

# Product codes are lowercase alphanumeric. Their length varies: most are 25
# characters, but at least one live Tibica listing has 24. The Control Plane
# confirms a code exists through the Catalog API; this only rejects garbage.
_PRODUCT_CODE = re.compile(r"^[a-z0-9]{1,64}$")
_ACCOUNT_ID = re.compile(r"^\d{12}$")


def prm_tags(environ: Mapping[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """Return the PRM tag as `{key: value}`, plus warnings for values that were skipped.

    Returns `({}, [])` when the product code is not set: the app is not linked to a
    Marketplace product, which is a normal state.
    """
    product_code = (environ.get(PRODUCT_CODE_ENV) or "").strip()
    account_id = (environ.get(PARTNER_CENTRAL_ACCOUNT_ENV) or "").strip()

    if not product_code:
        return {}, []

    warnings = []
    if not _PRODUCT_CODE.match(product_code):
        warnings.append(f"{PRODUCT_CODE_ENV} is not a valid product code; no Revenue Measurement tag added")
    if not account_id:
        warnings.append(
            f"{PRODUCT_CODE_ENV} is set but {PARTNER_CENTRAL_ACCOUNT_ENV} is not; no Revenue Measurement tag added"
        )
    elif not _ACCOUNT_ID.match(account_id):
        warnings.append(f"{PARTNER_CENTRAL_ACCOUNT_ENV} is not a 12-digit account ID; no Revenue Measurement tag added")

    if warnings:
        return {}, warnings
    return {f"{TAG_KEY_PREFIX}{account_id}": f"{TAG_VALUE_PREFIX}{product_code}"}, []
