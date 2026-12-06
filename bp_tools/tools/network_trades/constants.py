# Wait this long before trying a trade again after an accept fails
# (e.g. ITEMS_CHANGED or MAINTENANCE), so a stuck trade isn't retried every poll.
RETRY_SECONDS = 600.0

# Safety cap on pages of pending trades read per account per poll.
MAX_PAGES = 10
