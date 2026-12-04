# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Simple retry decorator for API calls.

For a YOLO dev script, we just need basic retry with exponential backoff.
If something fails after 3 retries, let it fail fast - no checkpoints, no circuit breakers.
"""

import time
from collections.abc import Callable
from functools import wraps


def retry_on_failure[**P, R](
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    exceptions: tuple = (Exception,),
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Retry a function with exponential backoff.

    Args:
        max_attempts: Maximum number of retry attempts
        base_delay: Initial delay between retries in seconds
        max_delay: Maximum delay between retries in seconds
        exceptions: Tuple of exception types to retry on

    Returns:
        Decorated function that retries on failure

    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            last_exception: BaseException | None = None

            for attempt in range(max_attempts):
                try:
                    return func(*args, **kwargs)
                except exceptions as e:
                    last_exception = e
                    if attempt < max_attempts - 1:
                        delay = min(base_delay * (2**attempt), max_delay)
                        time.sleep(delay)

            # All retries exhausted, raise the last exception
            if last_exception is None:
                msg = f"retry_on_failure needs max_attempts >= 1, got {max_attempts}"
                raise RuntimeError(msg)
            raise last_exception

        return wrapper

    return decorator
