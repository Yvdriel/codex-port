from portkit.cli import main

if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as exc:
        raise SystemExit(f"codex-port: {exc}") from exc
