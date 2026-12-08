"""Entrypoint so `python run.py` works without remembering uvicorn flags."""

import argparse
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="webhook-inspector")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8787")))
    parser.add_argument("--no-reload", action="store_true", help="disable uvicorn reload")
    parser.add_argument(
        "--seed",
        action="store_true",
        help="insert demo traffic on startup if the database has no events",
    )
    parser.add_argument("--seed-count", type=int, default=20)
    args = parser.parse_args()

    if args.seed:
        os.environ["WI_SEED_ON_START"] = "1"
        os.environ["WI_SEED_COUNT"] = str(args.seed_count)

    uvicorn.run(
        "app:app",
        host=args.host,
        port=args.port,
        reload=not args.no_reload,
    )


if __name__ == "__main__":
    main()
