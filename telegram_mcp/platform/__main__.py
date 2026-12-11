"""Run either platform service from the same container image."""

import argparse
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a Telegram platform service.")
    parser.add_argument("mode", choices=("login", "connection"))
    args = parser.parse_args()
    os.environ["TELEGRAM_PLATFORM_MODE"] = args.mode
    os.environ.setdefault("XDG_STATE_HOME", "/tmp")
    os.environ.setdefault("TELEGRAM_TRANSCRIPT_CACHE_DIR", "/tmp/telegram-mcp/transcripts")
    try:
        int(os.environ["TELEGRAM_API_ID"])
        if not os.environ["TELEGRAM_API_HASH"]:
            raise ValueError
        if args.mode == "login":
            from .login import create_app
        else:
            os.environ.setdefault("MEDIA_DIR", "/tmp/media")
            from .connection import create_app
        app = create_app()
    except (KeyError, ValueError):
        raise SystemExit("Invalid platform service configuration.") from None
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), access_log=False)


if __name__ == "__main__":
    main()
