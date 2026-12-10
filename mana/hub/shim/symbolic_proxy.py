"""Hub shim for sandbox_libs.symbolic_proxy: private(template) uses the pass named after template['name']."""
from _passes import PassUrl


def private(template, *, ttl_seconds=0, name="private"):
    return PassUrl(template.get("name") or name)
