class JmapvaultError(Exception):
    """A failure that ends the run with a message and no traceback."""


class ConfigError(JmapvaultError):
    pass


class CredentialError(JmapvaultError):
    pass
