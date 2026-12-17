"""Interactive password migration helper; never echoes password."""
import getpass,hashlib,secrets
password=getpass.getpass("Strong new password: ")
if len(password)<14:raise SystemExit("Use at least 14 characters")
salt=secrets.token_bytes(16);rounds=600000
print(f"pbkdf2_sha256${rounds}${salt.hex()}${hashlib.pbkdf2_hmac('sha256',password.encode(),salt,rounds).hex()}")
