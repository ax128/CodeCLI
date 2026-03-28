import asyncio
import signal
import sys
from datetime import datetime

from .chat import Chat


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    channel = args[0] if args else None
    boot_ts = datetime.now().strftime("%m%d-%H%M")
    chat = Chat(boot_ts=boot_ts)

    def on_signal(*_):
        print("\nShutting down. Active sessions will be stopped.")
        sys.exit(0)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    try:
        asyncio.run(chat.run(channel))
    except KeyboardInterrupt:
        pass
    finally:
        chat.mgr.stop_all()


if __name__ == "__main__":
    main()
