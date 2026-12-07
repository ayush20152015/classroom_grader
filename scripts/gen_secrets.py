"""Print fresh random values for SESSION_SECRET and TOKEN_ENCRYPTION_KEY.

    python scripts/gen_secrets.py

Paste them into your Space's settings (Settings → Variables and secrets → New secret).
Generate them once and keep them: changing TOKEN_ENCRYPTION_KEY later makes the
stored Google tokens unreadable, so everyone has to sign in again.
"""

import secrets

from cryptography.fernet import Fernet

print("SESSION_SECRET       =", secrets.token_hex(32))
print("TOKEN_ENCRYPTION_KEY =", Fernet.generate_key().decode())
