"""
tenant_features.py — reading a store's settings before changing one of them.

tenants.features is one JSON value holding many separate settings (site_key,
handoff, replies, channel_admin, store_docs, ...), written by different
requests and background jobs. Saving means writing the whole value, so code
that changes one setting must start from what is in the database NOW, not from
the copy its session read earlier. Otherwise it puts the old copy back and
wipes whatever was saved in between: the build job that runs after activation
did this to the plugin's channel-sign-in report (Dec 2026).

    features = tenant_features.current(tenant)
    features["handoff"] = clean
    tenant.features = features      # then commit, without slow work in between

current() locks the store's row until the caller commits or rolls back, so two
writers take turns.
"""
import sqlalchemy as sa


def current(tenant) -> dict:
    """A copy of the store's settings as they are in the database now, with the
    row locked. A row that isn't in the database yet (a store being created)
    gives the settings set on it so far."""
    state = sa.inspect(tenant, raiseerr=False)
    if state is not None and getattr(state, "persistent", False):
        session = state.session
        # Changes made earlier in this transaction are written first, so the
        # refresh reads them back instead of dropping them.
        session.flush()
        # key_share: FOR NO KEY UPDATE. Inserting rows that refer to the store
        # (channel_connections) doesn't have to wait.
        session.refresh(tenant, attribute_names=["features"], with_for_update={"key_share": True})
    return dict(getattr(tenant, "features", None) or {})
