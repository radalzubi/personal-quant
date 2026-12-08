"""Print a macOS user-agent service configuration; installation is a separate operator action."""

import plistlib, sys
from .store import ROOT


from .operator_config import settings


def configuration(operator=None):
    operator = operator or settings()
    return {
        "Label": "local.personalquant.collect",
        "ProgramArguments": [sys.executable, "-m", "quant.jobs", "tick", "--db", str(operator.database)],
        "WorkingDirectory": str(ROOT),
        "StartInterval": 300,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "ThrottleInterval": 60,
        "EnvironmentVariables": {
            "PQ_HOME": str(operator.home),
            "PQ_SEC_CONTACT": operator.contact,
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    }


if __name__ == "__main__":
    sys.stdout.buffer.write(plistlib.dumps(configuration()))
