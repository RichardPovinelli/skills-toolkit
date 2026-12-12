"""Shared model-name constants for the test suite.

Derived from the production defaults in :mod:`skillkit.evals.runner.types`,
so a re-key of a production model propagates to tests that must track it,
while assertions that pin a literal stay as literals on purpose.
"""

from skillkit.evals.runner.types import FALLBACK_MODEL, LOCAL_MODEL

LOCAL_MODEL_REF = LOCAL_MODEL
FALLBACK_MODEL_REF = FALLBACK_MODEL

# Provider/name split of the two canonical references (ModelRef-style usage).
LOCAL_PROVIDER, LOCAL_NAME = LOCAL_MODEL_REF.split("/", 1)
FALLBACK_PROVIDER, FALLBACK_NAME = FALLBACK_MODEL_REF.split("/", 1)

# The free hosted variant exercises provider-family coverage in workspace
# and host-label tests. It is also the production fallback, but the literal
# stays pinned here so a re-key of FALLBACK_MODEL does not silently retarget
# provider-branch tests.
FREE_HOSTED_MODEL_REF = "opencode/deepseek-v4.1-flash-free"

# A hosted reference under the OpenCode Go provider, used to pin the
# OPENCODE_API_KEY forwarding behavior independent of the fallback choice.
OPENCODE_GO_MODEL_REF = "opencode-go/deepseek-v4.1-flash-1017"
