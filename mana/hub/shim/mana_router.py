"""Hub shim for sandbox_libs.mana_router: provider(name) uses the pass 'router:<name>'."""
from _passes import PassUrl


def provider(name):
    return PassUrl("router:" + name)
