"""Access policy: only explicit server configuration grants shared access."""
from assistant.contracts.Contracts import Capabilities
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import Language, text


def capabilities(config, locale: Language = 'zh'):
    if config.access_mode == 'shared' and config.scope_confirmed and config.scope_key and config.gpcs_url:
        return Capabilities(scopeKey=config.scope_key, scopeLabel=config.scope_label,
                            accessMode='shared', recordTypes=['part','experiment','measurement','method','context','calibration'],
                            available=True, reasonCode=None)
    return Capabilities(accessMode=config.access_mode, scopeLabel=text(locale, 'scope_unconfirmed'))


def authorize(config, scope):
    if not capabilities(config).available:
        raise Failure(503, 'scope_unresolved', 'Readable scope is not confirmed by server configuration.')
    if scope != config.scope_key:
        raise Failure(409, 'scope_changed', 'Requested scope does not match configured scope.')
