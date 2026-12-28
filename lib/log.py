"""What this pipeline may write down: the numbers of claims and nodes, and never an address, a name
or anything a claim says. A node can be private, now or later (trust_claim_backend
src/lib/exposure.ts), and a log is read by more people than the graph is asked by.
"""

import sys
import traceback


def failure(error):
    """What kind of error it was, and where. Its message can have the address in it."""
    frames = traceback.extract_tb(error.__traceback__)
    where = f" at {frames[-1].filename.rsplit('/', 1)[-1]}:{frames[-1].lineno}" if frames else ""
    return f"{type(error).__name__}{where}"


def keep_messages_out():
    """An error nobody caught is written down the same way."""
    sys.excepthook = lambda _type, error, _trace: print(f"Stopped: {failure(error)}", file=sys.stderr)
