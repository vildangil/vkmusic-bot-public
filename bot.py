#!/usr/bin/env python3
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import requests
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import FSInputFile
from vk_api import VkApi
from vk_api.audio import VkAudio, scrap_ids

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
COOKIES_FILE = BASE_DIR / "vk_cookies.json"
SOCKS5_PROXY = "socks5://127.0.0.1:1080"  # set to None if no proxy needed
TRACKS_PER_USER_PAGE = 50

def load_config():
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return {}

def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=4, ensure_ascii=False))

cfg = load_config()
known_tracks = set(cfg.get("known_tracks", []))
channel_msg_ids = cfg.get("channel_msg_ids", {})


def make_vk():
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9",
    })
    try:
        data = json.loads(COOKIES_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError) as e:
        print(f"Cookie error: {e}")
    else:
        for c in data:
            sess.cookies.set(
                c.get("name"), c.get("value"),
                domain=c.get("domain", ""),
                path=c.get("path", "/"),
                secure=c.get("secure", False),
            )
        print(f"Loaded {len(data)} cookies")

    vk = VkApi(session=sess)

    original_method = vk.method
    def patched_method(method, values=None):
        if method == "users.get":
            r = sess.get("https://vk.ru/feed", timeout=30)
            m = re.search(r'"id":(\d+)', r.text)
            if m:
                user_id = int(m.group(1))
                print(f"User ID from page: {user_id}")
                return [{"id": user_id}]
            return [{"id": 0}]
        return original_method(method, values)

    vk.method = patched_method
    vk_audio = VkAudio(vk)
    return vk_audio


def fetch_metadata(vk_audio):
    user_id = vk_audio.user_id
    http = vk_audio._vk.http
    http.get("https://m.vk.ru/", timeout=15)

    tracks = []
    offset = 0

    while True:
        r = http.post(
            "https://m.vk.ru/audio",
            data={
                "act": "load_section",
                "owner_id": user_id,
                "playlist_id": -1,
                "offset": offset,
                "type": "playlist",
                "access_hash": "",
                "is_loading_all": 1,
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
            allow_redirects=False,
            timeout=30,
        )
        r.raise_for_status()
        resp = r.json()
        section_data = resp.get("data", [[]])[0]
        if not section_data:
            break

        track_list = section_data.get("list", [])
        if not track_list:
            break

        ids = scrap_ids(track_list)
        if not ids:
            break

        for i, t in enumerate(track_list):
            tid = f"{t[1]}_{t[0]}"
            tracks.append({
                "id": tid,
                "title": t[3],
                "artist": t[4],
                "duration": t[5],
                "reload_key": "_".join(ids[i]),
            })

        offset += TRACKS_PER_USER_PAGE
        if not section_data.get("hasMore"):
            break

    print(f"Total tracks: {len(tracks)}")
    return tracks, user_id


def get_track_url(http, reload_key, user_id):
    r = http.post(
        "https://m.vk.ru/audio",
        data={"act": "reload_audio", "ids": reload_key},
        headers={"X-Requested-With": "XMLHttpRequest"},
        timeout=15,
    ).json()
    if r.get("data") and r["data"][0]:
        audio = r["data"][0][0]
        link = audio[2]
        if "audio_api_unavailable" in link:
            from vk_api.audio import decode_audio_url
            link = decode_audio_url(link, user_id)
        return link
    return None


async def sync(vk_audio, bot):
    global known_tracks, channel_msg_ids
    http = vk_audio._vk.http

    tracks, user_id = fetch_metadata(vk_audio)
    tracks.reverse()
    current_ids = {t["id"] for t in tracks}
    new_ids = current_ids - known_tracks

    for t in tracks:
        if t["id"] in new_ids:
            print(f"Processing: {t['artist']} - {t['title']} ({t['id']})")
            try:
                url = get_track_url(http, t["reload_key"], user_id)
            except Exception as e:
                print(f"URL fetch failed for {t['title']}: {type(e).__name__}: {e}")
                continue
            if url:
                t["url"] = url
                try:
                    msg = await download_and_send(bot, t)
                    if msg:
                        channel_msg_ids[t["id"]] = msg.message_id
                        known_tracks.add(t["id"])
                        cfg["known_tracks"] = list(known_tracks)
                        cfg["channel_msg_ids"] = channel_msg_ids
                        save_config(cfg)
                    await asyncio.sleep(10)
                except Exception as e:
                    print(f"Send failed for {t['title']}: {type(e).__name__}: {e}")
            else:
                print(f"No URL for {t['title']}")


async def download_and_send(bot, track):
    tmpdir = tempfile.mkdtemp()
    try:
        safe = lambda s: "".join(c if c.isalnum() or c in " ._-" else "_" for c in s)
        fname = f"{safe(track['artist'])} - {safe(track['title'])}.mp3"
        path = os.path.join(tmpdir, fname)
        outtmpl = path.rsplit(".", 1)[0] + ".%(ext)s"
        r = subprocess.run(
            ["yt-dlp", "-f", "0", "-o", outtmpl, "--no-update", "--no-warnings", track["url"]],
            capture_output=True, timeout=120,
        )
        ext = "mp3"
        if r.returncode == 0:
            for e in ("mp4", "m4a", "mp3", "aac", "ogg", "opus", "webm"):
                p = path.rsplit(".", 1)[0] + "." + e
                if os.path.exists(p):
                    path = p
                    break
        if r.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) < 1000:
            print(f"Download failed for {track['title']}: {r.stderr.decode()[:200] if r.stderr else ''}")
            return None
        audio = FSInputFile(path)
        caption = f"{track['artist']} \u2014 {track['title']}"
        msg = await bot.send_audio(
            cfg["channel_id"], audio=audio, caption=caption,
            title=track["title"], performer=track["artist"],
            duration=track["duration"],
        )
        return msg
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def main():
    session = AiohttpSession(proxy=SOCKS5_PROXY, timeout=120) if SOCKS5_PROXY else AiohttpSession(timeout=120)
    bot = Bot(token=cfg["token"], session=session)
    vk_audio = make_vk()
    interval = cfg.get("interval_minutes", 20) * 60

    while True:
        try:
            await sync(vk_audio, bot)
        except Exception as e:
            print(f"Sync error: {e}")
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
