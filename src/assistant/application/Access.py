"""Access policy: only explicit server configuration grants shared access."""
from assistant.contracts.Contracts import Capabilities

class Failure(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def capabilities(config):
    if config.access_mode == 'shared' and config.scope_confirmed and config.scope_key and config.gpcs_url:
        return Capabilities(scopeKey=config.scope_key, scopeLabel=config.scope_label,
                            accessMode='shared', recordTypes=['part','experiment','measurement'],
                            available=True, reasonCode=None)
    return Capabilities(accessMode=config.access_mode)


def authorize(config, scope):
    if not capabilities(config).available:
        raise Failure(503, 'scope_unresolved', '服务端尚未确认可读范围。')
    if scope != config.scope_key:
        raise Failure(409, 'scope_changed', '可读范围已改变，请刷新后重新提问。')
