"""
Rate limiting utilities for the application.

This module provides rate limiting functionality to prevent abuse of the API endpoints.
"""

def get_limiter_key():
    """
    Get the key used for rate limiting.
    
    Returns:
        str: The key to use for rate limiting (defaults to client IP).
    """
    from flask import request
    
    # Use the client's IP address as the default key
    return request.remote_addr


def get_operator_limiter_key():
    from flask_login import current_user

    if current_user.is_authenticated:
        return f'user:{current_user.get_id()}'
    return get_limiter_key()


def console_rate_limit():
    from flask import current_app
    from flask_login import current_user

    if current_user.is_authenticated:
        return current_app.config['CAD_CONSOLE_RATELIMIT']
    return current_app.config['RATELIMIT_DEFAULT']
