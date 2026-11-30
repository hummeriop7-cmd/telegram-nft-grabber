#!/usr/bin/env python3
"""
NFT Grabber — скачивает модели Telegram NFT-подарка (без узоров) и раскладывает их по папкам:
обычные модели отдельно, «крафтовые» (crafted) отдельно. Для каждой модели сохраняются
оригинальный .tgs и анимированный .gif.

Использование:
    python nft_grabber.py https://t.me/nft/HoarseHorse-7596
    python nft_grabber.py https://t.me/nft/HoarseHorse-7596 --size 256 --workers 4
    python nft_grabber.py https://t.me/nft/HoarseHorse-7596 --no-gif    (только .tgs)
    python nft_grabber.py            (спросит ссылку в консоли)

Результат:
    HoarseHorse/
        models/    обычные модели
            gif/   *.gif
            tgs/   *.tgs
        crafted/   крафтовые модели
            gif/   *.gif
            tgs/   *.tgs
"""

import argparse
import asyncio
import json
import os
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

ENV_FILE = Path(__file__).resolve().parent / ".env"
SESSION_NAME = str(Path(__file__).resolve().parent / "nft_session")


# ---------- конфиг из файла .env ----------
def load_env() -> dict:
    """Читает .env (строки вида KEY=value) без сторонних библиотек."""
    data = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip().strip('"').strip("'")
    # переменные окружения тоже подходят
    for key in ("API_ID", "API_HASH", "PHONE", "PASSWORD", "SESSION_STRING"):
        if os.environ.get(key):
            data.setdefault(key, os.environ[key])
    return data


def load_config() -> dict:
    env = load_env()
    api_id, api_hash = env.get("API_ID", ""), env.get("API_HASH", "")
    if not api_id.isdigit() or not api_hash:
        raise SystemExit(
            f"Заполни API_ID и API_HASH в файле:\n  {ENV_FILE}\n"
            "Взять их можно на https://my.telegram.org -> API development tools"
        )
    return {
        "api_id": int(api_id),
        "api_hash": api_hash,
        "phone": env.get("PHONE") or None,
        "password": env.get("PASSWORD") or None,
        "session_string": env.get("SESSION_STRING") or None,
    }


# ---------- утилиты ----------
def parse_slug(link: str) -> str:
    m = re.search(r"t\.me/nft/([A-Za-z0-9_\-]+)", link.strip())
    if not m:
        raise ValueError("Ссылка должна быть вида https://t.me/nft/HoarseHorse-7596")
    return m.group(1)


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "unnamed"


def _to_gif_frame(img):
    """RGBA-кадр -> палитровый кадр с чистой прозрачностью (индекс 255)."""
    from PIL import Image

    img = img.convert("RGBA")
    alpha = img.getchannel("A")
    pal = img.convert("RGB").quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    palette = (pal.getpalette() or [])[:765]
    palette += [0] * (768 - len(palette))
    pal.putpalette(palette)
    pal.paste(255, alpha.point(lambda a: 255 if a < 128 else 0))
    return pal


def make_gif(anim, gif_path: Path, size: int) -> None:
    """Рендерит все кадры Lottie-анимации и собирает анимированный GIF."""
    total = anim.lottie_animation_get_totalframe()
    fps = anim.lottie_animation_get_framerate() or 30
    step = 2 if fps > 40 else 1  # слишком частые кадры прореживаем (GIF не любит >50 fps)
    frames = [
        _to_gif_frame(anim.render_pillow_frame(frame_num=n, width=size, height=size))
        for n in range(0, total, step)
    ]
    duration = max(20, int(1000 / fps * step))
    frames[0].save(
        gif_path, save_all=True, append_images=frames[1:], loop=0,
        duration=duration, disposal=2, transparency=255, optimize=False,
    )


def convert_one(tgs_path: str, gif_path: str, size: int) -> str:
    """Конвертация .tgs -> .gif. Работает в отдельном процессе."""
    from rlottie_python import LottieAnimation

    tgs_path, gif = Path(tgs_path), Path(gif_path)
    if gif.exists():
        return f"{gif.stem}: уже есть"

    anim = LottieAnimation.from_tgs(str(tgs_path))
    try:
        make_gif(anim, gif, size)
        return f"{gif.stem}: ok"
    except Exception as e:
        # запасной вариант — встроенный экспорт rlottie
        try:
            if gif.exists():
                gif.unlink()
            anim.save_animation(str(gif), width=size, height=size)
            return f"{gif.stem}: ok (запасной экспорт)"
        except Exception as e2:
            return f"{gif.stem}: gif: {e}; запасной вариант: {e2}"


async def get_all_attributes(client: TelegramClient, slug: str):
    """Возвращает (название коллекции, обычные модели, крафтовые модели).

    Источники объединяются и дедуплицируются:
    1) превью апгрейда подарка;
    2) список атрибутов с маркета (resale) — тут есть и крафтовые модели;
    3) атрибуты самого подарка из ссылки.
    Крафтовые модели определяются по флагу crafted (нужен telethon со слоем API 222+).
    """
    res = await client(functions.payments.GetUniqueStarGiftRequest(slug=slug))
    gift = res.gift
    title = gift.title
    print(f"Коллекция: {title}")

    found = []  # все найденные атрибуты из всех источников
    gift_id = getattr(gift, "gift_id", None)

    if gift_id:
        try:
            r = await client(functions.payments.GetStarGiftUpgradePreviewRequest(gift_id=gift_id))
            part = list(getattr(r, "sample_attributes", None) or [])
            print(f"  превью апгрейда: {len(part)} атрибутов")
            found += part
        except Exception as e:
            print(f"! Превью апгрейда недоступно: {e}")

        try:
            r = await client(
                functions.payments.GetResaleStarGiftsRequest(
                    gift_id=gift_id, offset="", limit=1, attributes_hash=0
                )
            )
            part = list(r.attributes or [])
            print(f"  маркет: {len(part)} атрибутов")
            found += part
        except Exception as e:
            print(f"! Список с маркета недоступен: {e}")
    else:
        print("! gift_id не найден, обнови telethon: pip install -U telethon")

    found += list(gift.attributes)

    models, seen = [], set()
    for a in found:
        if isinstance(a, types.StarGiftAttributeModel):
            key = (a.name, bool(getattr(a, "crafted", False)))
            if key not in seen:
                seen.add(key)
                models.append(a)

    if models and not any(hasattr(m, "crafted") for m in models):
        print("! Эта версия telethon не знает про крафтовые модели, все модели попадут в одну папку.\n"
              "  Обнови: pip install -U telethon")

    regular = [m for m in models if not getattr(m, "crafted", False)]
    crafted = [m for m in models if getattr(m, "crafted", False)]
    return title, regular, crafted


async def fetch_and_queue(client, attr, folder, pool, size, sem, futures, progress, make_gif_files):
    """Скачивает один .tgs в folder/tgs и сразу отправляет его на конвертацию в folder/gif."""
    name = safe_name(attr.name)
    tgs_path = folder / "tgs" / f"{name}.tgs"
    gif_path = folder / "gif" / f"{name}.gif"
    async with sem:
        if not (tgs_path.exists() and tgs_path.stat().st_size > 0):
            for attempt in range(3):
                try:
                    await client.download_media(attr.document, file=str(tgs_path))
                    break
                except Exception as e:
                    if attempt == 2:
                        print(f"! {folder.name} {name}: ошибка скачивания: {e}")
                        progress["done"] += 1
                        return
                    await asyncio.sleep(2)

    if not make_gif_files:
        progress["done"] += 1
        print(f"[{progress['done']}/{progress['total']}] {folder.name} {name}: tgs ok")
        return

    fut = pool.submit(convert_one, str(tgs_path), str(gif_path), size)

    def _done(f, folder_name=folder.name, name=name):
        progress["done"] += 1
        try:
            res = f.result()
        except Exception as e:
            res = f"{name}: ! ошибка: {e}"
        print(f"[{progress['done']}/{progress['total']}] {folder_name} {res}")

    fut.add_done_callback(_done)
    futures.append(fut)


async def main(args):
    link = args.link or input("Ссылка на NFT: ")
    slug = parse_slug(link)

    cfg = load_config()
    session = StringSession(cfg["session_string"]) if cfg["session_string"] else SESSION_NAME
    client = TelegramClient(session, cfg["api_id"], cfg["api_hash"])
    await client.start(phone=cfg["phone"], password=cfg["password"])

    title, regular, crafted = await get_all_attributes(client, slug)
    print(f"Обычных моделей: {len(regular)}, крафтовых: {len(crafted)}")

    root = Path(safe_name(title))
    groups = [(root / "models", regular), (root / "crafted", crafted)]
    for folder, items in groups:
        if items:
            (folder / "tgs").mkdir(parents=True, exist_ok=True)
            if not args.no_gif:
                (folder / "gif").mkdir(parents=True, exist_ok=True)

    progress = {"done": 0, "total": len(regular) + len(crafted)}
    futures = []
    sem = asyncio.Semaphore(4)  # 4 скачивания одновременно
    print(f"Скачивание и конвертация идут одновременно (процессов: {args.workers}, размер gif: {args.size}px)\n")

    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        tasks = [
            fetch_and_queue(client, a, folder, pool, args.size, sem, futures, progress, not args.no_gif)
            for folder, items in groups for a in items
        ]
        await asyncio.gather(*tasks)
        await client.disconnect()
        print("\nСкачивание закончено, дожидаюсь конвертации...")
    # выход из with ждёт завершения всех конвертаций

    print(f"\nГотово! Всё лежит в папке: {root.resolve()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Скачать модели Telegram NFT-подарка (обычные и крафтовые)")
    parser.add_argument("link", nargs="?", help="ссылка вида https://t.me/nft/HoarseHorse-7596")
    parser.add_argument("--size", type=int, default=512, help="размер gif в px (по умолчанию 512)")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1),
                        help="число процессов для конвертации")
    parser.add_argument("--no-gif", action="store_true", help="не делать gif, оставить только .tgs")
    asyncio.run(main(parser.parse_args()))
