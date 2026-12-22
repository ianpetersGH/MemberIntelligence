"""The local authenticated evaluation control plane (the Workbench browser adapter).

This package imports only contracts. Runtime composition injects the evaluation service and
reader, so the browser cannot construct a runner, delivery channel, CRM writer, or an LLM.
"""

from .app import WorkbenchSettings, create_app
from .commands import WorkbenchCommands
from .learning import WorkbenchLearningService

__all__ = ["WorkbenchCommands", "WorkbenchLearningService", "WorkbenchSettings", "create_app"]
