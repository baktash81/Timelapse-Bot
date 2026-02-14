#!/usr/bin/env python3
"""
Test script: verify the bot can get a stream URL and capture one frame
for https://www.youtube.com/watch?v=5qsW5lK80lQ (use when stream is LIVE).

Run after any code change:  cd /root/javidshah && python3 test_capture.py

Uses first available user cookies in bot_cookies/ (or user_id 58077473 if that file exists).
"""
import os
import sys

os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())

TEST_URL = "https://www.youtube.com/watch?v=5qsW5lK80lQ"
OUT_JPG = os.path.join("bot_cache", "test_capture_frame.jpg")


def main():
    from timelapse_bot import get_stream_url, capture_one_frame, get_user_cookies_path

    # Prefer user 58077473 if cookies exist, else first cookie file we find
    user_id = 58077473
    if not get_user_cookies_path(user_id) or not os.path.isfile(get_user_cookies_path(user_id)):
        cookie_dir = "bot_cookies"
        if os.path.isdir(cookie_dir):
            for name in os.listdir(cookie_dir):
                if name.endswith(".txt"):
                    try:
                        user_id = int(name[:-4])
                        break
                    except ValueError:
                        pass

    print(f"Test URL: {TEST_URL}")
    print(f"User ID:  {user_id}")
    print("Step 1: get_stream_url ...")
    stream_url = get_stream_url(TEST_URL, user_id=user_id)
    if not stream_url:
        print("FAIL: get_stream_url returned None (stream may be offline or cookies expired)")
        return 1
    print(f"OK: stream URL length = {len(stream_url)}")

    os.makedirs("bot_cache", exist_ok=True)
    print("Step 2: capture_one_frame (ffmpeg) ...")
    ok = capture_one_frame(stream_url, OUT_JPG)
    if not ok:
        print("FAIL: capture_one_frame returned False")
        return 1
    size = os.path.getsize(OUT_JPG)
    print(f"OK: frame saved to {OUT_JPG}, size = {size} bytes")
    print("PASS: capture test succeeded.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
