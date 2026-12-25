# How old an inventory gets before it is refreshed in the background.
OWNED_CACHE_SECONDS = 600  # 10 minutes

# Past this age (the refresh keeps failing) it is read again before buying.
OWNED_MAX_AGE_SECONDS = 1800  # 30 minutes

# Wait this long after a failed background refresh.
INVENTORY_RETRY_SECONDS = 60
