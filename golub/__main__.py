"""Точка входа relay: python -m golub {init,run}."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from deltachat_rpc_client import Rpc

from .batcher import Batcher
from .bridge import Bridge
from .config import Config, ConfigError, load_config
from .db import BridgeDB
from .delta_side import DeltaSide
from .janitor import Janitor
from .telegram_side import TelegramSide

logger = logging.getLogger("golub")


def _setup_logging(verbose: bool) -> None:
    # Содержимое сообщений в логи не пишем (DESIGN.md 13) — только метаданные.
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _make_delta(rpc: Rpc, cfg: Config) -> DeltaSide:
    delta = DeltaSide(rpc, cfg.user_addr, bot_addr=cfg.bot_email.addr)
    if not delta.is_configured():
        delta.configure(
            cfg.bot_email.addr,
            cfg.bot_email.password,
            imap_server=cfg.bot_email.imap_server,
            imap_port=cfg.bot_email.imap_port,
            smtp_server=cfg.bot_email.smtp_server,
            smtp_port=cfg.bot_email.smtp_port,
        )
    return delta


def _make_telegram(cfg: Config) -> TelegramSide:
    tg = TelegramSide(
        api_id=cfg.telegram.api_id,
        api_hash=cfg.telegram.api_hash,
        phone=cfg.telegram.phone,
        database_encryption_key=cfg.telegram.database_encryption_key,
        files_directory=cfg.tdlib_dir,
        library_path=cfg.telegram.library_path,
    )
    tg.login()
    return tg


def cmd_init(cfg: Config) -> int:
    """Первичная настройка: почтовый аккаунт бота и интерактивный логин TDLib."""
    cfg.ensure_dirs()
    with Rpc(accounts_dir=str(cfg.dc_accounts_dir)) as rpc:
        _make_delta(rpc, cfg)
        logger.info("почтовый аккаунт бота готов")
    tg = _make_telegram(cfg)
    tg.load_chats()
    tg.stop()
    logger.info("сессия TDLib сохранена; теперь можно запускать `golub run` (например, из systemd)")
    return 0


def cmd_qr(cfg: Config) -> int:
    """Показать SecureJoin-приглашение: QR в терминале + ссылка + PNG-файл.

    Запускать при остановленном relay (оба процесса не могут одновременно
    держать каталог аккаунтов Delta Chat).
    """
    cfg.ensure_dirs()
    with Rpc(accounts_dir=str(cfg.dc_accounts_dir)) as rpc:
        delta = _make_delta(rpc, cfg)
        invite = delta.get_invite_qr()

    import qrcode  # ленивый импорт: нужен только этой команде

    qr = qrcode.QRCode(border=1)
    qr.add_data(invite)
    qr.print_ascii(invert=True)
    print(f"\nСсылка-приглашение (можно просто открыть на телефоне):\n{invite}\n")
    try:
        png_path = cfg.data_dir / "invite-qr.png"
        qrcode.make(invite).save(str(png_path))
        print(f"PNG сохранён: {png_path}")
    except Exception:
        print("PNG не сохранён (нет pillow) — используйте QR выше или ссылку.")
    print("\nОтсканируйте QR в Delta Chat на телефоне: Настройки -> Сканировать QR-код.")
    return 0


def cmd_run(cfg: Config) -> int:
    """Основной цикл relay."""
    cfg.ensure_dirs()
    # Дублируем логи в файл: вывод терминала теряется, а для разбора
    # инцидентов («почему фото пришло заглушкой») нужна история.
    from logging.handlers import RotatingFileHandler
    file_handler = RotatingFileHandler(cfg.data_dir / "relay.log",
                                       maxBytes=5_000_000, backupCount=2)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(file_handler)
    db = BridgeDB(cfg.db_path)
    with Rpc(accounts_dir=str(cfg.dc_accounts_dir)) as rpc:
        delta = _make_delta(rpc, cfg)
        tg = _make_telegram(cfg)
        janitor = None
        if cfg.user_cleanup:
            janitor = Janitor(
                imap_server=cfg.user_cleanup.imap_server,
                addr=cfg.user_addr,
                password=cfg.user_cleanup.password,
                bot_addr=cfg.bot_email.addr,
                keep_days=cfg.user_cleanup.keep_days,
            )
            janitor.start()
            logger.info("уборщик ящика пользователя включён (keep_days=%d)",
                        cfg.user_cleanup.keep_days)
        batcher = Batcher(
            db, delta,
            base_interval=float(cfg.min_send_interval),
            daily_budget=cfg.daily_email_budget,
        )
        try:
            tg.load_chats()
            bridge = Bridge(db, tg, delta, batcher=batcher, max_media_mb=cfg.max_media_mb,
                            forward_groups=cfg.forward_groups)
            # После сброса дневного бюджета дослать то, что копилось на паузе.
            batcher.on_groups_resumed = bridge.catch_up
            batcher.start()
            db.prune_msg_map()
            tg.add_message_handler(bridge.on_tg_message)
            # msg_map: заменять временный id отправленного сообщения настоящим.
            tg.add_send_succeeded_handler(db.update_tg_msg_id)
            bridge.catch_up()
            logger.info("relay запущен: слушаю Telegram и почту "
                        "(бюджет %d писем/сутки, окно от %d с, группы %s)",
                        cfg.daily_email_budget, cfg.min_send_interval,
                        "включены" if cfg.forward_groups else "выключены")
            delta.run_forever(bridge.on_dc_message)  # блокируется навсегда
        except KeyboardInterrupt:
            logger.info("остановка по Ctrl+C")
        finally:
            batcher.stop()
            if janitor:
                janitor.stop()
            tg.stop()
            db.close()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="golub",
        description="Golub — мост Telegram <-> Delta Chat поверх электронной почты",
    )
    parser.add_argument("-c", "--config", default="config.toml", help="путь к config.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробные логи")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="первичная настройка (почта бота + логин Telegram)")
    sub.add_parser("qr", help="показать QR-приглашение для связки с телефоном")
    sub.add_parser("run", help="запустить relay")

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    # deltachat-rpc-server ставится pip-ом рядом с интерпретатором; при запуске
    # из systemd каталог venv/bin может отсутствовать в PATH.
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        logger.error("ошибка конфигурации: %s", e)
        return 2

    if args.command == "init":
        return cmd_init(cfg)
    if args.command == "qr":
        return cmd_qr(cfg)
    return cmd_run(cfg)


if __name__ == "__main__":
    sys.exit(main())
