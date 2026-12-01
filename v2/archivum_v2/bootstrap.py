import json
import os
from pathlib import Path

from .memory import Memory


def main():
    database = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    print(json.dumps(Memory(database).issue_client("owner", "owner", bootstrap=True)))


if __name__ == "__main__":
    main()
