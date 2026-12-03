"""Credentials are read only from the process environment and never persisted."""
import os
from pathlib import Path


def _load_dotenv(path=None):
    if path is None:
        path = Path(__file__).resolve().parent / '.env'
    else:
        path = Path(path)
    if not path.is_file():
        return
    import time
    content = ''
    for _ in range(5):
        try:
            content = path.read_text(encoding='utf-8')
            break
        except OSError:
            time.sleep(0.2)
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def authenticated_client():
    _load_dotenv()
    from polymarket import SecureClient
    key = os.environ.get('POLYMARKET_PRIVATE_KEY')
    if not key:
        raise ValueError('POLYMARKET_PRIVATE_KEY is required')
    wallet = (
        os.environ.get('POLYMARKET_WALLET')
        or os.environ.get('POLYMARKET_WALLET_ADDRESS')
        or os.environ.get('POLYMARKET_FUNDER_ADDRESS')
        or None
    )
    api_key = os.environ.get('POLYMARKET_API_KEY')
    api_secret = os.environ.get('POLYMARKET_API_SECRET')
    api_passphrase = os.environ.get('POLYMARKET_API_PASSPHRASE')
    creds = None
    if api_key and api_secret and api_passphrase:
        from polymarket.models.clob.api_key import ApiKeyCreds
        creds = ApiKeyCreds(key=api_key, secret=api_secret, passphrase=api_passphrase)
    return SecureClient.create(private_key=key, wallet=wallet, credentials=creds)
