"""What a request is cleaned of before it leaves: secrets and email
addresses replaced by placeholders (``redaction``) and lone UTF-16
surrogates that providers reject (``sanitize_unicode``).
"""
