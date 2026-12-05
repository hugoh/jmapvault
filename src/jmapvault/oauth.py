import webbrowser
from collections.abc import Callable
from urllib.parse import urlsplit

from jmap import JMAPError
from jmap.auth import (
    AuthorizationServerMetadata,
    OAuth2Token,
    OAuthClient,
    loopback_receiver,
    parse_redirect,
    protected_resource_url,
)
from jmap.discovery import domain_of

from jmapvault.config import ProfileConfig
from jmapvault.credentials import KeyringTokenStore, StoredGrant
from jmapvault.errors import CredentialError

CLIENT_NAME = "jmapvault"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
LOOPBACK_REDIRECT = "http://127.0.0.1/callback"

Say = Callable[[str], None]


def login_oauth(profile: ProfileConfig, say: Say) -> None:
    try:
        metadata = _discover(profile)
        scope = " ".join(profile.oauth.scopes) or None
        with OAuthClient(metadata, client_id=profile.oauth.client_id or "") as client:
            if profile.oauth.client_id is None:
                _register(client, profile, scope)
            if profile.oauth.flow == "device":
                token = _device_flow(client, scope, say)
            else:
                token = _browser_flow(client, scope, say)
            KeyringTokenStore(profile.user).write(
                StoredGrant(client.client_id, _issuer_of(metadata), token)
            )
    except JMAPError as error:
        raise CredentialError(f"login failed: {error}") from error


def _issuer_of(metadata: AuthorizationServerMetadata) -> str:
    if not metadata.issuer:
        raise CredentialError("the authorization server metadata names no issuer")
    return metadata.issuer


def _discover(profile: ProfileConfig) -> AuthorizationServerMetadata:
    if profile.oauth.issuer:
        return OAuthClient.discover_from_issuer(profile.oauth.issuer)
    resource = profile.server or f"https://{domain_of(profile.user)}"
    if not urlsplit(resource).netloc:
        raise CredentialError(f"cannot discover OAuth metadata from server {resource!r}")
    return OAuthClient.discover(protected_resource_url(resource), resource=resource)


def _register(client: OAuthClient, profile: ProfileConfig, scope: str | None) -> None:
    if not client.metadata.registration_endpoint:
        raise CredentialError(
            "the server does not support dynamic client registration; "
            "set client_id in [profiles.<name>.oauth]"
        )
    if profile.oauth.flow == "device":
        client.register(CLIENT_NAME, scope=scope, grant_types=(DEVICE_GRANT, "refresh_token"))
    else:
        client.register(CLIENT_NAME, scope=scope, redirect_uris=(LOOPBACK_REDIRECT,))


def _device_flow(client: OAuthClient, scope: str | None, say: Say) -> OAuth2Token:
    if not client.metadata.supports_device_flow():
        raise CredentialError(
            'the server does not support the device flow; set flow = "browser" in the oauth section'
        )
    authorization = client.begin_device_flow(scope=scope)
    say(f"Open {authorization.verification_uri} and enter the code {authorization.user_code}")
    if authorization.verification_uri_complete:
        say(f"or open {authorization.verification_uri_complete} directly")
    say("Waiting for authorization...")
    return client.poll_device_flow(authorization)


def _browser_flow(client: OAuthClient, scope: str | None, say: Say) -> OAuth2Token:
    with loopback_receiver() as receiver:
        url, pkce, state = client.authorization_url(receiver.redirect_uri, scope=scope)
        receiver.expect_state(state)
        say(f"Open this URL to authorize:\n{url}")
        webbrowser.open(url)
        redirect = receiver.wait()
        code = parse_redirect(redirect, expected_state=state)
        return client.exchange_code(
            code, redirect_uri=receiver.redirect_uri, verifier=pkce.verifier
        )
