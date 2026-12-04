"""The timing values that depend on each other across the code and the Terraform module.

They must stay in this order:
- the function timeout (lambda.tf) under RETRY_AFTER_S, so that the request that
  wrote a marker has ended before another may call the vendor;
- RETRY_AFTER_S under the retry interval (sqs.tf), or every retry attempt would
  find its own last marker too young and skip the vendor;
- the retry interval under PENDING_TTL_S, so that the record keeps reading
  pending between attempts;
- the retry interval, which is also the queue's visibility timeout, at least six
  times the function timeout, as AWS asks.
A change to any one of them that breaks the order fails here.
"""

import re
from pathlib import Path

from cancellation.state import PENDING_TTL_S
from cancellation.store import RETRY_AFTER_S

MODULE = Path(__file__).parent.parent / "infra" / "modules" / "cancellation"


def terraform_number(file_name, name):
    """Return the number a Terraform file assigns to name, from a line of the form `name = 300`."""
    found = re.findall(rf"^\s*{name}\s*=\s*(\d+)\s*$", (MODULE / file_name).read_text(), re.MULTILINE)
    assert len(found) == 1, f"expected one {name} in {file_name}, found {found}"
    return int(found[0])


def test_the_timing_values_stay_in_order():
    function_timeout = terraform_number("lambda.tf", "timeout")
    retry_interval = terraform_number("sqs.tf", "retry_interval_s")

    assert function_timeout < RETRY_AFTER_S < retry_interval < PENDING_TTL_S
    assert retry_interval >= 6 * function_timeout
