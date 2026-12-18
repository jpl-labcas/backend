'''Service configuration.'''

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Module-level variable to store CLI-provided env file path
_cli_env_file: str | None = None


def set_env_file(path: str) -> None:
    '''Set the env file path from command line argument.
    
    This should be called before get_settings() is first invoked.
    '''
    global _cli_env_file
    _cli_env_file = path
    # Clear the cache so new settings are loaded with the new env file
    get_settings.cache_clear()


def _find_env_file() -> str | None:
    '''Find the .env file using the priority order:
    
    1. --env command line argument (stored in _cli_env_file)
    2. LABCAS_ENV_FILE environment variable
    3. $HOME/.env
    4. $CWD/.env
    5. Return None if none found (will use defaults from Settings)
    '''
    # Priority 1: CLI argument
    if _cli_env_file is not None:
        env_path = Path(_cli_env_file)
        if env_path.exists():
            return str(env_path.resolve())
        raise FileNotFoundError(f'Environment file specified via --env not found: {_cli_env_file}')
    
    # Priority 2: LABCAS_ENV_FILE environment variable
    env_file_from_env = os.getenv('LABCAS_ENV_FILE')
    if env_file_from_env:
        env_path = Path(env_file_from_env)
        if env_path.exists():
            return str(env_path.resolve())
        raise FileNotFoundError(f'Environment file specified via LABCAS_ENV_FILE not found: {env_file_from_env}')
    
    # Priority 3: $HOME/.env
    home_env = Path.home() / '.env'
    if home_env.exists():
        return str(home_env.resolve())
    
    # Priority 4: $CWD/.env
    cwd_env = Path.cwd() / '.env'
    if cwd_env.exists():
        return str(cwd_env.resolve())
    
    # Priority 5: Return None (will use defaults from Settings)
    return None


class Settings(BaseSettings):
    '''Application settings loaded from environment variables.'''

    model_config = SettingsConfigDict(
        env_file_encoding='utf-8',
        case_sensitive=False,
        extra='ignore',
        populate_by_name=True,
    )

    environment: str = Field('development', alias='LABCAS_ENV')
    host: str = Field('0.0.0.0', alias='LABCAS_HOST')
    port: int = Field(8000, alias='LABCAS_PORT')
    log_level: str = Field('INFO', alias='LABCAS_LOG_LEVEL')
    log_request_headers: bool = Field(False, alias='LABCAS_LOG_REQUEST_HEADERS')
    event_log_path: Path = Field(Path('labcas-events.log'), alias='LABCAS_EVENT_LOG_PATH')
    subpath_prefix: str = Field('', alias='LABCAS_SUBPATH_PREFIX')

    directory_provider: Literal['ldap', 'mock'] = Field('mock', alias='LABCAS_DIRECTORY_PROVIDER')
    ldap_uri: str | None = Field(None, alias='LABCAS_LDAP_URI')
    ldap_bind_dn: str | None = Field(None, alias='LABCAS_LDAP_BIND_DN')
    ldap_password: str | None = Field(None, alias='LABCAS_LDAP_PASSWORD')
    ldap_user_base: str | None = Field(None, alias='LABCAS_LDAP_USER_BASE')
    ldap_group_base: str | None = Field(None, alias='LABCAS_LDAP_GROUP_BASE')
    ldap_connect_timeout_seconds: float = Field(5.0, gt=0.0, alias='LABCAS_LDAP_CONNECT_TIMEOUT_SECONDS')
    # ldap3 packs this into SO_RCVTIMEO with struct.pack('LL', ...), so it must be an int.
    ldap_receive_timeout_seconds: int = Field(10, ge=1, alias='LABCAS_LDAP_RECEIVE_TIMEOUT_SECONDS')
    ldap_retry_attempts: int = Field(3, ge=1, alias='LABCAS_LDAP_RETRY_ATTEMPTS')
    ldap_retry_base_delay_seconds: float = Field(0.25, ge=0.0, alias='LABCAS_LDAP_RETRY_BASE_DELAY_SECONDS')
    ldap_cache_ttl_seconds: float = Field(60.0, ge=0.0, alias='LABCAS_LDAP_CACHE_TTL_SECONDS')
    ldap_cache_stale_seconds: float = Field(900.0, ge=0.0, alias='LABCAS_LDAP_CACHE_STALE_SECONDS')

    jwt_secret: str = Field('development-secret', alias='LABCAS_JWT_SECRET')
    jwt_issuer: str = Field('labcas', alias='LABCAS_JWT_ISSUER')
    jwt_audience: str = Field('labcas-clients', alias='LABCAS_JWT_AUDIENCE')
    session_ttl_seconds: int = Field(8 * 60 * 60, alias='LABCAS_SESSION_TTL_SECONDS')
    redis_url: str = Field('redis://localhost:6379/0', alias='LABCAS_REDIS_URL')

    search_engine: Literal['solr'] = Field('solr', alias='LABCAS_SEARCH_ENGINE')
    solr_url: HttpUrl | None = Field(None, alias='LABCAS_SOLR_URL')
    solr_max_rows: int = Field(5000, alias='LABCAS_SOLR_MAX_ROWS')
    solr_verify_ssl: bool = Field(True, alias='LABCAS_SOLR_VERIFY_SSL')
    download_base_url: HttpUrl = Field('http://localhost:8000/download', alias='LABCAS_DOWNLOAD_BASE_URL')
    super_owner_principal: str | None = Field(None, alias='LABCAS_SUPER_OWNER_PRINCIPAL')
    public_owner_principal: str | None = Field(None, alias='LABCAS_PUBLIC_OWNER_PRINCIPAL')

    aws_region: str | None = Field(None, alias='AWS_REGION')
    aws_access_key_id: str | None = Field(None, alias='AWS_ACCESS_KEY_ID')
    aws_secret_access_key: str | None = Field(None, alias='AWS_SECRET_ACCESS_KEY')
    s3_bucket: str = Field('unknown', alias='S3_BUCKET')
    aws_download_url_expiration_seconds: int = Field(20, alias='AWS_DOWNLOAD_URL_EXPIRATION_TIME_SECS')
    s3_public_collections: str = Field(
        '/workspaces/151006/home/edrn-bot@jpl.nasa.gov (1251184)/',
        alias='S3_PUBLIC_COLLECTIONS',
    )
    aspera_remote_host: str = Field('ats-aws-us-west-2.aspera.io', alias='ASPERA_REMOTE_HOST')
    aspera_remote_user: str = Field('xfer', alias='ASPERA_REMOTE_USER')
    aspera_transfer_direction: str = Field('receive', alias='ASPERA_TRANSFER_DIRECTION')
    aspera_ssh_port: int = Field(33001, alias='ASPERA_SSH_PORT')

    # Path prefix replacement for local file debugging (e.g., "/usr/local/labcas/backend:/Users/kelly")
    # Format: "old_prefix:new_prefix" (multiple replacements can be comma-separated)
    file_path_prefix_replacements: str | None = Field(None, alias='LABCAS_FILE_PATH_PREFIX_REPLACEMENTS')

    zipperlab_url: HttpUrl | None = Field(None, alias='LABCAS_ZIPPERLAB_URL')
    zipperlab_max_files: int = Field(100, alias='LABCAS_ZIPPERLAB_MAX_FILES')
    zipperlab_file_list_folder: str = Field('/labcas-data/tmp/zipperlab', alias='LABCAS_ZIPPERLAB_FILE_LIST_FOLDER')
    zipperlab_timeout_seconds: float = Field(60.0, alias='LABCAS_ZIPPERLAB_TIMEOUT_SECONDS')

    # Path to the auxiliary file-services INI config (also settable via --auxfiles-config).
    # When unset, /auxfiles/* endpoints return 404.
    auxfiles_config_path: Path | None = Field(None, alias='LABCAS_AUXFILES_CONFIG')

    accept_any_jwt: bool = Field(False, alias='ACCEPT_ANY_JWT')

    # Key-value pairs for /kvp service; from LABCAS_KEY_VALUE_PAIRS (colon-separated key=value pairs)
    # Stored as string so env/dotenv are not JSON-decoded; parsed via key_value_pairs computed field
    key_value_pairs_env: str = Field(default='asp=foobar', alias='LABCAS_KEY_VALUE_PAIRS')

    @computed_field
    @property
    def key_value_pairs(self) -> dict[str, str]:
        """Parse LABCAS_KEY_VALUE_PAIRS (colon-separated key=value) into a dict."""
        s = (self.key_value_pairs_env or '').strip()
        if not s:
            return {}
        result: dict[str, str] = {}
        for part in s.split(':'):
            part = part.strip()
            if not part:
                continue
            key, _, value = part.partition('=')
            if key.strip():
                result[key.strip()] = value.strip()
        return result


__all__ = ['Settings', 'get_settings', 'set_env_file']


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    '''Return a cached Settings instance.
    
    The .env file is located using the priority order:
    1. --env command line argument
    2. LABCAS_ENV_FILE environment variable
    3. $HOME/.env
    4. $CWD/.env
    5. Use defaults from Settings if none found
    '''
    env_file = _find_env_file()
    if env_file is not None:
        return Settings(_env_file=env_file)
    return Settings()


