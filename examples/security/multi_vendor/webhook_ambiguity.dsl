# Scenario 1 (Ambiguity): Duplicate webhook arrives; spec does not pin whether
# internal processing deduplicates or ships twice (human decision needed).
mode bmc
steps 4

int shipments 0..2
var webhook_seen

init shipments == 0 and not webhook_seen

action recv_paid_webhook: not webhook_seen => next.webhook_seen
action dedup_drop: webhook_seen => not next.webhook_seen
action ship_order: webhook_seen and shipments < 2 => not next.webhook_seen and next.shipments == shipments + 1

forbid shipments > 2
