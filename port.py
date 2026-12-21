from portkit.cli import main
from portkit.scheduler import UnfinishedIntegration

if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, UnfinishedIntegration) as exc:
        raise SystemExit(f"codex-port: {exc}") from exc
