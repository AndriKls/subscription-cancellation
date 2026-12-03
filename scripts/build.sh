#!/usr/bin/env bash
# Build build/function.zip, the Lambda function's deployment package:
# the contents of src/ and the runtime dependencies pinned in uv.lock.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
build="$root/build"
package="$build/package"

rm -rf "$build"
mkdir -p "$package"

# Runtime dependencies only, at the locked versions. The exported file
# carries their hashes, which the install then verifies.
uv export --quiet --frozen --no-dev --no-emit-project --project "$root" --output-file "$build/requirements.txt"
uv pip install --quiet --requirement "$build/requirements.txt" --target "$package"

# uv leaves its own lock file in the target directory; it is not part of the package.
rm -f "$package/.lock"

cp -R "$root/src/." "$package/"
find "$package" -type d -name __pycache__ -prune -exec rm -rf {} +

(cd "$package" && zip --quiet --recurse-paths "$build/function.zip" .)
echo "built $build/function.zip"
