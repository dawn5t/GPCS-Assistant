"""Compose the HTTP application and its explicit dependencies."""
from time import perf_counter

from fastapi import FastAPI

from assistant.Settings import Settings
from assistant.application.agent.Assistant import Assistant
from assistant.application.Conversation import Conversations
from assistant.infrastructure.History import History
from assistant.service.Routes import register_routes


def create_app(settings=None, *, gpcs_transport=None, model_transport=None, clock=perf_counter):
    config = settings if settings is not None else Settings()
    app = FastAPI(title='GPCS Assistant')
    history = History(config)
    conversations = Conversations(config, clock, history)
    assistant = Assistant(config, gpcs_transport, model_transport)
    register_routes(app, config, assistant, conversations, history, gpcs_transport=gpcs_transport)
    return app
