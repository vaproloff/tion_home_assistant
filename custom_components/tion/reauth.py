"""Sign-in requests of a Tion entry and its record of failed starts."""

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .api.auth import RENEW_STALE_AFTER
from .const import DOMAIN, REAUTH_DATA_STALE, REAUTH_STEP_STALE

DATA_START_FAILURES: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}.start_failures")


@callback
def async_abort_reauth_flows(
    hass: HomeAssistant, entry: ConfigEntry, *, step_id: str | None = None
) -> None:
    """Abort the entry's open reauth flows, only those at step_id when given."""
    for flow in hass.config_entries.flow.async_progress_by_handler(
        DOMAIN,
        match_context={"entry_id": entry.entry_id, "source": SOURCE_REAUTH},
    ):
        if step_id is None or flow["step_id"] == step_id:
            hass.config_entries.flow.async_abort(flow["flow_id"])


@callback
def async_open_reauth(hass: HomeAssistant, entry: ConfigEntry, *, stale: bool) -> None:
    """Open the sign-in form for the reason; a refusal replaces an outage form."""
    if not stale:
        # A flow past the first form is the user's work in progress.
        async_abort_reauth_flows(hass, entry, step_id=REAUTH_STEP_STALE)
    entry.async_start_reauth(hass, data={REAUTH_DATA_STALE: True} if stale else None)


@callback
def async_note_failed_start(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Ask to sign in once starts have been failing for an hour."""
    failures = hass.data.setdefault(DATA_START_FAILURES, {})
    now = dt_util.utcnow().timestamp()
    since = failures.setdefault(entry.entry_id, now)
    # HA retries within 10 minutes, so the request stays open until a retry succeeds.
    if now - since >= RENEW_STALE_AFTER:
        async_open_reauth(hass, entry, stale=True)


@callback
def async_forget_failed_starts(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drop the entry's failed-start record; return whether there was one."""
    return hass.data.get(DATA_START_FAILURES, {}).pop(entry.entry_id, None) is not None
