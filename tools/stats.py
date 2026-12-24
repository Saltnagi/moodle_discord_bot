import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import research


def main() -> None:
    stats = research.compute_stats()
    print(research.format_stats_text(stats))


if __name__ == "__main__":
    main()
