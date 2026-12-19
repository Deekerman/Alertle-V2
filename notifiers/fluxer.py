"""
Alertle-V2 — Fluxer notifier.

Fluxer webhooks accept Discord's execute-webhook payload, so this reuses the
Discord notifier against a Fluxer webhook URL.
"""
from notifiers.discord import send_bundled, send_digest, send_single, send_standings

__all__ = ["send_single", "send_bundled", "send_digest", "send_standings"]
