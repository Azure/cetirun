# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep Hermes from probing the managed Gateway for metadata without a key."""

import argparse
import hashlib
from pathlib import Path


SOURCE_SHA256 = "9cb0ba165c5ec93094e6421d3a23572a03422a7974e92fd34b66f4d4742ef40b"
AFTER_CACHE = "            return _remember_endpoint_models(memo_key, memo)\n"
SKIP_ANONYMOUS_PROBE = '''    # Auxiliary accounting knows the client's URL but has no key for the Gateway's catalog.
    import os
    if not api_key and os.environ.get("CETIRUN_AI_GATEWAY") == "true":
        from hermes_cli.config import load_config_readonly
        from hermes_cli.route_identity import normalize_route_base_url

        gateway = load_config_readonly().get("providers", {}).get("cetirun-gateway", {})
        if normalize_route_base_url(normalized) == normalize_route_base_url(gateway.get("api")):
            return {}
'''


def apply(root):
    path = root / "agent/model_metadata.py"
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise RuntimeError("Hermes model metadata source has changed")
    text = source.decode("utf-8")
    if text.count(AFTER_CACHE) != 1:
        raise RuntimeError("Hermes endpoint metadata cache lookup has changed")
    path.write_text(text.replace(AFTER_CACHE, AFTER_CACHE + SKIP_ANONYMOUS_PROBE), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    apply(parser.parse_args().root)
