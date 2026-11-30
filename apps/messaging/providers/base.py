from dataclasses import dataclass, field


@dataclass
class ProviderSendResult:
    ok: bool
    provider_name: str
    status: str = 'SENT'  # SENT | DELIVERED | FAILED | SKIPPED
    provider_message_id: str = ''
    error_code: str = ''
    error_message: str = ''
    retryable: bool = False
    raw_response: dict = field(default_factory=dict)


class BaseChannelProvider:
    name = 'base'

    def __init__(self, config):
        self.config = config

    def send(self, message_log) -> ProviderSendResult:
        raise NotImplementedError
